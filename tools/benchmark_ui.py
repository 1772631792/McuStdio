"""Automated UI functional smoke test and debug/UI performance benchmark.

Runs offscreen (no window popups), read-only on hardware: it never writes
target memory or flashes.  Use:

    python tools/benchmark_ui.py --json out.json
"""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import mcu_studio.core as core  # noqa: E402

from PyQt6.QtCore import QEventLoop, QPoint, QTimer  # noqa: E402
from PyQt6.QtWidgets import QApplication, QDialog, QFileDialog, QMessageBox  # noqa: E402


def percentile(values, fraction):
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(math.ceil(len(ordered) * fraction)) - 1))
    return float(ordered[index])


def summarize_ms(values):
    if not values:
        return {"avg_ms": 0.0, "max_ms": 0.0, "min_ms": 0.0, "count": 0}
    return {
        "avg_ms": round(sum(values) / len(values) * 1000.0, 3),
        "max_ms": round(max(values) * 1000.0, 3),
        "min_ms": round(min(values) * 1000.0, 3),
        "count": len(values),
    }


def pump_events(app, seconds):
    deadline = time.perf_counter() + seconds
    while time.perf_counter() < deadline:
        app.processEvents()
        time.sleep(0.002)


def wait_until(app, predicate, timeout=10.0, step=0.01):
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(step)
    app.processEvents()
    return bool(predicate())


def event_loop_for(app, seconds):
    loop = QEventLoop()
    QTimer.singleShot(int(seconds * 1000), loop.quit)
    loop.exec()
    app.processEvents()


class Heartbeat:
    """QTimer-based UI responsiveness probe (smaller max gap = smoother)."""

    def __init__(self, app, interval_ms=5):
        self.app = app
        self.interval = interval_ms / 1000.0
        self.timer = QTimer()
        self.timer.setInterval(int(interval_ms))
        self.last = None
        self.gaps = []

    def _tick(self):
        now = time.perf_counter()
        if self.last is not None:
            self.gaps.append(now - self.last)
        self.last = now

    def start(self):
        self.gaps = []
        self.last = time.perf_counter()
        self.timer.timeout.connect(self._tick)
        self.timer.start()

    def stop(self):
        self.timer.stop()
        try:
            self.timer.timeout.disconnect(self._tick)
        except TypeError:
            pass
        now = time.perf_counter()
        if self.last is not None:
            self.gaps.append(now - self.last)
        gaps = list(self.gaps)
        return {
            "samples": len(gaps),
            "avg_ms": round((sum(gaps) / len(gaps)) * 1000.0, 3) if gaps else 0.0,
            "p95_ms": round(percentile(gaps, 0.95) * 1000.0, 3),
            "p99_ms": round(percentile(gaps, 0.99) * 1000.0, 3),
            "max_ms": round(max(gaps) * 1000.0, 3) if gaps else 0.0,
            "over_20ms": sum(1 for g in gaps if g > 0.02),
        }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", default="")
    parser.add_argument("--db", default=str(ROOT / "live_watch_history.db"))
    parser.add_argument("--seconds", type=float, default=4.0)
    parser.add_argument("--rows", type=int, default=200_000)
    args = parser.parse_args()

    report = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "platform": sys.platform,
        "python": sys.version.split()[0],
        "hardware": {"available": False},
        "functional": [],
        "ui_timings_ms": {},
        "ui_responsiveness": {},
        "debug_performance": {},
        "history_operations": {},
        "notes": [],
    }

    def record_check(name, passed, detail="", duration_ms=None):
        item = {
            "name": name,
            "pass": bool(passed),
            "detail": str(detail),
            "duration_ms": round(duration_ms, 3) if duration_ms is not None else None,
        }
        report["functional"].append(item)
        print(("PASS" if passed else "FAIL"), name, detail, flush=True)

    app = QApplication.instance() or QApplication([])

    temp_dir = tempfile.mkdtemp(prefix="mcu_bench_")
    db_path = os.path.join(temp_dir, "live_watch_history.db")
    source_db = os.path.isfile(args.db)
    core.application_data_dir = lambda: Path(temp_dir)
    import mcu_studio.ui as ui  # noqa: E402
    import mcu_studio.ui_parts.widgets as widgets_mod  # noqa: E402
    import mcu_studio.ui_parts.window.workspace as workspace_mod  # noqa: E402
    import mcu_studio.ui_parts.window.plot as plot_mod  # noqa: E402
    import mcu_studio.ui_parts.window.variables as variables_mod  # noqa: E402
    from mcu_studio import workers  # noqa: E402

    db = core.LiveWatchDB()
    report["database"] = {
        "source_config_copied": bool(source_db),
        "path_size_bytes": os.path.getsize(db_path) if os.path.isfile(db_path) else 0,
    }
    # Build a fresh deterministic DB (no pre-existing history) while copying
    # the saved config/watch variables from the source database.
    if source_db:
        try:
            source = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
            try:
                source_profile = 1
                try:
                    row = source.execute(
                        "SELECT id FROM profiles WHERE is_main=1 LIMIT 1"
                    ).fetchone()
                    if row:
                        source_profile = int(row[0])
                except sqlite3.Error:
                    pass
                for key, value in source.execute(
                    "SELECT key, value FROM config_cache WHERE profile_id=?",
                    (source_profile,),
                ):
                    db.cursor.execute(
                        "INSERT OR REPLACE INTO config_cache(profile_id, key, value) "
                        "VALUES (?, ?, ?)",
                        (db.active_profile_id, key, value),
                    )
                for name, v_type, offset, base_var, tab_idx in source.execute(
                    "SELECT name, type, offset, base_var, tab_idx FROM variables WHERE profile_id=?",
                    (source_profile,),
                ):
                    db.cursor.execute(
                        "INSERT OR REPLACE INTO variables(profile_id, name, type, offset, base_var, tab_idx) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (db.active_profile_id, name, v_type, offset, base_var, tab_idx),
                    )
                db.conn.commit()
                if hasattr(db, "_invalidate_vars_cache"):
                    db._invalidate_vars_cache()
            finally:
                source.close()
        except Exception as exc:  # noqa: BLE001
            report["database"]["copy_error"] = str(exc)

    # ---------- Login configuration dialog ----------
    t0 = time.perf_counter()
    login = ui.LoginConfigDialog(db)
    login_ms = (time.perf_counter() - t0) * 1000.0
    t0 = time.perf_counter()
    login.show()
    app.processEvents()
    login_show_ms = (time.perf_counter() - t0) * 1000.0
    report["ui_timings_ms"]["login_construct"] = round(login_ms, 3)
    report["ui_timings_ms"]["login_show"] = round(login_show_ms, 3)
    record_check(
        "登录配置窗口加载",
        hasattr(login, "reset_after_flash_checkbox")
        and login.reset_after_flash_checkbox.isChecked()
        and login.adapter_speed_combo.count() >= 5,
        "默认勾选烧录后复位、适配器速度档位完整",
        login_ms + login_show_ms,
    )
    login.close()
    login.deleteLater()
    app.processEvents()

    # ---------- Workspace startup ----------
    config = core.ProjectConfig()
    for key in (
        "elf_path", "backend_mode", "jlink_dll_dir", "jlink_device",
        "jlink_connect_device", "openocd_exe", "interface", "target",
        "theme_mode",
    ):
        value = db.get_config(key, "")
        if value and hasattr(config, key):
            setattr(config, key, value)
    config.adapter_speed_khz = int(db.get_config("adapter_speed_khz", "0") or 0)
    config.reset_after_flash = db.get_config("reset_after_flash", "1") != "0"

    # Cold ELF parse benchmark (separate instance).
    t0 = time.perf_counter()
    parsed_db = core.ElfDatabase()
    try:
        parsed_db.load(config.elf_path)
        elf_ok = True
    except Exception as exc:  # noqa: BLE001
        elf_ok = False
        parsed_db = None
        user_error = str(exc)
    elf_parse_ms = (time.perf_counter() - t0) * 1000.0
    report["debug_performance"]["elf_parse_ms"] = round(elf_parse_ms, 2)
    if elf_ok:
        report["debug_performance"]["elf"] = {
            "variables": len(parsed_db.types),
            "symbols": len(parsed_db.symbols),
            "functions": len(parsed_db.functions),
            "line_entries": len(parsed_db.line_entries),
            "diagnostics": len(parsed_db.diagnostics),
        }
    record_check(
        "ELF/AXF 解析",
        elf_ok and (len(parsed_db.types) > 0 if parsed_db else False),
        f"{len(parsed_db.types) if parsed_db else 0} 变量 / "
        f"{len(parsed_db.functions) if parsed_db else 0} 函数 / "
        f"{len(parsed_db.line_entries) if parsed_db else 0} 行表" if elf_ok else user_error,
        elf_parse_ms,
    )

    t0 = time.perf_counter()
    window = ui.MCUStudioWindow(config, db)
    window_construct_ms = (time.perf_counter() - t0) * 1000.0
    t0 = time.perf_counter()
    window.show()
    workspace_ready = wait_until(app, lambda: getattr(window, "initial_workspace_loaded", False), 10.0)
    workspace_load_ms = (time.perf_counter() - t0) * 1000.0
    report["ui_timings_ms"]["workspace_construct"] = round(window_construct_ms, 3)
    report["ui_timings_ms"]["workspace_show_and_initial_load"] = round(workspace_load_ms, 3)
    record_check(
        "进入工作站并恢复变量树",
        workspace_ready and window.debug_trees[0].topLevelItemCount() > 0,
        f"{window.debug_trees[0].topLevelItemCount()} 行顶层变量",
        workspace_load_ms,
    )

    # Connect physical J-Link when the saved config provides one.
    link = None
    connected = False
    connect_ms = None
    if config.backend_mode == "JLINK" and config.jlink_dll_dir and os.path.isfile(
        core.jlink_dll_path(config.jlink_dll_dir)
    ):
        t0 = time.perf_counter()
        window.force_reconnect_engine(initial=True)
        connected = wait_until(
            app,
            lambda: window.jlink_native_instance is not None
            and not window.backend_suspended
            and bool(window.latest_values),
            timeout=8.0,
        )
        connect_ms = (time.perf_counter() - t0) * 1000.0
        report["hardware"] = {
            "available": bool(connected),
            "backend": config.backend_mode,
            "device": getattr(config, "jlink_device", ""),
            "connect_device": getattr(config, "jlink_connect_device", ""),
            "adapter_speed_khz": config.adapter_speed_khz,
            "connect_to_first_values_ms": round(connect_ms, 2) if connect_ms is not None else None,
        }
        if connected:
            link = window.jlink_native_instance
            try:
                report["hardware"]["probe_firmware"] = getattr(link, "firmware_version", "")
                report["hardware"]["core_id"] = hex(int(link.core_id()))
                report["hardware"]["target_voltage_v"] = round(
                    float(getattr(link.hardware_status, "VTarget", 0.0)) / 1000.0, 3
                )
            except Exception:
                pass
    record_check(
        "连接实物 J-Link 并读取到实时值",
        bool(connected),
        f"连接并出现首个实时值 {connect_ms:.1f} ms" if connect_ms is not None else "未配置硬件路径，跳过",
        connect_ms,
    )

    # Wait for live values to populate tree rows.
    if connected:
        wait_until(
            app,
            lambda: any(
                window.debug_trees[0].topLevelItem(i).text(2) not in ("读取中...", "")
                for i in range(window.debug_trees[0].topLevelItemCount())
            ),
            timeout=4.0,
        )

    # ---------- UI functional smoke ----------
    actions = []

    frozen_before = bool(window.is_frozen)
    window.toggle_freeze()
    app.processEvents()
    ok_freeze = bool(window.is_frozen) != frozen_before and window.btn_freeze.text() in ("暂停", "继续")
    window.toggle_freeze()
    app.processEvents()
    actions.append(("暂停/继续切换", ok_freeze and bool(window.is_frozen) == frozen_before))

    norm_before = bool(window.plot_normalize_enabled)
    window.toggle_plot_normalization(not norm_before)
    app.processEvents()
    ok_norm = bool(window.plot_normalize_enabled) != norm_before
    window.toggle_plot_normalization(norm_before)
    app.processEvents()
    actions.append(("归一化开关", ok_norm))

    measure_before = bool(window.measurement_mode)
    window.toggle_measurement_mode(not measure_before)
    app.processEvents()
    ok_measure = bool(window.measurement_mode) != measure_before
    window.toggle_measurement_mode(measure_before)
    app.processEvents()
    actions.append(("两点测量模式", ok_measure))

    mode_before = window.plot_modes[0]
    window.set_plot_mode(0, "fft")
    app.processEvents()
    ok_fft = window.plot_modes[0] == "fft"
    window.set_plot_mode(0, "time")
    app.processEvents()
    actions.append(("时域/FFT 模式切换", ok_fft and window.plot_modes[0] == mode_before))

    t0 = time.perf_counter()
    window.set_plot_time_window(0, 10)
    app.processEvents()
    time_window_ms = (time.perf_counter() - t0) * 1000.0
    actions.append(("时间窗口切换", window._plot_view_state(0).get("span", 0) > 0))

    t0 = time.perf_counter()
    window.start_canvas_auto_adapt(quiet=True)
    app.processEvents()
    adapt_ms = (time.perf_counter() - t0) * 1000.0
    actions.append(("纵轴适配", True))

    # Context menus (mock menu.exec so nothing blocks offscreen).
    menu_actions = []

    def fake_menu_exec(menu, *a, **k):
        menu_actions.append([action.text() for action in menu.actions() if action.text()])
        return None

    original_menu_exec = widgets_mod.RoundedMenu.exec
    widgets_mod.RoundedMenu.exec = fake_menu_exec
    tree = window.debug_trees[0]
    t0 = time.perf_counter()
    tree_menu_ok = False
    if tree.topLevelItemCount():
        item = tree.topLevelItem(0)
        window.show_context_menu(tree.visualItemRect(item).center())
        tree_menu_ok = bool(menu_actions and any("添加到波形通道" in x for x in menu_actions[-1]))
    tree_menu_ms = (time.perf_counter() - t0) * 1000.0
    actions.append(("变量树右键菜单", tree_menu_ok))

    t0 = time.perf_counter()
    plot_menu_ok = False
    try:
        window.show_plot_context_menu(QPoint(30, 30), 0)
        plot_menu_ok = bool(menu_actions and any("纵轴适配" in x for x in menu_actions[-1]))
    except Exception:
        plot_menu_ok = False
    plot_menu_ms = (time.perf_counter() - t0) * 1000.0
    actions.append(("波形右键菜单", plot_menu_ok))
    widgets_mod.RoundedMenu.exec = original_menu_exec

    # Inline slider / ELF browser / table refresh
    slider_ok = bool(window.inline_slider_widgets)
    actions.append(("内联滑条状态加载", slider_ok))

    t0 = time.perf_counter()
    elf_dialog = ui.ElfVariableDialog(window.elf_db)
    elf_dialog.show()
    app.processEvents()
    elf_browser_ms = (time.perf_counter() - t0) * 1000.0
    ens = elf_dialog.tree.topLevelItemCount()
    elf_dialog.close()
    elf_dialog.deleteLater()
    app.processEvents()
    actions.append(("ELF 变量浏览器打开/列出变量", ens > 0))

    # low_speed_tree_refresh / plot render timings
    refresh_times = []
    for _ in range(80):
        t0 = time.perf_counter()
        window.low_speed_tree_refresh()
        refresh_times.append(time.perf_counter() - t0)
        app.processEvents()
    report["ui_timings_ms"]["tree_refresh"] = summarize_ms(refresh_times)

    render_times = []
    for _ in range(12):
        t0 = time.perf_counter()
        window.update_plot_canvas(force=True)
        render_times.append(time.perf_counter() - t0)
        app.processEvents()
    report["ui_timings_ms"]["plot_render_force"] = summarize_ms(render_times)
    report["ui_timings_ms"]["adapt_single_shot"] = round(adapt_ms, 3)
    report["ui_timings_ms"]["time_window_switch"] = round(time_window_ms, 3)
    report["ui_timings_ms"]["tree_context_menu_build"] = round(tree_menu_ms, 3)
    report["ui_timings_ms"]["plot_context_menu_build"] = round(plot_menu_ms, 3)
    report["ui_timings_ms"]["elf_browser_open"] = round(elf_browser_ms, 3)

    for name, ok in actions:
        record_check(f"UI 功能：{name}", ok)

    # Synthetic batch ingestion timing (2 channels x 200 packets)
    try:
        batch = [(time.time() + i * 0.002, {0: math.sin(i / 10.0), 1: math.cos(i / 10.0)}) for i in range(200)]
        ingest_times = []
        for _ in range(20):
            t0 = time.perf_counter()
            window.handle_high_speed_data(batch)
            ingest_times.append(time.perf_counter() - t0)
        report["ui_timings_ms"]["ingest_200x2_batch"] = summarize_ms(ingest_times)
        actions.append(("波形数据批量进入缓冲", True))
    except Exception as exc:  # noqa: BLE001
        record_check("UI 功能：波形数据批量进入缓冲", False, str(exc))

    # Live UI responsiveness probe during active sampling and timer redraws.
    if connected:
        heartbeat = Heartbeat(app, 5)
        heartbeat.start()
        t0 = time.perf_counter()
        event_loop_for(app, args.seconds)
        report["ui_responsiveness"]["live_sampling_4s"] = heartbeat.stop()
        report["ui_responsiveness"]["live_sampling_4s"]["duration_s"] = round(time.perf_counter() - t0, 2)
        report["debug_performance"]["live_latest_samples"] = {
            key: round(float(value), 4)
            for key, value in list(window.latest_values.items())[:6]
        }

    # ---------- Direct J-Link worker benchmarks ----------
    if connected and link is not None:
        scalars = []
        for name, address in sorted(window.elf_db.symbols.items(), key=lambda kv: kv[1]):
            info = window.elf_db.types.get(name, {})
            if info.get("kind") == "scalar" and 0x20000000 <= address < 0x20001000:
                scalars.append((name, address, info.get("name", "float")))
        selected = scalars[:16]
        report["hardware"]["benchmark_variables"] = [
            {"name": n, "address": hex(a), "type": t} for n, a, t in selected
        ]
        # Raw read latency
        raw_single = []
        for _ in range(100):
            t0 = time.perf_counter()
            link.memory_read32(selected[0][1] & ~3, 1)
            raw_single.append(time.perf_counter() - t0)
        span_start = min(a for _, a, _ in selected) & ~3
        span_words = max(1, (max(a for _, a, _ in selected) + 4 - span_start) // 4)
        raw_block = []
        for _ in range(100):
            t0 = time.perf_counter()
            link.memory_read32(span_start, span_words)
            raw_block.append(time.perf_counter() - t0)
        report["debug_performance"]["jlink_raw_single_word_ms"] = summarize_ms(raw_single)
        report["debug_performance"]["jlink_raw_block_words"] = span_words
        report["debug_performance"]["jlink_raw_block_ms"] = summarize_ms(raw_block)

        # stop live worker before direct worker benchmarks
        window.stop_sampling_thread()
        app.processEvents()

        def bench_wave(target_hz, seconds=1.6):
            channels = {
                idx + 1: (hex(address), typ, name)
                for idx, (name, address, typ) in enumerate(selected)
            }
            worker = workers.HighSpeedSamplingWorker(
                config, channels, 1.0 / target_hz, link, window.elf_db, window.jlink_lock
            )
            counts = [0]
            rates = []
            pacing = []

            def on_data(batch, _w=worker):
                counts[0] += len(batch)
                try:
                    _w.ack_batch()
                except Exception:
                    pass

            worker.data_received.connect(
                on_data, __import__("PyQt6.QtCore", fromlist=["Qt"]).Qt.ConnectionType.DirectConnection
            )
            worker.rate_signal.connect(lambda hz: rates.append(hz))
            worker.pacing_signal.connect(lambda t, e: pacing.append((t, e)))
            started = time.perf_counter()
            worker.start()
            event_loop_for(app, seconds)
            elapsed = time.perf_counter() - started
            worker.stop()
            worker.wait(1000)
            app.processEvents()
            blocks = worker._jlink_blocks_for(
                [(("w", idx + 1), address, 4) for idx, (_n, address, _t) in enumerate(selected)]
            )
            return {
                "target_hz": target_hz,
                "channels": len(selected),
                "jlink_blocks": len(blocks),
                "cycles": counts[0],
                "achieved_hz": round(counts[0] / elapsed, 1),
                "reported_rate_hz": round(rates[-1], 1) if rates else None,
                "pacing_target_effective": (
                    [round(pacing[-1][0], 1), round(pacing[-1][1], 1)] if pacing else None
                ),
            }

        if selected:
            report["debug_performance"]["wave_16ch_200hz"] = bench_wave(200)
            report["debug_performance"]["wave_16ch_1000hz"] = bench_wave(1000)

        # 5 Hz table callback cadence (no waveform channels)
        if selected:
            table_worker = workers.HighSpeedSamplingWorker(
                config, {}, 0.03, link, window.elf_db, window.jlink_lock
            )
            table_times = []
            table_worker.table_signal.connect(
                lambda results, attempted: table_times.append(time.perf_counter())
            )
            address = selected[0][1]
            table_worker.set_table_requests([((address, 4), address, 4)], 0.2)
            started = time.perf_counter()
            table_worker.start()
            event_loop_for(app, 3.1)
            table_worker.stop()
            table_worker.wait(1000)
            app.processEvents()
            deltas = [b - a for a, b in zip(table_times[1:], table_times[2:])]
            report["debug_performance"]["table_5hz"] = {
                "callbacks": len(table_times),
                "avg_interval_ms": round((sum(deltas) / len(deltas)) * 1000.0, 1) if deltas else None,
                "intervals_ms": [round(x * 1000.0, 1) for x in deltas[:6]],
            }

    # ---------- History seeding, CSV export and clear-history responsiveness ----------
    # Stop sampling/link usage before touching history SQLite heavily.
    try:
        window.stop_sampling_thread()
    except Exception:
        pass

    history = window.db
    rows_target = max(1000, int(args.rows))
    time_ms_rows = []
    variables = list(window.ch_paths[:2]) or ["g_cnt_val", "g_cnt_A"]
    values = {}
    try:
        started = time.perf_counter()
        for var in variables:
            values[var] = []
        time_ms = 0.0
        for index in range(rows_target // len(variables)):
            for var in variables:
                values[var].append((float(index) * 10.0, math.sin(index / 40.0)))
        insert_rows = []
        for variable, pairs in values.items():
            for t_value, v_value in pairs:
                insert_rows.append((
                    window.db.active_profile_id, window.history_session_id,
                    t_value, variable, v_value,
                ))
        history.cursor.executemany(
            "INSERT INTO sample_history(profile_id, session_id, time_ms, variable, value) "
            "VALUES (?, ?, ?, ?, ?)",
            insert_rows,
        )
        history.conn.commit()
        history.conn.commit()
        seed_ms = (time.perf_counter() - started) * 1000.0
        total_rows = history.cursor.execute(
            "SELECT COUNT(*) FROM sample_history WHERE profile_id=?",
            (history.active_profile_id,),
        ).fetchone()[0]
        db_size_before = os.path.getsize(db_path)
        report["history_operations"]["seeded_rows"] = int(total_rows)
        report["history_operations"]["seed_time_ms"] = round(seed_ms, 1)
        report["history_operations"]["db_size_before_bytes"] = db_size_before
        record_check(
            "历史数据准备",
            total_rows >= rows_target,
            f"{total_rows} 行 / {db_size_before / 1024 / 1024:.2f} MB",
            seed_ms,
        )
    except Exception as exc:  # noqa: BLE001
        report["history_operations"]["seed_error"] = str(exc)
        record_check("历史数据准备", False, str(exc))

    # Export dialog preparation (cancel before file write) & full CSV export.
    # export_variable_csv now runs SQLite preparation and CSV writing in
    # background QThreads; measure UI call return, total time and heartbeat.
    export_path = os.path.join(temp_dir, "benchmark_export.csv")
    original_qdialog_exec = workspace_mod.QDialog.exec
    original_filedialog = workspace_mod.QFileDialog.getSaveFileName
    original_info = workspace_mod.QMessageBox.information
    original_warning = workspace_mod.QMessageBox.warning

    workspace_mod.QFileDialog.getSaveFileName = staticmethod(
        lambda *a, **k: (export_path, "CSV 文件 (*.csv)")
    )
    workspace_mod.QMessageBox.information = staticmethod(
        lambda *a, **k: workspace_mod.QMessageBox.StandardButton.Ok
    )
    workspace_mod.QMessageBox.warning = staticmethod(
        lambda *a, **k: workspace_mod.QMessageBox.StandardButton.Ok
    )

    def wait_export_idle(timeout=20.0):
        return wait_until(
            app,
            lambda: not getattr(window, "_csv_export_busy", False)
            and getattr(window, "_csv_export_prepare_worker", None) is None
            and getattr(window, "_csv_export_worker", None) is None,
            timeout=timeout,
            step=0.005,
        )

    try:
        # Cancel after preparation: UI call returns immediately, background
        # preparation finishes without creating a file.
        workspace_mod.QDialog.exec = lambda self: workspace_mod.QDialog.DialogCode.Rejected
        heartbeat = Heartbeat(app, 5)
        heartbeat.start()
        t0 = time.perf_counter()
        window.export_variable_csv()
        call_return_ms = (time.perf_counter() - t0) * 1000.0
        finished = wait_export_idle()
        prep_ms = (time.perf_counter() - t0) * 1000.0
        prep_hb = heartbeat.stop()
        report["history_operations"]["csv_export_prepare_cancel_call_ms"] = round(call_return_ms, 2)
        report["history_operations"]["csv_export_prepare_cancel_total_ms"] = round(prep_ms, 1)
        report["history_operations"]["csv_export_prepare_cancel_ui"] = prep_hb
        report["history_operations"]["csv_export_prepare_cancel_finished"] = bool(finished)

        # Full export: dialog auto-accepts, file dialog returns temp path,
        # worker writes CSV in background.
        workspace_mod.QDialog.exec = lambda self: workspace_mod.QDialog.DialogCode.Accepted
        if os.path.isfile(export_path):
            os.remove(export_path)
        heartbeat = Heartbeat(app, 5)
        heartbeat.start()
        t0 = time.perf_counter()
        window.export_variable_csv()
        full_call_return_ms = (time.perf_counter() - t0) * 1000.0
        finished_full = wait_export_idle()
        wait_until(app, lambda: os.path.isfile(export_path), timeout=2.0, step=0.01)
        full_ms = (time.perf_counter() - t0) * 1000.0
        full_hb = heartbeat.stop()
        export_result = {"completed": False}
        if os.path.isfile(export_path):
            with open(export_path, "r", encoding="utf-8-sig", errors="replace") as stream:
                line_count = sum(1 for _ in stream)
            export_result = {
                "completed": True,
                "file_size_bytes": os.path.getsize(export_path),
                "lines": line_count,
            }
        report["history_operations"]["csv_export_full_call_ms"] = round(full_call_return_ms, 2)
        report["history_operations"]["csv_export_full_total_ms"] = round(full_ms, 1)
        report["history_operations"]["csv_export_full_ui"] = full_hb
        report["history_operations"]["csv_export_full_finished"] = bool(finished_full)
        report["history_operations"]["csv_file"] = export_result
        record_check(
            "CSV 后台导出（不阻塞 UI）",
            export_result.get("completed")
            and export_result.get("lines", 0) > 1
            and call_return_ms < 250.0
            and full_call_return_ms < 250.0,
            f"准备阶段调用返回 {call_return_ms:.1f} ms / 总耗时 {prep_ms:.1f} ms；"
            f"完整导出调用返回 {full_call_return_ms:.1f} ms / 总耗时 {full_ms:.1f} ms；"
            f"最大 UI 间隔 {full_hb['max_ms']:.1f} ms；"
            f"文件 {export_result.get('file_size_bytes', 0) / 1024:.0f} KB / "
            f"{export_result.get('lines', 0)} 行",
            full_ms,
        )
    except Exception as exc:  # noqa: BLE001
        record_check("CSV 后台导出", False, str(exc))
    finally:
        workspace_mod.QDialog.exec = original_qdialog_exec
        workspace_mod.QFileDialog.getSaveFileName = original_filedialog
        workspace_mod.QMessageBox.information = original_info
        workspace_mod.QMessageBox.warning = original_warning

    # Clear saved history background response + completion.
    try:
        rows_before = history.cursor.execute(
            "SELECT COUNT(*) FROM sample_history WHERE profile_id=?",
            (history.active_profile_id,),
        ).fetchone()[0]
        heartbeat = Heartbeat(app, 5)
        heartbeat.start()
        t0 = time.perf_counter()
        window.clear_saved_history(confirm=False, notify=True, background=True)
        call_return_ms = (time.perf_counter() - t0) * 1000.0
        finished = wait_until(
            app, lambda: not getattr(window, "_history_clear_in_progress", False), 25.0, 0.01
        )
        total_ms = (time.perf_counter() - t0) * 1000.0
        hb = heartbeat.stop()
        history.conn.commit()
        rows_after = history.cursor.execute(
            "SELECT COUNT(*) FROM sample_history WHERE profile_id=?",
            (history.active_profile_id,),
        ).fetchone()[0]
        history.conn.commit()
        db_size_after = os.path.getsize(db_path)
        report["history_operations"]["clear_history"] = {
            "rows_before": int(rows_before),
            "rows_after": int(rows_after),
            "call_return_ms": round(call_return_ms, 2),
            "total_background_ms": round(total_ms, 1),
            "finished": bool(finished),
            "db_size_after_bytes": db_size_after,
            "heartbeat": hb,
            "status_text": window.lbl_status_text.text(),
            "status_tooltip": window.lbl_status_text.toolTip(),
        }
        record_check(
            "后台清空历史（响应/完成/数据库压缩）",
            finished and rows_after == 0 and call_return_ms < 200.0,
            f"调用返回 {call_return_ms:.1f} ms；后台完成 {total_ms:.1f} ms；"
            f"{rows_before}→{rows_after} 行；DB {db_size_before / 1024 / 1024:.2f}→"
            f"{db_size_after / 1024 / 1024:.2f} MB",
            total_ms,
        )
    except Exception as exc:  # noqa: BLE001
        record_check("后台清空历史", False, str(exc))

    # ---------- finalize ----------
    report["functional_summary"] = {
        "total": len(report["functional"]),
        "passed": sum(1 for item in report["functional"] if item["pass"]),
        "failed": sum(1 for item in report["functional"] if not item["pass"]),
    }
    try:
        window._closing_for_config = True
        window.session_closed.emit("exit")
        window.close()
        app.processEvents()
    except Exception:
        pass
    try:
        db.conn.close()
    except Exception:
        pass

    if args.json:
        with open(args.json, "w", encoding="utf-8") as stream:
            json.dump(report, stream, ensure_ascii=False, indent=2)
    print("\n=== JSON ===")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["functional_summary"]["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
