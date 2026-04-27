# Your first cook

This is the opinionated walkthrough. A stranger who has never run `meat-mcp`
before should be able to follow this on a clean machine, plug in a probe, and
see Claude answer *"how's the cook?"* with real data — in **under 15 minutes**.
That's the explicit success criterion v0.1 is held to.

If anything stalls, jump to [Troubleshooting](troubleshooting.md). The
named entries are deliberately titled so you can search by symptom.

## What you need

- A Mac running macOS 13+, or a Linux box (Pi 4/5 on Pi OS Bookworm, an
  Ubuntu desktop, etc.).
- Python 3.11+ and `pipx` installed.
- A Combustion Predictive Thermometer **already paired via the Combustion
  phone app**. (We don't replace pairing; we read the same probe.)
- The probe powered on, in range, and ideally already in something hot —
  GATT-when-active means the daemon prefers a probe that's actually cooking.
- Optional but recommended: the [ntfy app](https://ntfy.sh/) on your phone
  for push alerts.

## Minute 0–2 — install

```bash
pipx install meat-mcp
meat-mcp --version
```

If `pipx` isn't on your PATH after install, run
`python3 -m pipx ensurepath` and open a new shell.

## Minute 2–5 — `meat-mcp setup`

**On macOS, run this from Terminal**, not from a launchd-spawned process,
not from a GUI launcher. macOS prompts the *visible* application for
Bluetooth permission, and Terminal is the visible application here. If you
skip this step and install the LaunchAgent first, the prompt never fires
and the daemon scans forever finding nothing — see
[Troubleshooting → macOS daemon shows no probes](troubleshooting.md#macos-daemon-shows-no-probes).

```bash
meat-mcp setup
```

`setup` does five things:

1. Scans for 30 seconds. macOS prompts for Bluetooth permission the first
   time — grant it.
2. Lists discovered probes (serial, color, RSSI). On a Combustion v3 probe in
   a hot oven you should see one row.
3. Writes `config.toml` and `secrets.toml` (mode `0600`, parent dir `0700`).
4. Prints **two** Claude-client snippets — one for Claude Desktop, one for
   Claude Code. Pick the one you use.
5. Prints your ntfy topic URL **once**. **This is a bearer secret.** Anyone
   with that URL can publish to your phone. Don't paste it into a public
   issue, and don't sync `secrets.toml` to a public dotfile repo. See
   [Installation → Secrets discipline](installation.md#secrets-discipline).
6. Renders the supervisor template (LaunchAgent on macOS, systemd unit on
   Linux). On Linux it refuses to write the unit if `loginctl
   enable-linger $USER` hasn't been run — see
   [Installation → Linux](installation.md#linux).

If `setup` reports zero probes after the 30-second scan, fix that before
moving on. Most often it's macOS Bluetooth permission, or a probe that's not
yet awake (drop it in something hot for ~30 seconds and re-run setup).

## Minute 5–6 — subscribe to the ntfy topic

Open the ntfy app on your phone, hit *Subscribe*, paste the URL `setup`
printed (or just the topic suffix). You'll receive every milestone alert,
alarm trip, disconnect, and battery-low for cooks on this machine.

`meat-mcp setup` does not echo the topic on subsequent runs — it preserves
the existing one in `secrets.toml`. If you ever need to invalidate it (you
leaked it, you suspect a teammate has it), run:

```bash
meat-mcp rotate-ntfy-topic
```

## Minute 6–8 — wire up Claude

### If you use Claude Desktop

Paste the printed JSON into
`~/Library/Application Support/Claude/claude_desktop_config.json`. If the
file doesn't exist, create it. If the file already has other servers, merge
the `mcpServers.meat-mcp` entry alongside them:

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

Restart Claude Desktop. The server name `meat-mcp` should appear in the
MCP server list inside Claude.

### If you use Claude Code

Run the printed command:

```bash
claude mcp add --transport stdio --scope user meat-mcp -- meat-mcp mcp
```

Confirm with `claude mcp list`. The Claude Code config file is `.mcp.json`
(in the working directory or `~/.claude.json` for `--scope user`); see
[Troubleshooting → Server doesn't appear in Claude Code after pasting Claude Desktop config](troubleshooting.md#server-doesnt-appear-in-claude-code-after-pasting-claude-desktop-config)
if the two formats catch you out — they're related but not identical.

## Minute 8–10 — start the daemon

In one terminal:

```bash
meat-mcp daemon
```

The daemon logs to stdout in foreground mode. You'll see it discover your
probe within ~30 seconds, connect via GATT, and start ingesting Probe Status
notifications.

In a *second* terminal, verify:

```bash
meat-mcp diagnose
```

You should see something like:

```text
daemon: running
  uptime:        12s
  probes:        1
  samples:       4
  events:        0
  queue depth:   0
  persistence errors: 0
  last sample:   2s ago
supervisor: ...
```

If `daemon: running` doesn't appear,
[Troubleshooting → meat-mcp diagnose says daemon not reachable](troubleshooting.md#meat-mcp-diagnose-says-daemon-not-reachable)
covers every common cause.

## Minute 10–13 — ask Claude

Open Claude Desktop or Claude Code. Pick the conversation you want, and
ask:

> *How's the brisket?*

Claude calls `get_status` over the MCP socket. The daemon answers from its
in-memory snapshot — never blocking on Bluetooth. You should see the virtual
core / surface / ambient temperatures, the prediction state (e.g.
`COOKING`, `PREDICTING`, `REMOVAL_PREDICTION_DONE`), the ETA in seconds, and
a `last_sample_age_ms` field that should be under a few thousand
milliseconds.

Other things Claude will happily answer with the tools available:

- *What probes do you see?* → `list_probes`.
- *Reset the cook segmenter for probe XYZ.* → `reset_cook` (always allowed;
  it's the manual recovery if the segmenter got confused).
- *Run a daemon health check.* → `diagnose`.

Two write tools — `set_target` and `set_alarms` — are gated behind
`allow_writes = true` in `config.toml`. Default is `false`. Flip it on if
you want Claude to be able to set the prediction set point or the high/low
alarms; out-of-range temperatures are bounds-checked twice (once in the MCP
server before the socket call, once in the daemon's UART encoder) so an LLM
asking for `temp_c=500` is rejected with a structured `out_of_range` error,
never reaches the radio.

## Minute 13–15 — install the supervisor (OPTIONAL — only after success)

This is the load-bearing ordering: only install the supervisor **after**
your first cook works. On macOS this matters because Bluetooth permission
must already be granted to the Terminal-spawned `meat-mcp` before the
LaunchAgent-spawned daemon can scan. On Linux it matters because you want
to confirm `loginctl enable-linger` is on before depending on the unit.

`meat-mcp setup` already wrote the template; you just need to load it.

### macOS

```bash
launchctl load -w ~/Library/LaunchAgents/com.meatmcp.daemon.plist
```

If `setup` saw at least one probe during its scan it set `RunAtLoad=true`,
so the daemon will also start at next login. If it set `RunAtLoad=false`
(no probes seen), edit the plist or just leave it manual — re-running
`meat-mcp setup` after a successful cook regenerates the plist with
`RunAtLoad=true`.

### Linux

```bash
systemctl --user daemon-reload
systemctl --user enable --now meat-mcp.service
```

Verify with `systemctl --user is-active meat-mcp` (also surfaced by
`meat-mcp diagnose`).

## What to expect during a cook

The daemon writes one sample row per Probe Status notification (~5 seconds)
to SQLite under
`~/Library/Application Support/meat-mcp/meat.db` (macOS) or
`~/.local/share/meat-mcp/meat.db` (Linux). With the default 90-day
retention, an hourly prune deletes old rows in 5,000-row batches.

Notifications fire at the milestones in `config.toml`'s
`[milestones].eta_minutes` (default `[60, 30, 10]`). Dedup is keyed on
`(cook_id, kind, threshold)` and persisted in SQLite — a daemon restart
mid-cook does not re-fire the 30-minute alert if it already fired.

Cook boundaries are detected automatically from `PredictionState`
transitions plus `session_id` changes. If the segmenter gets confused (rare
but possible — see ADV-1 / ADV-2 in the planning doc for the known cases),
`meat-mcp reset-cook <serial>` closes the open cook and opens a new one.
The reset is recorded as a `cook_reset_manual` event so you can audit it
later.

## Done

If `meat-mcp diagnose` shows a running daemon, your probe is in the
snapshot, and Claude can answer *"how's the cook?"* with real data — you're
done. Stopwatch should read under 15 minutes. Open
[Troubleshooting](troubleshooting.md) if not, and please open a GitHub issue
if you hit something the docs don't cover.
