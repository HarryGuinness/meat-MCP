"""Top-level pytest configuration.

Scrubs the runner environment of variables that change CLI output rendering
in ways the tests assert against. The motivating case: GitHub Actions sets
``FORCE_COLOR=1`` on its runners, which causes Typer/Rich to emit ANSI escape
codes in ``--help`` output. Rich highlights flag names by colouring ``--``
separately from the rest of the flag, so a flag like ``--no-scan`` renders as
``\\x1b[1;36m--\\x1b[0m\\x1b[1;36mno\\x1b[0m\\x1b[1;36m-scan\\x1b[0m``. The
literal substring ``"no-scan"`` is then split across an ANSI reset, and
``assert "no-scan" in result.output`` fails — even though the same test
passes locally where ``FORCE_COLOR`` is unset.

We unset ``FORCE_COLOR`` and set ``NO_COLOR=1`` + ``TERM=dumb`` before any
test collection runs, so every test sees Rich in plain-text mode regardless
of where pytest was invoked.
"""

from __future__ import annotations

import os


def pytest_configure(config: object) -> None:
    del config
    # FORCE_COLOR is what GitHub Actions sets and what Rich treats as
    # "force terminal mode" — overrides NO_COLOR. Unset it.
    os.environ.pop("FORCE_COLOR", None)
    # Belt-and-suspenders: NO_COLOR is the cross-tool standard
    # (https://no-color.org/) and TERM=dumb tells Rich the terminal can't
    # render styling. Either alone is usually sufficient once FORCE_COLOR
    # is gone.
    os.environ["NO_COLOR"] = "1"
    os.environ["TERM"] = "dumb"
