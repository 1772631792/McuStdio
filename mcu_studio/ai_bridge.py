"""Local HTTP control bridge for AI agents (HTTP + MCP over loopback).

The bridge is created on the GUI thread and only exposes a loopback HTTP server.
Every request is marshalled back onto the GUI thread through a queued signal, so
it reuses the same code paths as the normal UI (sampling, variable writes, DB,
bridge lifecycle) without touching Qt objects from worker threads.
"""

from __future__ import annotations

import bisect
import csv as _csv
import json
import math
import os
import secrets
import sqlite3
import struct
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from PyQt6.QtCore import QMutexLocker, QObject, QTimer, Qt, pyqtSignal

from . import __version__
from mcp.bridge_client import (
    atomic_write_text,
    legacy_discovery_path,
    registry_dir,
    registry_entry_path,
)

DEFAULT_PORT = 8765
PORT_SCAN_COUNT = 20
PROTOCOL_VERSION = 1
DISCOVERY_NAME = "mcu_studio_bridge.json"

# Stability limits for long-running / high-pressure use. Normal single-request
# use stays below these limits and keeps its existing behaviour.
MAX_PENDING_DISPATCH = 32
MAX_HTTP_CONCURRENCY = 32
MAX_HEAVY_JOBS = 4
MAX_REQUEST_BODY = 1024 * 1024
MAX_SAMPLE_ROWS = 20000
MAX_SAMPLE_LIMIT = 100000
MAX_SAMPLE_VARIABLES = 32
MAX_EXPORT_ROWS = 100000


def discovery_path() -> str:
    return legacy_discovery_path()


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


def _coerce_time_parameter(value, name: str):
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a number") from exc
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number


def _clamp_sample_limit(value) -> int:
    if value in (None, ""):
        return MAX_SAMPLE_ROWS
    try:
        limit = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("limit must be an integer") from exc
    return max(1, min(limit, MAX_SAMPLE_LIMIT))


def _memory_slice(timestamps, values, since_ms, until_ms, keep_limit=None):
    """Copy a time-filtered slice of in-memory samples while the caller holds the lock."""
    length = min(len(timestamps), len(values))
    if length == 0:
        return [], False
    start = 0 if since_ms is None else bisect.bisect_left(timestamps, since_ms)
    end = length if until_ms is None else bisect.bisect_right(timestamps, until_ms)
    if start >= end:
        return [], False
    clipped = False
    if keep_limit is not None and end - start > keep_limit:
        start = end - keep_limit
        clipped = True
    rows = [
        (float(timestamps[index]), float(values[index]))
        for index in range(start, end)
    ]
    return rows, clipped


class _Dispatcher(QObject):
    invoke = pyqtSignal(object)

    def __init__(self):
        super().__init__()
        self.invoke.connect(self._execute, Qt.ConnectionType.QueuedConnection)

    def _execute(self, payload):
        try:
            lock = payload.get("lock")
            if lock is not None:
                with lock:
                    if payload.get("cancelled"):
                        payload["error"] = payload.get("error") or "request cancelled"
                        return
                    payload["started"] = True
            else:
                payload["started"] = True
            payload["result"] = payload["func"]()
        except Exception as exc:  # noqa: BLE001 - reported to the HTTP client
            payload["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            cleanup = payload.pop("cleanup", None)
            if cleanup is not None:
                try:
                    cleanup(payload)
                except Exception:  # noqa: BLE001
                    pass
            payload["event"].set()


def _snapshot_samples(window, names, since_ms, until_ms, limit):
    """GUI-thread step: copy only the selected in-memory samples (bounded by limit)."""
    fetch_limit = limit + 1
    with QMutexLocker(window.buffer_mutex):
        ch_paths = list(window.ch_paths)
        channel_index = {}
        for index, path in enumerate(ch_paths):
            if path:
                channel_index[path] = index
        available = [path for path in ch_paths if path]
        targets = list(names) if names else available
        if len(targets) > MAX_SAMPLE_VARIABLES:
            raise ValueError(
                f"一次最多查询 {MAX_SAMPLE_VARIABLES} 个变量，请分批读取或使用 since_ms/until_ms"
            )
        memory = {}
        truncated = False
        for path in targets:
            if path in memory:
                continue
            index = channel_index.get(path)
            if index is None:
                memory[path] = []
                continue
            rows, clipped = _memory_slice(
                window.ch_time_stamps[index],
                window.ch_buffers[index],
                since_ms,
                until_ms,
                keep_limit=fetch_limit,
            )
            memory[path] = rows
            truncated = truncated or clipped
    database = getattr(window, "db", None)
    return {
        "db_path": getattr(database, "path", "") if database is not None else "",
        "profile_id": getattr(database, "active_profile_id", None) if database is not None else None,
        "session_id": getattr(window, "history_session_id", None),
        "targets": targets,
        "memory": memory,
        "truncated": truncated,
    }


def _snapshot_export(window, names, export_all, since_ms, until_ms):
    """GUI-thread step for CSV export: copy bounded memory slices, no DB work."""
    targets = []
    memory = {}
    with QMutexLocker(window.buffer_mutex):
        ch_paths = list(window.ch_paths)
        if export_all:
            target_paths = [(index, path) for index, path in enumerate(ch_paths) if path]
        else:
            target_paths = []
            for index, path in enumerate(names):
                channel = ch_paths.index(path) if path in ch_paths else index
                target_paths.append((channel, path))
        if len(target_paths) > MAX_SAMPLE_VARIABLES:
            raise ValueError(f"一次最多导出 {MAX_SAMPLE_VARIABLES} 个变量，请分批导出")
        for channel, path in target_paths:
            if path not in ch_paths:
                memory[path] = []
                targets.append((channel, path))
                continue
            index = ch_paths.index(path)
            rows, clipped = _memory_slice(
                window.ch_time_stamps[index],
                window.ch_buffers[index],
                since_ms,
                until_ms,
                keep_limit=MAX_EXPORT_ROWS + 1,
            )
            if clipped or len(rows) > MAX_EXPORT_ROWS:
                raise ValueError(
                    f"导出数据超过 {MAX_EXPORT_ROWS} 行上限，请使用 since_ms/until_ms 缩小范围"
                )
            memory[path] = rows
            targets.append((channel, path))
    database = getattr(window, "db", None)
    return {
        "db_path": getattr(database, "path", "") if database is not None else "",
        "profile_id": getattr(database, "active_profile_id", None) if database is not None else None,
        "session_id": getattr(window, "history_session_id", None),
        "targets": targets,
        "memory": memory,
        "since_ms": since_ms,
        "until_ms": until_ms,
    }


def _open_history_connection(db_path):
    if not db_path or not os.path.isfile(db_path):
        return None
    connection = sqlite3.connect(db_path, timeout=5.0)
    try:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("PRAGMA busy_timeout=5000")
    except sqlite3.Error:
        pass
    return connection


def _fetch_history_rows(
    connection,
    profile_id,
    path,
    session_id,
    since_ms,
    until_ms,
    limit,
    allow_fallback,
):
    if connection is None or profile_id is None:
        return []

    def query(session):
        clauses = ["profile_id=?", "session_id=?", "variable=?"]
        arguments = [int(profile_id), session, path]
        if since_ms is not None:
            clauses.append("time_ms>=?")
            arguments.append(float(since_ms))
        if until_ms is not None:
            clauses.append("time_ms<=?")
            arguments.append(float(until_ms))
        where = " AND ".join(clauses)
        sql = (
            "SELECT time_ms, value, id FROM sample_history WHERE "
            + where
            + " ORDER BY time_ms DESC, id DESC LIMIT ?"
        )
        arguments.append(int(limit))
        rows = connection.execute(sql, arguments).fetchall()
        rows.reverse()
        return [(row[0], row[1]) for row in rows]

    if session_id is not None:
        rows = query(session_id)
        if rows:
            return rows
        has_session_rows = connection.execute(
            "SELECT 1 FROM sample_history WHERE profile_id=? AND session_id=? AND variable=? LIMIT 1",
            (int(profile_id), session_id, path),
        ).fetchone()
        if has_session_rows or not allow_fallback:
            return []
    elif not allow_fallback:
        return []
    latest = connection.execute(
        "SELECT session_id FROM sample_history WHERE profile_id=? AND variable=? ORDER BY id DESC LIMIT 1",
        (int(profile_id), path),
    ).fetchone()
    if latest is None:
        return []
    return query(latest[0])


def _build_wide_table(series, max_rows=None, overflow_error=False):
    prepared = []
    used_names = set()
    for channel, path, rows in series:
        name = path
        if name in used_names:
            name = f"{path} (CH{int(channel) + 1})"
        used_names.add(name)
        mapping = {round(float(t), 6): float(value) for t, value in rows}
        prepared.append((name, mapping))
    timeline = sorted({stamp for _name, mapping in prepared for stamp in mapping})
    truncated = False
    if max_rows is not None and len(timeline) > max_rows:
        if overflow_error:
            raise ValueError(
                f"导出数据超过 {max_rows} 行上限，请使用 since_ms/until_ms 缩小范围"
            )
        timeline = timeline[-max_rows:]
        truncated = True
    header = ["time_ms", *[name for name, _mapping in prepared]]
    table = [
        [stamp, *[mapping.get(stamp, "") for _name, mapping in prepared]]
        for stamp in timeline
    ]
    return header, table, truncated


def _compute_samples(snapshot, since_ms, until_ms, limit):
    connection = None
    try:
        connection = _open_history_connection(snapshot.get("db_path"))
        series = []
        truncated = bool(snapshot.get("truncated"))
        fetch_limit = limit + 1
        for index, path in enumerate(snapshot.get("targets") or []):
            memory_rows = snapshot.get("memory", {}).get(path, [])
            try:
                db_rows = _fetch_history_rows(
                    connection,
                    snapshot.get("profile_id"),
                    path,
                    snapshot.get("session_id"),
                    since_ms,
                    until_ms,
                    fetch_limit,
                    allow_fallback=not memory_rows,
                )
            except sqlite3.Error as exc:
                raise RuntimeError(f"读取历史采样数据库失败：{exc}") from exc
            merged = {round(float(t), 6): float(v) for t, v in db_rows}
            for timestamp, value in memory_rows:
                merged[round(float(timestamp), 6)] = float(value)
            items = sorted(merged.items())
            if len(items) > limit:
                truncated = True
                items = items[-limit:]
            series.append((index, path, items))
        header, table, table_truncated = _build_wide_table(series, max_rows=limit)
        return {
            "columns": header,
            "rows": table,
            "count": len(table),
            "truncated": bool(truncated or table_truncated),
            "limit": int(limit),
        }
    finally:
        if connection is not None:
            connection.close()


def _run_export_csv(snapshot, target):
    connection = None
    try:
        connection = _open_history_connection(snapshot.get("db_path"))
        series = []
        since_ms = snapshot.get("since_ms")
        until_ms = snapshot.get("until_ms")
        fetch_limit = MAX_EXPORT_ROWS + 1
        for channel, path in snapshot.get("targets") or []:
            memory_rows = snapshot.get("memory", {}).get(path, [])
            try:
                db_rows = _fetch_history_rows(
                    connection,
                    snapshot.get("profile_id"),
                    path,
                    snapshot.get("session_id"),
                    since_ms,
                    until_ms,
                    fetch_limit,
                    allow_fallback=not memory_rows,
                )
            except sqlite3.Error as exc:
                raise RuntimeError(f"读取历史采样数据库失败：{exc}") from exc
            merged = {round(float(t), 6): float(v) for t, v in db_rows}
            for timestamp, value in memory_rows:
                merged[round(float(timestamp), 6)] = float(value)
            items = sorted(merged.items())
            if len(items) > MAX_EXPORT_ROWS:
                raise ValueError(
                    f"导出数据超过 {MAX_EXPORT_ROWS} 行上限，请使用 since_ms/until_ms 缩小范围"
                )
            series.append((channel, path, items))
        header, table, _truncated = _build_wide_table(
            series, max_rows=MAX_EXPORT_ROWS, overflow_error=True
        )
        if not table:
            raise RuntimeError("no sample data to export")
        if not target:
            target = os.path.join(
                tempfile.gettempdir(),
                f"mcu_studio_export_{time.strftime('%Y%m%d_%H%M%S')}.csv",
            )
        target = os.path.abspath(str(target))
        parent = os.path.dirname(target)
        if parent:
            os.makedirs(parent, exist_ok=True)
        fd, temporary = tempfile.mkstemp(
            prefix=".mcu-studio-export-", suffix=".csv.tmp", dir=parent or "."
        )
        try:
            with os.fdopen(fd, "w", newline="", encoding="utf-8-sig") as stream:
                writer = _csv.writer(stream)
                writer.writerow(header)
                writer.writerows(table)
            os.replace(temporary, target)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise
        return {"path": target, "columns": header, "rows": len(table)}
    finally:
        if connection is not None:
            connection.close()


def _begin_clear_history(window):
    if getattr(window, "_history_clear_in_progress", False):
        raise RuntimeError("历史采样数据正在清空中，请稍后重试")
    window._history_clear_in_progress = True
    try:
        clear_live = getattr(window, "clear_live_sample_cache", None)
        if callable(clear_live):
            clear_live()
        writer = getattr(window, "history_writer", None)
        if writer is not None:
            try:
                writer.stop(wait_ms=1500)
            except Exception:  # noqa: BLE001
                pass
        label = getattr(window, "lbl_status_text", None)
        if label is not None:
            try:
                label.setText("正在后台清空历史采样数据…")
            except Exception:  # noqa: BLE001
                pass
        database = getattr(window, "db", None)
        return {
            "db_path": getattr(database, "path", "") if database is not None else "",
            "profile_id": getattr(database, "active_profile_id", None) if database is not None else None,
        }
    except BaseException:
        window._history_clear_in_progress = False
        raise


def _clear_history_rows(db_path, profile_id, should_stop=None):
    if not db_path or profile_id is None or not os.path.isfile(db_path):
        return 0
    connection = sqlite3.connect(db_path, timeout=30.0)
    try:
        connection.execute("PRAGMA journal_mode=DELETE")
        removed = int(
            connection.execute(
                "SELECT COUNT(*) FROM sample_history WHERE profile_id=?",
                (int(profile_id),),
            ).fetchone()[0]
        )
        connection.execute(
            "DELETE FROM sample_history WHERE profile_id=?",
            (int(profile_id),),
        )
        connection.commit()
        if should_stop is None or not should_stop():
            try:
                connection.execute("VACUUM")
            except sqlite3.Error:
                pass
        return removed
    finally:
        connection.close()


def _finish_clear_history(window, removed, error):
    window._history_clear_in_progress = False
    if not getattr(window, "_closing_for_config", False):
        starter = getattr(window, "_start_history_writer", None)
        if callable(starter):
            try:
                starter()
            except Exception as exc:  # noqa: BLE001
                error = error or str(exc)
    label = getattr(window, "lbl_status_text", None)
    if label is not None:
        try:
            if error:
                label.setText("清空历史采样数据失败")
                label.setToolTip(str(error))
            else:
                label.setText(f"历史采样数据已清空（{int(removed):,} 条），数据库已压缩")
                label.setToolTip("已同时清空当前屏幕与内存中的采样数据")
        except Exception:  # noqa: BLE001
            pass
    return {"removed": int(removed), "error": error or ""}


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


def _cmd_elf_lookup(window, body):
    database = getattr(window, "elf_db", None)
    if database is None:
        return {"loaded": False, "error": "ELF/AXF not loaded"}
    result = {
        "loaded": True,
        "elf_path": getattr(window.config, "elf_path", ""),
        "variable_count": len(getattr(database, "types", {}) or {}),
        "function_count": len(getattr(database, "functions", []) or []),
        "line_entry_count": len(getattr(database, "line_entries", []) or []),
        "diagnostics": list(getattr(database, "diagnostics", []) or [])[:50],
    }
    address = body.get("address")
    if address is not None:
        address_int = _parse_address(address)
        function = None
        line = None
        if hasattr(database, "lookup_function"):
            function = database.lookup_function(address_int)
        if hasattr(database, "address_to_line"):
            line = database.address_to_line(address_int)
        result.update({
            "address": hex(address_int),
            "function": function,
            "line": line,
        })
    name = body.get("name") or body.get("function")
    if name:
        needle = str(name).casefold()
        matches = [
            item for item in (getattr(database, "functions", []) or [])
            if needle in str(item.get("name", "")).casefold()
        ]
        result["functions"] = matches[:50]
    return result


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


def _cmd_close(window):
    QTimer.singleShot(300, window.close)
    return {"closing": True}


def _api_documentation(bridge):
    return {
        "name": "MCU Live Watch Studio AI bridge",
        "protocol": PROTOCOL_VERSION,
        "version": __version__,
        "auth": "send X-MCU-Token header (or ?token=) from the discovery/registry file",
        "discovery_file": discovery_path(),
        "registry_dir": registry_dir(),
        "instance_env": "MCU_BRIDGE_INSTANCE=<pid or profile_id> selects a window when several are running",
        "client": "python mcp/cli.py <command>",
        "mcp": "Mcu_Studio.exe --mcp (stdio MCP server); python mcp/server.py in a source checkout",
        "permissions": (
            "unrestricted: same privileges as the GUI (read/write/flash/reset/close); "
            "MCP tool annotations only hint read-only vs destructive calls"
        ),
        "limits": {
            "sample_rows_default": MAX_SAMPLE_ROWS,
            "sample_rows_max": MAX_SAMPLE_LIMIT,
            "sample_variables_max": MAX_SAMPLE_VARIABLES,
            "export_rows_max": MAX_EXPORT_ROWS,
            "pending_gui_requests_max": MAX_PENDING_DISPATCH,
            "http_workers_max": MAX_HTTP_CONCURRENCY,
            "heavy_jobs_max": MAX_HEAVY_JOBS,
            "max_request_body_bytes": MAX_REQUEST_BODY,
        },
        "endpoints": {
            "GET /doc": "this document",
            "GET /status": "connection, sampling, channels, latest values",
            "GET /variables": "watch-list variables with address/type/channel",
            "GET /values?names=a,b": "latest value for variables (all if names omitted)",
            "GET /samples?names=a,b&since_ms=&until_ms=&limit=": (
                "timestamp-aligned sample table; latest rows capped (default 20000, max 100000), "
                "reports truncated/limit"
            ),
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
            "POST /elf/lookup": (
                "{address?} or {name?}: resolve function/line info and ELF diagnostics"
            ),
            "POST /flash": "{elf_path?} flash via current backend",
            "POST /reset": "{} reset and reconnect",
            "POST /export/csv": (
                "{all?, names?, since_ms?, until_ms?, path?} merged wide CSV "
                "(max 100000 rows; runs off the GUI thread)"
            ),
            "POST /history/clear": (
                "{} clear stored sample history of current profile and compact the database "
                "off the GUI thread"
            ),
            "POST /app/close": "{} close the application",
        },
    }


class _BridgeHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows SO_REUSEADDR allows binding a port another process already
    # listens on, which would silently send requests to the other server.
    # Disable it there so the port scan moves on to a free loopback port.
    allow_reuse_address = os.name != "nt"
    request_queue_size = 64
    max_workers = MAX_HTTP_CONCURRENCY

    def __init__(self, address, handler):
        super().__init__(address, handler)
        self.bridge = None
        self._worker_slots = threading.BoundedSemaphore(self.max_workers)

    def _reject_overloaded(self, request):
        try:
            body = json.dumps(
                {"ok": False, "error": "AI 接口并发请求过多，请稍后重试"},
                ensure_ascii=False,
            ).encode("utf-8")
            head = (
                "HTTP/1.1 503 Service Unavailable\r\n"
                "Content-Type: application/json; charset=utf-8\r\n"
                f"Content-Length: {len(body)}\r\n"
                "Connection: close\r\n\r\n"
            ).encode("ascii")
            request.sendall(head + body)
        except OSError:
            pass
        try:
            self.shutdown_request(request)
        except Exception:  # noqa: BLE001
            pass

    def process_request(self, request, client_address):
        if not self._worker_slots.acquire(blocking=False):
            self._reject_overloaded(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            try:
                self._worker_slots.release()
            except ValueError:
                pass
            try:
                self.shutdown_request(request)
            except Exception:  # noqa: BLE001
                pass
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            try:
                self._worker_slots.release()
            except ValueError:
                pass


class _BridgeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 20.0

    def log_message(self, format, *args):  # noqa: A002
        return

    def _send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass
        self.close_connection = True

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
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                self._send_json(400, {"ok": False, "error": "invalid Content-Length"})
                return
            if length < 0 or length > MAX_REQUEST_BODY:
                self._send_json(413, {"ok": False, "error": "request body too large"})
                return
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
        self.registry_path = registry_entry_path(os.getpid())
        self.started_at = int(time.time())
        self._pending_lock = threading.Lock()
        self._pending = {}
        self._dispatch_slots = threading.BoundedSemaphore(MAX_PENDING_DISPATCH)
        self._heavy_slots = threading.BoundedSemaphore(MAX_HEAVY_JOBS)
        self._stopped = False

    def start(self):
        self._stopped = False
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
        profile_id = None
        try:
            profile_id = getattr(self.window.db, "active_profile_id", None)
        except Exception:  # noqa: BLE001
            pass
        payload = {
            "url": self.url,
            "port": self.port,
            "token": self.token,
            "pid": os.getpid(),
            "version": __version__,
            "protocol": PROTOCOL_VERSION,
            "profile_id": profile_id,
            "started_at": self.started_at,
            "discovery_file": self.discovery_path,
            "registry_file": self.registry_path,
            "client": "python mcp/cli.py <command>",
            "mcp": "Mcu_Studio.exe --mcp",
        }
        try:
            atomic_write_text(self.registry_path, json.dumps(payload, ensure_ascii=False, indent=2))
        except OSError:
            pass
        try:
            atomic_write_text(self.discovery_path, json.dumps(payload, ensure_ascii=False, indent=2))
        except OSError:
            pass

    def _remove_registry_entry(self):
        try:
            if os.path.isfile(self.registry_path):
                with open(self.registry_path, encoding="utf-8") as handle:
                    info = json.load(handle)
                if int(info.get("pid", -1)) == os.getpid():
                    os.remove(self.registry_path)
        except Exception:  # noqa: BLE001
            pass

    def stop(self):
        self._stopped = True
        self._cancel_pending_dispatch("AI 接口正在停止")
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
        self._remove_registry_entry()

    def _dispatch_cleanup(self, payload):
        with self._pending_lock:
            self._pending.pop(id(payload), None)
        try:
            self._dispatch_slots.release()
        except ValueError:
            pass

    def _cancel_pending_dispatch(self, message: str):
        with self._pending_lock:
            pending = list(self._pending.values())
        for job in pending:
            lock = job.get("lock")
            if lock is None:
                continue
            with lock:
                if not job.get("started"):
                    job["cancelled"] = True
                    if not job.get("error"):
                        job["error"] = message
                    job["event"].set()

    def dispatch(self, func, timeout=10.0):
        if self._stopped:
            raise RuntimeError("AI 接口正在停止，无法处理新请求")
        if not self._dispatch_slots.acquire(blocking=False):
            raise RuntimeError("AI 请求积压过多，请稍后重试")
        job = {
            "func": func,
            "event": threading.Event(),
            "result": None,
            "error": None,
            "cancelled": False,
            "started": False,
            "lock": threading.Lock(),
            "cleanup": self._dispatch_cleanup,
        }
        with self._pending_lock:
            if self._stopped:
                try:
                    self._dispatch_slots.release()
                except ValueError:
                    pass
                raise RuntimeError("AI 接口正在停止，无法处理新请求")
            self._pending[id(job)] = job
        try:
            self.dispatcher.invoke.emit(job)
        except Exception:
            self._dispatch_cleanup(job)
            raise
        if not job["event"].wait(timeout):
            with job["lock"]:
                if not job["started"]:
                    job["cancelled"] = True
                    job["error"] = "GUI thread did not process the request in time"
                    job["event"].set()
            raise TimeoutError("GUI thread did not process the request in time")
        if job["error"]:
            raise RuntimeError(job["error"])
        return job["result"]

    def run_off_gui(self, func):
        if self._stopped:
            raise RuntimeError("AI 接口正在停止")
        try:
            acquired = self._heavy_slots.acquire(timeout=2.0)
        except Exception:  # noqa: BLE001
            acquired = False
        if not acquired:
            raise RuntimeError("后台数据任务过多，请稍后重试")
        try:
            return func()
        finally:
            try:
                self._heavy_slots.release()
            except ValueError:
                pass

    def _clear_history_request(self):
        window = self.window
        snapshot = self.dispatch(lambda: _begin_clear_history(window), timeout=10.0)
        error = ""
        removed = 0
        try:
            removed = self.run_off_gui(
                lambda: _clear_history_rows(
                    snapshot.get("db_path"),
                    snapshot.get("profile_id"),
                    should_stop=lambda: self._stopped,
                )
            )
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {exc}"
        if not self._stopped:
            finish_error = ""
            for _attempt in range(2):
                try:
                    self.dispatch(
                        lambda: _finish_clear_history(window, removed, error),
                        timeout=10.0,
                    )
                    finish_error = ""
                    break
                except Exception as exc:  # noqa: BLE001
                    finish_error = f"{type(exc).__name__}: {exc}"
                    if self._stopped:
                        break
            if finish_error and not error:
                error = finish_error
        if error:
            raise RuntimeError(error)
        return {"removed": int(removed)}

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
            since_value = _coerce_time_parameter(q("since_ms"), "since_ms")
            until_value = _coerce_time_parameter(q("until_ms"), "until_ms")
            limit = _clamp_sample_limit(q("limit"))
            snapshot = self.dispatch(
                lambda: _snapshot_samples(window, names, since_value, until_value, limit),
                timeout=10.0,
            )
            return self.run_off_gui(
                lambda: _compute_samples(snapshot, since_value, until_value, limit)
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
        if method == "POST" and path == "/elf/lookup":
            return self.dispatch(lambda: _cmd_elf_lookup(window, body))
        if method == "POST" and path == "/flash":
            return self.dispatch(lambda: _cmd_flash(window, body))
        if method == "POST" and path == "/reset":
            return self.dispatch(lambda: _cmd_reset(window), timeout=15.0)
        if method == "POST" and path == "/export/csv":
            names = _split_names(body.get("names"))
            export_all = bool(body.get("all", not names))
            since_value = _coerce_time_parameter(body.get("since_ms"), "since_ms")
            until_value = _coerce_time_parameter(body.get("until_ms"), "until_ms")
            snapshot = self.dispatch(
                lambda: _snapshot_export(window, names, export_all, since_value, until_value),
                timeout=10.0,
            )
            return self.run_off_gui(lambda: _run_export_csv(snapshot, body.get("path")))
        if method == "POST" and path == "/history/clear":
            return self._clear_history_request()
        if method == "POST" and path == "/app/close":
            return self.dispatch(lambda: _cmd_close(window))
        raise ValueError(f"unknown endpoint: {method} {path}")
