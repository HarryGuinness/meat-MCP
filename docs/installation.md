# Installation

`meat-mcp` is a Python 3.11+ application installed via `pipx`. It supports
macOS and Linux as first-class targets. Windows is best-effort (the parsers
are pure Python, but the BLE backends are flakier and the supervisor templates
aren't authored).

This guide covers per-OS prerequisites, the install order that avoids the
common dead-ends, and the discipline around the secrets file. For the actual
walkthrough, see [`first-cook.md`](first-cook.md).

## Prerequisites

- **Python 3.11 or newer.** macOS 13+ ships 3.11; on Linux use your
  distribution's package or `pyenv`.
- **`pipx`.** `python3 -m pip install --user pipx && python3 -m pipx ensurepath`,
  or your distro's package (`brew install pipx`, `apt install pipx`,
  `pacman -S python-pipx`, etc.).
- **A working Bluetooth Low Energy stack.** macOS handles this natively;
  Linux needs BlueZ, see below.
- **A Combustion probe that already pairs with the Combustion phone app.**
  `meat-mcp` does not replace the first-time pairing UX — pair via the app
  first, then `meat-mcp setup` discovers it.

## Install

```bash
pipx install meat-mcp
```

Verify the binary is on `PATH`:

```bash
meat-mcp --version
```

If `pipx` reports the wrong version after an upgrade, see
[Troubleshooting → Pipx upgrade gave me the wrong version](troubleshooting.md#pipx-upgrade-gave-me-the-wrong-version).

## macOS

### Bluetooth permission ordering matters

The macOS daemon needs Bluetooth permission. macOS only prompts once, and only
when a *user-visible* application requests Bluetooth. There is one workflow
that works and several that fail silently. The working sequence:

1. Open Terminal (or iTerm2 / Ghostty / your shell of choice).
2. Run `meat-mcp setup` from that Terminal. macOS prompts for Bluetooth
   permission against the Terminal app — grant it.
3. Let `setup` finish discovery and write the LaunchAgent template.
4. Run `meat-mcp daemon` once from Terminal to confirm a real cook works.
5. Then load the LaunchAgent so the daemon survives reboot:
   ```bash
   launchctl load -w ~/Library/LaunchAgents/com.meatmcp.daemon.plist
   ```

The dead-end to avoid is **installing the LaunchAgent first**. A
LaunchAgent-spawned daemon has no foreground UI, macOS suppresses the prompt,
and the daemon silently fails to scan. `meat-mcp setup` defends against this
by writing `RunAtLoad=false` if it didn't discover any probes during the
30-second scan — but the safest path is Terminal first.

### Recovery from a permission-denied install

If you got the order wrong (the daemon runs but `meat-mcp diagnose` reports
zero probes for hours):

```bash
# 1. Unload the agent.
launchctl unload ~/Library/LaunchAgents/com.meatmcp.daemon.plist

# 2. Reset Bluetooth permission for the meat-mcp binary so macOS will prompt again.
tccutil reset Bluetooth $(mdfind -name meat-mcp | head -1)

# 3. Re-run setup from Terminal so the prompt fires.
meat-mcp setup

# 4. Confirm a real cook works.
meat-mcp daemon
# In another window:
meat-mcp diagnose

# 5. Reload the agent.
launchctl load -w ~/Library/LaunchAgents/com.meatmcp.daemon.plist
```

### LaunchAgent template

`meat-mcp setup` renders
[`templates/launchd/com.meatmcp.daemon.plist.in`](../templates/launchd/com.meatmcp.daemon.plist.in)
into `~/Library/LaunchAgents/com.meatmcp.daemon.plist`. Notable bits:

- `ProcessType = Background` so macOS doesn't unfairly throttle it.
- `KeepAlive.SuccessfulExit = false` so a clean exit (e.g. our SIGTERM
  handler) doesn't trigger an immediate respawn loop.
- `RunAtLoad` is set to `true` only when `setup` saw at least one probe —
  otherwise it defaults to `false` and prints recovery instructions.
- `StandardOutPath` / `StandardErrorPath` go to
  `~/Library/Application Support/meat-mcp/logs/`.

## Linux

### BlueZ version

Pi 4 / Pi 5 on Pi OS Bookworm is the reference target. Minimum BlueZ
version: **5.55**. Older versions have GATT bugs that `bleak-retry-connector`
cannot paper over. Check with:

```bash
bluetoothctl --version
```

Most current desktop distros (Ubuntu 22.04+, Fedora 38+, Arch) ship a
new-enough BlueZ.

### `loginctl enable-linger` is mandatory before installing the systemd unit

`meat-mcp` ships a **user** systemd unit, not a system one — it doesn't run as
root, and it doesn't need to. But user services stop when the user logs out
unless lingering is enabled.

`meat-mcp setup` checks `loginctl show-user $USER -p Linger` and **refuses to
install the systemd unit** when `Linger=no`. The fix is one command:

```bash
sudo loginctl enable-linger $USER
```

Then re-run `meat-mcp setup`. Without this, your daemon dies the moment you
close the SSH session you started it from — the
"[Daemon stops when I close my SSH session](troubleshooting.md#daemon-stops-when-i-close-my-ssh-session)"
symptom.

### systemd user unit

`meat-mcp setup` renders
[`templates/systemd/meat-mcp.service.in`](../templates/systemd/meat-mcp.service.in)
into `~/.config/systemd/user/meat-mcp.service`. After that:

```bash
systemctl --user daemon-reload
systemctl --user enable --now meat-mcp.service
```

The unit `Wants=bluetooth.service`, runs as `Type=simple`, and uses
`Restart=on-failure` with a 5-second backoff. `PYTHONUNBUFFERED=1` is set so
log lines flush in real time when journald captures them.

Logs:

```bash
journalctl --user -u meat-mcp -f
```

## Supervisor — after first cook

The README and the [first-cook walkthrough](first-cook.md) put supervisor
install **after** a successful first cook for a reason: on macOS the
ordering is load-bearing for the Bluetooth permission grant, and on Linux
the linger check tells you up front whether your supervised daemon will
survive logout. Don't skip ahead.

`meat-mcp setup` writes the templates with platform-appropriate defaults but
does NOT load the LaunchAgent or enable the systemd unit. Those are
single-line follow-ups.

## File locations

`meat-mcp` uses [`platformdirs`](https://platformdirs.readthedocs.io/) for
all paths.

| Item | macOS | Linux |
|---|---|---|
| Config dir | `~/Library/Application Support/meat-mcp/` | `~/.config/meat-mcp/` |
| Data dir (SQLite, socket, PID, logs) | `~/Library/Application Support/meat-mcp/` | `~/.local/share/meat-mcp/` |
| LaunchAgent / systemd unit | `~/Library/LaunchAgents/com.meatmcp.daemon.plist` | `~/.config/systemd/user/meat-mcp.service` |
| Unix socket | `<data-dir>/daemon.sock` | `<data-dir>/daemon.sock` |
| PID file | `<data-dir>/daemon.pid` | `<data-dir>/daemon.pid` |

The socket file is mode `0600` inside a `0700` parent directory; the daemon
checks the peer UID on every connection (`SO_PEERCRED` on Linux,
`LOCAL_PEERCRED` on macOS) and rejects cross-UID clients.

## Secrets discipline

`secrets.toml` carries the ntfy bearer topic. **Anyone with that topic URL
can publish to your phone.** It is not a low-stakes token.

The file is written at mode `0600` and the parent dir at `0700`. The daemon
refuses to load a `secrets.toml` (or `config.toml`) whose mode is wider than
`0600` — it raises `ConfigPermissionError` with a `chmod 600 <path>`
recovery hint instead of starting with a leaked secret.

If you sync your dotfiles, add `secrets.toml` to the relevant ignore list:

- **`chezmoi`** — add `**/meat-mcp/secrets.toml` to `.chezmoiignore`, or
  the file's path under your source dir to `.chezmoiignore`.
- **`yadm`** — add `meat-mcp/secrets.toml` (or its absolute path) to
  `~/.config/yadm/encrypt` if you want it tracked-but-encrypted, or to a
  gitignore section if you don't want it tracked at all.
- **Plain dotfiles in git** — add the path to `.gitignore`. Verify with
  `git check-ignore -v <path>`.

If you do leak the topic, `meat-mcp rotate-ntfy-topic` regenerates it,
atomically rewrites `secrets.toml`, and SIGHUPs the running daemon so the new
topic takes effect immediately. Subscribers on the old topic will stop
receiving notifications.

## Webhook URLs

The webhook URL is also a secret. It lives in `secrets.toml` for the same
reasons. Validation runs at config-load time
([`webhook.py`](../src/meat_mcp/notify/webhook.py)):

- HTTPS only by default. `http://` is rejected unless `allow_insecure = true`
  is set under `[notifications.webhook]` in `config.toml`.
- Hosts that resolve to RFC1918, loopback, link-local, or `0.0.0.0/8` are
  rejected unless `allow_local = true`. The legitimate use case for that
  override is wiring to Home Assistant on the same box.
- Redirects are not followed (`follow_redirects = False`) so a 301 from a
  public host into `http://10.x` cannot defeat the validation gate.
- POSTs time out at 10 seconds.

A misconfigured webhook URL fails the daemon at startup with the offending
override flag named in the error message. There is no path where a runtime
caller can convince the adapter to POST to a non-allowed host.

## Verifying the install

```bash
meat-mcp --version    # Confirms the binary is installed and on PATH.
meat-mcp setup        # Run from Terminal on macOS for the Bluetooth prompt.
meat-mcp daemon       # In one window: starts the daemon (foreground).
meat-mcp diagnose     # In another: confirms the daemon is reachable + running.
```

If `meat-mcp diagnose` reports `daemon: running` and a non-zero probe count
(after waiting ~30s for an advertisement), you're done — head to
[`first-cook.md`](first-cook.md).
