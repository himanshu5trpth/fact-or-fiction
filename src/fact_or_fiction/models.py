"""Data models for Fact or Fiction receipts, assertions, ATMS, and verdicts."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class BelnapValue(str, Enum):
    """Four-valued Belnap paraconsistent truth values."""

    TRUE = "TRUE"
    FALSE = "FALSE"
    CONTESTED = "CONTESTED"
    UNKNOWN = "UNKNOWN"


class ConflictKind(str, Enum):
    """Verdict categories produced by the Contradiction Court."""

    CORROBORATED = "CORROBORATED"
    UNIT_RECONCILED = "UNIT_RECONCILED"
    SCOPE_DISJOINT = "SCOPE_DISJOINT"
    TEMPORAL_DISJOINT = "TEMPORAL_DISJOINT"
    CONTRADICTION = "CONTRADICTION"


def normalize_doi(raw: str | None) -> str | None:
    """Normalize a DOI: strip resolver/``doi:`` prefixes, whitespace, and case."""
    if raw is None:
        return None
    text = str(raw).strip()
    for prefix in (
        "https://doi.org/",
        "http://doi.org/",
        "https://dx.doi.org/",
        "http://dx.doi.org/",
        "doi:",
    ):
        if text.lower().startswith(prefix):
            text = text[len(prefix) :]
            break
    text = text.strip().strip(".").lower()
    return text or None


def compute_span_hash(
    source_id: str, quote: str, char_start: int, char_end: int
) -> str:
    """Compute immutable SHA-256 digest over a source span."""
    payload = f"{source_id}|{char_start}|{char_end}|{quote}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


@dataclass(frozen=True)
class SourceReceipt:
    """Immutable provenance receipt anchoring a claim to a source span."""

    source_id: str
    title: str
    quote: str
    char_start: int
    char_end: int
    recorded_at: str
    span_hash: str = ""
    retracted: bool = False
    retracted_at: str | None = None
    retraction_reason: str | None = None
    doi: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "doi", normalize_doi(self.doi))
        if self.char_start < 0 or self.char_end < self.char_start:
            raise ValueError(
                f"Invalid span bounds [{self.char_start}, {self.char_end}] "
                f"for source {self.source_id}"
            )
        if not self.quote.strip():
            raise ValueError("SourceReceipt requires a non-empty verbatim quote")
        expected = compute_span_hash(
            self.source_id, self.quote, self.char_start, self.char_end
        )
        if not self.span_hash:
            object.__setattr__(self, "span_hash", expected)
        elif self.span_hash != expected:
            raise ValueError(
                f"Span hash mismatch for {self.source_id}: "
                f"got {self.span_hash[:12]}, expected {expected[:12]}"
            )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Assertion:
    """Structured bitemporal assertion backed by a SourceReceipt."""

    assertion_id: str
    subject: str
    predicate: str
    value: float
    unit: str
    cohort: str
    location: str
    valid_from: str
    valid_to: str
    recorded_at: str
    source_id: str
    span_hash: str
    polarity: str = "POSITIVE"  # POSITIVE or NEGATIVE
    canonical_value: float | None = None
    canonical_unit: str | None = None

    @property
    def claim_key(self) -> tuple[str, str, str, str]:
        return (self.subject, self.predicate, self.cohort, self.location)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ConflictVerdict:
    """Pairwise Contradiction Court ruling between two assertions."""

    assertion_a: str
    assertion_b: str
    kind: ConflictKind
    reason: str
    allen_relation: str
    unit_normalized_a: str
    unit_normalized_b: str
    scope_compatible: bool

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["kind"] = self.kind.value
        return data


@dataclass(frozen=True)
class ATMSNode:
    """de Kleer ATMS justification node tracking minimal assumption environments."""

    node_id: str
    claim_key: str
    assertion_ids: tuple[str, ...]
    environments: tuple[tuple[str, ...], ...]
    active_environments: tuple[tuple[str, ...], ...]
    belnap: BelnapValue
    summary_value: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "claim_key": self.claim_key,
            "assertion_ids": list(self.assertion_ids),
            "environments": [list(env) for env in self.environments],
            "active_environments": [list(env) for env in self.active_environments],
            "belnap": self.belnap.value,
            "summary_value": self.summary_value,
        }


@dataclass(frozen=True)
class ActionIntent:
    """Digest-bound authorization token for mutating operations."""

    action: str
    target: str
    payload_digest: str
    issued_at: str
    intent_digest: str = ""

    def __post_init__(self) -> None:
        canonical = json.dumps(
            {
                "action": self.action,
                "target": self.target,
                "payload_digest": self.payload_digest,
                "issued_at": self.issued_at,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        expected = hashlib.sha256(canonical).hexdigest()
        if not self.intent_digest:
            object.__setattr__(self, "intent_digest", expected)
        elif self.intent_digest != expected:
            raise ValueError("ActionIntent digest mismatch")

    @classmethod
    def create(
        cls, action: str, target: str, payload: Any, issued_at: str
    ) -> "ActionIntent":
        raw = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
        payload_digest = hashlib.sha256(raw).hexdigest()
        return cls(
            action=action,
            target=target,
            payload_digest=payload_digest,
            issued_at=issued_at,
        )


@dataclass
class CourtReport:
    """Full snapshot of the Evidence Court state."""

    receipts: list[SourceReceipt] = field(default_factory=list)
    assertions: list[Assertion] = field(default_factory=list)
    verdicts: list[ConflictVerdict] = field(default_factory=list)
    atms_nodes: list[ATMSNode] = field(default_factory=list)
    nogoods: list[tuple[str, ...]] = field(default_factory=list)
    query_context: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipts": [r.to_dict() for r in self.receipts],
            "assertions": [a.to_dict() for a in self.assertions],
            "verdicts": [v.to_dict() for v in self.verdicts],
            "atms_nodes": [n.to_dict() for n in self.atms_nodes],
            "nogoods": [list(ng) for ng in self.nogoods],
            "query_context": self.query_context,
        }
