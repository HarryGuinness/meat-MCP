"""Tests for the structlog redaction processor and probe-serial truncation.

These tests directly invoke the processors with synthetic ``event_dict``
inputs rather than going through structlog's full pipeline, so the
behaviour we assert is exactly what the processor contributes — no
risk of an upstream processor (TimeStamper, etc.) masking a regression.
"""

from __future__ import annotations

import io
import logging
from contextlib import redirect_stdout

import structlog

from meat_mcp.logging import (
    configure_logging,
    redact_secrets,
    truncate_serial,
)

# --- redact_secrets -------------------------------------------------------


def test_redact_secrets_masks_topic() -> None:
    out = redact_secrets(None, "info", {"event": "ntfy", "topic": "shh-secret"})
    assert out["topic"] == "***"


def test_redact_secrets_masks_url() -> None:
    out = redact_secrets(None, "info", {"event": "post", "url": "https://x.example/hook"})
    assert out["url"] == "***"


def test_redact_secrets_masks_webhook() -> None:
    out = redact_secrets(None, "info", {"webhook": "https://x.example/hook"})
    assert out["webhook"] == "***"


def test_redact_secrets_masks_token_secret_apikey_password() -> None:
    out = redact_secrets(
        None,
        "info",
        {"token": "abc", "secret": "def", "api_key": "ghi", "password": "jkl"},
    )
    assert out == {"token": "***", "secret": "***", "api_key": "***", "password": "***"}


def test_redact_secrets_is_case_insensitive() -> None:
    out = redact_secrets(None, "info", {"TOPIC": "shh", "Url": "https://x.example"})
    assert out["TOPIC"] == "***"
    assert out["Url"] == "***"


def test_redact_secrets_does_not_mask_partial_matches() -> None:
    """``url_count`` is unrelated; ``webhook_enabled`` is config; not redacted."""
    out = redact_secrets(
        None,
        "info",
        {"url_count": 3, "webhook_enabled": True, "is_secret_config": False},
    )
    assert out["url_count"] == 3
    assert out["webhook_enabled"] is True
    assert out["is_secret_config"] is False


def test_redact_secrets_recurses_into_nested_dict() -> None:
    out = redact_secrets(
        None,
        "info",
        {
            "event": "config",
            "payload": {"webhook": "https://x.example", "port": 8080},
        },
    )
    assert out["payload"]["webhook"] == "***"
    assert out["payload"]["port"] == 8080


def test_redact_secrets_recurses_into_lists() -> None:
    out = redact_secrets(
        None,
        "info",
        {"items": [{"topic": "secret-1"}, {"topic": "secret-2"}]},
    )
    assert out["items"][0]["topic"] == "***"
    assert out["items"][1]["topic"] == "***"


def test_redact_secrets_leaves_unrelated_keys_alone() -> None:
    out = redact_secrets(None, "info", {"event": "hello", "count": 42})
    assert out == {"event": "hello", "count": 42}


# --- truncate_serial ------------------------------------------------------


def test_truncate_serial_masks_below_debug() -> None:
    out = truncate_serial(None, "info", {"probe_serial": "ABCDE1234"})
    assert out["probe_serial"] == "***1234"


def test_truncate_serial_masks_at_warning() -> None:
    out = truncate_serial(None, "warning", {"probe_serial": "ABCDE1234"})
    assert out["probe_serial"] == "***1234"


def test_truncate_serial_passes_through_at_debug() -> None:
    out = truncate_serial(None, "debug", {"probe_serial": "ABCDE1234"})
    assert out["probe_serial"] == "ABCDE1234"


def test_truncate_serial_no_field_no_change() -> None:
    out = truncate_serial(None, "info", {"event": "hello"})
    assert out == {"event": "hello"}


def test_truncate_serial_handles_short_serials() -> None:
    """A serial shorter than 4 chars still gets the *** prefix."""
    out = truncate_serial(None, "info", {"probe_serial": "AB"})
    assert out["probe_serial"] == "***AB"


# --- end-to-end through configure_logging --------------------------------


def test_configure_logging_redacts_via_pipeline() -> None:
    """An info-level call with a topic field renders with topic=*** in JSON."""
    configure_logging("INFO")
    log = structlog.get_logger("test")

    buf = io.StringIO()
    with redirect_stdout(buf):
        log.info("emit", topic="shh", url="https://x.example", probe_serial="ABCDE1234")

    output = buf.getvalue()
    assert '"topic": "***"' in output
    assert '"url": "***"' in output
    # Probe serial truncated below DEBUG.
    assert '"probe_serial": "***1234"' in output


def test_configure_logging_redacts_under_exception() -> None:
    """log.exception captures stack but secrets in bound context are still masked."""
    configure_logging("INFO")
    log = structlog.get_logger("test").bind(topic="shh")

    buf = io.StringIO()
    with redirect_stdout(buf):
        try:
            raise RuntimeError("boom")
        except RuntimeError:
            log.exception("crashed", url="https://x.example")

    output = buf.getvalue()
    assert '"topic": "***"' in output
    assert '"url": "***"' in output
    assert "shh" not in output
    assert "x.example" not in output


def test_configure_logging_clamps_library_loggers() -> None:
    """httpx / bleak / bleak_retry_connector are pinned to WARNING."""
    configure_logging("DEBUG")
    for name in ("httpx", "bleak", "bleak_retry_connector"):
        assert logging.getLogger(name).level == logging.WARNING
