"""Read-only J-Link SWD clock sweep (does not modify saved config or target).

Usage:
    python tools/benchmark_swd_speed.py --json artifacts/perf_opt/swd_speed.json

The probe opens its own J-Link session, tests each requested SWD clock with
multiple read sizes on an ELF-resolved safe RAM variable, counts short/failed
reads, restores the originally configured speed, and closes the session.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import mcu_studio.core as core  # noqa: E402


def load_config(db_path):
    source = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        profile = 1
        row = source.execute(
            "SELECT id FROM profiles WHERE is_main=1 LIMIT 1"
        ).fetchone()
        if row:
            profile = int(row[0])
        values = dict(source.execute(
            "SELECT key, value FROM config_cache WHERE profile_id=?", (profile,)
        ))
    finally:
        source.close()
    config = core.ProjectConfig()
    for key in ("elf_path", "jlink_dll_dir", "jlink_device", "jlink_connect_device"):
        if key in values and hasattr(config, key):
            setattr(config, key, values[key])
    config.adapter_speed_khz = int(values.get("adapter_speed_khz", "0") or 0)
    return config


def pick_probe_address(database):
    for name, address in sorted(database.symbols.items(), key=lambda item: item[1]):
        info = database.types.get(name, {})
        if info.get("kind") != "scalar":
            continue
        if not (0x20000000 <= int(address) < 0x20040000):
            continue
        if any(
            0x20000000 <= entry[0] <= int(address) < entry[1]
            for entry in database.readable_ranges or ()
        ):
            return name, int(address)
    raise RuntimeError("ELF 中没有位于可读 RAM 范围的标量变量，无法安全测速")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=str(ROOT / "live_watch_history.db"))
    parser.add_argument("--addr", default="", help="Override safe RAM address (hex)")
    parser.add_argument(
        "--speeds", default="4000,6000,8000,10000,12000,15000",
    )
    parser.add_argument("--iterations", type=int, default=120)
    parser.add_argument("--json", default="")
    args = parser.parse_args()

    import pylink

    config = load_config(args.db)
    database = core.ElfDatabase()
    database.load(config.elf_path)
    variable_name, address = pick_probe_address(database)
    if args.addr:
        address = int(args.addr, 16)
    original_speed = int(getattr(config, "adapter_speed_khz", 0) or 0) or 4000
    speeds = [int(item) for item in args.speeds.split(",") if item.strip()]
    sizes = [4, 8, 16, 32, 64, 128, 256, 512, 1024]

    dll = core.jlink_dll_path(config.jlink_dll_dir)
    link = pylink.JLink(lib=pylink.library.Library(dllpath=dll))
    link.open()
    link.set_tif(pylink.enums.JLinkInterfaces.SWD)
    device = config.jlink_connect_device or config.jlink_device
    link.connect(device, speed=original_speed)
    reader = link._dll.JLINKARM_ReadMemEx
    reader.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint8]
    reader.restype = ctypes.c_int32
    buffer = ctypes.create_string_buffer(4096)
    payload = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "source_variable": variable_name,
        "address": hex(address),
        "original_speed_khz": original_speed,
        "iterations": args.iterations,
        "results": [],
    }
    try:
        for speed in speeds:
            link.set_speed(speed)
            entry = {"speed_khz": speed, "sizes": {}, "supported": True}
            for size in sizes:
                fails = 0
                durations = []
                for index in range(args.iterations):
                    start = time.perf_counter()
                    result = reader(address, size, buffer, 4 if size % 4 == 0 else 0)
                    durations.append(time.perf_counter() - start)
                    if int(result) != size:
                        fails += 1
                durations.sort()
                median = durations[len(durations) // 2] * 1000.0
                entry["sizes"][str(size)] = {
                    "p50_ms": round(median, 4),
                    "mean_ms": round(sum(durations) / len(durations) * 1000.0, 4),
                    "p99_ms": round(durations[min(len(durations) - 1, int(len(durations) * 0.99))] * 1000.0, 4),
                    "fails": fails,
                    "approx_hz": round(1000.0 / median, 1) if median > 0 else 0,
                }
                if fails:
                    entry["supported"] = False
                    break
            payload["results"].append(entry)
            print(
                f"speed={speed}kHz supported={entry['supported']} "
                + " ".join(
                    f"{size}B={data['p50_ms']}ms/fail{data['fails']}"
                    for size, data in entry["sizes"].items()
                ),
                flush=True,
            )
    finally:
        try:
            link.set_speed(original_speed)
        except Exception:
            pass
        try:
            link.close()
        except Exception:
            pass
    output = args.json or str(ROOT / "artifacts" / "perf_opt" / "swd_speed.json")
    Path(output).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print("JSON:", output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
