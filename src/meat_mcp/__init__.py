"""meat-mcp: live monitor + MCP server for the Combustion Predictive Thermometer."""

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version

try:
    __version__ = _pkg_version("meat-mcp")
except PackageNotFoundError:
    __version__ = "0.0.0+local"

__all__ = ["__version__"]
