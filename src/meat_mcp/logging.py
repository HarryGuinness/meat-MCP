"""Structlog redaction processors and logging configuration.

The notification dispatchers (U5) are the highest-risk leak surface in the
project: ntfy topics double as bearer secrets, webhook URLs may embed
tokens, and probe serials are weak personal identifiers. This module owns
the redaction chain that every component (daemon, MCP server, CLI) plugs
into.

Two processors do the work:

- :func:`redact_secrets` masks any field whose key matches the
  case-insensitive regex ``^(topic|url|webhook|token|secret|api_key|password)$``
  with the literal string ``"***"``. The walk is recursive so nested
  contexts (e.g. ``log.info("config", payload={"webhook": "..."})``) are
  caught too.
- :func:`truncate_serial` shortens any field literally named
  ``probe_serial`` to ``"***" + last_4_chars`` whenever the log level is
  below DEBUG. At DEBUG (and above, e.g. operator-driven verbose runs)
  the full serial is preserved for traceability.

:func:`configure_logging` wires both into the structlog pipeline along
with the JSON renderer and force-mutes the ``httpx``, ``bleak``, and
``bleak_retry_connector`` loggers to WARNING so their DEBUG output
(which would otherwise carry full URLs and BLE addresses) cannot leak.
"""

from __future__ import annotations

import logging
import re
from typing import Any

import structlog

# Keys that should be masked entirely. Match is case-insensitive against
# the full key name (anchored regex) — partial matches like
# ``webhook_count`` are intentionally NOT redacted to avoid swallowing
# unrelated counters.
_SECRET_KEY_RE = re.compile(
    r"^(topic|url|webhook|token|secret|api_key|password)$",
    re.IGNORECASE,
)

_REDACTED = "***"

_PROBE_SERIAL_KEY = "probe_serial"


def _redact_value(value: Any) -> Any:
    """Recursively redact ``value`` in-place, returning the redacted form.

    Lists and tuples are walked (and a new list is returned) so nested
    payloads inside an ``extra`` dict or a structured event get the same
    treatment. Anything that isn't a dict/list/tuple is returned as-is —
    primitive leaves were already redacted at the dict level.
    """
    if isinstance(value, dict):
        return {k: _redact_or_descend(k, v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_value(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_redact_value(v) for v in value)
    return value


def _redact_or_descend(key: str, value: Any) -> Any:
    """For a (key, value) pair, either redact the value or recurse into it."""
    if isinstance(key, str) and _SECRET_KEY_RE.match(key):
        return _REDACTED
    return _redact_value(value)


def redact_secrets(
    _logger: Any,
    _method_name: str,
    event_dict: dict[str, Any],
) -> dict[str, Any]:
    """Structlog processor: mask any secret-shaped key with ``"***"``.

    The redaction is structural (key name based), not value based, so a
    legitimate URL that happens to be in a key called ``url`` is still
    masked — the whole point is to enforce a no-secrets-in-logs invariant
    even if the caller forgets.
    """
    return {k: _redact_or_descend(k, v) for k, v in event_dict.items()}


def _truncate_probe_serial_value(value: Any) -> str:
    """Replace ``value`` with ``"***" + last_4_chars`` (best-effort string coerce)."""
    text = value if isinstance(value, str) else str(value)
    return _REDACTED + text[-4:]


def truncate_serial(
    _logger: Any,
    method_name: str,
    event_dict: dict[str, Any],
) -> dict[str, Any]:
    """Structlog processor: shorten ``probe_serial`` outside DEBUG to last-4 only.

    The decision is taken from ``method_name`` (the structlog level) rather
    than the underlying logger's effective level, because by the time the
    processor runs the per-record level is what matters. ``debug`` is the
    only level that retains the full serial.
    """
    if method_name == "debug":
        return event_dict
    if _PROBE_SERIAL_KEY in event_dict:
        event_dict[_PROBE_SERIAL_KEY] = _truncate_probe_serial_value(event_dict[_PROBE_SERIAL_KEY])
    return event_dict


def configure_logging(level: str = "INFO") -> None:
    """Configure structlog + stdlib logging for the meat-mcp process.

    Sets up the redaction chain (``redact_secrets`` then
    ``truncate_serial``) ahead of the JSON renderer, sends everything
    through the stdlib root logger at ``level``, and force-mutes the
    ``httpx``/``bleak``/``bleak_retry_connector`` library loggers to
    WARNING so their DEBUG output (which contains full URLs and BLE
    addresses) cannot leak even when the daemon runs at DEBUG.
    """
    log_level = getattr(logging, level.upper(), logging.INFO)

    # Stdlib logging: simple root setup; processors run before this.
    logging.basicConfig(level=log_level, format="%(message)s")

    # Library loggers that carry sensitive payloads at DEBUG: clamp.
    for name in ("httpx", "bleak", "bleak_retry_connector"):
        logging.getLogger(name).setLevel(logging.WARNING)

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            redact_secrets,
            truncate_serial,
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(log_level),
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=True,
    )


__all__ = [
    "configure_logging",
    "redact_secrets",
    "truncate_serial",
]
