"""Neurosymbolic core for Fact or Fiction: receipts, court, ATMS, and bitemporal trail."""

from __future__ import annotations

import hashlib
import math
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

from .models import (
    ATMSNode,
    ActionIntent,
    Assertion,
    BelnapValue,
    ConflictKind,
    ConflictVerdict,
    CourtReport,
    SourceReceipt,
)
from .policy import PolicyGuard
from .storage import EvidenceStore

# Deterministic SI unit conversion table: unit -> (dimension, scale_to_base, offset)
_UNIT_TABLE: dict[str, tuple[str, float, float]] = {
    "ns": ("time", 1e-9, 0.0),
    "us": ("time", 1e-6, 0.0),
    "ms": ("time", 1e-3, 0.0),
    "s": ("time", 1.0, 0.0),
    "sec": ("time", 1.0, 0.0),
    "min": ("time", 60.0, 0.0),
    "h": ("time", 3600.0, 0.0),
    "hr": ("time", 3600.0, 0.0),
    "ug": ("mass", 1e-9, 0.0),
    "mg": ("mass", 1e-6, 0.0),
    "g": ("mass", 1e-3, 0.0),
    "kg": ("mass", 1.0, 0.0),
    "mm": ("length", 1e-3, 0.0),
    "cm": ("length", 1e-2, 0.0),
    "m": ("length", 1.0, 0.0),
    "km": ("length", 1000.0, 0.0),
    "%": ("ratio", 0.01, 0.0),
    "percent": ("ratio", 0.01, 0.0),
    "bps": ("ratio", 1e-4, 0.0),
    "ratio": ("ratio", 1.0, 0.0),
    "ug/ml": ("concentration", 1e-3, 0.0),
    "mg/l": ("concentration", 1e-3, 0.0),
    "mg/ml": ("concentration", 1.0, 0.0),
    "g/l": ("concentration", 1.0, 0.0),
    "c": ("temperature", 1.0, 273.15),
    "k": ("temperature", 1.0, 0.0),
}

_BASE_UNIT_BY_DIM: dict[str, str] = {
    "time": "s",
    "mass": "kg",
    "length": "m",
    "ratio": "ratio",
    "concentration": "g/L",
    "temperature": "K",
}

_MUTEX_COHORT_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"pediatric", "adult", "geriatric", "neonatal"}),
    frozenset({"inpatient", "outpatient"}),
    frozenset({"icu", "outpatient"}),
)

_WILDCARDS = frozenset({"all", "any", "global", "*"})


def normalize_unit(value: float, unit: str) -> tuple[float, str, str]:
    """Convert value+unit to canonical SI base unit.

    Returns (canonical_value, canonical_unit, dimension).
    """
    key = unit.strip().lower()
    if key in _UNIT_TABLE:
        dim, scale, offset = _UNIT_TABLE[key]
        return (value * scale + offset, _BASE_UNIT_BY_DIM[dim], dim)
    return (float(value), unit.strip(), f"custom:{unit.strip().lower()}")


def parse_iso_dt(raw: str) -> datetime:
    """Parse ISO-8601 date or datetime into timezone-aware UTC datetime."""
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def allen_interval_relation(
    a_start: str, a_end: str, b_start: str, b_end: str
) -> tuple[str, bool]:
    """Compute Allen interval algebra relation and whether intervals overlap."""
    s1, e1 = parse_iso_dt(a_start), parse_iso_dt(a_end)
    s2, e2 = parse_iso_dt(b_start), parse_iso_dt(b_end)
    if e1 < s2:
        return ("before", False)
    if e1 == s2:
        return ("meets", False)
    if s1 > e2:
        return ("after", False)
    if s1 == e2:
        return ("met-by", False)
    if s1 == s2 and e1 == e2:
        return ("equals", True)
    if s1 == s2:
        return ("starts" if e1 < e2 else "started-by", True)
    if e1 == e2:
        return ("finishes" if s1 > s2 else "finished-by", True)
    if s1 < s2 and e1 > e2:
        return ("contains", True)
    if s1 > s2 and e1 < e2:
        return ("during", True)
    if s1 < s2:
        return ("overlaps", True)
    return ("overlapped-by", True)


def _tokenize_scope(raw: str) -> set[str]:
    normalized = raw.strip().lower()
    for sep in ("-", "_", "/", ",", " "):
        normalized = normalized.replace(sep, " ")
    return {tok for tok in normalized.split() if tok}


def scopes_compatible(
    cohort_a: str, loc_a: str, cohort_b: str, loc_b: str
) -> tuple[bool, str]:
    """Check whether two (cohort, location) scopes can refer to the same population."""
    ca = _tokenize_scope(cohort_a)
    cb = _tokenize_scope(cohort_b)
    if not (ca & _WILDCARDS or cb & _WILDCARDS):
        for group in _MUTEX_COHORT_GROUPS:
            ta = ca & group
            tb = cb & group
            if ta and tb and ta != tb:
                return (
                    False,
                    f"Disjoint cohorts ({cohort_a} vs {cohort_b})",
                )
        if ca != cb and not (ca <= cb or cb <= ca):
            return (
                False,
                f"Non-overlapping cohorts ({cohort_a} vs {cohort_b})",
            )

    la = _tokenize_scope(loc_a)
    lb = _tokenize_scope(loc_b)
    if not (la & _WILDCARDS or lb & _WILDCARDS):
        if la != lb and not (la <= lb or lb <= la):
            return (
                False,
                f"Disjoint locations ({loc_a} vs {loc_b})",
            )
    return (True, "Compatible population and location scope")


class EvidenceCourt:
    """Neurosymbolic engine for provenance receipts, conflict court, and ATMS revision."""

    def __init__(
        self,
        store: EvidenceStore | None = None,
        policy: PolicyGuard | None = None,
        rel_tol: float = 1e-4,
    ) -> None:
        self.store = store if store is not None else EvidenceStore(":memory:")
        self.policy = policy if policy is not None else PolicyGuard(read_only=False)
        self.rel_tol = rel_tol

    def ingest(
        self,
        receipt: SourceReceipt,
        assertions: list[dict[str, Any]],
        intent: ActionIntent | None = None,
    ) -> list[Assertion]:
        """Ingest a SourceReceipt and its structured assertions (Receipt Required)."""
        payload = {"receipt": receipt.to_dict(), "assertions": assertions}
        self.policy.authorize_mutation(intent, "ingest", receipt.source_id, payload)
        self.store.upsert_receipt(receipt)

        ingested: list[Assertion] = []
        for idx, item in enumerate(assertions):
            val = float(item["value"])
            unit = str(item["unit"])
            canon_val, canon_unit, _dim = normalize_unit(val, unit)
            aid = item.get("assertion_id") or self._make_assertion_id(
                receipt.source_id, item["subject"], item["predicate"], idx
            )
            assertion = Assertion(
                assertion_id=aid,
                subject=str(item["subject"]),
                predicate=str(item["predicate"]),
                value=val,
                unit=unit,
                cohort=str(item.get("cohort", "all")),
                location=str(item.get("location", "global")),
                valid_from=str(item["valid_from"]),
                valid_to=str(item["valid_to"]),
                recorded_at=str(item.get("recorded_at", receipt.recorded_at)),
                source_id=receipt.source_id,
                span_hash=receipt.span_hash,
                polarity=str(item.get("polarity", "POSITIVE")).upper(),
                canonical_value=canon_val,
                canonical_unit=canon_unit,
            )
            self.store.insert_assertion(assertion)
            ingested.append(assertion)
        return ingested

    @staticmethod
    def _make_assertion_id(
        source_id: str, subject: str, predicate: str, idx: int
    ) -> str:
        digest = hashlib.sha256(
            f"{source_id}|{subject}|{predicate}|{idx}".encode("utf-8")
        ).hexdigest()[:10]
        return f"asrt-{digest}"

    def revise(
        self,
        source_id: str,
        retracted_at: str,
        reason: str,
        intent: ActionIntent | None = None,
    ) -> CourtReport:
        """Retract/expire a source assumption via ATMS belief surgery."""
        payload = {
            "source_id": source_id,
            "retracted_at": retracted_at,
            "reason": reason,
        }
        self.policy.authorize_mutation(intent, "revise", source_id, payload)
        receipts = {r.source_id: r for r in self.store.load_receipts()}
        if source_id not in receipts:
            raise KeyError(f"Unknown source_id for belief surgery: {source_id}")
        self.store.mark_retracted(source_id, retracted_at, reason)
        return self.evaluate()

    def conflicts(
        self,
        assertions: list[Assertion] | None = None,
        active_sources: set[str] | None = None,
    ) -> list[ConflictVerdict]:
        """Run Contradiction Court pairwise across assertions for same subject+predicate."""
        if assertions is None:
            assertions = self.store.load_assertions()
        if active_sources is None:
            active_sources = {
                r.source_id for r in self.store.load_receipts() if not r.retracted
            }

        scoped = [a for a in assertions if a.source_id in active_sources]
        by_sp: dict[tuple[str, str], list[Assertion]] = defaultdict(list)
        for a in scoped:
            by_sp[(a.subject, a.predicate)].append(a)

        verdicts: list[ConflictVerdict] = []
        for (_subj, _pred), group in sorted(by_sp.items()):
            for i in range(len(group)):
                for j in range(i + 1, len(group)):
                    verdicts.append(self._judge_pair(group[i], group[j]))
        return verdicts

    def _judge_pair(self, a: Assertion, b: Assertion) -> ConflictVerdict:
        ca_val, ca_unit, dim_a = normalize_unit(a.value, a.unit)
        cb_val, cb_unit, dim_b = normalize_unit(b.value, b.unit)
        norm_a = f"{ca_val:.6g} {ca_unit}"
        norm_b = f"{cb_val:.6g} {cb_unit}"

        allen_rel, time_overlaps = allen_interval_relation(
            a.valid_from, a.valid_to, b.valid_from, b.valid_to
        )
        scope_ok, scope_reason = scopes_compatible(
            a.cohort, a.location, b.cohort, b.location
        )

        if not scope_ok:
            return ConflictVerdict(
                assertion_a=a.assertion_id,
                assertion_b=b.assertion_id,
                kind=ConflictKind.SCOPE_DISJOINT,
                reason=scope_reason,
                allen_relation=allen_rel,
                unit_normalized_a=norm_a,
                unit_normalized_b=norm_b,
                scope_compatible=False,
            )

        if not time_overlaps:
            return ConflictVerdict(
                assertion_a=a.assertion_id,
                assertion_b=b.assertion_id,
                kind=ConflictKind.TEMPORAL_DISJOINT,
                reason=f"Allen interval '{allen_rel}' has no temporal overlap",
                allen_relation=allen_rel,
                unit_normalized_a=norm_a,
                unit_normalized_b=norm_b,
                scope_compatible=True,
            )

        if dim_a != dim_b:
            return ConflictVerdict(
                assertion_a=a.assertion_id,
                assertion_b=b.assertion_id,
                kind=ConflictKind.CONTRADICTION,
                reason=f"Incompatible physical dimensions ({dim_a} vs {dim_b})",
                allen_relation=allen_rel,
                unit_normalized_a=norm_a,
                unit_normalized_b=norm_b,
                scope_compatible=True,
            )

        same_value = math.isclose(ca_val, cb_val, rel_tol=self.rel_tol, abs_tol=1e-9)
        if same_value and a.polarity == b.polarity:
            if a.unit.strip().lower() != b.unit.strip().lower():
                return ConflictVerdict(
                    assertion_a=a.assertion_id,
                    assertion_b=b.assertion_id,
                    kind=ConflictKind.UNIT_RECONCILED,
                    reason=(
                        f"Reconciled {a.value} {a.unit} == {b.value} {b.unit} "
                        f"({norm_a})"
                    ),
                    allen_relation=allen_rel,
                    unit_normalized_a=norm_a,
                    unit_normalized_b=norm_b,
                    scope_compatible=True,
                )
            return ConflictVerdict(
                assertion_a=a.assertion_id,
                assertion_b=b.assertion_id,
                kind=ConflictKind.CORROBORATED,
                reason=f"Both sources agree on {norm_a}",
                allen_relation=allen_rel,
                unit_normalized_a=norm_a,
                unit_normalized_b=norm_b,
                scope_compatible=True,
            )

        return ConflictVerdict(
            assertion_a=a.assertion_id,
            assertion_b=b.assertion_id,
            kind=ConflictKind.CONTRADICTION,
            reason=(
                f"Overlapping scope & time ({allen_rel}) with conflicting values: "
                f"{norm_a} vs {norm_b}"
            ),
            allen_relation=allen_rel,
            unit_normalized_a=norm_a,
            unit_normalized_b=norm_b,
            scope_compatible=True,
        )

    def evaluate(
        self,
        valid_at: str | None = None,
        known_at: str | None = None,
    ) -> CourtReport:
        """Evaluate ATMS justifications, Belnap truth values, and Conflict Court."""
        all_receipts = self.store.load_receipts()
        all_assertions = self.store.load_assertions()

        known_dt = parse_iso_dt(known_at) if known_at else None
        valid_dt = parse_iso_dt(valid_at) if valid_at else None

        visible_receipts: list[SourceReceipt] = []
        active_sources: set[str] = set()
        for r in all_receipts:
            if known_dt and parse_iso_dt(r.recorded_at) > known_dt:
                continue
            is_retracted = r.retracted
            if is_retracted and known_dt and r.retracted_at:
                if parse_iso_dt(r.retracted_at) > known_dt:
                    is_retracted = False
            effective_r = SourceReceipt(
                source_id=r.source_id,
                title=r.title,
                quote=r.quote,
                char_start=r.char_start,
                char_end=r.char_end,
                recorded_at=r.recorded_at,
                span_hash=r.span_hash,
                retracted=is_retracted,
                retracted_at=r.retracted_at if is_retracted else None,
                retraction_reason=r.retraction_reason if is_retracted else None,
                doi=r.doi,
            )
            visible_receipts.append(effective_r)
            if not is_retracted:
                active_sources.add(r.source_id)

        visible_assertions: list[Assertion] = []
        for a in all_assertions:
            if known_dt and parse_iso_dt(a.recorded_at) > known_dt:
                continue
            if valid_dt:
                if not (
                    parse_iso_dt(a.valid_from) <= valid_dt <= parse_iso_dt(a.valid_to)
                ):
                    continue
            visible_assertions.append(a)

        verdicts = self.conflicts(visible_assertions, active_sources)

        # Build ATMS nogoods from CONTRADICTION verdicts
        assertion_by_id = {a.assertion_id: a for a in visible_assertions}
        nogoods_set: set[tuple[str, ...]] = set()
        contradiction_pairs: set[tuple[str, str]] = set()
        for v in verdicts:
            if v.kind == ConflictKind.CONTRADICTION:
                sa = assertion_by_id[v.assertion_a].source_id
                sb = assertion_by_id[v.assertion_b].source_id
                nogoods_set.add(tuple(sorted({f"A:{sa}", f"A:{sb}"})))
                contradiction_pairs.add((v.assertion_a, v.assertion_b))

        # Group assertions by canonical claim key (subject, predicate, cohort, location)
        claims: dict[tuple[str, str, str, str], list[Assertion]] = defaultdict(list)
        for a in visible_assertions:
            claims[a.claim_key].append(a)

        atms_nodes: list[ATMSNode] = []
        for idx, (ckey, group) in enumerate(sorted(claims.items()), start=1):
            envs = tuple(sorted({(f"A:{a.source_id}",) for a in group}))
            active_group = [a for a in group if a.source_id in active_sources]
            active_envs = tuple(sorted({(f"A:{a.source_id}",) for a in active_group}))

            belnap = self._compute_belnap(active_group, contradiction_pairs)
            summary = self._summarize_claim(active_group, belnap)
            atms_nodes.append(
                ATMSNode(
                    node_id=f"atms-{idx:03d}",
                    claim_key=" | ".join(ckey),
                    assertion_ids=tuple(a.assertion_id for a in group),
                    environments=envs,
                    active_environments=active_envs,
                    belnap=belnap,
                    summary_value=summary,
                )
            )

        return CourtReport(
            receipts=visible_receipts,
            assertions=visible_assertions,
            verdicts=verdicts,
            atms_nodes=atms_nodes,
            nogoods=sorted(nogoods_set),
            query_context={
                "valid_at": valid_at,
                "known_at": known_at,
                "active_sources": sorted(active_sources),
            },
        )

    @staticmethod
    def _compute_belnap(
        active_group: list[Assertion],
        contradiction_pairs: set[tuple[str, str]],
    ) -> BelnapValue:
        if not active_group:
            return BelnapValue.UNKNOWN
        ids = {a.assertion_id for a in active_group}
        for id_a, id_b in contradiction_pairs:
            if id_a in ids and id_b in ids:
                return BelnapValue.CONTESTED
        polarities = {a.polarity for a in active_group}
        if "POSITIVE" in polarities and "NEGATIVE" in polarities:
            return BelnapValue.CONTESTED
        if "NEGATIVE" in polarities:
            return BelnapValue.FALSE
        return BelnapValue.TRUE

    @staticmethod
    def _summarize_claim(active_group: list[Assertion], belnap: BelnapValue) -> str:
        if belnap == BelnapValue.UNKNOWN:
            return "No active receipts"
        vals = sorted(
            {
                f"{a.canonical_value:.6g} {a.canonical_unit}"
                if a.canonical_value is not None and a.canonical_unit
                else f"{a.value} {a.unit}"
                for a in active_group
            }
        )
        if belnap == BelnapValue.CONTESTED:
            return "CONTESTED: " + " vs ".join(vals)
        return vals[0]

    def check_claim(self, subject: str, predicate: str | None = None) -> dict[str, Any]:
        """Inspect Belnap state and receipts for a subject (and optional predicate)."""
        report = self.evaluate()
        matched_nodes = [
            n.to_dict()
            for n in report.atms_nodes
            if n.claim_key.startswith(f"{subject} |")
            and (predicate is None or f"| {predicate} |" in n.claim_key)
        ]
        matched_verdicts = [
            v.to_dict()
            for v in report.verdicts
            if any(
                a.assertion_id in (v.assertion_a, v.assertion_b)
                and a.subject == subject
                and (predicate is None or a.predicate == predicate)
                for a in report.assertions
            )
        ]
        return {
            "subject": subject,
            "predicate": predicate,
            "nodes": matched_nodes,
            "verdicts": matched_verdicts,
        }

    def timeline(
        self, valid_at: str | None = None, known_at: str | None = None
    ) -> CourtReport:
        """Bitemporal as-of query (valid_at, known_at)."""
        return self.evaluate(valid_at=valid_at, known_at=known_at)


def build_demo_court(
    store: EvidenceStore | None = None,
    retract_preprint: bool = False,
) -> EvidenceCourt:
    """Build deterministic 3-paper demo fixture (Pair A scope/unit, Pair B retracted)."""
    court = EvidenceCourt(
        store=store if store is not None else EvidenceStore(":memory:"),
        policy=PolicyGuard(read_only=False),
    )

    r1 = SourceReceipt(
        source_id="paper-alpha-2024",
        title="Alpha Trial: Rapid Neuro-Response in Adult ICU & Pediatric Cohorts",
        quote="Drug-X reduced mean response latency by 120 ms in adult-icu (eu-central) and showed 78.5 % efficacy in pediatric-cohort (nordic).",
        char_start=114,
        char_end=248,
        recorded_at="2024-03-10T09:00:00Z",
    )
    a1 = [
        {
            "assertion_id": "alpha-lat-01",
            "subject": "Drug-X",
            "predicate": "latency_reduction",
            "value": 120.0,
            "unit": "ms",
            "cohort": "adult-icu",
            "location": "eu-central",
            "valid_from": "2024-01-01T00:00:00Z",
            "valid_to": "2025-12-31T23:59:59Z",
            "recorded_at": "2024-03-10T09:00:00Z",
        },
        {
            "assertion_id": "alpha-eff-01",
            "subject": "Drug-X",
            "predicate": "efficacy_rate",
            "value": 78.5,
            "unit": "%",
            "cohort": "pediatric-cohort",
            "location": "nordic",
            "valid_from": "2024-01-01T00:00:00Z",
            "valid_to": "2025-12-31T23:59:59Z",
            "recorded_at": "2024-03-10T09:00:00Z",
        },
    ]
    court.ingest(
        r1,
        a1,
        intent=ActionIntent.create(
            "ingest", r1.source_id, {"receipt": r1.to_dict(), "assertions": a1}, r1.recorded_at
        ),
    )

    r2 = SourceReceipt(
        source_id="paper-beta-2024",
        title="Beta Multicenter Replication & Geriatric Efficacy Audit",
        quote="Replication confirmed 0.12 s latency reduction in adult-icu (eu-central), while geriatric-cohort (us-east) achieved 42.0 % efficacy.",
        char_start=402,
        char_end=536,
        recorded_at="2024-07-15T12:00:00Z",
    )
    a2 = [
        {
            "assertion_id": "beta-lat-01",
            "subject": "Drug-X",
            "predicate": "latency_reduction",
            "value": 0.12,
            "unit": "s",
            "cohort": "adult-icu",
            "location": "eu-central",
            "valid_from": "2024-06-01T00:00:00Z",
            "valid_to": "2025-12-31T23:59:59Z",
            "recorded_at": "2024-07-15T12:00:00Z",
        },
        {
            "assertion_id": "beta-eff-01",
            "subject": "Drug-X",
            "predicate": "efficacy_rate",
            "value": 42.0,
            "unit": "%",
            "cohort": "geriatric-cohort",
            "location": "us-east",
            "valid_from": "2024-06-01T00:00:00Z",
            "valid_to": "2025-12-31T23:59:59Z",
            "recorded_at": "2024-07-15T12:00:00Z",
        },
    ]
    court.ingest(
        r2,
        a2,
        intent=ActionIntent.create(
            "ingest", r2.source_id, {"receipt": r2.to_dict(), "assertions": a2}, r2.recorded_at
        ),
    )

    r3 = SourceReceipt(
        source_id="preprint-gamma-2025",
        title="Gamma Preprint: Anomalous Latency Spike in Adult ICU",
        quote="Preliminary telemetry indicated 450 ms latency reduction in adult-icu (eu-central) under uncalibrated clock drift.",
        char_start=88,
        char_end=204,
        recorded_at="2025-01-20T08:30:00Z",
    )
    a3 = [
        {
            "assertion_id": "gamma-lat-01",
            "subject": "Drug-X",
            "predicate": "latency_reduction",
            "value": 450.0,
            "unit": "ms",
            "cohort": "adult-icu",
            "location": "eu-central",
            "valid_from": "2024-09-01T00:00:00Z",
            "valid_to": "2025-12-31T23:59:59Z",
            "recorded_at": "2025-01-20T08:30:00Z",
        }
    ]
    court.ingest(
        r3,
        a3,
        intent=ActionIntent.create(
            "ingest", r3.source_id, {"receipt": r3.to_dict(), "assertions": a3}, r3.recorded_at
        ),
    )

    if retract_preprint:
        rev_payload = {
            "source_id": "preprint-gamma-2025",
            "retracted_at": "2025-02-14T16:00:00Z",
            "reason": "Retracted: telemetry clock drift invalidated millisecond timestamps",
        }
        court.revise(
            source_id="preprint-gamma-2025",
            retracted_at="2025-02-14T16:00:00Z",
            reason="Retracted: telemetry clock drift invalidated millisecond timestamps",
            intent=ActionIntent.create(
                "revise", "preprint-gamma-2025", rev_payload, "2025-02-14T16:00:00Z"
            ),
        )

    return court
