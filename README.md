# meat-mcp

Live monitor and MCP server for the [Combustion Inc Predictive Thermometer](https://combustion.inc).

Gives Claude (Desktop or Code) a real-time read on your probe and the
notification path you actually want during a long cook. Two processes:
a small daemon that holds the Bluetooth connection across Claude
restarts, and a thin stdio MCP server spawned per Claude session.

```text
Combustion probe ──BLE──► meat-mcp daemon ──Unix socket──► meat-mcp mcp ──stdio──► Claude
                                  │
                                  ├─► SQLite (samples / events / cooks)
                                  └─► Notifications (ntfy / webhook / macOS)
```

- **Pull on demand.** *"How's the brisket?"* Returns virtual core / surface / ambient,
  prediction state, ETA, last sample age. Reads come from an in-memory snapshot,
  never from the radio (R6 in the design plan).
- **Push at milestones.** ntfy to your phone, webhook into Home Assistant or n8n,
  native macOS Notification Center. Defaults: `[60, 30, 10]` minutes from done,
  plus alarm trips, disconnect, and battery-low.
- **Set the target from Claude when you opt in.** `allow_writes = true` flips it on;
  out-of-range temperatures are rejected before the radio write.

Pre-1.0. v0.1 ships the **monitor** slice well; plan / troubleshoot / log are on
the v0.2+ roadmap. macOS and Linux only (Windows is best-effort).

## Quick start

The fastest path from clean machine to a working cook is the
[15-minute first-cook walkthrough](docs/first-cook.md). The condensed version:

### 1. Install via pipx

```bash
pipx install meat-mcp
```

`pipx` is the right install method here — Homebrew Python apps tend to break on
Python upgrades; `pipx` isolates each app in its own venv.

### 2. Run setup

```bash
meat-mcp setup
```

`setup` does four things:

1. Scans for 30 seconds and lists the Combustion probes it discovered.
   **On macOS, run this from Terminal first** so the Bluetooth-permission
   prompt fires against a visible app. See [Installation](docs/installation.md)
   for why ordering matters.
2. Writes `config.toml` and `secrets.toml` (mode `0600`, parent dir `0700`).
3. Prints **two** Claude-client snippets:
   - **Claude Desktop** — JSON to paste into
     `~/Library/Application Support/Claude/claude_desktop_config.json`.
   - **Claude Code** — a `claude mcp add` command to copy-run.
4. Prints your ntfy topic URL **once** — keep it private; anyone with that URL
   can publish to your phone. Re-runs preserve the topic; rotate with
   `meat-mcp rotate-ntfy-topic`.

### 3. Wire up Claude

**Claude Desktop.** Paste the printed JSON into
`~/Library/Application Support/Claude/claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "meat-mcp": {
      "command": "meat-mcp",
      "args": ["mcp"]
    }
  }
}
```

**Claude Code.** Run the printed command:

```bash
claude mcp add --transport stdio --scope user meat-mcp -- meat-mcp mcp
```

### 4. Start the daemon and verify

```bash
meat-mcp daemon
```

In another terminal:

```bash
meat-mcp diagnose
```

You should see `daemon: running`, a probe count, and a last-sample age. If
not, jump to [Troubleshooting](docs/troubleshooting.md) — `meat-mcp diagnose`
is the catch step that surfaces silent failures (e.g. macOS daemon loaded but
never granted Bluetooth permission).

### 5. Run a first cook

Plug your probe in, start your cook, then ask Claude:

> *How's the cook?*

Claude calls `get_status` over the MCP socket; the daemon answers from the
in-memory snapshot. The full walkthrough is at
[`docs/first-cook.md`](docs/first-cook.md).

### 6. (After the first cook) install a supervisor

The supervisor (LaunchAgent on macOS, systemd user unit on Linux) survives
reboot and restart-on-crash. **Install it after a successful first cook**, not
before — on macOS, the Bluetooth permission must be granted to the
Terminal-spawned `meat-mcp` first or the LaunchAgent-spawned daemon will fail
silently. `meat-mcp setup` writes the templates with platform-appropriate
defaults; see [Installation](docs/installation.md#supervisor-after-first-cook)
for the full sequence.

## CLI

| Command | What it does |
|---|---|
| `meat-mcp daemon` | Run the long-lived daemon (BLE + SQLite + notifications + Unix socket). |
| `meat-mcp mcp` | Run the stdio MCP server. Spawned by Claude; you don't usually run it by hand. |
| `meat-mcp setup` | Discover probes, write `config.toml` + `secrets.toml`, print Claude snippets, install supervisor template. `--no-scan` for CI; `--scan-seconds N` to change the 30-second default; `--no-install-supervisor` to skip the plist/unit. |
| `meat-mcp diagnose` | Health check — daemon uptime, probe count, queue depth, persistence-error count, plus a per-platform supervisor probe (`launchctl print` on macOS, `systemctl --user is-active` on Linux). |
| `meat-mcp reset-cook PROBE_SERIAL` | Force-close the open cook and start a new one. Manual recovery if the segmenter gets confused (e.g. a battery swap looked like a new cook when it shouldn't). |
| `meat-mcp rotate-ntfy-topic` | Regenerate the ntfy bearer topic, atomically rewrite `secrets.toml`, and SIGHUP the daemon. Prints the new URL once. |

`meat-mcp --version` and `meat-mcp --help` work as expected.

## MCP tools

The MCP server exposes six tools to Claude:

- `list_probes()` — every probe the daemon has seen, with connection state.
- `get_status(probe_serial=None)` — full snapshot per probe; one or all.
- `set_target(probe_serial, temp_c)` — write the prediction set point.
  Bounds-checked to `[0, 110]` °C; gated on `allow_writes = true`.
- `set_alarms(probe_serial, low_c=None, high_c=None)` — write high/low alarms.
  Bounds-checked to `[-20, 250]` °C; gated on `allow_writes = true`.
- `reset_cook(probe_serial)` — manual cook-segment reset (always allowed).
- `diagnose()` — daemon health report.

Out-of-range writes never reach the radio — both the MCP layer and the
daemon's UART encoder reject them. Errors come back with stable codes:
`unknown_probe`, `probe_disconnected`, `write_disabled`, `out_of_range`,
`rate_limited`, `daemon_unreachable`, `daemon_timeout`,
`daemon_protocol_error`.

## Configuration

Two files, both mode `0600` inside a `0700` directory. Default location:

- macOS: `~/Library/Application Support/meat-mcp/`
- Linux: `~/.config/meat-mcp/`

`config.toml` is the file you'd happily paste into a bug report:

```toml
allow_writes = false
not_inserted_close_seconds = 300

[notifications.ntfy]
enabled = true
server_url = "https://ntfy.sh"

[notifications.webhook]
enabled = false
allow_insecure = false
allow_local = false

[notifications.macos]
enabled = true

[storage]
path = "./meat.db"
retention_days = 90

[milestones]
eta_minutes = [60, 30, 10]

[logging]
level = "INFO"
destination = "stdout"
```

`secrets.toml` is the one you must NEVER commit. It carries the ntfy bearer
topic and (optionally) the webhook URL — anyone with the topic can push to
your phone:

```toml
[notifications.ntfy]
topic = "<32-char URL-safe random — generated by setup>"

[notifications.webhook]
url = "https://your-webhook.example.com/hook/abcdef"
```

If you sync your dotfiles with `chezmoi`, `yadm`, or any git-backed tool, add
`secrets.toml` to that tool's ignore list. See
[Installation → Secrets discipline](docs/installation.md#secrets-discipline).

The daemon hot-reloads a subset of config on `SIGHUP`: notification toggles,
milestone thresholds, `allow_writes`, log level, `not_inserted_close_seconds`.
Storage path, retention, socket path, ntfy topic, and webhook URL are
restart-only — SIGHUP logs them as ignored.

## Architecture, in one diagram

```text
                                                       ┌──────────────┐
                                                       │  Claude UI   │
                                                       └──────┬───────┘
                                                              │ stdio
                                                       ┌──────┴───────┐
                                                       │ meat-mcp mcp │  (per Claude session)
                                                       └──────┬───────┘
                                                              │ JSON-line, Unix socket (mode 0600)
   ┌────────────┐    BLE adv + GATT     ┌────────────────────┴──────────────────┐
   │ Combustion ├───────────────────────► meat-mcp daemon                       │
   │ probe (+   │                        │  • bleak-retry-connector supervisors │
   │  Display / │                        │  • cook segmenter (PredictionState)  │
   │  Booster)  │                        │  • SQLite (WAL, synchronous=NORMAL)  │
   └────────────┘                        │  • notification dispatcher           │
                                         └──────┬───────────┬───────────────────┘
                                                │           │
                                          ntfy / webhook    macOS notif
```

More on the two-process design, the GATT-when-active reconnect policy, the
cook-segmentation state machine, and the v0.2 read-path policy:
[`docs/architecture.md`](docs/architecture.md).

## Documentation

- [Installation](docs/installation.md) — per-OS install, BlueZ versions,
  `loginctl enable-linger`, the macOS Bluetooth permission flow, secrets
  discipline.
- [First cook](docs/first-cook.md) — opinionated 15-minute walkthrough.
- [Troubleshooting](docs/troubleshooting.md) — entries titled by symptom.
- [Architecture](docs/architecture.md) — two-process model, daemon/MCP failure
  modes, schema versioning, the `synchronous=NORMAL` rationale.
- [Protocol notes](docs/protocol-notes.md) — links to the upstream Combustion
  documentation and the deviations our parsers make.
- [Changelog](CHANGELOG.md).

## Contributing

See [`CONTRIBUTING.md`](CONTRIBUTING.md) for dev setup, the fixture-capture
sanitization regime, the notification-adapter skeleton, and the PyPI Trusted
Publishing release flow. Bug reports should include the daemon log, the MCP
log, and the `request_id` for the failing call (it appears in both streams).
Hardware-dependent tests are gated behind a `hardware` pytest marker and
skipped in CI.

## License

MIT — see [`LICENSE`](LICENSE).
