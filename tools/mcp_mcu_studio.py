"""Minimal stdio MCP server for the MCU Live Watch Studio AI bridge.

Configure your MCP client (Claude Desktop / Cursor / etc.) with:
  {
    "mcpServers": {
      "mcu-studio": {
        "command": "python",
        "args": ["<repo>/tools/mcp_mcu_studio.py"]
      }
    }
  }
The app must be started with "开启 AI 接入" ticked; this server reads
%TEMP%\\mcu_studio_bridge.json (or MCU_BRIDGE_DISCOVERY) for port and token.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

try:
    from mcu_studio import __version__ as APP_VERSION
except Exception:
    APP_VERSION = "unknown"


def _discovery_path() -> str:
    return os.environ.get("MCU_BRIDGE_DISCOVERY") or os.path.join(
        tempfile.gettempdir(), "mcu_studio_bridge.json"
    )


def _call_bridge(method: str, path: str, params=None, timeout: float = 120.0) -> dict:
    discovery = _discovery_path()
    if not os.path.isfile(discovery):
        return {
            "ok": False,
            "error": (
                f"MCU Studio AI bridge discovery file not found: {discovery}. "
                "Start MCU Studio, tick '开启 AI 接入' on the login page and enter the workspace."
            ),
        }
    try:
        with open(discovery, encoding="utf-8") as handle:
            info = json.load(handle)
        url = info["url"].rstrip("/") + path
        headers = {"X-MCU-Token": info["token"]}
        data = None
        if params is not None:
            if method == "GET":
                query = urllib.parse.urlencode(
                    {key: value for key, value in params.items() if value is not None}
                )
                if query:
                    url += ("&" if "?" in url else "?") + query
            else:
                data = json.dumps(params, ensure_ascii=False).encode("utf-8")
                headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return json.loads(exc.read().decode("utf-8"))
        except Exception:
            return {"ok": False, "error": f"HTTP {exc.code}"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _schema(properties: dict, required: list[str] | None = None) -> dict:
    return {
        "type": "object",
        "properties": properties,
        "required": required or [],
    }


def _prop(kind: str, description: str) -> dict:
    return {"type": kind, "description": description}


TOOLS = [
    {
        "name": "mcu_status",
        "description": "Get connection status, sampling state, sample rate, channels and latest values.",
        "inputSchema": _schema({}),
    },
    {
        "name": "mcu_list_variables",
        "description": "List watched variables with type, address, tab and bound channel.",
        "inputSchema": _schema({}),
    },
    {
        "name": "mcu_read_values",
        "description": "Read latest sampled values (and last timestamp) for variables.",
        "inputSchema": _schema({
            "names": _prop("array", "Variable names; omit for all channel variables."),
        }),
    },
    {
        "name": "mcu_read_samples",
        "description": "Read timestamp-aligned sample table (merged SQLite history + memory).",
        "inputSchema": _schema({
            "names": _prop("array", "Variable names; omit for all."),
            "since_ms": _prop("number", "Optional start time in ms."),
            "until_ms": _prop("number", "Optional end time in ms."),
        }),
    },
    {
        "name": "mcu_write_variable",
        "description": "Write a watched variable by name via the normal type-aware write queue.",
        "inputSchema": _schema({
            "name": _prop("string", "Variable path, e.g. pid.kp"),
            "value": _prop("string", "New value (number or enum name)."),
        }, ["name", "value"]),
    },
    {
        "name": "mcu_write_memory",
        "description": "Write raw bytes to an address (hex address, hex string data).",
        "inputSchema": _schema({
            "address": _prop("string", "Address, e.g. 0x20000000"),
            "data": _prop("string", "Hex bytes, e.g. '01 02 03 04'"),
        }, ["address", "data"]),
    },
    {
        "name": "mcu_read_memory",
        "description": "Read raw memory bytes at an address.",
        "inputSchema": _schema({
            "address": _prop("string", "Address, e.g. 0x20000000"),
            "size": _prop("integer", "Byte count (1..65536)."),
        }, ["address", "size"]),
    },
    {
        "name": "mcu_add_watch",
        "description": "Add ELF variables to a debug watch window by name.",
        "inputSchema": _schema({
            "name": _prop("string", "Variable/struct root name."),
            "names": _prop("array", "Multiple variable/struct root names."),
            "tab": _prop("integer", "Debug window slot 0..2 (default 0)."),
        }),
    },
    {
        "name": "mcu_bind_channel",
        "description": "Bind a watched variable to waveform channel CH1/CH2/CH3 and start sampling.",
        "inputSchema": _schema({
            "name": _prop("string", "Variable path."),
            "channel": _prop("string", "CH1, CH2 or CH3 (or 1..3)."),
        }, ["name", "channel"]),
    },
    {
        "name": "mcu_unbind_channel",
        "description": "Remove a variable from a channel (or all channels).",
        "inputSchema": _schema({
            "name": _prop("string", "Variable path."),
            "channel": _prop("string", "Optional channel; omit for all."),
        }, ["name"]),
    },
    {
        "name": "mcu_start_sampling",
        "description": "Start waveform sampling.",
        "inputSchema": _schema({}),
    },
    {
        "name": "mcu_stop_sampling",
        "description": "Stop waveform sampling.",
        "inputSchema": _schema({}),
    },
    {
        "name": "mcu_set_sample_rate",
        "description": "Set sampling rate in Hz (1..8000).",
        "inputSchema": _schema({"hz": _prop("integer", "Sample rate Hz.")}, ["hz"]),
    },
    {
        "name": "mcu_connect",
        "description": "Connect / reconnect the debug backend.",
        "inputSchema": _schema({}),
    },
    {
        "name": "mcu_disconnect",
        "description": "Disconnect the debug backend.",
        "inputSchema": _schema({}),
    },
    {
        "name": "mcu_flash",
        "description": "Flash the configured (or supplied) ELF/AXF via J-Link or OpenOCD.",
        "inputSchema": _schema({
            "elf_path": _prop("string", "Optional ELF/AXF path to use."),
        }),
    },
    {
        "name": "mcu_reset",
        "description": "Reset and run the target, then reconnect the backend.",
        "inputSchema": _schema({}),
    },
    {
        "name": "mcu_export_csv",
        "description": "Export merged wide CSV (time_ms + one column per variable).",
        "inputSchema": _schema({
            "all": _prop("boolean", "Export all sampled variables (default true if names omitted)."),
            "names": _prop("array", "Specific variable names."),
            "path": _prop("string", "Output CSV path; omit for a temp file."),
        }),
    },
    {
        "name": "mcu_clear_history",
        "description": "Clear stored sample history of the current profile and compact the database.",
        "inputSchema": _schema({}),
    },
    {
        "name": "mcu_close_app",
        "description": "Close the application.",
        "inputSchema": _schema({}),
    },
]

_TOOL_MAP = {
    "mcu_status": ("GET", "/status"),
    "mcu_list_variables": ("GET", "/variables"),
    "mcu_read_values": ("GET", "/values"),
    "mcu_read_samples": ("GET", "/samples"),
    "mcu_write_variable": ("POST", "/write"),
    "mcu_write_memory": ("POST", "/memory/write"),
    "mcu_read_memory": ("POST", "/memory/read"),
    "mcu_add_watch": ("POST", "/watch"),
    "mcu_bind_channel": ("POST", "/channel/bind"),
    "mcu_unbind_channel": ("POST", "/channel/unbind"),
    "mcu_start_sampling": ("POST", "/sampling/start"),
    "mcu_stop_sampling": ("POST", "/sampling/stop"),
    "mcu_set_sample_rate": ("POST", "/sampling/rate"),
    "mcu_connect": ("POST", "/session/connect"),
    "mcu_disconnect": ("POST", "/session/disconnect"),
    "mcu_flash": ("POST", "/flash"),
    "mcu_reset": ("POST", "/reset"),
    "mcu_export_csv": ("POST", "/export/csv"),
    "mcu_clear_history": ("POST", "/history/clear"),
    "mcu_close_app": ("POST", "/app/close"),
}


def _call_tool(name: str, arguments: dict) -> dict:
    if name not in _TOOL_MAP:
        return {"content": [{"type": "text", "text": f"unknown tool: {name}"}], "isError": True}
    method, path = _TOOL_MAP[name]
    arguments = arguments or {}
    params = None
    if name == "mcu_read_values":
        names = arguments.get("names")
        params = {"names": ",".join(names)} if isinstance(names, (list, tuple)) and names else None
    elif name == "mcu_read_samples":
        names = arguments.get("names")
        params = {}
        if isinstance(names, (list, tuple)) and names:
            params["names"] = ",".join(names)
        if arguments.get("since_ms") is not None:
            params["since_ms"] = arguments["since_ms"]
        if arguments.get("until_ms") is not None:
            params["until_ms"] = arguments["until_ms"]
        params = params or None
    elif name == "mcu_write_variable":
        params = {"name": arguments.get("name"), "value": arguments.get("value")}
    elif name == "mcu_write_memory":
        params = {"address": arguments.get("address"), "data": arguments.get("data")}
    elif name == "mcu_read_memory":
        params = {"address": arguments.get("address"), "size": arguments.get("size")}
    elif name == "mcu_add_watch":
        params = {}
        if arguments.get("name"):
            params["name"] = arguments["name"]
        if arguments.get("names"):
            params["names"] = arguments["names"]
        if arguments.get("tab") is not None:
            params["tab"] = arguments["tab"]
    elif name == "mcu_bind_channel":
        params = {"name": arguments.get("name"), "channel": arguments.get("channel")}
    elif name == "mcu_unbind_channel":
        params = {"name": arguments.get("name")}
        if arguments.get("channel") is not None:
            params["channel"] = arguments["channel"]
    elif name == "mcu_set_sample_rate":
        params = {"hz": arguments.get("hz")}
    elif name == "mcu_flash":
        params = {}
        if arguments.get("elf_path"):
            params["elf_path"] = arguments["elf_path"]
    elif name == "mcu_export_csv":
        params = {}
        if arguments.get("all") is not None:
            params["all"] = bool(arguments["all"])
        if arguments.get("names"):
            params["names"] = arguments["names"]
        if arguments.get("path"):
            params["path"] = arguments["path"]
    elif method == "POST":
        params = dict(arguments)
    payload = _call_bridge(method, path, params)
    ok = bool(payload.get("ok"))
    text = json.dumps(payload.get("data") if ok else payload, ensure_ascii=False, indent=2)
    return {"content": [{"type": "text", "text": text}], "isError": not ok}


def _respond(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> int:
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except Exception as exc:  # noqa: BLE001
            _respond({
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"parse error: {exc}"},
            })
            continue
        method = message.get("method")
        message_id = message.get("id")
        params = message.get("params") or {}
        if message_id is None:
            continue
        try:
            if method == "initialize":
                result = {
                    "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "mcu-studio", "version": APP_VERSION},
                }
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                result = _call_tool(params.get("name", ""), params.get("arguments") or {})
            elif method == "ping":
                result = {}
            else:
                _respond({
                    "jsonrpc": "2.0",
                    "id": message_id,
                    "error": {"code": -32601, "message": f"method not found: {method}"},
                })
                continue
            _respond({"jsonrpc": "2.0", "id": message_id, "result": result})
        except Exception as exc:  # noqa: BLE001
            _respond({
                "jsonrpc": "2.0",
                "id": message_id,
                "error": {"code": -32603, "message": str(exc)},
            })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
