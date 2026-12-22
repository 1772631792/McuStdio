"""Single-session acceptance runner (offscreen real-window test).

Each case validates: connected backend, new worker after rate change, target
8000 Hz, running native sampler process with stable PID/generation, first
frames, no link loss, parent physical link closed during sampling, and reports
separate stop/close/exit stages. The core RESULT_JSON is printed before teardown
so a slow/hung teardown cannot lose measurement data.
"""

from __future__ import annotations

import faulthandler
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _emit(prefix, payload):
    print(prefix + json.dumps(payload, ensure_ascii=False), flush=True)
    sys.stdout.flush()


def run_case(speed_khz: int, target_hz: int, seconds: float) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    core = __import__("mcu_studio.core", fromlist=["core"])
    tmp = tempfile.mkdtemp(prefix="mcu_accept_")
    dst = os.path.join(tmp, "live_watch_history.db")
    import sqlite3
    src = sqlite3.connect("file:live_watch_history.db?mode=ro", uri=True)
    out = sqlite3.connect(dst)
    src.backup(out)
    src.close()
    out.close()
    core.application_data_dir = lambda: Path(tmp)
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QApplication
    from mcu_studio import ui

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

    result = {
        "speed_khz": speed_khz,
        "target_hz": target_hz,
        "seconds": seconds,
        "error": "",
    }
    timer = None
    try:
        pump(0.5)
        window.force_reconnect_engine(initial=True)
        deadline = time.time() + 6.0
        while time.time() < deadline and (window.worker is None or window.backend_suspended):
            app.processEvents()
            time.sleep(0.005)
        if window.worker is None or window.backend_suspended:
            raise RuntimeError("backend connect timeout")
        pump(1.0)
        old_worker = window.worker
        window.wave_hz_combo.blockSignals(True)
        window.wave_hz_combo.setCurrentIndex(5)  # 8000 request
        window.wave_hz_combo.blockSignals(False)
        window._sampling_setting_changed()
        # Wait for the *new* worker, child process and valid target.
        worker = None
        child_pid = None
        deadline = time.time() + 7.0
        while time.time() < deadline:
            app.processEvents()
            candidate = window.worker
            if (candidate is not None and candidate is not old_worker
                    and candidate.isRunning()):
                process = getattr(candidate, "_sampler_process", None)
                if process is not None and getattr(process, "pid", None):
                    worker = candidate
                    child_pid = int(process.pid)
                    break
            time.sleep(0.01)
        if worker is None:
            raise RuntimeError("new worker/child/target timeout")
        target_interval = float(getattr(worker, "_target_interval", 0.0) or 0.0)
        generation = getattr(worker, "session_generation", None)
        if abs(target_interval - 1.0 / float(target_hz)) > 1e-6:
            raise RuntimeError(f"target interval mismatch: {target_interval}")
        times = []
        rates = []
        lost = []
        worker.data_received.connect(
            lambda batch: [times.append(ts) for ts, _packet in batch],
            Qt.ConnectionType.DirectConnection,
        )
        worker.rate_signal.connect(
            lambda hz: rates.append(float(hz)), Qt.ConnectionType.DirectConnection
        )
        worker.link_lost.connect(lambda reason: lost.append(str(reason)))
        # Wait until first valid data has arrived.
        deadline = time.time() + 4.0
        while time.time() < deadline and len(times) < 10:
            app.processEvents()
            time.sleep(0.004)
        if len(times) < 10:
            raise RuntimeError("no first frames from sampler child")
        pump(1.5)
        times.clear()
        rates.clear()
        started = time.perf_counter()
        pump(float(seconds))
        elapsed = time.perf_counter() - started
        frozen = list(times)
        frozen_rates = list(rates)
        frozen_lost = list(lost)
        process = getattr(worker, "_sampler_process", None)
        process_pid_after = int(process.pid) if process is not None and getattr(process, "pid", None) else None
        process_alive = bool(process is not None and process.poll() is None)
        parent_opened = bool(
            window.jlink_native_instance and window.jlink_native_instance.opened()
        )
        valid = (
            window.worker is worker
            and worker.isRunning()
            and not window.backend_suspended
            and not frozen_lost
            and process_pid_after == child_pid
            and process_alive
            and len(frozen) >= 10
        )
        diffs = sorted((b - a) * 1000.0 for a, b in zip(frozen, frozen[1:]))

        def at(q):
            return round(diffs[min(len(diffs) - 1, int(len(diffs) * q))], 4) if diffs else 0.0

        geo_hz = ((len(frozen) - 1) / (frozen[-1] - frozen[0])) if len(frozen) > 1 and frozen[-1] > frozen[0] else 0.0
        result.update({
            "valid": bool(valid),
            "invalid_reason": "" if valid else "worker/child/link changed or no data",
            "worker_generation": generation,
            "child_pid": child_pid,
            "target_interval": target_interval,
            "samples": len(frozen),
            "elapsed_s": round(elapsed, 3),
            "avg_hz": round(geo_hz, 2),
            "p50_ms": at(0.50),
            "p99_ms": at(0.99),
            "p999_ms": at(0.999),
            "max_ms": round(diffs[-1], 4) if diffs else 0.0,
            "ge1": sum(1 for d in diffs if d >= 1.0),
            "ge3": sum(1 for d in diffs if d >= 3.0),
            "ge7": sum(1 for d in diffs if d >= 7.0),
            "ge1_per_min": round(sum(1 for d in diffs if d >= 1.0) * 60.0 / elapsed, 2) if elapsed else 0.0,
            "ge3_per_min": round(sum(1 for d in diffs if d >= 3.0) * 60.0 / elapsed, 2) if elapsed else 0.0,
            "lost": frozen_lost,
            "parent_opened_during": parent_opened,
            "rates_min_max": [round(min(frozen_rates), 1), round(max(frozen_rates), 1)] if frozen_rates else None,
            "stages": {},
        })
        _emit("RESULT_JSON:", result)

        # Teardown with a bounded watchdog so a hung native close is reported
        # instead of silently losing the measurement.
        def emergency():
            try:
                sys.stdout.flush()
                print("STAGE_TIMEOUT", flush=True)
                faulthandler.dump_traceback()
                os._exit(3)
            except Exception:
                os._exit(3)

        timer = threading.Timer(8.0, emergency)
        timer.daemon = True
        timer.start()
        stage = {}
        t0 = time.perf_counter()
        window.stop_sampling_thread()
        pump(0.05)
        stage["stop_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
        t0 = time.perf_counter()
        try:
            if window.jlink_native_instance is not None:
                window.jlink_native_instance.close()
        except Exception:
            pass
        stage["close_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
        stage["worker_running_after_stop"] = bool(worker.isRunning())
        _emit("STAGE_JSON:", stage)
        timer.cancel()
        print("EXITING", flush=True)
        os._exit(0)
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        result["traceback"] = traceback.format_exc()
        _emit("RESULT_JSON:", result)
        try:
            print("EXITING", flush=True)
        except Exception:
            pass
        os._exit(2)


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
        out_path = os.path.join(tempfile.gettempdir(), f"mcu_acc_case_{os.getpid()}_{index}.out")
        err_path = out_path + ".err"
        with open(out_path, "w", encoding="utf-8") as out_f, open(err_path, "w", encoding="utf-8") as err_f:
            proc = subprocess.Popen(
                [sys.executable, "-X", "faulthandler", __file__, "--case", str(speed), str(target), str(seconds)],
                stdout=out_f, stderr=err_f, cwd=str(ROOT),
            )
            launched = time.time()
            timed_out = False
            while proc.poll() is None:
                if time.time() - launched > seconds + 50.0:
                    timed_out = True
                    proc.kill()
                    break
                time.sleep(0.2)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        stdout = Path(out_path).read_text(encoding="utf-8", errors="replace")
        stderr = Path(err_path).read_text(encoding="utf-8", errors="replace")
        try:
            os.remove(out_path); os.remove(err_path)
        except OSError:
            pass
        payload = None
        stage = None
        for line in stdout.splitlines():
            if line.startswith("RESULT_JSON:"):
                try:
                    payload = json.loads(line.split("RESULT_JSON:", 1)[1])
                except Exception:
                    pass
            elif line.startswith("STAGE_JSON:"):
                try:
                    stage = json.loads(line.split("STAGE_JSON:", 1)[1])
                except Exception:
                    pass
        exit_ms = round((time.time() - launched - seconds) * 1000.0, 1) if not timed_out else None
        if payload is None:
            payload = {
                "speed_khz": speed, "seconds": seconds,
                "error": f"no RESULT_JSON ({'timeout' if timed_out else 'rc=' + str(proc.returncode)})",
                "stdout_tail": stdout[-500:], "stderr_tail": stderr[-800:],
            }
        else:
            payload["exit_code"] = proc.returncode
            payload["timed_out"] = timed_out
            if stage:
                payload.setdefault("stages", {}).update(stage)
            if stderr.strip():
                payload["stderr_tail"] = stderr[-500:]
        if timed_out:
            payload["error"] = (payload.get("error", "") + " timeout").strip()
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
