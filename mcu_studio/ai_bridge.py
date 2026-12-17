"""Local HTTP control bridge for AI agents (HTTP + MCP over loopback).

The bridge is created on the GUI thread and only exposes a loopback HTTP server.
Every request is marshalled back onto the GUI thread through a queued signal, so
it reuses the same code paths as the normal UI (sampling, variable writes, DB,
bridge lifecycle) without touching Qt objects from worker threads.
"""

from __future__ import annotations

import csv as _csv
import json
import os
import secrets
import struct
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from PyQt6.QtCore import QMutexLocker, QObject, QTimer, Qt, pyqtSignal

from . import __version__

DEFAULT_PORT = 8765
PORT_SCAN_COUNT = 20
PROTOCOL_VERSION = 1
DISCOVERY_NAME = "mcu_studio_bridge.json"


def discovery_path() -> str:
    return os.path.join(tempfile.gettempdir(), DISCOVERY_NAME)


def _split_names(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return [part.strip() for part in str(value).split(",") if part.strip()]


def _parse_address(value) -> int:
    if isinstance(value, int):
        return value
    text = str(value).strip()
    return int(text, 0)


def _parse_channel(value) -> int:
    text = str(value).strip().upper().replace("CH", "").strip()
    index = int(text) - 1
    if index not in (0, 1, 2):
        raise ValueError("channel must be CH1, CH2 or CH3")
    return index


class _Dispatcher(QObject):
    invoke = pyqtSignal(object)

    def __init__(self):
        super().__init__()
        self.invoke.connect(self._execute, Qt.ConnectionType.QueuedConnection)

    def _execute(self, payload):
        try:
            payload["result"] = payload["func"]()
        except Exception as exc:  # noqa: BLE001 - reported to the HTTP client
            payload["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            payload["event"].set()


def _collect_snapshots(window, names=None):
    with QMutexLocker(window.buffer_mutex):
        memory = {}
        for index, path in enumerate(window.ch_paths):
            if not path:
                continue
            memory[path] = (
                list(window.ch_time_stamps[index]),
                list(window.ch_buffers[index]),
            )
        available = [path for path in window.ch_paths if path]
    targets = names if names else available
    result = []
    for path in targets:
        times, values = memory.get(path, ([], []))
        db_rows = window.db.get_sample_history(path, window.history_session_id)
        if not db_rows and not times:
            db_rows = window.db.get_sample_history(path)
        merged = {round(float(t), 6): float(v) for t, v in db_rows}
        merged.update({round(float(t), 6): float(v) for t, v in zip(times, values)})
        result.append((path, sorted(merged.items())))
    return result


def _cmd_status(window):
    sampling = bool(getattr(window, "worker", None) and window.worker.isRunning())
    channels = {}
    for index in range(3):
        paths = list(window.plot_active_paths[index]) if index < len(window.plot_active_paths) else []
        channels[f"CH{index + 1}"] = paths
    hz_text = window.wave_hz_combo.currentText() if hasattr(window, "wave_hz_combo") else ""
    if hz_text == "自定义" and hasattr(window, "custom_hz_edit"):
        hz_text = window.custom_hz_edit.text().strip() + " Hz"
    latest = {}
    with QMutexLocker(window.buffer_mutex):
        for path in window.ch_paths:
            if path:
                latest[path] = window.latest_values.get(path)
    return {
        "version": __version__,
        "backend_mode": window.config.backend_mode,
        "connected": not bool(window.backend_suspended),
        "sampling": sampling,
        "frozen": bool(getattr(window, "is_frozen", False)),
        "sample_rate": hz_text,
        "channels": channels,
        "channel_paths": list(window.ch_paths),
        "latest": latest,
        "elf_path": getattr(window.config, "elf_path", ""),
        "flash_active": bool(window.flash_sequence_active),
        "watched_variables": len(window.db.get_all_vars()),
    }


def _cmd_variables(window):
    result = []
    for name, v_type, offset, base_var, tab_idx in window.db.get_all_vars():
        address = None
        try:
            address = window.resolve_saved_variable_address(name, offset, base_var)
        except Exception:
            address = None
        result.append({
            "name": name,
            "type": v_type,
            "offset": offset,
            "base": base_var,
            "tab": int(tab_idx),
            "address": hex(address) if address is not None else None,
            "channel": window.ch_paths.index(name) + 1 if name in window.ch_paths else None,
        })
    return {"variables": result, "count": len(result)}


def _cmd_values(window, names=None):
    wanted = list(names) if names else []
    if not wanted:
        for path in window.ch_paths:
            if path and path not in wanted:
                wanted.append(path)
        for path in window.latest_values:
            if path not in wanted:
                wanted.append(path)
    values = {}
    with QMutexLocker(window.buffer_mutex):
        for name in wanted:
            entry = {"name": name, "value": window.latest_values.get(name)}
            if name in window.ch_paths:
                index = window.ch_paths.index(name)
                stamps = window.ch_time_stamps[index]
                buffers = window.ch_buffers[index]
                if stamps and buffers:
                    entry["timestamp_ms"] = float(stamps[-1])
                    entry["sampled_value"] = float(buffers[-1])
                    entry["samples"] = len(buffers)
            values[name] = entry
    return {"values": values, "count": len(values)}


def _cmd_samples(window, names=None, since_ms=None, until_ms=None):
    snapshots = _collect_snapshots(window, names)
    filtered = []
    for index, (path, rows) in enumerate(snapshots):
        if since_ms is not None or until_ms is not None:
            rows = [
                (t, v) for t, v in rows
                if (since_ms is None or t >= since_ms)
                and (until_ms is None or t <= until_ms)
            ]
        filtered.append((index, path, rows))
    from .ui_parts.window.workspace import build_merged_csv_rows

    header, table = build_merged_csv_rows(filtered)
    return {"columns": header, "rows": table, "count": len(table)}


def _cmd_export_csv(window, body):
    names = _split_names(body.get("names"))
    export_all = bool(body.get("all", not names))
    snapshots = _collect_snapshots(window, None if export_all else names)
    wrapped = [(index, path, rows) for index, (path, rows) in enumerate(snapshots)]
    from .ui_parts.window.workspace import build_merged_csv_rows

    header, table = build_merged_csv_rows(wrapped)
    if not table:
        raise RuntimeError("no sample data to export")
    target = body.get("path")
    if not target:
        target = os.path.join(
            tempfile.gettempdir(),
            f"mcu_studio_export_{time.strftime('%Y%m%d_%H%M%S')}.csv",
        )
    target = os.path.abspath(str(target))
    parent = os.path.dirname(target)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(target, "w", newline="", encoding="utf-8-sig") as stream:
        writer = _csv.writer(stream)
        writer.writerow(header)
        writer.writerows(table)
    return {"path": target, "columns": header, "rows": len(table)}


def _cmd_write(window, body):
    name = body.get("name")
    if name:
        value = body.get("value")
        if value is None:
            raise ValueError("value is required")
        sequence = window.queue_variable_write(str(name), value)
        if not sequence:
            raise RuntimeError(
                f"write failed (unknown variable, invalid value or backend not ready): {name}"
            )
        return {"name": str(name), "value": value, "sequence": int(sequence)}
    if body.get("address") is not None:
        address = _parse_address(body["address"])
        value = body.get("value")
        if value is None:
            raise ValueError("value is required")
        size = int(body.get("size", 4))
        kind = str(body.get("type", "uint")).lower()
        if kind in ("float", "float32"):
            data = struct.pack("<f", float(value))
        elif kind in ("double", "float64"):
            data = struct.pack("<d", float(value))
        elif kind in ("int", "int32"):
            data = int(value).to_bytes(4, "little", signed=True)
        elif kind in ("int16",):
            data = int(value).to_bytes(2, "little", signed=True)
        elif kind in ("uint16",):
            data = int(value).to_bytes(2, "little", signed=False)
        elif kind in ("int8",):
            data = int(value).to_bytes(1, "little", signed=True)
        elif kind in ("uint8", "byte"):
            data = int(value).to_bytes(1, "little", signed=False)
        else:
            data = int(value).to_bytes(size, "little", signed=("int" in kind))
        window.write_memory_bytes(address, list(data))
        return {"address": hex(address), "size": len(data), "hex": data.hex()}
    raise ValueError("provide 'name' or 'address'")


def _cmd_memory_read(window, body):
    address = _parse_address(body.get("address"))
    size = int(body.get("size", 4))
    if not 1 <= size <= 65536:
        raise ValueError("size must be in 1..65536")
    data = window.read_memory_bytes(address, size)
    return {"address": hex(address), "size": len(data), "bytes": list(data), "hex": data.hex()}


def _cmd_memory_write(window, body):
    address = _parse_address(body.get("address"))
    raw = body.get("data")
    if isinstance(raw, str):
        data = bytes.fromhex(raw.replace(" ", ""))
    elif isinstance(raw, (list, tuple)):
        data = bytes(int(value) & 0xFF for value in raw)
    else:
        raise ValueError("data must be a hex string or a byte list")
    window.write_memory_bytes(address, list(data))
    return {"address": hex(address), "size": len(data), "hex": data.hex()}


def _cmd_watch(window, body):
    names = _split_names(body.get("names"))
    if body.get("name") and not names:
        names = [str(body["name"]).strip()]
    if not names:
        raise ValueError("name or names is required")
    tab = int(body.get("tab", 0))
    if tab not in window.debug_trees:
        current = window.current_debug_slot()
        if current is not None:
            tab = int(current)
    if tab not in window.debug_trees:
        raise ValueError("invalid debug tab index")
    added = []
    for name in names:
        root = name.split(".")[0].split("[")[0]
        try:
            records = window.elf_db.flatten(root)
        except Exception as exc:
            raise ValueError(f"ELF variable not found: {root}: {exc}") from exc
        if not records:
            raise ValueError(f"ELF variable not found: {root}")
        window.db.replace_root_vars(root, tab, records)
        tree = window.debug_trees.get(tab)
        if tree:
            tree.setUpdatesEnabled(False)
        try:
            for record in records:
                window.inject_var_to_tree_ui(record["path"], record["type"], tab)
        finally:
            if tree:
                tree.setUpdatesEnabled(True)
        added.append(root)
    window.schedule_workspace_save()
    return {"added": added, "tab": tab}


def _cmd_bind(window, body):
    name = body.get("name")
    if not name:
        raise ValueError("name is required")
    plot_idx = _parse_channel(body.get("channel", 1))
    return window.bind_variable_name_to_channel(str(name), plot_idx, body.get("type"))


def _cmd_unbind(window, body):
    name = body.get("name")
    if not name:
        raise ValueError("name is required")
    if body.get("channel") is not None:
        slots = [_parse_channel(body.get("channel"))]
    else:
        slots = [0, 1, 2]
    removed = []
    for slot in slots:
        if name in window.plot_active_paths[slot]:
            window.set_plot_channel_visible(name, slot, False)
            removed.append(f"CH{slot + 1}")
    return {"name": str(name), "removed_from": removed}


def _cmd_sampling_start(window):
    if window.backend_suspended:
        raise RuntimeError("debug backend is not connected; call /session/connect first")
    if getattr(window, "is_frozen", False):
        window.toggle_freeze()
    else:
        window.restart_sampling_thread()
    return {"sampling": bool(window.worker and window.worker.isRunning())}


def _cmd_sampling_stop(window):
    window.stop_sampling_thread(wait_ms=1000)
    return {"sampling": False}


def _cmd_sampling_rate(window, body):
    hz = int(body.get("hz", 0))
    if not 1 <= hz <= 8000:
        raise ValueError("hz must be in 1..8000")
    combo = window.wave_hz_combo
    edit = window.custom_hz_edit
    combo.blockSignals(True)
    combo.setCurrentIndex(0)
    combo.blockSignals(False)
    edit.blockSignals(True)
    edit.setText(str(hz))
    edit.blockSignals(False)
    window._sampling_setting_changed()
    return {"rate_hz": hz}


def _cmd_connect(window):
    window.force_reconnect_engine()
    return {"started": True}


def _cmd_disconnect(window):
    window.disconnect_backend()
    return {"connected": False}


def _cmd_flash(window, body):
    if window.flash_sequence_active:
        raise RuntimeError("flash is already in progress")
    elf_path = body.get("elf_path")
    if elf_path:
        elf_path = os.path.abspath(str(elf_path))
        if not os.path.isfile(elf_path):
            raise ValueError(f"ELF/AXF not found: {elf_path}")
        window.config.elf_path = elf_path
        window.db.save_config("elf_path", elf_path)
    current = getattr(window.config, "elf_path", "") or ""
    if not os.path.isfile(current):
        raise ValueError("config.elf_path is empty or missing; pass elf_path")
    if window.config.backend_mode == "OPENOCD":
        from .core import validate_openocd_config

        validate_openocd_config(window.config)
    else:
        jlink_dir = (
            os.path.dirname(window.config.jlink_dll_dir)
            if os.path.isfile(window.config.jlink_dll_dir)
            else window.config.jlink_dll_dir
        )
        commander = os.path.join(jlink_dir, "JLink.exe")
        if not os.path.isfile(commander):
            raise ValueError(f"JLink.exe not found: {commander}")
        _config, loader_error = window.find_flash_loader_config(
            jlink_dir, window.config.jlink_device
        )
        if loader_error:
            raise ValueError(loader_error)
    window.flash_elf_by_user()
    return {"started": True, "elf_path": window.config.elf_path}


def _cmd_reset(window):
    window.stop_sampling_thread(wait_ms=300)
    error = ""
    if window.config.backend_mode == "OPENOCD":
        if window.openocd_link_alive and window.tcl_socket:
            if window.send_tcl_cmd("reset run") == "ERROR":
                error = "OpenOCD reset failed"
        else:
            error = "OpenOCD not connected"
    else:
        if window.jlink_native_instance:
            try:
                with window.jlink_lock:
                    window.jlink_native_instance.reset()
            except Exception as exc:  # noqa: BLE001
                error = str(exc)
        else:
            error = "J-Link not connected"
    window.force_reconnect_engine()
    if error:
        raise RuntimeError(error)
    return {"reset": True}


def _cmd_clear_history(window):
    removed = window.clear_saved_history(confirm=False, notify=False)
    if removed is None:
        raise RuntimeError("failed to clear sample history")
    return {"removed": removed}


def _cmd_close(window):
    QTimer.singleShot(300, window.close)
    return {"closing": True}


def _api_documentation(bridge):
    return {
        "name": "MCU Live Watch Studio AI bridge",
        "protocol": PROTOCOL_VERSION,
        "version": __version__,
        "auth": "send X-MCU-Token header (or ?token=) from the discovery file",
        "discovery_file": discovery_path(),
        "client": "python tools/mcu_agent.py <command>",
        "mcp": "python tools/mcp_mcu_studio.py (stdio MCP server)",
        "permissions": "unrestricted: same privileges as the GUI (read/write/flash/reset/close)",
        "endpoints": {
            "GET /doc": "this document",
            "GET /status": "connection, sampling, channels, latest values",
            "GET /variables": "watch-list variables with address/type/channel",
            "GET /values?names=a,b": "latest value for variables (all if names omitted)",
            "GET /samples?names=a,b&since_ms=&until_ms=": "timestamp-aligned sample table",
            "POST /watch": "{name}|{names, tab} add variable(s) to a debug window",
            "POST /channel/bind": "{name, channel: 1..3} bind variable to CH",
            "POST /channel/unbind": "{name, channel?} remove from CH",
            "POST /write": "{name, value} or {address, value, size?, type?}",
            "POST /memory/read": "{address, size}",
            "POST /memory/write": "{address, data: hex|byte list}",
            "POST /sampling/start": "{}",
            "POST /sampling/stop": "{}",
            "POST /sampling/rate": "{hz: 1..8000}",
            "POST /session/connect": "{}",
            "POST /session/disconnect": "{}",
            "POST /flash": "{elf_path?} flash via current backend",
            "POST /reset": "{} reset and reconnect",
            "POST /export/csv": "{all?, names?, path?} merged wide CSV",
            "POST /history/clear": "{} delete stored sample history of current profile",
            "POST /app/close": "{} close the application",
        },
    }


class _BridgeHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler):
        super().__init__(address, handler)
        self.bridge = None


class _BridgeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):  # noqa: A002
        return

    def _send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self):
        bridge = self.server.bridge
        token = self.headers.get("X-MCU-Token", "")
        auth = self.headers.get("Authorization", "")
        if not token and auth.lower().startswith("bearer "):
            token = auth[7:].strip()
        if not token:
            query = parse_qs(urlparse(self.path).query)
            token = (query.get("token") or [""])[0]
        return token == bridge.token

    def _handle(self, method):
        bridge = self.server.bridge
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        if not self._authorized():
            self._send_json(
                401,
                {
                    "ok": False,
                    "error": "missing or invalid X-MCU-Token; read it from the discovery file",
                },
            )
            return
        query = parse_qs(parsed.query)
        body = {}
        if method == "POST":
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            if raw:
                try:
                    body = json.loads(raw.decode("utf-8"))
                except Exception as exc:  # noqa: BLE001
                    self._send_json(400, {"ok": False, "error": f"invalid JSON: {exc}"})
                    return
        try:
            data = bridge.handle_request(method, path, query, body)
        except Exception as exc:  # noqa: BLE001
            self._send_json(400, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        else:
            self._send_json(200, {"ok": True, "data": data})

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")


class AiBridge:
    """Loopback HTTP server that forwards calls to the GUI thread."""

    def __init__(self, window):
        self.window = window
        self.token = secrets.token_hex(16)
        self.dispatcher = _Dispatcher()
        self.server = None
        self.thread = None
        self.port = None
        self.url = ""
        self.discovery_path = discovery_path()

    def start(self):
        server = None
        for candidate in list(range(DEFAULT_PORT, DEFAULT_PORT + PORT_SCAN_COUNT)) + [0]:
            try:
                server = _BridgeHTTPServer(("127.0.0.1", candidate), _BridgeHandler)
            except OSError:
                continue
            break
        if server is None:
            raise RuntimeError("no free loopback port available")
        server.bridge = self
        self.server = server
        self.port = int(server.server_address[1])
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.1},
            daemon=True,
            name="mcu-ai-bridge",
        )
        self.thread.start()
        self._write_discovery()

    def _write_discovery(self):
        payload = {
            "url": self.url,
            "port": self.port,
            "token": self.token,
            "pid": os.getpid(),
            "version": __version__,
            "protocol": PROTOCOL_VERSION,
            "discovery_file": self.discovery_path,
            "client": "python tools/mcu_agent.py <command>",
            "mcp": "python tools/mcp_mcu_studio.py",
        }
        try:
            with open(self.discovery_path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2)
        except OSError:
            pass

    def stop(self):
        server = self.server
        self.server = None
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass
        try:
            if os.path.isfile(self.discovery_path):
                with open(self.discovery_path, encoding="utf-8") as handle:
                    info = json.load(handle)
                if int(info.get("pid", -1)) == os.getpid():
                    os.remove(self.discovery_path)
        except Exception:
            pass

    def dispatch(self, func, timeout=10.0):
        payload = {
            "func": func,
            "event": threading.Event(),
            "result": None,
            "error": None,
        }
        self.dispatcher.invoke.emit(payload)
        if not payload["event"].wait(timeout):
            raise TimeoutError("GUI thread did not process the request in time")
        if payload["error"]:
            raise RuntimeError(payload["error"])
        return payload["result"]

    def handle_request(self, method, path, query, body):
        if path in ("/", "/doc"):
            return _api_documentation(self)
        def q(name, default=None):
            values = query.get(name)
            return values[0] if values else default

        window = self.window
        if method == "GET" and path == "/status":
            return self.dispatch(lambda: _cmd_status(window))
        if method == "GET" and path == "/variables":
            return self.dispatch(lambda: _cmd_variables(window))
        if method == "GET" and path == "/values":
            names = _split_names(q("names"))
            return self.dispatch(lambda: _cmd_values(window, names))
        if method == "GET" and path == "/samples":
            names = _split_names(q("names"))
            since = q("since_ms")
            until = q("until_ms")
            since_value = float(since) if since not in (None, "") else None
            until_value = float(until) if until not in (None, "") else None
            return self.dispatch(
                lambda: _cmd_samples(window, names, since_value, until_value), timeout=30.0
            )
        if method == "POST" and path == "/watch":
            return self.dispatch(lambda: _cmd_watch(window, body))
        if method == "POST" and path == "/channel/bind":
            return self.dispatch(lambda: _cmd_bind(window, body))
        if method == "POST" and path == "/channel/unbind":
            return self.dispatch(lambda: _cmd_unbind(window, body))
        if method == "POST" and path == "/write":
            return self.dispatch(lambda: _cmd_write(window, body))
        if method == "POST" and path == "/memory/read":
            return self.dispatch(lambda: _cmd_memory_read(window, body))
        if method == "POST" and path == "/memory/write":
            return self.dispatch(lambda: _cmd_memory_write(window, body))
        if method == "POST" and path == "/sampling/start":
            return self.dispatch(lambda: _cmd_sampling_start(window))
        if method == "POST" and path == "/sampling/stop":
            return self.dispatch(lambda: _cmd_sampling_stop(window))
        if method == "POST" and path == "/sampling/rate":
            return self.dispatch(lambda: _cmd_sampling_rate(window, body))
        if method == "POST" and path == "/session/connect":
            return self.dispatch(lambda: _cmd_connect(window))
        if method == "POST" and path == "/session/disconnect":
            return self.dispatch(lambda: _cmd_disconnect(window))
        if method == "POST" and path == "/flash":
            return self.dispatch(lambda: _cmd_flash(window, body))
        if method == "POST" and path == "/reset":
            return self.dispatch(lambda: _cmd_reset(window), timeout=15.0)
        if method == "POST" and path == "/export/csv":
            return self.dispatch(lambda: _cmd_export_csv(window, body), timeout=30.0)
        if method == "POST" and path == "/history/clear":
            return self.dispatch(lambda: _cmd_clear_history(window), timeout=30.0)
        if method == "POST" and path == "/app/close":
            return self.dispatch(lambda: _cmd_close(window))
        raise ValueError(f"unknown endpoint: {method} {path}")
