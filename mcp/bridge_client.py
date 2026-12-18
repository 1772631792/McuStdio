"""Locate the running MCU Studio AI bridge and call its loopback HTTP API.

The desktop app registers each running window in a per-user registry directory
(one small JSON file per process) and keeps writing the legacy discovery file in
%TEMP% for backwards compatibility. Clients never store ports or tokens in
their configuration; every call resolves the currently running instance here.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import tempfile
import threading
import time
import urllib.parse

DISCOVERY_NAME = "mcu_studio_bridge.json"
DISCOVERY_ENV = "MCU_BRIDGE_DISCOVERY"
REGISTRY_ENV = "MCU_BRIDGE_REGISTRY"
INSTANCE_ENV = "MCU_BRIDGE_INSTANCE"
REGISTRY_DIR_NAME = "McuStudio"
REGISTRY_SUBDIR = "agent-bridges"

DEFAULT_TIMEOUT = 120.0
PROGRESS_INTERVAL = 5.0

_WIN_KERNEL32 = None


class BridgeError(Exception):
    """Structured failure returned to MCP clients and the CLI."""

    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict:
        payload = {"ok": False, "code": self.code, "error": self.message}
        if self.details:
            payload["details"] = self.details
        next_step = _next_step(self.code)
        if next_step:
            payload["nextStep"] = next_step
        return payload


def _next_step(code: str) -> str:
    return {
        "BRIDGE_UNAVAILABLE": "启动 MCU Studio，在登录页勾选“开启 AI 接入”并进入工作站后重试。",
        "BRIDGE_AMBIGUOUS": "检测到多个窗口：设置环境变量 MCU_BRIDGE_INSTANCE=<pid 或配置档 ID> 后重试。",
        "BRIDGE_INSTANCE_NOT_FOUND": "从 details.instances 中选择 pid 或配置档 ID，设置 MCU_BRIDGE_INSTANCE 后重试。",
        "BRIDGE_UNREACHABLE": "确认 MCU Studio 仍在运行并已进入工作站；如果刚重启过，直接重试即可。",
        "BRIDGE_BAD_RESPONSE": "确认连接的实例是本软件的 AI 接口；必要时重启 MCU Studio 后重试。",
        "CANCELLED": "请求已取消；如果调用了写值/烧录等操作，请先查询状态确认。",
    }.get(code, "")


def legacy_discovery_path() -> str:
    return os.environ.get(DISCOVERY_ENV) or os.path.join(tempfile.gettempdir(), DISCOVERY_NAME)


def registry_dir() -> str:
    override = os.environ.get(REGISTRY_ENV)
    if override:
        return override
    if os.name == "nt":
        base = (
            os.environ.get("LOCALAPPDATA")
            or os.environ.get("APPDATA")
            or os.path.expanduser("~")
        )
    else:
        base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return os.path.join(base, REGISTRY_DIR_NAME, REGISTRY_SUBDIR)


def registry_entry_path(pid: int | None = None) -> str:
    return os.path.join(registry_dir(), f"{int(pid if pid is not None else os.getpid())}.json")


def atomic_write_text(path: str, text: str, mode: int | None = None) -> None:
    """Write UTF-8 text atomically, keeping the existing file mode when present."""
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".mcu-studio-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        if mode is None:
            try:
                mode = (os.stat(path).st_mode & 0o777) if os.path.exists(path) else 0o600
            except OSError:
                mode = 0o600
        try:
            os.chmod(temporary, mode)
        except OSError:
            pass
        os.replace(temporary, path)
        try:
            os.chmod(path, mode)
        except OSError:
            pass
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _win_kernel32():
    global _WIN_KERNEL32
    if _WIN_KERNEL32 is None:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        _WIN_KERNEL32 = kernel32
    return _WIN_KERNEL32


def _pid_alive(pid) -> bool:
    """Return False only when the process is known to be gone."""
    try:
        pid_value = int(pid)
    except (TypeError, ValueError):
        return True
    if pid_value <= 0:
        return True
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = _win_kernel32()
            handle = kernel32.OpenProcess(0x1000, False, pid_value)
            if not handle:
                return ctypes.get_last_error() == 5  # access denied still means it exists
            try:
                code = wintypes.DWORD()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return False
                return code.value == 259  # STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:  # noqa: BLE001 - never hide a live bridge on platform quirks
            return True
    try:
        os.kill(pid_value, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True


def _read_entry(path: str, source: str) -> dict | None:
    try:
        with open(path, encoding="utf-8-sig") as handle:
            info = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(info, dict):
        return None
    url = info.get("url")
    token = info.get("token")
    if not isinstance(url, str) or not url or not isinstance(token, str) or not token:
        return None
    entry = dict(info)
    entry["source"] = source
    entry["path"] = path
    raw_pid = info.get("pid")
    try:
        entry["pid"] = int(raw_pid) if raw_pid is not None else None
    except (TypeError, ValueError):
        entry["pid"] = None
    return entry


def describe_instance(entry: dict) -> dict:
    """Public instance description without the access token."""
    return {
        "pid": entry.get("pid"),
        "url": entry.get("url"),
        "version": entry.get("version"),
        "protocol": entry.get("protocol"),
        "profile_id": entry.get("profile_id"),
        "started_at": entry.get("started_at"),
        "source": entry.get("source"),
    }


def list_instances() -> list[dict]:
    """Read live bridge entries from the registry and legacy discovery file."""
    entries: list[dict] = []
    seen: set[tuple] = set()
    override = os.environ.get(DISCOVERY_ENV)
    candidates: list[tuple[str, str]] = []
    if override:
        candidates.append((override, "discovery"))
    else:
        directory = registry_dir()
        try:
            names = sorted(os.listdir(directory))
        except OSError:
            names = []
        for name in names:
            if name.lower().endswith(".json"):
                candidates.append((os.path.join(directory, name), "registry"))
        candidates.append((legacy_discovery_path(), "discovery"))
    for path, source in candidates:
        if not os.path.isfile(path):
            continue
        entry = _read_entry(path, source)
        if entry is None:
            continue
        pid = entry.get("pid")
        if pid is not None and not _pid_alive(pid):
            if source == "registry":
                try:
                    os.remove(path)
                except OSError:
                    pass
            continue
        key = (pid, entry.get("port"), entry.get("token"))
        if key in seen:
            continue
        seen.add(key)
        entries.append(entry)
    entries.sort(key=lambda item: (item.get("started_at") or 0, item.get("pid") or 0))
    return entries


def select_instance(explicit: str | None = None) -> dict:
    """Pick the single live bridge instance, or require an explicit selector."""
    entries = list_instances()
    if not entries:
        raise BridgeError(
            "BRIDGE_UNAVAILABLE",
            "未检测到运行中的 MCU Studio AI 接口。请启动 MCU Studio，在登录页勾选“开启 AI 接入”并进入工作站。",
            {"registry_dir": registry_dir(), "discovery_file": legacy_discovery_path()},
        )
    selector = explicit if explicit is not None else os.environ.get(INSTANCE_ENV)
    if selector not in (None, ""):
        text = str(selector).strip()
        matches = [
            entry
            for entry in entries
            if str(entry.get("pid")) == text
            or str(entry.get("profile_id")) == text
            or str(entry.get("port")) == text
            or str(entry.get("url")).rstrip("/") == text
        ]
        if not matches:
            raise BridgeError(
                "BRIDGE_INSTANCE_NOT_FOUND",
                f"未找到指定的 MCU Studio 实例：{text}",
                {"instances": [describe_instance(entry) for entry in entries]},
            )
        if len(matches) > 1:
            raise BridgeError(
                "BRIDGE_AMBIGUOUS",
                "多个运行中的 MCU Studio 窗口匹配该选择，请使用具体 pid 指定实例。",
                {"instances": [describe_instance(entry) for entry in matches], "selector": text},
            )
        return matches[0]
    if len(entries) > 1:
        raise BridgeError(
            "BRIDGE_AMBIGUOUS",
            "检测到多个运行中的 MCU Studio 窗口；请设置 MCU_BRIDGE_INSTANCE=<pid 或配置档 ID> 指定要操作的实例。",
            {"instances": [describe_instance(entry) for entry in entries]},
        )
    return entries[0]


class _CallContext:
    """Shared between caller and HTTP worker so cancellation closes the socket."""

    def __init__(self, cancel_event: threading.Event | None):
        self.cancel_event = cancel_event
        self._lock = threading.Lock()
        self._conn = None
        self._aborted = False

    def cancelled(self) -> bool:
        return self._aborted or bool(self.cancel_event and self.cancel_event.is_set())

    def attach(self, conn) -> None:
        with self._lock:
            if self.cancelled():
                self._aborted = True
                raise BridgeError("CANCELLED", "请求已取消。")
            self._conn = conn

    def detach(self, conn) -> None:
        with self._lock:
            if self._conn is conn:
                self._conn = None

    def abort(self) -> None:
        with self._lock:
            self._aborted = True
            conn = self._conn
        if conn is not None:
            sock = getattr(conn, "sock", None)
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


def _build_request_parts(entry: dict, method: str, path: str, params):
    base = urllib.parse.urlsplit(entry["url"])
    host = base.hostname or "127.0.0.1"
    port = base.port or (443 if base.scheme == "https" else 80)
    target = base.path.rstrip("/") + path
    headers = {
        "X-MCU-Token": entry["token"],
        "X-MCU-Channel": "mcp",
        "Accept": "application/json",
        "Connection": "close",
    }
    body = None
    if params is not None:
        if method == "GET":
            query = urllib.parse.urlencode(
                {key: value for key, value in params.items() if value is not None}
            )
            if query:
                target += ("&" if "?" in target else "?") + query
        else:
            body = json.dumps(params, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
    return base.scheme or "http", host, port, target, body, headers


def _perform(
    entry: dict,
    method: str,
    path: str,
    params,
    timeout: float,
    context: _CallContext | None = None,
) -> dict:
    scheme, host, port, target, body, headers = _build_request_parts(entry, method, path, params)
    connection_class = (
        http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    )
    conn = connection_class(host, port, timeout=max(0.1, float(timeout)))
    try:
        conn.connect()
    except (OSError, http.client.HTTPException, TimeoutError) as exc:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
        reason = getattr(exc, "reason", None) or exc
        raise BridgeError(
            "BRIDGE_UNREACHABLE",
            f"无法连接 MCU Studio AI 接口：{reason}",
            {
                "url": entry.get("url"),
                "pid": entry.get("pid"),
                "source": entry.get("source"),
            },
        ) from exc
    if context is not None:
        try:
            context.attach(conn)
        except BaseException:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            raise
    try:
        conn.request(method, target, body=body, headers=headers)
        response = conn.getresponse()
        status = int(response.status)
        raw = response.read()
    except BridgeError:
        raise
    except (OSError, http.client.HTTPException, TimeoutError) as exc:
        if context is not None and context.cancelled():
            raise BridgeError("CANCELLED", "请求已取消。") from exc
        reason = getattr(exc, "reason", None) or exc
        raise BridgeError(
            "BRIDGE_UNREACHABLE",
            f"无法连接 MCU Studio AI 接口：{reason}",
            {
                "url": entry.get("url"),
                "pid": entry.get("pid"),
                "source": entry.get("source"),
            },
        ) from exc
    finally:
        if context is not None:
            context.detach(conn)
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    if not raw:
        payload = {"ok": False, "error": f"HTTP {status}"}
    else:
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            if status >= 400:
                payload = {"ok": False, "error": f"HTTP {status}"}
            else:
                raise BridgeError(
                    "BRIDGE_BAD_RESPONSE", f"AI 接口返回了无法解析的数据：{exc}"
                ) from exc
    if not isinstance(payload, dict):
        if status >= 400:
            payload = {"ok": False, "error": f"HTTP {status}"}
        else:
            raise BridgeError("BRIDGE_BAD_RESPONSE", "AI 接口返回了非对象 JSON。")
    if status >= 400 and payload.get("ok") is not False:
        payload = {"ok": False, "error": payload.get("error") or f"HTTP {status}"}
    return payload


def call_bridge(
    method: str,
    path: str,
    params=None,
    timeout: float = DEFAULT_TIMEOUT,
    progress_cb=None,
    cancel_event: threading.Event | None = None,
    instance: str | None = None,
    entry: dict | None = None,
) -> dict:
    """Call a bridge endpoint; supports progress ticks and cooperative cancel."""
    resolved = entry or select_instance(instance)
    if progress_cb is None and cancel_event is None:
        return _perform(resolved, method, path, params, timeout)

    context = _CallContext(cancel_event)
    result: dict = {}
    done = threading.Event()

    def worker():
        try:
            result["payload"] = _perform(resolved, method, path, params, timeout, context=context)
        except BaseException as exc:  # noqa: BLE001 - re-raised in caller thread
            result["error"] = exc
        finally:
            done.set()

    thread = threading.Thread(target=worker, name="mcp-bridge-call", daemon=True)
    started = time.monotonic()
    next_tick = PROGRESS_INTERVAL
    thread.start()
    while True:
        if cancel_event is not None and cancel_event.is_set():
            context.abort()
            raise BridgeError("CANCELLED", "请求已取消。")
        remaining = max(0.0, next_tick - (time.monotonic() - started))
        if done.wait(min(0.1, remaining)):
            break
        elapsed = time.monotonic() - started
        if elapsed >= next_tick:
            if progress_cb is not None:
                try:
                    progress_cb(elapsed)
                except Exception:  # noqa: BLE001 - progress must never fail a call
                    pass
            next_tick += PROGRESS_INTERVAL
    if result.get("error") is not None:
        raise result["error"]
    return result["payload"]
