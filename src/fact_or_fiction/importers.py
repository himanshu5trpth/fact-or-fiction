"""BibTeX and Crossref/Retraction Watch JSON importers.

Parsers turn offline ``.bib`` text and Crossref/Retraction Watch metadata
JSON into immutable :class:`~fact_or_fiction.models.SourceReceipt` records.
When no abstract/body text is available, the receipt ``quote`` is a
deterministic bibliographic string (authors, title, container, year, DOI)
spanning offset 0, so the SHA-256 span hash still binds the receipt to an
exact byte range. The ``import_*`` helpers ingest those receipts into an
:class:`~fact_or_fiction.engine.EvidenceCourt` and automatically trigger
ATMS belief surgery (``EvidenceCourt.revise``) for every stored receipt
whose DOI carries a retraction notice.
"""

from __future__ import annotations

import hashlib
import html
import json
import re
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from .models import ActionIntent, SourceReceipt, normalize_doi

if TYPE_CHECKING:
    from .engine import EvidenceCourt

__all__ = [
    "ImportResult",
    "RetractionNotice",
    "apply_retraction_notices",
    "extract_retraction_notices",
    "import_bibtex",
    "import_crossref_json",
    "import_receipts",
    "import_retraction_watch_json",
    "parse_bibtex",
    "parse_crossref_json",
    "parse_retraction_watch_json",
    "sniff_import_kind",
]

_FALLBACK_RECORDED_AT = "1970-01-01T00:00:00Z"

_MONTHS = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}


@dataclass(frozen=True)
class RetractionNotice:
    """A retraction notice targeting a DOI."""

    doi: str  # DOI of the retracted article (normalized)
    notice_doi: str | None = None  # DOI of the retraction notice itself
    retracted_at: str | None = None
    reason: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "doi", normalize_doi(self.doi) or "")
        object.__setattr__(self, "notice_doi", normalize_doi(self.notice_doi))

    def to_dict(self) -> dict[str, Any]:
        return {
            "doi": self.doi,
            "notice_doi": self.notice_doi,
            "retracted_at": self.retracted_at,
            "reason": self.reason,
        }


@dataclass
class ImportResult:
    """Outcome of importing receipts (and any retraction notices) into a court."""

    receipts: list[SourceReceipt] = field(default_factory=list)
    notices: list[RetractionNotice] = field(default_factory=list)
    retracted_source_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipts": [r.to_dict() for r in self.receipts],
            "notices": [n.to_dict() for n in self.notices],
            "retracted_source_ids": list(self.retracted_source_ids),
        }


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _coerce_json(payload: str | bytes | Any) -> Any:
    if isinstance(payload, bytes):
        payload = payload.decode("utf-8")
    if isinstance(payload, str):
        return json.loads(payload)
    return payload


def _norm_date(value: Any) -> str | None:
    """Normalize Crossref/BibTeX/RW date shapes to an ISO-8601 UTC string."""
    if value is None:
        return None
    if isinstance(value, dict):
        if value.get("date-time"):
            return _norm_date(str(value["date-time"]))
        parts = value.get("date-parts")
        if parts:
            return _norm_date(parts)
        return None
    if isinstance(value, (list, tuple)):
        if not value:
            return None
        seq = value[0]
        if isinstance(seq, (list, tuple)):
            nums = [int(p) for p in list(seq)[:3] if str(p).isdigit()]
            if not nums:
                return None
            year = nums[0]
            month = nums[1] if len(nums) > 1 else 1
            day = nums[2] if len(nums) > 2 else 1
            return f"{year:04d}-{month:02d}-{day:02d}T00:00:00Z"
        return _norm_date(seq)
    text = str(value).strip()
    if re.fullmatch(r"\d{4}", text):
        return f"{text}-01-01T00:00:00Z"
    if re.fullmatch(r"\d{4}-\d{2}", text):
        return f"{text}-01T00:00:00Z"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return f"{text}T00:00:00Z"
    if "T" in text:
        return text
    return None


def _first_date(mapping: dict[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        if key in mapping:
            normalized = _norm_date(mapping[key])
            if normalized:
                return normalized
    return None


def _slug_source_id(title: str, seed: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60] or "source"
    suffix = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8]
    return f"{slug}-{suffix}"


def _clean_text(text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", text)  # strip JATS/HTML tags (e.g. abstracts)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _synth_quote(
    *,
    authors: str = "",
    title: str = "",
    container: str = "",
    year: str = "",
    doi: str | None = None,
    extra: str = "",
) -> str:
    clauses = [c.strip(" .") for c in (authors, title, container) if c and c.strip()]
    if year:
        clauses.append(f"({year})")
    if doi:
        clauses.append(f"DOI: {doi}")
    if extra:
        clauses.append(extra.strip(" ."))
    quote = ". ".join(clauses).strip()
    if not quote.endswith("."):
        quote += "."
    return quote


def sniff_import_kind(text: str) -> str:
    """Detect ``bibtex`` / ``crossref`` / ``retraction-watch`` from raw content."""
    stripped = text.lstrip()
    if stripped.startswith("@"):
        return "bibtex"
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return "bibtex" if "@" in text else "crossref"
    if _extract_works(data):
        return "crossref"
    if _extract_records(data):
        return "retraction-watch"
    return "crossref"


# ---------------------------------------------------------------------------
# BibTeX parser
# ---------------------------------------------------------------------------


def _scan_balanced(text: str, start: int, open_ch: str) -> int:
    """Return index of the matching close delimiter for an entry at ``start``."""
    stack = ["}" if open_ch == "{" else ")"]
    in_quote = False
    i = start + 1
    closers = {"{": "}", "(": ")"}
    while i < len(text):
        ch = text[i]
        if ch == '"' and (i == 0 or text[i - 1] != "\\"):
            in_quote = not in_quote
        elif not in_quote:
            if ch in closers:
                stack.append(closers[ch])
            elif stack and ch == stack[-1]:
                stack.pop()
                if not stack:
                    return i
        i += 1
    raise ValueError("Unbalanced BibTeX entry delimiters")


def _iter_bib_entries(text: str) -> list[tuple[str, str]]:
    """Yield (entry_type, body) for each @entry with balanced delimiters."""
    entries: list[tuple[str, str]] = []
    pattern = re.compile(r"@\s*([A-Za-z]+)\s*([{(])")
    pos = 0
    while True:
        match = pattern.search(text, pos)
        if not match:
            break
        open_ch = match.group(2)
        end = _scan_balanced(text, match.start(2), open_ch)
        entries.append((match.group(1).lower(), text[match.end(2) : end]))
        pos = end + 1
    return entries


def _split_top_level(body: str) -> list[str]:
    parts: list[str] = []
    stack: list[str] = []
    in_quote = False
    closers = {"{": "}", "(": ")"}
    current: list[str] = []
    for i, ch in enumerate(body):
        if ch == '"' and (i == 0 or body[i - 1] != "\\"):
            in_quote = not in_quote
            current.append(ch)
        elif not in_quote and ch in closers:
            stack.append(closers[ch])
            current.append(ch)
        elif not in_quote and stack and ch == stack[-1]:
            stack.pop()
            current.append(ch)
        elif not in_quote and not stack and ch == ",":
            parts.append("".join(current))
            current = []
        else:
            current.append(ch)
    if current:
        parts.append("".join(current))
    return parts


def _split_concat(value: str) -> list[str]:
    parts: list[str] = []
    stack: list[str] = []
    in_quote = False
    closers = {"{": "}", "(": ")"}
    current: list[str] = []
    for i, ch in enumerate(value):
        if ch == '"' and (i == 0 or value[i - 1] != "\\"):
            in_quote = not in_quote
            current.append(ch)
        elif not in_quote and ch in closers:
            stack.append(closers[ch])
            current.append(ch)
        elif not in_quote and stack and ch == stack[-1]:
            stack.pop()
            current.append(ch)
        elif not in_quote and not stack and ch == "#":
            parts.append("".join(current))
            current = []
        else:
            current.append(ch)
    parts.append("".join(current))
    return parts


def _clean_bib_part(part: str, macros: dict[str, str], field_name: str) -> str:
    part = part.strip()
    if not part:
        return ""
    if part.startswith("{") and part.endswith("}") and len(part) >= 2:
        part = part[1:-1]
    elif part.startswith('"') and part.endswith('"') and len(part) >= 2:
        part = part[1:-1]
    elif not any(c in part for c in " \t\n"):
        token = part.lower()
        if token in macros:
            return macros[token]
        if field_name == "month" and token in _MONTHS:
            return str(_MONTHS[token])
        return part
    part = part.replace("{", "").replace("}", "")
    part = part.replace("\\&", "&").replace("\\%", "%").replace("\\_", "_")
    part = part.replace("~", " ")
    return re.sub(r"\s+", " ", part).strip()


def _clean_bib_value(raw: str, macros: dict[str, str], field_name: str) -> str:
    joined = "".join(
        _clean_bib_part(p, macros, field_name) for p in _split_concat(raw.strip())
    )
    return re.sub(r"\s+", " ", joined).strip()


def _parse_bib_fields(rest: str, macros: dict[str, str]) -> dict[str, str]:
    fields: dict[str, str] = {}
    for assignment in _split_top_level(rest):
        if "=" not in assignment:
            continue
        name, raw = assignment.split("=", 1)
        name = name.strip().lower()
        if name:
            fields[name] = _clean_bib_value(raw, macros, name)
    return fields


def _bib_recorded_at(
    fields: dict[str, str], recorded_at: str | None
) -> str:
    if recorded_at:
        return _norm_date(recorded_at) or recorded_at
    date = _norm_date(fields.get("date", ""))
    if date:
        return date
    year = (fields.get("year") or "").strip()
    if re.fullmatch(r"\d{4}", year):
        month_raw = (fields.get("month") or "").strip().lower().strip("{}")
        month = _MONTHS.get(month_raw)
        if month is None and month_raw.isdigit() and 1 <= int(month_raw) <= 12:
            month = int(month_raw)
        return f"{year}-{month or 1:02d}-01T00:00:00Z"
    return _FALLBACK_RECORDED_AT


def parse_bibtex(text: str | bytes, recorded_at: str | None = None) -> list[SourceReceipt]:
    """Parse BibTeX text into SourceReceipt records (offline, stdlib only).

    ``source_id`` is the citation key; ``doi`` is normalized when a ``doi``
    field is present. The quote is the ``abstract`` field when available,
    otherwise a synthesized bibliographic string at offset 0.
    """
    if isinstance(text, bytes):
        text = text.decode("utf-8")
    entries = _iter_bib_entries(text)

    macros: dict[str, str] = {}
    for entry_type, body in entries:
        if entry_type == "string" and "=" in body:
            name, raw = body.split("=", 1)
            macros[name.strip().lower()] = _clean_bib_value(raw, macros, "")
    month_macros = {name: str(num) for name, num in _MONTHS.items()}
    macros = {**month_macros, **macros}

    receipts: list[SourceReceipt] = []
    for entry_type, body in entries:
        if entry_type in ("string", "comment", "preamble"):
            continue
        segments = _split_top_level(body)
        if not segments:
            continue
        key = segments[0].strip()
        if not key:
            continue
        fields = _parse_bib_fields(",".join(segments[1:]), macros)
        title = fields.get("title") or key
        doi = normalize_doi(fields.get("doi"))
        authors = "; ".join(
            a.strip()
            for a in re.split(r"\s+and\s+", fields.get("author", ""))
            if a.strip()
        )
        container = (
            fields.get("journal")
            or fields.get("booktitle")
            or fields.get("publisher")
            or ""
        )
        year = fields.get("year") or (fields.get("date") or "")[:4]
        abstract = fields.get("abstract") or ""
        quote = abstract or _synth_quote(
            authors=authors, title=title, container=container, year=year, doi=doi
        )
        receipts.append(
            SourceReceipt(
                source_id=key,
                title=title,
                quote=quote,
                char_start=0,
                char_end=len(quote),
                recorded_at=_bib_recorded_at(fields, recorded_at),
                doi=doi,
            )
        )
    return receipts


# ---------------------------------------------------------------------------
# Crossref / Retraction Watch JSON
# ---------------------------------------------------------------------------

_PUBLISHED_KEYS = (
    "published",
    "issued",
    "published-online",
    "published-print",
    "created",
    "indexed",
)


def _looks_like_work(node: dict[str, Any]) -> bool:
    if "DOI" in node:
        return True
    title = node.get("title")
    if isinstance(title, list):
        return True
    return "issued" in node or "publisher" in node or "container-title" in node


def _extract_works(data: Any) -> list[dict[str, Any]]:
    works: list[dict[str, Any]] = []

    def collect(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                collect(item)
        elif isinstance(node, dict):
            if isinstance(node.get("message"), dict):
                collect(node["message"])
                return
            if isinstance(node.get("items"), list) and not _looks_like_work(node):
                collect(node["items"])
                return
            for key in ("records", "data", "results", "works"):
                if isinstance(node.get(key), list) and not _looks_like_work(node):
                    collect(node[key])
                    return
            if _looks_like_work(node):
                works.append(node)

    collect(data)
    return works


def _extract_records(data: Any) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []

    def collect(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                collect(item)
        elif isinstance(node, dict):
            if isinstance(node.get("message"), dict):
                collect(node["message"])
                return
            if _looks_like_work(node):
                return
            for key in ("records", "items", "data", "results", "works"):
                if isinstance(node.get(key), list):
                    collect(node[key])
                    return
            records.append(node)

    collect(data)
    return records


def _work_title(work: dict[str, Any]) -> str:
    title = work.get("title")
    if isinstance(title, list):
        for item in title:
            if str(item).strip():
                return _clean_text(str(item))
        return ""
    return _clean_text(str(title or ""))


def _work_authors(work: dict[str, Any]) -> str:
    names: list[str] = []
    for author in work.get("author") or []:
        if not isinstance(author, dict):
            continue
        family = str(author.get("family") or "").strip()
        given = str(author.get("given") or "").strip()
        name = str(author.get("name") or "").strip()
        if family:
            names.append(f"{family}, {given}".strip(", "))
        elif name:
            names.append(name)
    return "; ".join(names)


def _relation_entries(work: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    relation = work.get("relation")
    if not isinstance(relation, dict):
        return []
    raw = relation.get(kind)
    if raw is None:
        return []
    if isinstance(raw, dict):
        return [raw]
    return [r for r in raw if isinstance(r, dict)] if isinstance(raw, list) else []


def _entry_doi(entry: dict[str, Any]) -> str | None:
    for key in ("id", "DOI", "doi"):
        if entry.get(key):
            normalized = normalize_doi(str(entry[key]))
            if normalized:
                return normalized
    return None


def _update_entries(work: dict[str, Any]) -> list[dict[str, Any]]:
    raw = work.get("update-to")
    if isinstance(raw, dict):
        return [raw]
    if isinstance(raw, list):
        return [r for r in raw if isinstance(r, dict)]
    return []


def _is_retraction_update(entry: dict[str, Any]) -> bool:
    return "retract" in str(entry.get("type", "")).lower()


def _notices_from_work(work: dict[str, Any]) -> list[RetractionNotice]:
    doi = normalize_doi(str(work.get("DOI") or work.get("doi") or ""))
    title = _work_title(work)
    notices: list[RetractionNotice] = []
    for entry in _relation_entries(work, "is-retraction-of"):
        target = _entry_doi(entry)
        if target:
            notices.append(
                RetractionNotice(
                    doi=target,
                    notice_doi=doi,
                    retracted_at=_first_date(work, _PUBLISHED_KEYS),
                    reason=title or f"Retraction notice {doi}",
                )
            )
    for entry in _relation_entries(work, "has-retraction"):
        notice_doi = _entry_doi(entry)
        if doi:
            notices.append(
                RetractionNotice(
                    doi=doi,
                    notice_doi=notice_doi,
                    retracted_at=_norm_date(entry.get("asserted"))
                    or _first_date(work, ("updated",)),
                    reason=f"Retraction notice {notice_doi}" if notice_doi else "Retraction",
                )
            )
    for entry in _update_entries(work):
        if _is_retraction_update(entry) and doi:
            notice_doi = normalize_doi(str(entry.get("DOI") or entry.get("doi") or ""))
            notices.append(
                RetractionNotice(
                    doi=doi,
                    notice_doi=notice_doi,
                    retracted_at=_norm_date(entry.get("updated") or entry.get("date-time")),
                    reason=(
                        f"Retracted by notice DOI {notice_doi}"
                        if notice_doi
                        else "Retracted (Crossref update-to retraction)"
                    ),
                )
            )
    return notices


def _work_retraction(
    work: dict[str, Any],
) -> tuple[str | None, str | None, str] | None:
    """Return (notice_doi, retracted_at, reason) if this work is retracted."""
    for notice in _notices_from_work(work):
        # has-retraction / update-to notices target this work's own DOI.
        if notice.doi == normalize_doi(str(work.get("DOI") or work.get("doi") or "")):
            return notice.notice_doi, notice.retracted_at, notice.reason
    return None


def parse_crossref_json(
    payload: str | bytes | Any, recorded_at: str | None = None
) -> list[SourceReceipt]:
    """Parse Crossref work JSON (single work, ``message``, or ``items`` feed).

    Works carrying an ``update-to`` retraction (or ``has-retraction``
    relation) are returned already flagged ``retracted``. A retraction
    notice work itself (``is-retraction-of``) is imported as an active
    receipt under its own DOI; use :func:`extract_retraction_notices` to
    target the retracted article.
    """
    data = _coerce_json(payload)
    receipts: list[SourceReceipt] = []
    for work in _extract_works(data):
        doi = normalize_doi(str(work.get("DOI") or work.get("doi") or ""))
        title = _work_title(work) or doi or "Untitled Crossref work"
        retraction = _work_retraction(work)
        retracted_at = retraction[1] if retraction else None
        base_date = _first_date(work, _PUBLISHED_KEYS)
        effective_recorded = (
            (_norm_date(recorded_at) or recorded_at)
            if recorded_at
            else (base_date or retracted_at or _FALLBACK_RECORDED_AT)
        )
        abstract = _clean_text(str(work.get("abstract") or ""))
        if abstract.lower().startswith("abstract"):
            abstract = abstract[len("abstract") :].strip()
        container_raw = work.get("container-title")
        container = ""
        if isinstance(container_raw, list) and container_raw:
            container = _clean_text(str(container_raw[0]))
        elif container_raw:
            container = _clean_text(str(container_raw))
        if not container:
            container = _clean_text(str(work.get("publisher") or ""))
        year = effective_recorded[:4] if effective_recorded[:4].isdigit() else ""
        quote = abstract or _synth_quote(
            authors=_work_authors(work),
            title=title,
            container=container,
            year=year,
            doi=doi,
        )
        source_id = f"doi:{doi}" if doi else _slug_source_id(title, f"{title}|{effective_recorded}")
        receipts.append(
            SourceReceipt(
                source_id=source_id,
                title=title,
                quote=quote,
                char_start=0,
                char_end=len(quote),
                recorded_at=effective_recorded,
                retracted=retraction is not None,
                retracted_at=retracted_at if retraction else None,
                retraction_reason=retraction[2] if retraction else None,
                doi=doi,
            )
        )
    return receipts


def _norm_record_keys(record: dict[str, Any]) -> dict[str, Any]:
    normalized: dict[str, Any] = {}
    for key, value in record.items():
        norm = re.sub(r"[^a-z0-9]+", "_", str(key).lower()).strip("_")
        normalized[norm] = value
    return normalized


_TARGET_DOI_KEYS = (
    "doi_of_retracted_article",
    "dois_of_retracted_article",
    "retracted_article_doi",
    "retracted_doi",
    "article_doi",
    "original_article_doi",
    "doi_of_original_article",
    "target_doi",
    "original_doi",
)
_NOTICE_DOI_KEYS = (
    "doi_of_retraction_notice",
    "retraction_notice_doi",
    "retraction_doi",
    "notice_doi",
    "retracting_doi",
)
_RETRACTION_DATE_KEYS = (
    "retraction_date",
    "date_of_retraction",
    "retraction_notice_date",
    "retracted_at",
)
_REASON_KEYS = ("reason_for_retraction", "retraction_reason", "reason")
_TITLE_KEYS = ("retraction_notice_title", "title_of_retraction_notice", "title")


def _find_dois(value: Any) -> list[str]:
    if value is None:
        return []
    found = re.findall(r"10\.\d{4,9}/[^\s,;\"'<>]+", str(value))
    dois = [normalize_doi(d) for d in found]
    if not dois:
        single = normalize_doi(str(value))
        if single:
            dois = [single]
    return [d for d in dois if d]


def _notices_from_record(record: dict[str, Any]) -> list[RetractionNotice]:
    norm = _norm_record_keys(record)
    targets: list[str] = []
    for key in _TARGET_DOI_KEYS:
        if key in norm:
            targets = _find_dois(norm[key])
            break
    notice_doi: str | None = None
    for key in _NOTICE_DOI_KEYS:
        if key in norm:
            found = _find_dois(norm[key])
            notice_doi = found[0] if found else None
            break
    retracted_at = _first_date(norm, _RETRACTION_DATE_KEYS) or _norm_date(
        norm.get("retraction_date")
    )
    if not targets:
        has_retraction_context = notice_doi is not None or retracted_at is not None or any(
            "retract" in key for key in norm
        )
        if has_retraction_context and norm.get("doi"):
            targets = _find_dois(norm["doi"])
    if not targets:
        return []
    reason = ""
    for key in _REASON_KEYS:
        if norm.get(key):
            reason = str(norm[key]).strip()
            break
    if not reason:
        for key in _TITLE_KEYS:
            if norm.get(key):
                reason = str(norm[key]).strip()
                break
    if not reason:
        reason = f"Retraction notice {notice_doi}" if notice_doi else "Retracted (Retraction Watch)"
    return [
        RetractionNotice(
            doi=target,
            notice_doi=notice_doi,
            retracted_at=retracted_at,
            reason=reason,
        )
        for target in targets
    ]


def _receipt_from_record(
    record: dict[str, Any], notice: RetractionNotice, recorded_at: str | None
) -> SourceReceipt:
    norm = _norm_record_keys(record)
    title = ""
    for key in _TITLE_KEYS:
        if norm.get(key):
            title = _clean_text(str(norm[key]))
            break
    title = title or f"Retraction Watch record for DOI {notice.doi}"
    effective_recorded = (
        (_norm_date(recorded_at) or recorded_at)
        if recorded_at
        else (
            _first_date(
                norm,
                ("publication_date", "creation_date", "published", "issued"),
            )
            or notice.retracted_at
            or _FALLBACK_RECORDED_AT
        )
    )
    quote = _synth_quote(
        title=title,
        doi=notice.doi,
        extra=(
            f"Retraction notice DOI: {notice.notice_doi}" if notice.notice_doi else ""
        ),
    )
    return SourceReceipt(
        source_id=f"doi:{notice.doi}",
        title=title,
        quote=quote,
        char_start=0,
        char_end=len(quote),
        recorded_at=effective_recorded,
        retracted=True,
        retracted_at=notice.retracted_at,
        retraction_reason=notice.reason,
        doi=notice.doi,
    )


def parse_retraction_watch_json(
    payload: str | bytes | Any,
) -> list[RetractionNotice]:
    """Extract retraction notices from Retraction Watch style JSON records."""
    return extract_retraction_notices(payload)


def extract_retraction_notices(payload: str | bytes | Any) -> list[RetractionNotice]:
    """Extract retraction notices from Crossref works and/or RW flat records."""
    data = _coerce_json(payload)
    notices: list[RetractionNotice] = []
    seen: set[tuple[str, str | None, str | None]] = set()

    def add(notice: RetractionNotice) -> None:
        if not notice.doi:
            return
        key = (notice.doi, notice.notice_doi, notice.retracted_at)
        if key not in seen:
            seen.add(key)
            notices.append(notice)

    for work in _extract_works(data):
        for notice in _notices_from_work(work):
            add(notice)
    for record in _extract_records(data):
        for notice in _notices_from_record(record):
            add(notice)
    return notices


def _parse_retraction_watch(
    payload: str | bytes | Any, recorded_at: str | None
) -> tuple[list[SourceReceipt], list[RetractionNotice]]:
    data = _coerce_json(payload)
    notices = extract_retraction_notices(data)
    receipts: list[SourceReceipt] = []
    seen_targets: set[str] = set()
    for record in _extract_records(data):
        for notice in _notices_from_record(record):
            if notice.doi in seen_targets:
                continue
            seen_targets.add(notice.doi)
            receipts.append(_receipt_from_record(record, notice, recorded_at))
    return receipts, notices


# ---------------------------------------------------------------------------
# Court import + ATMS retraction propagation
# ---------------------------------------------------------------------------


def _ingest_receipt(court: EvidenceCourt, receipt: SourceReceipt) -> None:
    intent = ActionIntent.create(
        "ingest", receipt.source_id, {"receipt": receipt.to_dict(), "assertions": []},
        receipt.recorded_at,
    )
    court.ingest(receipt, [], intent=intent)


def import_receipts(
    court: EvidenceCourt, receipts: list[SourceReceipt]
) -> list[SourceReceipt]:
    """Ingest receipts, deduplicating by source_id and preserving retractions.

    Re-importing a previously retracted source without retraction metadata
    never resurrects it: existing retraction state is merged onto the
    incoming receipt before ingest.
    """
    batch: dict[str, SourceReceipt] = {}
    for receipt in receipts:
        existing = batch.get(receipt.source_id)
        if existing is None:
            batch[receipt.source_id] = receipt
        else:
            batch[receipt.source_id] = replace(
                existing,
                retracted=existing.retracted or receipt.retracted,
                retracted_at=existing.retracted_at or receipt.retracted_at,
                retraction_reason=existing.retraction_reason
                or receipt.retraction_reason,
                doi=existing.doi or receipt.doi,
            )

    stored = {r.source_id: r for r in court.store.load_receipts()}
    imported: list[SourceReceipt] = []
    for receipt in batch.values():
        current = stored.get(receipt.source_id)
        if current is None:
            _ingest_receipt(court, receipt)
            imported.append(receipt)
            stored[receipt.source_id] = receipt
            continue
        merged = replace(
            current,
            retracted=current.retracted or receipt.retracted,
            retracted_at=current.retracted_at or receipt.retracted_at,
            retraction_reason=current.retraction_reason or receipt.retraction_reason,
            doi=current.doi or receipt.doi,
        )
        if merged != current:
            _ingest_receipt(court, merged)
            stored[receipt.source_id] = merged
        imported.append(stored[receipt.source_id])
    return imported


def apply_retraction_notices(
    court: EvidenceCourt, notices: list[RetractionNotice]
) -> list[str]:
    """Trigger ATMS retraction for every stored receipt matching a notice DOI."""
    by_doi: dict[str, list[SourceReceipt]] = {}
    for receipt in court.store.load_receipts():
        if receipt.doi:
            by_doi.setdefault(receipt.doi, []).append(receipt)

    retracted_ids: list[str] = []
    for notice in notices:
        for receipt in by_doi.get(notice.doi, []):
            if receipt.retracted or receipt.source_id in retracted_ids:
                continue
            reason = notice.reason or (
                f"Retraction notice {notice.notice_doi}"
                if notice.notice_doi
                else "Retracted"
            )
            if notice.notice_doi and notice.notice_doi not in reason:
                reason = f"{reason} (notice DOI: {notice.notice_doi})"
            retracted_at = notice.retracted_at or _FALLBACK_RECORDED_AT
            payload = {
                "source_id": receipt.source_id,
                "retracted_at": retracted_at,
                "reason": reason,
            }
            intent = ActionIntent.create(
                "revise", receipt.source_id, payload, retracted_at
            )
            court.revise(receipt.source_id, retracted_at, reason, intent=intent)
            retracted_ids.append(receipt.source_id)
    return retracted_ids


def import_bibtex(
    court: EvidenceCourt, text: str | bytes, recorded_at: str | None = None
) -> ImportResult:
    """Parse BibTeX and ingest the receipts (no assertions) into ``court``."""
    receipts = import_receipts(court, parse_bibtex(text, recorded_at=recorded_at))
    return ImportResult(receipts=receipts)


def import_crossref_json(
    court: EvidenceCourt,
    payload: str | bytes | Any,
    recorded_at: str | None = None,
) -> ImportResult:
    """Parse Crossref JSON, ingest receipts, and retract DOI targets via ATMS."""
    receipts = import_receipts(
        court, parse_crossref_json(payload, recorded_at=recorded_at)
    )
    notices = extract_retraction_notices(payload)
    retracted = apply_retraction_notices(court, notices)
    return ImportResult(receipts=receipts, notices=notices, retracted_source_ids=retracted)


def import_retraction_watch_json(
    court: EvidenceCourt,
    payload: str | bytes | Any,
    recorded_at: str | None = None,
) -> ImportResult:
    """Ingest Retraction Watch records and retract matching DOIs via ATMS."""
    raw_receipts, notices = _parse_retraction_watch(payload, recorded_at)
    receipts = import_receipts(court, raw_receipts)
    retracted = apply_retraction_notices(court, notices)
    return ImportResult(receipts=receipts, notices=notices, retracted_source_ids=retracted)
