"""Standalone J-Link fast polling child process (no Qt/GIL contention).

The GUI process starts this module (or the frozen EXE with --fast-sampler),
writes one JSON configuration line to stdin, then reads length-prefixed
pickle frames from a localhost TCP socket:
    (timestamped_batch, measured_rate_hz_or_none, table_payload)

The child also services the low-rate watch-table reads (published by the GUI
through a small JSON file) during idle gaps in the waveform pacing, avoiding
cross-process J-Link contention and GUI-GIL induced sampling gaps.
"""

from __future__ import annotations

import ctypes
import gc
import json
import os
import pickle
import socket
import struct
import sys
import time


def _build_decoders(channels, blocks):
    specs = []
    for block in blocks:
        buffer = ctypes.create_string_buffer(int(block["size"]))
        decoders = []
        for member in block["members"]:
            channel = channels[int(member["index"])]
            width = int(channel["width"])
            is_float = bool(channel.get("is_float"))
            signed = bool(channel.get("is_signed"))
            bit_size = int(channel.get("bit_size", 0) or 0)
            bit_shift = int(channel.get("bit_shift", 0) or 0)
            offset = int(member["offset"])
            if bit_size:
                kind = "bit"
                unpacker = struct.Struct({1: "<B", 2: "<H", 4: "<I", 8: "<Q"}[width])
            elif is_float:
                kind = "float"
                unpacker = struct.Struct("<f" if width == 4 else "<d")
            else:
                kind = "int"
                fmt = {
                    1: "<b" if signed else "<B",
                    2: "<h" if signed else "<H",
                    4: "<i" if signed else "<I",
                    8: "<q" if signed else "<Q",
                }[width]
                unpacker = struct.Struct(fmt)
            decoders.append((
                int(channel["ch_idx"]), offset, unpacker, kind,
                bit_size, bit_shift, signed,
            ))
        specs.append((int(block["start"]), int(block["size"]), buffer, decoders))
    return specs


def _raise_process_priority():
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.GetCurrentProcess()
        # HIGH_PRIORITY_CLASS (0x80); fall back to ABOVE_NORMAL if denied.
        if not kernel32.SetPriorityClass(handle, 0x00000080):
            kernel32.SetPriorityClass(handle, 0x00008000)
    except Exception:
        pass


def main():
    config_line = sys.stdin.buffer.readline()
    if not config_line:
        return 2
    config = json.loads(config_line.decode("utf-8"))
    sock = socket.create_connection(("127.0.0.1", int(config["port"])), timeout=5.0)
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
    gc.disable()
    _raise_process_priority()
    import pylink
    from .core import jlink_dll_path

    dll_path = jlink_dll_path(config["jlink_dll_dir"])
    link = pylink.JLink(
        lib=pylink.library.Library(dllpath=dll_path),
        log=lambda message: None,
        detailed_log=lambda message: None,
        error=lambda message: None,
        warn=lambda message: None,
    )
    link.open()
    link.set_tif(pylink.enums.JLinkInterfaces.SWD)
    link.connect(config["connect_device"], speed=int(config["speed_khz"]))
    reader = link._dll.JLINKARM_ReadMem
    try:
        reader.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
        reader.restype = ctypes.c_int32
    except Exception:
        pass
    channels = list(config["channels"])
    specs = _build_decoders(channels, list(config["blocks"]))
    target_interval = max(0.0, float(config.get("target_interval", 0.0)))
    table_path = str(config.get("table_path", "") or "")
    packet_interval = 0.02

    def send(batch, rate=None, table_payload=None):
        payload = pickle.dumps((batch, rate, table_payload or []), protocol=4)
        sock.sendall(struct.pack("<I", len(payload)) + payload)

    def read_wave_packet():
        for block_start, block_size, buffer, _decoders in specs:
            result = reader(block_start, block_size, buffer)
            if isinstance(result, int) and result != int(block_size):
                raise RuntimeError(f"J-Link ReadMem short read: expected {block_size}, got {result}")
        packet = {}
        for _start, _size, buffer, decoders in specs:
            for ch_idx, offset, unpacker, kind, bit_size, bit_shift, signed in decoders:
                raw = unpacker.unpack_from(buffer, offset)[0]
                if kind == "float":
                    packet[ch_idx] = float(raw)
                elif kind == "bit":
                    value = (int(raw) >> bit_shift) & ((1 << bit_size) - 1)
                    if signed and value & (1 << (bit_size - 1)):
                        value -= 1 << bit_size
                    packet[ch_idx] = float(value)
                else:
                    packet[ch_idx] = float(raw)
        return packet

    def read_table_bytes(address, size):
        buffer = ctypes.create_string_buffer(int(size))
        result = reader(int(address), int(size), buffer)
        if isinstance(result, int) and result != int(size):
            raise RuntimeError(f"J-Link table ReadMem short read: {result}")
        return buffer.raw[:int(size)]

    table_requests = []
    table_done = {}
    table_interval = 0.2
    table_cursor = 0
    table_file_stamp = None
    next_table_file_check = 0.0
    next_table_due = 0.0

    wall_anchor = time.time()
    perf_anchor = time.perf_counter()
    last_send = perf_anchor
    rate_window_start = perf_anchor
    rate_rounds = 0
    next_deadline = perf_anchor
    batch = []
    try:
        while True:
            cycle_start = time.perf_counter()
            t_now = wall_anchor + (cycle_start - perf_anchor)
            packet = read_wave_packet()
            batch.append((t_now, packet))
            rate_rounds += 1
            rate_value = None
            if cycle_start - rate_window_start >= 0.5:
                rate_value = rate_rounds / (cycle_start - rate_window_start)
                rate_rounds = 0
                rate_window_start = cycle_start
            if target_interval > 0.0:
                next_deadline += target_interval
                if next_deadline <= cycle_start:
                    if cycle_start - next_deadline > target_interval:
                        next_deadline = cycle_start
            table_payload = []
            now = time.perf_counter()
            if table_path and now >= next_table_file_check:
                next_table_file_check = now + 0.1
                try:
                    stat_result = os.stat(table_path)
                    stamp = (stat_result.st_mtime_ns, stat_result.st_size)
                    if stamp != table_file_stamp:
                        with open(table_path, "rb") as handle:
                            raw = handle.read()
                        if raw:
                            requests = []
                            interval = table_interval
                            for text_line in raw.decode("utf-8", errors="replace").splitlines():
                                text_line = text_line.strip()
                                if not text_line:
                                    continue
                                if text_line.startswith("interval "):
                                    try:
                                        interval = max(0.02, float(text_line.split(None, 1)[1]))
                                    except ValueError:
                                        pass
                                    continue
                                parts = text_line.split()
                                if len(parts) == 3:
                                    try:
                                        requests.append([int(parts[0]), int(parts[1]), int(parts[2])])
                                    except ValueError:
                                        pass
                            valid_keys = {(int(item[1]), int(item[2])) for item in requests}
                            table_done = {
                                key: value for key, value in table_done.items()
                                if key in valid_keys
                            }
                            table_requests = requests
                            table_interval = interval
                            table_cursor = 0
                            table_file_stamp = stamp
                except (OSError, ValueError, TypeError):
                    pass
            if table_requests and now >= next_table_due:
                # Use pacing slack first; when polling already saturates the
                # bus, read just one small field per table tick so waveform
                # timing isn't disrupted by multi-millisecond table batches.
                reads = []
                total_bytes = 0
                base_cursor = table_cursor % len(table_requests)
                cursor = base_cursor
                slack = (next_deadline - time.perf_counter()) if target_interval > 0 else 0.0
                while len(reads) < 8 and total_bytes < 1024:
                    if target_interval > 0 and slack < 0.00035:
                        break
                    key, address, size = table_requests[cursor % len(table_requests)]
                    try:
                        data = read_table_bytes(address, size)
                    except Exception:
                        reads = []
                        break
                    reads.append((key, data))
                    table_done[(int(address), int(size))] = True
                    total_bytes += int(size)
                    cursor += 1
                    if target_interval > 0:
                        slack = next_deadline - time.perf_counter()
                    if cursor - base_cursor >= len(table_requests):
                        break
                if not reads:
                    # Startup / newly visible table rows always get their first
                    # value even when waveform polling is saturated.  Once a
                    # field has a value, saturated mode keeps strict waveform
                    # priority and refreshes tables only during slack.
                    cursor = base_cursor
                    scanned = 0
                    while (len(reads) < 8 and total_bytes < 1024
                           and scanned < len(table_requests)):
                        key, address, size = table_requests[cursor % len(table_requests)]
                        cursor += 1
                        scanned += 1
                        if table_done.get((int(address), int(size))):
                            continue
                        if int(size) > 8:
                            continue
                        try:
                            data = read_table_bytes(address, size)
                        except Exception:
                            reads = []
                            break
                        reads.append((key, data))
                        table_done[(int(address), int(size))] = True
                        total_bytes += int(size)
                if table_requests:
                    next_table_due = time.perf_counter() + table_interval
                if reads:
                    table_cursor = cursor % len(table_requests)
                    table_payload = reads
            if (len(batch) >= 512 or cycle_start - last_send >= packet_interval
                    or rate_value is not None or table_payload):
                send(batch, rate_value, table_payload)
                batch = []
                last_send = cycle_start
            if target_interval > 0.0:
                while True:
                    now = time.perf_counter()
                    if now >= next_deadline:
                        break
                    if now - last_send >= packet_interval:
                        send(batch, None)
                        batch = []
                        last_send = now
                    remaining = next_deadline - now
                    if remaining > 0.0015:
                        time.sleep(min(0.004, remaining - 0.0015))
    except (BrokenPipeError, ConnectionError, KeyboardInterrupt, SystemExit):
        pass
    except Exception as exc:  # noqa: BLE001
        try:
            sys.stderr.write(f"fast_sampler: {exc}\n")
            sys.stderr.flush()
        except Exception:
            pass
        return 1
    finally:
        try:
            sock.close()
        except Exception:
            pass
        try:
            link.close()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
