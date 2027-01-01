"""Fast offline regression for full-speed raw history and glitch/plot handling.

Covers synthetic constant/sine/triangle/sawtooth/step/spike signals, uneven
timestamps, sequence gaps/duplicates, CRC/footer validation, full CSV export,
pixel envelope preservation of real spikes, and the CSV prepare worker using
the raw file instead of 200 Hz SQLite history.  No J-Link hardware required.
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import struct
import sys
import tempfile
import zlib

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PyQt6.QtCore import QCoreApplication  # noqa: E402

from mcu_studio.history_recording import (  # noqa: E402
    CHUNK_MAGIC, CHUNK_STRUCT, FOOTER_MAGIC, FOOTER_STRUCT,
    HEADER_MAGIC, HEADER_STRUCT, VERSION, RawHistoryReader,
    create_session_metadata, read_sidecar,
)


def write_raw(path, channels, chunks, start_wall=1000.0, target_hz=1000.0,
              qpc_freq=10_000_000, complete=True, crc_override=None):
    """chunks: [(start_seq, [(seq, timestamp, [values...]), ...]), ...]"""
    record_bytes = 16 + len(channels) * 8
    header = HEADER_STRUCT.pack(
        HEADER_MAGIC, VERSION, 64, len(channels), record_bytes, 0,
        start_wall, target_hz, qpc_freq, 0, 0,
    )
    payload_crc = 0
    with open(path, "wb") as handle:
        handle.write(header)
        for start_seq, records in chunks:
            payload = bytearray()
            for seq, timestamp, values in records:
                payload.extend(struct.pack("<Qd", int(seq), float(timestamp)))
                for value in values:
                    payload.extend(struct.pack("<d", float(value)))
            chunk_header = CHUNK_STRUCT.pack(
                CHUNK_MAGIC, len(records), int(start_seq), len(payload), 0
            )
            payload_crc = zlib.crc32(chunk_header, payload_crc)
            payload_crc = zlib.crc32(payload, payload_crc)
            handle.write(chunk_header)
            handle.write(payload)
        if complete:
            footer = FOOTER_STRUCT.pack(
                FOOTER_MAGIC, sum(len(r) for _, r in chunks), 0, 0,
                len(chunks), (payload_crc & 0xFFFFFFFF) if crc_override is None else crc_override, 0
            )
            handle.write(footer)


def build_signals():
    n = 3000
    start = 1000.0
    signals = {
        "const": [42.0] * n,
        "sine": [math.sin(i * 0.02) * 10.0 for i in range(n)],
        "triangle": [4.0 * abs(((i % 200) / 200.0) - 0.5) - 1.0 for i in range(n)],
        "sawtooth": [((i % 200) / 200.0) * 2.0 - 1.0 for i in range(n)],
        "step": [0.0 if i < n // 2 else 10.0 for i in range(n)],
    }
    spike = [math.sin(i * 0.02) for i in range(n)]
    spike[1000] = 1.0e6            # true single-point hardware spike
    spike[1500] = -2.5e6           # true negative extreme
    spike[1501] = 2.5e6            # consecutive true spikes
    signals["spike"] = spike
    # Uneven sampling intervals (jitter + short gap) but strictly increasing.
    timestamps = []
    t = start
    for i in range(n):
        if i == 700:
            t += 0.05  # 50 ms real gap
        elif i % 7 == 0:
            t += 0.0023
        else:
            t += 0.001
        timestamps.append(t)
    return n, start, timestamps, signals


def main():
    app = QCoreApplication.instance() or QCoreApplication([])
    tmp = tempfile.mkdtemp(prefix="raw_hist_test_")
    record_path = os.path.join(tmp, "synthetic.mcraw")
    n, start, timestamps, signals = build_signals()
    channels = [
        {"ch_idx": i, "path": name, "name": name, "type": "float",
         "addr": hex(0x20000000 + i * 4), "width": 4}
        for i, name in enumerate(signals)
    ]
    values_list = []
    for i in range(n):
        values_list.append([signals[name][i] for name in signals])
    records = [(i, timestamps[i], values_list[i]) for i in range(n)]
    chunks = []
    step = 128
    for begin in range(0, n, step):
        part = records[begin:begin + step]
        chunks.append((part[0][0], part))
    create_session_metadata(record_path, "synthetic-session", 1, start, channels, 1000.0, 4000, "synthetic.elf", "0" * 64, "JLINK", "synthetic")
    write_raw(record_path, channels, chunks, start_wall=start)
    checks = []

    def check(name, condition, detail=""):
        checks.append({"name": name, "pass": bool(condition), "detail": detail})
        print(("PASS" if condition else "FAIL"), name, detail)

    reader = RawHistoryReader(record_path)
    summary = reader.summary(verify_crc=True)
    check("raw complete + CRC", summary["complete"] and summary["footer"]["crc_ok"], str(summary["footer"]))
    check("raw sample count", summary["sample_count"] == n, f"{summary['sample_count']}/{n}")
    check("raw seq contiguous", summary["gap_samples"] == 0 and summary["duplicate_samples"] == 0)
    # Constant channel has no distortion and original data untouched.
    const_rows = reader.read_variable("const")
    check("constant has no glitch", len(const_rows) == n and all(v == 42.0 for _, v in const_rows))
    sine_rows = reader.read_variable("sine")
    check("sine preserved", len(sine_rows) == n and max(abs(v - signals["sine"][i]) for i, (_t, v) in enumerate(sine_rows)) == 0.0)
    spike_rows = reader.read_variable("spike")
    check("true spikes preserved", spike_rows[1000][1] == 1.0e6 and spike_rows[1500][1] == -2.5e6 and spike_rows[1501][1] == 2.5e6)
    times = [t for t, _v in sine_rows]
    check("timestamps monotonic",
          all(b > a for a, b in zip(times, times[1:])),
          f"first={times[0]:.3f} last={times[-1]:.3f}")
    gaps = [round(b - a, 6) for a, b in zip(times, times[1:])]
    check("real 50ms gap preserved", gaps[699] == 50.0, str(gaps[699]))

    # Pixel envelope downsample must retain real min/max spikes in time order.
    envelope = reader.envelope_variable("spike", 0.0, (timestamps[-1] - start) * 1000.0, 640)
    env_values = [v for _t, v in envelope]
    env_times = [t for t, _v in envelope]
    check("envelope retains single spike", 1.0e6 in env_values, f"points={len(envelope)}")
    check("envelope retains negative extreme", -2.5e6 in env_values)
    check("envelope retains consecutive spikes", 2.5e6 in env_values)
    check("envelope chronological", all(b >= a for a, b in zip(env_times, env_times[1:])))

    marked = reader.envelope_variable("spike", 0, (timestamps[-1] - start) * 1000, 640,
                                      mark_gaps=True)
    breaks = [t for t, value in marked if math.isnan(value)]
    check("recording splits actual gap before downsampling", len(breaks) == 1
          and (timestamps[699] - start) * 1000 < breaks[0] < (timestamps[700] - start) * 1000)
    check("a sparse display envelope alone does not cause gaps",
          sum(math.isnan(v) for _, v in reader.envelope_variable(
              "sine", 0, 3000, 10, mark_gaps=True)) == 1)

    # Full CSV export: row count and values equal raw samples (no downsampling).
    csv_path = os.path.join(tmp, "export.csv")
    exported = reader.export_csv(csv_path)
    check("CSV export row count full speed", exported == n, f"{exported}/{n}")
    lines = Path(csv_path).read_text(encoding="utf-8").splitlines()
    check("CSV header complete", lines[0].split(",")[0] == "time_ms" and len(lines[0].split(",")) == len(signals) + 1)
    spike_idx = next(i for i, c in enumerate(channels) if c["path"] == "spike")
    row_1000 = lines[1 + 1000].split(",")
    check("CSV contains true spike value", float(row_1000[1 + spike_idx]) == 1.0e6)

    # Sequence gap/duplicate/crc failure detection.
    bad_path = os.path.join(tmp, "bad.mcraw")
    bad_chunks = [
        (0, records[0:100]),
        (110, records[110:200]),   # 10-sample gap + 10-seq overlap? start 110 vs expected 100
    ]
    write_raw(bad_path, channels, bad_chunks, start_wall=start)
    bad_summary = RawHistoryReader(bad_path).summary(verify_crc=True)
    check("sequence gap detected", bad_summary["gap_samples"] == 10 and bad_summary["gap_events"] == 1,
          str(bad_summary["gap_samples"]))
    corrupt_path = os.path.join(tmp, "corrupt.mcraw")
    write_raw(corrupt_path, channels, chunks[:1], start_wall=start, crc_override=0x12345678)
    check("CRC mismatch detected", RawHistoryReader(corrupt_path).summary(verify_crc=True)["footer"]["crc_ok"] is False)
    truncated_path = os.path.join(tmp, "truncated.mcraw")
    write_raw(truncated_path, channels, chunks, start_wall=start, complete=False)
    trunc_summary = RawHistoryReader(truncated_path).summary(verify_crc=True)
    check("missing footer marked incomplete", trunc_summary["complete"] is False and trunc_summary["sample_count"] == n)

    # A valid payload CRC does not prove that the writer got every sample.
    mismatch_path = os.path.join(tmp, "producer-mismatch.mcraw")
    write_raw(mismatch_path, channels, chunks, start_wall=start)
    with open(mismatch_path, "r+b") as stream:
        stream.seek(20)
        stream.write(struct.pack("<I", 1))
        stream.seek(-8, os.SEEK_END)
        stream.write(struct.pack("<Q", n + 1))
    mismatch = RawHistoryReader(mismatch_path).summary(verify_crc=True)
    check("producer mismatch fails despite valid CRC",
          mismatch["footer"]["crc_ok"] and not mismatch["complete"] and not mismatch["verified"])
    check("legacy footer has no invented final count", summary["produced_samples"] is None)

    # CSV prepare worker should use the raw file and return full-rate rows.
    from mcu_studio.workers import CsvExportPrepareWorker
    prepared_result = []
    worker = CsvExportPrepareWorker(
        os.path.join(tmp, "unused.db"), 1, "synthetic-session",
        [(0, "sine", [(0.0, -1.0)])], None, raw_path=record_path,
    )
    worker.ready_signal.connect(lambda snaps, error, warning: prepared_result.append((snaps, error, warning)))
    worker.run()
    snaps, error, warning = prepared_result[-1] if prepared_result else ([], "no callback", "")
    raw_sine = reader.read_variable("sine")
    check("CSV prepare uses raw full-rate rows",
          not error and snaps and len(snaps[0][2]) == len(raw_sine)
          and snaps[0][2][0][1] == raw_sine[0][1] and snaps[0][2][1000][1] == raw_sine[1000][1],
          f"error={error!r} rows={len(snaps[0][2]) if snaps else 0}")

    # HistoryQueryWorker should prefer the raw file and return an envelope
    # that still contains the real hardware spike.
    from mcu_studio.workers import HistoryQueryWorker
    hist_result = []
    hq = HistoryQueryWorker(
        os.path.join(tmp, "unused.db"), 1, "synthetic-session",
        ["spike"], 0.0, (timestamps[-1] - start) * 1000.0, 512, 1,
        raw_path=record_path,
    )
    hq.result_ready.connect(lambda rid, data, err: hist_result.append((rid, data, err)))
    hq.run()
    rid, hdata, herr = hist_result[-1] if hist_result else (0, {}, "no callback")
    check("HistoryQueryWorker uses raw file",
          not herr and "spike" in hdata and len(hdata["spike"][0]) >= 3
          and max(hdata["spike"][1]) >= 2.5e6 and min(hdata["spike"][1]) <= -2.5e6,
          f"err={herr!r} points={len(hdata.get('spike', ([], []))[0]) if 'spike' in hdata else 0}")

    # Verify the raw reader never modifies the source file.
    import hashlib
    before = hashlib.sha256(Path(record_path).read_bytes()).hexdigest()
    reader2 = RawHistoryReader(record_path)
    reader2.summary(verify_crc=True)
    reader2.export_csv(os.path.join(tmp, "export2.csv"))
    after = hashlib.sha256(Path(record_path).read_bytes()).hexdigest()
    check("reading/export never mutates raw file", before == after)

    payload = {"passed": sum(1 for c in checks if c["pass"]),
               "failed": sum(1 for c in checks if not c["pass"]), "checks": checks}
    output = ROOT / "artifacts" / "perf_opt" / "r3_history_regression.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"RESULT {payload['passed']} passed, {payload['failed']} failed -> {output}")
    return 0 if payload["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
