"""Read-only full-speed raw recording verification (4000 / 8000 kHz).

Runs the production worker (single J-Link session, Rust native child with
record_path) on the six required scenarios, then re-opens the raw .mcraw files
to verify completeness, CRC, sequence continuity, CSV export, history envelope
and simple software-artifact checks.  Does not flash/reset/write the target.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import sys
import tempfile
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from PyQt6.QtCore import QCoreApplication, Qt  # noqa: E402

import benchmark_perf_matrix as bm  # noqa: E402
import mcu_studio.core as core  # noqa: E402
from mcu_studio.history_recording import (  # noqa: E402
    RawHistoryReader, create_session_metadata,
)
from mcu_studio import workers  # noqa: E402

SCENARIOS = [
    ("1ch_sine_8k", ["g_sig_sine"], 8000, 30.0),
    ("8ch_table_5k", [f"g_sig_table[{i}]" for i in range(8)], 5000, 30.0),
    ("4ch_closed_2k", ["g_sig_sine", "g_sim_temp", "g_sim_out", "g_sig_noise"], 2000, 40.0),
    ("16ch_mix_1k", bm.MIX16, 1000, 30.0),
    ("16ch_mix_200", bm.MIX16, 200, 20.0),
    ("pipeline_record_review", [f"g_sig_table[{i}]" for i in range(8)], 1000, 30.0),
]


def check_signal_quality(reader, scenario_name):
    """Check known firmware test signals for software-introduced artifacts.

    Never modifies/filters data; only counts finite/range/jump anomalies from
    the authoritative raw file.
    """
    summary = {"non_finite": 0, "out_of_range": 0, "isolated_jumps": 0, "samples_checked": 0}
    limits = {}
    if scenario_name == "1ch_sine_8k":
        limits["g_sig_sine"] = (-105.0, 105.0, 1.5)
    elif scenario_name.startswith("8ch_table") or scenario_name.startswith("pipeline"):
        for index in range(8):
            limits[f"g_sig_table[{index}]"] = (-10.0, 10.0, 2.0)
    elif scenario_name == "4ch_closed_2k" or scenario_name.startswith("16ch_"):
        limits.update({
            "g_sig_sine": (-105.0, 105.0, 1.5),
            "g_sim_temp": (-10.0, 120.0, 2.0),
            "g_sim_out": (-120.0, 120.0, 210.0),
            "g_sig_noise": (-1.5, 1.5, 2.1),
        })
    for channel in reader.channel_defs():
        name = channel.get("path")
        # Counters, square waves and other unbounded signals: check finiteness only.
        lo, hi, jump_limit = limits.get(name, (-math.inf, math.inf, math.inf))
        rows = reader.read_variable(name)
        previous = None
        for _stamp, value in rows:
            summary["samples_checked"] += 1
            if not math.isfinite(value):
                summary["non_finite"] += 1
                continue
            if value < lo or value > hi:
                summary["out_of_range"] += 1
            if previous is not None and abs(value - previous) > jump_limit:
                summary["isolated_jumps"] += 1
            previous = value
    return summary


def run_scenario(app, config, database, stats_dir, name, names, target_hz, seconds,
                 warmup, speed_khz):
    channels = {}
    channels_meta = []
    for index, variable in enumerate(names, start=1):
        address, info = database.resolve(variable)
        type_name = info.get("name") or "float"
        try:
            width = int(info.get("size", 4) or 4)
        except Exception:
            width = 4
        channels[index] = (hex(int(address)), type_name, variable)
        channels_meta.append({
            "ch_idx": index - 1, "path": variable, "name": variable,
            "type": type_name, "addr": hex(int(address)), "width": width,
        })
    rec_dir = Path(tempfile.mkdtemp(prefix="mcraw_bench_"))
    record_path = str(rec_dir / f"{name}_{speed_khz}.mcraw")
    start_time_epoch = time.time()
    elf_path = os.path.abspath(config.elf_path)
    elf_sha = hashlib.sha256(Path(elf_path).read_bytes()).hexdigest()
    create_session_metadata(
        record_path, f"bench-{name}-{speed_khz}", 1, start_time_epoch,
        channels_meta, target_hz, speed_khz, elf_path, elf_sha, "JLINK", "rust-native-v2",
    )
    worker = workers.HighSpeedSamplingWorker(
        config, channels, 1.0 / float(target_hz), bm._SingleSessionLink(),
        database, threading.RLock(), record_path=record_path,
    )
    stamps = []
    lost = []
    warnings = []
    first_frames = []

    def on_data(batch, _worker=worker):
        for stamp, packet in batch:
            stamps.append(stamp)
            if len(first_frames) < 3:
                first_frames.append((stamp, packet))
        try:
            _worker.ack_batch()
        except Exception:
            pass

    worker.data_received.connect(on_data, Qt.ConnectionType.DirectConnection)
    worker.link_lost.connect(lambda reason: lost.append(str(reason)))
    worker.warning_signal.connect(lambda message: warnings.append(str(message)))
    worker.start()
    try:
        bm.pump(app, warmup)
        stamps.clear()
        process = getattr(worker, "_sampler_process", None)
        pid = int(process.pid) if process is not None and getattr(process, "pid", None) else None
        probe = bm.ProcessProbe(pid) if pid else None
        cpu_before = probe.cpu_seconds() if probe else None
        started = time.perf_counter()
        bm.pump(app, seconds)
        elapsed = time.perf_counter() - started
        cpu_after = probe.cpu_seconds() if probe else None
        mem = probe.memory() if probe else None
        if probe:
            probe.close()
        frozen = list(stamps)
        rates = []
        actual_hz = (len(frozen) - 1) / (frozen[-1] - frozen[0]) if len(frozen) > 1 and frozen[-1] > frozen[0] else 0.0
        intervals = bm.interval_summary(frozen)
        integrity_before_stop = worker.integrity_snapshot()
        stopped = worker.stop(2500)
        worker.wait(300)
        app.processEvents()
    finally:
        if worker.isRunning():
            worker.stop(2500)
    integrity = worker.integrity_snapshot()
    if os.path.isfile(record_path):
        reader = RawHistoryReader(record_path)
        summary = reader.summary(verify_crc=True)
        footer = summary.get("footer") or {}
        csv_path = str(rec_dir / f"{name}_{speed_khz}.csv")
        csv_rows = reader.export_csv(csv_path)
        quality = check_signal_quality(reader, name)
        envelope = reader.envelope_variable(
            names[0], 0.0, max(1.0, (summary["last_time"] - start_time_epoch) * 1000.0), 2048
        ) if summary.get("sample_count") else []
        # Re-check export first row matches raw first row.
        csv_match = False
        if csv_rows and os.path.isfile(csv_path):
            with open(csv_path, "r", encoding="utf-8") as handle:
                handle.readline()
                first = handle.readline().strip().split(",")
            raw_first = reader.read_variable(names[0], max_samples=1)
            if first and raw_first:
                try:
                    csv_match = abs(float(first[1]) - float(raw_first[0][1])) < 1e-12
                except (ValueError, IndexError):
                    csv_match = False
        saved = int(summary.get("sample_count", 0))
        produced = summary["produced_samples"]
        foot_saved = int(footer.get("total_samples", 0) or 0)
        foot_dropped = int(footer.get("dropped_samples", 0) or 0)
        completeness = saved / produced * 100.0 if produced else None
        raw_result = {
            "path": record_path,
            "complete": bool(summary.get("complete")),
            "crc_ok": bool(footer.get("crc_ok")),
            "saved_samples": saved,
            "footer_samples": foot_saved,
            "footer_dropped_samples": foot_dropped,
            "footer_dropped_batches": int(footer.get("dropped_batches", 0) or 0),
            "first_seq": summary.get("first_seq"),
            "last_seq_end": summary.get("last_seq_end"),
            "gap_samples": summary.get("gap_samples"),
            "gap_events": summary.get("gap_events"),
            "duplicate_samples": summary.get("duplicate_samples"),
            "chunks": summary.get("chunks"),
            "file_size": summary.get("file_size"),
            "csv_rows": csv_rows,
            "csv_first_row_matches_raw": csv_match,
            "envelope_points": len(envelope),
            "completeness_percent": round(completeness, 4) if completeness is not None else None,
            "producer_final": produced,
            "producer_before_stop": integrity_before_stop.get("rust_produced_count"),
            "verified": summary["verified"] and saved > 0 and saved == csv_rows,
            "signal_quality": quality,
            "start_wall": summary.get("start_wall"),
            "first_time": summary.get("first_time"),
            "last_time": summary.get("last_time"),
            "target_hz": summary.get("target_hz"),
        }
        if saved > 1 and summary.get("last_time") is not None and summary.get("first_time") is not None:
            span = float(summary["last_time"]) - float(summary["first_time"])
            raw_result["saved_hz_from_file_span"] = round((saved - 1) / span, 2) if span > 0 else 0.0
    else:
        raw_result = {"error": "raw recording file was not created"}
    integrity["recorded_count"] = raw_result.get("saved_samples", 0)
    result = {
        "name": name,
        "speed_khz": speed_khz,
        "channels": len(names),
        "target_hz": target_hz,
        "duration_s": seconds,
        "actual_hz": round(actual_hz, 2),
        "saved_hz": raw_result.get("saved_hz_from_file_span"),
        "intervals": intervals,
        "cpu_percent_single_core": round((cpu_after - cpu_before) / elapsed * 100.0, 1)
        if cpu_before is not None and cpu_after is not None and elapsed else None,
        "memory_mb": mem,
        "worker_stopped_cleanly": bool(stopped),
        "lost": lost,
        "warnings": warnings[:3],
        "integrity": integrity,
        "raw": raw_result,
    }
    trace_path = Path(record_path + ".gaps.csv")
    if trace_path.is_file():
        with trace_path.open(newline="", encoding="ascii") as trace:
            result["gap_trace"] = [
                {k: int(v) if k == "seq" else float(v) for k, v in row.items()}
                for row in csv.DictReader(trace)
            ]
    if os.path.isfile(record_path):
        try:
            os.remove(csv_path)
        except Exception:
            pass
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=str(ROOT / "live_watch_history.db"))
    parser.add_argument("--speed", type=int, default=4000, choices=[4000, 8000])
    parser.add_argument("--scale", type=float, default=1.0,
                        help="Scale scenario durations (1.0 = full 180 s requirement)")
    parser.add_argument("--warmup", type=float, default=0.8)
    parser.add_argument("--json", default="")
    parser.add_argument("--case", choices=[item[0] for item in SCENARIOS],
                        help="Limit diagnosis to one scenario")
    parser.add_argument("--trace-gaps", action="store_true",
                        help="Save per-phase timings for cycles >= target period + 2 ms")
    args = parser.parse_args()
    if args.trace_gaps:
        os.environ["MCU_SAMPLER_TRACE_GAPS"] = "1"
    app = QCoreApplication.instance() or QCoreApplication([])
    config = bm.load_config(args.db)
    config.adapter_speed_khz = int(args.speed)
    database = core.ElfDatabase()
    database.load(config.elf_path)
    payload = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "mode": "raw-recording-verification",
        "speed_khz": int(args.speed),
        "scale": args.scale,
        "engine": bm.native_engine_info(),
        "elf": os.path.abspath(config.elf_path),
        "elf_sha256": hashlib.sha256(Path(config.elf_path).read_bytes()).hexdigest(),
        "cases": [],
    }
    for name, names, target_hz, seconds in SCENARIOS:
        if args.case and name != args.case:
            continue
        seconds = max(1.0, seconds * args.scale)
        print(f"RUN speed={args.speed} {name} {seconds:.1f}s", flush=True)
        result = run_scenario(
            app, config, database, None, name, names, target_hz, seconds,
            args.warmup, args.speed,
        )
        payload["cases"].append(result)
        raw = result.get("raw", {})
        print(
            f"  actual_hz={result['actual_hz']} saved_hz={result.get('saved_hz')} "
            f"saved={raw.get('saved_samples')} complete={raw.get('complete')} "
            f"crc={raw.get('crc_ok')} gaps={raw.get('gap_samples')} "
            f"dup={raw.get('duplicate_samples')} ratio={raw.get('completeness_percent')}% "
            f"csv={raw.get('csv_rows')} glitch={raw.get('signal_quality')}",
            flush=True,
        )
    output = args.json or str(
        ROOT / "artifacts" / "perf_opt" / f"r3_raw_recording_{args.speed}.json"
    )
    Path(output).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print("JSON:", output)
    return 0 if all(c["raw"].get("verified") and not c["lost"] for c in payload["cases"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
