# Architecture

This document explains the structural decisions a contributor or curious user
needs to know before reading the code. It is intentionally short — the
authoritative record is the planning document at
[`docs/plans/2026-04-26-001-feat-meat-mcp-v01-monitor-plan.md`](plans/2026-04-26-001-feat-meat-mcp-v01-monitor-plan.md).

## Two-process topology

`meat-mcp` runs as two processes:

```text
Combustion probe ──BLE──► daemon ──Unix socket──► mcp ──stdio──► Claude
```

- The **daemon** owns the BLE radio, the SQLite database, the notification
  dispatcher, and the in-memory snapshot cache. It is long-lived — it
  survives Claude restarts so push alerts keep firing during unattended
  cooks.
- The **MCP server** is a thin stdio process spawned per Claude session by
  Claude Desktop / Claude Code (via the snippets `meat-mcp setup` prints).
  It owns no probe state. It calls the daemon over a local Unix socket and
  surfaces the result to Claude as MCP tools.

**Why not one process?** An in-process design (Claude → MCP-with-lifespan →
BLE) couples cook lifecycle to Claude session lifecycle. If Claude restarts,
the BLE supervisors restart, you miss notifications, dedup state is lost.
The two-process design is what makes "ntfy alert during an overnight cook
even if Claude isn't open" actually work.

The Unix socket is the only IPC boundary. JSON one-line-per-request, mode
`0600`, parent dir `0700`, peer-UID checked on every accept
(`SO_PEERCRED` on Linux, `LOCAL_PEERCRED` + `LOCAL_PEEREPID` on macOS). Same-UID
local processes are the trust boundary; cross-UID, sandbox escape, and
compromised-user scenarios are explicitly out of scope.

## Daemon ↔ MCP boundary failure modes

The boundary's failure modes are spec, not implementation detail:

- **Bounded startup wait.** First-ever-connect failures retry up to 10s
  (250ms backoff) so an MCP spawned just before the daemon is ready can
  succeed. Subsequent in-session failures fail fast (one retry, then
  `daemon_unreachable`). Tunable via `MEAT_MCP_STARTUP_WAIT_SECONDS`.
- **Lifespan never blocks on the daemon.** `MeatMCPServer._lifespan`
  constructs an unconnected `DaemonSocketClient`; the bounded wait happens
  lazily on the first tool call. A missing daemon surfaces as a structured
  tool error (with a hint to run `meat-mcp daemon`), not as an MCP server
  crash before `initialize` completes.
- **Stale-socket reclaim** is gated on PID-file ownership, not on the
  socket file alone. Daemon startup acquires `daemon.pid` via
  `O_CREAT|O_EXCL`; if the file exists, it reads the PID, runs
  `kill(pid, 0)`, and either refuses (live process) or atomically replaces
  the PID file (dead process). Only after PID-file ownership does it probe
  the socket: if no live listener answers within 200ms, `os.unlink` and
  rebind.
- **RPC timeouts.** 5s for read tools (`list_probes`, `get_status`,
  `diagnose`), 15s for write tools (`set_target`, `set_alarms`,
  `reset_cook`). Exceeded → `daemon_timeout`.
- **Connection-loss policy.** Dropped socket mid-call → MCP client retries
  once, then surfaces `daemon_unreachable`. No silent partial state.
- **Resource caps in the daemon.** 64 KB max line, 8 concurrent connections
  (9th gets `too_many_connections`), 100 req/s sliding window per
  connection, close after 10 consecutive parse failures.
- **Error code taxonomy.** Stable strings used by both daemon and MCP:
  `daemon_unreachable`, `daemon_timeout`, `daemon_protocol_error`,
  `probe_disconnected`, `unknown_probe`, `write_disabled`, `out_of_range`,
  `rate_limited`, `request_too_large`, `too_many_connections`.
- **Cross-process log correlation.** Every JSON-line `id` is propagated
  to structlog as `request_id` on both sides via
  `bind_contextvars`. Bug reports include both log streams; the matching
  `request_id` stitches them.

The protocol is versioned in the SQLite `meta` table as
`socket_protocol_version = 1` and frozen for the v0.1.x line. Future bumps
will negotiate at connect.

## GATT-when-active, advertisement-when-idle

Holding a GATT connection drains probe battery. So the per-probe supervisor
holds GATT only when the probe's `PredictionState` is in an active set
(`PROBE_INSERTED`, `COOKING`, `PREDICTING`, `REMOVAL_PREDICTION_DONE`),
and drops to advertisement-only after `not_inserted_close_seconds` (default
300) of `PROBE_NOT_INSERTED`.

`PredictionState` is GATT-only — you can't observe it from advertisements
alone. The reconnect trigger from idle is therefore heuristic:

1. Advertised T1 rises above 35 °C.
2. Advertised virtual ambient exceeds 40 °C **and** ambient exceeds virtual
   core (MEATER-style heat-detection rule).
3. A periodic 60-second polling fallback if no signal observed.

The first GATT notification post-reconnect re-establishes the
`PredictionState` ground truth.

If GATT establishment keeps failing, the supervisor falls back to
`connection_state = "advertisement_only"`. `get_status` continues to work in
that mode against the advertisement payload; prediction and writes do not.

## Cook segmentation

A "cook" is opened and closed by the daemon's `CookSegmenter`. Boundaries
are detected from `PredictionState` transitions and `session_id`:

```text
ProbeNotInserted ──> ProbeInserted              : open new cook_id
session_id changes after disconnect              : close + open new cook_id
Set Prediction following RemovalPredictionDone   : open new cook_id
ProbeNotInserted for >5 min                      : close cook
meat-mcp reset-cook <serial>                     : close + open new cook_id (manual)
```

`session_id` is load-bearing, not advisory. Probes reset their sequence
counters across battery swaps, so the samples primary key is
`(probe_serial, session_id, sequence_number)` — without `session_id`, an
`INSERT OR REPLACE` would silently overwrite the previous session's data.

A known limitation: a battery swap mid-overnight-cook closes the old cook
and opens a new one, which means already-fired milestones can re-fire on
the new `cook_id`. We're tracking a continuity heuristic for v0.2 (ADV-1
in the planning doc). The user-facing recovery in v0.1 is just to let the
new cook run as a new cook, or to use `meat-mcp reset-cook` if the
segmenter ends up in a state you don't want.

## SQLite schema versioning

The daemon manages SQLite via `PRAGMA user_version`, applied as a
forward-only migration. v0.1 ships at `user_version = 1` and the **0.1.x
line never bumps user_version** — schema is byte-frozen across all v0.1.x
patch releases. CI enforces this with a `SELECT sql FROM sqlite_master`
snapshot test. Any schema change blocks on the next minor (0.2.0).

This means a `pipx` downgrade across v0.1.x always succeeds. A downgrade
across a minor (0.2.x → 0.1.x) hits `SchemaTooNewError` — the daemon
refuses to start with the package version that wrote the schema in the
error message. The DB file is untouched.

The migration framework lands in v0.1 even though only v1 exists, with a
synthetic v0→v1 test that exercises the framework end-to-end. v1→v2 is
not the first time the framework runs against real user data.

## `synchronous=NORMAL` rationale

The daemon sets these PRAGMAs at every connection acquisition:

- `journal_mode=WAL` (set once at init, persistent on the file).
- `synchronous=NORMAL`
- `foreign_keys=ON`
- `busy_timeout=5000`
- `temp_store=MEMORY`

`synchronous=NORMAL` is a deliberate choice over `FULL`. The argument:

- A power cut at the worst moment loses up to ~1s of recently-committed
  samples on disk that the kernel hadn't flushed yet.
- Cook data tolerates that loss. The probe holds its own log range
  internally; on the next GATT reconnect, the daemon reads
  `Read Session Information (UART opcode 0x03)` to discover the current
  `session_id`, and the BLE notification stream resumes from the live
  sample. The `(probe_serial, session_id, sequence_number)` primary key
  + `INSERT OR IGNORE` makes the resync idempotent.
- The throughput win on a Pi 4 / Pi 5 is meaningful for the multi-event
  commit boundary (sample + derived events + dedup rows in one
  transaction).

The trade is documented at the call site for future contributors who
might be tempted to flip it back to `FULL`.

## Multi-event commit boundary

`Repository.record_sample_with_events(sample, events, dedup_keys)` writes
the sample row, all derived event rows, and all dedup rows in a single
`BEGIN IMMEDIATE` transaction. The sample row uses `INSERT OR IGNORE` so
duplicate notifications (replay after reconnect) are no-ops; events and
dedup rows are unconditional `INSERT`s decoupled from sample-row existence
(no FK from events/dedup to samples). This keeps notifications firing
even if a sample-row insert fails — silent alarm loss is unacceptable.

Notification dispatch happens *after* commit. On dispatch success,
`events.notified` is set in a separate idempotent transaction. A daemon
kill between commit and dispatch loses the live notification but keeps
audit-trail consistency, and `notification_dedup` prevents replay from
firing the same `(cook_id, kind, threshold)` twice.

## v0.2 read-path policy

This is policy committed up front so v0.2 doesn't drift:

- **Live-state tools** (`get_status`, `list_probes`) **always** go through
  the daemon RPC. The freshness source of truth is the daemon's in-memory
  snapshot; a direct read by MCP would bypass that.
- **Bulk-history tools** that v0.2's troubleshoot surface will introduce
  may open a read-only `aiosqlite` connection from the MCP server
  directly. WAL mode is what makes that concurrent reader safe alongside
  the daemon's writer.
- **The boundary rule:** anything backed by the in-memory snapshot goes
  through daemon-RPC; anything backed only by historical SQLite rows may
  read directly.

Keeping this on disk means v0.2 lands additively. v0.1 itself does not
exercise the read-direct path.

## Backups

`sqlite3 .backup` is the supported backup procedure for v0.1:

```bash
# Stop the daemon first (or use --enable-uri to allow an online backup
# against the WAL — but stopping is simpler and v0.1's documented path).
sqlite3 ~/Library/Application\ Support/meat-mcp/meat.db ".backup meat-backup.db"
```

Structured cook export (JSON / CSV) is v0.2 troubleshoot/log scope.

## What's deliberately out of scope in v0.1

Quick reference of decisions you might wonder about:

- **No `plan` / `troubleshoot` / `log` MCP tools.** Monitor only. v0.2+.
- **No log destinations beyond SQLite.** Obsidian / Markdown / HA mirror
  are v0.2.
- **No multi-vendor abstraction.** Combustion-specific.
- **No web UI / dashboard.** Combustion app and HA already serve that.
- **No native Pushover / Slack / Discord.** Wire via webhook.
- **No multi-user / cloud sync.** Local tool, same-UID trust model.
- **No first-time pairing replacement.** The Combustion app is the
  pairing path.
- **No Meatnet Node-UART writes.** Read-through a Display/Booster works;
  writing through a node uses a different 10-byte UART header that's
  deferred. Direct-probe writes only in v0.1.
- **No on-probe historical log read** (UART opcode 0x04). Needed for the
  v0.3 troubleshoot phase, not for live monitor.

See the planning document's *Scope Boundaries* section for the full list
and rationale.
