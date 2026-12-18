"""Single source of truth for MCP tool definitions, schemas and bridge routes."""

from __future__ import annotations

_SCHEMA_EXTRA = {"additionalProperties": False}


def _annotations(read_only: bool = False, destructive: bool = False) -> dict:
    return {
        "readOnlyHint": bool(read_only),
        "destructiveHint": bool(destructive),
        "openWorldHint": False,
    }


def _prop(kind: str, description: str, items: dict | None = None) -> dict:
    prop = {"type": kind, "description": description}
    if items is not None:
        prop["items"] = items
    return prop


def _schema(properties: dict | None = None, required: list[str] | None = None) -> dict:
    return {
        "type": "object",
        "properties": properties or {},
        "required": required or [],
        **_SCHEMA_EXTRA,
    }


_STRING = {"type": "string"}
_NUMBER = {"type": "number"}
_INTEGER = {"type": "integer"}
_BOOLEAN = {"type": "boolean"}

# (name, description, properties, required, method, path, annotations)
_SPECS = [
    (
        "mcu_status",
        "Get connection status, sampling state, sample rate, channels and latest values.",
        None,
        None,
        "GET",
        "/status",
        _annotations(read_only=True),
    ),
    (
        "mcu_list_variables",
        "List watched variables with type, address, tab and bound channel.",
        None,
        None,
        "GET",
        "/variables",
        _annotations(read_only=True),
    ),
    (
        "mcu_read_values",
        "Read latest sampled values (and last timestamp) for variables.",
        {"names": _prop("array", "Variable names; omit for all channel variables.", _STRING)},
        None,
        "GET",
        "/values",
        _annotations(read_only=True),
    ),
    (
        "mcu_read_samples",
        "Read timestamp-aligned sample table (merged SQLite history + memory).",
        {
            "names": _prop("array", "Variable names; omit for all.", _STRING),
            "since_ms": _prop("number", "Optional start time in ms."),
            "until_ms": _prop("number", "Optional end time in ms."),
            "limit": _prop("integer", "Optional max rows (1..100000; default 20000, latest rows returned)."),
        },
        None,
        "GET",
        "/samples",
        _annotations(read_only=True),
    ),
    (
        "mcu_write_variable",
        "Write a watched variable by name via the normal type-aware write queue.",
        {
            "name": _prop("string", "Variable path, e.g. pid.kp"),
            "value": _prop("string", "New value (number or enum name)."),
        },
        ["name", "value"],
        "POST",
        "/write",
        _annotations(destructive=True),
    ),
    (
        "mcu_write_memory",
        "Write raw bytes to an address (hex address, hex string data).",
        {
            "address": _prop("string", "Address, e.g. 0x20000000"),
            "data": _prop("string", "Hex bytes, e.g. '01 02 03 04'"),
        },
        ["address", "data"],
        "POST",
        "/memory/write",
        _annotations(destructive=True),
    ),
    (
        "mcu_read_memory",
        "Read raw memory bytes at an address.",
        {
            "address": _prop("string", "Address, e.g. 0x20000000"),
            "size": _prop("integer", "Byte count (1..65536)."),
        },
        ["address", "size"],
        "POST",
        "/memory/read",
        _annotations(read_only=True),
    ),
    (
        "mcu_add_watch",
        "Add ELF variables to a debug watch window by name.",
        {
            "name": _prop("string", "Variable/struct root name."),
            "names": _prop("array", "Multiple variable/struct root names.", _STRING),
            "tab": _prop("integer", "Debug window slot 0..2 (default 0)."),
        },
        None,
        "POST",
        "/watch",
        _annotations(),
    ),
    (
        "mcu_bind_channel",
        "Bind a watched variable to waveform channel CH1/CH2/CH3 and start sampling.",
        {
            "name": _prop("string", "Variable path."),
            "channel": _prop("string", "CH1, CH2 or CH3 (or 1..3)."),
        },
        ["name", "channel"],
        "POST",
        "/channel/bind",
        _annotations(),
    ),
    (
        "mcu_unbind_channel",
        "Remove a variable from a channel (or all channels).",
        {
            "name": _prop("string", "Variable path."),
            "channel": _prop("string", "Optional channel; omit for all."),
        },
        ["name"],
        "POST",
        "/channel/unbind",
        _annotations(),
    ),
    (
        "mcu_start_sampling",
        "Start waveform sampling.",
        None,
        None,
        "POST",
        "/sampling/start",
        _annotations(),
    ),
    (
        "mcu_stop_sampling",
        "Stop waveform sampling.",
        None,
        None,
        "POST",
        "/sampling/stop",
        _annotations(),
    ),
    (
        "mcu_set_sample_rate",
        "Set sampling rate in Hz (1..8000).",
        {"hz": _prop("integer", "Sample rate Hz.")},
        ["hz"],
        "POST",
        "/sampling/rate",
        _annotations(),
    ),
    (
        "mcu_connect",
        "Connect / reconnect the debug backend.",
        None,
        None,
        "POST",
        "/session/connect",
        _annotations(),
    ),
    (
        "mcu_disconnect",
        "Disconnect the debug backend.",
        None,
        None,
        "POST",
        "/session/disconnect",
        _annotations(),
    ),
    (
        "mcu_flash",
        "Flash the configured (or supplied) ELF/AXF via J-Link or OpenOCD.",
        {"elf_path": _prop("string", "Optional ELF/AXF path to use.")},
        None,
        "POST",
        "/flash",
        _annotations(destructive=True),
    ),
    (
        "mcu_reset",
        "Reset and run the target, then reconnect the backend.",
        None,
        None,
        "POST",
        "/reset",
        _annotations(destructive=True),
    ),
    (
        "mcu_export_csv",
        "Export merged wide CSV (time_ms + one column per variable).",
        {
            "all": _prop("boolean", "Export all sampled variables (default true if names omitted)."),
            "names": _prop("array", "Specific variable names.", _STRING),
            "since_ms": _prop("number", "Optional start time in ms."),
            "until_ms": _prop("number", "Optional end time in ms."),
            "path": _prop("string", "Output CSV path; omit for a temp file."),
        },
        None,
        "POST",
        "/export/csv",
        _annotations(),
    ),
    (
        "mcu_clear_history",
        "Clear stored sample history of the current profile and compact the database.",
        None,
        None,
        "POST",
        "/history/clear",
        _annotations(destructive=True),
    ),
    (
        "mcu_close_app",
        "Close the application.",
        None,
        None,
        "POST",
        "/app/close",
        _annotations(destructive=True),
    ),
]

TOOLS: list[dict] = []
TOOL_MAP: dict[str, tuple[str, str]] = {}
for _name, _description, _properties, _required, _method, _path, _annotations_map in _SPECS:
    TOOLS.append(
        {
            "name": _name,
            "description": _description,
            "inputSchema": _schema(_properties, _required),
            "annotations": _annotations_map,
        }
    )
    TOOL_MAP[_name] = (_method, _path)


def build_tool_params(name: str, arguments: dict | None) -> dict | None:
    """Translate MCP tool arguments into bridge query/body parameters."""
    arguments = arguments or {}
    if name == "mcu_read_values":
        names = arguments.get("names")
        return {"names": ",".join(names)} if isinstance(names, (list, tuple)) and names else None
    if name == "mcu_read_samples":
        names = arguments.get("names")
        params: dict = {}
        if isinstance(names, (list, tuple)) and names:
            params["names"] = ",".join(names)
        if arguments.get("since_ms") is not None:
            params["since_ms"] = arguments["since_ms"]
        if arguments.get("until_ms") is not None:
            params["until_ms"] = arguments["until_ms"]
        if arguments.get("limit") is not None:
            params["limit"] = arguments["limit"]
        return params or None
    if name == "mcu_write_variable":
        return {"name": arguments.get("name"), "value": arguments.get("value")}
    if name == "mcu_write_memory":
        return {"address": arguments.get("address"), "data": arguments.get("data")}
    if name == "mcu_read_memory":
        return {"address": arguments.get("address"), "size": arguments.get("size")}
    if name == "mcu_add_watch":
        params = {}
        if arguments.get("name"):
            params["name"] = arguments["name"]
        if arguments.get("names"):
            params["names"] = arguments["names"]
        if arguments.get("tab") is not None:
            params["tab"] = arguments["tab"]
        return params
    if name == "mcu_bind_channel":
        return {"name": arguments.get("name"), "channel": arguments.get("channel")}
    if name == "mcu_unbind_channel":
        params = {"name": arguments.get("name")}
        if arguments.get("channel") is not None:
            params["channel"] = arguments["channel"]
        return params
    if name == "mcu_set_sample_rate":
        return {"hz": arguments.get("hz")}
    if name == "mcu_flash":
        params = {}
        if arguments.get("elf_path"):
            params["elf_path"] = arguments["elf_path"]
        return params
    if name == "mcu_export_csv":
        params = {}
        if arguments.get("all") is not None:
            params["all"] = bool(arguments["all"])
        if arguments.get("names"):
            params["names"] = arguments["names"]
        if arguments.get("since_ms") is not None:
            params["since_ms"] = arguments["since_ms"]
        if arguments.get("until_ms") is not None:
            params["until_ms"] = arguments["until_ms"]
        if arguments.get("path"):
            params["path"] = arguments["path"]
        return params
    method, _path = TOOL_MAP[name]
    return dict(arguments) if method == "POST" else None
