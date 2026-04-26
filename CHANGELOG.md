# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
Pre-1.0, breaking changes between minors are allowed but documented here.

## [Unreleased]

### Added

- Project skeleton: `pyproject.toml` (hatchling, MIT, Python 3.11+), `src/` layout, Typer CLI with placeholder subcommands (`daemon`, `setup`, `mcp`, `diagnose`, `reset-cook`, `rotate-ntfy-topic`), GitHub Actions CI matrix on macOS + Ubuntu × Python 3.11/3.12/3.13.
- SQLite persistence layer: schema v1 (probes, cooks, samples with `(probe_serial, session_id, sequence_number)` PK, events, notification_dedup, meta), forward-only migration framework with synthetic v0→v1 verification test, downgrade refusal (`SchemaTooNewError`), connection PRAGMAs (`journal_mode=WAL`, `synchronous=NORMAL`, `foreign_keys=ON`, `busy_timeout=5000`, `temp_store=MEMORY`), multi-event commit boundary (`record_sample_with_events` writes sample + events + dedup atomically with `INSERT OR IGNORE` on sample so duplicates can't swallow the bundled events), bounded retention prune (5,000-row batches, async-yield between batches).

[Unreleased]: https://github.com/harryguinness/meat-MCP/compare/HEAD
