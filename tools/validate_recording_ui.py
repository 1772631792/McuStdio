"""Offline Qt smoke test for live snapshots, replay, recording identity and gaps."""
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np
from PyQt6.QtWidgets import QApplication
from PyQt6.QtCore import QThreadPool
from mcu_studio import core, ui
from mcu_studio.history_recording import RawHistoryReader
from mcu_studio.ui_parts.recording_browser import RecordingBrowser
from mcu_studio.ui_parts.window.plot import _plot_envelope, _render_segments, _mark_raw_gaps
from mcu_studio.workers import HistoryQueryWorker, CsvExportPrepareWorker
from validate_history_recording import write_raw


def check_live(window, until, speed):
    """Opt-in read-only smoke test with an isolated DB and a real Rust worker."""
    import threading
    import benchmark_perf_matrix as bm
    from mcu_studio.workers import HighSpeedSamplingWorker

    config = bm.load_config(str(Path(__file__).resolve().parents[1] / "live_watch_history.db"))
    config.adapter_speed_khz = speed
    elf = core.ElfDatabase()
    elf.load(config.elf_path)
    name = "g_sig_sine"
    address, _ = elf.resolve(name)
    window.config.adapter_speed_khz = speed
    window.config.elf_path = config.elf_path
    window.ch_paths = [name]
    window.ch_time_stamps = [core.SampleBuffer()]
    window.ch_buffers = [core.SampleBuffer()]
    window.plot_active_paths[0] = [name]
    channels = {0: (hex(address), "float", name)}
    path = window._begin_raw_recording(channels, 8000)
    worker = HighSpeedSamplingWorker(config, channels, 1 / 8000, bm._SingleSessionLink(),
                                     elf, threading.RLock(), record_path=path)
    window.worker = worker
    worker.data_received.connect(lambda batch: window._handle_sampling_batch(worker, batch))
    worker.start()
    try:
        until(lambda: len(window.ch_buffers[0]) > 1500)
        window.update_plot_canvas(force=True)
        assert name in window.plot_curves_dict[0]
        window.btn_freeze.click()
        assert window.is_frozen
        previous = len(window.ch_buffers[0])
        until(lambda: len(window.ch_buffers[0]) > previous + 1200)
        browser = RecordingBrowser(window)
        browser.show()
        until(lambda: browser.line.xData is not None)
        assert browser.files.currentData() == path
        assert len(browser.line.xData) > 200
        browser.close()
        window.btn_freeze.click()
        window.update_plot_canvas(force=True)
        if speed == 4000:
            window.close()
            until(lambda: window.worker is None)
            assert not worker.isRunning()
            print("PASS title-bar close drains recording")
    finally:
        window.stop_sampling_thread()
    info = RawHistoryReader(path).summary(verify_crc=True)
    assert info["verified"] and info["sample_count"] >= previous + 1200
    print("PASS live Qt pause, active replay and final count", speed, info["sample_count"])


def main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", type=int, choices=[4000, 8000])
    args = parser.parse_args()
    app = QApplication.instance() or QApplication([])

    def until(predicate):
        deadline = time.monotonic() + 4
        while not predicate():
            app.processEvents()
            time.sleep(0.01)
            if time.monotonic() > deadline:
                raise AssertionError("Qt event timed out")

    with tempfile.TemporaryDirectory() as tmp, patch.object(core, "application_data_dir", lambda: Path(tmp)):
        db = core.LiveWatchDB()
        config = core.ProjectConfig()
        config.backend_mode = "JLINK"
        window = ui.MCUStudioWindow(config, db)
        window.show()
        try:
            until(lambda: window.initial_workspace_loaded)
            if args.live:
                check_live(window, until, args.live)
                return
            window.btn_freeze.click()
            assert window.is_frozen
            window._plot_view_state(0).update(follow=False, end=12)
            paths = []
            for j in range(2):
                path = window._begin_raw_recording({0: ("0x20000000", "float", "test")}, 1000)
                assert path and path not in paths
                paths.append(path)
                rows = [(k, window.start_time + j + k / 1000, [float(k + j * 100)]) for k in range(100)]
                write_raw(path, ["test"], [(0, rows)], start_wall=window.start_time + j,
                          complete=(j == 0))
                if j == 0:
                    assert window._finalize_raw_recording()["complete"]
            assert window._raw_history_paths() == paths
            print("PASS independent captures and live path", flush=True)
            results = []
            worker = HistoryQueryWorker(db.path, db.active_profile_id, window.history_session_id,
                                        ["test"], 0, 1300, raw_path=paths)
            worker.result_ready.connect(lambda _, data, err: results.append((data, err)))
            worker.run()
            data, err = results[0]
            assert not err, err
            x, y = data["test"]
            assert np.isnan(y).sum() == 1 and list(y[np.isfinite(y)]) == list(range(200))
            assert np.isnan(_render_segments(x, y, 4096, 10)[1]).sum() == 1
            prepared = []
            job = CsvExportPrepareWorker(db.path, db.active_profile_id, window.history_session_id,
                                         [(0, "test", [])], raw_path=paths)
            job.ready_signal.connect(lambda *args: prepared.append(args))
            job.run()
            assert len(prepared[0][0][0][2]) == 200, prepared
            print("PASS full-rate history and CSV across stop/restart", flush=True)
            snap = RawHistoryReader(path)
            write_raw(path, ["test"], [(0, rows), (100, [(100, window.start_time + 1.1, [200.0])])],
                      start_wall=window.start_time + 1)
            assert len(snap.read_variable("test")) == 100
            assert window._finalize_raw_recording()["sample_count"] == 101
            dialog = RecordingBrowser(window)
            dialog.show()
            until(lambda: dialog.line.xData is not None)
            assert dialog.files.count() == 2 and max(dialog.line.yData) == 200
            dialog.files.setCurrentIndex(1)
            until(lambda: dialog.line.xData is not None)
            assert min(dialog.line.yData) == 0
            dialog.graph.setXRange(20.1, 29.9, padding=0)
            until(lambda: len(dialog.line.xData) == 9)
            assert list(dialog.line.yData) == list(range(21, 30))
            dialog.open_file(paths[1])
            until(lambda: dialog.line.xData is not None)
            assert max(dialog.line.yData) == 200
            dialog.close()
            window.btn_freeze.click()
            assert not window.is_frozen and window._plot_view_state(0)["follow"]
            print("PASS pause, zoom, switch, reopen, resume", flush=True)
            x = np.arange(1024)
            y = np.zeros(1024)
            y[2], y[3] = 100, -100
            a, b = _plot_envelope(x, y, 16, fast=True)[:2]
            assert list(a[b != 0]) == [2, 3] and list(b[b != 0]) == [100, -100]
            print("PASS exact dense spike timing", flush=True)
            for period in (0.25, 1.0, 5.0, 20.0):
                raw = np.arange(100, dtype=float) * period
                buf = core.SampleBuffer(raw)
                values = np.sin(raw)
                assert _mark_raw_gaps(raw, values, buf, 100)[0] is raw
                raw[50:] += 13.0 if period < 10 else 60
                xx, yy = _mark_raw_gaps(raw, values, core.SampleBuffer(raw), 100)
                assert np.isnan(yy[50]) and np.array_equal(xx[np.isfinite(yy)], raw)
                assert np.array_equal(yy[np.isfinite(yy)], values)
            print("PASS live display splits long gaps without altering samples", flush=True)
            from mcu_studio.workers import HighSpeedSamplingWorker
            from types import SimpleNamespace
            stub = SimpleNamespace(record_paths=[path], record_path=path)
            next_path = HighSpeedSamplingWorker._next_record_path(stub)
            assert next_path != path and RawHistoryReader(path).summary()["sample_count"] == 101
            print("PASS sampler restart preserves prior segment", flush=True)
        finally:
            QThreadPool.globalInstance().waitForDone()
            # The offscreen title-bar path does not call os._exit. Close the
            # SQLite and write workers explicitly before deleting the test DB.
            window._closing_for_config = True
            window.history_writer.stop(wait_ms=2000)
            window.variable_write_worker.stop(wait_ms=1000)
            window.close()
            app.processEvents()
            db.conn.close()


if __name__ == "__main__":
    main()
