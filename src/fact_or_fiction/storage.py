"""SQLite WAL event log and canonical JSON-LD exporter for Fact or Fiction."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from .models import Assertion, CourtReport, SourceReceipt

JSONLD_CONTEXT = {
    "fof": "https://himanshu5trpth.github.io/fact-or-fiction/ns#",
    "prov": "http://www.w3.org/ns/prov#",
    "xsd": "http://www.w3.org/2001/XMLSchema#",
    "receipts": {"@id": "fof:receipts", "@container": "@set"},
    "assertions": {"@id": "fof:assertions", "@container": "@set"},
    "verdicts": {"@id": "fof:verdicts", "@container": "@set"},
    "atms_nodes": {"@id": "fof:atmsNodes", "@container": "@set"},
    "nogoods": {"@id": "fof:nogoods", "@container": "@set"},
    "span_hash": "fof:spanHash",
    "valid_from": {"@id": "fof:validFrom", "@type": "xsd:dateTime"},
    "valid_to": {"@id": "fof:validTo", "@type": "xsd:dateTime"},
    "recorded_at": {"@id": "prov:generatedAtTime", "@type": "xsd:dateTime"},
}


class EvidenceStore:
    """SQLite WAL-backed provenance and assertion ledger."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = str(db_path)
        self._conn = sqlite3.connect(self.db_path)
        self._conn.row_factory = sqlite3.Row
        self._configure()
        self._init_schema()

    def _configure(self) -> None:
        if self.db_path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS receipts (
                source_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                quote TEXT NOT NULL,
                char_start INTEGER NOT NULL,
                char_end INTEGER NOT NULL,
                recorded_at TEXT NOT NULL,
                span_hash TEXT NOT NULL,
                retracted INTEGER NOT NULL DEFAULT 0,
                retracted_at TEXT,
                retraction_reason TEXT,
                doi TEXT
            );

            CREATE TABLE IF NOT EXISTS assertions (
                assertion_id TEXT PRIMARY KEY,
                subject TEXT NOT NULL,
                predicate TEXT NOT NULL,
                value REAL NOT NULL,
                unit TEXT NOT NULL,
                cohort TEXT NOT NULL,
                location TEXT NOT NULL,
                valid_from TEXT NOT NULL,
                valid_to TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                source_id TEXT NOT NULL,
                span_hash TEXT NOT NULL,
                polarity TEXT NOT NULL,
                canonical_value REAL,
                canonical_unit TEXT,
                FOREIGN KEY (source_id) REFERENCES receipts(source_id)
            );

            CREATE TABLE IF NOT EXISTS event_log (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                recorded_at TEXT NOT NULL
            );
            """
        )
        # Migrate ledgers created before the doi column existed.
        columns = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(receipts)").fetchall()
        }
        if "doi" not in columns:
            self._conn.execute("ALTER TABLE receipts ADD COLUMN doi TEXT")
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def upsert_receipt(self, receipt: SourceReceipt) -> None:
        self._conn.execute(
            """
            INSERT INTO receipts (
                source_id, title, quote, char_start, char_end,
                recorded_at, span_hash, retracted, retracted_at, retraction_reason, doi
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_id) DO UPDATE SET
                retracted=excluded.retracted,
                retracted_at=excluded.retracted_at,
                retraction_reason=excluded.retraction_reason,
                doi=COALESCE(excluded.doi, receipts.doi)
            """,
            (
                receipt.source_id,
                receipt.title,
                receipt.quote,
                receipt.char_start,
                receipt.char_end,
                receipt.recorded_at,
                receipt.span_hash,
                1 if receipt.retracted else 0,
                receipt.retracted_at,
                receipt.retraction_reason,
                receipt.doi,
            ),
        )
        self._append_event("RECEIPT_UPSERT", receipt.to_dict(), receipt.recorded_at)
        self._conn.commit()

    def insert_assertion(self, assertion: Assertion) -> None:
        self._conn.execute(
            """
            INSERT OR REPLACE INTO assertions (
                assertion_id, subject, predicate, value, unit,
                cohort, location, valid_from, valid_to, recorded_at,
                source_id, span_hash, polarity, canonical_value, canonical_unit
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                assertion.assertion_id,
                assertion.subject,
                assertion.predicate,
                assertion.value,
                assertion.unit,
                assertion.cohort,
                assertion.location,
                assertion.valid_from,
                assertion.valid_to,
                assertion.recorded_at,
                assertion.source_id,
                assertion.span_hash,
                assertion.polarity,
                assertion.canonical_value,
                assertion.canonical_unit,
            ),
        )
        self._append_event("ASSERTION_INGEST", assertion.to_dict(), assertion.recorded_at)
        self._conn.commit()

    def mark_retracted(self, source_id: str, retracted_at: str, reason: str) -> None:
        self._conn.execute(
            """
            UPDATE receipts
            SET retracted = 1, retracted_at = ?, retraction_reason = ?
            WHERE source_id = ?
            """,
            (retracted_at, reason, source_id),
        )
        self._append_event(
            "SOURCE_RETRACTED",
            {"source_id": source_id, "reason": reason},
            retracted_at,
        )
        self._conn.commit()

    def _append_event(
        self, event_type: str, payload: dict[str, Any], recorded_at: str
    ) -> None:
        self._conn.execute(
            "INSERT INTO event_log (event_type, payload_json, recorded_at) VALUES (?, ?, ?)",
            (event_type, json.dumps(payload, sort_keys=True), recorded_at),
        )

    def load_receipts(self) -> list[SourceReceipt]:
        rows = self._conn.execute(
            "SELECT * FROM receipts ORDER BY recorded_at, source_id"
        ).fetchall()
        return [
            SourceReceipt(
                source_id=r["source_id"],
                title=r["title"],
                quote=r["quote"],
                char_start=r["char_start"],
                char_end=r["char_end"],
                recorded_at=r["recorded_at"],
                span_hash=r["span_hash"],
                retracted=bool(r["retracted"]),
                retracted_at=r["retracted_at"],
                retraction_reason=r["retraction_reason"],
                doi=r["doi"],
            )
            for r in rows
        ]

    def load_assertions(self) -> list[Assertion]:
        rows = self._conn.execute(
            "SELECT * FROM assertions ORDER BY recorded_at, assertion_id"
        ).fetchall()
        return [
            Assertion(
                assertion_id=r["assertion_id"],
                subject=r["subject"],
                predicate=r["predicate"],
                value=r["value"],
                unit=r["unit"],
                cohort=r["cohort"],
                location=r["location"],
                valid_from=r["valid_from"],
                valid_to=r["valid_to"],
                recorded_at=r["recorded_at"],
                source_id=r["source_id"],
                span_hash=r["span_hash"],
                polarity=r["polarity"],
                canonical_value=r["canonical_value"],
                canonical_unit=r["canonical_unit"],
            )
            for r in rows
        ]

    def load_events(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT event_id, event_type, payload_json, recorded_at FROM event_log ORDER BY event_id"
        ).fetchall()
        return [
            {
                "event_id": r["event_id"],
                "event_type": r["event_type"],
                "payload": json.loads(r["payload_json"]),
                "recorded_at": r["recorded_at"],
            }
            for r in rows
        ]


def export_jsonld(report: CourtReport) -> dict[str, Any]:
    """Export a CourtReport as canonical JSON-LD."""
    data = report.to_dict()
    return {
        "@context": JSONLD_CONTEXT,
        "@type": "fof:BitemporalEvidenceCourt",
        "receipts": [
            {"@type": "fof:Receipt", "@id": f"urn:fof:source:{r['source_id']}", **r}
            for r in data["receipts"]
        ],
        "assertions": [
            {"@type": "fof:Assertion", "@id": f"urn:fof:assertion:{a['assertion_id']}", **a}
            for a in data["assertions"]
        ],
        "verdicts": [
            {"@type": "fof:ConflictVerdict", **v} for v in data["verdicts"]
        ],
        "atms_nodes": [
            {"@type": "fof:ATMSEnvironment", **n} for n in data["atms_nodes"]
        ],
        "nogoods": data["nogoods"],
        "query_context": data["query_context"],
    }
