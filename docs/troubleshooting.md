# Troubleshooting

Entries are titled by symptom — search by what you're seeing, not by what you
think might be wrong.

If your problem isn't here, please open a GitHub issue with: OS, Python
version, `meat-mcp --version`, the daemon log, the MCP log, and the
`request_id` for the failing call (it appears in both streams as
`request_id=<int>`).

## macOS daemon shows no probes

**Symptom.** `meat-mcp diagnose` reports `daemon: running` and `probes: 0`,
even after waiting a minute. Your probe is awake and the Combustion phone app
sees it fine.

**Most common cause.** macOS Bluetooth permission has not been granted to
the application that's running the daemon. The grant is per-application; a
LaunchAgent-spawned daemon is a different "application" from a
Terminal-spawned `meat-mcp daemon`. macOS only prompts for the permission
when a *visible* application requests Bluetooth — and a LaunchAgent is not
visible.

**Recovery.**

```bash
# Stop the LaunchAgent if it's loaded.
launchctl unload ~/Library/LaunchAgents/com.meatmcp.daemon.plist

# Reset Bluetooth permission for the meat-mcp binary.
tccutil reset Bluetooth $(mdfind -name meat-mcp | head -1)

# Run setup from Terminal so macOS prompts against a visible app.
meat-mcp setup
# Grant Bluetooth permission when prompted.

# Run the daemon in foreground to confirm a real cook works.
meat-mcp daemon

# In another window:
meat-mcp diagnose
# Should now show probes: 1 (or more).

# Once happy, reload the LaunchAgent.
launchctl load -w ~/Library/LaunchAgents/com.meatmcp.daemon.plist
```

This is why the README and the [first-cook walkthrough](first-cook.md)
order supervisor install **after** a successful first cook — to keep you out
of this hole on day one.

## Daemon stops when I close my SSH session

**Symptom.** You SSH into a Pi or remote Linux box, run `meat-mcp daemon` (or
`systemctl --user start meat-mcp`), close the SSH session, and the daemon
stops. `meat-mcp diagnose` from a new SSH session reports
`daemon: not reachable`.

**Cause.** Linux user services stop when the user logs out unless **lingering**
is enabled. `systemd --user` is bound to the login session by default; closing
SSH ends the login, `systemd --user` exits, and your daemon goes with it.

**Recovery.**

```bash
sudo loginctl enable-linger $USER
```

Then re-run `meat-mcp setup` (which now writes the systemd unit — it refuses
to do so until linger is on), then:

```bash
systemctl --user daemon-reload
systemctl --user enable --now meat-mcp.service
```

You can verify with `loginctl show-user $USER -p Linger` — it should print
`Linger=yes`.

## Server doesn't appear in Claude Code after pasting Claude Desktop config

**Symptom.** You followed the README, pasted the JSON snippet into your
Claude Desktop config, but `claude mcp list` (Claude Code) doesn't show
`meat-mcp`.

**Cause.** Claude Desktop and Claude Code use related but distinct config
locations and formats:

- **Claude Desktop** reads `~/Library/Application Support/Claude/claude_desktop_config.json`
  (macOS) and only that file.
- **Claude Code** reads its own configs (workspace `.mcp.json`, user
  `~/.claude.json`, etc.) via `claude mcp add`. Pasting JSON into Claude
  Desktop's file does not register the server with Claude Code.

**Recovery.** For Claude Code, run the second snippet `meat-mcp setup`
printed:

```bash
claude mcp add --transport stdio --scope user meat-mcp -- meat-mcp mcp
```

Verify with `claude mcp list`. The `--scope user` means the server is
available across all your projects.

## Installing rc from TestPyPI fails with `bleak` not found

**Symptom.** During release dry-run, you try
`pipx install --pip-args="--index-url=https://test.pypi.org/simple/" meat-mcp==0.1.0rc1`
and pip errors with `No matching distribution found for bleak>=3.0,<4`.

**Cause.** TestPyPI is a separate package index from PyPI. It hosts the
TestPyPI uploads of `meat-mcp` itself, but NOT of our dependencies (`bleak`,
`aiosqlite`, `mcp`, `httpx`, etc.). Without a fallback index, pip can't
resolve them.

**Recovery.** Add `--extra-index-url=https://pypi.org/simple/` so pip falls
back to real PyPI for everything except `meat-mcp` itself:

```bash
pipx install \
  --pip-args="--index-url=https://test.pypi.org/simple/ --extra-index-url=https://pypi.org/simple/" \
  meat-mcp==0.1.0rc1
```

This is the canonical pattern for TestPyPI verification — used by the
`smoke-install` CI job and documented in `CONTRIBUTING.md`.

## Pipx upgrade gave me the wrong version

**Symptom.** After `pipx upgrade meat-mcp`, `meat-mcp --version` reports a
version older or different from what you expected on PyPI.

**Cause.** `pipx` caches per-app virtual environments by package name and
sometimes refuses to re-install a package with the same version string, or
clings to a pinned dependency that resolves to an older release. This is
especially true if you previously installed from a local wheel or from
TestPyPI.

**Recovery.** Force a clean reinstall:

```bash
pipx uninstall meat-mcp
pipx install meat-mcp
```

Or pin a specific version:

```bash
pipx install --force meat-mcp==0.1.0
```

`--force` overwrites the existing venv. Combine with an explicit version if
you want to roll back to a known-good release.

## meat-mcp diagnose says daemon not reachable

**Symptom.** `meat-mcp diagnose` prints
`meat-mcp diagnose: daemon not reachable at <path> (...)` and exits non-zero.

**Cause and recovery, in order of frequency.**

1. **The daemon isn't running.** Start it: `meat-mcp daemon` (foreground), or
   load the supervisor (`launchctl load …` / `systemctl --user start …`).
   On Linux a logout will have killed it if lingering isn't enabled — see
   [above](#daemon-stops-when-i-close-my-ssh-session).

2. **The daemon crashed.** Check the log. macOS:
   `~/Library/Application Support/meat-mcp/logs/meat-mcp.err.log`.
   Linux: `journalctl --user -u meat-mcp`. If it crashed, the PID file
   (`<data-dir>/daemon.pid`) is removed on clean exit but persists across a
   `kill -9`. The daemon's startup probe handles this: it reads the stale
   PID, runs `kill(pid, 0)` to test if the process exists, and if not it
   atomically replaces the PID file. `meat-mcp daemon` should start cleanly
   even after a crash.

3. **A second daemon is already running.** If you started one and forgot,
   the second `meat-mcp daemon` will exit with `DaemonAlreadyRunningError`.
   `ps aux | grep meat-mcp` to find the running one. The PID file is the
   authoritative double-start guard, not the socket.

4. **Wrong socket path.** If you set a non-default socket via `--socket`,
   pass the same flag to `diagnose`:
   `meat-mcp diagnose --socket /custom/path/daemon.sock`.

5. **Permission denied on the socket.** The socket is mode `0600`. If you're
   trying to connect as a different user, that's by design — the daemon
   does a peer-UID check and rejects cross-UID connections. Run `diagnose`
   as the same user that started the daemon.

## Notifications not arriving on phone

**Symptom.** Cooks reach the 30-minute milestone but no ntfy push.

**Cause and recovery.**

1. **ntfy disabled in config.** Check
   `[notifications.ntfy] enabled = true` in `config.toml`. After editing,
   either restart the daemon or send `SIGHUP` (the channel toggle is
   hot-reloadable).

2. **Topic not subscribed in the app.** Re-open the ntfy app, subscribe to
   the topic URL printed by `meat-mcp setup` (or run
   `meat-mcp rotate-ntfy-topic` to regenerate and resubscribe to the new
   one).

3. **Topic was rotated and the daemon wasn't SIGHUP'd.**
   `meat-mcp rotate-ntfy-topic` rewrites `secrets.toml` and signals the
   daemon — but if the daemon wasn't running at the time, it'll only pick
   up the new topic on next start. Restart the daemon explicitly.

4. **Topic leaked and someone is publishing junk to it.** If the topic is
   under your control but you're getting unexpected messages, rotate it
   immediately: `meat-mcp rotate-ntfy-topic`. Then audit
   `~/.gitignore` / `chezmoi` / `yadm` configs to make sure
   `secrets.toml` is excluded.

5. **Dedup already fired for this `(cook_id, kind, threshold)`.**
   `notification_dedup` is persistent. The 30-minute milestone fires
   exactly once per cook by design. If you want to test the path, use
   `meat-mcp reset-cook <serial>` to open a new `cook_id` and let the
   ETA cross 30 minutes again.

## Probe shows up briefly then disappears

**Symptom.** `meat-mcp diagnose` shows a probe (`probes: 1`), then a few
minutes later it's gone (`probes: 0`) or `connection_state` is
`advertisement_only` indefinitely.

**Cause.** The daemon implements a **GATT-when-active, advertisement-when-idle**
policy to save probe battery. The supervisor disconnects after the
`PredictionState` has been `PROBE_NOT_INSERTED` for `not_inserted_close_seconds`
(default 300) and reconnects on the next interesting advertisement (T1 above
35°C, ambient above internal in a MEATER-style heat-detection rule, or a
periodic 60-second polling fallback).

**This is intended behaviour during idle periods**, but a few things can
make it look broken:

1. **You misread an idle disconnect for a failure.** If the probe is sitting
   on the counter, it disconnects within 5 minutes by design. Drop it in
   something hot and the supervisor reconnects.

2. **GATT establish keeps failing.** `bleak-retry-connector` retries with
   exponential backoff (cap 60s + jitter). After enough failures the
   supervisor falls back to advertisement-only and `connection_state =
   "advertisement_only"`. `get_status` still works in that mode but
   prediction / writes don't. Check the daemon log for `BleakOutOfConnectionSlotsError`,
   `BleakNotFoundError`, or `BleakAbortedError`.

3. **The probe died.** If RSSI dropped to nothing for >60s the daemon
   considers it gone. Bring the probe closer to the host or add a
   Combustion Display / Booster as a Meatnet repeater to extend range.

4. **session_id changed mid-cook (battery swap).** The cook segmenter
   closes the old cook and opens a new `cook_id` on `session_id` change
   after disconnect — this is by design, but the side effect is that
   already-fired milestones can re-fire on the new cook_id. See ADV-1 in
   the planning doc; we're tracking continuity heuristics for v0.2. Manual
   recovery: nothing to do, the new cook just runs as a new cook.

5. **BlueZ flake (Linux only).** Older BlueZ (<5.55) has GATT bugs that
   cause notification subscriptions to silently die. Upgrade BlueZ:
   `bluetoothctl --version` should print 5.55 or later. Pi OS Bookworm
   ships a recent enough version.

If the supervisor is reconnecting cleanly but you still want it to
hold the GATT connection longer through brief idles, raise
`not_inserted_close_seconds` in `config.toml`. It's hot-reloadable via
SIGHUP.
