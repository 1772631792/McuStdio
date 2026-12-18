"""Zero-dependency stdio MCP server for MCU Live Watch Studio.

Launched by `python mcp/server.py` during development or by
`Mcu_Studio.exe --mcp` in packaged builds. Every tools/call resolves the
currently running desktop window from the bridge registry/discovery file, so
client configuration never contains a port or token and survives restarts.
"""

from __future__ import annotations

import io
import json
import os
import sys
import threading
import time

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from mcp import app_version, bridge_client, tools
else:
    from . import app_version, bridge_client, tools

SERVER_NAME = "mcu-studio"
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
DEFAULT_MAX_CONCURRENT_CALLS = 8


def _max_concurrent_calls() -> int:
    raw = os.environ.get("MCU_MCP_MAX_CONCURRENCY")
    try:
        value = int(raw) if raw else DEFAULT_MAX_CONCURRENT_CALLS
    except (TypeError, ValueError):
        value = DEFAULT_MAX_CONCURRENT_CALLS
    return max(1, min(value, 64))
INSTRUCTIONS = (
    "这个服务器把工具调用转发到正在运行的 MCU Studio 本机 AI 接口。"
    "调用前请确认 MCU Studio 已启动、登录页勾选“开启 AI 接入”并进入工作站。"
    "读取类工具可直接调用；写变量、写内存、烧录、复位、清空历史和关闭程序会影响硬件或数据，请谨慎使用。"
)


def _id_key(value) -> str:
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError):
        return repr(value)


def _tool_result(payload: dict) -> dict:
    if not isinstance(payload, dict):
        payload = {"ok": False, "error": str(payload)}
    if payload.get("ok"):
        data = payload.get("data")
        text = json.dumps(data, ensure_ascii=False, indent=2)
        result = {
            "content": [{"type": "text", "text": text}],
            "isError": False,
        }
        structured = data if isinstance(data, dict) else {"result": data}
        result["structuredContent"] = structured
        return result
    error_body = {"ok": False}
    if payload.get("code"):
        error_body["code"] = payload["code"]
    error_body["error"] = payload.get("error") or "unknown error"
    if payload.get("details"):
        error_body["details"] = payload["details"]
    next_step = payload.get("nextStep")
    if not next_step and payload.get("code"):
        next_step = bridge_client._next_step(str(payload["code"]))
    if next_step:
        error_body["nextStep"] = next_step
    return {
        "content": [{"type": "text", "text": json.dumps(error_body, ensure_ascii=False, indent=2)}],
        "isError": True,
        "structuredContent": error_body,
    }


class McpServer:
    """Line-delimited JSON-RPC server over text streams."""

    def __init__(self, stdin, stdout):
        self.stdin = stdin
        self.stdout = stdout
        self._write_lock = threading.Lock()
        self._active_lock = threading.Lock()
        self._active: dict[str, threading.Event] = {}
        self._call_slots = threading.BoundedSemaphore(_max_concurrent_calls())

    def _send(self, payload: dict) -> None:
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with self._write_lock:
            self.stdout.write(line)
            self.stdout.flush()

    def _send_error(self, message_id, code: int, message: str) -> None:
        self._send(
            {
                "jsonrpc": "2.0",
                "id": message_id,
                "error": {"code": code, "message": message},
            }
        )

    def _handle_cancel(self, params) -> None:
        if not isinstance(params, dict):
            return
        key = _id_key(params.get("requestId"))
        with self._active_lock:
            event = self._active.get(key)
        if event is not None:
            event.set()

    def _run_tool_call(self, message_id, key: str, params: dict, cancel: threading.Event) -> None:
        name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        meta = params.get("_meta") or {}
        progress_token = meta.get("progressToken") if isinstance(meta, dict) else None
        try:
            if not isinstance(arguments, dict):
                self._send_error(message_id, -32602, "tools/call arguments must be an object")
                return
            if name not in tools.TOOL_MAP:
                payload = {
                    "ok": False,
                    "code": "UNKNOWN_TOOL",
                    "error": f"unknown tool: {name}",
                }
            else:
                method, path = tools.TOOL_MAP[name]
                progress_cb = None
                if progress_token is not None:
                    def progress_cb(elapsed: float, tool_name=name, token=progress_token):
                        self._send(
                            {
                                "jsonrpc": "2.0",
                                "method": "notifications/progress",
                                "params": {
                                    "progressToken": token,
                                    "progress": max(1, int(elapsed)),
                                    "message": f"MCU Studio 正在处理 {tool_name}（已等待 {int(elapsed)} 秒）",
                                },
                            }
                        )

                try:
                    params_payload = tools.build_tool_params(name, arguments)
                    payload = bridge_client.call_bridge(
                        method,
                        path,
                        params_payload,
                        progress_cb=progress_cb,
                        cancel_event=cancel,
                    )
                except bridge_client.BridgeError as exc:
                    payload = exc.to_dict()
                except Exception as exc:  # noqa: BLE001 - surfaced as isError result
                    payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            if cancel.is_set():
                return
            self._send(
                {
                    "jsonrpc": "2.0",
                    "id": message_id,
                    "result": _tool_result(payload),
                }
            )
        except Exception as exc:  # noqa: BLE001 - keep server alive
            if not cancel.is_set():
                self._send_error(message_id, -32603, str(exc))
        finally:
            with self._active_lock:
                self._active.pop(key, None)
            try:
                self._call_slots.release()
            except ValueError:
                pass

    def _handle_request(self, message_id, method: str, params: dict) -> None:
        if method == "initialize":
            result = {
                "protocolVersion": params.get("protocolVersion") or DEFAULT_PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": app_version()},
                "instructions": INSTRUCTIONS,
            }
            self._send({"jsonrpc": "2.0", "id": message_id, "result": result})
        elif method == "tools/list":
            self._send({"jsonrpc": "2.0", "id": message_id, "result": {"tools": tools.TOOLS}})
        elif method == "tools/call":
            if not isinstance(params, dict):
                self._send_error(message_id, -32602, "tools/call params must be an object")
                return
            if not self._call_slots.acquire(blocking=False):
                self._send(
                    {
                        "jsonrpc": "2.0",
                        "id": message_id,
                        "result": _tool_result(
                            {
                                "ok": False,
                                "code": "SERVER_BUSY",
                                "error": "并发工具调用过多，请稍后重试或减少并行请求。",
                                "nextStep": "等待当前工具调用完成后再重试；连续采集请使用采样控制与导出接口。",
                            }
                        ),
                    }
                )
                return
            key = _id_key(message_id)
            cancel = threading.Event()
            with self._active_lock:
                self._active[key] = cancel
            thread = threading.Thread(
                target=self._run_tool_call,
                args=(message_id, key, params, cancel),
                name="mcp-tool-call",
                daemon=True,
            )
            try:
                thread.start()
            except Exception as exc:  # noqa: BLE001
                with self._active_lock:
                    self._active.pop(key, None)
                try:
                    self._call_slots.release()
                except ValueError:
                    pass
                self._send_error(message_id, -32603, f"failed to start tool thread: {exc}")
        elif method == "ping":
            self._send({"jsonrpc": "2.0", "id": message_id, "result": {}})
        else:
            self._send_error(message_id, -32601, f"method not found: {method}")

    def handle_message(self, message) -> None:
        if not isinstance(message, dict):
            self._send_error(None, -32600, "invalid request")
            return
        method = message.get("method")
        message_id = message.get("id")
        params = message.get("params") or {}
        if message_id is None:
            if method == "notifications/cancelled":
                self._handle_cancel(params)
            return
        if not isinstance(method, str):
            self._send_error(message_id, -32600, "invalid request: missing method")
            return
        self._handle_request(message_id, method, params if isinstance(params, dict) else {})

    def serve(self) -> int:
        for raw in self.stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except Exception as exc:  # noqa: BLE001
                self._send_error(None, -32700, f"parse error: {exc}")
                continue
            try:
                self.handle_message(message)
            except Exception as exc:  # noqa: BLE001 - keep the stdio loop alive
                print(f"mcp server internal error: {exc}", file=sys.stderr)
        return 0


def _configured_streams():
    for stream in (sys.stdin, sys.stdout):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                pass
    stdin, stdout = sys.stdin, sys.stdout
    if stdin is None:
        stdin = io.TextIOWrapper(os.fdopen(0, "rb", closefd=False), encoding="utf-8", errors="replace")
    if stdout is None:
        stdout = io.TextIOWrapper(
            os.fdopen(1, "wb", closefd=False),
            encoding="utf-8",
            errors="replace",
            line_buffering=True,
        )
    return stdin, stdout


def main() -> int:
    stdin, stdout = _configured_streams()
    return McpServer(stdin, stdout).serve()


if __name__ == "__main__":
    raise SystemExit(main())
