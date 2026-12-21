"""Real-hardware J-Link fast-polling benchmark (read-only, no target writes).

Usage:
    python tools/benchmark_jlink_fast.py --db live_watch_history.db --speed 4000
    python tools/benchmark_jlink_fast.py --synthetic-memory --json fast.json

`--synthetic-memory` uses an in-process fake memory link (no hardware) to
validate pacing accuracy at the requested target rates.  Real hardware mode
uses the saved ELF/J-Link config and reports measured output rate and sampling
interval distribution.  All addresses used for synthetic contiguous/scattered
tests stay in the test target's RAM range.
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

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PyQt6.QtCore import QCoreApplication, QEventLoop, Qt, QTimer  # noqa: E402

import mcu_studio.core as core  # noqa: E402
import mcu_studio.workers as workers  # noqa: E402


def load_saved_config(db_path):
    source = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        profile = 1
        try:
            row = source.execute("SELECT id FROM profiles WHERE is_main=1 LIMIT 1").fetchone()
            if row:
                profile = int(row[0])
        except sqlite3.Error:
            pass
        values = dict(source.execute(
            "SELECT key, value FROM config_cache WHERE profile_id=?", (profile,)
        ))
    finally:
        source.close()
    config = core.ProjectConfig()
    for key in ("elf_path", "jlink_dll_dir", "jlink_device", "jlink_connect_device"):
        if key in values:
            setattr(config, key, values[key])
    config.backend_mode = "JLINK"
    return config


class _FakeDll:
    def __init__(self):
        self.memory = bytearray(0x10000)

    def JLINKARM_ReadMem(self, address, size, buffer):
        offset = (int(address) - 0x20000000) & 0xFFFF
        ctypes.memmove(buffer, bytes(self.memory[offset:offset + int(size)]), int(size))
        return 0


class _FakeLink:
    def __init__(self):
        self._dll = _FakeDll()


class _FakeElf:
    symbols = {}
    readable_ranges = []
    types = {}

    def resolve(self, *_args, **_kwargs):
        raise KeyError("synthetic")


def parity(values):
    if not values:
        return {"count": 0}
    ordered = sorted(values)
    def at(fraction):
        idx = min(len(ordered) - 1, max(0, int(len(ordered) * fraction) - 1))
        return round(float(ordered[idx]), 4)
    return {
        "count": len(ordered),
        "min_ms": round(float(ordered[0]), 4),
        "p50_ms": at(0.50),
        "p90_ms": at(0.90),
        "p99_ms": at(0.99),
        "max_ms": round(float(ordered[-1]), 4),
    }


def run_case(app, config, database, link, elf, name, channels, target_hz, seconds):
    worker = workers.HighSpeedSamplingWorker(config, channels, 1.0 / target_hz, link, elf)
    timestamps = []
    rates = []
    pacing = []

    def on_data(batch, source=worker):
        for stamp, _packet in batch:
            timestamps.append(stamp)
        source.ack_batch()

    worker.data_received.connect(on_data, Qt.ConnectionType.DirectConnection)
    worker.rate_signal.connect(lambda hz: rates.append(float(hz)))
    worker.pacing_signal.connect(lambda t, e: pacing.append((float(t), float(e))))
    started = time.perf_counter()
    worker.start()
    loop = QEventLoop()
    QTimer.singleShot(int(seconds * 1000), loop.quit)
    loop.exec()
    elapsed = time.perf_counter() - started
    worker.stop()
    worker.wait(1500)
    app.processEvents()
    diffs = sorted((b - a) * 1000.0 for a, b in zip(timestamps, timestamps[1:]))
    actual = len(timestamps) / elapsed if elapsed > 0 else 0.0
    result = {
        "name": name,
        "channels": len(channels),
        "target_hz": float(target_hz),
        "actual_hz": round(actual, 1),
        "ratio": round(actual / target_hz, 3) if target_hz else 0.0,
        "reported_hz": round(rates[-1], 1) if rates else None,
        "pacing": [round(pacing[-1][0], 1), round(pacing[-1][1], 1)] if pacing else None,
        "intervals": parity(diffs),
    }
    print(
        f"{name:26s} target={target_hz:5.0f}Hz actual={result['actual_hz']:7.1f}Hz "
        f"ratio={result['ratio']:.3f} p50={result['intervals'].get('p50_ms', 0):.3f}ms "
        f"p99={result['intervals'].get('p99_ms', 0):.3f}ms",
        flush=True,
    )
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=str(ROOT / "live_watch_history.db"))
    parser.add_argument("--speed", type=int, default=4000)
    parser.add_argument("--seconds", type=float, default=1.2)
    parser.add_argument("--synthetic-memory", action="store_true")
    parser.add_argument("--json", default="")
    args = parser.parse_args()

    app = QCoreApplication.instance() or QCoreApplication([])
    config = load_saved_config(args.db) if not args.synthetic_memory else core.ProjectConfig()
    config.backend_mode = "JLINK"

    link = None
    link_close = None
    if args.synthetic_memory:
        link = _FakeLink()
        elf = _FakeElf()
    else:
        import pylink
        if not config.elf_path or not os.path.isfile(config.elf_path):
            raise FileNotFoundError(f"ELF/AXF not found: {config.elf_path}")
        database = core.ElfDatabase()
        database.load(config.elf_path)
        elf = database
        dll_path = core.jlink_dll_path(config.jlink_dll_dir)
        link = pylink.JLink(lib=pylink.library.Library(dllpath=dll_path))
        link.open()
        link.set_tif(pylink.enums.JLinkInterfaces.SWD)
        link.connect(config.jlink_connect_device or config.jlink_device, speed=args.speed)
        link_close = link.close

    def contiguous(base, count):
        return {
            index: (hex(base + index * 4), "float", f"0x{base + index * 4:x}")
            for index in range(count)
        }

    def scattered(base, count, step):
        return {
            index: (hex(base + index * step), "float", f"0x{base + index * step:x}")
            for index in range(count)
        }

    results = []
    try:
        base = 0x200000d8 if not args.synthetic_memory else 0x200000d8
        cases = [
            ("single 4B", contiguous(base, 1), 8000),
            ("4 contiguous", contiguous(base, 4), 8000),
            ("16 contiguous", contiguous(base, 16), 8000),
            ("64 contiguous", contiguous(base, 64), 8000),
            ("16 scattered 224B", scattered(base, 16, 224), 8000),
            ("4ch closed-loop", contiguous(base, 4), 1000),
            ("4ch closed-loop", contiguous(base, 4), 2000),
            ("16ch low-rate", contiguous(base, 16), 200),
            ("16ch mid-rate", contiguous(base, 16), 500),
            ("16ch 1kHz", contiguous(base, 16), 1000),
            ("64ch low-rate", contiguous(base, 64), 200),
            ("64ch 500Hz", contiguous(base, 64), 500),
            ("16 scattered low-rate", scattered(base, 16, 224), 200),
        ]
        for name, channels, target in cases:
            results.append(run_case(
                app, config, None, link, elf, name, channels, target, args.seconds
            ))
    finally:
        if link_close is not None:
            try:
                link_close()
            except Exception:
                pass

    payload = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "mode": "synthetic-memory" if args.synthetic_memory else "jlink-hardware",
        "speed_khz": args.speed,
        "results": results,
    }
    if args.json:
        Path(args.json).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n=== JSON ===")
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
