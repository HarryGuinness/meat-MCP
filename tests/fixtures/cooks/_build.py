"""Regenerate the named-cook fixture ``.bin`` files in this directory.

Run from the repo root with:

    python -m tests.fixtures.cooks._build

This is the supported way to (re)author cook fixtures until a real
``meat-mcp daemon --capture <path>`` flag lands (see CONTRIBUTING.md).
The fixtures it produces are intentionally tiny — sanity-check material,
not realism — and use only the placeholder serial ``00 11 22 33`` and
zeroed-out timestamp fields. A real probe is never required.

Adding a new cook
-----------------

1. Append an ``_build_<name>`` function that returns ``list[bytes]``.
2. Register it in :data:`COOKS`.
3. Re-run this module — the ``.bin`` will be written next to it.
4. ``pytest tests/test_fixtures_sanitized.py`` should still pass.
"""

from __future__ import annotations

from pathlib import Path

from tests.fakes.cooks import build_cook_fixture

# Placeholder serial used by every committed fixture (per SEC-3 in the
# plan's deepening pass). The CI guard in
# ``tests/test_fixtures_sanitized.py`` enforces it.
PLACEHOLDER_SERIAL = b"\x00\x11\x22\x33"

# Combustion's BLE vendor ID arrives little-endian on the wire.
VENDOR_ID_LE = b"\xc7\x09"

# Product type byte 0 = Probe (per `src/meat_mcp/ble/advertisement.py`).
PRODUCT_TYPE_PROBE = b"\x00"


def _advertisement_frame() -> bytes:
    """Return a 25-byte advertisement-shaped frame.

    Layout (per ``src/meat_mcp/ble/advertisement.py``):

        offset  bytes  field
          0..1    2    Vendor ID (LE = c7 09)
          2       1    Product Type (0 = Probe)
          3..6    4    Serial Number  <- placeholder
          7..19  13    Probe Temperatures (zeroed)
          20      1    Mode/ID
          21      1    Battery + Virtual Sensors
          22      1    Hop Count
          23      1    Overheating bitfield
          24      1    Preferences

    All non-serial fields are zero — the cook fixtures are sanity
    material; realistic temperature curves are exercised by the
    ``probe_status/`` fixtures and the live U4/U6 unit tests.
    """
    payload = (
        VENDOR_ID_LE
        + PRODUCT_TYPE_PROBE
        + PLACEHOLDER_SERIAL
        + b"\x00" * 13  # T1..T8
        + b"\x00"  # mode/id
        + b"\x00"  # battery + virtual
        + b"\x00"  # hop count
        + b"\x00"  # overheating
        + b"\x00"  # preferences
    )
    assert len(payload) == 25, f"advertisement must be 25 bytes, got {len(payload)}"
    return payload


def _probe_status_frame(min_seq: int, max_seq: int) -> bytes:
    """Return a 30-byte minimum-core Probe Status notification frame.

    Per ``src/meat_mcp/ble/probe_status.py``:

        offset  bytes  field
          0       4    minSequenceNumber (LE u32)
          4       4    maxSequenceNumber (LE u32)
          8      13    Probe Temperatures (zeroed)
         21       1    Mode/ID byte
         22       1    Battery + Virtual Sensors byte
         23       7    Prediction Status block (zeroed)

    The 30-byte minimum-core size is what the iOS SDK accepts; using it
    here keeps the fixture small while still exercising the parser's
    happy path through optional-trailing-fields detection.
    """
    payload = (
        min_seq.to_bytes(4, "little")
        + max_seq.to_bytes(4, "little")
        + b"\x00" * 13  # T1..T8
        + b"\x00"  # mode/id
        + b"\x00"  # battery + virtual
        + b"\x00" * 7  # prediction status
    )
    assert len(payload) == 30, f"probe-status core must be 30 bytes, got {len(payload)}"
    return payload


def _build_brisket_short() -> list[bytes]:
    """A four-frame trace: advert + three Probe Status notifications."""
    return [
        _advertisement_frame(),
        _probe_status_frame(0, 100),
        _probe_status_frame(0, 200),
        _probe_status_frame(0, 300),
    ]


def _build_chicken_quick() -> list[bytes]:
    """A two-frame trace: advert + a single Probe Status notification."""
    return [
        _advertisement_frame(),
        _probe_status_frame(0, 50),
    ]


COOKS: dict[str, list[bytes]] = {
    "brisket_short": _build_brisket_short(),
    "chicken_quick": _build_chicken_quick(),
}


def main() -> None:
    out_dir = Path(__file__).resolve().parent
    for name, frames in COOKS.items():
        path = out_dir / f"{name}.bin"
        path.write_bytes(build_cook_fixture(frames))
        print(f"wrote {path} ({path.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
