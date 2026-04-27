"""Named cook fixture loader.

This module owns the file-format concerns for ``tests/fixtures/cooks/``:

- The :data:`MAGIC_HEADER` magic bytes that prove a fixture has been
  through sanitization (placeholder serial ``00 11 22 33``, zeroed
  load-bearing-free timestamps).
- The :data:`RAW_HEADER` magic bytes that mark an unsanitised capture
  — committing one of these is a CI failure.
- The length-prefixed multi-frame body encoding, which lets a single
  ``.bin`` carry an ordered sequence of Probe Status notifications.

Tests should import :func:`load_cook_frames` and feed the result to
``tests.fakes.ble.replay_cook``; that's the supported pipeline for
driving a recorded cook through :class:`tests.fakes.ble.MockBleakClient`.

Format (sanitised cook fixture)::

    MAGIC_HEADER (26 bytes)            # b"MEAT_FIXTURE_SANITIZED_V1\\n"
    [ frame_len (LE u16) | frame_payload ] *

The first frame in a cook fixture is, by convention, an
advertisement-shaped frame whose bytes ``[3:7]`` carry the placeholder
serial. The CI guard in ``tests/test_fixtures_sanitized.py`` enforces
this so a contributor cannot accidentally land a cook keyed off their
real probe.
"""

from __future__ import annotations

from pathlib import Path

MAGIC_HEADER = b"MEAT_FIXTURE_SANITIZED_V1\n"
RAW_HEADER = b"MEAT_FIXTURE_RAW_V1\n"

# Resolves to ``tests/fixtures/cooks/`` from this file's location so the
# loader works regardless of pytest's invocation cwd.
_COOKS_DIR = Path(__file__).resolve().parent.parent / "fixtures" / "cooks"


class FixtureError(Exception):
    """Base class for cook-fixture loader failures."""


class MissingMagicHeaderError(FixtureError):
    """Raised when a fixture file lacks any recognised magic header.

    A cook fixture without the SANITIZED magic header has no provenance
    declaration; refusing to load it is the second line of defense
    behind the CI sanitization guard.
    """


class RawFixtureError(FixtureError):
    """Raised when a fixture file carries the RAW (unsanitised) magic.

    Such files are produced by a hypothetical ``--keep-serial`` capture
    flag and must never be committed under ``tests/fixtures/``. Loading
    one in-process is treated as the same correctness violation as
    committing it.
    """


def _resolve_cook_path(name: str) -> Path:
    """Return the absolute path of cook fixture ``name`` (no extension)."""
    return _COOKS_DIR / f"{name}.bin"


def load_cook(name: str) -> bytes:
    """Load cook fixture ``name`` and return its body (header stripped).

    Validates the magic header before returning. Raises
    :class:`RawFixtureError` if the file declares itself as raw and
    :class:`MissingMagicHeaderError` if it carries no recognised header.
    :class:`FileNotFoundError` is allowed to propagate so test authors
    learn about missing fixtures the moment they run.
    """
    path = _resolve_cook_path(name)
    raw = path.read_bytes()
    if raw.startswith(RAW_HEADER):
        raise RawFixtureError(
            f"refusing to load raw fixture {path!s}: "
            "MEAT_FIXTURE_RAW_V1 files must never be loaded by tests"
        )
    if not raw.startswith(MAGIC_HEADER):
        raise MissingMagicHeaderError(
            f"fixture {path!s} missing MEAT_FIXTURE_SANITIZED_V1 magic header"
        )
    return raw[len(MAGIC_HEADER) :]


def load_cook_frames(name: str) -> list[bytes]:
    """Load cook fixture ``name`` and decode it into individual frames.

    The body is a sequence of ``[u16 length][payload]`` records. A
    truncated file (length prefix points past EOF, or an incomplete
    final length prefix) raises :class:`FixtureError` rather than
    silently returning a short list — silent truncation hides capture
    bugs.
    """
    body = load_cook(name)
    frames: list[bytes] = []
    offset = 0
    while offset < len(body):
        if len(body) - offset < 2:
            raise FixtureError(
                f"cook fixture {name!r} truncated mid length-prefix at offset {offset}"
            )
        frame_len = int.from_bytes(body[offset : offset + 2], "little")
        offset += 2
        end = offset + frame_len
        if end > len(body):
            raise FixtureError(
                f"cook fixture {name!r} declares {frame_len}-byte frame at "
                f"offset {offset - 2} but only {len(body) - offset} bytes remain"
            )
        frames.append(body[offset:end])
        offset = end
    return frames


def build_cook_fixture(frames: list[bytes]) -> bytes:
    """Build a sanitised cook-fixture byte blob from ``frames``.

    Inverse of :func:`load_cook_frames`. Frames must individually fit
    in a u16 length (``<= 65_535`` bytes); larger frames are not
    representable in this format and raise ``ValueError``. Use this in
    a ``_build.py`` helper script to (re)generate fixtures from
    in-memory bytes — handy for synthesizing a sanitised cook from
    parsed Combustion docs without ever touching real probe data.
    """
    out = bytearray(MAGIC_HEADER)
    for frame in frames:
        if len(frame) > 0xFFFF:
            raise ValueError(f"frame too large for u16 length prefix: {len(frame)} bytes")
        out += len(frame).to_bytes(2, "little")
        out += frame
    return bytes(out)


__all__ = [
    "MAGIC_HEADER",
    "RAW_HEADER",
    "FixtureError",
    "MissingMagicHeaderError",
    "RawFixtureError",
    "build_cook_fixture",
    "load_cook",
    "load_cook_frames",
]
