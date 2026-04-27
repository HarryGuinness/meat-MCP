"""SQLite persistence for meat-mcp.

Public surface:

- :class:`Repository` — async wrapper around the daemon's SQLite database.
- :class:`Sample`, :class:`Event`, :class:`Probe`, :class:`Cook`,
  :class:`DedupKey` — typed records stored in / retrieved from the database.
- :class:`StorageError` and its subclasses — every disk-related failure mode
  the daemon needs to distinguish (corrupt DB, schema-too-new, etc.).
- :data:`SCHEMA_VERSION` — the latest schema version this build understands.

Schema choices, PRAGMA settings, multi-event commit semantics, and retention
behavior are documented in :doc:`/docs/architecture` and inline above each
load-bearing rule in this package.
"""

from meat_mcp.storage.repository import (
    Cook,
    DedupKey,
    Event,
    Probe,
    Repository,
    Sample,
    now_ms,
)
from meat_mcp.storage.schema import (
    SCHEMA_VERSION,
    ConfigError,
    SchemaTooNewError,
    StorageError,
)

__all__ = [
    "SCHEMA_VERSION",
    "ConfigError",
    "Cook",
    "DedupKey",
    "Event",
    "Probe",
    "Repository",
    "Sample",
    "SchemaTooNewError",
    "StorageError",
    "now_ms",
]
