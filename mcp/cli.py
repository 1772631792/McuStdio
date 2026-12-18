"""CLI client for the MCU Live Watch Studio AI bridge (loopback HTTP).

Usage examples:
  python mcp/cli.py status
  python mcp/cli.py values --names g_cnt_val,g_cnt
  python mcp/cli.py write g_cnt_val 1.25
  python mcp/cli.py samples --names g_cnt_val --since-ms 1000
  python mcp/cli.py export-csv --all --path D:/data/run.csv
  python mcp/cli.py request POST /reset {}
  python mcp/cli.py instances
  python mcp/cli.py config list
  python mcp/cli.py config copy [client]
  python mcp/cli.py config install <client>
  python mcp/cli.py config remove <client>
  python mcp/cli.py config check
"""

from __future__ import annotations

import json
import os
import sys

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from mcp import bridge_client, configs
else:
    from . import bridge_client, configs


def call(method: str, path: str, params=None, timeout: float = 120.0) -> dict:
    try:
        payload = bridge_client.call_bridge(method, path, params, timeout=timeout)
    except bridge_client.BridgeError as exc:
        raise SystemExit(json.dumps(exc.to_dict(), ensure_ascii=False, indent=2))
    if not payload.get("ok"):
        print(json.dumps(payload, ensure_ascii=False, indent=2), file=sys.stderr)
        raise SystemExit(1)
    return payload.get("data")


def _take_option(args: list[str], name: str, default=None):
    if name in args:
        index = args.index(name)
        value = args[index + 1] if index + 1 < len(args) else None
        del args[index : index + 2]
        return value
    return default


def _take_flag(args: list[str], name: str) -> bool:
    if name in args:
        args.remove(name)
        return True
    return False


USAGE = """MCU Live Watch Studio AI bridge client

  [--instance PID]              select an instance when several windows are open

  status | doc | variables
  values [--names a,b]
  samples [--names a,b] [--since-ms X] [--until-ms Y] [--limit N]
  watch <name> [--tab 0]
  bind <name> <1|2|3> | unbind <name> [--channel 1]
  write <name> <value>
  write-address <address> <value> [--size 4] [--type uint|int|float|double]
  memory-read <address> <size>
  memory-write <address> <hex-or-comma-bytes>
  sampling-start | sampling-stop | rate <hz>
  connect | disconnect
  flash [elf_path]
  reset
  export-csv [--all] [--names a,b] [--since-ms X] [--until-ms Y] [--path FILE]
  clear-history
  close
  request <GET|POST> <path> [json]
  instances
  config list | copy [client] | install <client> | remove <client> | check
"""


def _config_command(args: list[str]) -> int:
    if not args:
        raise SystemExit("config 需要子命令：list | copy | install | remove | check")
    action, rest = args[0], args[1:]
    try:
        if action == "list":
            entries = configs.client_statuses()
            print(json.dumps(entries, ensure_ascii=False, indent=2))
            return 0
        if action == "copy":
            if rest:
                print(configs.config_snippet(rest[0]), end="")
            else:
                print(configs.generic_snippet(), end="")
            return 0
        if action in ("install", "remove"):
            if not rest:
                raise SystemExit(f"config {action} 需要客户端 ID")
            client_id = rest[0]
            if action == "install":
                outcome = configs.install_client(client_id)
            else:
                outcome = configs.remove_client(client_id)
            summary = {key: value for key, value in outcome.items() if key != "preview"}
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return 0
        if action == "check":
            result = configs.test_connection()
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result.get("ok") else 1
        raise SystemExit(f"unknown config subcommand: {action}")
    except configs.ConfigError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    selector = _take_option(args, "--instance")
    if selector is not None:
        os.environ[bridge_client.INSTANCE_ENV] = str(selector)
    if not args or args[0] in ("-h", "--help", "help"):
        print(USAGE)
        return 0
    command, rest = args[0], args[1:]

    if command == "config":
        return _config_command(rest)
    if command == "instances":
        entries = [bridge_client.describe_instance(entry) for entry in bridge_client.list_instances()]
        print(json.dumps(entries, ensure_ascii=False, indent=2))
        return 0

    result = None
    if command in (
        "status", "doc", "variables", "clear-history", "close",
        "sampling-start", "sampling-stop", "connect", "disconnect", "reset",
    ):
        mapping = {
            "status": ("GET", "/status"),
            "doc": ("GET", "/doc"),
            "variables": ("GET", "/variables"),
            "clear-history": ("POST", "/history/clear"),
            "close": ("POST", "/app/close"),
            "sampling-start": ("POST", "/sampling/start"),
            "sampling-stop": ("POST", "/sampling/stop"),
            "connect": ("POST", "/session/connect"),
            "disconnect": ("POST", "/session/disconnect"),
            "reset": ("POST", "/reset"),
        }
        method, path = mapping[command]
        result = call(method, path, {} if method == "POST" else None)
    elif command == "values":
        names = _take_option(rest, "--names")
        result = call("GET", "/values", {"names": names} if names else None)
    elif command == "samples":
        names = _take_option(rest, "--names")
        since = _take_option(rest, "--since-ms")
        until = _take_option(rest, "--until-ms")
        limit = _take_option(rest, "--limit")
        params = {}
        if names:
            params["names"] = names
        if since is not None:
            params["since_ms"] = since
        if until is not None:
            params["until_ms"] = until
        if limit is not None:
            params["limit"] = int(limit)
        result = call("GET", "/samples", params or None)
    elif command == "watch":
        tab = _take_option(rest, "--tab", "0")
        if not rest:
            raise SystemExit("watch requires a variable name")
        result = call("POST", "/watch", {"names": rest, "tab": int(tab)})
    elif command == "bind":
        if len(rest) < 2:
            raise SystemExit("bind <name> <channel 1..3>")
        result = call("POST", "/channel/bind", {"name": rest[0], "channel": rest[1]})
    elif command == "unbind":
        channel = _take_option(rest, "--channel")
        if not rest:
            raise SystemExit("unbind <name> [--channel 1]")
        payload = {"name": rest[0]}
        if channel is not None:
            payload["channel"] = channel
        result = call("POST", "/channel/unbind", payload)
    elif command == "write":
        if len(rest) < 2:
            raise SystemExit("write <name> <value>")
        result = call("POST", "/write", {"name": rest[0], "value": rest[1]})
    elif command == "write-address":
        size = _take_option(rest, "--size", "4")
        kind = _take_option(rest, "--type", "uint")
        if len(rest) < 2:
            raise SystemExit("write-address <address> <value>")
        result = call(
            "POST",
            "/write",
            {"address": rest[0], "value": rest[1], "size": int(size), "type": kind},
        )
    elif command == "memory-read":
        if len(rest) < 2:
            raise SystemExit("memory-read <address> <size>")
        result = call("POST", "/memory/read", {"address": rest[0], "size": int(rest[1])})
    elif command == "memory-write":
        if len(rest) < 2:
            raise SystemExit("memory-write <address> <hex-or-comma-bytes>")
        result = call("POST", "/memory/write", {"address": rest[0], "data": rest[1]})
    elif command == "rate":
        if not rest:
            raise SystemExit("rate <hz>")
        result = call("POST", "/sampling/rate", {"hz": int(rest[0])})
    elif command == "flash":
        payload = {}
        if rest:
            payload["elf_path"] = rest[0]
        result = call("POST", "/flash", payload)
    elif command == "export-csv":
        all_flag = _take_flag(rest, "--all")
        names = _take_option(rest, "--names")
        since = _take_option(rest, "--since-ms")
        until = _take_option(rest, "--until-ms")
        path = _take_option(rest, "--path")
        payload = {"all": all_flag}
        if names:
            payload["names"] = names
        if since is not None:
            payload["since_ms"] = since
        if until is not None:
            payload["until_ms"] = until
        if path:
            payload["path"] = path
        result = call("POST", "/export/csv", payload)
    elif command == "request":
        if len(rest) < 2:
            raise SystemExit("request <GET|POST> <path> [json]")
        method, path = rest[0].upper(), rest[1]
        body = json.loads(rest[2]) if len(rest) > 2 else {}
        result = call(method, path, body if method == "POST" else None)
    else:
        raise SystemExit(f"unknown command: {command}\n\n{USAGE}")

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
