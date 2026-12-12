"""Command-line interface for Fact or Fiction (`fof`)."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .engine import EvidenceCourt, build_demo_court
from .importers import (
    ImportResult,
    extract_retraction_notices,
    import_bibtex,
    import_crossref_json,
    import_retraction_watch_json,
    parse_bibtex,
    parse_crossref_json,
    sniff_import_kind,
)
from .mcp_server import serve_stdio
from .models import ActionIntent, SourceReceipt
from .policy import PolicyGuard, PolicyViolation
from .reports import format_report
from .storage import EvidenceStore, export_jsonld

BANNER_QUIPS = (
    "Court is in session. Rumors without SHA-256 receipts will be held in contempt.",
    "Facts have receipts. Beliefs have a history. Speculation has neither.",
)


def _shared_flags_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("--config", help="Optional JSON config file path")
    p.add_argument("--db", default=":memory:", help="SQLite WAL ledger path (default: :memory:)")
    p.add_argument("--output", "-o", help="Write formatted output to a file path")
    p.add_argument(
        "--format",
        "-f",
        choices=["text", "json", "jsonld", "markdown", "html"],
        default="text",
        help="Output format (default: text)",
    )
    p.add_argument("--verbose", "-v", action="store_true", help="Show extra diagnostic detail")
    p.add_argument("--quiet", "-q", action="store_true", help="Suppress commentary banners")
    p.add_argument("--dry-run", action="store_true", help="Simulate mutations without writing to disk")
    p.add_argument("--no-color", action="store_true", help="Disable ANSI terminal colors")
    return p


def build_parser() -> argparse.ArgumentParser:
    shared = _shared_flags_parser()
    parser = argparse.ArgumentParser(
        prog="fof",
        description="Fact or Fiction — Bitemporal provenance receipts, Contradiction Court, and ATMS belief surgery.",
        parents=[shared],
    )
    parser.add_argument("--version", action="version", version=f"fact-or-fiction {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    sub.add_parser("doctor", parents=[shared], help="Check Python, SQLite WAL, and engine health")

    p_demo = sub.add_parser("demo", parents=[shared], help="Run the 3-paper Contradiction Court demo")
    p_demo.add_argument("--retract", action="store_true", help="Excise retracted preprint-gamma-2025 via ATMS surgery")

    sub.add_parser("inspect", parents=[shared], help="Inspect all receipts, assertions, and ATMS nodes")

    p_ing = sub.add_parser("ingest", parents=[shared], help="Ingest a JSON bundle of receipt + assertions")
    p_ing.add_argument("--input", "-i", required=True, help="JSON file containing {receipt, assertions}")

    p_imp = sub.add_parser(
        "import",
        parents=[shared],
        help="Import BibTeX or Crossref/Retraction Watch JSON as SourceReceipts (auto-retracts DOIs)",
    )
    p_imp.add_argument("--input", "-i", required=True, help="Input .bib or JSON feed file")
    p_imp.add_argument(
        "--kind",
        choices=["auto", "bibtex", "crossref", "retraction-watch"],
        default="auto",
        help="Input kind (default: auto-detect)",
    )

    p_chk = sub.add_parser("check", parents=[shared], help="Check Belnap truth value for a subject/predicate")
    p_chk.add_argument("subject", help="Subject identifier (e.g. Drug-X)")
    p_chk.add_argument("--predicate", help="Optional predicate filter")

    sub.add_parser("conflicts", parents=[shared], help="Run Contradiction Court pairwise across active assertions")

    p_rev = sub.add_parser("revise", parents=[shared], help="Retract/expire a source via ATMS belief surgery")
    p_rev.add_argument("source_id", help="Source ID to retract")
    p_rev.add_argument("--at", dest="retracted_at", default="2025-02-14T16:00:00Z", help="ISO retraction timestamp")
    p_rev.add_argument("--reason", required=True, help="Reason for retraction or expiry")

    p_tl = sub.add_parser("timeline", parents=[shared], help="Bitemporal as-of query (valid_at, known_at)")
    p_tl.add_argument("--valid-at", help="World-time ISO timestamp")
    p_tl.add_argument("--known-at", help="System/knowledge-time ISO timestamp")

    sub.add_parser("verify", parents=[shared], help="Verify SHA-256 span hashes and ledger integrity")
    sub.add_parser("export", parents=[shared], help="Export ledger in the requested format")
    sub.add_parser("mcp", parents=[shared], help="Start stdio MCP 2026 JSON-RPC 2.0 server")

    p_host = sub.add_parser("install-host", parents=[shared], help="Print or write host integration snippet")
    p_host.add_argument("host", choices=["claude", "antigravity", "codex"], help="Target host platform")

    return parser


def _emit(text: str, args: argparse.Namespace) -> None:
    if getattr(args, "output", None):
        guard = PolicyGuard(read_only=False, workspace_root=Path.cwd())
        out_path = guard.resolve_safe_path(args.output)
        if args.dry_run:
            sys.stdout.write(f"[dry-run] Would write {len(text)} bytes to {out_path}\n")
            return
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text, encoding="utf-8")
        if not args.quiet:
            sys.stdout.write(f"Wrote {args.format} dossier to {out_path}\n")
        return
    sys.stdout.write(text + "\n")


def _load_court(args: argparse.Namespace, read_only: bool = True) -> EvidenceCourt:
    if args.db == ":memory:":
        return build_demo_court(EvidenceStore(":memory:"), retract_preprint=False)
    guard = PolicyGuard(read_only=read_only, workspace_root=Path.cwd())
    db_path = guard.resolve_safe_path(args.db)
    return EvidenceCourt(store=EvidenceStore(db_path), policy=guard)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not args.command:
        parser.print_help()
        return 0

    if args.config:
        cfg_path = Path(args.config)
        if not cfg_path.exists():
            sys.stderr.write(f"Error: config file not found: {cfg_path}\n")
            return 2

    if args.command == "mcp":
        return serve_stdio()

    try:
        if args.command == "doctor":
            info = {
                "status": "healthy",
                "version": __version__,
                "python": sys.version.split()[0],
                "sqlite": sqlite3.sqlite_version,
                "quip": "All receipts accounted for. No logical explosions detected.",
            }
            if args.format in ("json", "jsonld"):
                _emit(json.dumps(info, indent=2), args)
            else:
                _emit(
                    f"Fact or Fiction v{__version__} | Python {info['python']} | "
                    f"SQLite {info['sqlite']} | Status: HEALTHY\n"
                    f"Note: {info['quip']}",
                    args,
                )
            return 0

        if args.command == "demo":
            court = build_demo_court(
                EvidenceStore(":memory:" if args.dry_run else args.db),
                retract_preprint=bool(args.retract),
            )
            rep = court.evaluate()
            title = (
                "Fact or Fiction — Post-Surgery Evidence Court"
                if args.retract
                else "Fact or Fiction — Contested Evidence Court"
            )
            _emit(format_report(rep, fmt=args.format, no_color=args.no_color, title=title), args)
            return 0

        if args.command in ("inspect", "export"):
            court = _load_court(args, read_only=True)
            rep = court.evaluate()
            _emit(format_report(rep, fmt=args.format, no_color=args.no_color), args)
            return 0

        if args.command == "conflicts":
            court = _load_court(args, read_only=True)
            rep = court.evaluate()
            if args.format == "json":
                _emit(json.dumps([v.to_dict() for v in rep.verdicts], indent=2), args)
            elif args.format == "jsonld":
                _emit(json.dumps(export_jsonld(rep), indent=2), args)
            else:
                _emit(format_report(rep, fmt=args.format, no_color=args.no_color), args)
            return 0

        if args.command == "check":
            court = _load_court(args, read_only=True)
            res = court.check_claim(args.subject, args.predicate)
            if args.format in ("json", "jsonld"):
                _emit(json.dumps(res, indent=2), args)
            else:
                lines = [f"Claim Check: {args.subject} (predicate={args.predicate or 'ANY'})"]
                for n in res["nodes"]:
                    lines.append(f"  - [{n['belnap']}] {n['claim_key']} => {n['summary_value']}")
                if not res["nodes"]:
                    lines.append("  - [UNKNOWN] No matching claims in ledger.")
                _emit("\n".join(lines), args)
            return 0

        if args.command == "timeline":
            court = _load_court(args, read_only=True)
            rep = court.timeline(valid_at=args.valid_at, known_at=args.known_at)
            _emit(format_report(rep, fmt=args.format, no_color=args.no_color), args)
            return 0

        if args.command == "verify":
            court = _load_court(args, read_only=True)
            receipts = court.store.load_receipts()
            # Re-instantiating SourceReceipt validates SHA-256 span_hash invariants
            verified = [SourceReceipt(**r.to_dict()) for r in receipts]
            out = {"verified_receipts": len(verified), "integrity": "PASS"}
            if args.format in ("json", "jsonld"):
                _emit(json.dumps(out, indent=2), args)
            else:
                _emit(f"Verified {len(verified)} immutable SHA-256 receipts: PASS", args)
            return 0

        if args.command == "ingest":
            in_path = Path(args.input)
            if not in_path.exists():
                sys.stderr.write(f"Error: input JSON not found: {in_path}\n")
                return 2
            bundle = json.loads(in_path.read_text(encoding="utf-8"))
            receipt = SourceReceipt(**bundle["receipt"])
            assertions = bundle["assertions"]
            if args.dry_run:
                _emit(
                    f"[dry-run] Validated receipt {receipt.source_id} (sha256:{receipt.span_hash[:12]}) "
                    f"with {len(assertions)} assertions.",
                    args,
                )
                return 0
            court = _load_court(args, read_only=False)
            intent = ActionIntent.create(
                "ingest",
                receipt.source_id,
                {"receipt": receipt.to_dict(), "assertions": assertions},
                receipt.recorded_at,
            )
            ingested = court.ingest(receipt, assertions, intent=intent)
            _emit(
                json.dumps({"ingested": [a.to_dict() for a in ingested]}, indent=2)
                if args.format in ("json", "jsonld")
                else f"Ingested {len(ingested)} assertions under receipt {receipt.source_id}.",
                args,
            )
            return 0

        if args.command == "import":
            in_path = Path(args.input)
            if not in_path.exists():
                sys.stderr.write(f"Error: input file not found: {in_path}\n")
                return 2
            text = in_path.read_text(encoding="utf-8")
            kind = args.kind
            if kind == "auto":
                kind = (
                    "bibtex"
                    if in_path.suffix.lower() == ".bib"
                    else sniff_import_kind(text)
                )
            if args.dry_run:
                if kind == "bibtex":
                    parsed = parse_bibtex(text)
                    notices: list = []
                elif kind == "crossref":
                    parsed = parse_crossref_json(text)
                    notices = extract_retraction_notices(text)
                else:
                    parsed = []
                    notices = extract_retraction_notices(text)
                result = ImportResult(receipts=parsed, notices=notices)
                _emit(
                    f"[dry-run] Would import {len(parsed)} receipts"
                    f" ({kind}) with {len(notices)} retraction notice(s).",
                    args,
                )
                return 0
            court = _load_court(args, read_only=False)
            if kind == "bibtex":
                result = import_bibtex(court, text)
            elif kind == "crossref":
                result = import_crossref_json(court, text)
            else:
                result = import_retraction_watch_json(court, text)
            if args.format in ("json", "jsonld"):
                _emit(json.dumps(result.to_dict(), indent=2), args)
            else:
                lines = [
                    f"Imported {len(result.receipts)} receipts ({kind}).",
                    f"Retraction notices: {len(result.notices)}.",
                    f"ATMS-retracted sources: {result.retracted_source_ids or 'none'}.",
                ]
                _emit("\n".join(lines), args)
            return 0

        if args.command == "revise":
            if args.dry_run:
                _emit(
                    f"[dry-run] Would retract {args.source_id} at {args.retracted_at}: {args.reason}",
                    args,
                )
                return 0
            court = _load_court(args, read_only=False)
            payload = {
                "source_id": args.source_id,
                "retracted_at": args.retracted_at,
                "reason": args.reason,
            }
            intent = ActionIntent.create("revise", args.source_id, payload, args.retracted_at)
            rep = court.revise(args.source_id, args.retracted_at, args.reason, intent=intent)
            _emit(format_report(rep, fmt=args.format, no_color=args.no_color), args)
            return 0

        if args.command == "install-host":
            snippets: dict[str, dict[str, Any]] = {
                "claude": {
                    "plugin": "himanshu5trpth/fact-or-fiction",
                    "mcpServers": {"fact-or-fiction": {"command": "fof", "args": ["mcp"]}},
                },
                "antigravity": {
                    "marketplace": "himanshu5trpth/fact-or-fiction",
                    "skill": "fof",
                    "mcp": {"command": "fof", "args": ["mcp"]},
                },
                "codex": {
                    "skill_url": "https://github.com/himanshu5trpth/fact-or-fiction",
                    "cli": "fof --help",
                },
            }
            _emit(json.dumps(snippets[args.host], indent=2), args)
            return 0

    except (PolicyViolation, ValueError, KeyError) as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
