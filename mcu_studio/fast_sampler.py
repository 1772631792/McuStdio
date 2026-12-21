"""Standalone J-Link fast polling child process (no Qt/GIL contention).

The GUI process starts this module (or the frozen EXE with --fast-sampler),
writes one JSON configuration line to stdin, then reads length-prefixed
pickle frames from stdout:
    (timestamped_batch, measured_rate_hz_or_none)
Running the polling loop in a separate OS process keeps waveform sampling
timestamps free from GUI rendering / Python GIL stalls in the main process.
"""

from __future__ import annotations

import ctypes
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


def _read_frame(reader, specs):
    with _NO_LOCK:
        for block_start, block_size, buffer, _decoders in specs:
            result = reader(block_start, block_size, buffer)
            if isinstance(result, int) and result not in (0, block_size):
                raise RuntimeError(f"J-Link ReadMem error {result}")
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


class _NoLock:
    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


_NO_LOCK = _NoLock()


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
    import pylink
    from .core import jlink_dll_path

    dll_path = jlink_dll_path(config["jlink_dll_dir"])
    link = pylink.JLink(lib=pylink.library.Library(dllpath=dll_path))
    link.open()
    link.set_tif(pylink.enums.JLinkInterfaces.SWD)
    link.connect(config["connect_device"], speed=int(config["speed_khz"]))
    reader = link._dll.JLINKARM_ReadMem
    channels = list(config["channels"])
    specs = _build_decoders(channels, list(config["blocks"]))
    target_interval = max(0.0, float(config.get("target_interval", 0.0)))
    packet_interval = 0.02

    def send(batch, rate=None):
        payload = pickle.dumps((batch, rate), protocol=4)
        sock.sendall(struct.pack("<I", len(payload)) + payload)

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
            packet = _read_frame(reader, specs)
            batch.append((t_now, packet))
            rate_rounds += 1
            rate_value = None
            if cycle_start - rate_window_start >= 0.5:
                rate_value = rate_rounds / (cycle_start - rate_window_start)
                rate_rounds = 0
                rate_window_start = cycle_start
            if (len(batch) >= 512 or cycle_start - last_send >= packet_interval
                    or rate_value is not None):
                send(batch, rate_value)
                batch = []
                last_send = cycle_start
            if target_interval > 0.0:
                next_deadline += target_interval
                now = time.perf_counter()
                if next_deadline <= now:
                    if now - next_deadline > target_interval:
                        next_deadline = now
                else:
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
