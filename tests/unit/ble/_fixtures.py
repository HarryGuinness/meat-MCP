"""Helpers for loading sanitized synthetic BLE fixtures.

All committed ``.bin`` files under ``tests/fixtures/`` MUST start with the
magic header ``MEAT_FIXTURE_SANITIZED_V1\\n``. This is the SEC-3 rule from
the plan's deepening pass: any committed binary must be visibly tagged so
a future contributor can't accidentally check in unsanitized real-probe
captures (which would leak the user's serial number).

The probe serial inside each advertisement fixture is the placeholder
``00 11 22 33`` (4-byte LE = serial ``33221100``).
"""

from __future__ import annotations

from pathlib import Path

FIXTURES_ROOT = Path(__file__).resolve().parents[2] / "fixtures"
MAGIC_HEADER = b"MEAT_FIXTURE_SANITIZED_V1\n"


def load_fixture(relative_path: str) -> bytes:
    """Load a sanitized fixture, stripping the magic header.

    Raises ``ValueError`` if the file is missing the magic header — this
    is the canary that a non-sanitized capture has been committed.
    """
    path = FIXTURES_ROOT / relative_path
    raw = path.read_bytes()
    if not raw.startswith(MAGIC_HEADER):
        raise ValueError(
            f"fixture {path} is missing the {MAGIC_HEADER!r} magic header — "
            "every committed BLE fixture must be sanitized"
        )
    return raw[len(MAGIC_HEADER) :]


def write_fixture(relative_path: str, body: bytes) -> None:
    """Write a fixture with the magic header prepended.

    Used by the fixture-generation script (run once at U2 dev time).
    Tests don't write fixtures.
    """
    path = FIXTURES_ROOT / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(MAGIC_HEADER + body)
