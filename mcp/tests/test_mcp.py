"""Hardware-free tests for the mcp/ package: tools, configs, discovery and protocol."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from mcp import bridge_client, configs, server as server_module, tools  # noqa: E402


WIN_LAUNCHER = (
    "C:" + chr(92) + "Program Files" + chr(92) + "Mcu Studio" + chr(92) + "Mcu_Studio.exe",
    ["--mcp"],
)


def _env(root: str) -> dict:
    return {
        "USERPROFILE": root,
        "HOME": root,
        "APPDATA": os.path.join(root, "AppData", "Roaming"),
        "LOCALAPPDATA": os.path.join(root, "AppData", "Local"),
    }


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write(text)


def _read(path: Path) -> str:
    with open(path, encoding="utf-8", newline="") as handle:
        return handle.read()


class ToolsTests(unittest.TestCase):
    def test_tool_table_is_consistent(self):
        self.assertEqual(len(tools.TOOLS), 20)
        names = [tool["name"] for tool in tools.TOOLS]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(set(names), set(tools.TOOL_MAP))
        for tool in tools.TOOLS:
            schema = tool["inputSchema"]
            self.assertEqual(schema["type"], "object")
            self.assertFalse(schema["additionalProperties"])
            annotations = tool["annotations"]
            self.assertIn("readOnlyHint", annotations)
            self.assertIn("destructiveHint", annotations)
            self.assertFalse(annotations["openWorldHint"])
            for prop in schema["properties"].values():
                if prop["type"] == "array":
                    self.assertEqual(prop["items"]["type"], "string")

    def test_annotations_classify_tools(self):
        by_name = {tool["name"]: tool["annotations"] for tool in tools.TOOLS}
        for name in (
            "mcu_status", "mcu_list_variables", "mcu_read_values",
            "mcu_read_samples", "mcu_read_memory",
        ):
            self.assertTrue(by_name[name]["readOnlyHint"], name)
            self.assertFalse(by_name[name]["destructiveHint"], name)
        for name in (
            "mcu_write_variable", "mcu_write_memory", "mcu_flash", "mcu_reset",
            "mcu_clear_history", "mcu_close_app",
        ):
            self.assertTrue(by_name[name]["destructiveHint"], name)
            self.assertFalse(by_name[name]["readOnlyHint"], name)

    def test_parameter_translation(self):
        self.assertEqual(
            tools.build_tool_params("mcu_read_values", {"names": ["a", "b"]}),
            {"names": "a,b"},
        )
        self.assertIsNone(tools.build_tool_params("mcu_read_values", {}))
        self.assertEqual(
            tools.build_tool_params(
                "mcu_read_samples",
                {"names": ["a"], "since_ms": 10, "until_ms": 20},
            ),
            {"names": "a", "since_ms": 10, "until_ms": 20},
        )
        self.assertEqual(
            tools.build_tool_params("mcu_read_samples", {"limit": 50}),
            {"limit": 50},
        )
        self.assertEqual(
            tools.build_tool_params("mcu_write_variable", {"name": "pid.kp", "value": "1.5"}),
            {"name": "pid.kp", "value": "1.5"},
        )
        self.assertEqual(
            tools.build_tool_params(
                "mcu_add_watch", {"names": ["g_cnt"], "tab": 1}
            ),
            {"names": ["g_cnt"], "tab": 1},
        )
        self.assertEqual(
            tools.build_tool_params("mcu_export_csv", {"all": True, "path": "D:/a.csv"}),
            {"all": True, "path": "D:/a.csv"},
        )
        self.assertEqual(
            tools.build_tool_params(
                "mcu_export_csv",
                {"all": True, "since_ms": 1, "until_ms": 9, "path": "D:/a.csv"},
            ),
            {"all": True, "since_ms": 1, "until_ms": 9, "path": "D:/a.csv"},
        )


class JsonConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.env = _env(str(self.root))
        (self.root / ".codebuddy").mkdir()
        self.config = self.root / ".codebuddy" / "mcp.json"

    def tearDown(self):
        self.temp.cleanup()

    def test_merge_preserves_other_servers_and_settings(self):
        original = (
            '{\n'
            '\t"mcpServers": {\n'
            '\t\t"other": {\n'
            '\t\t\t"command": "x",\n'
            '\t\t\t"args": ["--stdio"]\n'
            '\t\t}\n'
            '\t},\n'
            '\t"note": "keep",\n'
            '\t"nested": {"a": [1, 2, {"b": true}]}\n'
            '}\n'
        )
        _write(self.config, original)
        preview = configs.preview_install("codebuddy", launcher=WIN_LAUNCHER, env=self.env)
        self.assertEqual(preview["action"], "update")
        new_text = preview["new_text"]
        self.assertIn('\t"note": "keep"', new_text)
        self.assertIn('\t\t"other": {', new_text)
        self.assertIn('"command": "C:\\\\Program Files\\\\Mcu Studio\\\\Mcu_Studio.exe"', new_text)
        result = configs.install_client(
            "codebuddy", launcher=WIN_LAUNCHER, env=self.env,
            expected_existing=preview["current_text"],
        )
        self.assertTrue(result["changed"])
        data = json.loads(_read(self.config))
        self.assertEqual(data["note"], "keep")
        self.assertEqual(data["nested"], {"a": [1, 2, {"b": True}]})
        self.assertEqual(data["mcpServers"]["other"]["command"], "x")
        entry = data["mcpServers"]["mcu-studio"]
        self.assertEqual(entry["type"], "stdio")
        self.assertEqual(entry["command"], WIN_LAUNCHER[0])
        self.assertEqual(entry["args"], ["--mcp"])
        status = configs.client_statuses(launcher=WIN_LAUNCHER, env=self.env)
        codebuddy = next(item for item in status if item["id"] == "codebuddy")
        self.assertEqual(codebuddy["state"], "installed")
        self.assertTrue(codebuddy["installed"])

    def test_second_install_is_unchanged_and_remove_keeps_others(self):
        original = '{\n  "mcpServers": {"a": {"command": "a"}},\n  "keep": [1, 2]\n}\n'
        _write(self.config, original)
        first = configs.install_client("codebuddy", launcher=WIN_LAUNCHER, env=self.env)
        self.assertTrue(first["changed"])
        second = configs.install_client("codebuddy", launcher=WIN_LAUNCHER, env=self.env)
        self.assertFalse(second["changed"])
        preview = configs.preview_remove("codebuddy", env=self.env)
        self.assertEqual(preview["action"], "update")
        outcome = configs.remove_client(
            "codebuddy", env=self.env, expected_existing=preview["current_text"]
        )
        self.assertTrue(outcome["changed"])
        data = json.loads(_read(self.config))
        self.assertEqual(data["keep"], [1, 2])
        self.assertEqual(data["mcpServers"], {"a": {"command": "a"}})
        again = configs.remove_client("codebuddy", env=self.env)
        self.assertFalse(again["changed"])

    def test_create_new_file_in_existing_directory(self):
        preview = configs.preview_install("codebuddy", launcher=WIN_LAUNCHER, env=self.env)
        self.assertEqual(preview["action"], "create")
        outcome = configs.install_client("codebuddy", launcher=WIN_LAUNCHER, env=self.env)
        self.assertTrue(outcome["changed"])
        data = json.loads(_read(self.config))
        self.assertIn("mcu-studio", data["mcpServers"])

    def test_missing_directory_is_unavailable(self):
        env = _env(str(self.root / "other"))
        preview = configs.preview_install("cursor", launcher=WIN_LAUNCHER, env=env)
        self.assertEqual(preview["action"], "unavailable")
        self.assertFalse(preview["changed"])
        with self.assertRaises(configs.ConfigError):
            configs.install_client("cursor", launcher=WIN_LAUNCHER, env=env)
        self.assertTrue(configs.config_snippet("cursor", env=env).startswith("{"))

    def test_invalid_json_rejected_without_touching_file(self):
        broken = '{ // comment\n "mcpServers": {} \n}\n'
        _write(self.config, broken)
        preview = configs.preview_install("codebuddy", launcher=WIN_LAUNCHER, env=self.env)
        self.assertEqual(preview["action"], "error")
        self.assertIn("JSON", preview["error"])
        with self.assertRaises(configs.ConfigError):
            configs.install_client("codebuddy", launcher=WIN_LAUNCHER, env=self.env)
        self.assertEqual(_read(self.config), broken)
        status = next(
            item for item in configs.client_statuses(env=self.env) if item["id"] == "codebuddy"
        )
        self.assertEqual(status["state"], "error")
        self.assertIn("无法自动合并", status["error"])

    def test_stale_preview_is_rejected(self):
        _write(self.config, '{\n  "mcpServers": {}\n}\n')
        preview = configs.preview_install("codebuddy", launcher=WIN_LAUNCHER, env=self.env)
        changed = '{\n  "mcpServers": {},\n  "external": true\n}\n'
        _write(self.config, changed)
        with self.assertRaises(configs.ConfigError):
            configs.install_client(
                "codebuddy", launcher=WIN_LAUNCHER, env=self.env,
                expected_existing=preview["current_text"],
            )
        self.assertEqual(_read(self.config), changed)

    def test_crlf_line_endings_are_preserved(self):
        original = '{\r\n\t"mcpServers": {\r\n\t\t"other": {}\r\n\t}\r\n}\r\n'
        _write(self.config, original)
        configs.install_client("codebuddy", launcher=WIN_LAUNCHER, env=self.env)
        text = _read(self.config)
        self.assertIn("\r\n", text)
        without_crlf = text.replace("\r\n", "")
        self.assertNotIn("\n", without_crlf)
        self.assertIn('"mcu-studio"', text)

    def test_vscode_uses_servers_root_and_type(self):
        env = _env(str(self.root))
        vscode_path = Path(env["APPDATA"]) / "Code" / "User" / "mcp.json"
        vscode_path.parent.mkdir(parents=True)
        _write(vscode_path, '{\n  "servers": {"other": {"type": "stdio", "command": "x"}},\n  "inputs": []\n}\n')
        outcome = configs.install_client("vscode", launcher=WIN_LAUNCHER, env=env)
        self.assertTrue(outcome["changed"])
        data = json.loads(_read(vscode_path))
        self.assertEqual(data["inputs"], [])
        self.assertIn("other", data["servers"])
        entry = data["servers"]["mcu-studio"]
        self.assertEqual(entry["type"], "stdio")
        self.assertEqual(entry["args"], ["--mcp"])
        removed = configs.remove_client("vscode", env=env)
        self.assertTrue(removed["changed"])
        data = json.loads(_read(vscode_path))
        self.assertEqual(data["servers"], {"other": {"type": "stdio", "command": "x"}})

    def test_workbuddy_prefers_existing_dot_mcp_json(self):
        env = _env(str(self.root))
        base = Path(env["USERPROFILE"]) / ".workbuddy"
        _write(base / ".mcp.json", '{\n  "mcpServers": {}\n}\n')
        resolved = next(
            item for item in configs.client_definitions(env) if item["id"] == "workbuddy"
        )
        self.assertEqual(Path(resolved["path"]), base / ".mcp.json")

    def test_unknown_client_reports_error(self):
        with self.assertRaises(configs.ConfigError):
            configs.preview_install("no-such-client", env=self.env)


class TomlConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.env = _env(str(self.root))
        (self.root / ".codex").mkdir()
        self.config = self.root / ".codex" / "config.toml"

    def tearDown(self):
        self.temp.cleanup()

    def test_toml_replace_append_and_remove(self):
        original = (
            '[other]\r\nx = 1\r\n\r\n'
            '[mcp_servers.mcu-studio] # ours\r\ncommand = "old"\r\nargs = []\r\n\r\n'
            '[tail]\r\ny = 2\r\n'
        )
        _write(self.config, original)
        preview = configs.preview_install("codex", launcher=WIN_LAUNCHER, env=self.env)
        self.assertEqual(preview["action"], "update")
        self.assertEqual(preview["new_text"].count("[mcp_servers.mcu-studio]"), 1)
        self.assertIn('command = "C:\\\\Program Files\\\\Mcu Studio\\\\Mcu_Studio.exe"', preview["new_text"])
        configs.install_client(
            "codex", launcher=WIN_LAUNCHER, env=self.env,
            expected_existing=preview["current_text"],
        )
        text = _read(self.config)
        self.assertIn("[other]", text)
        self.assertIn("[tail]", text)
        self.assertNotIn('command = "old"', text)
        self.assertIn("\r\n", text)
        self.assertNotIn("\n", text.replace("\r\n", ""))
        self.assertFalse(text.endswith("\r\n\r\n\r\n"))
        second = configs.preview_install("codex", launcher=WIN_LAUNCHER, env=self.env)
        self.assertEqual(second["action"], "unchanged")
        removal = configs.preview_remove("codex", env=self.env)
        self.assertEqual(removal["action"], "update")
        configs.remove_client("codex", env=self.env)
        remaining = _read(self.config)
        self.assertNotIn("mcp_servers.mcu-studio", remaining)
        self.assertIn("[other]", remaining)
        self.assertIn("[tail]", remaining)

    def test_toml_append_to_file_without_section(self):
        _write(self.config, "[other]\nx = 1")
        preview = configs.preview_install("codex", launcher=WIN_LAUNCHER, env=self.env)
        self.assertEqual(preview["action"], "update")
        self.assertTrue(preview["new_text"].startswith("[other]\nx = 1\n\n[mcp_servers.mcu-studio]\n"))
        _write(self.config, "")
        preview = configs.preview_install("codex", launcher=WIN_LAUNCHER, env=self.env)
        self.assertEqual(preview["action"], "update")
        self.assertTrue(preview["new_text"].startswith("[mcp_servers.mcu-studio]\n"))


class _BridgeStubHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002
        return

    def _respond(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass

    def do_GET(self):
        if self.headers.get("X-MCU-Token") != "secret-token":
            self._respond({"ok": False, "error": "unauthorized"}, 401)
            return
        self._respond({"ok": True, "data": {"method": "GET", "path": self.path}})

    def do_POST(self):
        if self.headers.get("X-MCU-Token") != "secret-token":
            self._respond({"ok": False, "error": "unauthorized"}, 401)
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8")) if length else None
        if self.path == "/slow":
            time.sleep(0.25)
        elif self.path == "/very_slow":
            time.sleep(0.8)
        self._respond({"ok": True, "data": {"method": "POST", "path": self.path, "body": body}})


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.registry = self.root / "registry"
        self.registry.mkdir()
        self.legacy = self.root / "legacy.json"
        self.patchers = [
            mock.patch.object(bridge_client, "registry_dir", return_value=str(self.registry)),
            mock.patch.object(bridge_client, "legacy_discovery_path", return_value=str(self.legacy)),
            mock.patch.dict(os.environ, {}, clear=False),
        ]
        for patcher in self.patchers:
            patcher.start()
        os.environ.pop("MCU_BRIDGE_DISCOVERY", None)
        os.environ.pop("MCU_BRIDGE_REGISTRY", None)
        os.environ.pop("MCU_BRIDGE_INSTANCE", None)
        self.stub = ThreadingHTTPServer(("127.0.0.1", 0), _BridgeStubHandler)
        self.thread = threading.Thread(target=self.stub.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.stub.server_address[1]}"

    def tearDown(self):
        self.stub.shutdown()
        self.stub.server_close()
        for patcher in reversed(self.patchers):
            patcher.stop()
        self.temp.cleanup()

    def _entry(self, pid: int, profile_id=None, url=None):
        return {
            "url": url or self.url,
            "port": int(self.stub.server_address[1]),
            "token": "secret-token",
            "pid": pid,
            "version": "2.5.6",
            "protocol": 1,
            "profile_id": profile_id,
            "started_at": pid,
        }

    def _write_entry(self, pid: int, profile_id=None, url=None):
        path = self.registry / f"{pid}.json"
        path.write_text(json.dumps(self._entry(pid, profile_id, url)), encoding="utf-8")
        return path

    def test_single_and_dead_entries(self):
        self._write_entry(111, 1)
        with mock.patch.object(bridge_client, "_pid_alive", side_effect=lambda p: p != 999):
            self._write_entry(999, 2)
            entries = bridge_client.list_instances()
            self.assertEqual([entry["pid"] for entry in entries], [111])
            self.assertEqual(bridge_client.select_instance()["pid"], 111)

    def test_multiple_instances_require_selector(self):
        self._write_entry(111, 1)
        self._write_entry(222, 2)
        with mock.patch.object(bridge_client, "_pid_alive", return_value=True):
            with self.assertRaises(bridge_client.BridgeError) as context:
                bridge_client.select_instance()
            self.assertEqual(context.exception.code, "BRIDGE_AMBIGUOUS")
            self.assertEqual(
                [item["pid"] for item in context.exception.details["instances"]],
                [111, 222],
            )
            self.assertEqual(bridge_client.select_instance("1")["pid"], 111)
            self.assertEqual(bridge_client.select_instance("2")["pid"], 222)
            os.environ["MCU_BRIDGE_INSTANCE"] = "222"
            try:
                self.assertEqual(bridge_client.select_instance()["pid"], 222)
            finally:
                os.environ.pop("MCU_BRIDGE_INSTANCE", None)
            with self.assertRaises(bridge_client.BridgeError) as missing:
                bridge_client.select_instance("999")
            self.assertEqual(missing.exception.code, "BRIDGE_INSTANCE_NOT_FOUND")

    def test_legacy_discovery_file_fallback(self):
        self.legacy.write_text(json.dumps(self._entry(os.getpid(), 7)), encoding="utf-8")
        with mock.patch.object(bridge_client, "_pid_alive", return_value=True):
            self.assertEqual(bridge_client.select_instance()["profile_id"], 7)

    def test_unavailable_bridge_has_next_step(self):
        os.environ["MCU_BRIDGE_DISCOVERY"] = str(self.root / "missing.json")
        try:
            with self.assertRaises(bridge_client.BridgeError) as context:
                bridge_client.select_instance()
            payload = context.exception.to_dict()
            self.assertEqual(payload["code"], "BRIDGE_UNAVAILABLE")
            self.assertIn("nextStep", payload)
        finally:
            os.environ.pop("MCU_BRIDGE_DISCOVERY", None)

    def test_get_post_and_http_error(self):
        self._write_entry(os.getpid(), 1)
        with mock.patch.object(bridge_client, "_pid_alive", return_value=True):
            data = bridge_client.call_bridge("GET", "/status", {"names": "a,b"})
            self.assertEqual(data["data"]["path"], "/status?names=a%2Cb")
            data = bridge_client.call_bridge("POST", "/write", {"name": "a", "value": 1})
            self.assertEqual(data["data"]["body"], {"name": "a", "value": 1})
            # Wrong token yields the bridge's HTTP error JSON rather than raising.
            self.registry.joinpath(f"{os.getpid()}.json").write_text(
                json.dumps({**self._entry(os.getpid()), "token": "wrong"}),
                encoding="utf-8",
            )
            payload = bridge_client.call_bridge("GET", "/status")
            self.assertFalse(payload["ok"])
            self.assertIn("unauthorized", payload["error"])

    def test_progress_and_cancel(self):
        self._write_entry(os.getpid(), 1)
        progress = []
        with mock.patch.object(bridge_client, "_pid_alive", return_value=True), mock.patch.object(
            bridge_client, "PROGRESS_INTERVAL", 0.05
        ):
            data = bridge_client.call_bridge(
                "POST", "/slow", {}, progress_cb=progress.append
            )
            self.assertEqual(data["data"]["path"], "/slow")
            self.assertGreaterEqual(len(progress), 1)
            cancel = threading.Event()
            timer = threading.Timer(0.05, cancel.set)
            timer.start()
            try:
                with self.assertRaises(bridge_client.BridgeError) as context:
                    bridge_client.call_bridge("POST", "/slow", {}, cancel_event=cancel)
                self.assertEqual(context.exception.code, "CANCELLED")
            finally:
                timer.cancel()

    def test_unreachable_endpoint(self):
        self._write_entry(os.getpid(), 1)

        class FailingConnection:
            def __init__(self, *args, **kwargs):
                pass

            def connect(self):
                raise ConnectionRefusedError("connection refused")

            def close(self):
                pass

        with mock.patch.object(bridge_client, "_pid_alive", return_value=True), mock.patch.object(
            bridge_client.http.client, "HTTPConnection", FailingConnection
        ):
            with self.assertRaises(bridge_client.BridgeError) as context:
                bridge_client.call_bridge("GET", "/status", timeout=0.5)
            self.assertEqual(context.exception.code, "BRIDGE_UNREACHABLE")
            payload = context.exception.to_dict()
            self.assertIn("nextStep", payload)

    def test_stale_registry_entries_are_removed(self):
        stale = self._write_entry(999, 2)
        self._write_entry(111, 1)
        with mock.patch.object(
            bridge_client, "_pid_alive", side_effect=lambda pid: pid != 999
        ):
            entries = bridge_client.list_instances()
            self.assertEqual([entry["pid"] for entry in entries], [111])
            self.assertFalse(stale.exists())

    def test_cancel_closes_connection_and_frees_worker_thread(self):
        self._write_entry(os.getpid(), 1)
        baseline = sum(1 for item in threading.enumerate() if item.name == "mcp-bridge-call")
        cancel = threading.Event()
        with mock.patch.object(bridge_client, "_pid_alive", return_value=True):
            timer = threading.Timer(0.05, cancel.set)
            timer.start()
            try:
                with self.assertRaises(bridge_client.BridgeError) as context:
                    bridge_client.call_bridge(
                        "POST", "/very_slow", {}, timeout=5.0, cancel_event=cancel
                    )
                self.assertEqual(context.exception.code, "CANCELLED")
            finally:
                timer.cancel()
            deadline = time.monotonic() + 1.5
            active = baseline + 1
            while time.monotonic() < deadline:
                active = sum(
                    1 for item in threading.enumerate() if item.name == "mcp-bridge-call"
                )
                if active <= baseline:
                    break
                time.sleep(0.02)
            self.assertLessEqual(active, baseline)


class ServerTests(unittest.TestCase):
    def test_stdio_handshake_and_errors(self):
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        process = __import__("subprocess").Popen(
            [sys.executable, str(PROJECT_ROOT / "mcp" / "server.py")],
            stdin=__import__("subprocess").PIPE,
            stdout=__import__("subprocess").PIPE,
            stderr=__import__("subprocess").PIPE,
            text=True,
            encoding="utf-8",
            env=env,
            creationflags=getattr(__import__("subprocess"), "CREATE_NO_WINDOW", 0),
        )
        try:
            def send(payload):
                process.stdin.write(json.dumps(payload) + "\n")
                process.stdin.flush()

            def read_response(request_id):
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    line = process.stdout.readline()
                    if not line:
                        raise AssertionError("server exited early")
                    message = json.loads(line)
                    if message.get("id") == request_id:
                        return message
                raise AssertionError("timed out waiting for response")

            send({
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05", "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                },
            })
            initialized = read_response(1)
            self.assertEqual(initialized["result"]["serverInfo"]["name"], "mcu-studio")
            self.assertIn("tools", initialized["result"]["capabilities"])
            send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
            send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            listed = read_response(2)
            self.assertEqual(len(listed["result"]["tools"]), 20)
            send({"jsonrpc": "2.0", "id": 3, "method": "no/such/method", "params": {}})
            missing = read_response(3)
            self.assertEqual(missing["error"]["code"], -32601)
            send({
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "no_such_tool", "arguments": {}},
            })
            unknown_tool = read_response(4)
            self.assertTrue(unknown_tool["result"]["isError"])
            self.assertIn("UNKNOWN_TOOL", unknown_tool["result"]["content"][0]["text"])
        finally:
            try:
                process.stdin.close()
            except Exception:  # noqa: BLE001
                pass
            process.terminate()
            try:
                process.wait(timeout=3)
            except Exception:  # noqa: BLE001
                process.kill()
            for stream in (process.stdout, process.stderr):
                try:
                    stream.close()
                except Exception:  # noqa: BLE001
                    pass

    def test_tool_call_streams_progress_and_result(self):
        output = io.StringIO()
        mcp_server = server_module.McpServer(io.StringIO(""), output)
        cancel = threading.Event()

        def fake_call(method, path, params, **kwargs):
            progress_cb = kwargs.get("progress_cb")
            if progress_cb is not None:
                progress_cb(5.0)
            return {"ok": True, "data": {"healthy": True}}

        with mock.patch.object(server_module.bridge_client, "call_bridge", side_effect=fake_call):
            mcp_server._run_tool_call(
                7, "7", {"name": "mcu_status", "arguments": {}, "_meta": {"progressToken": "p1"}}, cancel
            )
        lines = [json.loads(line) for line in output.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 2)
        notification, response = lines
        self.assertEqual(notification["method"], "notifications/progress")
        self.assertEqual(notification["params"]["progressToken"], "p1")
        self.assertIn("已等待", notification["params"]["message"])
        self.assertEqual(response["id"], 7)
        self.assertFalse(response["result"]["isError"])
        self.assertEqual(response["result"]["structuredContent"], {"healthy": True})

    def test_concurrent_calls_get_busy_when_slots_are_full(self):
        output = io.StringIO()
        mcp_server = server_module.McpServer(io.StringIO(""), output)
        mcp_server._call_slots = threading.BoundedSemaphore(1)
        release = threading.Event()
        entered = threading.Event()

        def blocking_call(method, path, params, **kwargs):
            entered.set()
            release.wait(2.0)
            return {"ok": True, "data": {"ok": True}}

        with mock.patch.object(
            server_module.bridge_client, "call_bridge", side_effect=blocking_call
        ):
            mcp_server._handle_request(1, "tools/call", {"name": "mcu_status", "arguments": {}})
            self.assertTrue(entered.wait(1.0))
            mcp_server._handle_request(2, "tools/call", {"name": "mcu_status", "arguments": {}})
            release.set()
            deadline = time.monotonic() + 1.0
            while mcp_server._active and time.monotonic() < deadline:
                time.sleep(0.01)
        by_id = {
            item["id"]: item
            for item in (
                json.loads(line) for line in output.getvalue().splitlines() if line.strip()
            )
        }
        self.assertIn(1, by_id)
        self.assertFalse(by_id[1]["result"]["isError"])
        self.assertIn(2, by_id)
        self.assertTrue(by_id[2]["result"]["isError"])
        self.assertIn("SERVER_BUSY", by_id[2]["result"]["content"][0]["text"])
        # The first call released its slot after finishing.
        self.assertTrue(mcp_server._call_slots.acquire(blocking=False))
        mcp_server._call_slots.release()

    def test_cancelled_call_emits_no_response(self):
        output = io.StringIO()
        mcp_server = server_module.McpServer(io.StringIO(""), output)
        cancel = threading.Event()

        def fake_call(method, path, params, **kwargs):
            cancel.set()
            return {"ok": True, "data": {}}

        with mock.patch.object(server_module.bridge_client, "call_bridge", side_effect=fake_call):
            mcp_server._run_tool_call(8, "8", {"name": "mcu_status", "arguments": {}}, cancel)
        self.assertEqual(output.getvalue(), "")

    def test_bridge_errors_become_is_error_with_next_step(self):
        output = io.StringIO()
        mcp_server = server_module.McpServer(io.StringIO(""), output)
        cancel = threading.Event()
        error = bridge_client.BridgeError("BRIDGE_UNAVAILABLE", "none")
        with mock.patch.object(server_module.bridge_client, "call_bridge", side_effect=error):
            mcp_server._run_tool_call(9, "9", {"name": "mcu_status", "arguments": {}}, cancel)
        response = json.loads(output.getvalue().strip())
        self.assertTrue(response["result"]["isError"])
        self.assertEqual(response["result"]["structuredContent"]["code"], "BRIDGE_UNAVAILABLE")
        self.assertIn("nextStep", response["result"]["structuredContent"])

    def test_connectivity_check_with_default_launcher(self):
        result = configs.test_connection(timeout=10.0)
        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual(result["server"]["name"], "mcu-studio")
        self.assertEqual(result["toolCount"], 20)

    def test_connectivity_check_reports_missing_command(self):
        result = configs.test_connection(
            launcher=("mcu-studio-no-such-command", []), timeout=3.0
        )
        self.assertFalse(result["ok"])
        self.assertTrue(result["error"])


if __name__ == "__main__":
    unittest.main()
