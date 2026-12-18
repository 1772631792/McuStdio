"""MCP/agent integration package for MCU Live Watch Studio.

Everything that talks to AI clients lives in this folder: the stdio MCP
server, the command-line client, bridge discovery, and one-click client
configuration helpers. Only the Python standard library is required.
"""

from __future__ import annotations


def app_version() -> str:
    """Return the application version without importing the Qt application."""
    try:
        from mcu_studio import __version__

        return str(__version__)
    except Exception:  # noqa: BLE001 - standalone MCP tools still work without the app package
        return "unknown"


__all__ = ["app_version"]
