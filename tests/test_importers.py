"""Offline fixture tests for BibTeX / Crossref / Retraction Watch importers."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

FIXTURES = Path(__file__).resolve().parent / "fixtures"
BIB_TEXT = (FIXTURES / "sample.bib").read_text(encoding="utf-8")
CROSSREF_TEXT = (FIXTURES / "crossref_feed.json").read_text(encoding="utf-8")
RW_TEXT = (FIXTURES / "retraction_watch.json").read_text(encoding="utf-8")

from fact_or_fiction.cli import main as cli_main  # noqa: E402
from fact_or_fiction.engine import EvidenceCourt  # noqa: E402
from fact_or_fiction.importers import (  # noqa: E402
    extract_retraction_notices,
    import_bibtex,
    import_crossref_json,
    import_receipts,
    import_retraction_watch_json,
    parse_bibtex,
    parse_crossref_json,
    parse_retraction_watch_json,
)
from fact_or_fiction.models import BelnapValue  # noqa: E402
from fact_or_fiction.policy import PolicyGuard, PolicyViolation  # noqa: E402
from fact_or_fiction.storage import EvidenceStore  # noqa: E402


def _court() -> EvidenceCourt:
    return EvidenceCourt(
        store=EvidenceStore(":memory:"), policy=PolicyGuard(read_only=False)
    )


def _receipt(court: EvidenceCourt, source_id: str):
    return next(r for r in court.store.load_receipts() if r.source_id == source_id)


def _ingest_claim(court: EvidenceCourt, source_id: str, assertion_id: str, value: float, unit: str) -> None:
    from fact_or_fiction.models import ActionIntent

    receipt = _receipt(court, source_id)
    assertion = {
        "assertion_id": assertion_id,
        "subject": "Drug-X",
        "predicate": "latency_reduction",
        "value": value,
        "unit": unit,
        "cohort": "adult-icu",
        "location": "eu-central",
        "valid_from": "2024-01-01T00:00:00Z",
        "valid_to": "2025-12-31T23:59:59Z",
        "recorded_at": receipt.recorded_at,
    }
    court.ingest(
        receipt,
        [assertion],
        intent=ActionIntent.create(
            "ingest",
            source_id,
            {"receipt": receipt.to_dict(), "assertions": [assertion]},
            receipt.recorded_at,
        ),
    )


class TestBibtexParsing(unittest.TestCase):
    def test_parses_entries_doi_month_and_macros(self) -> None:
        receipts = parse_bibtex(BIB_TEXT)
        self.assertEqual(
            [r.source_id for r in receipts],
            ["smith2024latency", "jones2023cohort", "retracted2022preprint"],
        )
        smith = receipts[0]
        # Resolver prefix stripped and DOI lowercased.
        self.assertEqual(smith.doi, "10.1000/fake.2024.001")
        self.assertEqual(smith.recorded_at, "2024-03-01T00:00:00Z")
        # Abstract becomes the verbatim quote when present.
        self.assertEqual(
            smith.quote,
            "Drug-X reduced mean response latency by 120 ms in adult-icu.",
        )
        self.assertEqual(smith.char_start, 0)
        self.assertEqual(smith.char_end, len(smith.quote))
        self.assertFalse(smith.retracted)

        jones = receipts[1]
        self.assertIsNone(jones.doi)
        # @string macro substituted into the synthesized quote.
        self.assertIn("Cambridge University Press", jones.quote)
        self.assertEqual(jones.recorded_at, "2023-01-01T00:00:00Z")
        self.assertEqual(jones.title, "Cohort Survival Analysis")


class TestCrossrefAndRetractionWatchParsing(unittest.TestCase):
    def test_crossref_feed_flags_update_to_retraction(self) -> None:
        receipts = {r.source_id: r for r in parse_crossref_json(CROSSREF_TEXT)}
        self.assertEqual(len(receipts), 3)

        retracted = receipts["doi:10.1000/fake.2024.001"]
        self.assertTrue(retracted.retracted)
        self.assertEqual(retracted.retracted_at, "2025-01-15T00:00:00Z")
        self.assertIn("10.1000/fake.2024.002", retracted.retraction_reason or "")
        self.assertIn("120 ms", retracted.quote)  # JATS tags stripped from abstract

        clean = receipts["doi:10.1000/fake.2024.010"]
        self.assertFalse(clean.retracted)
        self.assertEqual(clean.recorded_at, "2024-07-15T00:00:00Z")

        notice = receipts["doi:10.1000/fake.2025.900"]
        self.assertFalse(notice.retracted)  # the notice itself is not retracted

    def test_extracts_notices_from_relation_and_update_to(self) -> None:
        notices = {(n.doi, n.notice_doi): n for n in extract_retraction_notices(CROSSREF_TEXT)}
        self.assertEqual(
            set(notices),
            {
                ("10.1000/fake.2024.001", "10.1000/fake.2024.002"),
                ("10.1000/fake.2022.999", "10.1000/fake.2025.900"),
            },
        )
        self.assertEqual(
            notices[("10.1000/fake.2024.001", "10.1000/fake.2024.002")].retracted_at,
            "2025-01-15T00:00:00Z",
        )

    def test_retraction_watch_record(self) -> None:
        notices = parse_retraction_watch_json(RW_TEXT)
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0].doi, "10.1000/fake.2022.999")
        self.assertEqual(notices[0].notice_doi, "10.1000/fake.2025.900")
        self.assertEqual(notices[0].retracted_at, "2025-02-01T00:00:00Z")
        self.assertIn("Clock drift", notices[0].reason)


class TestImportAndATMSPropagation(unittest.TestCase):
    def test_crossref_import_retracts_matching_bibtex_source_only(self) -> None:
        court = _court()
        import_bibtex(court, BIB_TEXT)
        clean = next(
            r for r in parse_crossref_json(CROSSREF_TEXT)
            if r.source_id == "doi:10.1000/fake.2024.010"
        )
        import_receipts(court, [clean])
        _ingest_claim(court, "smith2024latency", "smith-lat", 120.0, "ms")
        _ingest_claim(court, clean.source_id, "clean-lat", 0.12, "s")

        before = {
            n.claim_key: n.belnap for n in court.evaluate().atms_nodes
        }
        key = "Drug-X | latency_reduction | adult-icu | eu-central"
        self.assertEqual(before[key], BelnapValue.TRUE)

        result = import_crossref_json(court, CROSSREF_TEXT)
        self.assertIn("smith2024latency", result.retracted_source_ids)
        self.assertNotIn(clean.source_id, result.retracted_source_ids)
        self.assertTrue(_receipt(court, "smith2024latency").retracted)
        self.assertTrue(_receipt(court, "doi:10.1000/fake.2024.001").retracted)
        self.assertFalse(_receipt(court, clean.source_id).retracted)

        after = court.evaluate()
        node = next(n for n in after.atms_nodes if n.claim_key == key)
        # ATMS surgery excises only the retracted environment.
        self.assertEqual(node.belnap, BelnapValue.TRUE)
        self.assertEqual(node.active_environments, (("A:doi:10.1000/fake.2024.010",),))

    def test_retraction_watch_import_retracts_existing_source(self) -> None:
        court = _court()
        import_bibtex(court, BIB_TEXT)
        _ingest_claim(court, "retracted2022preprint", "lee-lat", 450.0, "ms")
        key = "Drug-X | latency_reduction | adult-icu | eu-central"
        self.assertEqual(
            {n.claim_key: n.belnap for n in court.evaluate().atms_nodes}[key],
            BelnapValue.TRUE,
        )

        result = import_retraction_watch_json(court, RW_TEXT)
        self.assertIn("retracted2022preprint", result.retracted_source_ids)
        self.assertEqual(
            {n.claim_key: n.belnap for n in court.evaluate().atms_nodes}[key],
            BelnapValue.UNKNOWN,
        )

    def test_reimport_never_resurrects_retracted_source(self) -> None:
        court = _court()
        import_bibtex(court, BIB_TEXT)
        import_crossref_json(court, CROSSREF_TEXT)
        self.assertTrue(_receipt(court, "smith2024latency").retracted)
        import_bibtex(court, BIB_TEXT)  # plain BibTeX carries no retraction flag
        self.assertTrue(_receipt(court, "smith2024latency").retracted)

    def test_read_only_court_refuses_import(self) -> None:
        court = EvidenceCourt(
            store=EvidenceStore(":memory:"), policy=PolicyGuard(read_only=True)
        )
        with self.assertRaises(PolicyViolation):
            import_bibtex(court, BIB_TEXT)


class TestCliImport(unittest.TestCase):
    def test_cli_dry_run_and_real_import(self) -> None:
        self.assertEqual(
            cli_main(
                [
                    "import",
                    "--input",
                    str(FIXTURES / "sample.bib"),
                    "--kind",
                    "bibtex",
                    "--dry-run",
                ]
            ),
            0,
        )
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            db_path = Path(tmp) / "court.db"
            self.assertEqual(
                cli_main(
                    [
                        "--no-color",
                        "import",
                        "--input",
                        str(FIXTURES / "crossref_feed.json"),
                        "--kind",
                        "crossref",
                        "--db",
                        str(db_path),
                    ]
                ),
                0,
            )
            store = EvidenceStore(db_path)
            receipts = {r.source_id: r for r in store.load_receipts()}
            store.close()
            self.assertTrue(receipts["doi:10.1000/fake.2024.001"].retracted)
            self.assertFalse(receipts["doi:10.1000/fake.2024.010"].retracted)


if __name__ == "__main__":
    unittest.main()
