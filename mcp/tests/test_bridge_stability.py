"""Long-running / high-pressure stability tests for the AI bridge helpers."""

from __future__ import annotations

import csv
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication  # noqa: E402

from mcu_studio import ai_bridge  # noqa: E402


def _create_history_db(path: str) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "CREATE TABLE sample_history ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "profile_id INTEGER NOT NULL, session_id TEXT NOT NULL, "
            "time_ms REAL NOT NULL, variable TEXT NOT NULL, value REAL NOT NULL)"
        )
        connection.execute(
            "CREATE INDEX idx_sample_history_lookup "
            "ON sample_history(profile_id, session_id, variable, time_ms)"
        )
        connection.commit()
    finally:
        connection.close()


def _insert_rows(path: str, rows) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.executemany(
            "INSERT INTO sample_history(profile_id, session_id, time_ms, variable, value) "
            "VALUES (?, ?, ?, ?, ?)",
            rows,
        )
        connection.commit()
    finally:
        connection.close()


class DispatcherStabilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_dispatcher_skips_cancelled_job_and_runs_cleanup(self):
        dispatcher = ai_bridge._Dispatcher()
        called = []
        cleaned = []
        event = threading.Event()
        job = {
            "func": lambda: called.append(1),
            "event": event,
            "cancelled": True,
            "started": False,
            "lock": threading.Lock(),
            "cleanup": lambda payload: cleaned.append(payload),
            "error": None,
        }
        dispatcher._execute(job)
        self.assertEqual(called, [])
        self.assertEqual(len(cleaned), 1)
        self.assertTrue(event.is_set())
        self.assertIn("cancel", job["error"])

    def test_bridge_dispatch_timeout_cancels_before_gui_runs(self):
        with tempfile.TemporaryDirectory() as directory:
            env = {
                "MCU_BRIDGE_REGISTRY": os.path.join(directory, "registry"),
                "MCU_BRIDGE_DISCOVERY": os.path.join(directory, "discovery.json"),
            }
            with mock.patch.dict(os.environ, env):
                bridge = ai_bridge.AiBridge(
                    SimpleNamespace(db=SimpleNamespace(active_profile_id=1))
                )
                called = []
                with self.assertRaises(TimeoutError):
                    bridge.dispatch(lambda: called.append(1), timeout=0.01)
                deadline = time.monotonic() + 1.0
                while bridge._pending and time.monotonic() < deadline:
                    self.app.processEvents()
                    time.sleep(0.005)
                self.assertEqual(called, [])
                self.assertEqual(bridge._pending, {})
                self.assertTrue(bridge._dispatch_slots.acquire(blocking=False))
                bridge._dispatch_slots.release()
                bridge.stop()
                with self.assertRaises(RuntimeError):
                    bridge.dispatch(lambda: None, timeout=1.0)

    def test_bridge_dispatch_runs_normally_when_gui_is_pumping(self):
        with tempfile.TemporaryDirectory() as directory:
            env = {
                "MCU_BRIDGE_REGISTRY": os.path.join(directory, "registry"),
                "MCU_BRIDGE_DISCOVERY": os.path.join(directory, "discovery.json"),
            }
            with mock.patch.dict(os.environ, env):
                bridge = ai_bridge.AiBridge(
                    SimpleNamespace(db=SimpleNamespace(active_profile_id=1))
                )
                result = {}

                def caller():
                    try:
                        result["value"] = bridge.dispatch(lambda: 42, timeout=2.0)
                    except Exception as exc:  # noqa: BLE001
                        result["error"] = exc

                thread = threading.Thread(target=caller, daemon=True)
                thread.start()
                deadline = time.monotonic() + 2.0
                while thread.is_alive() and time.monotonic() < deadline:
                    self.app.processEvents()
                    time.sleep(0.005)
                thread.join(0.2)
                self.assertEqual(result.get("value"), 42, result)


class SampleQueryStabilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp.name, "history.db")
        _create_history_db(self.db_path)

    def tearDown(self):
        self.temp.cleanup()

    def test_latest_rows_are_capped_and_marked_truncated(self):
        _insert_rows(
            self.db_path,
            [
                (1, "s1", float(index), "a", float(index) * 10.0)
                for index in range(30)
            ],
        )
        snapshot = {
            "db_path": self.db_path,
            "profile_id": 1,
            "session_id": "s1",
            "targets": ["a"],
            "memory": {"a": [(100.0, 5.0)]},
            "truncated": False,
        }
        data = ai_bridge._compute_samples(snapshot, None, None, 10)
        self.assertEqual(data["limit"], 10)
        self.assertTrue(data["truncated"])
        self.assertEqual(data["count"], 10)
        self.assertEqual(data["columns"], ["time_ms", "a"])
        self.assertEqual(data["rows"][-1], [100.0, 5.0])
        self.assertEqual(data["rows"][0][0], 21.0)

    def test_time_range_is_filtered_in_sql(self):
        _insert_rows(
            self.db_path,
            [(1, "s1", float(index), "a", float(index)) for index in range(30)],
        )
        snapshot = {
            "db_path": self.db_path,
            "profile_id": 1,
            "session_id": "s1",
            "targets": ["a"],
            "memory": {"a": []},
            "truncated": False,
        }
        data = ai_bridge._compute_samples(snapshot, 12.0, 16.0, 100)
        self.assertFalse(data["truncated"])
        self.assertEqual([row[0] for row in data["rows"]], [12.0, 13.0, 14.0, 15.0, 16.0])

    def test_current_session_without_range_match_does_not_fall_back(self):
        _insert_rows(
            self.db_path,
            [
                (1, "old", 1.0, "a", 1.0),
                (1, "new", 50.0, "a", 50.0),
            ],
        )
        snapshot = {
            "db_path": self.db_path,
            "profile_id": 1,
            "session_id": "new",
            "targets": ["a"],
            "memory": {"a": []},
            "truncated": False,
        }
        data = ai_bridge._compute_samples(snapshot, 0.0, 10.0, 100)
        self.assertEqual(data["rows"], [])

    def test_missing_current_session_falls_back_to_latest_session(self):
        _insert_rows(
            self.db_path,
            [(1, "old", float(index), "a", float(index)) for index in range(1, 4)],
        )
        snapshot = {
            "db_path": self.db_path,
            "profile_id": 1,
            "session_id": "new-empty",
            "targets": ["a"],
            "memory": {"a": []},
            "truncated": False,
        }
        data = ai_bridge._compute_samples(snapshot, None, None, 2)
        self.assertTrue(data["truncated"])
        self.assertEqual([row[0] for row in data["rows"]], [2.0, 3.0])


class ExportStabilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp.name, "history.db")
        _create_history_db(self.db_path)
        _insert_rows(
            self.db_path,
            [
                (1, "s1", float(index), "a", float(index) * 2.0)
                for index in range(5)
            ],
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_export_merges_memory_and_db_atomically(self):
        target = os.path.join(self.temp.name, "out", "run.csv")
        snapshot = {
            "db_path": self.db_path,
            "profile_id": 1,
            "session_id": "s1",
            "targets": [(0, "a")],
            "memory": {"a": [(5.0, 99.0)]},
            "since_ms": None,
            "until_ms": None,
        }
        result = ai_bridge._run_export_csv(snapshot, target)
        self.assertEqual(result["rows"], 6)
        with open(target, encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.reader(handle))
        self.assertEqual(rows[0], ["time_ms", "a"])
        self.assertEqual(rows[-1], ["5.0", "99.0"])

    def test_export_row_limit_rejects_oversized_export(self):
        target = os.path.join(self.temp.name, "too_big.csv")
        snapshot = {
            "db_path": "",
            "profile_id": 1,
            "session_id": "s1",
            "targets": [(0, "a")],
            "memory": {"a": [(float(index), float(index)) for index in range(6)]},
            "since_ms": None,
            "until_ms": None,
        }
        with mock.patch.object(ai_bridge, "MAX_EXPORT_ROWS", 5):
            with self.assertRaises(ValueError):
                ai_bridge._run_export_csv(snapshot, target)
        self.assertFalse(os.path.exists(target))
        leftovers = [name for name in os.listdir(self.temp.name) if name.endswith(".tmp")]
        self.assertEqual(leftovers, [])


class ClearHistoryStabilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp.name, "history.db")
        _create_history_db(self.db_path)
        _insert_rows(
            self.db_path,
            [
                (1, "s1", 1.0, "a", 1.0),
                (1, "s1", 2.0, "a", 2.0),
                (2, "s1", 3.0, "a", 3.0),
            ],
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_background_clear_helpers_lifecycle(self):
        class StubLabel:
            def __init__(self):
                self.text = ""
                self.tooltip = ""

            def setText(self, text):
                self.text = text

            def setToolTip(self, text):
                self.tooltip = text

        class StubWriter:
            def __init__(self):
                self.stopped = False

            def stop(self, wait_ms=0):
                self.stopped = True

        class StubWindow:
            def __init__(self, db_path):
                self.db = SimpleNamespace(path=db_path, active_profile_id=1)
                self.history_writer = StubWriter()
                self.lbl_status_text = StubLabel()
                self._history_clear_in_progress = False
                self._closing_for_config = False
                self.live_cleared = False
                self.writer_started = False

            def clear_live_sample_cache(self):
                self.live_cleared = True

            def _start_history_writer(self):
                self.writer_started = True

        window = StubWindow(self.db_path)
        snapshot = ai_bridge._begin_clear_history(window)
        self.assertTrue(window.live_cleared)
        self.assertTrue(window.history_writer.stopped)
        self.assertTrue(window._history_clear_in_progress)
        with self.assertRaises(RuntimeError):
            ai_bridge._begin_clear_history(window)

        removed = ai_bridge._clear_history_rows(snapshot["db_path"], snapshot["profile_id"])
        self.assertEqual(removed, 2)
        connection = sqlite3.connect(self.db_path)
        try:
            remaining = connection.execute(
                "SELECT profile_id FROM sample_history"
            ).fetchall()
        finally:
            connection.close()
        self.assertEqual(remaining, [(2,)])

        outcome = ai_bridge._finish_clear_history(window, removed, "")
        self.assertFalse(window._history_clear_in_progress)
        self.assertTrue(window.writer_started)
        self.assertEqual(outcome["removed"], 2)
        self.assertIn("已清空", window.lbl_status_text.text)

    def test_failed_clear_restores_writer_and_reports_error(self):
        class Window:
            db = SimpleNamespace(path="", active_profile_id=1)
            history_writer = None
            lbl_status_text = None
            _history_clear_in_progress = True
            _closing_for_config = False

            def __init__(self):
                self.started = False

            def _start_history_writer(self):
                self.started = True

        window = Window()
        outcome = ai_bridge._finish_clear_history(window, 0, "disk error")
        self.assertFalse(window._history_clear_in_progress)
        self.assertTrue(window.started)
        self.assertEqual(outcome["error"], "disk error")


if __name__ == "__main__":
    unittest.main()
