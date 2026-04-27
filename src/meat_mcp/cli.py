"""Typer CLI for meat-mcp.

Six subcommands implemented in U7a:

- ``daemon`` — start the long-running daemon (BLE + persistence + notifications + Unix socket).
- ``mcp`` — start the stdio MCP server (spawned by Claude Desktop / Claude Code).
- ``setup`` — discover probes (or ``--no-scan`` for CI), write config + secrets atomically,
  print MCP-client snippets, install platform-conditional supervisor templates.
- ``diagnose`` — connect to the daemon socket, print uptime / probe count / queue depth,
  plus a per-platform supervisor health probe.
- ``reset-cook PROBE_SERIAL`` — manual cook-segment reset.
- ``rotate-ntfy-topic`` — regenerate the ntfy bearer token, write secrets, SIGHUP the daemon.

The CLI is intentionally a thin shim over the U4 / U5 / U6 / U9 surfaces — it's the
glue, not where business logic lives.

A note on Typer + ruff B008
---------------------------

Ruff's ``B008`` flags ``def foo(arg = typer.Option(...))`` because the
``Option`` call runs at import time. Typer's design relies on this — but
it's still a *function call in a default argument*. The clean fix is to
hoist each ``Option`` / ``Argument`` into a module-level constant; we do
that throughout this file so the lint stays green without disabling the
rule project-wide.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import string
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

import typer
from platformdirs import user_data_path

from meat_mcp import __version__
from meat_mcp import config as cfg_mod
from meat_mcp.config import (
    ConfigError,
    ConfigPermissionError,
    LoggingConfig,
    MacosConfig,
    MeatMcpConfig,
    MeatMcpSecrets,
    NotificationsConfig,
    NotificationsSecrets,
    NtfyConfig,
    NtfySecrets,
    StorageConfig,
    WebhookConfig,
    WebhookSecrets,
    default_config_dir,
    generate_ntfy_topic,
)
from meat_mcp.daemon import (
    Daemon,
    DaemonConfig,
    NullDispatcher,
    SocketServer,
    default_pid_path,
    default_socket_path,
)
from meat_mcp.logging import configure_logging
from meat_mcp.mcp_server import (
    DaemonClientError,
    DaemonSocketClient,
    DaemonUnreachableError,
    MeatMCPServer,
    RemoteError,
)
from meat_mcp.notify import (
    MacOSAdapter,
    NotificationChannel,
    NtfyAdapter,
    RealDispatcher,
    WebhookAdapter,
)
from meat_mcp.storage import Repository

app = typer.Typer(
    name="meat-mcp",
    help="Live monitor + MCP server for the Combustion Predictive Thermometer.",
    no_args_is_help=True,
    add_completion=False,
)


# --- root callback --------------------------------------------------------


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"meat-mcp {__version__}")
        raise typer.Exit()


_VERSION_OPTION = typer.Option(
    False,
    "--version",
    callback=_version_callback,
    is_eager=True,
    help="Show the installed meat-mcp version and exit.",
)


@app.callback()
def _root(version: bool = _VERSION_OPTION) -> None:
    """Live monitor + MCP server for the Combustion Predictive Thermometer."""
    _ = version  # The callback handles the actual --version flow.


# --- shared options -------------------------------------------------------

_CONFIG_PATH_OPTION = typer.Option(
    None,
    "--config",
    help="Override path to config.toml (defaults to platform config dir).",
)
_SECRETS_PATH_OPTION = typer.Option(
    None,
    "--secrets",
    help="Override path to secrets.toml (defaults to platform config dir).",
)
_SOCKET_PATH_OPTION = typer.Option(
    None,
    "--socket",
    help="Override the daemon Unix socket path.",
)


# --- shared helpers -------------------------------------------------------


def _load_or_die(
    *,
    config_path: Path | None = None,
    secrets_path: Path | None = None,
) -> tuple[MeatMcpConfig, MeatMcpSecrets]:
    """Load config + secrets, mapping known errors to a clean CLI exit."""
    try:
        return cfg_mod.load(config_path=config_path, secrets_path=secrets_path)
    except ConfigPermissionError as exc:
        typer.echo(f"meat-mcp: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    except ConfigError as exc:
        typer.echo(f"meat-mcp: failed to load config: {exc}", err=True)
        raise typer.Exit(code=2) from exc


def _to_daemon_config(
    config: MeatMcpConfig,
    secrets: MeatMcpSecrets,
    *,
    socket_path: Path | None = None,
) -> DaemonConfig:
    """Project the user-facing config into the daemon's flat ``DaemonConfig``."""
    return DaemonConfig(
        storage_path=Path(config.storage.path),
        retention_days=config.storage.retention_days,
        socket_path=socket_path or default_socket_path(),
        allow_writes=config.allow_writes,
        milestones_minutes=tuple(config.milestones.eta_minutes),
        log_verbosity=config.logging.level,
        ntfy_enabled=config.notifications.ntfy.enabled,
        webhook_enabled=config.notifications.webhook.enabled,
        macos_enabled=config.notifications.macos.enabled,
        ntfy_topic=secrets.notifications.ntfy.topic,
        webhook_url=secrets.notifications.webhook.url,
        not_inserted_close_seconds=config.not_inserted_close_seconds,
    )


def _build_dispatcher_channels(
    config: MeatMcpConfig,
    secrets: MeatMcpSecrets,
) -> list[NotificationChannel]:
    """Construct only the enabled notification channels."""
    channels: list[NotificationChannel] = []
    if config.notifications.ntfy.enabled and secrets.notifications.ntfy.topic:
        channels.append(
            NtfyAdapter(
                topic=secrets.notifications.ntfy.topic,
                server_url=config.notifications.ntfy.server_url,
            )
        )
    if config.notifications.webhook.enabled and secrets.notifications.webhook.url:
        channels.append(
            WebhookAdapter(
                url=secrets.notifications.webhook.url,
                allow_insecure=config.notifications.webhook.allow_insecure,
                allow_local=config.notifications.webhook.allow_local,
            )
        )
    if config.notifications.macos.enabled:
        channels.append(MacOSAdapter())
    return channels


def _abort(message: str, code: int = 2) -> NoReturn:
    """Print ``message`` to stderr and exit with ``code``."""
    typer.echo(f"meat-mcp: {message}", err=True)
    raise typer.Exit(code=code)


# --- daemon ---------------------------------------------------------------


@app.command()
def daemon(
    config_path: Path | None = _CONFIG_PATH_OPTION,
    secrets_path: Path | None = _SECRETS_PATH_OPTION,
    socket_path: Path | None = _SOCKET_PATH_OPTION,
) -> None:
    """Start the long-running daemon (BLE + persistence + notifications + socket)."""
    config, secrets_obj = _load_or_die(config_path=config_path, secrets_path=secrets_path)
    configure_logging(level=config.logging.level)
    asyncio.run(_run_daemon(config, secrets_obj, socket_path=socket_path))


async def _run_daemon(
    config: MeatMcpConfig,
    secrets_obj: MeatMcpSecrets,
    *,
    socket_path: Path | None,
) -> None:
    """Run the daemon + socket server concurrently until SIGTERM/INT."""
    repo = await Repository.open(Path(config.storage.path))
    try:
        daemon_cfg = _to_daemon_config(config, secrets_obj, socket_path=socket_path)
        channels = _build_dispatcher_channels(config, secrets_obj)
        dispatcher = (
            RealDispatcher(repository=repo, channels=tuple(channels))
            if channels
            else NullDispatcher()
        )
        the_daemon = Daemon(repository=repo, config=daemon_cfg, dispatcher=dispatcher)
        server = SocketServer(
            daemon=the_daemon,
            repository=repo,
            socket_path=daemon_cfg.socket_path,
        )

        # Daemon owns SIGHUP/SIGTERM/SIGINT installation. Start the socket
        # server alongside daemon.run(); daemon.run() blocks until a stop
        # signal, then we tear the server down.
        await server.start()
        try:
            await the_daemon.run()
        finally:
            await server.stop()
    finally:
        await repo.close()


# --- mcp ------------------------------------------------------------------


@app.command()
def mcp(
    config_path: Path | None = _CONFIG_PATH_OPTION,
    secrets_path: Path | None = _SECRETS_PATH_OPTION,
    socket_path: Path | None = _SOCKET_PATH_OPTION,
) -> None:
    """Start the stdio MCP server (spawned by Claude Desktop / Claude Code)."""
    # Tolerate a missing config — Claude spawns this before the user has
    # necessarily run setup.
    try:
        config, _secrets = cfg_mod.load(config_path=config_path, secrets_path=secrets_path)
    except ConfigPermissionError as exc:
        typer.echo(f"meat-mcp: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    except ConfigError:
        config = MeatMcpConfig()

    configure_logging(level=config.logging.level)
    server = MeatMCPServer(socket_path=socket_path)
    asyncio.run(server.run_stdio())


# --- setup ----------------------------------------------------------------


@dataclass(frozen=True)
class _DiscoveredProbe:
    """A row in the setup-time discovery table."""

    serial: str
    color: str
    rssi: int


_NO_SCAN_OPTION = typer.Option(
    False,
    "--no-scan",
    help="Skip BLE discovery (used by CI smoke-install). Writes a probe-less config.",
)
_CONFIG_DIR_OPTION = typer.Option(
    None,
    "--config-dir",
    help="Override the config directory (used by tests).",
)
_INSTALL_SUPERVISOR_OPTION = typer.Option(
    True,
    "--install-supervisor/--no-install-supervisor",
    help="Render and write the platform's supervisor template.",
)
_SCAN_SECONDS_OPTION = typer.Option(
    30.0,
    "--scan-seconds",
    help="How long to scan for probes (default 30s).",
)


@app.command()
def setup(
    no_scan: bool = _NO_SCAN_OPTION,
    config_dir: Path | None = _CONFIG_DIR_OPTION,
    install_supervisor: bool = _INSTALL_SUPERVISOR_OPTION,
    scan_seconds: float = _SCAN_SECONDS_OPTION,
) -> None:
    """Discover probes, write config + secrets, print MCP client snippets."""
    cfg_dir = config_dir or default_config_dir()
    config_path = cfg_dir / "config.toml"
    secrets_path = cfg_dir / "secrets.toml"

    # Read existing files first so we don't re-echo the topic on re-runs.
    existing_config: MeatMcpConfig | None = None
    existing_secrets: MeatMcpSecrets | None = None
    if config_path.exists() or secrets_path.exists():
        try:
            existing_config, existing_secrets = cfg_mod.load(
                config_path=config_path, secrets_path=secrets_path
            )
        except ConfigPermissionError as exc:
            _abort(str(exc))
        except ConfigError as exc:
            _abort(f"existing config is invalid: {exc}")

    # Discover probes (or skip).
    discovered: list[_DiscoveredProbe] = []
    if not no_scan:
        try:
            discovered = asyncio.run(_scan_for_probes(scan_seconds))
        except Exception as exc:
            typer.echo(f"meat-mcp setup: BLE scan failed: {exc}", err=True)
            discovered = []

    # Build the new config + secrets.
    config = MeatMcpConfig(
        probes=[p.serial for p in discovered],
        notifications=NotificationsConfig(
            ntfy=NtfyConfig(enabled=True),
            webhook=WebhookConfig(enabled=False),
            macos=MacosConfig(enabled=sys.platform == "darwin"),
        ),
        storage=existing_config.storage if existing_config is not None else StorageConfig(),
        logging=existing_config.logging if existing_config is not None else LoggingConfig(),
        allow_writes=existing_config.allow_writes if existing_config is not None else False,
    )

    # Re-use the existing topic if present so re-runs don't churn it.
    existing_topic = (
        existing_secrets.notifications.ntfy.topic if existing_secrets is not None else None
    )
    topic_is_new = existing_topic is None
    topic = existing_topic or generate_ntfy_topic()
    existing_webhook_url = (
        existing_secrets.notifications.webhook.url if existing_secrets is not None else None
    )
    secrets_obj = MeatMcpSecrets(
        notifications=NotificationsSecrets(
            ntfy=NtfySecrets(topic=topic),
            webhook=WebhookSecrets(url=existing_webhook_url),
        )
    )

    cfg_mod.save(config, secrets_obj, config_path=config_path, secrets_path=secrets_path)

    # Print discovery results.
    if no_scan:
        typer.echo("meat-mcp setup: BLE scan skipped (--no-scan).")
    elif discovered:
        typer.echo(f"meat-mcp setup: discovered {len(discovered)} probe(s):")
        for p in discovered:
            typer.echo(f"  - {p.serial}  color={p.color}  rssi={p.rssi}dBm")
    else:
        typer.echo(
            "meat-mcp setup: no probes discovered. "
            "On macOS, ensure Bluetooth permission has been granted to your Terminal "
            "before installing the LaunchAgent. Re-run setup from Terminal once a "
            "probe is awake."
        )

    # Print Claude client snippets — both, verbatim per the plan.
    _print_claude_desktop_snippet()
    _print_claude_code_snippet()

    # Topic: only print on first generation.
    if topic_is_new:
        typer.echo("")
        typer.echo("Your ntfy topic (KEEP PRIVATE — anyone with this can publish to your phone):")
        typer.echo(f"  {config.notifications.ntfy.server_url.rstrip('/')}/{topic}")
        typer.echo("")
        typer.echo("Subscribe in the ntfy app on your phone. Re-run `meat-mcp rotate-ntfy-topic`")
        typer.echo("if you ever need to invalidate this topic.")
    else:
        typer.echo("")
        typer.echo("ntfy topic preserved from existing secrets.toml.")
        typer.echo("Use `meat-mcp rotate-ntfy-topic` to regenerate it.")

    # Supervisor templates.
    if install_supervisor:
        _install_supervisor(
            run_at_load_macos=len(discovered) >= 1,
            no_scan=no_scan,
        )

    # Exit code: success if probes discovered or --no-scan; else non-zero
    # so CI / scripts can detect "no probes".
    if not no_scan and not discovered:
        raise typer.Exit(code=1)


def _print_claude_desktop_snippet() -> None:
    snippet = {"mcpServers": {"meat-mcp": {"command": "meat-mcp", "args": ["mcp"]}}}
    typer.echo("")
    typer.echo(
        "Claude Desktop — paste this into "
        "~/Library/Application Support/Claude/claude_desktop_config.json:"
    )
    typer.echo(json.dumps(snippet, indent=2))


def _print_claude_code_snippet() -> None:
    typer.echo("")
    typer.echo("Claude Code — run this command:")
    typer.echo("  claude mcp add --transport stdio --scope user meat-mcp -- meat-mcp mcp")


async def _scan_for_probes(seconds: float) -> list[_DiscoveredProbe]:
    """Scan for Combustion probes for ``seconds`` seconds.

    Returns a stable-sorted list (strongest RSSI first). Each unique
    serial appears once even if it advertises multiple times.
    """
    # Local import to keep ``meat-mcp --help`` from importing bleak's
    # backend stack (which can be slow on cold caches).
    from meat_mcp.daemon.scanner import CombustionScanner, ProbeDiscovery

    discoveries: dict[str, _DiscoveredProbe] = {}

    async def on_discovery(d: ProbeDiscovery) -> None:
        serial = d.advertisement.serial
        # Always keep the row with the strongest RSSI we've seen.
        existing = discoveries.get(serial)
        if existing is None or d.rssi > existing.rssi:
            discoveries[serial] = _DiscoveredProbe(
                serial=serial,
                color=str(int(d.advertisement.color)),
                rssi=d.rssi,
            )

    scanner = CombustionScanner(on_discovery=on_discovery)
    await scanner.start()
    try:
        await asyncio.sleep(seconds)
    finally:
        await scanner.stop()

    return sorted(discoveries.values(), key=lambda p: p.rssi, reverse=True)


# --- supervisor templates -------------------------------------------------


_TEMPLATES_DIR = Path(__file__).resolve().parent.parent.parent / "templates"


def _install_supervisor(*, run_at_load_macos: bool, no_scan: bool) -> None:
    """Render and place the platform's supervisor template."""
    if sys.platform == "darwin":
        _install_macos_plist(run_at_load=run_at_load_macos, no_scan=no_scan)
    elif sys.platform.startswith("linux"):
        _install_linux_systemd_unit()
    else:
        typer.echo(
            f"meat-mcp setup: no supervisor template available for platform "
            f"{sys.platform!r}; skipping."
        )


def _render_template(template_name: str, mapping: dict[str, str]) -> str:
    """Read ``templates/<name>.in`` and ``$VAR``-substitute via ``string.Template``."""
    template_path = _TEMPLATES_DIR / template_name
    text = template_path.read_text(encoding="utf-8")
    return string.Template(text).safe_substitute(mapping)


def _resolve_program_path() -> str:
    """Locate the installed ``meat-mcp`` executable."""
    located = shutil.which("meat-mcp")
    if located:
        return located
    return sys.argv[0] or "meat-mcp"


def _install_macos_plist(*, run_at_load: bool, no_scan: bool) -> None:
    """Render the LaunchAgent plist and write it to ``~/Library/LaunchAgents``."""
    program = _resolve_program_path()
    data_dir = user_data_path("meat-mcp", appauthor=False)
    log_dir = data_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    rendered = _render_template(
        "launchd/com.meatmcp.daemon.plist.in",
        {
            "PROGRAM": program,
            "RUN_AT_LOAD": "true" if run_at_load else "false",
            "DATA_DIR": str(data_dir),
            "LOG_DIR": str(log_dir),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/local/bin"),
        },
    )

    target_dir = Path.home() / "Library" / "LaunchAgents"
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / "com.meatmcp.daemon.plist"
    target.write_text(rendered, encoding="utf-8")
    typer.echo(f"meat-mcp setup: wrote LaunchAgent plist to {target}")
    if not run_at_load:
        if no_scan:
            typer.echo(
                "  RunAtLoad=false (no probes scanned). After your first successful "
                "cook, edit the plist to flip RunAtLoad to <true/> if you want it to "
                "start on login."
            )
        else:
            typer.echo(
                "  RunAtLoad=false (no probes discovered). Recovery: run `meat-mcp "
                "daemon` from Terminal so macOS prompts for Bluetooth permission, "
                "complete a first cook, then edit the plist to flip RunAtLoad."
            )


def _install_linux_systemd_unit() -> None:
    """Verify ``loginctl Linger=yes`` and then render the systemd unit."""
    user = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
    if not user:
        typer.echo(
            "meat-mcp setup: cannot determine current user; skipping systemd install. "
            "Set USER and re-run."
        )
        return
    linger = _check_linger(user)
    if not linger:
        typer.echo(
            "meat-mcp setup: refusing to install systemd unit because user-linger is OFF. "
            f"Run: sudo loginctl enable-linger {user}\n"
            "  Without linger your daemon dies when you log out — that's the "
            "'Daemon stops when I close my SSH session' bug. Re-run setup once linger is on."
        )
        return

    program = _resolve_program_path()
    rendered = _render_template(
        "systemd/meat-mcp.service.in",
        {"PROGRAM": program},
    )
    target_dir = Path.home() / ".config" / "systemd" / "user"
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / "meat-mcp.service"
    target.write_text(rendered, encoding="utf-8")
    typer.echo(f"meat-mcp setup: wrote systemd unit to {target}")
    typer.echo("  Enable on login with: systemctl --user enable --now meat-mcp.service")


def _check_linger(user: str) -> bool:
    """Best-effort check for ``loginctl show-user $USER -p Linger``."""
    try:
        out = subprocess.run(
            ["loginctl", "show-user", user, "-p", "Linger"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5.0,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    if out.returncode != 0:
        return False
    text = out.stdout.strip()
    return text.lower().endswith("=yes")


# --- diagnose -------------------------------------------------------------


_DIAGNOSE_SOCKET_OPTION = typer.Option(
    None,
    "--socket",
    help="Override the daemon socket path.",
)


@app.command()
def diagnose(socket_path: Path | None = _DIAGNOSE_SOCKET_OPTION) -> None:
    """Report daemon health: uptime / probe count / queue depth / persistence errors."""
    target = socket_path or default_socket_path()
    exit_code = asyncio.run(_run_diagnose(target))
    raise typer.Exit(code=exit_code)


async def _run_diagnose(socket_path: Path) -> int:
    """Run the diagnose RPC and the local supervisor health check."""
    daemon_ok = False
    client = DaemonSocketClient(socket_path, startup_wait_seconds=2.0)
    try:
        try:
            data = await client.call("diagnose")
        except DaemonUnreachableError as exc:
            typer.echo(
                f"meat-mcp diagnose: daemon not reachable at {socket_path} ({exc.reason}).",
                err=True,
            )
            typer.echo("  Try: meat-mcp daemon", err=True)
        except RemoteError as exc:
            typer.echo(f"meat-mcp diagnose: daemon error: {exc}", err=True)
        except DaemonClientError as exc:
            typer.echo(f"meat-mcp diagnose: RPC error: {exc}", err=True)
        else:
            daemon_ok = True
            _print_diagnose(data)
    finally:
        await client.close()

    supervisor_ok = _print_supervisor_health()

    if daemon_ok and supervisor_ok:
        return 0
    return 1


def _print_diagnose(data: dict[str, Any]) -> None:
    """Pretty-print the daemon's diagnose payload."""
    uptime_ms = data.get("uptime_ms", 0)
    probes = data.get("probes", 0)
    samples = data.get("samples", 0)
    events = data.get("events", 0)
    queue_depth = data.get("queue_depth", 0)
    persistence_errors = data.get("persistence_error_count", 0)
    last_sample_age_ms = data.get("last_sample_age_ms")

    typer.echo("daemon: running")
    typer.echo(f"  uptime:        {_fmt_duration_ms(int(uptime_ms or 0))}")
    typer.echo(f"  probes:        {probes}")
    typer.echo(f"  samples:       {samples}")
    typer.echo(f"  events:        {events}")
    typer.echo(f"  queue depth:   {queue_depth}")
    typer.echo(f"  persistence errors: {persistence_errors}")
    if last_sample_age_ms is not None:
        typer.echo(f"  last sample:   {_fmt_duration_ms(int(last_sample_age_ms))} ago")


def _fmt_duration_ms(ms: int) -> str:
    """Compact human duration: ``1m23s``, ``45s``, ``2h``."""
    if ms < 1000:
        return f"{ms}ms"
    seconds = ms // 1000
    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    seconds = seconds % 60
    if minutes < 60:
        return f"{minutes}m{seconds}s"
    hours = minutes // 60
    minutes = minutes % 60
    return f"{hours}h{minutes}m"


def _print_supervisor_health() -> bool:
    """Per-platform supervisor probe (launchctl on macOS, systemctl on Linux)."""
    if sys.platform == "darwin":
        return _check_launchctl()
    if sys.platform.startswith("linux"):
        return _check_systemctl()
    return True  # No supervisor concept; treat as OK.


def _check_launchctl() -> bool:
    """Run ``launchctl print gui/$UID/com.meatmcp.daemon`` and look for ``state = running``."""
    target = f"gui/{os.getuid()}/com.meatmcp.daemon"
    try:
        out = subprocess.run(
            ["launchctl", "print", target],
            capture_output=True,
            text=True,
            check=False,
            timeout=5.0,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        typer.echo("supervisor: launchctl not available; skipping check")
        return True
    if out.returncode != 0:
        typer.echo("supervisor: LaunchAgent not loaded (launchctl print returned non-zero)")
        return False
    if "state = running" in out.stdout:
        typer.echo("supervisor: LaunchAgent running")
        return True
    typer.echo("supervisor: LaunchAgent loaded but not in `state = running`")
    return False


def _check_systemctl() -> bool:
    """Run ``systemctl --user is-active meat-mcp`` and check exit + output."""
    try:
        out = subprocess.run(
            ["systemctl", "--user", "is-active", "meat-mcp"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5.0,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        typer.echo("supervisor: systemctl not available; skipping check")
        return True
    if out.returncode == 0 and out.stdout.strip() == "active":
        typer.echo("supervisor: systemd unit active")
        return True
    typer.echo(f"supervisor: systemd unit not active (state={out.stdout.strip()!r})")
    return False


# --- reset-cook -----------------------------------------------------------


_RESET_PROBE_SERIAL_ARG = typer.Argument(..., help="Probe serial to reset.")


@app.command(name="reset-cook")
def reset_cook(
    probe_serial: str = _RESET_PROBE_SERIAL_ARG,
    socket_path: Path | None = _SOCKET_PATH_OPTION,
) -> None:
    """Force-close + reopen the cook segmenter for a probe."""
    target = socket_path or default_socket_path()
    asyncio.run(_run_reset_cook(target, probe_serial))


async def _run_reset_cook(socket_path: Path, probe_serial: str) -> None:
    client = DaemonSocketClient(socket_path, startup_wait_seconds=2.0)
    try:
        await client.call("reset_cook", {"probe_serial": probe_serial})
        typer.echo(f"meat-mcp reset-cook: cook segmenter reset for probe {probe_serial}")
    except DaemonUnreachableError as exc:
        typer.echo(
            f"meat-mcp reset-cook: daemon not reachable at {socket_path} ({exc.reason}).",
            err=True,
        )
        raise typer.Exit(code=1) from exc
    except RemoteError as exc:
        typer.echo(f"meat-mcp reset-cook: daemon error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    except DaemonClientError as exc:
        typer.echo(f"meat-mcp reset-cook: RPC error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    finally:
        await client.close()


# --- rotate-ntfy-topic ----------------------------------------------------


@app.command(name="rotate-ntfy-topic")
def rotate_ntfy_topic(
    config_path: Path | None = _CONFIG_PATH_OPTION,
    secrets_path: Path | None = _SECRETS_PATH_OPTION,
    socket_path: Path | None = _SOCKET_PATH_OPTION,
) -> None:
    """Regenerate the ntfy bearer topic and SIGHUP the daemon."""
    config, secrets_obj = _load_or_die(config_path=config_path, secrets_path=secrets_path)
    new_topic = generate_ntfy_topic()
    new_secrets = MeatMcpSecrets(
        notifications=NotificationsSecrets(
            ntfy=NtfySecrets(topic=new_topic),
            webhook=WebhookSecrets(url=secrets_obj.notifications.webhook.url),
        )
    )
    cfg_mod.save(config, new_secrets, config_path=config_path, secrets_path=secrets_path)

    target_socket = socket_path or default_socket_path()
    pid_file = default_pid_path(target_socket)
    if pid_file.exists():
        try:
            pid_text = pid_file.read_text(encoding="ascii").strip()
            pid = int(pid_text)
        except (OSError, ValueError):
            typer.echo(
                "meat-mcp rotate-ntfy-topic: PID file unreadable; daemon will pick up "
                "the new topic on next start."
            )
        else:
            try:
                os.kill(pid, signal.SIGHUP)
                typer.echo(f"meat-mcp rotate-ntfy-topic: SIGHUP sent to daemon (pid={pid}).")
            except ProcessLookupError:
                typer.echo(
                    "meat-mcp rotate-ntfy-topic: daemon not running (stale PID file); "
                    "new topic will be picked up on next start."
                )
            except PermissionError:
                typer.echo(
                    f"meat-mcp rotate-ntfy-topic: cannot signal pid {pid} (permission denied)."
                )
    else:
        typer.echo(
            "meat-mcp rotate-ntfy-topic: daemon not running; "
            "new topic will be picked up on next start."
        )

    typer.echo("")
    typer.echo("Your new ntfy topic:")
    typer.echo(f"  {config.notifications.ntfy.server_url.rstrip('/')}/{new_topic}")


# --- main shim ------------------------------------------------------------


def main() -> None:  # pragma: no cover - thin shim
    sys.exit(app())


if __name__ == "__main__":  # pragma: no cover
    main()


__all__ = ["app", "main"]
