"""Pydantic config schema for ``config.toml`` + ``secrets.toml``.

The config is split across two TOML files so secrets (ntfy bearer topic,
webhook URLs that may embed tokens) live separately from the
non-sensitive runtime knobs. Both files are written with mode ``0600``
inside a parent directory at mode ``0700``; load-time enforcement
refuses to start if either file is wider than ``0600`` (a
defense-in-depth catch — setup writes them tight, but a user editing
later might widen).

Why split files
---------------

1. **Diff hygiene.** ``config.toml`` is the file you'd happily put under
   version control or paste into a bug report. ``secrets.toml`` is the
   one that must NEVER end up in either.
2. **Rotation.** ``meat-mcp rotate-ntfy-topic`` mutates only the
   secrets file — the same file that's already on the user's
   ``.gitignore`` for dotfile repos.
3. **Validation surface.** Webhook URL validation (U5) runs at load
   time against the secrets file; bad URLs surface there rather than
   buried inside config.toml.

Hot-reloadable metadata
-----------------------

Each :class:`MeatMcpConfig` field that the daemon can hot-reload via
SIGHUP is tagged ``reloadable=True`` in :func:`pydantic.Field`'s
``json_schema_extra``. The :meth:`MeatMcpConfig.reloadable_fields`
classmethod returns the matching set of *daemon-internal* field names
so it can be cross-checked against
:data:`meat_mcp.daemon.HOT_RELOADABLE_FIELDS`.
"""

from __future__ import annotations

import contextlib
import logging
import os
import secrets
import stat
import tomllib
from pathlib import Path
from typing import Any

import structlog
from platformdirs import user_config_path
from pydantic import BaseModel, ConfigDict, Field

_SLOG = structlog.get_logger(__name__)
_LOG = logging.getLogger(__name__)


# Errors -------------------------------------------------------------------


class ConfigError(Exception):
    """Base class for config-loading failures."""


class ConfigPermissionError(ConfigError):
    """A config or secrets file's mode is wider than ``0o600``.

    Carries the path and the offending mode so the CLI surface can
    print a precise ``chmod 600 <path>`` recovery command.
    """

    def __init__(self, path: Path, mode: int) -> None:
        self.path = path
        self.mode = mode
        super().__init__(
            f"refusing to load {path}: mode is {oct(mode)} but must be 0o600. Run: chmod 600 {path}"
        )


# Internal annotation key for daemon-side field names ---------------------

#: Field's ``json_schema_extra`` may carry ``daemon_field`` to stamp the
#: name the field reduces to in :data:`meat_mcp.daemon.HOT_RELOADABLE_FIELDS`.
_DAEMON_FIELD_KEY = "daemon_field"


# Path helpers -------------------------------------------------------------


def default_config_dir() -> Path:
    """Default config directory on the current platform.

    macOS: ``~/Library/Application Support/meat-mcp``. Linux/Windows:
    ``platformdirs.user_config_dir("meat-mcp")``. The plan ties paths
    to ``platformdirs`` everywhere — only macOS gets the
    Application-Support form per its long-standing convention.
    """
    return user_config_path("meat-mcp", appauthor=False)


def default_config_path() -> Path:
    """Default ``config.toml`` location."""
    return default_config_dir() / "config.toml"


def default_secrets_path() -> Path:
    """Default ``secrets.toml`` location."""
    return default_config_dir() / "secrets.toml"


# Pydantic models ----------------------------------------------------------


class NtfyConfig(BaseModel):
    """``[notifications.ntfy]`` — non-secret ntfy settings.

    The bearer ``topic`` lives in :class:`NtfySecrets` so the public
    config can be shared without leaking it.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(
        default=False,
        json_schema_extra={"reloadable": True, _DAEMON_FIELD_KEY: "ntfy_enabled"},
    )
    server_url: str = Field(default="https://ntfy.sh")


class WebhookConfig(BaseModel):
    """``[notifications.webhook]`` — non-secret webhook settings."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(
        default=False,
        json_schema_extra={"reloadable": True, _DAEMON_FIELD_KEY: "webhook_enabled"},
    )
    allow_insecure: bool = Field(default=False)
    allow_local: bool = Field(default=False)


class MacosConfig(BaseModel):
    """``[notifications.macos]`` — macOS Notification Center channel."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(
        default=False,
        json_schema_extra={"reloadable": True, _DAEMON_FIELD_KEY: "macos_enabled"},
    )


class NotificationsConfig(BaseModel):
    """``[notifications]`` — top-level channel toggles.

    Each channel gets its own subsection so adding a future channel
    (Slack, email, …) is purely additive — no rename of an existing key.
    """

    model_config = ConfigDict(extra="forbid")

    ntfy: NtfyConfig = Field(default_factory=NtfyConfig)
    webhook: WebhookConfig = Field(default_factory=WebhookConfig)
    macos: MacosConfig = Field(default_factory=MacosConfig)


class StorageConfig(BaseModel):
    """``[storage]`` — SQLite database location and retention.

    Path is restart-only (the daemon opens the database at startup and
    holds the connection); :meth:`MeatMcpConfig.reloadable_fields` does
    NOT include ``storage_path``.
    """

    model_config = ConfigDict(extra="forbid")

    path: Path = Field(default=Path("./meat.db"))
    retention_days: int = Field(default=90, ge=1)


class MilestonesConfig(BaseModel):
    """``[milestones]`` — minutes-before-ready to fire ETA notifications."""

    model_config = ConfigDict(extra="forbid")

    eta_minutes: list[int] = Field(
        default_factory=lambda: [60, 30, 10],
        json_schema_extra={"reloadable": True, _DAEMON_FIELD_KEY: "milestones_minutes"},
    )


class LoggingConfig(BaseModel):
    """``[logging]`` — verbosity + destination."""

    model_config = ConfigDict(extra="forbid")

    level: str = Field(
        default="INFO",
        json_schema_extra={"reloadable": True, _DAEMON_FIELD_KEY: "log_verbosity"},
    )
    destination: str = Field(default="stdout")


class MeatMcpConfig(BaseModel):
    """Top-level non-secret config (``config.toml``)."""

    model_config = ConfigDict(extra="forbid")

    probes: list[str] = Field(default_factory=list)
    notifications: NotificationsConfig = Field(default_factory=NotificationsConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    milestones: MilestonesConfig = Field(default_factory=MilestonesConfig)
    allow_writes: bool = Field(
        default=False,
        json_schema_extra={"reloadable": True, _DAEMON_FIELD_KEY: "allow_writes"},
    )
    not_inserted_close_seconds: int = Field(
        default=300,
        ge=10,
        json_schema_extra={
            "reloadable": True,
            _DAEMON_FIELD_KEY: "not_inserted_close_seconds",
        },
    )
    logging: LoggingConfig = Field(default_factory=LoggingConfig)

    @classmethod
    def reloadable_fields(cls) -> frozenset[str]:
        """Return the daemon-internal names of every reloadable field.

        Walks the model recursively, picks up any field whose
        ``json_schema_extra`` carries ``reloadable=True``, and emits the
        ``daemon_field`` name (the field's projection into the daemon's
        flat config namespace). The return value should equal
        :data:`meat_mcp.daemon.HOT_RELOADABLE_FIELDS`.
        """
        names: set[str] = set()
        _collect_reloadable(cls, names)
        return frozenset(names)


def _collect_reloadable(model: type[BaseModel], names: set[str]) -> None:
    """Recurse into a Pydantic model, collecting reloadable field names."""
    for finfo in model.model_fields.values():
        extra = finfo.json_schema_extra
        if isinstance(extra, dict) and extra.get("reloadable"):
            daemon_name = extra.get(_DAEMON_FIELD_KEY)
            if isinstance(daemon_name, str):
                names.add(daemon_name)
        # Recurse into nested model annotations.
        annotation = finfo.annotation
        if isinstance(annotation, type) and issubclass(annotation, BaseModel):
            _collect_reloadable(annotation, names)


class NtfySecrets(BaseModel):
    """``[notifications.ntfy]`` inside ``secrets.toml`` — the bearer topic."""

    model_config = ConfigDict(extra="forbid")

    topic: str | None = Field(default=None)


class WebhookSecrets(BaseModel):
    """``[notifications.webhook]`` inside ``secrets.toml`` — the URL."""

    model_config = ConfigDict(extra="forbid")

    url: str | None = Field(default=None)


class NotificationsSecrets(BaseModel):
    """Top-level ``[notifications]`` table inside ``secrets.toml``."""

    model_config = ConfigDict(extra="forbid")

    ntfy: NtfySecrets = Field(default_factory=NtfySecrets)
    webhook: WebhookSecrets = Field(default_factory=WebhookSecrets)


class MeatMcpSecrets(BaseModel):
    """Top-level secrets file (``secrets.toml``)."""

    model_config = ConfigDict(extra="forbid")

    notifications: NotificationsSecrets = Field(default_factory=NotificationsSecrets)


# Topic generation ---------------------------------------------------------


def generate_ntfy_topic() -> str:
    """Return a fresh ntfy topic suitable for ``secrets.toml``.

    Uses :func:`secrets.token_urlsafe` for 24 bytes of entropy
    (≈32-char URL-safe). The plan specifies **no ``meat-`` prefix** —
    a predictable prefix makes ntfy topics cheaply enumerable, which
    is the SEC-3 finding from the doc-review pass.
    """
    return secrets.token_urlsafe(24)


# Permissions / atomic save -----------------------------------------------


_REQUIRED_FILE_MODE = 0o600
_REQUIRED_DIR_MODE = 0o700
# stat.S_IMODE returns mode bits only — we compare against the required
# value bitwise.
_FILE_MODE_MASK = 0o777


def _refuse_if_world_or_group_readable(path: Path) -> None:
    """Raise :class:`ConfigPermissionError` if ``path``'s mode is wider than 0600."""
    mode = stat.S_IMODE(path.stat().st_mode) & _FILE_MODE_MASK
    # Any bit outside 0o600 (owner read+write only) is "wider".
    if mode & ~_REQUIRED_FILE_MODE:
        raise ConfigPermissionError(path, mode)


def _warn_if_parent_dir_loose(path: Path) -> None:
    """Log a warning if ``path``'s parent dir is wider than ``0o700``.

    This is a warning, not an error — it shouldn't refuse to start over
    a slightly-loose parent dir, but the user should know.
    """
    parent = path.parent
    if not parent.exists():
        return
    mode = stat.S_IMODE(parent.stat().st_mode) & _FILE_MODE_MASK
    if mode & ~_REQUIRED_DIR_MODE:
        _SLOG.warning(
            "config parent directory has wider mode than 0o700",
            parent_dir=str(parent),
            mode=oct(mode),
        )


def _read_toml(path: Path) -> dict[str, Any]:
    with path.open("rb") as fh:
        return tomllib.load(fh)


# Hand-rolled TOML emitter ------------------------------------------------
#
# We only need to emit the schema we control here — strings, bools, ints,
# lists of ints/strings, and (one level of) sub-tables. ``tomli-w`` would
# do this for us but isn't pinned, so a tiny purpose-built emitter keeps
# the dependency surface narrow.


def _toml_escape_string(value: str) -> str:
    """Escape a string for TOML basic-string output."""
    out = []
    for ch in value:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ord(ch) < 0x20:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def _toml_emit_value(value: Any) -> str:
    """Render a single TOML value (scalar or 1-D list)."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        return _toml_escape_string(value)
    if isinstance(value, Path):
        return _toml_escape_string(str(value))
    if value is None:
        # TOML has no null — caller must skip None values.
        raise ValueError("None cannot be encoded in TOML; caller must drop the key")
    if isinstance(value, list):
        return "[" + ", ".join(_toml_emit_value(v) for v in value) + "]"
    raise TypeError(f"unsupported TOML type: {type(value).__name__}")


def _dump_toml(data: dict[str, Any]) -> str:
    """Render a 2-level-deep TOML document.

    Schema-aware: top-level scalars first, then ``[section]`` and
    ``[section.subsection]`` headers. Skips keys whose value is None.
    """
    lines: list[str] = []

    # Top-level scalars first.
    for key, value in data.items():
        if isinstance(value, dict):
            continue
        if value is None:
            continue
        lines.append(f"{key} = {_toml_emit_value(value)}")
    if lines:
        lines.append("")

    # Then sections.
    for key, value in data.items():
        if not isinstance(value, dict):
            continue
        _emit_section(lines, [key], value)

    return "\n".join(lines).rstrip() + "\n"


def _emit_section(lines: list[str], path: list[str], section: dict[str, Any]) -> None:
    """Emit one ``[a.b]`` section and recurse into its sub-dicts."""
    header = ".".join(path)
    lines.append(f"[{header}]")
    for key, value in section.items():
        if isinstance(value, dict):
            continue
        if value is None:
            continue
        lines.append(f"{key} = {_toml_emit_value(value)}")
    lines.append("")
    for key, value in section.items():
        if isinstance(value, dict):
            _emit_section(lines, [*path, key], value)


def _write_atomic(path: Path, content: str, mode: int = _REQUIRED_FILE_MODE) -> None:
    """Atomically write ``content`` to ``path`` with ``mode``.

    Uses a temp file in the same directory + ``os.rename`` so a reader
    never observes a half-written file. Sets the mode via ``os.open``
    so we don't briefly expose a wider-than-required file.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):  # best-effort parent-dir tightening
        os.chmod(path.parent, _REQUIRED_DIR_MODE)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(
        tmp,
        os.O_CREAT | os.O_WRONLY | os.O_TRUNC,
        mode,
    )
    try:
        os.write(fd, content.encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(tmp, mode)
    os.rename(tmp, path)


# Load / save --------------------------------------------------------------


def load(
    config_path: Path | None = None,
    secrets_path: Path | None = None,
) -> tuple[MeatMcpConfig, MeatMcpSecrets]:
    """Load + validate ``config.toml`` and ``secrets.toml``.

    Missing files are treated as "use defaults" — so a fresh install
    works without writing files first. (The CLI's ``setup`` command is
    what actually writes them.) Permission too wide → raises
    :class:`ConfigPermissionError`.

    Pydantic's validation errors propagate up; the caller (CLI) prints
    them. Each unknown key in the TOML is an error because the models
    set ``extra="forbid"``.
    """
    config_path = config_path or default_config_path()
    secrets_path = secrets_path or default_secrets_path()

    config_data: dict[str, Any] = {}
    secrets_data: dict[str, Any] = {}

    if config_path.exists():
        _refuse_if_world_or_group_readable(config_path)
        _warn_if_parent_dir_loose(config_path)
        config_data = _read_toml(config_path)

    if secrets_path.exists():
        _refuse_if_world_or_group_readable(secrets_path)
        _warn_if_parent_dir_loose(secrets_path)
        secrets_data = _read_toml(secrets_path)

    return MeatMcpConfig.model_validate(config_data), MeatMcpSecrets.model_validate(secrets_data)


def save(
    config: MeatMcpConfig,
    secrets_obj: MeatMcpSecrets,
    config_path: Path | None = None,
    secrets_path: Path | None = None,
) -> None:
    """Atomically write both config files at mode 0600 with parent at 0700.

    The two files are written independently — a crash between them is
    survivable, since :func:`load` tolerates a missing file.
    """
    config_path = config_path or default_config_path()
    secrets_path = secrets_path or default_secrets_path()

    config_data = config.model_dump(mode="json")
    secrets_data = secrets_obj.model_dump(mode="json")

    _write_atomic(config_path, _dump_toml(config_data))
    _write_atomic(secrets_path, _dump_toml(secrets_data))


__all__ = [
    "ConfigError",
    "ConfigPermissionError",
    "LoggingConfig",
    "MacosConfig",
    "MeatMcpConfig",
    "MeatMcpSecrets",
    "MilestonesConfig",
    "NotificationsConfig",
    "NotificationsSecrets",
    "NtfyConfig",
    "NtfySecrets",
    "StorageConfig",
    "WebhookConfig",
    "WebhookSecrets",
    "default_config_dir",
    "default_config_path",
    "default_secrets_path",
    "generate_ntfy_topic",
    "load",
    "save",
]
