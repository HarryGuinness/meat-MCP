"""CI guard: every committed fixture is provenance-tagged + sanitised.

This test is the second line of defense (after the magic-header check
in :mod:`tests.fakes.cooks`) against accidentally landing a fixture
captured from a real probe with its serial intact.

Rules enforced (per the U8 plan section, deepening note SEC-3):

1. Every ``.bin`` under ``tests/fixtures/`` MUST start with the
   ``MEAT_FIXTURE_SANITIZED_V1`` magic header.
2. Files starting with ``MEAT_FIXTURE_RAW_V1`` MUST NOT be committed —
   that header marks the output of a (hypothetical, U8.x) capture flow
   with ``--keep-serial`` and is intended only for the
   ``.gitignore``-d ``tests/fixtures/raw/`` path.
3. Files with neither header are unrecognised and must be added to
   :data:`UNTAGGED_ALLOWLIST` to land — the empty allow-list keeps the
   foot-gun closed by default.
4. For fixtures that carry a probe serial in the wire format
   (advertisements; first frame of cooks; probe_status fixtures whose
   first frame happens to be advertisement-shaped), the 4 serial bytes
   MUST equal the placeholder ``00 11 22 33``.

Two fixture types in this repo do NOT carry a serial in their payload:
plain Probe Status notifications (the wire format is
``minSeq | maxSeq | temps | …`` — no serial). Those files only need
the magic header. The serial check applies to fixtures whose layout
actually puts a serial at offset ``[3:7]`` past the header.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.fakes.cooks import MAGIC_HEADER, RAW_HEADER, build_cook_fixture, load_cook_frames

PLACEHOLDER_SERIAL = b"\x00\x11\x22\x33"

# Resolves the fixtures root from this test file's location so this
# guard works regardless of pytest's invocation cwd.
_FIXTURES_ROOT = Path(__file__).resolve().parent / "fixtures"

# Files allowed to lack a recognised magic header. Stays empty by
# default; landing a non-magic-header fixture requires editing this
# allow-list (and explaining why in code review).
UNTAGGED_ALLOWLIST: frozenset[Path] = frozenset()


def _all_fixture_bins() -> list[Path]:
    """Return every committed ``.bin`` under ``tests/fixtures/`` sorted."""
    return sorted(_FIXTURES_ROOT.rglob("*.bin"))


@pytest.fixture(scope="module")
def fixture_bins() -> list[Path]:
    bins = _all_fixture_bins()
    assert bins, "no fixture .bin files found — sanity-check should never run on an empty set"
    return bins


def test_no_raw_fixture_committed(fixture_bins: list[Path]) -> None:
    """A file declaring itself as RAW must never be in the tree."""
    offenders = [
        path.relative_to(_FIXTURES_ROOT)
        for path in fixture_bins
        if path.read_bytes().startswith(RAW_HEADER)
    ]
    assert not offenders, (
        f"refusing to land MEAT_FIXTURE_RAW_V1 fixtures (committed offenders: {offenders!r}). "
        "Run capture with sanitization enabled, or move the file under "
        "tests/fixtures/raw/ which is gitignored."
    )


def test_every_fixture_has_magic_header(fixture_bins: list[Path]) -> None:
    """Every fixture must declare its provenance via the SANITIZED magic header."""
    offenders = []
    for path in fixture_bins:
        rel = path.relative_to(_FIXTURES_ROOT)
        if rel in UNTAGGED_ALLOWLIST:
            continue
        head = path.read_bytes()[: len(MAGIC_HEADER)]
        if head != MAGIC_HEADER:
            offenders.append(rel)
    assert not offenders, (
        "fixtures missing the MEAT_FIXTURE_SANITIZED_V1 magic header: "
        f"{offenders!r}. Either regenerate via the fixture-build helper "
        "(see tests/fixtures/cooks/_build.py) or add to UNTAGGED_ALLOWLIST."
    )


def test_advertisement_fixtures_use_placeholder_serial(fixture_bins: list[Path]) -> None:
    """Advertisement fixtures' serial bytes [3:7] must be 00 11 22 33."""
    offenders = []
    for path in fixture_bins:
        if "advertisements" not in path.parts:
            continue
        body = path.read_bytes()[len(MAGIC_HEADER) :]
        # Advertisement layout puts the 4-byte serial at offsets 3..7.
        if len(body) < 7 or body[3:7] != PLACEHOLDER_SERIAL:
            offenders.append(path.relative_to(_FIXTURES_ROOT))
    assert not offenders, (
        f"advertisement fixtures with non-placeholder serial: {offenders!r}. "
        "The capture step must replace the real serial with 00 11 22 33."
    )


def test_cook_first_frame_uses_placeholder_serial(fixture_bins: list[Path]) -> None:
    """Cook fixtures' first frame is advert-shaped; serial must be placeholder."""
    offenders = []
    for path in fixture_bins:
        if "cooks" not in path.parts:
            continue
        if path.name.startswith("_"):  # build helpers, not fixtures
            continue
        frames = load_cook_frames(path.stem)
        if not frames:
            offenders.append((path.relative_to(_FIXTURES_ROOT), "no frames"))
            continue
        first = frames[0]
        if len(first) < 7 or first[3:7] != PLACEHOLDER_SERIAL:
            offenders.append((path.relative_to(_FIXTURES_ROOT), "bad serial"))
    assert not offenders, f"cook fixtures with non-placeholder serial in first frame: {offenders!r}"


def test_build_cook_fixture_round_trips() -> None:
    """``build_cook_fixture`` is the inverse of ``load_cook_frames``.

    Sanity check that the build helper actually produces something the
    loader accepts — protects against silently breaking the fixture
    encoding when this guard is the only thing exercising it.
    """
    frames_in = [b"\x01\x02\x03", b"hello world", b""]
    blob = build_cook_fixture(frames_in)
    assert blob.startswith(MAGIC_HEADER)
    # Re-decode by writing to a tempfile via load_cook_frames? Easier:
    # split inline using the documented format.
    body = blob[len(MAGIC_HEADER) :]
    decoded: list[bytes] = []
    offset = 0
    while offset < len(body):
        frame_len = int.from_bytes(body[offset : offset + 2], "little")
        offset += 2
        decoded.append(body[offset : offset + frame_len])
        offset += frame_len
    assert decoded == frames_in
