"""Background workers for flashing, probe cleanup, and high-speed sampling."""

from __future__ import annotations

import os
import socket
import sqlite3
import subprocess
import tempfile
import threading
import time
from collections import OrderedDict

from PyQt6.QtCore import QThread, pyqtSignal

from .core import (
    ElfDatabase,
    connect_openocd_tcl,
    decode_openocd_memory_response,
    decode_sample_value,
    infer_scalar_from_type_name,
    jlink_dll_path,
    launch_openocd,
    receive_tcl_response,
    scan_debugger_installations,
    scalar_size,
    stop_managed_openocd,
    validate_openocd_config,
)

try:
    import pylink
except ImportError:
    pylink = None


class DebuggerDiscoveryWorker(QThread):
    """Search fixed disks for debugger installations without blocking Qt."""

    progress_signal = pyqtSignal(object, object, int, str)
    finished_signal = pyqtSignal(object, object)

    def run(self):
        def report(jlink_paths, openocd_paths, visited, drive):
            if not self.isInterruptionRequested():
                self.progress_signal.emit(jlink_paths, openocd_paths, visited, drive)

        jlink_paths, openocd_paths = scan_debugger_installations(
            stop_requested=self.isInterruptionRequested,
            progress=report,
        )
        if not self.isInterruptionRequested():
            self.finished_signal.emit(jlink_paths, openocd_paths)

    def stop(self, wait_ms=1200):
        self.requestInterruption()
        return self.wait(max(0, int(wait_ms)))


class ElfParseWorker(QThread):
    """Parse ELF/DWARF away from the GUI thread."""

    result_ready = pyqtSignal(bool, object, str)

    def __init__(self, elf_path, parent=None):
        super().__init__(parent)
        self.elf_path = elf_path

    def run(self):
        try:
            database = ElfDatabase()
            database.load(self.elf_path)
            self.result_ready.emit(True, database, "")
        except Exception as exc:
            self.result_ready.emit(False, None, str(exc))


def build_contiguous_read_blocks(channels, max_bytes=256):
    """Group only touching/overlapping addresses, never unsafe unread gaps."""
    blocks = []
    for channel in sorted(channels, key=lambda item: (item["addr"], item["width"])):
        start = int(channel["addr"])
        end = start + int(channel["width"])
        if blocks:
            block = blocks[-1]
            merged_end = max(block[1], end)
            if start <= block[1] and merged_end - block[0] <= int(max_bytes):
                block[1] = merged_end
                block[2].append(channel)
                continue
        blocks.append([start, end, [channel]])
    return [(start, end - start, members) for start, end, members in blocks]


def read_jlink_blocks(jlink, read_blocks):
    """Read channels as aligned 32-bit words and decode them into a packet.

    Byte-wise block reads can tear a float/int when the target updates it
    between byte transactions; aligned word reads are atomic per 32-bit word.
    """
    packet = {}
    for block_start, block_size, members in read_blocks:
        aligned_start = int(block_start) & ~0x3
        aligned_end = (int(block_start) + int(block_size) + 3) & ~0x3
        word_count = (aligned_end - aligned_start) // 4
        words = jlink.memory_read32(aligned_start, word_count)
        if not words or len(words) < word_count:
            raise RuntimeError("J-Link contiguous read returned too few words")
        block = b"".join(
            int(word & 0xFFFFFFFF).to_bytes(4, "little")
            for word in words[:word_count]
        )
        for channel in members:
            offset = channel["addr"] - aligned_start
            raw = int.from_bytes(block[offset:offset + channel["width"]], "little")
            packet[channel["ch_idx"]] = decode_sample_value(raw, channel)
    return packet

class ElfFlashWorker(QThread):
    """Run J-Link Commander and reconnect without blocking the Qt GUI."""

    finished_signal = pyqtSignal(bool, str, object)

    def __init__(self, commander, jlink_dir, elf_path, flash_device, connect_device, parent=None):
        super().__init__(parent)
        self.commander = commander
        self.jlink_dir = jlink_dir
        self.elf_path = elf_path
        self.flash_device = flash_device
        self.connect_device = connect_device

    def _reconnect_without_reset(self):
        if pylink is None: return None
        dll_file = jlink_dll_path(self.jlink_dir)
        link = pylink.JLink(lib=pylink.library.Library(dllpath=dll_file))
        link.open()
        link.set_tif(pylink.enums.JLinkInterfaces.SWD)
        link.connect(self.connect_device, speed=4000)
        return link

    def run(self):
        script_path = ""
        run_commander = self.commander
        command_device = self.flash_device
        success = False
        message = ""
        link = None
        try:
            if not os.path.isfile(self.commander):
                raise FileNotFoundError(f"找不到 J-Link Commander：{self.commander}")
            if not os.path.isfile(self.elf_path):
                raise FileNotFoundError(f"找不到 ELF / AXF：{self.elf_path}")
            if not self.flash_device.strip() or not self.connect_device.strip():
                raise ValueError("J-Link 烧录设备名和连接设备名不能为空")
            if any(character in self.elf_path for character in ('"', "\r", "\n")):
                raise ValueError("ELF / AXF 路径不能包含双引号或换行符")
            with tempfile.NamedTemporaryFile(
                "w", suffix=".jlink", encoding="utf-8", newline="\n", delete=False
            ) as script:
                script_path = script.name
                # Reset commands are permitted only because this worker is
                # created by an explicitly confirmed Flash button action.
                script.write("r\n")
                script.write(f'loadfile "{self.elf_path}"\n')
                script.write("r\n")
                script.write("qc\n")
            creationflags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
            process_env = os.environ.copy()
            process_env["PATH"] = self.jlink_dir + os.pathsep + process_env.get("PATH", "")
            command = [run_commander, "-device", command_device]
            command.extend([
                "-if", "SWD",
                "-speed", "4000",
                "-autoconnect", "1",
                "-ExitOnError", "1",
                "-CommanderScript", script_path,
            ])
            result = subprocess.run(
                command,
                cwd=self.jlink_dir,
                env=process_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
                timeout=180,
                creationflags=creationflags,
            )
            output = result.stdout or ""
            failed = result.returncode != 0 or any(
                token in output.lower() for token in (
                    "error:",
                    "failed to",
                    "cannot connect",
                    "no valid device",
                    "unknown to this software version",
                    "could not find",
                )
            )
            if failed:
                message = output[-4000:] or f"JLink.exe 退出码：{result.returncode}"
            else:
                success = True
                message = f"ELF / AXF 已烧录并复位运行：\n{self.elf_path}"
        except subprocess.TimeoutExpired:
            message = "J-Link 烧录超过 180 秒，已停止等待。"
        except Exception as exc:
            message = str(exc)
        finally:
            if script_path:
                try: os.remove(script_path)
                except OSError: pass
            try:
                link = self._reconnect_without_reset()
            except Exception as exc:
                message += f"\n\n烧录后非复位重连失败：{exc}"
            self.finished_signal.emit(success, message, link)


class OpenOcdFlashWorker(QThread):
    """Flash an ELF and restore the managed OpenOCD debug instance."""

    finished_signal = pyqtSignal(bool, str, bool)

    def __init__(self, config, elf_path, parent=None):
        super().__init__(parent)
        self.config = config
        self.elf_path = elf_path

    def run(self):
        success = False
        backend_ready = False
        message = ""
        stopped = False
        try:
            details = validate_openocd_config(self.config)
            if not os.path.isfile(self.elf_path):
                raise FileNotFoundError(f"找不到 ELF / AXF：{self.elf_path}")
            if any(character in self.elf_path for character in ('"', "\r", "\n")):
                raise ValueError("ELF / AXF 路径不能包含双引号或换行符")

            stopped = True
            stop_managed_openocd(self.config)
            openocd_elf = os.path.abspath(self.elf_path).replace("\\", "/")
            command = [details["executable"], *self.config.get_openocd_args()]
            command.extend(("-c", f'program "{openocd_elf}" verify reset exit'))
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            result = subprocess.run(
                command,
                cwd=os.path.dirname(details["executable"]),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
                timeout=180,
                creationflags=creationflags,
            )
            output = result.stdout or ""
            output_lower = output.lower()
            failed = result.returncode != 0 or any(
                token in output_lower for token in (
                    "** programming failed **",
                    "verification failed",
                    "failed to write",
                    "failed to erase",
                    "error: flash",
                )
            )
            if failed:
                message = output[-4000:] or f"OpenOCD 退出码：{result.returncode}"
            else:
                success = True
                message = f"ELF / AXF 已通过 OpenOCD 烧录、校验并复位运行：\n{self.elf_path}"
        except subprocess.TimeoutExpired:
            message = "OpenOCD 烧录超过 180 秒，已停止等待。"
        except Exception as exc:
            message = str(exc)
        finally:
            if stopped:
                try:
                    launch_openocd(self.config)
                    backend_ready = True
                except Exception as exc:
                    message += f"\n\n烧录后 OpenOCD 调试后端重启失败：{exc}"
            self.finished_signal.emit(success, message, backend_ready)


class BackendCloseWorker(QThread):
    """Release a native probe handle without ever blocking the Qt GUI thread."""

    finished_signal = pyqtSignal(str)

    def __init__(self, link, jlink_lock=None, parent=None):
        super().__init__(parent)
        self.link = link
        self.jlink_lock = jlink_lock or threading.RLock()

    def run(self):
        error = ""
        try:
            if self.link:
                with self.jlink_lock:
                    self.link.close()
        except Exception as exc:
            error = str(exc)
        finally:
            self.link = None
            self.finished_signal.emit(error)


class BackendReconnectWorker(QThread):
    """Recreate either backend without blocking the GUI thread."""

    finished_signal = pyqtSignal(bool, str, object)

    def __init__(self, config, jlink_lock=None, parent=None):
        super().__init__(parent)
        self.config = config
        self.jlink_lock = jlink_lock or threading.RLock()

    def run(self):
        backend = None
        try:
            if self.config.backend_mode == "OPENOCD":
                stop_managed_openocd(self.config)
                launch_openocd(self.config)
                backend = connect_openocd_tcl(self.config, timeout=0.5)
            else:
                if pylink is None:
                    raise RuntimeError("缺少 pylink-square，无法连接 J-Link")
                dll_file = jlink_dll_path(self.config.jlink_dll_dir)
                backend = pylink.JLink(lib=pylink.library.Library(dllpath=dll_file))
                with self.jlink_lock:
                    backend.open()
                    backend.set_tif(pylink.enums.JLinkInterfaces.SWD)
                    backend.connect(self.config.jlink_connect_device, speed=4000)
            self.finished_signal.emit(True, "", backend)
        except Exception as exc:
            if backend:
                try:
                    backend.close()
                except Exception:
                    pass
            self.finished_signal.emit(False, str(exc), None)


class LowSpeedReadWorker(QThread):
    """Read visible table values without blocking the Qt event loop."""

    finished_signal = pyqtSignal(object, str)

    def __init__(self, config, requests, jlink_instance=None, jlink_lock=None, parent=None):
        super().__init__(parent)
        self.config = config
        self.requests = list(requests)
        self.jlink = jlink_instance
        self.jlink_lock = jlink_lock or threading.RLock()
        self.running = True
        self.active_socket = None

    @staticmethod
    def _openocd_bytes(response, size):
        values = []
        for line in response.splitlines():
            if ":" not in line:
                continue
            for token in line.split(":", 1)[1].split():
                values.append(int(token, 16) & 0xFF)
        if len(values) < size:
            raise RuntimeError("OpenOCD 返回的内存字节不足")
        return bytes(values[:size])

    def run(self):
        results = {}
        error = ""
        sock = None
        try:
            if self.config.backend_mode == "OPENOCD":
                sock = connect_openocd_tcl(self.config, timeout=0.3)
                self.active_socket = sock
                for key, address, size in self.requests:
                    if not self.running:
                        break
                    sock.sendall(f"mdb {hex(address)} {size}\x1a".encode("utf-8"))
                    results[key] = self._openocd_bytes(receive_tcl_response(sock), size)
            else:
                if not self.jlink:
                    raise RuntimeError("J-Link 链路未连接")
                for key, address, size in self.requests:
                    if not self.running:
                        break
                    with self.jlink_lock:
                        results[key] = bytes(self.jlink.memory_read8(address, size))
        except Exception as exc:
            error = str(exc)
        finally:
            if sock:
                try:
                    sock.close()
                except OSError:
                    pass
            self.active_socket = None
            self.finished_signal.emit(results, error)

    def stop(self, wait_ms=250):
        self.running = False
        sock = self.active_socket
        if sock:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
            self.active_socket = None
        return self.wait(max(0, int(wait_ms)))


class VariableWriteWorker(QThread):
    """Serialize RAM writes and collapse pending slider updates by variable."""

    finished_signal = pyqtSignal(str, int, bool, str, object)

    def __init__(self, config, jlink_instance=None, jlink_lock=None, parent=None):
        super().__init__(parent)
        self.config = config
        self.jlink = jlink_instance
        self.jlink_lock = jlink_lock or threading.RLock()
        self._condition = threading.Condition()
        self._pending = OrderedDict()
        self._running = True
        self._sequence = 0
        self._active_socket = None

    def update_jlink(self, instance):
        with self._condition:
            self.jlink = instance

    def submit(self, key, address, data, value=None):
        with self._condition:
            self._sequence += 1
            sequence = self._sequence
            self._pending.pop(str(key), None)
            self._pending[str(key)] = (sequence, int(address), bytes(data), value)
            self._condition.notify()
            return sequence

    def cancel_pending(self):
        with self._condition:
            self._pending.clear()

    def _write_openocd(self, address, data):
        sock = connect_openocd_tcl(self.config, timeout=0.5)
        self._active_socket = sock
        try:
            for offset, value in enumerate(data):
                sock.sendall(f"mwb {hex(address + offset)} {value}\x1a".encode("utf-8"))
                response = receive_tcl_response(sock)
                if "ERROR" in response.upper():
                    raise RuntimeError(response or "OpenOCD 内存写入失败")
        finally:
            self._active_socket = None
            sock.close()

    def run(self):
        while True:
            with self._condition:
                while self._running and not self._pending:
                    self._condition.wait()
                if not self._running:
                    break
                key, request = self._pending.popitem(last=False)
            sequence, address, data, value = request
            try:
                if self.config.backend_mode == "OPENOCD":
                    self._write_openocd(address, data)
                else:
                    link = self.jlink
                    if link is None:
                        raise RuntimeError("J-Link 链路未连接")
                    with self.jlink_lock:
                        link.memory_write8(address, list(data))
                self.finished_signal.emit(key, sequence, True, "", value)
            except Exception as exc:
                self.finished_signal.emit(key, sequence, False, str(exc), value)

    def stop(self, wait_ms=300):
        with self._condition:
            self._running = False
            self._pending.clear()
            self._condition.notify_all()
        sock = self._active_socket
        if sock:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        return self.wait(max(0, int(wait_ms)))


class SampleHistoryWriter(QThread):
    """Batch bounded waveform history into SQLite without blocking the UI."""

    error_signal = pyqtSignal(str)
    MAX_ROWS = 1_000_000

    def __init__(self, database_path, profile_id, parent=None):
        super().__init__(parent)
        self.database_path = str(database_path)
        self.profile_id = int(profile_id)
        self._condition = threading.Condition()
        self._pending = []
        self._running = True

    def submit(self, rows):
        if not rows:
            return
        with self._condition:
            self._pending.extend(rows)
            if len(self._pending) > 50_000:
                self._pending = self._pending[-50_000:]
            self._condition.notify()

    def run(self):
        connection = None
        try:
            connection = sqlite3.connect(self.database_path, timeout=5.0)
            connection.execute("PRAGMA journal_mode=DELETE")
            connection.execute("PRAGMA synchronous=NORMAL")
            inserted_since_prune = 0
            while True:
                with self._condition:
                    if self._running and not self._pending:
                        self._condition.wait(timeout=0.25)
                    rows, self._pending = self._pending, []
                    should_stop = not self._running and not rows
                if should_stop:
                    break
                if not rows:
                    continue
                connection.executemany(
                    "INSERT INTO sample_history(profile_id, session_id, time_ms, variable, value) "
                    "VALUES (?, ?, ?, ?, ?)",
                    ((self.profile_id, *row) for row in rows),
                )
                connection.commit()
                inserted_since_prune += len(rows)
                if inserted_since_prune >= 50_000:
                    connection.execute(
                        "DELETE FROM sample_history WHERE profile_id=? AND id <= COALESCE(("
                        "SELECT id FROM sample_history WHERE profile_id=? "
                        "ORDER BY id DESC LIMIT 1 OFFSET ?), 0)",
                        (self.profile_id, self.profile_id, self.MAX_ROWS),
                    )
                    connection.commit()
                    inserted_since_prune = 0
        except Exception as exc:
            self.error_signal.emit(str(exc))
        finally:
            if connection is not None:
                connection.close()

    def stop(self, wait_ms=1500):
        with self._condition:
            self._running = False
            self._condition.notify_all()
        return self.wait(max(0, int(wait_ms)))


class HistoryClearWorker(QThread):
    """Stop history writing, delete stored rows and VACUUM the DB off the UI thread."""

    finished_signal = pyqtSignal(int, str)

    def __init__(self, database_path, profile_id, writer=None):
        super().__init__()
        self.database_path = str(database_path)
        self.profile_id = int(profile_id)
        self.writer = writer

    def run(self):
        removed = 0
        error = ""
        try:
            if self.writer is not None:
                try:
                    self.writer.stop(wait_ms=1500)
                except Exception:  # noqa: BLE001
                    pass
            connection = sqlite3.connect(self.database_path, timeout=30.0)
            try:
                connection.execute("PRAGMA journal_mode=DELETE")
                cursor = connection.execute(
                    "SELECT COUNT(*) FROM sample_history WHERE profile_id=?",
                    (self.profile_id,),
                )
                row = cursor.fetchone()
                removed = int(row[0]) if row else 0
                connection.execute(
                    "DELETE FROM sample_history WHERE profile_id=?",
                    (self.profile_id,),
                )
                connection.commit()
                connection.execute("VACUUM")
            finally:
                connection.close()
        except Exception as exc:  # noqa: BLE001
            error = str(exc)
        self.finished_signal.emit(int(removed), str(error))


class HighSpeedSamplingWorker(QThread):
    data_received = pyqtSignal(list)
    link_lost = pyqtSignal(str)

    def __init__(self, config, active_channels, sample_delay, jlink_instance=None, elf_db=None, jlink_lock=None):
        super().__init__()
        self.config = config
        self.channels = active_channels 
        self.sample_delay = sample_delay
        self.jlink = jlink_instance
        self.jlink_lock = jlink_lock or threading.RLock()
        self.elf_db = elf_db
        self.running = True
        self.is_link_alive = False  
        self.active_socket = None
        self._link_loss_reported = False

    def _report_link_lost(self, error):
        if self._link_loss_reported or not self.running:
            return
        self._link_loss_reported = True
        message = str(error or "调试后端通信中断")
        self.link_lost.emit(message)

    def run(self):
        s = None
        parsed_channels = []
        for ch_idx, (addr_hex, v_type, path) in self.channels.items():
            addr_int = int(addr_hex, 16)
            info = None
            if self.elf_db and not path.startswith(("0x", "0X")):
                try: info = self.elf_db.resolve(path)[1]
                except Exception: pass
            inferred_width, inferred_float, inferred_signed = infer_scalar_from_type_name(v_type)
            width = scalar_size(info) if info else inferred_width
            if width not in (1, 2, 4, 8):
                width = inferred_width
            encoding = int(info.get("encoding", 0) or 0) if info else 0
            parsed_channels.append({
                'ch_idx': ch_idx, 'addr': addr_int, 'width': width, 
                'is_float': encoding == 0x04 if info else inferred_float,
                'is_signed': encoding in (0x05, 0x06) if info else inferred_signed,
                'byte_read': (width == 2 and addr_int % 2 != 0) or (width >= 4 and addr_int % 4 != 0),
            })
        read_blocks = build_contiguous_read_blocks(parsed_channels)

        if self.config.backend_mode == "OPENOCD":
            if not parsed_channels:
                use_block_read = False
                merged_cmd_bytes = b""
            else:
                addrs = [c['addr'] for c in parsed_channels]
                block_start = min(addrs) & ~0x3
                block_end = (max(c['addr'] + c['width'] for c in parsed_channels) + 3) & ~0x3
                word_count = (block_end - block_start) // 4
                use_block_read = (
                    (block_end - block_start) <= 128
                    and len(parsed_channels) > 1
                    and len(read_blocks) == 1
                    and block_start == min(addrs)
                    and block_end == max(c['addr'] + c['width'] for c in parsed_channels)
                    and all(c['width'] <= 4 and not c['byte_read'] for c in parsed_channels)
                )
                def read_command(channel):
                    width = channel['width']
                    if channel['byte_read']: return f"mdb {hex(channel['addr'])} {width}"
                    if width == 1: return f"mdb {hex(channel['addr'])}"
                    if width == 2: return f"mdh {hex(channel['addr'])}"
                    if width == 4: return f"mdw {hex(channel['addr'])}"
                    return f"mdb {hex(channel['addr'])} {width}"
                merged_cmd = f"mdw {hex(block_start)} {word_count}\x1a" if use_block_read else " ; ".join(read_command(c) for c in parsed_channels) + "\x1a"
                merged_cmd_bytes = merged_cmd.encode('utf-8')

            def connect_openocd():
                return connect_openocd_tcl(self.config, timeout=0.3)

            try:
                s = connect_openocd()
                self.active_socket = s
                self.is_link_alive = True
            except Exception as exc:
                self.is_link_alive = False
                self._report_link_lost(exc)
                return

        local_batch = []
        last_flush_time = time.time()

        while self.running:
            t_now = time.time()
            packet = {}
            if self.config.backend_mode == "OPENOCD":
                if not merged_cmd_bytes:
                    time.sleep(0.04)
                    continue
                if not self.is_link_alive:
                    self._report_link_lost("OpenOCD 调试连接已断开")
                    break
                try:
                    s.sendall(merged_cmd_bytes)
                    res = receive_tcl_response(s)
                    packet = decode_openocd_memory_response(
                        res,
                        parsed_channels,
                        block_start if use_block_read else None,
                        word_count if use_block_read else None,
                    )
                except Exception as exc:
                    self.is_link_alive = False
                    if s:
                        try: s.close()
                        except Exception: pass
                    s = None
                    self.active_socket = None
                    self._report_link_lost(exc)
                    break
            else:
                if self.jlink:
                    try:
                        with self.jlink_lock:
                            packet = read_jlink_blocks(self.jlink, read_blocks)
                        self.is_link_alive = True
                    except Exception as exc:
                        self.is_link_alive = False
                        self._report_link_lost(exc)
                        break
                else:
                    self.is_link_alive = False
                    self._report_link_lost("J-Link 调试连接已断开")
                    break

            if packet: local_batch.append((t_now, packet))
            # Keep Qt event traffic bounded at high sample rates.  A signal
            # carries a batch, so emitting once per 20 samples can otherwise
            # enqueue hundreds of GUI events per second at 8 kHz.
            if len(local_batch) >= 512 or (t_now - last_flush_time > 0.025):
                if self.running and local_batch: self.data_received.emit(local_batch)
                local_batch, last_flush_time = [], t_now
            if self.sample_delay > 0: time.sleep(self.sample_delay)

        if s: 
            try: s.close()
            except: pass
        self.active_socket = None

    def stop(self, wait_ms=250):
        self.running = False
        sock = self.active_socket
        if sock:
            try: sock.shutdown(socket.SHUT_RDWR)
            except Exception: pass
            try: sock.close()
            except Exception: pass
            self.active_socket = None
        return self.wait(max(0, int(wait_ms)))
