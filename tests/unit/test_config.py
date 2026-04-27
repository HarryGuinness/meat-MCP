"""Unit tests for :mod:`meat_mcp.config`."""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path

import pytest
from pydantic import ValidationError

from meat_mcp import config as cfg_mod
from meat_mcp.config import (
    ConfigPermissionError,
    MeatMcpConfig,
    MeatMcpSecrets,
    NotificationsConfig,
    NotificationsSecrets,
    NtfyConfig,
    NtfySecrets,
    StorageConfig,
    WebhookConfig,
    WebhookSecrets,
    generate_ntfy_topic,
)
from meat_mcp.daemon import HOT_RELOADABLE_FIELDS

# Round-trip ---------------------------------------------------------------


def test_defaults_roundtrip(tmp_path: Path) -> None:
    """A default config + secrets pair survives save → load unchanged."""
    cp = tmp_path / "config.toml"
    sp = tmp_path / "secrets.toml"
    cfg = MeatMcpConfig()
    sec = MeatMcpSecrets()
    cfg_mod.save(cfg, sec, cp, sp)
    loaded_cfg, loaded_sec = cfg_mod.load(cp, sp)
    assert loaded_cfg == cfg
    assert loaded_sec == sec


def test_save_writes_files_with_required_modes(tmp_path: Path) -> None:
    cp = tmp_path / "config.toml"
    sp = tmp_path / "secrets.toml"
    cfg_mod.save(MeatMcpConfig(), MeatMcpSecrets(), cp, sp)
    assert stat.S_IMODE(cp.stat().st_mode) == 0o600
    assert stat.S_IMODE(sp.stat().st_mode) == 0o600
    assert stat.S_IMODE(tmp_path.stat().st_mode) == 0o700


def test_save_with_populated_values_roundtrips(tmp_path: Path) -> None:
    """Populated probes / channel toggles / topic survive serialization."""
    cp = tmp_path / "config.toml"
    sp = tmp_path / "secrets.toml"
    cfg = MeatMcpConfig(
        probes=["ABCD", "EF12"],
        notifications=NotificationsConfig(
            ntfy=NtfyConfig(enabled=True),
            webhook=WebhookConfig(enabled=False),
        ),
        storage=StorageConfig(path=Path("/var/lib/meat-mcp/db.sqlite"), retention_days=30),
        allow_writes=True,
    )
    sec = MeatMcpSecrets(
        notifications=NotificationsSecrets(
            ntfy=NtfySecrets(topic="abc123"),
            webhook=WebhookSecrets(url="https://hook.example/abc"),
        )
    )
    cfg_mod.save(cfg, sec, cp, sp)
    loaded_cfg, loaded_sec = cfg_mod.load(cp, sp)
    assert loaded_cfg.probes == ["ABCD", "EF12"]
    assert loaded_cfg.allow_writes is True
    assert loaded_sec.notifications.ntfy.topic == "abc123"
    assert loaded_sec.notifications.webhook.url == "https://hook.example/abc"


# Permissions enforcement -------------------------------------------------


def test_world_readable_secrets_raises_permission_error(tmp_path: Path) -> None:
    cp = tmp_path / "config.toml"
    sp = tmp_path / "secrets.toml"
    cfg_mod.save(MeatMcpConfig(), MeatMcpSecrets(), cp, sp)
    # Loosen secrets.toml to 0o644 to simulate a user editing it carelessly.
    os.chmod(sp, 0o644)
    with pytest.raises(ConfigPermissionError) as exc_info:
        cfg_mod.load(cp, sp)
    err = exc_info.value
    assert err.path == sp
    assert "chmod 600" in str(err)
    assert str(sp) in str(err)


def test_world_readable_config_raises_permission_error(tmp_path: Path) -> None:
    cp = tmp_path / "config.toml"
    sp = tmp_path / "secrets.toml"
    cfg_mod.save(MeatMcpConfig(), MeatMcpSecrets(), cp, sp)
    os.chmod(cp, 0o644)
    with pytest.raises(ConfigPermissionError):
        cfg_mod.load(cp, sp)


# Missing files ------------------------------------------------------------


def test_load_missing_files_returns_defaults(tmp_path: Path) -> None:
    """Documented contract: missing files load as defaults (not an error)."""
    cp = tmp_path / "config.toml"
    sp = tmp_path / "secrets.toml"
    assert not cp.exists()
    assert not sp.exists()
    cfg, sec = cfg_mod.load(cp, sp)
    assert cfg == MeatMcpConfig()
    assert sec == MeatMcpSecrets()


def test_load_missing_secrets_keeps_existing_config(tmp_path: Path) -> None:
    cp = tmp_path / "config.toml"
    sp = tmp_path / "secrets.toml"
    cfg_mod.save(
        MeatMcpConfig(probes=["ZZZZ"]),
        MeatMcpSecrets(),
        cp,
        sp,
    )
    sp.unlink()
    cfg, sec = cfg_mod.load(cp, sp)
    assert cfg.probes == ["ZZZZ"]
    assert sec == MeatMcpSecrets()


# Validation errors --------------------------------------------------------


def test_unknown_top_level_key_raises_validation_error(tmp_path: Path) -> None:
    cp = tmp_path / "config.toml"
    sp = tmp_path / "secrets.toml"
    cfg_mod.save(MeatMcpConfig(), MeatMcpSecrets(), cp, sp)
    cp.write_text(cp.read_text(encoding="utf-8") + '\nbogus_key = "x"\n', encoding="utf-8")
    os.chmod(cp, 0o600)
    with pytest.raises(ValidationError) as exc_info:
        cfg_mod.load(cp, sp)
    assert "bogus_key" in str(exc_info.value)


def test_invalid_milestone_list_type_raises_validation_error(tmp_path: Path) -> None:
    cp = tmp_path / "config.toml"
    sp = tmp_path / "secrets.toml"
    cp.write_text(
        '[milestones]\neta_minutes = "not-a-list"\n',
        encoding="utf-8",
    )
    os.chmod(cp, 0o600)
    sp.write_text("", encoding="utf-8")
    os.chmod(sp, 0o600)
    with pytest.raises(ValidationError) as exc_info:
        cfg_mod.load(cp, sp)
    assert "eta_minutes" in str(exc_info.value)


# Topic generation ---------------------------------------------------------


_TOPIC_RE = re.compile(r"^[A-Za-z0-9_-]{24,}$")


def test_generate_ntfy_topic_returns_url_safe_token() -> None:
    topic = generate_ntfy_topic()
    assert _TOPIC_RE.match(topic), f"unexpected topic format: {topic!r}"
    assert not topic.startswith("meat-")


def test_generate_ntfy_topic_changes_each_call() -> None:
    a = generate_ntfy_topic()
    b = generate_ntfy_topic()
    assert a != b


# Reloadable metadata -------------------------------------------------------


def test_reloadable_fields_match_daemon_hot_reloadable_set() -> None:
    """The config schema's reloadable fields must equal the daemon's set."""
    assert MeatMcpConfig.reloadable_fields() == HOT_RELOADABLE_FIELDS


def test_reloadable_fields_includes_nested_channel_flags() -> None:
    rf = MeatMcpConfig.reloadable_fields()
    assert "ntfy_enabled" in rf
    assert "webhook_enabled" in rf
    assert "macos_enabled" in rf
