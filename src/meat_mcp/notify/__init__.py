"""Notification dispatcher and channel adapters.

U5 surface. The dispatcher consumes :class:`meat_mcp.storage.Event`
records produced by the daemon's sample pipeline (U4) and fans them out
to configured channels (ntfy, webhook, macOS) in parallel, with dedup
through SQLite (U3) and per-channel error isolation.

Public re-exports:

- :class:`RealDispatcher` — implements the
  :class:`meat_mcp.daemon.sample_pipeline.EventDispatcher` Protocol.
- :class:`NotificationChannel` — Protocol channel adapters implement.
- :class:`NtfyAdapter`, :class:`WebhookAdapter`, :class:`MacOSAdapter` —
  the three v0.1 channel adapters.
"""

from meat_mcp.notify.dispatcher import NotificationChannel, RealDispatcher
from meat_mcp.notify.macos import MacOSAdapter
from meat_mcp.notify.ntfy import NtfyAdapter
from meat_mcp.notify.webhook import WebhookAdapter

__all__ = [
    "MacOSAdapter",
    "NotificationChannel",
    "NtfyAdapter",
    "RealDispatcher",
    "WebhookAdapter",
]
