"""Real-hardware sampling performance and stability matrix (read-only).

Runs the production high-speed sampling worker (Rust native child, single
J-Link session ownership as in the UI) against variables resolved from the
configured ELF, without flashing, resetting, halting or writing target memory.

Examples:
    python tools/benchmark_perf_matrix.py --preset core --seconds 6 --repeats 2
    python tools/benchmark_perf_matrix.py --preset stability --stability-seconds 30
    python tools/benchmark_perf_matrix.py --preset matrix --seconds 2 --filter 16ch
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PyQt6.QtCore import QCoreApplication, Qt  # noqa: E402

import mcu_studio.core as core  # noqa: E402
import mcu_studio.workers as workers  # noqa: E402


# Worker only uses the link object to confirm direct ReadMem availability and
# then starts the native child, which owns the single physical J-Link session.
class _FuncPtr:
    def __call__(self, *_args, **_kwargs):
        raise RuntimeError("benchmark requires the native sampler child")


class _DummyDll:
    JLINKARM_ReadMem = _FuncPtr()


class _SingleSessionLink:
    _dll = _DummyDll()


def load_config(db_path):
    source = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        profile = 1
        try:
            row = source.execute(
                "SELECT id FROM profiles WHERE is_main=1 LIMIT 1"
            ).fetchone()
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
    for key in (
        "elf_path", "backend_mode", "jlink_dll_dir", "jlink_device",
        "jlink_connect_device", "theme_mode",
    ):
        if key in values and hasattr(config, key):
            setattr(config, key, values[key])
    config.adapter_speed_khz = int(values.get("adapter_speed_khz", "0") or 0)
    config.backend_mode = "JLINK"
    return config


def native_engine_info():
    exe = ROOT / "runtime" / "fast_sampler_rs.exe"
    if not exe.is_file():
        return {"present": False}
    digest = hashlib.sha256(exe.read_bytes()).hexdigest()
    return {
        "present": True,
        "path": str(exe),
        "size": exe.stat().st_size,
        "mtime": exe.stat().st_mtime,
        "sha256": digest,
    }


def percentile(sorted_values, fraction):
    if not sorted_values:
        return 0.0
    index = min(len(sorted_values) - 1, max(0, int(len(sorted_values) * fraction)))
    return round(float(sorted_values[index]), 4)


def interval_summary(stamps):
    diffs = sorted((b - a) * 1000.0 for a, b in zip(stamps, stamps[1:]))
    if not diffs:
        return {"count": len(stamps)}
    return {
        "p50_ms": percentile(diffs, 0.50),
        "p90_ms": percentile(diffs, 0.90),
        "p95_ms": percentile(diffs, 0.95),
        "p99_ms": percentile(diffs, 0.99),
        "p999_ms": percentile(diffs, 0.999),
        "max_ms": round(diffs[-1], 4),
        "over1ms": sum(1 for value in diffs if value >= 1.0),
        "over2ms": sum(1 for value in diffs if value >= 2.0),
        "over5ms": sum(1 for value in diffs if value >= 5.0),
        "over10ms": sum(1 for value in diffs if value >= 10.0),
    }


class _MemoryCounters(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


class ProcessProbe:
    def __init__(self, pid):
        self.pid = int(pid)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.psapi = ctypes.WinDLL("psapi", use_last_error=True)
        self.handle = self.kernel32.OpenProcess(0x1000, False, self.pid)

    def close(self):
        if self.handle:
            self.kernel32.CloseHandle(self.handle)
            self.handle = None

    def cpu_seconds(self):
        if not self.handle:
            return None
        creation = wintypes.FILETIME()
        exit_time = wintypes.FILETIME()
        kernel = wintypes.FILETIME()
        user = wintypes.FILETIME()
        ok = self.kernel32.GetProcessTimes(
            self.handle, ctypes.byref(creation), ctypes.byref(exit_time),
            ctypes.byref(kernel), ctypes.byref(user),
        )
        if not ok:
            return None
        ticks = ((kernel.dwHighDateTime << 32) | kernel.dwLowDateTime) + (
            (user.dwHighDateTime << 32) | user.dwLowDateTime
        )
        return ticks / 1e7

    def memory(self):
        if not self.handle:
            return None
        counters = _MemoryCounters()
        counters.cb = ctypes.sizeof(counters)
        ok = self.psapi.GetProcessMemoryInfo(
            self.handle, ctypes.byref(counters), counters.cb
        )
        if not ok:
            return None
        return {
            "working_set_mb": round(counters.WorkingSetSize / (1024 * 1024), 2),
            "peak_working_set_mb": round(counters.PeakWorkingSetSize / (1024 * 1024), 2),
        }


def pump(app, seconds):
    end = time.perf_counter() + seconds
    while time.perf_counter() < end:
        app.processEvents()
        time.sleep(0.002)


def resolve_channels(database, names):
    channels = {}
    missing = []
    for index, name in enumerate(names, start=1):
        try:
            address, info = database.resolve(name)
        except Exception:
            missing.append(name)
            continue
        type_name = info.get("name") or "float"
        channels[index] = (hex(int(address)), type_name, name)
    return channels, missing


def run_case(app, config, database, stats_dir, name, names, target_hz, seconds, warmup, link=None,
             stall_ms=0, stall_after=1.0):
    channels, missing = resolve_channels(database, names)
    if missing:
        raise RuntimeError(f"{name}: missing variables: {missing}")
    worker = workers.HighSpeedSamplingWorker(
        config, channels, 1.0 / float(target_hz) if target_hz > 0 else 0.0,
        link if link is not None else _SingleSessionLink(), database, threading.RLock(),
    )
    stamps = []
    rates = []
    lost = []
    warns = []

    stall_state = {"done": False, "at": None}

    def on_data(batch, _worker=worker):
        if stall_ms > 0 and not stall_state["done"]:
            if stall_state["at"] is None:
                stall_state["at"] = time.perf_counter()
            elif time.perf_counter() - stall_state["at"] >= stall_after:
                stall_state["done"] = True
                time.sleep(stall_ms / 1000.0)
        for stamp, _packet in batch:
            stamps.append(stamp)
        try:
            _worker.ack_batch()
        except Exception:
            pass

    worker.data_received.connect(on_data, Qt.ConnectionType.DirectConnection)
    worker.rate_signal.connect(lambda hz: rates.append(float(hz)))
    worker.link_lost.connect(lambda reason: lost.append(str(reason)))
    worker.warning_signal.connect(lambda reason: warns.append(str(reason)))

    stats_path = ""
    if stats_dir:
        stats_path = str(Path(stats_dir) / f"{name.replace(' ', '_')}.json")
        try:
            os.remove(stats_path)
        except OSError:
            pass
        os.environ["MCU_SAMPLER_STATS"] = stats_path
        os.environ["MCU_SAMPLER_STATS_INTERVAL"] = "1.0"
    else:
        os.environ.pop("MCU_SAMPLER_STATS", None)

    result = {
        "name": name,
        "channels": len(channels),
        "target_hz": float(target_hz) if target_hz > 0 else None,
        "variables": list(names),
    }
    worker.start()
    try:
        pump(app, warmup)
        stamps.clear()
        rates.clear()
        process = getattr(worker, "_sampler_process", None)
        pid = int(process.pid) if process is not None and getattr(process, "pid", None) else None
        probe = ProcessProbe(pid) if pid else None
        cpu_before = probe.cpu_seconds() if probe else None
        mem_before = probe.memory() if probe else None
        started = time.perf_counter()
        pump(app, seconds)
        elapsed = time.perf_counter() - started
        cpu_after = probe.cpu_seconds() if probe else None
        mem_after = probe.memory() if probe else None
        if probe:
            probe.close()
        frozen = list(stamps)
        frozen_rates = list(rates)
        alive = bool(worker.isRunning())
        child_pid_after = None
        process_after = getattr(worker, "_sampler_process", None)
        if process_after is not None and getattr(process_after, "pid", None):
            child_pid_after = int(process_after.pid)
        result.update({
            "samples": len(frozen),
            "elapsed_s": round(elapsed, 3),
            "actual_hz": round(
                ((len(frozen) - 1) / (frozen[-1] - frozen[0]))
                if len(frozen) > 1 and frozen[-1] > frozen[0] else 0.0,
                2,
            ),
            "reported_rate_minmax": [
                round(min(frozen_rates), 1), round(max(frozen_rates), 1)
            ] if frozen_rates else None,
            "intervals": interval_summary(frozen),
            "lost": lost,
            "warnings": warns[:3],
            "worker_alive": alive,
            "child_pid": pid,
            "child_pid_stable": pid == child_pid_after,
            "cpu_percent_single_core": (
                round((cpu_after - cpu_before) / elapsed * 100.0, 1)
                if cpu_before is not None and cpu_after is not None and elapsed > 0 else None
            ),
            "memory_mb": mem_after or mem_before,
            "integrity_stats": worker.integrity_snapshot()
            if hasattr(worker, "integrity_snapshot") else None,
        })
        if result["target_hz"]:
            result["ratio"] = round(result["actual_hz"] / result["target_hz"], 3)
    finally:
        worker.stop()
        worker.wait(2000)
        app.processEvents()
        os.environ.pop("MCU_SAMPLER_STATS", None)
    if stats_path and os.path.isfile(stats_path):
        try:
            result["rust_stats"] = json.loads(
                Path(stats_path).read_text(encoding="utf-8")
            )
            result["engine"] = result["rust_stats"].get("engine")
        except Exception as exc:  # noqa: BLE001
            result["rust_stats_error"] = str(exc)
    return result


# Variable sets on the hs_temp_controller test firmware (resolved from ELF).
TABLE8 = [f"g_sig_table[{i}]" for i in range(8)]
SCAT8 = [
    "g_sig_sine", "g_sig_cos", "g_sig_tri", "g_sig_saw",
    "g_sig_square", "g_sig_composite", "g_sig_noise", "g_sim_temp",
]
MIX16 = SCAT8 + [
    "g_sim_err", "g_sim_out", "g_sim_integral", "g_uptime_ms",
    "g_loop_cnt", "g_task1_run_cnt", "g_adc_err_cnt", "g_temp_raw",
]
CLOSED4 = ["g_sig_sine", "g_sim_temp", "g_sim_out", "g_sig_noise"]
MIX32 = MIX16 + [
    "g_test_struct.inner.id", "g_test_struct.inner.id16",
    "g_test_struct.inner.id8", "g_test_struct.inner.flag",
    "g_test_struct.inner.gain", "g_test_struct.inner.offset",
    "g_test_struct.counter", "g_test_struct.value",
    "g_test_union.f", "g_test_union.u", "g_t_f32", "g_t_u32",
    "g_t_i32", "g_t_i16", "g_t_u16", "g_t_u64",
]

PRESETS = {
    "core": [
        ("1ch sine 8k", ["g_sig_sine"], 8000),
        ("8ch table8 5k", TABLE8, 5000),
        ("8ch scattered 200", SCAT8, 200),
        ("16ch mixed 200", MIX16, 200),
        ("16ch mixed 1000", MIX16, 1000),
        ("4ch closed 2000", CLOSED4, 2000),
    ],
    "stability": [
        ("8ch scattered 200 long", SCAT8, 200),
        ("16ch mixed 200 long", MIX16, 200),
        ("4ch closed 2000 long", CLOSED4, 2000),
    ],
    "matrix": [
        ("1ch 50", ["g_sig_sine"], 50),
        ("1ch 100", ["g_sig_sine"], 100),
        ("1ch 200", ["g_sig_sine"], 200),
        ("1ch 500", ["g_sig_sine"], 500),
        ("1ch 1000", ["g_sig_sine"], 1000),
        ("1ch 2000", ["g_sig_sine"], 2000),
        ("1ch 5000", ["g_sig_sine"], 5000),
        ("1ch 8000", ["g_sig_sine"], 8000),
        ("1ch max", ["g_sig_sine"], 0),
        ("4ch 200", CLOSED4, 200),
        ("4ch 1000", CLOSED4, 1000),
        ("4ch 2000", CLOSED4, 2000),
        ("8ch 200", SCAT8, 200),
        ("8ch 1000", SCAT8, 1000),
        ("8ch 5000", TABLE8, 5000),
        ("16ch 200", MIX16, 200),
        ("16ch 500", MIX16, 500),
        ("16ch 1000", MIX16, 1000),
        ("32ch 200", MIX32, 200),
        ("32ch 500", MIX32, 500),
        ("32ch 1000", MIX32, 1000),
    ],
}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=str(ROOT / "live_watch_history.db"))
    parser.add_argument("--preset", choices=sorted(PRESETS), default="core")
    parser.add_argument("--seconds", type=float, default=5.0)
    parser.add_argument("--warmup", type=float, default=1.0)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--stability-seconds", type=float, default=30.0)
    parser.add_argument("--filter", default="")
    parser.add_argument("--json", default="")
    parser.add_argument("--stats-dir", default=str(ROOT / "artifacts" / "perf_opt" / "stats"))
    parser.add_argument(
        "--rust-stats", action="store_true",
        help="Enable Rust diagnostic histograms/JSON (adds measurable CPU overhead)",
    )
    parser.add_argument("--stall-ms", type=int, default=0)
    parser.add_argument("--stall-after", type=float, default=1.0)
    parser.add_argument(
        "--speed", type=int, default=0,
        help="Override SWD clock kHz for this run only (does not modify saved config)",
    )
    parser.add_argument(
        "--dual-session", action="store_true",
        help="Keep an idle parent J-Link link open (legacy benchmark harness)",
    )
    args = parser.parse_args()

    app = QCoreApplication.instance() or QCoreApplication([])
    config = load_config(args.db)
    if args.speed > 0:
        config.adapter_speed_khz = int(args.speed)
    database = core.ElfDatabase()
    database.load(config.elf_path)
    os.makedirs(args.stats_dir, exist_ok=True)

    parent_link = None
    if args.dual_session:
        import pylink
        dll = core.jlink_dll_path(config.jlink_dll_dir)
        parent_link = pylink.JLink(lib=pylink.library.Library(dllpath=dll))
        parent_link.open()
        parent_link.set_tif(pylink.enums.JLinkInterfaces.SWD)
        parent_link.connect(
            config.jlink_connect_device or config.jlink_device,
            speed=int(getattr(config, "adapter_speed_khz", 0) or 4000),
        )

    cases = PRESETS[args.preset]
    if args.filter:
        cases = [case for case in cases if args.filter.lower() in case[0].lower()]
    payload = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "mode": "dual-session-legacy" if args.dual_session else "single-session-rust-native",
        "elf": os.path.abspath(config.elf_path),
        "adapter_speed_khz": int(getattr(config, "adapter_speed_khz", 0) or 0),
        "engine": native_engine_info(),
        "preset": args.preset,
        "seconds": args.seconds,
        "repeats": args.repeats,
        "cases": [],
    }
    for repeat in range(max(1, args.repeats)):
        for name, names, target_hz in cases:
            seconds = (
                args.stability_seconds
                if args.preset == "stability" and args.seconds == 5.0
                else args.seconds
            )
            case_name = name if args.repeats == 1 else f"{name} #{repeat + 1}"
            print(f"RUN {case_name} ({args.seconds if args.preset != 'stability' else seconds:.1f}s)",
                  flush=True)
            result = run_case(
                app, config, database,
                args.stats_dir if args.rust_stats else None,
                case_name, names,
                target_hz, seconds, args.warmup,
                link=parent_link, stall_ms=args.stall_ms,
                stall_after=args.stall_after,
            )
            payload["cases"].append(result)
            intervals = result.get("intervals", {})
            print(
                f"  hz={result['actual_hz']} target={target_hz} "
                f"p50={intervals.get('p50_ms')} p99={intervals.get('p99_ms')} "
                f"max={intervals.get('max_ms')} cpu={result.get('cpu_percent_single_core')}% "
                f"lost={len(result.get('lost', []))} engine={result.get('engine')}",
                flush=True,
            )
    if parent_link is not None:
        try:
            parent_link.close()
        except Exception:
            pass
    output = args.json or str(
        ROOT / "artifacts" / "perf_opt" / f"benchmark_{args.preset}_latest.json"
    )
    Path(output).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"JSON: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
