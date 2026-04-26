# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
Pre-1.0, breaking changes between minors are allowed but documented here.

## [Unreleased]

### Added

- Project skeleton: `pyproject.toml` (hatchling, MIT, Python 3.11+), `src/` layout, Typer CLI with placeholder subcommands (`daemon`, `setup`, `mcp`, `diagnose`, `reset-cook`, `rotate-ntfy-topic`), GitHub Actions CI matrix on macOS + Ubuntu × Python 3.11/3.12/3.13.
- SQLite persistence layer: schema v1 (probes, cooks, samples with `(probe_serial, session_id, sequence_number)` PK, events, notification_dedup, meta), forward-only migration framework with synthetic v0→v1 verification test, downgrade refusal (`SchemaTooNewError`), connection PRAGMAs (`journal_mode=WAL`, `synchronous=NORMAL`, `foreign_keys=ON`, `busy_timeout=5000`, `temp_store=MEMORY`), multi-event commit boundary (`record_sample_with_events` writes sample + events + dedup atomically with `INSERT OR IGNORE` on sample so duplicates can't swallow the bundled events), bounded retention prune (5,000-row batches, async-yield between batches).
- BLE daemon: long-running asyncio service holding per-probe GATT connections via `bleak-retry-connector.establish_connection` (service-cache reuse, BlueZ-flake-aware retry); module-level `asyncio.Lock` serialises the connect phase across supervisors. Cook segmenter + bounded sample pipeline (drops-oldest under backpressure) write to SQLite via `record_sample_with_events`. SIGTERM/INT graceful shutdown (Lynn Root pattern), SIGHUP applies the hot-reloadable config subset and logs ignored restart-only fields. Includes a minimal `tests/fakes/ble.py` mock (`MockBleakScanner`/`MockBleakClient`/`fake_establish_connection`) that U8 will generalise. **Bootstrap fix**: state transitions to `connected` before `read_session_information` so write_uart's gate doesn't deadlock its own bootstrap. **Scope-creep fix**: scheduled discovery dispatch tasks held in a strong-ref set so they cannot be garbage-collected mid-flight.
- BLE protocol layer: pure-Python parsers (25-byte advertisement with vendor `0x09C7`, 13-byte T1-T8 unpacker ported from `legrego/homeassistant-combustion`, 7-byte prediction status with `PredictionState`/`PredictionMode`/`PredictionType` enums using iOS SDK naming, 22-byte high/low alarm arrays, Probe Status notification) and UART command encoders (`Set Prediction (0x05)`, `Set Probe High/Low Alarms (0x0B)`, `Read Session Information (0x03)`) with CRC-16-CCITT-FALSE over the 6-byte probe-direct frame header. Encoders hard-reject out-of-range inputs (`set_target` outside [0, 110] °C, `set_alarms` outside [-20, 250] °C) with `OutOfRangeError` instead of silently clamping (ADV-3 from the deepening pass). Synthetic fixtures use the `MEAT_FIXTURE_SANITIZED_V1` magic header and `00 11 22 33` placeholder probe serial per SEC-3.

[Unreleased]: https://github.com/harryguinness/meat-MCP/compare/HEAD
