# Contributing to meat-mcp

Thanks for considering a contribution. This document covers everything
you need to develop, test, and (for maintainers) release `meat-mcp`.

## Dev setup

`meat-mcp` requires Python 3.11+ on macOS or Linux. Windows is
best-effort (the BLE backend works but supervisor templates are not
shipped).

```bash
git clone https://github.com/harryguinness/meat-MCP.git
cd meat-MCP
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

The optional `dev` extra pulls in `pytest`, `pytest-asyncio`,
`pytest-cov`, `ruff`, and `mypy`.

## Running tests

```bash
# Default: skip tests requiring a real Combustion probe.
pytest -m "not hardware"

# Run the (currently empty) hardware-only suite against a real probe:
pytest -m hardware
```

Hardware-dependent tests are gated by the `hardware` pytest marker (see
`pyproject.toml`). CI never runs them.

## Lint, format, and type-check

```bash
ruff check .
ruff format .
mypy src/
```

CI fails on any of these. Format is non-negotiable — the formatter is
part of the diff contract.

## Fixture-capture procedure

`meat-mcp`'s BLE tests run entirely against captured byte sequences
(see `tests/fixtures/`). Capturing new fixtures is how you grow
test coverage for new probe behaviours, firmware quirks, or alarm
configurations without depending on a live device in CI.

### Sanitisation by default

Every committed fixture must declare its provenance via a magic header:

| Magic header | Meaning | Committable? |
|---|---|---|
| `b"MEAT_FIXTURE_SANITIZED_V1\n"` | Probe serial replaced with `00 11 22 33`, non-load-bearing timestamps zeroed | YES |
| `b"MEAT_FIXTURE_RAW_V1\n"` | Real probe serial intact (for local debugging only) | NO — gitignored under `tests/fixtures/raw/` |

The CI guard `tests/test_fixtures_sanitized.py` enforces this:
- Every `.bin` under `tests/fixtures/` must start with the SANITIZED
  magic header.
- A file starting with `MEAT_FIXTURE_RAW_V1` fails CI outright.
- Files with neither header fail CI unless explicitly allow-listed in
  the test (the allow-list ships empty).

### Where the placeholder serial lives

For wire formats that carry a serial (advertisements, the first frame
of a multi-frame cook fixture), the 4 serial bytes at offsets `[3:7]`
past the magic header must equal `00 11 22 33`. Probe Status
notifications (per `src/meat_mcp/ble/probe_status.py`) do not carry a
serial in their payload — they only need the magic header.

### Building fixtures programmatically

Until a `meat-mcp daemon --capture <path>` flag lands (deferred to a
U8.x or v0.2 follow-up), contributors hand-build fixtures from
in-memory bytes:

```python
from tests.fakes.cooks import build_cook_fixture

frames = [
    advertisement_bytes,         # 25-byte advert with placeholder serial
    probe_status_frame_1,        # 30..94-byte Probe Status notification
    probe_status_frame_2,
    # ...
]
sanitized_blob = build_cook_fixture(frames)
(Path("tests/fixtures/cooks") / "<name>.bin").write_bytes(sanitized_blob)
```

`tests/fixtures/cooks/_build.py` is the canonical example; running
`python -m tests.fixtures.cooks._build` from the repo root regenerates
every named cook in that directory.

### When the (future) `--capture` CLI lands

The intended capture flow (documented here so the convention is set
before the implementation):

```bash
# Default: sanitised, MEAT_FIXTURE_SANITIZED_V1, safe to commit.
meat-mcp daemon --capture tests/fixtures/cooks/<name>.bin

# Local-only: keeps real serial, MEAT_FIXTURE_RAW_V1, gitignored path.
meat-mcp daemon --capture --keep-serial tests/fixtures/raw/<name>.bin
```

The CI guard provides a second line of defense: even if a contributor
bypasses the capture tool, a `MEAT_FIXTURE_RAW_V1` blob will fail the
PR before merge.

## Adding a new notification adapter

The dispatcher (`src/meat_mcp/notify/dispatcher.py`) consumes any
object that satisfies the `NotificationChannel` Protocol. To add a new
adapter:

1. Implement the Protocol in a new module under
   `src/meat_mcp/notify/`:

   ```python
   from dataclasses import dataclass
   from meat_mcp.storage import Event


   @dataclass
   class MyChannelAdapter:
       """Sends events to <my service>."""

       endpoint: str

       async def send(self, event: Event) -> None:
           # Perform the I/O. Raise on failure — the dispatcher catches
           # exceptions and isolates them so a slow channel can't block
           # the others.
           ...
   ```

2. Add a config flag for it. Extend
   `src/meat_mcp/config.py`'s `NotificationsConfig` with a sub-model
   that mirrors the existing `ntfy` / `webhook` / `macos` shape (an
   `enabled: bool` plus any per-channel knobs). Tag any reloadable
   field with `json_schema_extra={"reloadable": True}` so SIGHUP
   picks it up.

3. Register it in `src/meat_mcp/cli.py::_build_dispatcher_channels`:

   ```python
   if config.notifications.mychannel.enabled:
       channels.append(MyChannelAdapter(endpoint=config.notifications.mychannel.endpoint))
   ```

4. Document it in the README's notifications table and add a unit test
   under `tests/unit/notify/`.

The dispatcher's fan-out (`asyncio.gather(..., return_exceptions=True)`)
guarantees a flaky new adapter cannot affect the existing channels.

## Releases — PyPI Trusted Publishing first-time setup checklist

`meat-mcp` releases via PyPI's OIDC trusted-publishing flow. There is
no API token to manage; instead, PyPI validates the GitHub Actions
identity claim on each upload.

### One-time setup (do this BEFORE cutting the first tag)

1. **Register a "pending publisher" on PyPI**
   (https://pypi.org/manage/account/publishing/):
   - PyPI Project Name: `meat-mcp`
   - Owner: `<your-gh-username>`
   - Repository: `meat-MCP`
   - Workflow: `release.yml`
   - Environment: `pypi`

2. **Register a SEPARATE pending publisher on TestPyPI**
   (https://test.pypi.org/manage/account/publishing/). PyPI and
   TestPyPI are independent services — they do NOT share trusted-
   publisher state. Same owner / repository / workflow, but
   environment: `testpypi`.

3. **Configure GitHub Environments** under repo Settings →
   Environments:
   - `pypi` — add Required reviewers (so a final-tag publish requires
     manual approval) and a deployment branch/tag rule restricting it
     to `refs/tags/v*`.
   - `testpypi` — same tag rule, no required reviewers (rc tags should
     publish unattended).

4. The `permissions: id-token: write` block lives at JOB level inside
   `release.yml`, **not** at workflow level. Smaller blast radius for
   the OIDC token.

5. **Cut a release-candidate tag first.** Push `v0.1.0-rc1`. The
   `publish-test` job in `release.yml` uploads to TestPyPI; the
   `smoke-install` workflow then verifies installation across the
   matrix. Verify locally with:

   ```bash
   pipx install \
     --pip-args="--index-url=https://test.pypi.org/simple/ --extra-index-url=https://pypi.org/simple/" \
     meat-mcp==0.1.0rc1
   ```

   The `--extra-index-url` flag is **required** because TestPyPI does
   not host `bleak`, `aiosqlite`, `mcp`, or `bleak-retry-connector`;
   without it `pipx` cannot resolve dependencies and the failure looks
   like a build problem when it's actually an indexing one. PEP 440
   normalises `-rc1` to `rc1` in the published filename — install
   `meat-mcp==0.1.0rc1`, not `0.1.0-rc1`.

6. **Once the rc verifies clean across the smoke-install matrix**, cut
   the final tag (e.g. `v0.1.0`). The `publish` job uploads to PyPI;
   if you set up the `pypi` Environment with required reviewers,
   approve the deployment from the GitHub Actions UI.

### Rollback flow

If a release ships and an install-blocking bug is found:

1. **Yank on PyPI immediately.** Yanking hides the release from
   resolvers without breaking pinned installs of users who already
   landed it.
2. **Never reuse a tag.** PyPI rejects re-uploads of the same version
   anyway, but the principle is broader: a tag is a permanent
   identifier. Cut a hotfix.
3. **Hotfix on `main` and tag `v0.1.1`.** Push the new tag, the
   release pipeline runs again.
4. **Tell users the recovery command:**
   ```bash
   pipx install --force meat-mcp==<previous-version>
   ```

### Verification gap

The plan calls for verifying the release pipeline by cutting
`v0.1.0-rc1` against TestPyPI. That step **cannot be exercised
locally** — it depends on the GitHub Actions OIDC token round-tripping
to PyPI. Treat the rc tag as the load-bearing first-release
verification: until it succeeds end-to-end (publish-test + smoke-
install matrix all green), trusted-publishing has not been validated.
