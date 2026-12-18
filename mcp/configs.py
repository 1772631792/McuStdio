"""One-click MCP client configuration and connectivity checks.

Design goals (borrowed from EmberProbe where it fits a desktop app):
- Only user-level client configuration files are touched; project files never are.
- Merging keeps every other MCP server and setting; removal only deletes the
  mcu-studio entry. Previews are verified against the file before writing and
  writes use an atomic replace.
- Client config never stores ports or tokens; the stable launcher command is
  `Mcu_Studio.exe --mcp` when packaged, or `python <repo>/mcp/server.py` in a
  source checkout.
- Unsupported/corrupt configs fall back to a copyable snippet instead of
  rewriting the file.
"""

from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import sys
import threading
import time

from . import app_version
from .bridge_client import atomic_write_text

APP_ID = "mcu-studio"
_UNSET = object()


class ConfigError(Exception):
    """Raised when a client config cannot be safely read, merged or written."""


def default_launcher() -> tuple[str, list[str]]:
    """Stable command clients can use to start the MCP server."""
    if getattr(sys, "frozen", False):
        return str(sys.executable), ["--mcp"]
    executable = str(sys.executable)
    if os.name == "nt" and os.path.basename(executable).lower() == "pythonw.exe":
        candidate = os.path.join(os.path.dirname(executable), "python.exe")
        if os.path.isfile(candidate):
            executable = candidate
    server = os.path.join(os.path.dirname(os.path.abspath(__file__)), "server.py")
    return executable, [server]


def resolve_launcher(launcher=None) -> tuple[str, list[str]]:
    if launcher is None:
        return default_launcher()
    if isinstance(launcher, dict):
        return str(launcher["command"]), [str(item) for item in (launcher.get("args") or [])]
    command, args = launcher
    return str(command), [str(item) for item in (args or [])]


def _home(env: dict) -> str:
    return env.get("USERPROFILE") or env.get("HOME") or os.path.expanduser("~")


def _appdata(env: dict) -> str:
    return env.get("APPDATA") or os.path.join(_home(env), "AppData", "Roaming")


def _workbuddy_path(env: dict) -> str:
    base = env.get("WORKBUDDY_CONFIG_DIR") or os.path.join(_home(env), ".workbuddy")
    preferred = os.path.join(base, ".mcp.json")
    if os.path.isfile(preferred):
        return preferred
    return os.path.join(base, "mcp.json")


_CLIENT_SPECS = (
    {
        "id": "codebuddy",
        "label": "CodeBuddy",
        "format": "json",
        "root_key": "mcpServers",
        "entry_type": True,
        "path": lambda env: os.path.join(_home(env), ".codebuddy", "mcp.json"),
    },
    {
        "id": "cursor",
        "label": "Cursor",
        "format": "json",
        "root_key": "mcpServers",
        "entry_type": False,
        "path": lambda env: os.path.join(_home(env), ".cursor", "mcp.json"),
    },
    {
        "id": "claude-desktop",
        "label": "Claude Desktop",
        "format": "json",
        "root_key": "mcpServers",
        "entry_type": False,
        "path": lambda env: os.path.join(_appdata(env), "Claude", "claude_desktop_config.json"),
    },
    {
        "id": "claude-code",
        "label": "Claude Code",
        "format": "json",
        "root_key": "mcpServers",
        "entry_type": False,
        "path": lambda env: os.path.join(_home(env), ".claude.json"),
    },
    {
        "id": "vscode",
        "label": "VS Code (Copilot)",
        "format": "json",
        "root_key": "servers",
        "entry_type": True,
        "path": lambda env: os.path.join(_appdata(env), "Code", "User", "mcp.json"),
    },
    {
        "id": "codex",
        "label": "Codex",
        "format": "toml",
        "path": lambda env: os.path.join(_home(env), ".codex", "config.toml"),
    },
    {
        "id": "workbuddy",
        "label": "WorkBuddy",
        "format": "json",
        "root_key": "mcpServers",
        "entry_type": False,
        "path": _workbuddy_path,
    },
)


def client_definitions(env=None) -> list[dict]:
    environment = os.environ if env is None else env
    definitions = []
    for spec in _CLIENT_SPECS:
        definition = {
            "id": spec["id"],
            "label": spec["label"],
            "format": spec["format"],
            "root_key": spec.get("root_key"),
            "entry_type": bool(spec.get("entry_type")),
            "path": spec["path"](environment),
        }
        definitions.append(definition)
    return definitions


def _require_client(client_id: str, env=None) -> dict:
    for client in client_definitions(env):
        if client["id"] == client_id:
            return client
    known = ", ".join(client["id"] for client in client_definitions(env))
    raise ConfigError(f"未知的客户端：{client_id}（可用：{known}）")


def _entry_dict(client: dict, command: str, args: list[str]) -> dict:
    entry = {"command": command, "args": list(args)}
    if client.get("entry_type"):
        entry = {"type": "stdio", **entry}
    return entry


def generic_snippet(launcher=None) -> str:
    command, args = resolve_launcher(launcher)
    payload = {"mcpServers": {APP_ID: {"command": command, "args": args}}}
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def config_snippet(client_id: str, launcher=None, env=None) -> str:
    client = _require_client(client_id, env)
    command, args = resolve_launcher(launcher)
    if client["format"] == "toml":
        return _toml_section(command, args)
    entry = _entry_dict(client, command, args)
    payload = {client["root_key"]: {APP_ID: entry}}
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


# ---------------------------------------------------------------------------
# Text helpers


def _read_text(path: str):
    """Return (text or None, exists, newline style); raises ConfigError on I/O or encoding issues."""
    if not os.path.isfile(path):
        return None, False, "\n"
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except OSError as exc:
        raise ConfigError(f"无法读取配置文件：{exc}") from exc
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ConfigError("配置文件不是 UTF-8 编码，无法自动合并。") from exc
    newline = "\r\n" if "\r\n" in text else "\n"
    return text, True, newline


def _with_newlines(text: str, newline: str) -> str:
    normalized = text.replace("\r\n", "\n")
    if newline == "\n":
        return normalized
    return normalized.replace("\n", newline)


# ---------------------------------------------------------------------------
# Surgical JSON object member editing (keeps all other top-level content intact)


def _skip_ws(text: str, index: int) -> int:
    while index < len(text) and text[index] in " \t\r\n":
        index += 1
    return index


def _scan_string(text: str, index: int) -> int:
    i = index + 1
    length = len(text)
    while i < length:
        char = text[i]
        if char == "\\":
            i += 2
            continue
        if char == '"':
            return i + 1
        i += 1
    raise ConfigError("JSON 字符串未闭合")


def _rstrip_ws_index(text: str, start: int, end: int) -> int:
    while end > start and text[end - 1] in " \t\r\n":
        end -= 1
    return end


def _scan_top_level_object(text: str) -> dict:
    length = len(text)
    index = _skip_ws(text, 0)
    if index >= length or text[index] != "{":
        raise ConfigError("配置文件顶层不是 JSON 对象")
    open_index = index
    index += 1
    members = []
    close_index = None
    while True:
        index = _skip_ws(text, index)
        if index >= length:
            raise ConfigError("JSON 对象未闭合")
        if text[index] == "}":
            close_index = index
            break
        if text[index] != '"':
            raise ConfigError("无法解析顶层 JSON 成员")
        key_start = index
        key_end = _scan_string(text, index)
        try:
            key = json.loads(text[key_start:key_end])
        except ValueError as exc:
            raise ConfigError(f"JSON 键解析失败：{exc}") from exc
        index = _skip_ws(text, key_end)
        if index >= length or text[index] != ":":
            raise ConfigError("JSON 键后缺少冒号")
        value_start = _skip_ws(text, index + 1)
        cursor = value_start
        nested = 0
        value_end = None
        while cursor < length:
            char = text[cursor]
            if char == '"':
                cursor = _scan_string(text, cursor)
                continue
            if char in "{[":
                nested += 1
                cursor += 1
                continue
            if char in "}]":
                if nested > 0:
                    nested -= 1
                    cursor += 1
                    continue
                if char == "}":
                    value_end = _rstrip_ws_index(text, value_start, cursor)
                    break
                raise ConfigError("JSON 括号不匹配")
            if char == "," and nested == 0:
                value_end = _rstrip_ws_index(text, value_start, cursor)
                break
            cursor += 1
        if value_end is None:
            raise ConfigError("JSON 值未闭合")
        line_start = text.rfind("\n", 0, key_start) + 1
        raw_indent = text[line_start:key_start]
        key_indent = raw_indent if raw_indent.strip() == "" else ""
        members.append(
            {
                "key": key,
                "key_start": key_start,
                "value_start": value_start,
                "value_end": value_end,
                "key_indent": key_indent,
            }
        )
        if cursor >= length:
            raise ConfigError("JSON 对象未闭合")
        if text[cursor] == ",":
            index = cursor + 1
            continue
        if text[cursor] == "}":
            close_index = cursor
            break
        raise ConfigError("JSON 成员之间缺少分隔符")
    if close_index is None:
        raise ConfigError("JSON 对象未闭合")
    unit = "  "
    for member in members:
        if member["key_indent"]:
            unit = member["key_indent"]
            break
    return {
        "open": open_index,
        "close": close_index,
        "members": members,
        "unit": unit,
    }


def _format_json_value(value, unit: str, base_indent: str) -> str:
    raw = json.dumps(value, ensure_ascii=False, indent=unit)
    if "\n" in raw:
        raw = raw.replace("\n", "\n" + base_indent)
    return raw


def _json_update_container(text: str, root_key: str, new_container: dict) -> str:
    scan = _scan_top_level_object(text)
    unit = scan["unit"]
    member = next((item for item in scan["members"] if item["key"] == root_key), None)
    if member is not None:
        new_value = _format_json_value(new_container, unit, member["key_indent"])
        return text[: member["value_start"]] + new_value + text[member["value_end"] :]
    key_indent = scan["members"][0]["key_indent"] if scan["members"] else unit
    key_literal = json.dumps(root_key, ensure_ascii=False)
    serialized = _format_json_value(new_container, unit, key_indent)
    if scan["members"]:
        last = scan["members"][-1]
        before = text[: last["value_end"]]
        after = text[scan["close"] :]
        return (
            before
            + ",\n"
            + key_indent
            + key_literal
            + ": "
            + serialized
            + "\n"
            + after
        )
    before = text[: scan["open"] + 1]
    after = text[scan["close"] :]
    return before + "\n" + key_indent + key_literal + ": " + serialized + "\n" + after


def _json_transform(text, root_key: str, entry_name: str, entry: dict | None, remove: bool):
    source = text if (text is not None and text.strip()) else "{}"
    try:
        data = json.loads(source)
    except ValueError as exc:
        raise ConfigError(
            "配置文件不是有效的 JSON（可能包含注释或已损坏），请使用“复制配置”手动合并。"
        ) from exc
    if not isinstance(data, dict):
        raise ConfigError("配置文件顶层不是 JSON 对象，无法自动合并。")
    container = data.get(root_key)
    if container is None:
        container = {}
    elif not isinstance(container, dict):
        raise ConfigError(f'配置项 "{root_key}" 不是 JSON 对象，无法自动合并。')
    new_container = json.loads(json.dumps(container, ensure_ascii=False))
    if remove:
        if entry_name not in new_container:
            return text, False
        del new_container[entry_name]
    else:
        if new_container.get(entry_name) == entry:
            return text, False
        new_container[entry_name] = entry
    updated = _json_update_container(source, root_key, new_container)
    return updated, True


def _contains_entry(client: dict, text: str | None) -> bool:
    if text is None:
        return False
    if client["format"] == "toml":
        return bool(_TOML_HEADER_RE.search(text))
    try:
        data = json.loads(text if text.strip() else "{}")
    except ValueError:
        return False
    if not isinstance(data, dict):
        return False
    container = data.get(client.get("root_key"))
    return isinstance(container, dict) and APP_ID in container


# ---------------------------------------------------------------------------
# TOML section editing for Codex


_TOML_HEADER_RE = re.compile(r"^[ \t]*\[mcp_servers\.mcu-studio\][ \t]*(?:#.*)?\r?$", re.MULTILINE)
_ANY_TOML_HEADER_RE = re.compile(r"^[ \t]*\[", re.MULTILINE)


def _toml_str(value) -> str:
    return json.dumps(str(value), ensure_ascii=False)


def _toml_section(command: str, args: list[str]) -> str:
    lines = [
        "[mcp_servers.mcu-studio]",
        f"command = {_toml_str(command)}",
        "args = [" + ", ".join(_toml_str(arg) for arg in args) + "]",
    ]
    return "\n".join(lines) + "\n"


def _toml_transform(text, command: str, args: list[str], remove: bool):
    section = _toml_section(command, args)
    if text is None:
        if remove:
            return None, False
        return section, True
    match = _TOML_HEADER_RE.search(text)
    if match:
        start = match.start()
        line_end = text.find("\n", match.end())
        search_from = len(text) if line_end == -1 else line_end + 1
        next_header = _ANY_TOML_HEADER_RE.search(text, search_from)
        end = next_header.start() if next_header else len(text)
        block = text[start:end]
        trailing = block[len(block.rstrip(" \t\r\n")) :]
        if remove:
            combined = text[:start] + text[end:]
            if not text[end:] and combined:
                combined = combined.rstrip("\r\n") + ("\r\n" if "\r\n" in text else "\n")
            return combined, True
        if block.replace("\r\n", "\n").rstrip(" \t\r\n") == section.rstrip("\n"):
            return text, False
        replacement = section.rstrip("\n") + (trailing if trailing else "\n")
        return text[:start] + replacement + text[end:], True
    if remove:
        return text, False
    if not text.strip():
        return section, True
    if text.endswith("\n\n"):
        return text + section, True
    if text.endswith("\n"):
        return text + "\n" + section, True
    return text + "\n\n" + section, True


# ---------------------------------------------------------------------------
# Preview / apply operations


def _client_state(client: dict) -> tuple[bool, bool, bool]:
    path = client["path"]
    exists = os.path.isfile(path)
    parent_exists = os.path.isdir(os.path.dirname(path))
    return exists, parent_exists, bool(exists or parent_exists)


def _empty_preview(client: dict, action: str = "unavailable") -> dict:
    return {
        "client_id": client["id"],
        "label": client["label"],
        "path": client["path"],
        "format": client["format"],
        "action": action,
        "changed": False,
        "current_text": None,
        "new_text": None,
        "installed": False,
        "error": "",
        "message": "",
    }


def preview_install(client_id: str, launcher=None, env=None) -> dict:
    client = _require_client(client_id, env)
    result = _empty_preview(client)
    command, args = resolve_launcher(launcher)
    result["command"] = command
    result["args"] = args
    exists, _parent_exists, installable = _client_state(client)
    if not installable:
        result["message"] = "未检测到该客户端的配置目录；可复制配置片段手动添加。"
        return result
    try:
        text, file_exists, newline = _read_text(client["path"])
    except ConfigError as exc:
        result["action"] = "error"
        result["error"] = str(exc)
        result["message"] = str(exc)
        return result
    result["current_text"] = text
    result["installed"] = _contains_entry(client, text)
    try:
        if client["format"] == "toml":
            new_text, changed = _toml_transform(text, command, args, remove=False)
        else:
            entry = _entry_dict(client, command, args)
            new_text, changed = _json_transform(
                text, client["root_key"], APP_ID, entry, remove=False
            )
    except ConfigError as exc:
        result["action"] = "error"
        result["error"] = str(exc)
        result["message"] = str(exc)
        return result
    if new_text is not None:
        new_text = _with_newlines(new_text, newline)
    result["new_text"] = new_text
    result["changed"] = bool(changed)
    if not changed:
        result["action"] = "unchanged"
        result["installed"] = True
        result["message"] = "配置已是最新，无需修改。"
        return result
    result["action"] = "create" if not file_exists else "update"
    result["installed"] = True
    result["message"] = (
        "将新建配置文件并写入 mcu-studio 条目。"
        if not file_exists
        else "将合并 mcu-studio 条目，保留其他服务器和设置。"
    )
    return result


def preview_remove(client_id: str, env=None) -> dict:
    client = _require_client(client_id, env)
    result = _empty_preview(client, action="unchanged")
    if not os.path.isfile(client["path"]):
        result["message"] = "配置文件不存在，无需移除。"
        return result
    try:
        text, _exists, newline = _read_text(client["path"])
    except ConfigError as exc:
        result["action"] = "error"
        result["error"] = str(exc)
        result["message"] = str(exc)
        return result
    result["current_text"] = text
    try:
        if client["format"] == "toml":
            if not _TOML_HEADER_RE.search(text):
                result["message"] = "配置文件中没有 mcu-studio 条目。"
                return result
            new_text, changed = _toml_transform(text, "", [], remove=True)
        else:
            try:
                json.loads(text if text.strip() else "{}")
            except ValueError as exc:
                raise ConfigError(
                    "配置文件不是有效的 JSON（可能包含注释或已损坏），无法自动移除。"
                ) from exc
            if not _contains_entry(client, text):
                result["message"] = "配置文件中没有 mcu-studio 条目。"
                return result
            new_text, changed = _json_transform(
                text, client["root_key"], APP_ID, None, remove=True
            )
    except ConfigError as exc:
        result["action"] = "error"
        result["error"] = str(exc)
        result["message"] = str(exc)
        return result
    if not changed or new_text is None:
        result["message"] = "配置文件中没有 mcu-studio 条目。"
        return result
    result["new_text"] = _with_newlines(new_text, newline)
    result["changed"] = True
    result["action"] = "update"
    result["installed"] = False
    result["message"] = "将仅移除 mcu-studio 条目，保留其他服务器和设置。"
    return result


def _check_expected(preview: dict, expected_existing) -> None:
    if expected_existing is _UNSET:
        return
    current = preview.get("current_text")
    if current != expected_existing:
        raise ConfigError("配置文件在预览后已被其他程序修改，请刷新列表后重试。")


def install_client(client_id: str, launcher=None, env=None, expected_existing=_UNSET) -> dict:
    preview = preview_install(client_id, launcher=launcher, env=env)
    if preview["action"] in ("unavailable", "error"):
        raise ConfigError(preview.get("error") or preview.get("message") or "无法写入配置")
    _check_expected(preview, expected_existing)
    if not preview["changed"] or preview["new_text"] is None:
        return {
            "ok": True,
            "changed": False,
            "action": "unchanged",
            "path": preview["path"],
            "message": preview["message"],
            "preview": preview,
        }
    atomic_write_text(preview["path"], preview["new_text"])
    return {
        "ok": True,
        "changed": True,
        "action": preview["action"],
        "path": preview["path"],
        "message": preview["message"],
        "preview": preview,
    }


def remove_client(client_id: str, env=None, expected_existing=_UNSET) -> dict:
    preview = preview_remove(client_id, env=env)
    if preview["action"] == "error":
        raise ConfigError(preview.get("error") or preview.get("message") or "无法移除配置")
    _check_expected(preview, expected_existing)
    if not preview["changed"] or preview["new_text"] is None:
        return {
            "ok": True,
            "changed": False,
            "action": "unchanged",
            "path": preview["path"],
            "message": preview["message"],
            "preview": preview,
        }
    atomic_write_text(preview["path"], preview["new_text"])
    return {
        "ok": True,
        "changed": True,
        "action": preview["action"],
        "path": preview["path"],
        "message": preview["message"],
        "preview": preview,
    }


def client_statuses(launcher=None, env=None) -> list[dict]:
    statuses = []
    for client in client_definitions(env):
        exists, _parent_exists, installable = _client_state(client)
        status = {
            "id": client["id"],
            "label": client["label"],
            "format": client["format"],
            "path": client["path"],
            "exists": exists,
            "installable": installable,
            "installed": False,
            "state": "missing",
            "error": "",
            "snippet": config_snippet(client["id"], launcher=launcher, env=env),
        }
        if not installable:
            statuses.append(status)
            continue
        if not exists:
            status["state"] = "new_file"
            statuses.append(status)
            continue
        try:
            text, _exists, _newline = _read_text(client["path"])
            status["installed"] = _contains_entry(client, text)
            if client["format"] == "json":
                try:
                    json.loads(text if (text is not None and text.strip()) else "{}")
                except ValueError:
                    status["error"] = "配置文件无法自动合并（不是纯 JSON），请复制配置手动合并。"
            if status["error"]:
                status["state"] = "error"
            else:
                status["state"] = "installed" if status["installed"] else "available"
        except ConfigError as exc:
            status["state"] = "error"
            status["error"] = str(exc)
        statuses.append(status)
    return statuses


# ---------------------------------------------------------------------------
# Connectivity check: launch the stdio server once and complete a handshake


def test_connection(launcher=None, timeout: float = 10.0, extra_env=None) -> dict:
    command, args = resolve_launcher(launcher)
    argv = [command] + list(args)
    started = time.monotonic()
    environment = os.environ.copy()
    if extra_env:
        environment.update({str(key): str(value) for key, value in extra_env.items()})
    process = None
    stdout_queue: queue.Queue = queue.Queue()
    stderr_lines: list[str] = []

    def _read_stdout():
        try:
            for line in process.stdout:
                stdout_queue.put(line)
        except Exception:  # noqa: BLE001
            pass
        finally:
            stdout_queue.put(None)

    def _read_stderr():
        try:
            for line in process.stderr:
                stderr_lines.append(line.rstrip())
                if len(stderr_lines) > 40:
                    del stderr_lines[0]
        except Exception:  # noqa: BLE001
            pass

    def result(ok: bool, error: str = "", server_info: dict | None = None, protocol=None, tool_count: int = 0):
        return {
            "ok": ok,
            "error": error,
            "server": server_info or {},
            "protocolVersion": protocol,
            "toolCount": tool_count,
            "elapsedMs": int((time.monotonic() - started) * 1000),
            "command": command,
            "args": list(args),
        }

    try:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        process = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=environment,
            creationflags=creationflags,
        )
        threading.Thread(target=_read_stdout, daemon=True).start()
        threading.Thread(target=_read_stderr, daemon=True).start()

        def send(payload: dict) -> None:
            process.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            process.stdin.flush()

        send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "mcu-studio-self-check", "version": app_version()},
                },
            }
        )
        send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})

        deadline = time.monotonic() + max(0.5, float(timeout))
        responses: dict = {}
        while len(responses) < 2:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("等待 MCP 服务器握手响应超时")
            try:
                line = stdout_queue.get(timeout=remaining)
            except queue.Empty as exc:
                raise TimeoutError("等待 MCP 服务器握手响应超时") from exc
            if line is None:
                raise RuntimeError("MCP 服务器进程已退出")
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if message.get("id") in (1, 2):
                responses[message["id"]] = message
        first = responses[1]
        second = responses[2]
        if "error" in first:
            raise RuntimeError(f"initialize 返回错误：{first['error']}")
        init_result = first.get("result") or {}
        server_info = init_result.get("serverInfo") or {}
        if server_info.get("name") != "mcu-studio":
            raise RuntimeError(f"服务器名称不匹配：{server_info.get('name')!r}")
        if "error" in second:
            raise RuntimeError(f"tools/list 返回错误：{second['error']}")
        tools_list = (second.get("result") or {}).get("tools") or []
        if not tools_list:
            raise RuntimeError("tools/list 未返回任何工具")
        return result(
            True,
            server_info=server_info,
            protocol=init_result.get("protocolVersion"),
            tool_count=len(tools_list),
        )
    except Exception as exc:  # noqa: BLE001
        detail = f"（{stderr_lines[-1]}）" if stderr_lines else ""
        return result(False, error=f"{type(exc).__name__}: {exc}{detail}")
    finally:
        if process is not None:
            for closer in (
                lambda: process.stdin.close(),
                lambda: process.terminate(),
            ):
                try:
                    closer()
                except Exception:  # noqa: BLE001
                    pass
            try:
                process.wait(timeout=2)
            except Exception:  # noqa: BLE001
                try:
                    process.kill()
                except Exception:  # noqa: BLE001
                    pass
            for stream in (process.stdout, process.stderr):
                try:
                    stream.close()
                except Exception:  # noqa: BLE001
                    pass
