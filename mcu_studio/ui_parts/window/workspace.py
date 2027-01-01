"""Layout, persisted workspace state and saved watch-list synchronisation."""

from ..common import (
    QDialog,
    QFileDialog,
    QFormLayout,
    HistoryClearWorker,
    CsvExportPrepareWorker,
    CsvExportWriteWorker,
    QHBoxLayout,
    QLabel,
    QMutexLocker,
    QPushButton,
    QTimer,
    SampleBuffer,
    SampleHistoryWriter,
    QTreeWidgetItem,
    QVBoxLayout,
    Qt,
    csv,
    json,
    re,
    scalar_size,
    time,
    build_merged_csv_rows,
)
from ..widgets import (
    QCheckBox,
    QComboBox,
    QMessageBox,
)


_HISTORY_CLEAR_WORKERS = set()




class _WindowWorkspaceMixin:
    def handle_layout_changed(self, layout_id):
        self.layout_switching = True
        self.current_layout_id = layout_id
        self.db.save_config("last_layout_id", str(layout_id))

        # Keep plot items alive while changing layout. Clearing and rebuilding
        # them caused a visible pause and also discarded crosshair overlays.
        for i, pw in enumerate(self.plot_widgets):
            should_visible = (i == 0) or (i == 1 and layout_id >= 2) or (i == 2 and layout_id == 3)
            pw.setVisible(should_visible)
            if not should_visible:
                if self.v_lines[i]: self.v_lines[i].setVisible(False)
                if self.h_lines[i]: self.h_lines[i].setVisible(False)
                if self.hover_dots[i]: self.hover_dots[i].setVisible(False)
                if self.hover_labels[i]: self.hover_labels[i].setVisible(False)
        
        container_height = self.plot_splitter.height() or 600
        if layout_id == 1: self.plot_splitter.setSizes([container_height, 0, 0])
        elif layout_id == 2:
            h = container_height // 2
            self.plot_splitter.setSizes([h, h, 0])
        elif layout_id == 3:
            h = container_height // 3
            self.plot_splitter.setSizes([h, h, h])
        self.schedule_workspace_save()
        QTimer.singleShot(0, self._reset_layout_switching_flag)

    def _reset_layout_switching_flag(self):
        self.layout_switching = False
        self.update_plot_canvas()

    def _sampling_setting_changed(self, *_args):
        self.schedule_workspace_save()
        self.restart_sampling_thread()

    def schedule_workspace_save(self):
        if self.workspace_restore_in_progress or not hasattr(self, "workspace_save_timer"):
            return
        self.workspace_save_timer.start()

    def save_workspace_state(self):
        if self.workspace_restore_in_progress or not hasattr(self, "main_splitter"):
            return
        state = {
            "plot_paths": [list(paths) for paths in self.plot_active_paths],
            "plot_y_modes": list(getattr(self, "plot_y_modes", ["auto_full"] * 3)),
            "plot_normalize": bool(getattr(self, "plot_normalize_enabled", False)),
            "main_splitter": self.main_splitter.sizes(),
            "plot_splitter": self.plot_splitter.sizes(),
            "wave_hz_index": self.wave_hz_combo.currentIndex(),
            "custom_hz": self.custom_hz_edit.text().strip(),
            "current_debug_tab": self.tab_widget.currentIndex(),
            "window_size": [
                (self.normalGeometry() if self.isMaximized() else self).width(),
                (self.normalGeometry() if self.isMaximized() else self).height(),
            ],
            "window_maximized": bool(self.isMaximized()),
        }
        self.db.save_config(
            self.WORKSPACE_STATE_KEY,
            json.dumps(state, ensure_ascii=False, separators=(",", ":")),
        )

    @staticmethod
    def _valid_splitter_sizes(value, expected):
        if not isinstance(value, list) or len(value) != expected:
            return None
        try:
            sizes = [max(0, int(item)) for item in value]
        except (TypeError, ValueError):
            return None
        return sizes if any(sizes) else None

    def restore_workspace_state(self):
        try:
            state = json.loads(self.db.get_config(self.WORKSPACE_STATE_KEY, "{}"))
        except (TypeError, ValueError):
            state = {}
        if not isinstance(state, dict):
            state = {}

        hz_index = state.get("wave_hz_index")
        if isinstance(hz_index, int) and 0 <= hz_index < self.wave_hz_combo.count():
            self.wave_hz_combo.blockSignals(True)
            self.wave_hz_combo.setCurrentIndex(hz_index)
            self.wave_hz_combo.blockSignals(False)
        custom_hz = str(state.get("custom_hz", "30"))
        if custom_hz.isdigit() and 1 <= int(custom_hz) <= 8000:
            self.custom_hz_edit.setText(custom_hz)
        self.custom_hz_edit.setEnabled(self.wave_hz_combo.currentIndex() == 0)

        tab_index = state.get("current_debug_tab")
        if isinstance(tab_index, int) and 0 <= tab_index < self.tab_widget.count():
            self.tab_widget.blockSignals(True)
            self.tab_widget.setCurrentIndex(tab_index)
            self.tab_widget.blockSignals(False)

        window_size = state.get("window_size")
        if not getattr(self, "_start_maximized", False) and isinstance(window_size, list) and len(window_size) == 2:
            try:
                width, height = int(window_size[0]), int(window_size[1])
                if width >= 900 and height >= 600:
                    screen = self.screen()
                    if screen is not None:
                        avail = screen.availableGeometry()
                        width = min(width, max(960, avail.width() - 60))
                        height = min(height, max(620, avail.height() - 60))
                    self.resize(width, height)
            except (TypeError, ValueError):
                pass

        main_sizes = self._valid_splitter_sizes(state.get("main_splitter"), 2)
        plot_sizes = self._valid_splitter_sizes(state.get("plot_splitter"), 3)
        if main_sizes:
            total_width = max(720, (self.width() - 12) if self.width() > 200 else 1440)
            positive_sum = sum(main_sizes)
            if positive_sum > 0:
                scaled = [
                    max(1, int(round(size * total_width / positive_sum)))
                    for size in main_sizes
                ]
                if len(scaled) >= 2:
                    scaled[0] = min(max(260, scaled[0]), max(260, total_width - 360))
                    scaled[1] = max(200, total_width - scaled[0])
                self.main_splitter.setSizes(scaled)
        if plot_sizes:
            vertical = self.plot_splitter.orientation() == Qt.Orientation.Vertical
            total = max(360, (self.height() if vertical else self.width()) - 12)
            positive_sum = sum(plot_sizes)
            if positive_sum > 0:
                scaled = [
                    0 if size <= 0 else max(1, int(round(size * total / positive_sum)))
                    for size in plot_sizes
                ]
                self.plot_splitter.setSizes(scaled)

        db_rows = {row[0]: row for row in self.db.get_all_vars()}
        restored_paths = state.get("plot_paths", [[], [], []])
        if not isinstance(restored_paths, list):
            restored_paths = [[], [], []]
        self.plot_active_paths = [[], [], []]
        self.ch_paths = []
        self.ch_types = []
        self.ch_addrs = []
        self.ch_buffers = []
        self.ch_time_stamps = []
        for plot_idx in range(3):
            paths = restored_paths[plot_idx] if plot_idx < len(restored_paths) else []
            if not isinstance(paths, list):
                continue
            for path in paths:
                if not isinstance(path, str) or path in self.plot_active_paths[plot_idx]:
                    continue
                self.plot_active_paths[plot_idx].append(path)
                self._curve_color(path)
        self._rebuild_sampling_channels_from_bindings(db_rows)
        self.refresh_ui_channel_bar()
        saved_y_modes = state.get("plot_y_modes")
        if isinstance(saved_y_modes, list):
            for idx in range(3):
                if idx < len(saved_y_modes) and saved_y_modes[idx] in (
                    "auto_full", "auto_center", "fixed_full", "fixed_center", "free"
                ):
                    self.plot_y_modes[idx] = saved_y_modes[idx]
        normalize = bool(state.get("plot_normalize", False))
        self.plot_normalize_enabled = normalize
        button = getattr(self, "btn_normalize", None)
        if button is not None:
            button.blockSignals(True)
            button.setChecked(normalize)
            button.blockSignals(False)
        self.reset_canvas_adapt_ranges()
        if hasattr(self, "_refresh_plot_status"):
            try:
                self._refresh_plot_status()
            except Exception:
                pass
        if self.ch_paths:
            self.restart_sampling_thread()

    def _rebuild_sampling_channels_from_bindings(self, db_rows=None):
        """Resolve saved plot bindings without discarding temporarily missing ELF variables."""
        if db_rows is None:
            db_rows = {}
            for row in self.db.get_all_vars():
                db_rows.setdefault(row[0], row)

        configured_paths = set(db_rows)
        for plot_idx, paths in enumerate(self.plot_active_paths):
            self.plot_active_paths[plot_idx] = [path for path in paths if path in configured_paths]
            curves = self.plot_curves_dict[plot_idx]
            for path in list(curves):
                if path not in self.plot_active_paths[plot_idx]:
                    try:
                        self.plot_legends[plot_idx].removeItem(path)
                        self.plot_widgets[plot_idx].removeItem(curves[path])
                    except Exception:
                        pass
                    curves.pop(path, None)
                    try: self._remove_plot_band(plot_idx, path)
                    except Exception: pass

        requested_paths = []
        for paths in self.plot_active_paths:
            for path in paths:
                if path not in requested_paths:
                    requested_paths.append(path)

        valid_paths, valid_types, valid_addrs = [], [], []
        for path in requested_paths:
            row = db_rows.get(path)
            if row is None:
                continue
            _name, var_type, offset, base_var, _tab_idx = row
            address = self.resolve_saved_variable_address(path, offset, base_var)
            if address is None:
                continue
            valid_paths.append(path)
            valid_types.append(var_type)
            valid_addrs.append(hex(address))

        self.ch_paths = valid_paths
        self.ch_types = valid_types
        self.ch_addrs = valid_addrs
        self.ch_buffers = [SampleBuffer() for _path in valid_paths]
        self.ch_time_stamps = [SampleBuffer() for _path in valid_paths]

        valid_set = set(valid_paths)
        for curves in self.plot_curves_dict:
            for path, curve in curves.items():
                if path not in valid_set:
                    curve.setData([], [])
        return len(requested_paths) - len(valid_paths)

    def restore_layout_and_type_configs(self):
        try:
            layout_id = int(self.db.get_config("last_layout_id", "1"))
            if layout_id == 1: self.rad_map1.setChecked(True)
            elif layout_id == 2: self.rad_map2.setChecked(True)
            elif layout_id == 3: self.rad_map3.setChecked(True)
            self.handle_layout_changed(layout_id)
            type_idx = int(self.db.get_config("last_input_type_idx", "7"))
            if type_idx < self.input_type.count(): self.input_type.setCurrentIndex(type_idx)
        except: pass

    def load_history_from_db(self, synchronize_elf=True, remove_missing=False):
        if synchronize_elf:
            self.synchronize_saved_variables_with_elf(remove_missing=remove_missing)
        db_vars = self.db.get_all_vars()
        for row in db_vars:
            path, v_type, offset, base_var = row[0], row[1], row[2], row[3]
            t_idx = row[4] if len(row) > 4 else 0
            if not 0 <= t_idx < 3: continue
            if '.' not in path and '[' not in path: self.inject_var_to_tree_ui(path, v_type, t_idx)
        for row in db_vars:
            path, v_type, offset, base_var = row[0], row[1], row[2], row[3]
            t_idx = row[4] if len(row) > 4 else 0
            if '.' in path or '[' in path: self.inject_var_to_tree_ui(path, v_type, t_idx)
        for key in sorted(self.standalone_debug_variables):
            try:
                slot_text, path = key.split(":", 1)
                slot = int(slot_text)
            except (TypeError, ValueError):
                continue
            row = next(
                (item for item in db_vars if int(item[4]) == slot and item[0] == path),
                None,
            )
            if row is not None:
                self.inject_standalone_variable_ui(path, row[1], slot)

    def _save_standalone_debug_variables(self):
        self.db.save_config(
            "standalone_debug_variables_v1",
            json.dumps(sorted(self.standalone_debug_variables), ensure_ascii=False),
        )

    def inject_standalone_variable_ui(self, path, v_type, tab_idx):
        tree = self.debug_trees.get(int(tab_idx))
        if tree is None:
            return
        for index in range(tree.topLevelItemCount()):
            existing = tree.topLevelItem(index)
            if (existing.data(0, Qt.ItemDataRole.UserRole) == path
                    and existing.data(0, int(Qt.ItemDataRole.UserRole) + 1) == "standalone"):
                return
        type_info = self.type_info_for_path(path)
        value_text = "{结构体/数组}" if type_info is not None and not scalar_size(type_info) else "读取中..."
        item = QTreeWidgetItem([path, v_type, value_text])
        item.setData(0, Qt.ItemDataRole.UserRole, path)
        item.setData(0, int(Qt.ItemDataRole.UserRole) + 1, "standalone")
        item.setToolTip(0, "从结构体中拖出的独立变量；可直接右键打开滑动调节")
        tree.addTopLevelItem(item)

    def _rebuild_debug_trees(self):
        self._reset_inline_slider_widgets()
        for tree in self.debug_trees.values():
            tree.clear()
        self.inline_slider_widgets.clear()
        self.inline_slider_contexts.clear()
        self.load_history_from_db(synchronize_elf=False)
        self.restart_sampling_thread()

    def move_debug_variable(self, path, source_slot, target_slot, is_member=False):
        source_slot, target_slot = int(source_slot), int(target_slot)
        rows = self.db.get_all_vars()
        source_rows = [row for row in rows if int(row[4]) == source_slot]
        selected = next((row for row in source_rows if row[0] == path), None)
        if selected is None or target_slot not in self.debug_trees:
            return

        if is_member:
            # A member remains inside its original structure and is copied as
            # an independently tunable top-level watch in the drop target.
            self.db.save_var(path, selected[1], selected[2], selected[3], target_slot)
            self.standalone_debug_variables.add(f"{target_slot}:{path}")
        else:
            root = selected[3] or path
            moving = [
                row for row in source_rows
                if row[3] == root or row[0] == root
                or row[0].startswith(root + ".") or row[0].startswith(root + "[")
            ]
            if source_slot == target_slot:
                return
            for row in moving:
                self.db.save_var(row[0], row[1], row[2], row[3], target_slot)
                self.db.delete_var(row[0], source_slot)
            moved_keys = {
                key for key in self.standalone_debug_variables
                if key.startswith(f"{source_slot}:")
                and key.split(":", 1)[1] in {row[0] for row in moving}
            }
            self.standalone_debug_variables.difference_update(moved_keys)
            self.standalone_debug_variables.update(
                f"{target_slot}:{key.split(':', 1)[1]}" for key in moved_keys
            )
        self._save_standalone_debug_variables()
        self._rebuild_debug_trees()
        self.lbl_status_text.setText(f"已将 {path} 移到{self.debug_titles[target_slot]}")

    def synchronize_saved_variables_with_elf(self, remove_missing=False):
        """Rebuild every named watch from the active ELF for all debug windows."""
        old_rows = self.db.get_all_vars()
        named_roots = {
            (row[3], int(row[4]))
            for row in old_rows
            if row[3] and not row[3].startswith(("0x", "0X"))
        }
        for root, tab_idx in named_roots:
            if root in self.elf_db.types:
                self.db.replace_root_vars(root, tab_idx, self.elf_db.flatten(root))
            elif remove_missing and root not in self.symbol_cache:
                # A successful post-flash/manual parse is authoritative: a
                # missing variable name means the watch no longer exists.
                self.db.replace_root_vars(root, tab_idx, [])
            # File-watcher reloads are non-destructive because they can observe
            # an intermediate ELF while the linker is still replacing it.

    def _start_history_writer(self):
        writer = SampleHistoryWriter(self.db.path, self.db.active_profile_id, self)
        self.history_writer = writer
        writer.error_signal.connect(self._history_write_failed)
        writer.start()

    def clear_live_sample_cache(self):
        """Drop in-memory waveforms/timestamps and restart the relative time base."""
        with QMutexLocker(self.buffer_mutex):
            for index in range(len(self.ch_buffers)):
                self.ch_buffers[index] = SampleBuffer()
                self.ch_time_stamps[index] = SampleBuffer()
        for plot_idx in range(3):
            try:
                self._clear_plot_bands(plot_idx)
            except Exception:
                pass
        self.start_time = time.time()
        self.history_session_id = str(time.time_ns())
        self.history_last_saved_ms = {}
        self.latest_values.clear()
        if hasattr(self, "_clear_plot_undo"):
            try:
                self._clear_plot_undo()
            except Exception:
                pass
        try:
            self.clear_measurements()
        except Exception:
            pass
        try:
            self.reset_canvas_adapt_ranges()
        except Exception:
            pass

    def _history_clear_finished(self, removed, error):
        self._history_clear_in_progress = False
        if not getattr(self, "_closing_for_config", False):
            try:
                self._start_history_writer()
            except Exception as exc:
                error = error or str(exc)
        if error:
            if hasattr(self, "lbl_status_text"):
                self.lbl_status_text.setText("清空历史采样数据失败")
                self.lbl_status_text.setToolTip(error)
        elif hasattr(self, "lbl_status_text"):
            self.lbl_status_text.setText(
                f"历史采样数据已清空（{int(removed):,} 条），数据库已压缩"
            )
            self.lbl_status_text.setToolTip("已同时清空当前屏幕与内存中的采样数据")

    def clear_saved_history(self, confirm=True, notify=True, background=False):
        """Clear stored waveform history and in-memory samples for the active profile."""
        if confirm:
            answer = QMessageBox.question(
                self,
                "清空历史采样数据",
                "将删除当前配置档保存在数据库中的波形/采样历史，清空当前屏幕与内存中的采样数据，并压缩数据库文件。\n\n"
                "全速录波文件会保留，可通过全速录波历史打开。配置档、变量绑定、滑条设置和调试后端连接都会保留；此操作不可撤销。\n\n确定继续吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return None
        # Changing the time origin inside an open file would mix two timelines.
        resume_recording = bool(getattr(self, "_active_raw_recording", None))
        if resume_recording and not self.stop_sampling_thread():
            self.sampling_restart_pending = True
            return None
        self.clear_live_sample_cache()
        if resume_recording:
            self.restart_sampling_thread()
        if background:
            if getattr(self, "_history_clear_in_progress", False):
                return None
            self._history_clear_in_progress = True
            worker = HistoryClearWorker(
                self.db.path,
                self.db.active_profile_id,
                getattr(self, "history_writer", None),
            )
            self._history_clear_worker = worker
            _HISTORY_CLEAR_WORKERS.add(worker)
            worker.finished_signal.connect(self._history_clear_finished)

            def _cleanup(source=worker):
                _HISTORY_CLEAR_WORKERS.discard(source)
                if getattr(self, "_history_clear_worker", None) is source:
                    self._history_clear_worker = None
                source.deleteLater()

            worker.finished.connect(_cleanup)
            worker.start()
            if notify and hasattr(self, "lbl_status_text"):
                self.lbl_status_text.setText("正在后台清空历史采样数据…")
            return None

        writer = getattr(self, "history_writer", None)
        if writer is not None:
            writer.stop(wait_ms=1500)
        try:
            removed = self.db.clear_sample_history()
        except Exception as exc:
            if notify:
                QMessageBox.warning(self, "清空历史采样数据失败", str(exc))
            removed = None
        finally:
            self._start_history_writer()
        if removed is not None and notify:
            QMessageBox.information(
                self,
                "历史采样数据已清空",
                f"已删除当前配置档的 {removed:,} 条历史采样记录并压缩数据库，"
                "当前屏幕与内存中的采样数据已清空。",
            )
        return removed

    def _refresh_hs_capture_ui(self):
        button = getattr(self, "btn_hs_capture", None)
        if button is None:
            return
        database = getattr(self, "elf_db", None)
        has_symbol = bool(
            database is not None
            and getattr(database, "symbols", {}).get("mcu_hs_capture")
        )
        button.setVisible(has_symbol)
        jlink_mode = getattr(self.config, "backend_mode", "JLINK") == "JLINK"
        button.setEnabled(has_symbol and jlink_mode)
        if not has_symbol:
            saved = False
        else:
            saved = self.db.get_config("hs_capture_enabled", "0") == "1"
        self.config.hs_capture_enabled = bool(saved and has_symbol and jlink_mode)
        button.blockSignals(True)
        button.setChecked(bool(saved and has_symbol and jlink_mode))
        button.blockSignals(False)
        if has_symbol:
            if jlink_mode:
                button.setToolTip(
                    "可选固件高速缓存采样：从 mcu_hs_capture RAM 环形缓冲读取确定性采样序列"
                    "（按固件定时器采样率，例如 8 kHz）；需固件集成 mcu_hs_capture 接口。"
                )
            else:
                button.setToolTip("高速缓存模式仅支持 J-Link 原生后端")

    def toggle_hs_capture(self, checked):
        enabled = bool(checked)
        database = getattr(self, "elf_db", None)
        if enabled and not (database is not None and database.symbols.get("mcu_hs_capture")):
            self.btn_hs_capture.blockSignals(True)
            self.btn_hs_capture.setChecked(False)
            self.btn_hs_capture.blockSignals(False)
            return
        self.config.hs_capture_enabled = enabled
        self.db.save_config("hs_capture_enabled", "1" if enabled else "0")
        if hasattr(self, "lbl_status_text"):
            self.lbl_status_text.setText(
                "已切换为固件高速缓存采样（如计数器未就绪将回退 SWD 轮询）"
                if enabled else "已切换为 SWD 轮询采样"
            )
        self.restart_sampling_thread()

    def export_variable_csv(self, preferred_path=None):
        if getattr(self, "_csv_export_prepare_worker", None) is not None or getattr(
            self, "_csv_export_worker", None
        ) is not None:
            return
        # Copy paired memory samples under the existing lock.  Chunk the copy
        # and yield the GIL between chunks so an export while sampling does not
        # stall the sampler for a full Python GIL slice at the end of the file
        # (especially if the compatibility in-process sampler is active).
        with QMutexLocker(self.buffer_mutex):
            memory_snapshots = []
            for i, path in enumerate(self.ch_paths):
                if not path:
                    continue
                stamps = self.ch_time_stamps[i]
                values = self.ch_buffers[i]
                count = min(len(stamps), len(values))
                pairs = []
                chunk_size = 2048
                for start in range(0, count, chunk_size):
                    pairs.extend(zip(
                        stamps[start:start + chunk_size],
                        values[start:start + chunk_size],
                    ))
                    if start + chunk_size < count:
                        time.sleep(0)
                memory_snapshots.append((
                    next(
                        (plot_idx for plot_idx, paths in enumerate(self.plot_active_paths)
                         if path in paths),
                        0,
                    ),
                    path,
                    pairs,
                ))
        if not memory_snapshots:
            QMessageBox.information(self, "导出 CSV", "请先将变量绑定到监视通道并开始采样。")
            return
        self._csv_export_busy = True
        if hasattr(self, "lbl_status_text"):
            self.lbl_status_text.setText("正在准备导出数据（后台）…")
        raw_path = ""
        try:
            raw_path = self._raw_history_paths()
        except Exception:
            raw_path = ""
        worker = CsvExportPrepareWorker(
            self.db.path, self.db.active_profile_id, self.history_session_id,
            memory_snapshots, self, raw_path=raw_path,
        )
        self._csv_export_prepare_worker = worker

        def ready(snapshots, error, warning="", target_path=preferred_path, source=worker):
            if getattr(self, "_csv_export_prepare_worker", None) is source:
                self._csv_export_prepare_worker = None
            try:
                source.deleteLater()
            except RuntimeError:
                pass
            if error:
                self._csv_export_busy = False
                if hasattr(self, "lbl_status_text"):
                    self.lbl_status_text.setText("CSV 导出准备失败")
                QMessageBox.warning(self, "导出 CSV 失败", str(error))
                return
            self._csv_export_warning = str(warning or "")
            if self._csv_export_warning:
                QMessageBox.warning(
                    self, "历史数据读取失败",
                    self._csv_export_warning + "\n\n将仅使用当前内存中的采样数据继续导出。",
                )
            try:
                self._show_csv_export_dialog(snapshots, target_path)
            except Exception as exc:  # noqa: BLE001
                self._csv_export_busy = False
                QMessageBox.warning(self, "导出 CSV 失败", str(exc))

        worker.ready_signal.connect(ready)
        worker.start()

    def _show_csv_export_dialog(self, snapshots, preferred_path=None):
        snapshots = list(snapshots or [])
        if not snapshots:
            self._csv_export_busy = False
            QMessageBox.information(self, "导出 CSV", "请先将变量绑定到监视通道并开始采样。")
            return
        if hasattr(self, "lbl_status_text"):
            self.lbl_status_text.setText("请选择导出范围")
        dialog = QDialog(self)
        dialog.setWindowTitle("导出变量数据")
        dialog.setMinimumWidth(460)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(16)
        form = QFormLayout()
        selector = QComboBox()
        for channel, path, rows in snapshots:
            selector.addItem(f"CH{channel + 1} · {path}")
        if preferred_path:
            preferred_index = next(
                (index for index, (_channel, path, _rows) in enumerate(snapshots) if path == preferred_path),
                -1,
            )
            if preferred_index >= 0:
                selector.setCurrentIndex(preferred_index)
        form.addRow("选择变量", selector)
        details = QLabel()
        form.addRow("数据范围", details)
        layout.addLayout(form)
        export_all = QCheckBox("合并导出全部变量（每列一个变量，按时间戳对齐）")
        export_all.setChecked(len(snapshots) > 1)
        export_all.setToolTip(
            "勾选后第一列为 time_ms，其后每列对应一个绑定变量；同一时间戳只写一行，缺失值留空。"
        )
        layout.addWidget(export_all)
        note = QLabel("导出合并 SQLite 历史与当前内存尾部，包含相对时间（ms）和变量值。\n导出在后台线程执行，实时采样和界面操作会继续运行。")
        note.setWordWrap(True)
        layout.addWidget(note)
        actions = QHBoxLayout()
        actions.addStretch()
        cancel = QPushButton("取消")
        save = QPushButton("保存 CSV…")
        save.setObjectName("primaryButton")
        actions.addWidget(cancel)
        actions.addWidget(save)
        layout.addLayout(actions)

        def update_details(index):
            if export_all.isChecked():
                selector.setEnabled(False)
                available = sum(1 for _channel, _path, rows in snapshots if rows)
                details.setText(f"{available} 个变量可导出 · 按时间戳合并为多列")
                save.setEnabled(available > 0)
                return
            selector.setEnabled(True)
            rows = snapshots[index][2]
            details.setText(
                f"{len(rows):,} 个采样点 · {rows[0][0]:.3f}–{rows[-1][0]:.3f} ms"
                if rows else "暂无采样数据，请采样后重新打开导出窗口"
            )
            save.setEnabled(bool(rows))

        selector.currentIndexChanged.connect(update_details)
        export_all.toggled.connect(lambda _checked: update_details(selector.currentIndex()))
        update_details(0)
        cancel.clicked.connect(dialog.reject)
        save.clicked.connect(dialog.accept)

        if dialog.exec() != QDialog.DialogCode.Accepted:
            self._csv_export_busy = False
            return
        export_all_checked = export_all.isChecked()
        selected_index = 0 if export_all_checked else selector.currentIndex()
        if export_all_checked:
            filename, _ = QFileDialog.getSaveFileName(
                self, "保存 CSV", f"all_variables_{time.strftime('%Y%m%d_%H%M%S')}.csv",
                "CSV 文件 (*.csv)"
            )
        else:
            channel, variable, rows = snapshots[selected_index]
            safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', variable)[:100]
            filename, _ = QFileDialog.getSaveFileName(
                self, "保存 CSV", f"CH{channel + 1}_{safe_name}_{time.strftime('%Y%m%d_%H%M%S')}.csv",
                "CSV 文件 (*.csv)"
            )
        if not filename:
            self._csv_export_busy = False
            return
        if hasattr(self, "lbl_status_text"):
            self.lbl_status_text.setText("正在后台导出 CSV…")
        worker = CsvExportWriteWorker(
            snapshots, export_all_checked, selected_index, filename, self
        )
        self._csv_export_worker = worker
        worker.finished_signal.connect(self._finish_csv_export)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _finish_csv_export(self, success, message, stats):
        self._csv_export_worker = None
        self._csv_export_busy = False
        stats = stats if isinstance(stats, dict) else {}
        if stats.get("empty"):
            QMessageBox.information(self, "导出 CSV", message or "暂无采样数据。")
            return
        if not success:
            if hasattr(self, "lbl_status_text"):
                self.lbl_status_text.setText("CSV 导出失败")
            QMessageBox.warning(self, "导出失败", f"无法保存 CSV 文件：\n{message}")
            return
        filename = stats.get("filename", "")
        lines = int(stats.get("lines", 0) or 0)
        variables = int(stats.get("variables", 0) or 0)
        if stats.get("export_all"):
            text = f"已导出 {variables} 个变量、{lines:,} 个时间点。\n{filename}"
        else:
            text = f"已导出 {lines:,} 个采样点。\n{filename}"
        warning = str(getattr(self, "_csv_export_warning", "") or "")
        self._csv_export_warning = ""
        if warning:
            text += f"\n\n注意：{warning}；本次仅导出了当前内存中的数据。"
        if hasattr(self, "lbl_status_text"):
            self.lbl_status_text.setText("CSV 导出完成")
        QMessageBox.information(self, "导出完成", text)
