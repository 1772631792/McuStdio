"""Single-session acceptance runner (offscreen real-window test).

Internal case mode:
    python tools/acceptance_single_session.py --case 4000 8000 60
Parent mode:
    python tools/acceptance_single_session.py
runs 4 MHz x (60,60,120) and 8 MHz x (60,60,60), printing JSON summaries.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def run_case(speed_khz: int, target_hz: int, seconds: float) -> dict:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    import mcu_studio.core as core
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QApplication
    from mcu_studio import ui

    tmp = tempfile.mkdtemp(prefix="mcu_accept_")
    dst = os.path.join(tmp, "live_watch_history.db")
    import sqlite3
    src = sqlite3.connect("file:live_watch_history.db?mode=ro", uri=True)
    out = sqlite3.connect(dst)
    src.backup(out)
    src.close()
    out.close()
    core.application_data_dir = lambda: Path(tmp)
    app = QApplication([])
    db = core.LiveWatchDB()
    cfg = core.ProjectConfig()
    for key in ("elf_path", "backend_mode", "jlink_dll_dir", "jlink_device",
                "jlink_connect_device", "theme_mode"):
        value = db.get_config(key, "")
        if value and hasattr(cfg, key):
            setattr(cfg, key, value)
    cfg.adapter_speed_khz = int(speed_khz)
    db.save_config("adapter_speed_khz", str(int(speed_khz)))
    db.save_config("ai_bridge_enabled", "0")
    window = ui.MCUStudioWindow(cfg, db)
    window.show()

    def pump(sec: float) -> None:
        end = time.time() + sec
        while time.time() < end:
            app.processEvents()
            time.sleep(0.004)

    pump(0.5)
    window.force_reconnect_engine(initial=True)
    deadline = time.time() + 4.0
    while time.time() < deadline and (window.worker is None or window.backend_suspended):
        app.processEvents()
        time.sleep(0.005)
    pump(1.0)
    window.wave_hz_combo.blockSignals(True)
    window.wave_hz_combo.setCurrentIndex(5)  # 8000 request
    window.wave_hz_combo.blockSignals(False)
    window._sampling_setting_changed()
    worker = window.worker
    times = []
    rates = []
    lost = []
    if worker is not None:
        worker.data_received.connect(
            lambda batch: [times.append(ts) for ts, _packet in batch],
            Qt.ConnectionType.DirectConnection,
        )
        worker.rate_signal.connect(
            lambda hz: rates.append(float(hz)), Qt.ConnectionType.DirectConnection
        )
        worker.link_lost.connect(lambda reason: lost.append(str(reason)))
    pump(1.5)
    times.clear()
    rates.clear()
    started = time.perf_counter()
    pump(float(seconds))
    elapsed = time.perf_counter() - started
    during_opened = bool(
        window.jlink_native_instance and window.jlink_native_instance.opened()
    ) if worker is not None else None
    diffs = sorted((b - a) * 1000.0 for a, b in zip(times, times[1:]))
    def at(q):
        return round(diffs[min(len(diffs) - 1, int(len(diffs) * q))], 4) if diffs else 0.0
    result = {
        "speed_khz": speed_khz,
        "target_hz": target_hz,
        "seconds": seconds,
        "samples": len(times),
        "avg_hz": round(len(times) / elapsed, 2) if elapsed > 0 else 0.0,
        "p50_ms": at(0.50),
        "p99_ms": at(0.99),
        "p999_ms": at(0.999),
        "max_ms": round(diffs[-1], 4) if diffs else 0.0,
        "ge1": sum(1 for d in diffs if d >= 1.0),
        "ge3": sum(1 for d in diffs if d >= 3.0),
        "ge7": sum(1 for d in diffs if d >= 7.0),
        "ge1_per_min": round(sum(1 for d in diffs if d >= 1.0) * 60.0 / elapsed, 2) if elapsed else 0.0,
        "ge3_per_min": round(sum(1 for d in diffs if d >= 3.0) * 60.0 / elapsed, 2) if elapsed else 0.0,
        "lost": lost,
        "parent_opened_during": during_opened,
        "rates_min_max": [round(min(rates), 1), round(max(rates), 1)] if rates else None,
    }
    window.stop_sampling_thread()
    pump(0.05)
    try:
        if window.jlink_native_instance is not None:
            window.jlink_native_instance.close()
    except Exception:
        pass
    # Print before local Qt/window objects are torn down by Python scope exit;
    # destroying a Qt window/app outside closeEvent can abort native startup.
    print("RESULT_JSON:" + json.dumps(result), flush=True)
    sys.stdout.flush()
    os._exit(0)


def main() -> int:
    if "--case" in sys.argv:
        idx = sys.argv.index("--case")
        speed = int(sys.argv[idx + 1])
        target = int(sys.argv[idx + 2])
        seconds = float(sys.argv[idx + 3])
        run_case(speed, target, seconds)
        return 0

    cases = [
        (4000, 8000, 60.0),
        (4000, 8000, 60.0),
        (4000, 8000, 120.0),
        (8000, 8000, 60.0),
        (8000, 8000, 60.0),
        (8000, 8000, 60.0),
    ]
    results = []
    for index, (speed, target, seconds) in enumerate(cases, start=1):
        print(f"=== CASE {index}/{len(cases)} speed={speed} target={target} seconds={seconds} ===", flush=True)
        proc = subprocess.Popen(
            [sys.executable, __file__, "--case", str(speed), str(target), str(seconds)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            cwd=str(ROOT),
        )
        try:
            stdout, stderr = proc.communicate(timeout=seconds + 55)
        except subprocess.TimeoutExpired:
            proc.kill()
            stdout, stderr = proc.communicate()
            print("CASE TIMEOUT", index, stderr[-1000:], flush=True)
            results.append({"speed_khz": speed, "seconds": seconds, "error": "timeout"})
            continue
        payload = None
        for line in stdout.splitlines():
            if line.startswith("RESULT_JSON:"):
                payload = json.loads(line.split("RESULT_JSON:", 1)[1])
        if payload is None:
            print("CASE FAILED", index, "rc", proc.returncode, "err", stderr[-1000:], flush=True)
            results.append({"speed_khz": speed, "seconds": seconds, "error": stderr[-500:]})
        else:
            results.append(payload)
            print(json.dumps(payload, ensure_ascii=False), flush=True)
    out_dir = ROOT / "artifacts" / "acceptance_v9"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / "single_session_Acceptance.json"
    out_file.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print("SAVED", out_file, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
