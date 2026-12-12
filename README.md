<p align="center">
  <img src="assets/logo.png" width="220" alt="Fact or Fiction mascot" />
</p>

<h1 align="center">Fact or Fiction</h1>

<p align="center"><em>Facts have receipts. Beliefs have a history.</em></p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-blue.svg" alt="MIT License" /></a>
  <a href="https://github.com/himanshu5trpth/fact-or-fiction/releases"><img src="https://img.shields.io/badge/Release-v0.1.0-indigo.svg" alt="Release v0.1.0" /></a>
  <a href="plugin.json"><img src="https://img.shields.io/badge/Platforms-Claude%20%7C%20Antigravity%20%7C%20Codex%20%7C%20CLI-22c55e.svg" alt="Supported Platforms" /></a>
  <a href=".github/workflows/ci.yml"><img src="https://github.com/himanshu5trpth/fact-or-fiction/actions/workflows/ci.yml/badge.svg" alt="CI Status" /></a>
</p>

**Fact or Fiction** (`fof`) is a zero-dependency neurosymbolic provenance and belief revision engine for AI agents and researchers. It anchors every extracted claim to an immutable SHA-256 source span, judges apparent disagreements in a **Contradiction Court**, and performs surgical **ATMS + 4-valued Belnap** belief revision when a paper, dataset, or preprint is retracted.

## Why it matters and who benefits

Modern agent workflows and literature reviews often collapse when two sources appear to disagree: either everything gets marked contradictory, or a single retracted preprint poisons unrelated conclusions. **Fact or Fiction** keeps beliefs auditable and localized:

- **Researchers and systematic reviewers**: Separate genuine contradictions from unit mismatches (`120 ms` vs `0.12 s`) and disjoint study cohorts (`pediatric-cohort` vs `geriatric-cohort`), then excise retracted preprints cleanly.
- **Agent and RAG engineers**: Enforce a read-only default with digest-bound `ActionIntent` gates, SQLite WAL audit logs, and canonical JSON-LD exports.
- **Students and fact-checkers**: Inspect bitemporal timelines (`valid_at`, `known_at`) to see what was supported, what was contested, and which receipt backed each claim at any date.

## How it works

<p align="center">
  <img src="assets/overview.png" width="880" alt="Fact or Fiction quick overview" />
</p>

## See it run

<p align="center">
  <img src="assets/demo.gif" width="880" alt="Fact or Fiction terminal and HTML dossier walkthrough" />
</p>

Full terminal transcript: [assets/demo-transcript.txt](assets/demo-transcript.txt).

## Platform packages

| Host / Surface | Entry Point | Discovery Manifest | Transport |
|---|---|---|---|
| **Claude Code** | `/fof` | `.claude-plugin/plugin.json`, `.claude-plugin/marketplace.json` | Skill + MCP 2026 |
| **Antigravity** | `/fof` | `.agents/plugins/marketplace.json`, `plugin.json` | Skill + MCP 2026 |
| **ChatGPT / Codex** | `fof` / `SKILL.md` | `skills/fof/SKILL.md`, `plugin.json` | CLI + JSON-LD |
| **Terminal (POSIX / Windows)** | `./fof` / `fof.cmd` | `pyproject.toml` | Stdlib Python 3.11+ |

## Install

### Claude Code

```bash
claude plugin marketplace add himanshu5trpth/fact-or-fiction
claude plugin install fact-or-fiction@fact-or-fiction-marketplace
```

### Antigravity

```bash
antigravity plugin marketplace add himanshu5trpth/fact-or-fiction
antigravity plugin install fact-or-fiction
```

### ChatGPT / Codex

```bash
git clone https://github.com/himanshu5trpth/fact-or-fiction.git
cd fact-or-fiction
./fof doctor
```

### Local pip or direct ZIP

```bash
# Editable local install (Python 3.11+, zero mandatory runtime dependencies)
pip install -e .
fof --help
```

Or download the repository ZIP from GitHub, extract it, and run `./fof doctor` (Linux/macOS) or `fof.cmd doctor` (Windows).

## Quick start

```bash
# 1. Check runtime health and SQLite WAL readiness
fof --no-color doctor

# 2. Run the 3-paper demo (Pair A reconciles via SI units + scope; Pair B is CONTESTED)
fof --no-color demo

# 3. Perform ATMS belief surgery to excise the retracted preprint
fof --no-color demo --retract

# 4. Generate the dark-mode interactive HTML Bitemporal Evidence Court Dossier
fof --format html --output dossier.html demo --retract

# 5. Query bitemporal history as-of a specific world-time and system-time
fof timeline --valid-at 2024-08-01T00:00:00Z --known-at 2024-09-01T00:00:00Z
```

## Detailed workflow

<p align="center">
  <img src="assets/architecture.png" width="920" alt="Fact or Fiction full component architecture" />
</p>

1. **Receipt Required (`ingest`)**: Every assertion `(subject, predicate, value, unit, cohort, location, valid_from, valid_to, recorded_at)` must carry a `SourceReceipt` with a verified SHA-256 `span_hash` over `source_id|char_start|char_end|quote`. Mutations require a digest-bound `ActionIntent` when `PolicyGuard` is in writable mode.
2. **Contradiction Court (`conflicts`)**: Pairwise comparison runs deterministic SI unit normalization (`ms` to `s`, `%` to `ratio`), Allen interval algebra overlap checks across `[valid_from, valid_to]`, and cohort/location compatibility gating. Disjoint populations resolve as `SCOPE_DISJOINT` rather than false contradictions.
3. **Belief Surgery and Fact Expiry (`revise`)**: Each claim is evaluated under 4-valued Belnap logic (`TRUE`, `FALSE`, `CONTESTED`, `UNKNOWN`) backed by a de Kleer ATMS justification ledger. Retracting or expiring a source invalidates only environments that depend on that assumption, leaving independent conclusions intact.
4. **Source Trail (`timeline`)**: Bitemporal `as-of` queries reconstruct the exact active receipts, nogoods, and Belnap truth values at any `(valid_at, known_at)` coordinate.

## Commands and options

Global flags (accepted before or after any subcommand):

- `--help`, `--version`, `--config <path>`, `--db <path>`
- `--output <path>`, `--format {text,json,jsonld,markdown,html}`
- `--verbose`, `--quiet`, `--dry-run`, `--no-color`

Subcommands:

- `doctor` - Check Python, SQLite WAL, and engine health.
- `demo [--retract]` - Run the 3-paper Contradiction Court fixture.
- `inspect` / `export` - Inspect or export the ledger in `text`, `json`, `jsonld`, `markdown`, or `html`.
- `ingest --input <bundle.json>` - Ingest a receipt and assertions bundle.
- `import --input <file.bib|file.json> [--kind {bibtex,crossref,retraction-watch}]` - Import BibTeX or Crossref/Retraction Watch metadata JSON as immutable `SourceReceipt` records (offline, stdlib only). Receipts carry the normalized DOI, and any DOI with a retraction notice automatically triggers ATMS belief surgery on matching stored sources. `--dry-run` parses without writing.
- `check <subject> [--predicate <pred>]` - Check Belnap state for a claim.
- `conflicts` - Run Contradiction Court across active assertions.
- `revise <source_id> --reason <text> [--at <iso>]` - Retract or expire a source via ATMS surgery.
- `timeline [--valid-at <iso>] [--known-at <iso>]` - Run a bitemporal `as-of` query.
- `verify` - Re-verify all SHA-256 receipt span hashes.
- `mcp` - Start the stdio MCP 2026 JSON-RPC 2.0 server.
- `install-host {claude,antigravity,codex}` - Print host configuration snippet.

## Testing

```bash
python -m unittest discover -s tests -v
```

All tests use Python 3.11+ standard library `unittest` with zero third-party runtime dependencies.

## License

MIT License. Copyright (c) 2026 Himanshu Tripathi. See [LICENSE](LICENSE).
