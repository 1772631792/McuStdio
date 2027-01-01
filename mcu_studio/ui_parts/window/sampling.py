"""Sampling threads, waveform history and the throttled watch-table refresh."""

import hashlib
import uuid
import os

from mcu_studio.history_recording import (
    RawHistoryReader,
    create_session_metadata,
    write_sidecar,
)

from ..common import (
    HighSpeedSamplingWorker,
    LowSpeedReadWorker,
    QMutexLocker,
    QPoint,
    QTimer,
    QTreeWidgetItem,
    Qt,
    SampleBuffer,
    infer_scalar_from_type_name,
    math,
    re,
    register_runtime_type,
    runtime_type_by_key,
    scalar_size,
    struct,
    time,
    type_label,
)
from ..sliders import (
    rotating_batch,
)


# Recent full-rate samples keep a bounded memory budget (time + value are
# float64 each). Use full-rate files for older samples, SQLite as fallback.
SAMPLE_MEMORY_BUDGET_BYTES = 32 * 1024 * 1024


class _WindowSamplingMixin:
    def handle_high_speed_data(self, batch_data):
        history_rows = []
        locker = QMutexLocker(self.buffer_mutex)
        buffers = self.ch_buffers
        time_stamps = self.ch_time_stamps
        ch_paths = self.ch_paths
        latest_values = self.latest_values
        history_last_saved_ms = self.history_last_saved_ms
        session_id = self.history_session_id
        start_time = self.start_time
        last_values = {}
        for timestamp, data_packet in batch_data:
            current_rel_time = (timestamp - start_time) * 1000.0
            for ch_idx, val in data_packet.items():
                index = int(ch_idx)
                if not 0 <= index < len(buffers):
                    continue
                if index < len(ch_paths):
                    path = ch_paths[index]
                    last_values[index] = (path, val)
                    last_saved = history_last_saved_ms.get(path, -math.inf)
                    if current_rel_time - last_saved >= 5.0:
                        history_rows.append((session_id, current_rel_time, path, float(val)))
                        history_last_saved_ms[path] = current_rel_time
                buffers[index].append(val)
                time_stamps[index].append(current_rel_time)
        for index, (path, val) in last_values.items():
            latest_values[path] = val
        channel_count = max(1, len(buffers))
        if channel_count != getattr(self, "_sample_budget_channels", -1):
            self._sample_budget_channels = channel_count
            self._sample_capacity = max(
                40000, SAMPLE_MEMORY_BUDGET_BYTES // (channel_count * 16)
            )
        capacity = self._sample_capacity
        for i in range(len(buffers)):
            if len(buffers[i]) > capacity:
                keep = max(40000, capacity * 4 // 5)
                buffers[i] = buffers[i][-keep:]
                time_stamps[i] = time_stamps[i][-keep:]
        del locker
        if history_rows and not getattr(self, "_history_clear_in_progress", False):
            self.history_writer.submit(history_rows)
            worker = getattr(self, "worker", None)
            if worker is not None and hasattr(worker, "integrity_stats"):
                worker.integrity_stats["sqlite_submitted_values"] = (
                    worker.integrity_stats.get("sqlite_submitted_values", 0) + len(history_rows)
                )

    def _handle_sampling_batch(self, worker, batch):
        if worker is not self.worker:
            return
        try:
            self.handle_high_speed_data(batch)
        finally:
            worker.ack_batch()

    def _history_write_failed(self, error):
        self.lbl_status_text.setToolTip(f"采样历史写入失败：{error}")
        
    def _raw_history_paths(self):
        """Return this window's segments in time order, including the open file."""
        rows = self.db.list_raw_recordings(self.history_session_id)
        paths = [row["path"] for row in reversed(rows) if os.path.isfile(row["path"])]
        active = getattr(self, "_active_raw_recording", None)
        if active and active["metadata"]["profile_id"] == self.db.active_profile_id:
            for path in getattr(self.worker, "record_paths", [active["path"]]):
                if os.path.isfile(path) and path not in paths:
                    paths.append(path)
        return paths

    def _begin_raw_recording(self, active_channels, target_hz):
        """Create sidecar metadata and choose a full-speed raw recording path."""
        self._active_raw_recording = None
        self._invalidate_plot_history()
        try:
            if str(getattr(self.config, "backend_mode", "")).upper() != "JLINK":
                return ""
            native_path_fn = getattr(HighSpeedSamplingWorker, "_native_fast_sampler_path", None)
            native_exe = native_path_fn() if callable(native_path_fn) else ""
            if not native_exe or "fast_sampler_rs" not in os.path.basename(native_exe):
                return ""
            channels = []
            for ch_idx, entry in active_channels.items():
                addr_hex, v_type, path = entry
                info = None
                try:
                    if (self.elf_db is not None
                            and not str(path).startswith(("0x", "0X"))):
                        info = self.elf_db.resolve(path)[1]
                except Exception:
                    info = None
                width = 4
                try:
                    if info is not None:
                        width = int(scalar_size(info) or 4)
                except Exception:
                    width = 4
                channels.append({
                    "ch_idx": int(ch_idx),
                    "path": str(path),
                    "name": str(path),
                    "type": str(v_type),
                    "addr": hex(int(str(addr_hex), 16)),
                    "width": width,
                })
            if not channels:
                return ""
            rec_dir = os.path.join(os.path.dirname(self.db.path), "recordings")
            os.makedirs(rec_dir, exist_ok=True)
            session_id = str(getattr(self, "history_session_id", "session") or "session")
            safe_session = "".join(
                ch if ch.isalnum() or ch in "-_" else "_" for ch in session_id
            )[:64]
            stamp = time.strftime("%Y%m%d_%H%M%S")
            recording_id = uuid.uuid4().hex
            path = os.path.join(
                rec_dir, f"{safe_session}_{stamp}_{recording_id}.mcraw"
            )
            elf_path = str(getattr(self.config, "elf_path", "") or "")
            elf_sha = ""
            if elf_path and os.path.isfile(elf_path):
                try:
                    with open(elf_path, "rb") as handle:
                        elf_sha = hashlib.sha256(handle.read()).hexdigest()
                except OSError:
                    elf_sha = ""
            try:
                swd_khz = int(getattr(self.config, "adapter_speed_khz", 0) or 0) or 4000
            except (TypeError, ValueError):
                swd_khz = 4000
            metadata = create_session_metadata(
                path, session_id, self.db.active_profile_id, self.start_time,
                channels, float(target_hz), swd_khz, elf_path, elf_sha,
                backend="JLINK", engine_id="rust-native-v2", recording_id=recording_id,
            )
            self._active_raw_recording = {
                "path": path,
                "metadata": metadata,
                "session_id": session_id,
                "target_hz": float(target_hz),
                "swd_khz": swd_khz,
            }
            return path
        except Exception as exc:
            self._active_raw_recording = None
            self._history_write_failed(str(exc))
            return ""

    def _finalize_raw_recording(self, worker=None):
        record = getattr(self, "_active_raw_recording", None)
        paths = getattr(worker, "record_paths", None)
        if paths is None:
            paths = [getattr(worker, "record_path", "") or (record or {}).get("path")]
        summary = None
        recorded = 0
        for path in paths:
            if path and os.path.isfile(path):
                summary = self._index_raw_recording(path)
                if summary:
                    recorded += summary["sample_count"]
        if worker is not None and hasattr(worker, "integrity_stats"):
            worker.integrity_stats["recorded_count"] = recorded
        if paths and not recorded and getattr(worker, "integrity_stats", {}).get("rust_produced_count"):
            self._history_write_failed("未能验证原始录波文件，请检查存储空间和文件权限")
        if record and record["path"] in paths:
            self._active_raw_recording = None
        return summary

    def _index_raw_recording(self, path):
        summary = None
        try:
            reader = RawHistoryReader(path)
            summary = reader.summary(verify_crc=True)
            metadata = dict(reader.metadata or {})
            expected = summary["produced_samples"]
            # Avoid nesting the sidecar inside itself on repeated reads.
            summary.pop("sidecar", None)
            metadata.update({
                "summary": summary,
                "completed_at": time.time(),
                "expected_samples": expected,
                "recorded_samples": summary["sample_count"],
                "saved_complete_ratio": (
                    round(summary["sample_count"] / expected, 6) if expected else None
                ),
            })
            write_sidecar(path, metadata)
            session_id = str(metadata.get("session_id") or getattr(self, "history_session_id", ""))
            footer = summary.get("footer") or {}
            try:
                self.db.register_raw_recording({
                    "profile_id": metadata.get("profile_id", self.db.active_profile_id),
                    "session_id": session_id,
                    "path": path,
                    "start_time": metadata.get("start_time_epoch", self.start_time),
                    "wall_start": summary.get("start_wall", 0),
                    "sample_count": summary["sample_count"],
                    "channel_count": summary["channel_count"],
                    "target_hz": metadata.get("target_hz", 0),
                    "swd_khz": metadata.get("swd_khz", 0),
                    "elf_path": metadata.get("elf_path", ""),
                    "elf_sha256": metadata.get("elf_sha256", ""),
                    "complete": summary["complete"],
                    "gap_samples": summary["gap_samples"],
                    "dropped_samples": footer.get("dropped_samples", 0),
                    "file_size": summary["file_size"],
                    "recorded_at": time.time(),
                    "metadata": metadata,
                })
            except Exception as exc:
                self._history_write_failed(str(exc))
            self._last_raw_recording = summary
            if not summary["complete"]:
                message = (
                    f"原始历史保存不完整：记录 {summary['sample_count']}/{expected or '?'} 组，"
                    f"完整={summary['complete']}，缺口={summary['gap_samples']}，"
                    f"丢弃={footer.get('dropped_samples', 0)}"
                )
                if hasattr(self, "lbl_status_text"):
                    self.lbl_status_text.setToolTip(message)
        except Exception as exc:  # noqa: BLE001
            if hasattr(self, "lbl_status_text"):
                self.lbl_status_text.setToolTip(f"原始历史收尾失败：{exc}")
        return summary

    def restart_sampling_thread(self):
        if getattr(self, 'elf_reload_in_progress', False): return
        if not self.stop_sampling_thread():
            self.sampling_restart_pending = True
            return
        self.sampling_restart_pending = False
        if self.backend_suspended:
            return
            
        hz_idx = self.wave_hz_combo.currentIndex()
        if hz_idx == 0:
            try: hz = int(self.custom_hz_edit.text().strip())
            except: hz = 300
        else: hz = [300, 500, 1000, 2000, 4000, 8000][hz_idx]
            
        self.custom_hz_edit.setEnabled(hz_idx == 0)
        delay = 1.0 / hz
        active_channels = {
            index: (self.ch_addrs[index], self.ch_types[index], path)
            for index, path in enumerate(self.ch_paths)
            if self.ch_addrs[index]
        }
        table_requests = list(getattr(self, "_sampling_table_requests", []) or [])
        record_path = self._begin_raw_recording(active_channels, hz) if active_channels else ""
        if active_channels or table_requests:
            worker = HighSpeedSamplingWorker(
                self.config,
                active_channels,
                delay,
                self.jlink_native_instance,
                self.elf_db,
                self.jlink_lock,
                getattr(self, "openocd_arbiter", None),
                jlink_session=getattr(self, "jlink_session", None),
                record_path=record_path,
            )
            self.worker = worker
            self._sampling_rate_hz = None
            self._sampling_pacing = None
            worker.data_received.connect(
                lambda batch, source=worker: self._handle_sampling_batch(source, batch)
            )
            worker.table_signal.connect(
                lambda results, attempted, source=worker:
                self._handle_sampling_table(results, attempted)
                if source is self.worker else None
            )
            worker.warning_signal.connect(
                lambda message, source=worker: self._sampling_warning(message)
                if source is self.worker else None
            )
            worker.rate_signal.connect(
                lambda hz, source=worker: self._update_sampling_rate(hz)
                if source is self.worker else None
            )
            worker.pacing_signal.connect(
                lambda target_hz, effective_hz, source=worker:
                self._update_sampling_pacing(target_hz, effective_hz)
                if source is self.worker else None
            )
            worker.link_lost.connect(self._sampling_link_lost)
            worker.layout_signal.connect(
                lambda payload, source=worker: self._handle_runtime_layout(payload)
                if source is self.worker else None
            )
            if table_requests:
                worker.set_table_requests(table_requests, 0.2)
            worker.start()
            self._sync_runtime_layout_requests()

    def _update_sampling_rate(self, hz):
        try:
            rate = float(hz)
        except (TypeError, ValueError):
            return
        if not math.isfinite(rate) or rate <= 0:
            return
        self._sampling_rate_hz = rate
        self._refresh_sampling_rate_tooltip()

    def _update_sampling_pacing(self, target_hz, effective_hz):
        try:
            self._sampling_pacing = (float(target_hz), float(effective_hz))
        except (TypeError, ValueError):
            self._sampling_pacing = None
        self._refresh_sampling_rate_tooltip()

    def _refresh_sampling_rate_tooltip(self):
        rate = getattr(self, "_sampling_rate_hz", None)
        pacing = getattr(self, "_sampling_pacing", None)
        label = getattr(self, "lbl_sample_actual", None)
        neutral = (
            self.theme_colors.get("neutral_text", "#8e8e93")
            if hasattr(self, "theme_colors") else "#8e8e93"
        )
        if rate is None:
            if label is not None:
                label.setText("实际 --")
                label.setStyleSheet(
                    f"color: {neutral}; font-family: 'Consolas'; font-size: 11px;"
                )
                label.setToolTip(
                    "尚未开始采样；SWD 轮询受探针吞吐限制，目标过高会自动降速"
                )
            return
        text = f"实际采样频率约 {rate:.1f} Hz"
        throttled = False
        if pacing:
            target_hz, effective_hz = pacing
            if (math.isfinite(target_hz) and math.isfinite(effective_hz)
                    and target_hz > 0.0 and effective_hz > 0.0
                    and effective_hz < target_hz * 0.95):
                throttled = True
                text += (
                    f" · 目标 {target_hz:g} Hz，探针吞吐不足，"
                    f"已自动降速到约 {effective_hz:.1f} Hz"
                )
        text += (
            "\n提示：SWD 轮询无法保证 8 kHz 级别高速采样，高目标会自动降速；"
            "CSV 中为实际采样时间戳；严格优先波形模式下高速饱和时表格仅在采样空闲时刷新"
        )
        if label is not None:
            if throttled and pacing:
                label.setText(f"实际 {rate:.0f} Hz / 目标 {pacing[0]:g} Hz")
                label.setStyleSheet(
                    "color: #ff9f0a; font-family: 'Consolas'; font-size: 11px;"
                )
            else:
                label.setText(f"实际 {rate:.0f} Hz")
                label.setStyleSheet(
                    f"color: {neutral}; font-family: 'Consolas'; font-size: 11px;"
                )
            label.setToolTip(text)
        for name in ("wave_hz_combo", "custom_hz_edit"):
            widget = getattr(self, name, None)
            if widget is not None:
                widget.setToolTip(text)

    def _sampling_warning(self, message):
        if not hasattr(self, "lbl_status_text"):
            return
        if not message:
            self.lbl_status_text.setToolTip("")
            return
        if getattr(self, "backend_suspended", False):
            return
        self.lbl_status_text.setText("采样读取异常，自动重试中…")
        self.lbl_status_text.setToolTip(str(message))

    def _handle_sampling_table(self, results, attempted=None):
        self._apply_table_results(results, "", attempted=attempted)

    def _schedule_table_retry(self, delay_ms=10):
        if getattr(self, "_table_retry_scheduled", False):
            return
        self._table_retry_scheduled = True

        def retry():
            self._table_retry_scheduled = False
            try:
                self.low_speed_tree_refresh()
            except RuntimeError:
                pass

        QTimer.singleShot(max(0, int(delay_ms)), retry)

    def _apply_container_descriptor(self, item, path, info, data, meta):
        try:
            pointer_size = max(1, int(meta.get("pointer_size", 4) or 4))
            minimum_offset = int(meta.get("min_offset", 0) or 0)

            def read_pointer(offset):
                relative = int(offset) - minimum_offset
                return int.from_bytes(
                    data[relative:relative + pointer_size], "little"
                )

            start = read_pointer(meta.get("start_offset", 0))
            finish = read_pointer(meta.get("finish_offset", pointer_size))
            element = info.get("element") if isinstance(info, dict) else None
            element_size = max(1, int((element or {}).get("size", 0) or 0))
            error = ""
            note = ""
            count = 0
            if finish < start:
                error = "容器描述符无效（finish < start）"
            elif (finish - start) % element_size:
                error = "容器元素大小与描述符不匹配"
            else:
                count = (finish - start) // element_size
                if count > 4096:
                    count = 4096
                    note = "容器元素过多，仅显示前 4096 项"
            if not error and count > 0:
                ranges = getattr(self.elf_db, "readable_ranges", None) or ()
                if ranges and not any(
                    int(lower) <= start
                    and start + count * element_size <= int(upper)
                    for lower, upper in ranges
                ):
                    error = "容器目标地址不在 ELF 可读段内"
                    count = 0
            states = getattr(self, "container_states", None)
            if not isinstance(states, dict):
                states = {}
                self.container_states = states
            state = {
                "start": start,
                "count": count,
                "element_size": element_size,
                "error": error,
                "note": note,
            }
            states[path] = state
            self._sync_container_children(item, path, info, state)
        except (RuntimeError, ValueError, TypeError, KeyError):
            pass

    def _sync_container_children(self, item, path, info, state):
        try:
            element = info.get("element") if isinstance(info, dict) else None
            element_size = max(1, int(state.get("element_size", 0) or 1))
            error = str(state.get("error", "") or "")
            note = str(state.get("note", "") or "")
            count = int(state.get("count", 0) or 0)
            leaves = []

            def walk(node, offset, label, depth):
                if not isinstance(node, dict) or len(leaves) >= 64 or depth > 12:
                    return
                kind = node.get("kind")
                if kind in ("scalar", "enum", "pointer"):
                    size = scalar_size(node)
                    if size:
                        leaves.append((offset, size, node, label))
                    return
                if kind in ("struct", "union"):
                    for member in node.get("members", ()):
                        walk(
                            member.get("type"),
                            offset + int(member.get("offset", 0) or 0),
                            f"{label}.{member.get('name', '?')}",
                            depth + 1,
                        )
                    return
                if kind == "array":
                    nested = node.get("element")
                    nested_count = int(node.get("count", 0) or 0)
                    nested_size = (
                        scalar_size(nested) if isinstance(nested, dict) else 0
                    )
                    if not nested_size or nested_count <= 0:
                        return
                    for index in range(min(nested_count, 64)):
                        walk(
                            nested,
                            offset + index * nested_size,
                            f"{label}[{index}]",
                            depth + 1,
                        )

            walk(element or {}, 0, "", 0)
            per_element = max(1, len(leaves) if leaves else 1)
            max_elements = max(1, 128 // per_element)
            shown = 0 if error else min(count, max_elements)
            fatal = bool(error)
            signature = (fatal, error, note, count, shown)
            signatures = getattr(self, "_container_signatures", None)
            if not isinstance(signatures, dict):
                signatures = {}
                self._container_signatures = signatures
            signature_key = (path, id(item))
            if signatures.get(signature_key) == signature:
                return
            signatures[signature_key] = signature
            while item.childCount():
                child = item.takeChild(0)
                del child
            if fatal:
                placeholder = QTreeWidgetItem(["(不可用)", "", error])
                item.addChild(placeholder)
                item.setExpanded(True)
                item.setToolTip(2, error)
                return
            if count <= 0:
                placeholder = QTreeWidgetItem(["(空)", "", "—"])
                item.addChild(placeholder)
                item.setExpanded(True)
                item.setToolTip(2, "容器当前为空")
                return
            if not leaves:
                placeholder = QTreeWidgetItem(["(无可显示的标量成员)", "", "—"])
                item.addChild(placeholder)
                item.setExpanded(True)
                item.setToolTip(2, "容器元素类型不可展开")
                return
            for index in range(shown):
                for offset, size, node, label in leaves:
                    display_label = f"[{index}]{label}"
                    display_path = f"{path}[{index}]{label}"
                    child = QTreeWidgetItem(
                        [display_label, type_label(node), "读取中..."]
                    )
                    child.setData(0, Qt.ItemDataRole.UserRole, display_path)
                    child.setData(0, self.CONTAINER_CHILD_ROLE, {
                        "container_path": path,
                        "index": index,
                        "offset": offset,
                        "size": size,
                        "info_id": register_runtime_type(self, node),
                        "type": type_label(node),
                        "display_path": display_path,
                        "element_size": element_size,
                    })
                    child.setToolTip(
                        2, "只读容器展开：容器描述符变化会自动复验并重试"
                    )
                    item.addChild(child)
            item.setExpanded(True)
            tooltip = f"std::vector 共 {count} 项"
            if count > shown:
                tooltip += f"（仅显示前 {shown} 项）"
            if note:
                tooltip += f"\n{note}"
            item.setToolTip(2, tooltip)
        except RuntimeError:
            pass

    def stop_sampling_thread(self, wait_ms=250):
        low_speed_stopped = self._stop_low_speed_worker(wait_ms)
        worker = getattr(self, 'worker', None)
        self.worker = None
        for name in ("wave_hz_combo", "custom_hz_edit"):
            widget = getattr(self, name, None)
            if widget is not None and worker is not None:
                widget.setToolTip("")
        if worker is not None:
            self._sampling_rate_hz = None
            self._sampling_pacing = None
        if not worker:
            return low_speed_stopped
        effective_wait = max(wait_ms, 2000) if getattr(worker, "record_path", "") else wait_ms
        stopped = worker.stop(effective_wait)
        if stopped:
            self._finalize_raw_recording(worker)
        if not stopped:
            # Keep ownership until the blocked driver call returns.  This is
            # crucial: destroying a still-running QThread can crash Qt.
            self.retired_workers.append(worker)
            worker.finished.connect(lambda w=worker: self._forget_retired_worker(w))
        else:
            worker.deleteLater()
        return stopped and low_speed_stopped

    def _stop_low_speed_worker(self, wait_ms=250):
        worker = self.low_speed_worker
        self.low_speed_worker = None
        if worker is not None:
            self.low_speed_pending = {}
        stopped = True
        if worker:
            try:
                worker.finished_signal.disconnect(self._finish_low_speed_read)
            except (TypeError, RuntimeError):
                pass
            stopped = worker.stop(wait_ms)
            if not stopped:
                self.retired_workers.append(worker)
                worker.finished.connect(lambda w=worker: self._forget_retired_worker(w))
        cache = getattr(self, "low_speed_socket_cache", None)
        if isinstance(cache, dict):
            sock = cache.get("socket")
            cache["socket"] = None
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
        return stopped

    def _forget_retired_worker(self, worker):
        if getattr(worker, "record_path", ""):
            self._finalize_raw_recording(worker)
        if worker in self.retired_workers:
            self.retired_workers.remove(worker)
        worker.deleteLater()
        if (self.sampling_restart_pending and not self.backend_suspended
                and not any(item.isRunning() for item in self.retired_workers)):
            QTimer.singleShot(0, self.restart_sampling_thread)

    def low_speed_tree_refresh(self):
        if self.layout_switching or self.backend_suspended:
            return
        current_tab = self.current_debug_slot()
        active_tabs = {current_tab} if current_tab is not None else set()
        active_tabs.update(
            slot for slot, window in self.detached_debug_windows.items()
            if window.isVisible()
        )
        db_vars_by_tab = {slot: self.db.get_var_map(slot) for slot in active_tabs}
        labels = [self.lbl_ch1, self.lbl_ch2, self.lbl_ch3]
        # Table/label consumer reads the per-batch latest-value cache instead
        # of touching the waveform sample buffers or taking buffer_mutex.
        latest_values = self.latest_values
        connected = self.config.backend_mode == "JLINK" or self.openocd_link_alive
        for plot_idx, paths in enumerate(self.plot_active_paths):
            if not paths:
                text = f"CH{plot_idx + 1}  空闲"
            elif len(paths) > 1:
                text = f"CH{plot_idx + 1}  {len(paths)} 条曲线"
            else:
                value = latest_values.get(paths[0])
                text = (
                    f"CH{plot_idx + 1}: {self.format_channel_value(value)}"
                    if value is not None and connected else f"CH{plot_idx + 1}: 断开"
                )
            if labels[plot_idx].text() != text:
                labels[plot_idx].setText(text)
            tooltip = "\n".join(paths)
            if labels[plot_idx].toolTip() != tooltip:
                labels[plot_idx].setToolTip(tooltip)

        if self.low_speed_worker:
            return

        pending = {}
        requests = {}
        candidates = []
        channel_index_by_path = {path: idx for idx, path in enumerate(self.ch_paths)}
        sliders_by_path = {}
        for key, widget in list(self.inline_slider_widgets.items()):
            try:
                widget_path = widget.path
            except RuntimeError:
                # The old tree item/widget was deleted (e.g. after ELF reload);
                # drop the stale wrapper so it can never break table refresh.
                self.inline_slider_widgets.pop(key, None)
                self.inline_slider_contexts.pop(key, None)
                continue
            sliders_by_path.setdefault(widget_path, []).append(widget)

        def collect_item(item, t_idx, tree):
            if item.data(0, self.SLIDER_CONTROL_ROLE):
                return
            cell_widget = tree.itemWidget(item, 2)
            if cell_widget is not None:
                return

            path = item.data(0, Qt.ItemDataRole.UserRole) or item.text(0)
            v_type = item.text(1)
            if item.data(0, self.RUNTIME_NODE_ROLE):
                return
            runtime_leaf = item.data(0, self.RUNTIME_VALUE_ROLE)
            if isinstance(runtime_leaf, dict):
                if not connected:
                    return
                layout_key = runtime_leaf.get("layout_key")
                layout = getattr(self, "runtime_layouts", {}).get(layout_key)
                if not isinstance(layout, dict) or layout.get("_version") != runtime_leaf.get("layout_version"):
                    self._schedule_table_retry()
                    return
                leaf_info = runtime_type_by_key(self, runtime_leaf.get("info_id"))
                if not isinstance(leaf_info, dict):
                    return
                address = int(runtime_leaf.get("address", 0) or 0)
                size_value = int(runtime_leaf.get("size", 0) or 0)
                if size_value <= 0:
                    return
                ranges = getattr(self.elf_db, "readable_ranges", None) or ()
                if ranges and not any(int(lo) <= address and address + size_value <= int(hi) for lo, hi in ranges):
                    if item.text(2) != "地址越界": item.setText(2, "地址越界")
                    return
                read_key = (address, size_value)
                meta = dict(runtime_leaf)
                meta["runtime_leaf"] = True
                display_path = runtime_leaf.get("display_path") or path
                candidates.append(((t_idx, display_path), (item, read_key, leaf_info, "", cell_widget, meta), (read_key, address, size_value)))
                return
            if item.data(0, self.CONTAINER_EXPANDED_ROLE):
                tab_vars = db_vars_by_tab.get(t_idx, {})
                if path in tab_vars and connected:
                    offset_value, base_var, _stored_type = tab_vars[path]
                    container_address = self.resolve_saved_variable_address(
                        path, offset_value, base_var
                    )
                    container_info = self.type_info_for_path(path)
                    if (container_address is not None
                            and isinstance(container_info, dict)
                            and container_info.get("kind") == "stl_vector"):
                        start_offset = int(container_info.get("start_offset", 0) or 0)
                        finish_offset = int(container_info.get("finish_offset", 0) or 0)
                        pointer_size = max(
                            1, int(container_info.get("pointer_size", 4) or 4)
                        )
                        minimum_offset = min(start_offset, finish_offset)
                        span = max(start_offset, finish_offset) + pointer_size - minimum_offset
                        read_address = container_address + minimum_offset
                        read_key = (read_address, span)
                        meta = {
                            "container_descriptor": True,
                            "container_path": path,
                            "min_offset": minimum_offset,
                            "start_offset": start_offset,
                            "finish_offset": finish_offset,
                            "pointer_size": pointer_size,
                        }
                        candidates.append(
                            (
                                (t_idx, path),
                                (
                                    item, read_key, container_info, v_type,
                                    cell_widget, meta,
                                ),
                                (read_key, read_address, span),
                            )
                        )
                return
            if "{结构体/数组}" in item.text(2):
                return

            pointer_meta = item.data(0, self.POINTER_CHILD_ROLE)
            if isinstance(pointer_meta, dict):
                if not connected:
                    return
                parent_path = pointer_meta.get("parent")
                parent_item = item.parent()
                if parent_item is not None:
                    # Keep the pointer descriptor itself in the same read plan
                    # even when its row scrolled just above the viewport.
                    collect_item(parent_item, t_idx, tree)
                pointer_value = getattr(self, "pointer_values", {}).get(parent_path)
                if pointer_value is None:
                    if item.text(2) != "...":
                        item.setText(2, "...")
                    return
                if int(pointer_value) == 0:
                    if item.text(2) != "NULL":
                        item.setText(2, "NULL")
                    item.setToolTip(2, "空指针")
                    return
                offset_value = int(pointer_meta.get("offset", 0) or 0)
                size_value = int(pointer_meta.get("size", 0) or 0)
                if size_value <= 0:
                    return
                target_address = int(pointer_value) + offset_value
                ranges = getattr(self.elf_db, "readable_ranges", None) or ()
                if ranges and not any(
                    int(lower) <= target_address
                    and target_address + size_value <= int(upper)
                    for lower, upper in ranges
                ):
                    if item.text(2) != "地址越界":
                        item.setText(2, "地址越界")
                    item.setToolTip(2, f"指针目标 0x{target_address:08X} 不在 ELF 可读段内")
                    return
                read_key = (target_address, size_value)
                meta = dict(pointer_meta)
                meta["predicted_pointer"] = int(pointer_value)
                pointer_child_info = pointer_meta.get("info")
                if not isinstance(pointer_child_info, dict):
                    pointer_child_info = runtime_type_by_key(
                        self, pointer_meta.get("info_id")
                    )
                if not isinstance(pointer_child_info, dict):
                    return
                display_path = pointer_meta.get("display_path") or path
                candidates.append(
                    (
                        (t_idx, display_path),
                        (
                            item,
                            read_key,
                            pointer_child_info,
                            pointer_meta.get("type", ""),
                            cell_widget,
                            meta,
                        ),
                        (read_key, target_address, size_value),
                    )
                )
                return

            container_meta = item.data(0, self.CONTAINER_CHILD_ROLE)
            if isinstance(container_meta, dict):
                if not connected:
                    return
                parent_item = item.parent()
                if parent_item is not None:
                    collect_item(parent_item, t_idx, tree)
                container_path = container_meta.get("container_path")
                state = getattr(self, "container_states", {}).get(container_path)
                if not isinstance(state, dict) or state.get("start") is None:
                    if item.text(2) != "...":
                        item.setText(2, "...")
                    return
                if state.get("error"):
                    if item.text(2) != "不可用":
                        item.setText(2, "不可用")
                    item.setToolTip(2, str(state.get("error")))
                    return
                index_value = int(container_meta.get("index", 0) or 0)
                count_value = int(state.get("count", 0) or 0)
                if index_value < 0 or index_value >= count_value:
                    return
                size_value = int(container_meta.get("size", 0) or 0)
                if size_value <= 0:
                    return
                element_size = max(1, int(state.get("element_size", 0) or 1))
                offset_value = int(container_meta.get("offset", 0) or 0)
                target_address = (
                    int(state["start"]) + index_value * element_size + offset_value
                )
                ranges = getattr(self.elf_db, "readable_ranges", None) or ()
                if ranges and not any(
                    int(lower) <= target_address
                    and target_address + size_value <= int(upper)
                    for lower, upper in ranges
                ):
                    if item.text(2) != "地址越界":
                        item.setText(2, "地址越界")
                    item.setToolTip(
                        2, f"容器元素地址 0x{target_address:08X} 不在 ELF 可读段内"
                    )
                    return
                read_key = (target_address, size_value)
                meta = dict(container_meta)
                meta["predicted_start"] = int(state["start"])
                meta["predicted_count"] = count_value
                container_child_info = container_meta.get("info")
                if not isinstance(container_child_info, dict):
                    container_child_info = runtime_type_by_key(
                        self, container_meta.get("info_id")
                    )
                if not isinstance(container_child_info, dict):
                    return
                display_path = container_meta.get("display_path") or path
                candidates.append(
                    (
                        (t_idx, display_path),
                        (
                            item, read_key, container_child_info,
                            container_meta.get("type", ""), cell_widget, meta,
                        ),
                        (read_key, target_address, size_value),
                    )
                )
                return

            if path in channel_index_by_path:
                value = latest_values.get(path)
                if value is not None and connected:
                    for slider_widget in sliders_by_path.get(path, ()):
                        slider_widget.update_from_target(value)
                text = f"{value:.4f}" if value is not None and connected else "断开"
                if item.text(2) != text:
                    item.setText(2, text)
                return

            tab_vars = db_vars_by_tab.get(t_idx, {})
            absolute_address = None
            if path in tab_vars:
                offset, base_var, _v_type = tab_vars[path]
                absolute_address = self.resolve_saved_variable_address(path, offset, base_var)
            else:
                # Name-first fallback: even if the saved DB row for this tab is
                # missing or stale, resolve the current ELF symbol directly so
                # an existing watch never remains stuck at "读取中...".
                try:
                    absolute_address = int(self.elf_db.resolve(path)[0])
                except Exception:  # noqa: BLE001
                    absolute_address = None
                if absolute_address is None:
                    if item.text(2) == "读取中...":
                        item.setText(2, "未找到")
                        item.setToolTip(2, "当前 ELF 映射中找不到该变量名称，请重新提取 ELF")
                    return
            if absolute_address is None:
                if item.text(2) != "ELF 未找到":
                    item.setText(2, "ELF 未找到")
                return

            type_info = self.type_info_for_path(path)
            size = scalar_size(type_info) if type_info is not None else 0
            if not size:
                size, _is_float, _is_signed = infer_scalar_from_type_name(v_type)
            read_key = (absolute_address, size)
            candidates.append(
                ((t_idx, path),
                 (item, read_key, type_info, v_type, cell_widget, None),
                 (read_key, absolute_address, size))
            )

        def iter_tree_items(tree, limit=512):
            stack = [
                tree.topLevelItem(i)
                for i in range(tree.topLevelItemCount() - 1, -1, -1)
            ]
            emitted = 0
            while stack and emitted < limit:
                item = stack.pop()
                if item is None or item.isHidden():
                    continue
                yield item
                emitted += 1
                if item.isExpanded() and item.childCount():
                    for index in range(item.childCount() - 1, -1, -1):
                        stack.append(item.child(index))

        for tab_index in sorted(active_tabs):
            tree = self.debug_trees.get(tab_index)
            if not (tree and tree.isVisible()):
                continue
            # Walk every expanded row in visible tabs (bounded), independent of
            # scroll clipping, so a selected/partially visible first row can
            # never stay at "读取中..." forever.
            for item in iter_tree_items(tree):
                collect_item(item, tab_index, tree)

        if not candidates:
            self._sampling_table_requests = []
            worker = getattr(self, "worker", None)
            if worker is not None:
                try:
                    worker.set_table_requests([], 0.2)
                except (RuntimeError, AttributeError):
                    pass
            return
        unified_worker = getattr(self, "worker", None)
        # Only visible top-level scalars, leaves below expanded containers and
        # expanded read-only pointer targets reach this list. The unified
        # worker applies its own per-cycle byte/command budget and rotates
        # through the published rows, so publish all visible rows (bounded);
        # the legacy fallback worker keeps its 32-row rotation.
        selected, self.low_speed_round_robin_offset = rotating_batch(
            candidates, self.low_speed_round_robin_offset,
            512 if unified_worker is not None else 32,
        )
        for pending_key, pending_value, request in selected:
            pending[pending_key] = pending_value
            requests[request[0]] = request
        self.low_speed_pending = pending
        table_requests = list(requests.values())
        backend_ready = (
            (self.config.backend_mode == "JLINK" and self.jlink_native_instance is not None)
            or (self.config.backend_mode == "OPENOCD" and self.openocd_link_alive)
        )
        if unified_worker is None and backend_ready:
            self._sampling_table_requests = table_requests
            self.restart_sampling_thread()
            unified_worker = getattr(self, "worker", None)
            if unified_worker is not None:
                try:
                    unified_worker.set_table_requests(table_requests, 0.2)
                except (RuntimeError, AttributeError):
                    pass
                return
        if unified_worker is not None:
            self._sampling_table_requests = table_requests
            try:
                unified_worker.set_table_requests(table_requests, 0.2)
            except (RuntimeError, AttributeError):
                pass
            return
        if not backend_ready:
            self.low_speed_pending = {}
            return
        if self.low_speed_worker:
            return
        self.low_speed_worker = LowSpeedReadWorker(
            self.config,
            table_requests,
            self.jlink_native_instance,
            self.jlink_lock,
            self,
            elf_db=getattr(self, "elf_db", None),
            socket_cache=getattr(self, "low_speed_socket_cache", None),
            openocd_arbiter=getattr(self, "openocd_arbiter", None),
        )
        self.low_speed_worker.finished_signal.connect(self._finish_low_speed_read)
        self.low_speed_worker.finished.connect(self.low_speed_worker.deleteLater)
        self.low_speed_worker.start()

    @classmethod
    def _format_low_speed_value(cls, data, type_info, v_type):
        if isinstance(type_info, dict) and type_info.get("kind") == "string_bytes":
            return bytes(data).decode("utf-8", errors="replace")
        if type_info is not None and scalar_size(type_info):
            value = cls.decode_value(data, type_info)
            return f"{value:.4f}" if isinstance(value, float) else str(value)
        _width, is_float, is_signed = infer_scalar_from_type_name(v_type)
        if is_float and len(data) in (4, 8):
            value = struct.unpack("<f" if len(data) == 4 else "<d", data)[0]
            return f"{value:.4f}"
        value = int.from_bytes(data, "little", signed=is_signed)
        return str(value)

    def _finish_low_speed_read(self, results, error):
        self.low_speed_worker = None
        self._apply_table_results(results, error, clear_pending=True)
        if error:
            self._handle_backend_connection_lost(error)

    def _sync_runtime_layout_requests(self):
        worker = getattr(self, "worker", None)
        if worker is None:
            return
        try:
            worker.set_layout_requests(
                list(getattr(self, "_runtime_layout_requests", {}).values()), 0.4
            )
        except (RuntimeError, AttributeError):
            pass

    def _render_runtime_layout_children(self, item, key, payload, version):
        try:
            if item.treeWidget() is None:
                return
            parent_path = item.data(0, Qt.ItemDataRole.UserRole) or key
            while item.childCount():
                child = item.takeChild(0)
                del child
        except RuntimeError:
            return
        requests = getattr(self, "_runtime_layout_requests", None)
        layouts = getattr(self, "runtime_layouts", None)
        removed = False
        if isinstance(requests, dict):
            prefix = key + "/"
            for stale in [name for name in list(requests) if name.startswith(prefix)]:
                requests.pop(stale, None)
                if isinstance(layouts, dict): layouts.pop(stale, None)
                getattr(self, "_runtime_items", {}).pop(stale, None)
                removed = True
        if not payload.get("ok"):
            error_text = str(payload.get("error") or "读取失败")
            placeholder = QTreeWidgetItem(["(不可用)", "", error_text])
            item.addChild(placeholder)
            item.setToolTip(2, error_text)
            item.setText(2, "{不可用}")
            if removed: self._sync_runtime_layout_requests()
            return
        children = payload.get("children") or []
        note = str(payload.get("note") or "")
        if not children:
            placeholder = QTreeWidgetItem(["(空)", "", note or "—"])
            item.addChild(placeholder)
            item.setExpanded(True)
            item.setToolTip(2, note)
            item.setText(2, "{空}")
            if removed: self._sync_runtime_layout_requests()
            return
        for index, desc in enumerate(children):
            if not isinstance(desc, dict):
                continue
            info = desc.get("info") or {}
            label = str(desc.get("label") or f"[{index}]")
            address = int(desc.get("address", 0) or 0)
            size = int(desc.get("size", 0) or 0)
            info_id = register_runtime_type(self, info)
            type_text = type_label(info) if isinstance(info, dict) else ""
            display_path = f"{parent_path}/{label}"
            dynamic = bool(desc.get("dynamic"))
            child = QTreeWidgetItem(
                [label, type_text, "{展开查看}" if dynamic else "读取中..."]
            )
            child.setData(0, Qt.ItemDataRole.UserRole, display_path)
            if dynamic:
                child.setData(0, self.RUNTIME_NODE_ROLE, {
                    "key": f"{key}/{index}:{label}",
                    "address": address,
                    "info_id": info_id,
                })
                child.setToolTip(2, "只读运行期对象，右键展开/收起")
            else:
                child.setData(0, self.RUNTIME_VALUE_ROLE, {
                    "address": address, "size": size, "info_id": info_id,
                    "layout_key": key, "layout_version": version,
                    "display_path": display_path,
                })
            item.addChild(child)
        try:
            item.setExpanded(True)
            item.setToolTip(2, note)
            item.setText(2, "{已展开}")
        except RuntimeError:
            pass
        if removed:
            self._sync_runtime_layout_requests()

    def _handle_runtime_layout(self, payload):
        if not isinstance(payload, dict):
            return
        key = payload.get("key")
        requests = getattr(self, "_runtime_layout_requests", None)
        if not isinstance(requests, dict) or key not in requests:
            return
        layouts = getattr(self, "runtime_layouts", None)
        if not isinstance(layouts, dict):
            layouts = {}
            self.runtime_layouts = layouts
        previous = layouts.get(key)
        version = int(previous.get("_version", 0) + 1) if isinstance(previous, dict) else 1
        stored = dict(payload)
        stored["_version"] = version
        layouts[key] = stored
        for item in list(getattr(self, "_runtime_items", {}).get(key, [])):
            self._render_runtime_layout_children(item, key, stored, version)
        self._schedule_table_retry(0)

    def _apply_table_results(self, results, error="", clear_pending=False, attempted=None):
        pending = self.low_speed_pending
        if clear_pending:
            self.low_speed_pending = {}
        if not isinstance(results, dict):
            results = {}
        attempted_keys = None if attempted is None else set(attempted)
        pointer_values = getattr(self, "pointer_values", None)
        if not isinstance(pointer_values, dict):
            pointer_values = {}
            self.pointer_values = pointer_values
        sliders_by_path = {}
        for widget in self.inline_slider_widgets.values():
            sliders_by_path.setdefault(widget.path, []).append(widget)
        last_good = getattr(self, "_last_good_table_values", None)
        if not isinstance(last_good, dict):
            last_good = {}
            self._last_good_table_values = last_good
        now = time.monotonic()
        ordered_pending = list(pending.items())
        ordered_pending = (
            [entry for entry in ordered_pending
             if len(tuple(entry[1])) < 6 or tuple(entry[1])[5] is None]
            + [entry for entry in ordered_pending
               if len(tuple(entry[1])) >= 6 and tuple(entry[1])[5] is not None]
        )
        for (tab_index, path), entry in ordered_pending:
            entry = tuple(entry)
            if len(entry) >= 6:
                item, read_key, type_info, v_type, _queued, pointer_meta = entry[:6]
            else:
                item, read_key, type_info, v_type, _queued = entry[:5]
                pointer_meta = None
            if attempted_keys is not None and read_key not in attempted_keys:
                continue
            if path in self.ch_paths:
                continue
            try:
                tree = item.treeWidget()
                if tree is None:
                    continue
                cell_widget = tree.itemWidget(item, 2)
                data = results.get(read_key)
                cache_key = (tab_index, path)
                if isinstance(pointer_meta, dict) and pointer_meta.get("runtime_leaf"):
                    layout = getattr(self, "runtime_layouts", {}).get(pointer_meta.get("layout_key"))
                    if not isinstance(layout, dict) or layout.get("_version") != pointer_meta.get("layout_version"):
                        self._schedule_table_retry()
                        continue
                if isinstance(pointer_meta, dict) and pointer_meta.get("container_descriptor"):
                    if data is not None:
                        self._apply_container_descriptor(
                            item, path, type_info, data, pointer_meta
                        )
                    continue
                if isinstance(pointer_meta, dict) and pointer_meta.get("container_path"):
                    state = getattr(self, "container_states", {}).get(
                        pointer_meta.get("container_path")
                    )
                    if (not isinstance(state, dict)
                            or state.get("start") is None
                            or state.get("error")):
                        continue
                    predicted_start = pointer_meta.get("predicted_start")
                    predicted_count = pointer_meta.get("predicted_count")
                    if (
                        (predicted_start is not None
                         and int(state["start"]) != int(predicted_start))
                        or (predicted_count is not None
                            and int(state.get("count", 0)) != int(predicted_count))
                    ):
                        self._schedule_table_retry()
                        continue
                if isinstance(pointer_meta, dict) and pointer_meta.get("parent") is not None:
                    parent_path = pointer_meta.get("parent")
                    predicted = pointer_meta.get("predicted_pointer")
                    current_pointer = pointer_values.get(parent_path)
                    if (current_pointer is not None and predicted is not None
                            and int(current_pointer) != int(predicted)):
                        # The pointer changed between planning and completion;
                        # discard the stale target bytes and retry immediately.
                        self._schedule_table_retry()
                        continue
                if data is None:
                    # Struct/array members depend on the base symbol; re-resolve
                    # before giving up so a changed layout is picked up instead
                    # of repeatedly reading a stale address.
                    if pointer_meta is None and ("." in path or "[" in path):
                        try:
                            row = self.db.get_var_map(tab_index).get(path)
                            if row:
                                next_offset, next_base, _next_type = row
                                next_address = self.resolve_saved_variable_address(
                                    path, next_offset, next_base
                                )
                                next_info = self.type_info_for_path(path)
                                next_size = scalar_size(next_info) if next_info else 0
                                if next_address is not None and (
                                    next_address != read_key[0]
                                    or (next_size and next_size != read_key[1])
                                ):
                                    self.low_speed_pending[cache_key] = (
                                        item,
                                        (next_address, next_size or read_key[1]),
                                        next_info,
                                        v_type,
                                        cell_widget,
                                        pointer_meta,
                                    )
                        except (KeyError, ValueError, TypeError):
                            pass
                    good = last_good.get(cache_key)
                    if (good is not None and cell_widget is None
                            and good.get("fails", 0) < 3
                            and now - good.get("time", 0.0) <= 1.5):
                        good["fails"] = good.get("fails", 0) + 1
                        text = f"{good['text']} (上次)"
                        if item.text(2) != text:
                            item.setText(2, text)
                        item.setToolTip(
                            2,
                            f"读取失败，显示上次采样值（{good['text']}）"
                            + (f"\n{error}" if error else ""),
                        )
                    elif (error or good is not None) and cell_widget is None:
                        if item.text(2) != "断开":
                            item.setText(2, "断开")
                        if good is not None:
                            good["fails"] = good.get("fails", 0) + 1
                    continue
                if type_info is not None and scalar_size(type_info):
                    if type_info.get("kind") == "pointer":
                        pointer_values[path] = int.from_bytes(data, "little", signed=False)
                    value = self.decode_value(data, type_info)
                    if isinstance(value, (int, float, bool)):
                        self.latest_values[path] = float(value)
                else:
                    _width, is_float, is_signed = infer_scalar_from_type_name(v_type)
                    if is_float and len(data) in (4, 8):
                        self.latest_values[path] = struct.unpack(
                            "<f" if len(data) == 4 else "<d", data
                        )[0]
                    else:
                        self.latest_values[path] = int.from_bytes(
                            data, "little", signed=is_signed
                        )
                for slider_widget in sliders_by_path.get(path, ()):
                    slider_widget.update_from_target(self.latest_values.get(path))
                if cell_widget is None:
                    text = self._format_low_speed_value(data, type_info, v_type)
                    if item.text(2) != text:
                        item.setText(2, text)
                    item.setToolTip(2, "")
                    last_good[cache_key] = {
                        "text": text,
                        "time": now,
                        "fails": 0,
                    }
            except (RuntimeError, ValueError, struct.error, OverflowError):
                continue

    def inject_var_to_tree_ui(self, path, v_type, tab_idx):
        tree = self.debug_trees.get(tab_idx)
        if not tree: return
        parts = re.findall(r'^[a-zA-Z_]\w*|\.[a-zA-Z_]\w*|\[\d+\]', path)
        if not parts: return
        current_parent = None
        current_path_accumulator = ""

        for i, part in enumerate(parts):
            current_path_accumulator += part
            display_name = part.lstrip('.')  
            found_child = None
            if current_parent is None:
                for idx in range(tree.topLevelItemCount()):
                    if tree.topLevelItem(idx).text(0) == display_name:
                        found_child = tree.topLevelItem(idx); break
            else:
                for idx in range(current_parent.childCount()):
                    if current_parent.child(idx).text(0) == display_name:
                        found_child = current_parent.child(idx); break

            if not found_child:
                child_type = self.db.get_var_type(current_path_accumulator, tab_idx) or "{未知}"
                if child_type == "{未知}" and i < len(parts) - 1: child_type = "struct/array"

                node_info = self.type_info_for_path(current_path_accumulator)
                is_container = ((node_info is not None and not scalar_size(node_info)) or
                                ("[" in child_type and not re.search(r'\[\d+\]$', current_path_accumulator)) or
                                i < len(parts) - 1 or child_type == "struct/array")
                val_display = "{结构体/数组}" if is_container else "读取中..."
                new_item = QTreeWidgetItem([display_name, child_type, val_display])
                new_item.setData(0, Qt.ItemDataRole.UserRole, current_path_accumulator)
                
                if current_parent is None: tree.addTopLevelItem(new_item)
                else: current_parent.addChild(new_item)
                found_child = new_item
            current_parent = found_child
        if current_parent is not None:
            key = f"{tab_idx}:{path}"
            state = self.inline_slider_states.get(key)
            if state and key not in self.inline_slider_widgets:
                self.enable_inline_slider(tree, current_parent, path, state)
