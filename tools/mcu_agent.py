"""CLI client for the MCU Live Watch Studio AI bridge (loopback HTTP).

Usage examples:
  python tools/mcu_agent.py status
  python tools/mcu_agent.py values --names g_cnt_val,g_cnt
  python tools/mcu_agent.py write g_cnt_val 1.25
  python tools/mcu_agent.py samples --names g_cnt_val --since-ms 1000
  python tools/mcu_agent.py export-csv --all --path D:/data/run.csv
  python tools/mcu_agent.py request POST /reset {}
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request


def discovery_file() -> str:
    return os.environ.get("MCU_BRIDGE_DISCOVERY") or os.path.join(
        tempfile.gettempdir(), "mcu_studio_bridge.json"
    )


def load_discovery() -> dict:
    path = discovery_file()
    if not os.path.isfile(path):
        raise SystemExit(
            f"AI bridge discovery file not found: {path}\n"
            "Tick '开启 AI 接入' on the login page and enter the workspace first."
        )
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def call(method: str, path: str, params=None, timeout: float = 120.0) -> dict:
    info = load_discovery()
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
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read().decode("utf-8"))
        except Exception:
            payload = {"ok": False, "error": f"HTTP {exc.code}"}
    except urllib.error.URLError as exc:
        raise SystemExit(f"cannot reach the AI bridge: {exc.reason}")
    if not payload.get("ok"):
        raise SystemExit(json.dumps(payload, ensure_ascii=False, indent=2))
    return payload.get("data")


def _take_option(args: list[str], name: str, default=None):
    if name in args:
        index = args.index(name)
        value = args[index + 1] if index + 1 < len(args) else None
        del args[index:index + 2]
        return value
    return default


def _take_flag(args: list[str], name: str) -> bool:
    if name in args:
        args.remove(name)
        return True
    return False


USAGE = """MCU Live Watch Studio AI bridge client

  status | doc | variables
  values [--names a,b]
  samples [--names a,b] [--since-ms X] [--until-ms Y]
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
  export-csv [--all] [--names a,b] [--path FILE]
  clear-history
  close
  request <GET|POST> <path> [json]
"""


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help", "help"):
        print(USAGE)
        return 0
    command, rest = args[0], args[1:]
    result = None

    if command in ("status", "doc", "variables", "clear-history", "close",
                   "sampling-start", "sampling-stop", "connect", "disconnect", "reset"):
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
        params = {}
        if names:
            params["names"] = names
        if since is not None:
            params["since_ms"] = since
        if until is not None:
            params["until_ms"] = until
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
        result = call("POST", "/write", {
            "address": rest[0], "value": rest[1], "size": int(size), "type": kind,
        })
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
        path = _take_option(rest, "--path")
        payload = {"all": all_flag}
        if names:
            payload["names"] = names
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
