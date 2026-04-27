"""FastMCP stdio server exposing six daemon-backed tools.

Layered on top of :class:`DaemonSocketClient`. The MCP-side behaviours
that this module owns (orthogonal to the wire client):

- **Pydantic-typed I/O.** Tool args and results are pydantic models so
  FastMCP auto-derives JSON Schema from the type hints. That schema is
  what Claude reads to know how to call the tool — getting it right is
  why we don't accept raw dicts.
- **Pre-socket bounds checks** on the two write tools that take a
  user-supplied temperature value. Out-of-range inputs are rejected
  *before* any socket call, even though the daemon's UART encoders
  enforce the same bounds again. Defense in depth: an LLM that hits the
  daemon with a clearly nonsensical value should get a fast, structured
  ``out_of_range`` refusal that doesn't burn a write attempt.
- **Lifespan-managed client.** The lifespan constructs the client
  *unconnected* and stashes it in the lifespan context. The client
  connects lazily on first :meth:`call`, which is what makes "daemon not
  running yet" surface as a structured tool error instead of crashing
  the MCP server's stdio loop.
- **Error mapping.** :class:`RemoteError` and :class:`DaemonUnreachableError`
  raised by the client are translated to FastMCP ``ToolError``s with
  human-friendly messages that include the daemon-side error code so
  Claude can interpret. The :class:`DaemonUnreachableError` mapping
  always includes the hint ``Try `meat-mcp daemon` first`` so the user
  knows what to do next.

Why a class around FastMCP?
---------------------------

The plan asked for ``mcp.run(transport="stdio")`` from a CLI entry
point (U7). Wrapping it in a small :class:`MeatMCPServer` lets the unit
tests call into individual tool functions directly with an injected
client (no Context contortions, no real subprocess), while the CLI gets
a clean ``server.run_stdio()`` entry point.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import structlog
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import BaseModel, Field

from meat_mcp.mcp_server.client import (
    DaemonSocketClient,
    DaemonTimeoutError,
    DaemonUnreachableError,
    RemoteError,
)

_SLOG = structlog.get_logger(__name__)

#: Pre-socket bounds for ``set_target.temp_c``. Same range the BLE
#: encoder enforces — duplicated here so tools refuse out-of-range
#: writes without making a socket call.
SET_TARGET_MIN_C = 0.0
SET_TARGET_MAX_C = 110.0

#: Pre-socket bounds for ``set_alarms.{low_c, high_c}``.
SET_ALARMS_MIN_C = -20.0
SET_ALARMS_MAX_C = 250.0

#: Hint surfaced when the daemon socket is unreachable.
DAEMON_UNREACHABLE_HINT = "Try `meat-mcp daemon` first, or check `meat-mcp diagnose`."


# Pydantic models ---------------------------------------------------------


class ProbeInfo(BaseModel):
    """Lightweight per-probe summary used by ``list_probes``.

    Pydantic so FastMCP renders the JSON Schema; mirrors the daemon's
    :func:`_serialize_snapshot` for ``list_probes`` (no derived
    ``last_sample_age_ms`` here, since some probes may have no last
    status time yet).
    """

    serial: str = Field(description="Probe serial as read from advertisement.")
    connection_state: str = Field(
        description=(
            "One of: discovered, advertisement_only, connected, disconnected. "
            "Driven by the per-probe supervisor."
        ),
    )
    session_id: int | None = Field(default=None, description="Probe session id, if known.")
    cook_id: int | None = Field(default=None, description="Currently-open cook id, if any.")
    last_status_ts_ms: int | None = Field(
        default=None,
        description="Timestamp of the last Probe Status notification (ms since epoch).",
    )
    rssi: int | None = Field(default=None, description="Last observed RSSI in dBm, if known.")


class ProbeSnapshot(BaseModel):
    """Full snapshot for ``get_status``.

    Adds ``last_sample_age_ms`` (derived on the daemon side from
    sample-time vs response-time) so Claude can answer "how stale is this
    reading?" without a second call.
    """

    serial: str
    connection_state: str
    session_id: int | None = None
    cook_id: int | None = None
    last_status_ts_ms: int | None = None
    rssi: int | None = None
    last_sample_age_ms: int | None = Field(
        default=None,
        description=(
            "ms between the last Probe Status sample and the daemon's "
            "response time. None if the probe has never sampled."
        ),
    )


class WriteResult(BaseModel):
    """Result of a daemon-side write op."""

    ok: bool = True
    probe_serial: str
    op: str
    detail: str | None = None


class DiagnoseReport(BaseModel):
    """Daemon health report.

    The daemon emits a free-form dict; we project the documented
    fields into a typed envelope. Unknown / future fields land in
    ``extra`` so a bumped daemon never breaks the MCP layer.
    """

    uptime_ms: int = 0
    probes: int = 0
    open_cooks: int = 0
    samples: int = 0
    events: int = 0
    queue_depth: int | None = None
    persistence_error_count: int | None = None
    last_sample_age_ms: int | None = None
    extra: dict[str, Any] = Field(default_factory=dict)


# Lifespan + server -------------------------------------------------------


@dataclass
class _LifespanState:
    """Container for objects that live as long as the MCP server."""

    client: DaemonSocketClient


@dataclass
class MeatMCPServer:
    """The composed FastMCP server.

    Construct with an explicit ``socket_path`` (CLI passes this through
    so tests + non-default deployments don't get default-pathed). The
    ``client_factory`` seam lets unit tests inject a stub client without
    spinning up a real Unix socket.
    """

    socket_path: Path | None = None
    name: str = "meat-mcp"
    instructions: str | None = (
        "Live monitor for Combustion Inc. Predictive Thermometers. "
        "Tools read snapshot state from the local daemon and let you set "
        "target temperatures, alarms, and reset cook segmentation. "
        "Out-of-range inputs are rejected before any radio write."
    )
    client_factory: Any = None  # () -> DaemonSocketClient; defaults to constructing one

    _client: DaemonSocketClient | None = field(default=None, init=False)
    _mcp: FastMCP | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        if self.client_factory is None:
            self.client_factory = self._default_client_factory
        self._mcp = FastMCP(
            self.name,
            instructions=self.instructions,
            lifespan=self._lifespan,
        )
        self._register_tools(self._mcp)

    # --- public surface --------------------------------------------------

    @property
    def mcp(self) -> FastMCP:
        """The underlying FastMCP instance — exposed so the CLI can call ``run``."""
        assert self._mcp is not None
        return self._mcp

    def set_client_for_testing(self, client: DaemonSocketClient) -> None:
        """Inject a stub client without going through the lifespan.

        Unit tests use this so the tool methods can be exercised
        directly. The lifespan still wires its own client when run for
        real; this overrides only the in-process attribute.
        """
        self._client = client

    async def run_stdio(self) -> None:
        """Run the FastMCP stdio transport — entry point for ``meat-mcp mcp``."""
        assert self._mcp is not None
        await self._mcp.run_stdio_async()

    # --- lifespan --------------------------------------------------------

    def _default_client_factory(self) -> DaemonSocketClient:
        return DaemonSocketClient(socket_path=self.socket_path)

    @asynccontextmanager
    async def _lifespan(self, _server: FastMCP) -> AsyncIterator[_LifespanState]:
        """Construct the client unconnected and store it for tool methods.

        The lifespan never connects. That's deliberate — connecting here
        would mean a missing daemon crashes the MCP server at startup,
        rather than surfacing as a tool error Claude can show the user.
        """
        client = self.client_factory()
        self._client = client
        try:
            yield _LifespanState(client=client)
        finally:
            self._client = None
            await client.close()

    # --- tool implementations --------------------------------------------

    def _register_tools(self, mcp: FastMCP) -> None:
        """Wire the tool decorators against bound methods.

        We register through bound methods rather than free functions so
        tool implementations can read ``self._client`` (set either by the
        lifespan or by :meth:`set_client_for_testing`). The downside is
        we can't use the ``@mcp.tool()`` decorator directly on the class
        body — we wire each one explicitly here.
        """

        @mcp.tool()
        async def list_probes() -> list[ProbeInfo]:
            """Return all probes the daemon knows about with last-seen state."""
            return await self.list_probes()

        @mcp.tool()
        async def get_status(probe_serial: str | None = None) -> list[ProbeSnapshot]:
            """Return full snapshots; filter to one probe with ``probe_serial``."""
            return await self.get_status(probe_serial)

        @mcp.tool()
        async def set_target(probe_serial: str, temp_c: float) -> WriteResult:
            """Set the target temperature for a probe (Set Prediction).

            Out-of-range temperatures are rejected before any radio write.
            """
            return await self.set_target(probe_serial, temp_c)

        @mcp.tool()
        async def set_alarms(
            probe_serial: str,
            low_c: float | None = None,
            high_c: float | None = None,
        ) -> WriteResult:
            """Set high/low alarms for a probe.

            Each present bound is bounds-checked before the radio write.
            """
            return await self.set_alarms(probe_serial, low_c, high_c)

        @mcp.tool()
        async def reset_cook(probe_serial: str) -> WriteResult:
            """Force-close the open cook and start a new one for the probe."""
            return await self.reset_cook(probe_serial)

        @mcp.tool()
        async def diagnose() -> DiagnoseReport:
            """Daemon health report (uptime, probe count, queue depth, …)."""
            return await self.diagnose()

    # --- typed methods (testable) ---------------------------------------

    async def list_probes(self) -> list[ProbeInfo]:
        client = self._require_client()
        try:
            data = await client.call("list_probes")
        except (DaemonUnreachableError, RemoteError, DaemonTimeoutError) as exc:
            raise self._tool_error(exc) from exc
        probes = data.get("probes") or []
        return [ProbeInfo(**p) for p in probes]

    async def get_status(self, probe_serial: str | None) -> list[ProbeSnapshot]:
        client = self._require_client()
        try:
            if probe_serial is None:
                # Broadcast: list_probes gives us the full set, then we
                # round-trip get_status per probe so each carries its
                # derived ``last_sample_age_ms``.
                listing = await client.call("list_probes")
                serials = [p["serial"] for p in (listing.get("probes") or [])]
                results: list[ProbeSnapshot] = []
                for serial in serials:
                    snap = await client.call("get_status", {"probe_serial": serial})
                    results.append(ProbeSnapshot(**snap))
                return results
            data = await client.call("get_status", {"probe_serial": probe_serial})
            return [ProbeSnapshot(**data)]
        except (DaemonUnreachableError, RemoteError, DaemonTimeoutError) as exc:
            raise self._tool_error(exc) from exc

    async def set_target(self, probe_serial: str, temp_c: float) -> WriteResult:
        # Pre-socket bounds check. Defense in depth: the BLE encoder
        # raises OutOfRangeError at write time, but we surface the
        # rejection synchronously here — no socket round-trip, no audit
        # row for an obviously-bad input, no chance of confusing Claude
        # with a stale "ok" if the daemon ever loosens its check.
        if not (SET_TARGET_MIN_C <= temp_c <= SET_TARGET_MAX_C):
            raise ToolError(
                f"out_of_range: temp_c={temp_c} outside [{SET_TARGET_MIN_C}, {SET_TARGET_MAX_C}] °C"
            )

        client = self._require_client()
        try:
            await client.call("set_target", {"probe_serial": probe_serial, "temp_c": temp_c})
        except (DaemonUnreachableError, RemoteError, DaemonTimeoutError) as exc:
            raise self._tool_error(exc) from exc
        return WriteResult(probe_serial=probe_serial, op="set_target", detail=f"target={temp_c}C")

    async def set_alarms(
        self,
        probe_serial: str,
        low_c: float | None,
        high_c: float | None,
    ) -> WriteResult:
        # Each present bound is independently checked. A missing bound
        # is fine — the daemon's encoder accepts a partial alarm set.
        if low_c is not None and not (SET_ALARMS_MIN_C <= low_c <= SET_ALARMS_MAX_C):
            raise ToolError(
                f"out_of_range: low_c={low_c} outside [{SET_ALARMS_MIN_C}, {SET_ALARMS_MAX_C}] °C"
            )
        if high_c is not None and not (SET_ALARMS_MIN_C <= high_c <= SET_ALARMS_MAX_C):
            raise ToolError(
                f"out_of_range: high_c={high_c} outside [{SET_ALARMS_MIN_C}, {SET_ALARMS_MAX_C}] °C"
            )

        client = self._require_client()
        args: dict[str, Any] = {"probe_serial": probe_serial}
        if low_c is not None:
            args["low_c"] = low_c
        if high_c is not None:
            args["high_c"] = high_c
        try:
            await client.call("set_alarms", args)
        except (DaemonUnreachableError, RemoteError, DaemonTimeoutError) as exc:
            raise self._tool_error(exc) from exc
        return WriteResult(probe_serial=probe_serial, op="set_alarms")

    async def reset_cook(self, probe_serial: str) -> WriteResult:
        # No allow_writes gate here — reset_cook is a manual recovery
        # path the daemon always permits. The daemon makes that call,
        # not us.
        client = self._require_client()
        try:
            await client.call("reset_cook", {"probe_serial": probe_serial})
        except (DaemonUnreachableError, RemoteError, DaemonTimeoutError) as exc:
            raise self._tool_error(exc) from exc
        return WriteResult(probe_serial=probe_serial, op="reset_cook")

    async def diagnose(self) -> DiagnoseReport:
        client = self._require_client()
        try:
            data = await client.call("diagnose")
        except (DaemonUnreachableError, RemoteError, DaemonTimeoutError) as exc:
            raise self._tool_error(exc) from exc
        # Project documented fields; everything else lands in ``extra``.
        known_fields = {
            "uptime_ms",
            "probes",
            "open_cooks",
            "samples",
            "events",
            "queue_depth",
            "persistence_error_count",
            "last_sample_age_ms",
        }
        extra = {k: v for k, v in data.items() if k not in known_fields}
        return DiagnoseReport(
            uptime_ms=int(data.get("uptime_ms", 0) or 0),
            probes=int(data.get("probes", 0) or 0),
            open_cooks=int(data.get("open_cooks", 0) or 0),
            samples=int(data.get("samples", 0) or 0),
            events=int(data.get("events", 0) or 0),
            queue_depth=data.get("queue_depth"),
            persistence_error_count=data.get("persistence_error_count"),
            last_sample_age_ms=data.get("last_sample_age_ms"),
            extra=extra,
        )

    # --- helpers ---------------------------------------------------------

    def _require_client(self) -> DaemonSocketClient:
        if self._client is None:
            # The lifespan should always have wired one. If we hit this,
            # someone called a tool method without going through the
            # FastMCP request lifecycle and without injecting a test
            # client — surface as a structured error rather than an
            # AttributeError.
            raise ToolError(
                f"internal_error: MCP server has no daemon client wired. {DAEMON_UNREACHABLE_HINT}"
            )
        return self._client

    def _tool_error(self, exc: Exception) -> ToolError:
        """Map a client exception to a structured FastMCP ToolError.

        Carries the daemon's error code in the message so Claude can
        recognise specific failure modes (``write_disabled``,
        ``rate_limited``, ``probe_disconnected``, …).
        """
        if isinstance(exc, RemoteError):
            return ToolError(f"{exc.code}: {exc.message}")
        if isinstance(exc, DaemonUnreachableError):
            return ToolError(f"daemon_unreachable: {exc}. {DAEMON_UNREACHABLE_HINT}")
        if isinstance(exc, DaemonTimeoutError):
            return ToolError(f"daemon_timeout: op={exc.op} exceeded {exc.timeout_seconds}s")
        return ToolError(f"daemon_protocol_error: {exc}")


# Module-level entry point -------------------------------------------------


def build_server(socket_path: Path | None = None) -> MeatMCPServer:
    """Construct a :class:`MeatMCPServer` ready for ``run_stdio()``.

    Module-level helper because the CLI just wants the simple
    "give me a server" path. Keeping it as a function not a singleton
    means tests can spawn multiple servers independently.
    """
    return MeatMCPServer(socket_path=socket_path)


def now_ms() -> int:
    """Wall-clock helper; pulled out so tests can monkeypatch."""
    return int(time.time() * 1000)


__all__ = [
    "DAEMON_UNREACHABLE_HINT",
    "SET_ALARMS_MAX_C",
    "SET_ALARMS_MIN_C",
    "SET_TARGET_MAX_C",
    "SET_TARGET_MIN_C",
    "DiagnoseReport",
    "MeatMCPServer",
    "ProbeInfo",
    "ProbeSnapshot",
    "WriteResult",
    "build_server",
    "now_ms",
]
