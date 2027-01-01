"""Background workers for flashing, probe cleanup, and high-speed sampling."""

from __future__ import annotations

import atexit
import math
import os
import re
import socket
import sqlite3
import subprocess
import tempfile
import csv
import ctypes
import heapq
import json
import pickle
import struct
import numpy as np
import shutil
import sys
import threading
import time
from collections import OrderedDict, deque

from PyQt6.QtCore import QThread, pyqtSignal

from . import runtime_objects as runtime_objects
from .history_recording import RawHistoryReader, read_sidecar, write_sidecar
from .core import (
    ElfDatabase,
    build_openocd_bulk_read_command,
    build_openocd_flash_program_command,
    build_openocd_write_command,
    connect_openocd_tcl,
    decode_openocd_bulk_read_response,
    decode_openocd_memory_response,
    decode_sample_value,
    elf_flash_segments,
    flash_boost_speed_khz,
    build_merged_csv_rows,
    infer_scalar_from_type_name,
    jlink_connect_speed_khz,
    jlink_dll_path,
    launch_openocd,
    receive_tcl_response,
    sample_envelope,
    scan_debugger_installations,
    scalar_size,
    stop_managed_openocd,
    validate_openocd_config,
)

_ACTIVE_SAMPLER_PROCESSES = set()


def terminate_sampler_children():
    for process in list(_ACTIVE_SAMPLER_PROCESSES):
        try:
            if process is not None and process.poll() is None:
                process.kill()
        except Exception:
            pass


atexit.register(terminate_sampler_children)


try:
    import pylink
except ImportError:
    pylink = None


class VariableWriteError(RuntimeError):
    """Write validation, protocol or read-back mismatch failure."""


class VariableWriteConnectionError(VariableWriteError):
    """Probe/transport failure that invalidates the backend link."""


def _is_word_aligned_write(address, data):
    return len(data) > 0 and len(data) % 4 == 0 and int(address) % 4 == 0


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


def _range_contains(ranges, start, end):
    for range_start, range_end in ranges or ():
        if range_start <= start and end <= range_end:
            return True
    return False


def build_contiguous_read_blocks(channels, max_bytes=512, max_gap=0, allowed_ranges=None):
    """Group nearby addresses, optionally across small gaps inside one ELF range."""
    blocks = []
    for channel in sorted(channels, key=lambda item: (item["addr"], item["width"])):
        start = int(channel["addr"])
        end = start + int(channel["width"])
        if blocks:
            block = blocks[-1]
            merged_end = max(block[1], end)
            gap = max(0, start - block[1])
            within_size = merged_end - block[0] <= int(max_bytes)
            touching = start <= block[1]
            gap_ok = (
                not touching
                and gap <= int(max_gap)
                and allowed_ranges is not None
                and _range_contains(allowed_ranges, block[0] & ~0x3, (merged_end + 3) & ~0x3)
            )
            if within_size and (touching or gap_ok):
                block[1] = merged_end
                block[2].append(channel)
                continue
        blocks.append([start, end, [channel]])
    return [(start, end - start, members) for start, end, members in blocks]


# Measured JLINKARM_ReadMem (ReadMemEx access=4) cost tables for J-Link V9 on
# PY32F002A (ms).  Single transaction fixed cost is USB/DLL bound (~0.21 ms);
# per-byte cost shrinks with SWD clock.  Tables are calibrated per speed tier
# from tools/benchmark_swd_speed.py; unknown speeds scale the data term.
JLINK_READ_COST_MODEL = (
    (1, 0.237), (4, 0.237), (8, 0.254), (16, 0.297), (32, 0.385),
    (64, 0.541), (128, 0.861), (256, 1.422), (512, 2.620), (1024, 5.015),
)
JLINK_READ_COST_MODELS_BY_SPEED = {
    4000: JLINK_READ_COST_MODEL,
    6000: (
        (1, 0.224), (4, 0.224), (16, 0.259), (32, 0.350), (64, 0.491),
        (104, 0.640), (256, 1.266), (512, 2.30), (1024, 4.40),
    ),
    8000: (
        (1, 0.233), (4, 0.233), (16, 0.266), (32, 0.368), (64, 0.496),
        (104, 0.627), (256, 1.304), (512, 2.32), (1024, 4.44),
    ),
    15000: (
        (1, 0.208), (4, 0.208), (16, 0.246), (32, 0.291), (64, 0.384),
        (104, 0.499), (256, 0.995), (512, 1.85), (1024, 3.55),
    ),
}
JLINK_MAX_PLAN_BLOCK_BYTES = 1024


def jlink_read_cost_model(speed_khz=None):
    """Return measured/interpolated ReadMem cost table for the active speed."""
    try:
        speed = int(speed_khz or 0)
    except (TypeError, ValueError):
        speed = 0
    if speed <= 0:
        speed = 4000
    if speed in JLINK_READ_COST_MODELS_BY_SPEED:
        return JLINK_READ_COST_MODELS_BY_SPEED[speed]
    # Unknown speed: keep fixed transaction cost, scale per-byte term from 4MHz.
    base = JLINK_READ_COST_MODEL
    fixed = base[0][1]
    scale = 4000.0 / max(1000.0, float(speed))
    return tuple(
        (size, fixed + (cost - fixed) * scale) for size, cost in base
    )


def estimate_jlink_read_ms(size, cost_table=None):
    """Interpolated single JLINKARM_ReadMem cost for a block size in bytes."""
    size = max(1, int(size))
    table = cost_table or JLINK_READ_COST_MODEL
    if size <= table[0][0]:
        return table[0][1]
    for (size_a, cost_a), (size_b, cost_b) in zip(table, table[1:]):
        if size <= size_b:
            ratio = (size - size_a) / float(size_b - size_a)
            return cost_a + (cost_b - cost_a) * ratio
    return table[-1][1]


def build_cost_optimized_read_blocks(
    channels, allowed_ranges=None, max_bytes=JLINK_MAX_PLAN_BLOCK_BYTES,
    cost_table=None,
):
    """Pick the read-block partition with the lowest estimated ReadMem cost.

    Dynamic programming over sorted channels using the measured size/cost
    table above.  A block is only allowed to bridge a gap when the whole
    4-byte-aligned span stays inside the ELF's readable ranges, so unknown or
    peripheral addresses are never touched.  When no readable ranges are
    known, only physically contiguous channels are merged.
    """
    items = sorted(
        ((int(channel["addr"]), int(channel["width"]), channel) for channel in channels),
        key=lambda item: (item[0], item[1]),
    )
    if not items:
        return []
    if not allowed_ranges:
        return build_contiguous_read_blocks(channels, max_bytes=max_bytes, max_gap=0)
    n = len(items)
    aligned_start = [addr & ~0x3 for addr, _width, _ch in items]
    aligned_end = [(addr + width + 3) & ~0x3 for addr, width, _ch in items]
    cost_cache = {}
    table = cost_table or JLINK_READ_COST_MODEL

    def cost(span):
        value = cost_cache.get(span)
        if value is None:
            value = estimate_jlink_read_ms(span, table)
            cost_cache[span] = value
        return value

    inf = float("inf")
    best = [inf] * (n + 1)
    previous = [0] * (n + 1)
    best[0] = 0.0
    for i in range(1, n + 1):
        lo = aligned_start[i - 1]
        hi = aligned_end[i - 1]
        for j in range(i - 1, -1, -1):
            lo = min(lo, aligned_start[j])
            hi = max(hi, aligned_end[j])
            span = hi - lo
            if span > int(max_bytes):
                break
            if not _range_contains(allowed_ranges, lo, hi):
                continue
            candidate = best[j] + cost(span)
            if candidate < best[i]:
                best[i] = candidate
                previous[i] = j
    blocks = []
    index = n
    while index > 0:
        j = previous[index]
        group = items[j:index]
        lo = min(aligned_start[j:index])
        hi = max(aligned_end[j:index])
        members = [channel for _addr, _width, channel in group]
        blocks.append((lo, hi - lo, members))
        index = j
    blocks.reverse()
    return blocks


def read_jlink_raw_blocks(jlink, read_blocks):
    """Read aligned 32-bit words and return raw little-endian bytes per channel."""
    raw = {}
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
            offset = int(channel["addr"]) - aligned_start
            width = int(channel["width"])
            raw[channel["ch_idx"]] = block[offset:offset + width]
    return raw


def write_jlink_bytes(jlink, address, data):
    """Write one variable with the narrowest naturally aligned J-Link call."""
    address = int(address)
    data = bytes(data)
    size = len(data)
    if size == 1:
        jlink.memory_write8(address, [data[0]])
    elif size == 2 and address % 2 == 0 and hasattr(jlink, "memory_write16"):
        jlink.memory_write16(address, [int.from_bytes(data, "little")])
    elif size == 4 and address % 4 == 0 and hasattr(jlink, "memory_write32"):
        jlink.memory_write32(address, [int.from_bytes(data, "little")])
    elif size == 8 and address % 4 == 0 and hasattr(jlink, "memory_write32"):
        jlink.memory_write32(address, [
            int.from_bytes(data[:4], "little"),
            int.from_bytes(data[4:], "little"),
        ])
    else:
        jlink.memory_write8(address, list(data))


class _DeadlineWaiter:
    """Wait until a monotonic deadline with high-resolution sleep + short spin."""

    def __init__(self, spin_seconds=0.0008):
        self._spin = max(0.0, float(spin_seconds))
        self._timer_handle = None
        self._ctypes = None
        self._wintypes = None
        self._set_timer = None
        self._wait = None
        self._close = None
        if os.name == "nt":
            self._init_windows_timer()

    def _init_windows_timer(self):
        try:
            import ctypes
            from ctypes import wintypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            create = kernel32.CreateWaitableTimerExW
            create.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
            create.restype = wintypes.HANDLE
            set_timer = kernel32.SetWaitableTimer
            set_timer.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(wintypes.LARGE_INTEGER),
                wintypes.LONG,
                wintypes.LPVOID,
                wintypes.LPVOID,
                wintypes.BOOL,
            ]
            set_timer.restype = wintypes.BOOL
            wait = kernel32.WaitForSingleObject
            wait.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            wait.restype = wintypes.DWORD
            close = kernel32.CloseHandle
            close.argtypes = [wintypes.HANDLE]
            close.restype = wintypes.BOOL
            handle = create(None, None, 0x2, 0x1F0003)
            if handle:
                self._ctypes = ctypes
                self._wintypes = wintypes
                self._set_timer = set_timer
                self._wait = wait
                self._close = close
                self._timer_handle = handle
        except Exception:
            self._timer_handle = None

    def close(self):
        handle = getattr(self, "_timer_handle", None)
        if handle:
            try:
                self._close(handle)
            except Exception:
                pass
            self._timer_handle = None

    def wait_until(self, deadline, should_stop=None):
        while True:
            if should_stop is not None and should_stop():
                return False
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                return True
            # Keep stop() responsive for very low sampling rates.
            chunk = min(remaining, 0.1)
            end = deadline if chunk >= remaining else time.perf_counter() + chunk
            spin = min(self._spin, end - time.perf_counter())
            sleep_for = (end - time.perf_counter()) - spin
            if sleep_for > 0.0002:
                slept = False
                if self._timer_handle:
                    try:
                        due = -max(1, int(sleep_for * 1e7))
                        large_integer = self._wintypes.LARGE_INTEGER(due)
                        if self._set_timer(
                            self._timer_handle,
                            self._ctypes.byref(large_integer),
                            0,
                            None,
                            None,
                            False,
                        ):
                            self._wait(self._timer_handle, 0xFFFFFFFF)
                            slept = True
                    except Exception:
                        slept = False
                if not slept:
                    time.sleep(max(0.0, sleep_for))
            while time.perf_counter() < end:
                if should_stop is not None and should_stop():
                    return False
            if chunk >= remaining:
                return True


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

JLINK_MAX_READ_GAP = 128
JLINK_MAX_READ_BLOCK_BYTES = 1024
JLINK_MAX_PLAN_CACHE = 32
OPENOCD_MAX_BATCH_GROUPS = 8
OPENOCD_MAX_BATCH_BYTES = 1024
OPENOCD_MAX_READ_GAP = 32
OPENOCD_SCATTER_MAX_SEGMENTS = 64
OPENOCD_SCATTER_MAX_BYTES = 4096
SAMPLING_CYCLE_MAX_BYTES = 4096
SAMPLING_CYCLE_MAX_COMMANDS = 32
SAMPLING_MAX_TABLE_REQUESTS = 512


def _range_contains_range(ranges, start, end):
    for range_start, range_end in ranges or ():
        if range_start <= start and end <= range_end:
            return True
    return False


def openocd_transfer_shape(address, byte_count):
    """Pick the narrowest natural OpenOCD transfer width for an aligned range."""
    address = int(address)
    byte_count = int(byte_count)
    if address % 4 == 0 and byte_count % 4 == 0:
        return (32, 4, byte_count // 4)
    if address % 2 == 0 and byte_count % 2 == 0:
        return (16, 2, byte_count // 2)
    return (8, 1, byte_count)


def compile_openocd_read_batches(items, readable_ranges=None):
    """Compile ``(key, address, size)`` items into bounded read batches.

    Mirrors EmberProbe's compileReadBatches: overlapping items merge, nearby
    items within 32 bytes inside readable RAM ranges merge, groups are padded
    to 4-byte alignment when the padding stays inside a readable range, split
    into <=1024-byte chunks and packed into batches of <=8 chunks / 1024 bytes.
    Returns ``(batches, groups)`` where batches is a list of unit lists and
    groups is a list of ``{"start", "end", "items"}``.
    """
    sorted_items = []
    for key, address, size in items:
        start = int(address)
        size = int(size)
        if start < 0 or size <= 0:
            continue
        sorted_items.append((start, size, key))
    sorted_items.sort(key=lambda entry: (entry[0], entry[1]))
    if not sorted_items:
        return [], []
    groups = []
    for start, size, key in sorted_items:
        end = start + size
        if groups and start <= groups[-1]["end"]:
            group = groups[-1]
            group["end"] = max(group["end"], end)
            group["items"].append((key, start, size))
        else:
            groups.append({"start": start, "end": end, "items": [(key, start, size)]})
    ranges = list(readable_ranges or ())

    def merge_small_gaps(entries):
        merged = []
        for entry in entries:
            if merged:
                previous = merged[-1]
                gap = max(0, entry["start"] - previous["end"])
                if (gap <= OPENOCD_MAX_READ_GAP
                        and _range_contains_range(ranges, previous["start"], entry["end"])):
                    previous["end"] = max(previous["end"], entry["end"])
                    previous["items"].extend(entry["items"])
                    continue
            merged.append(entry)
        return merged

    if ranges:
        groups = merge_small_gaps(groups)
        for group in groups:
            aligned_start = group["start"] & ~3
            aligned_end = (group["end"] + 3) & ~3
            if ((aligned_start != group["start"] or aligned_end != group["end"])
                    and _range_contains_range(ranges, aligned_start, aligned_end)):
                group["start"] = aligned_start
                group["end"] = aligned_end
        groups = merge_small_gaps(groups)
    unit_specs = []
    unit_index = 0
    for group_index, group in enumerate(groups):
        start = group["start"]
        end = group["end"]
        while start < end:
            byte_count = min(OPENOCD_MAX_BATCH_BYTES, end - start)
            unit_specs.append({
                "index": unit_index,
                "group": group_index,
                "start": start,
                "byte_count": byte_count,
                "shape": openocd_transfer_shape(start, byte_count),
            })
            unit_index += 1
            start += byte_count
    batches = []
    current_batch = []
    current_bytes = 0
    for unit in unit_specs:
        if current_batch and (
            len(current_batch) >= OPENOCD_MAX_BATCH_GROUPS
            or current_bytes + unit["byte_count"] > OPENOCD_MAX_BATCH_BYTES
        ):
            batches.append(current_batch)
            current_batch = []
            current_bytes = 0
        current_batch.append(unit)
        current_bytes += unit["byte_count"]
    if current_batch:
        batches.append(current_batch)
    return batches, groups


def parse_openocd_elements(text, width_bits, force_hex=False):
    """Parse OpenOCD memory output into unsigned elements of ``width_bits``.

    Tcl ``read_memory`` returns decimal integers (with optional 0x/hex forms),
    while legacy ``mdw/mdh/mdb`` rows are zero-padded hex tokens; ``force_hex``
    selects the latter.
    """
    if not text or width_bits not in (8, 16, 32):
        return None
    cleaned = re.sub(r"(?m)(^|\s)(?:0x)?[0-9a-fA-F]+:", " ", str(text))
    tokens = cleaned.strip().split()
    if not tokens:
        return None
    maximum = (1 << width_bits) - 1
    values = []
    for token in tokens:
        token = token.strip().rstrip(",")
        try:
            if token.lower().startswith("0x"):
                value = int(token, 16)
            elif force_hex:
                if not re.fullmatch(r"[0-9a-fA-F]+", token):
                    return None
                value = int(token, 16)
            elif re.fullmatch(r"-?\d+", token):
                value = int(token, 10)
                if value < 0:
                    value += 1 << width_bits
            elif re.fullmatch(r"[0-9a-fA-F]+", token):
                value = int(token, 16)
            else:
                return None
        except ValueError:
            return None
        if value < 0 or value > maximum:
            return None
        values.append(value)
    return values


def decode_openocd_read_units(units, unit_results, groups):
    """Assemble unit byte results into ``{key: bytes|None}`` per item."""
    group_data = []
    for group in groups:
        group_data.append({
            "buffer": bytearray(group["end"] - group["start"]),
            "received": 0,
            "failed": False,
        })
    for unit in units:
        data = unit_results.get(unit["index"])
        info = group_data[unit["group"]]
        if data is None or len(data) != unit["byte_count"]:
            info["failed"] = True
            continue
        group = groups[unit["group"]]
        offset = unit["start"] - group["start"]
        info["buffer"][offset:offset + len(data)] = data
        info["received"] += len(data)
    results = {}
    for group_index, group in enumerate(groups):
        info = group_data[group_index]
        complete = (not info["failed"]
                    and info["received"] == group["end"] - group["start"])
        for key, address, size in group["items"]:
            if complete:
                offset = address - group["start"]
                results[key] = bytes(info["buffer"][offset:offset + size])
            else:
                results[key] = None
    return results


class ElfFlashWorker(QThread):
    """Run J-Link Commander and reconnect without blocking the Qt GUI."""

    finished_signal = pyqtSignal(bool, str, object)

    def __init__(self, commander, jlink_dir, elf_path, flash_device, connect_device,
                 skip_if_same=False, connect_speed_khz=4000,
                 flash_boost_khz=0, reset_after_flash=True, parent=None):
        super().__init__(parent)
        self.commander = commander
        self.jlink_dir = jlink_dir
        self.elf_path = elf_path
        self.flash_device = flash_device
        self.connect_device = connect_device
        self.skip_if_same = bool(skip_if_same)
        try:
            self.connect_speed_khz = max(1, int(connect_speed_khz or 4000))
        except (TypeError, ValueError):
            self.connect_speed_khz = 4000
        try:
            self.flash_boost_khz = max(0, int(flash_boost_khz or 0))
        except (TypeError, ValueError):
            self.flash_boost_khz = 0
        self.reset_after_flash = bool(reset_after_flash)

    def _reconnect_without_reset(self):
        if pylink is None: return None
        dll_file = jlink_dll_path(self.jlink_dir)
        link = pylink.JLink(lib=pylink.library.Library(dllpath=dll_file))
        link.open()
        link.set_tif(pylink.enums.JLinkInterfaces.SWD)
        link.connect(self.connect_device, speed=self.connect_speed_khz)
        return link

    def _target_matches_image(self):
        """Verify the flashed content over SWD before invoking JLink.exe."""
        if pylink is None:
            return False
        segments = elf_flash_segments(self.elf_path)
        if not segments:
            return False
        link = None
        try:
            dll_file = jlink_dll_path(self.jlink_dir)
            link = pylink.JLink(lib=pylink.library.Library(dllpath=dll_file))
            link.open()
            link.set_tif(pylink.enums.JLinkInterfaces.SWD)
            link.connect(self.connect_device, speed=self.connect_speed_khz)
            for address, data in segments:
                for offset in range(0, len(data), 512):
                    piece = data[offset:offset + 512]
                    read = link.memory_read8(address + offset, len(piece))
                    if len(read) < len(piece) or bytes(read[:len(piece)]) != piece:
                        return False
            return True
        except Exception:
            return False
        finally:
            if link is not None:
                try:
                    link.close()
                except Exception:
                    pass

    def run(self):
        script_path = ""
        run_commander = self.commander
        command_device = self.flash_device
        success = False
        message = ""
        link = None
        skipped = False
        try:
            if not os.path.isfile(self.commander):
                raise FileNotFoundError(f"找不到 J-Link Commander：{self.commander}")
            if not os.path.isfile(self.elf_path):
                raise FileNotFoundError(f"找不到 ELF / AXF：{self.elf_path}")
            if not self.flash_device.strip() or not self.connect_device.strip():
                raise ValueError("J-Link 烧录设备名和连接设备名不能为空")
            if any(character in self.elf_path for character in ('"', "\r", "\n")):
                raise ValueError("ELF / AXF 路径不能包含双引号或换行符")
            if self.skip_if_same and self._target_matches_image():
                skipped = True
                success = True
                message = (
                    "目标内容与 ELF 一致，已跳过擦除和烧录：\n"
                    f"{self.elf_path}\n\n"
                    + ("固件未变化，仅复位运行。" if self.reset_after_flash else "固件未变化，未复位目标。")
                )
            else:
                with tempfile.NamedTemporaryFile(
                    "w", suffix=".jlink", encoding="utf-8", newline="\n", delete=False
                ) as script:
                    script_path = script.name
                    # Reset commands are permitted only because this worker is
                    # created by an explicitly confirmed Flash button action.
                    # Before programming only halt when the user disabled the
                    # post-flash reset; do not issue an extra reset in that case.
                    script.write("r\n" if self.reset_after_flash else "h\n")
                    script.write(f'loadfile "{self.elf_path}"\n')
                    if self.reset_after_flash:
                        # J-Link Commander 'r' resets and halts; 'g' resumes.
                        script.write("r\n")
                        script.write("g\n")
                    else:
                        # loadfile/flash loader can resume or alter the core;
                        # keep the target halted without issuing a reset.
                        script.write("h\n")
                    script.write("qc\n")
                creationflags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
                process_env = os.environ.copy()
                process_env["PATH"] = self.jlink_dir + os.pathsep + process_env.get("PATH", "")
                normal_speed = self.connect_speed_khz
                boost_speed = (
                    self.flash_boost_khz
                    if self.flash_boost_khz > normal_speed
                    else 0
                )
                attempts = []
                if boost_speed:
                    attempts.append((boost_speed, True))
                attempts.append((normal_speed, False))
                boost_failed = False
                used_speed = normal_speed
                for index, (attempt_speed, is_boost) in enumerate(attempts):
                    command = [run_commander, "-device", command_device]
                    command.extend([
                        "-if", "SWD",
                        "-speed", str(attempt_speed),
                        "-autoconnect", "1",
                        "-ExitOnError", "1",
                        "-CommanderScript", script_path,
                    ])
                    try:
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
                    except subprocess.TimeoutExpired:
                        if is_boost and index + 1 < len(attempts):
                            boost_failed = True
                            continue
                        raise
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
                        if is_boost and index + 1 < len(attempts):
                            boost_failed = True
                            continue
                        message = output[-4000:] or f"JLink.exe 退出码：{result.returncode}"
                        continue
                    success = True
                    used_speed = attempt_speed
                    message = (
                        f"ELF / AXF 已烧录并复位运行：\n{self.elf_path}"
                        if self.reset_after_flash else
                        f"ELF / AXF 已烧录并校验完成（未复位目标，CPU 已暂停）：\n{self.elf_path}"
                    )
                    reduced = re.search(
                        r"Reduced speed from (\d+)\s*kHz to (\d+)\s*kHz",
                        output,
                        re.IGNORECASE,
                    )
                    if reduced:
                        message += (
                            f"\n\nJ-Link 已自动降速到 {int(reduced.group(2))} kHz。"
                        )
                    elif is_boost:
                        message += f"\n\n烧录时钟：{attempt_speed} kHz。"
                    elif boost_failed:
                        message += (
                            f"\n\n烧录提速 {boost_speed} kHz 未通过，"
                            f"已自动降速到 {used_speed} kHz 重烧。"
                        )
                    break
                if not success and not message:
                    message = "J-Link 烧录失败"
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
            if link is not None and self.reset_after_flash:
                if skipped:
                    try:
                        try:
                            link.reset(halt=False)
                        except TypeError:
                            link.reset()
                    except Exception as exc:
                        message += f"\n\n复位目标失败：{exc}"
                # pyLink reset() / J-Link Commander 'r' can leave the core
                # halted. restart() is a no-op when already running and resumes
                # it when halted, guaranteeing the firmware executes after flash.
                try:
                    link.restart()
                except Exception as exc:
                    message += f"\n\n启动目标运行失败：{exc}"
            elif link is not None and not skipped and not self.reset_after_flash:
                # Re-opening the J-Link session can resume a halted core; when
                # the user disabled post-flash reset keep it safely halted
                # instead of running from the flash-loader state.
                try:
                    link.halt()
                except Exception:
                    pass
            self.finished_signal.emit(success, message, link)


class OpenOcdFlashWorker(QThread):
    """Flash an ELF and restore the managed OpenOCD debug instance."""

    finished_signal = pyqtSignal(bool, str, bool)
    progress_signal = pyqtSignal(str)

    def __init__(self, config, elf_path, parent=None, skip_if_same=False,
                 reset_after_flash=True):
        super().__init__(parent)
        self.config = config
        self.elf_path = elf_path
        self.skip_if_same = bool(skip_if_same)
        self.reset_after_flash = bool(reset_after_flash)

    @staticmethod
    def _flash_stage(line):
        text = str(line or "")
        lower = text.lower()
        marker = re.search(r"MCU_FLASH_STAGE=(\w+)", text)
        stage = marker.group(1) if marker else None
        if not stage:
            if "erasing" in lower:
                stage = "erase"
            elif "programming started" in lower:
                stage = "program"
            elif "verify started" in lower:
                stage = "verify"
            elif "verified ok" in lower:
                stage = "verified"
            elif "reduced speed from" in lower:
                stage = "speed_fallback"
        if not stage:
            return None
        if stage.startswith("reset"):
            return ("RESET", "复位目标")
        mapping = {
            "init": ("INIT", "初始化"),
            "program": ("PROGRAM", "擦除/编程"),
            "program_boost": ("BOOST", "高速烧录"),
            "verify": ("VERIFY", "校验中"),
            "verify_boost": ("BOOST VERIFY", "高速校验"),
            "speed_fallback": ("FALLBACK", "提速失败，降速重烧"),
            "erase": ("ERASE", "擦除中"),
            "verified": ("VERIFY OK", "校验通过"),
        }
        return mapping.get(stage, (stage.upper()[:12], stage))

    def _run_openocd_command(self, command, **kwargs):
        timeout = float(kwargs.get("timeout", 180) or 180)
        cwd = kwargs.get("cwd")
        creationflags = kwargs.get("creationflags", 0)
        process = subprocess.Popen(
            command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace", creationflags=creationflags,
        )
        lines = []
        last_stage = None
        started = time.monotonic()
        try:
            while True:
                line = process.stdout.readline() if process.stdout is not None else ""
                if not line:
                    if process.poll() is not None:
                        break
                    if time.monotonic() - started > timeout:
                        raise subprocess.TimeoutExpired(command, timeout)
                    time.sleep(0.01)
                    continue
                lines.append(line)
                if len(lines) > 4000:
                    lines = lines[-3000:]
                stage = self._flash_stage(line)
                if stage is not None and stage != last_stage:
                    last_stage = stage
                    self.progress_signal.emit(f"{stage[0]}|{stage[1]}")
                if time.monotonic() - started > timeout:
                    raise subprocess.TimeoutExpired(command, timeout)
            returncode = process.wait(timeout=2)
        finally:
            if process.poll() is None:
                try: process.kill()
                except Exception: pass
        return subprocess.CompletedProcess(command, returncode, "".join(lines))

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
            program_options = ("preverify " if self.skip_if_same else "") + (
                "verify reset exit" if self.reset_after_flash else "verify exit"
            )
            boost_khz = flash_boost_speed_khz(self.config)
            command.extend(
                (
                    "-c",
                    build_openocd_flash_program_command(
                        openocd_elf, boost_khz, program_options
                    ),
                )
            )
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            result = self._run_openocd_command(
                command,
                cwd=os.path.dirname(details["executable"]),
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
                skipped = (
                    self.skip_if_same
                    and "programming started" not in output_lower
                    and "erasing" not in output_lower
                )
                if skipped:
                    message = (
                        "目标内容与 ELF 一致，已跳过擦除和烧录：\n"
                        f"{self.elf_path}\n\n"
                        + ("仅完成校验并复位运行。" if self.reset_after_flash else "仅完成校验（未复位目标）。")
                    )
                else:
                    message = (
                        f"ELF / AXF 已通过 OpenOCD 烧录、校验并复位运行：\n{self.elf_path}"
                        if self.reset_after_flash else
                        f"ELF / AXF 已通过 OpenOCD 烧录、校验完成（未复位目标）：\n{self.elf_path}"
                    )
                clock_match = re.search(r"MCU_FLASH_SPEED=(\d+)", output)
                if clock_match:
                    clock_khz = int(clock_match.group(1))
                    if "MCU_FLASH_STAGE=speed_fallback" in output:
                        message += (
                            f"\n\n烧录提速 {clock_khz} kHz 未通过，已自动降速重烧。"
                        )
                    else:
                        message += f"\n\n烧录时钟：{clock_khz} kHz。"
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
                speed_khz = jlink_connect_speed_khz(self.config)
                backend = pylink.JLink(lib=pylink.library.Library(dllpath=dll_file))
                with self.jlink_lock:
                    backend.open()
                    backend.set_tif(pylink.enums.JLinkInterfaces.SWD)
                    backend.connect(self.config.jlink_connect_device, speed=speed_khz)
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

    def __init__(self, config, requests, jlink_instance=None, jlink_lock=None, parent=None,
                 elf_db=None, socket_cache=None, openocd_arbiter=None):
        super().__init__(parent)
        self.config = config
        self.requests = list(requests)
        self.jlink = jlink_instance
        self.jlink_lock = jlink_lock or threading.RLock()
        self.running = True
        self.active_socket = None
        self.elf_db = elf_db
        self.socket_cache = socket_cache
        self.openocd_arbiter = openocd_arbiter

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

    @staticmethod
    def _close_socket(sock):
        if not sock:
            return
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass

    def _openocd_exchange(self, sock, command, plan):
        acquired = False
        try:
            if self.openocd_arbiter is not None:
                acquired = self.openocd_arbiter.acquire(should_stop=lambda: not self.running)
                if not acquired:
                    raise RuntimeError("读取已取消")
            self.active_socket = sock
            sock.sendall(command)
            response = receive_tcl_response(sock)
            return decode_openocd_bulk_read_response(response, plan)
        finally:
            if self.active_socket is sock:
                self.active_socket = None
            if acquired:
                self.openocd_arbiter.release()

    def run(self):
        results = {}
        error = ""
        sock = None
        keep_open = False
        cache = self.socket_cache if isinstance(self.socket_cache, dict) else None
        try:
            if self.config.backend_mode == "OPENOCD":
                if self.requests:
                    command, plan = build_openocd_bulk_read_command(self.requests)
                    cached = cache.get("socket") if cache is not None else None
                    if cached is not None:
                        try:
                            results = self._openocd_exchange(cached, command, plan)
                            sock = cached
                            keep_open = cache is not None and self.running
                        except Exception as exc:
                            self._close_socket(cached)
                            if cache is not None and cache.get("socket") is cached:
                                cache["socket"] = None
                            if not self.running:
                                raise
                            if not isinstance(exc, (OSError, ConnectionError, TimeoutError, socket.timeout)):
                                raise
                            sock = connect_openocd_tcl(self.config, timeout=0.3)
                            results = self._openocd_exchange(sock, command, plan)
                            keep_open = cache is not None and self.running
                    else:
                        sock = connect_openocd_tcl(self.config, timeout=0.3)
                        results = self._openocd_exchange(sock, command, plan)
                        keep_open = cache is not None and self.running
                    if keep_open and sock is not None and cache is not None:
                        cache["socket"] = sock
            else:
                if not self.jlink:
                    raise RuntimeError("J-Link 链路未连接")
                if self.requests:
                    channels = [
                        {"ch_idx": index, "addr": int(address), "width": int(size)}
                        for index, (_key, address, size) in enumerate(self.requests)
                    ]
                    blocks = build_contiguous_read_blocks(channels, max_bytes=512)
                    try:
                        with self.jlink_lock:
                            raw = read_jlink_raw_blocks(self.jlink, blocks)
                        for index, (key, address, size) in enumerate(self.requests):
                            if index in raw:
                                data = raw[index]
                                results[key] = data if len(data) == int(size) else data[:int(size)]
                    except Exception:
                        if not self.running:
                            raise
                        # Keep exact behavior for boundary/alignment corner cases.
                        results = {}
                        for key, address, size in self.requests:
                            if not self.running:
                                break
                            with self.jlink_lock:
                                results[key] = bytes(self.jlink.memory_read8(address, size))
        except Exception as exc:
            error = str(exc)
            keep_open = False
        finally:
            if sock is not None and not keep_open:
                self._close_socket(sock)
                if cache is not None and cache.get("socket") is sock:
                    cache["socket"] = None
            self.active_socket = None
            self.finished_signal.emit(results, error)

    def stop(self, wait_ms=250):
        self.running = False
        sock = self.active_socket
        if sock:
            self._close_socket(sock)
            self.active_socket = None
        return self.wait(max(0, int(wait_ms)))


class VariableWriteWorker(QThread):
    """Serialize RAM writes, collapse pending values and verify read-back.

    Word-aligned (4-byte multiple) writes stay non-halting: write the aligned
    32-bit words directly and read them back.  Narrow or unaligned writes halt
    the target, do a 32-bit read-modify-write of the covering aligned words,
    verify while halted, then resume, so byte lanes updated by DMA/peripherals
    are never clobbered and dropped narrow writes are detected.
    """

    finished_signal = pyqtSignal(str, int, bool, str, object)
    link_lost = pyqtSignal(str)

    def __init__(self, config, jlink_instance=None, jlink_lock=None, parent=None,
                 openocd_arbiter=None):
        super().__init__(parent)
        self.config = config
        self.jlink = jlink_instance
        self.jlink_lock = jlink_lock or threading.RLock()
        self._condition = threading.Condition()
        self._pending = OrderedDict()
        self._running = True
        self._sequence = 0
        self._active_socket = None
        self._openocd_socket = None
        self.openocd_arbiter = openocd_arbiter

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
        if str(self.config.backend_mode).upper() == "OPENOCD":
            self._close_openocd_sockets()

    def _close_openocd_sockets(self, sock=None):
        candidates = []
        for candidate in (sock, self._openocd_socket, self._active_socket):
            if candidate is not None and candidate not in candidates:
                candidates.append(candidate)
        self._openocd_socket = None
        self._active_socket = None
        for candidate in candidates:
            try:
                candidate.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                candidate.close()
            except OSError:
                pass

    @staticmethod
    def _openocd_check(response):
        text = str(response or "")
        upper = text.upper()
        if ("ERROR" in upper or "INVALID COMMAND" in upper
                or "UNKNOWN COMMAND" in upper or "FAILED" in upper):
            raise VariableWriteError(text.strip()[:240] or "OpenOCD 命令执行失败")

    def _openocd_send(self, sock, command):
        payload = command.encode("utf-8") if isinstance(command, str) else bytes(command)
        if not payload.endswith(b"\x1a"):
            payload += b"\x1a"
        try:
            self._active_socket = sock
            sock.sendall(payload)
            response = receive_tcl_response(sock)
        except Exception as exc:
            self._close_openocd_sockets(sock)
            if isinstance(exc, (OSError, ConnectionError, TimeoutError, socket.timeout)):
                raise VariableWriteConnectionError(str(exc) or "OpenOCD 连接中断") from exc
            raise VariableWriteError(str(exc)) from exc
        finally:
            if self._active_socket is sock:
                self._active_socket = None
        return response or ""

    def _openocd_command(self, sock, command):
        response = self._openocd_send(sock, command)
        self._openocd_check(response)
        return response

    def _openocd_read_words(self, sock, address, count):
        count = int(count)
        command = f"mdw {hex(int(address))}" + (f" {count}" if count > 1 else "")
        response = self._openocd_command(sock, command)
        tokens = []
        for line in response.splitlines():
            if ":" not in line:
                continue
            for token in line.split(":", 1)[1].split():
                try:
                    tokens.append(int(token, 16))
                except ValueError as exc:
                    raise VariableWriteError("OpenOCD 回读数据格式无效") from exc
        if len(tokens) < count:
            raise VariableWriteError("OpenOCD 回读返回数据不足")
        return tokens[:count]

    def _openocd_write_words(self, sock, address, words):
        for index, word in enumerate(words):
            self._openocd_command(
                sock, f"mww {hex(int(address) + index * 4)} 0x{int(word) & 0xffffffff:08x}"
            )

    def _openocd_write_fast(self, sock, address, data):
        words = [int.from_bytes(data[i:i + 4], "little") for i in range(0, len(data), 4)]
        self._openocd_write_words(sock, address, words)
        readback_words = self._openocd_read_words(sock, address, len(words))
        readback = b"".join(
            int(word & 0xffffffff).to_bytes(4, "little") for word in readback_words
        )[:len(data)]
        if readback != bytes(data):
            raise VariableWriteError(
                f"回读校验不一致：写入 {bytes(data).hex()}，回读 {readback.hex()}"
                "（目标可能正在改写该变量）"
            )

    def _openocd_write_safe(self, sock, address, data):
        aligned_start = int(address) & ~3
        aligned_end = (int(address) + len(data) + 3) & ~3
        word_count = (aligned_end - aligned_start) // 4
        try:
            state = self._openocd_command(sock, "[target current] curstate").strip().lower()
        except VariableWriteConnectionError:
            raise
        except VariableWriteError:
            state = ""
        halted_by_us = "halted" not in state
        if halted_by_us:
            self._openocd_command(sock, "halt")
        primary_error = None
        try:
            original_words = self._openocd_read_words(sock, aligned_start, word_count)
            buffer = bytearray()
            for word in original_words:
                buffer.extend(int(word & 0xffffffff).to_bytes(4, "little"))
            offset = int(address) - aligned_start
            buffer[offset:offset + len(data)] = bytes(data)
            new_words = [
                int.from_bytes(buffer[i * 4:i * 4 + 4], "little")
                for i in range(word_count)
            ]
            self._openocd_write_words(sock, aligned_start, new_words)
            verify_words = self._openocd_read_words(sock, aligned_start, word_count)
            verify_bytes = b"".join(
                int(word & 0xffffffff).to_bytes(4, "little") for word in verify_words
            )
            if verify_bytes[offset:offset + len(data)] != bytes(data):
                raise VariableWriteError(
                    f"回读校验不一致：写入 {bytes(data).hex()}，"
                    f"回读 {verify_bytes[offset:offset + len(data)].hex()}"
                )
        except Exception as exc:
            primary_error = exc
        if halted_by_us:
            try:
                self._openocd_command(sock, "resume")
            except Exception as exc:
                if isinstance(exc, VariableWriteConnectionError):
                    primary_error = exc
                elif primary_error is None:
                    primary_error = exc
                else:
                    primary_error = VariableWriteError(
                        f"{primary_error}；恢复目标运行失败：{exc}"
                    )
        if primary_error is not None:
            raise primary_error

    def _write_openocd(self, address, data):
        sock = self._openocd_socket
        if sock is None:
            try:
                sock = connect_openocd_tcl(self.config, timeout=0.5)
                sock.settimeout(1.5)
            except Exception as exc:
                raise VariableWriteConnectionError(
                    str(exc) or "OpenOCD TCL 连接失败"
                ) from exc
            self._openocd_socket = sock
        acquired = False
        try:
            if self.openocd_arbiter is not None:
                acquired = self.openocd_arbiter.acquire(should_stop=lambda: not self._running)
                if not acquired:
                    raise VariableWriteError("写入已取消")
            if _is_word_aligned_write(address, data):
                self._openocd_write_fast(sock, address, data)
            else:
                self._openocd_write_safe(sock, address, data)
        except VariableWriteConnectionError:
            self._close_openocd_sockets(sock)
            raise
        except VariableWriteError:
            raise
        except Exception as exc:
            self._close_openocd_sockets(sock)
            raise VariableWriteConnectionError(str(exc)) from exc
        finally:
            if acquired and self.openocd_arbiter is not None:
                self.openocd_arbiter.release()

    @staticmethod
    def _jlink_read_aligned(link, address, size):
        word_count = max(1, int(size) // 4)
        words = link.memory_read32(int(address), word_count)
        if not words or len(words) < word_count:
            raise VariableWriteError("J-Link 回读返回数据不足")
        return b"".join(
            int(word & 0xffffffff).to_bytes(4, "little") for word in words[:word_count]
        )

    def _jlink_write_fast(self, link, address, data):
        words = [int.from_bytes(data[i:i + 4], "little") for i in range(0, len(data), 4)]
        if hasattr(link, "memory_write32"):
            link.memory_write32(int(address), words)
        else:
            write_jlink_bytes(link, int(address), data)
        readback = self._jlink_read_aligned(link, address, len(data))[:len(data)]
        if readback != bytes(data):
            raise VariableWriteError(
                f"回读校验不一致：写入 {bytes(data).hex()}，回读 {readback.hex()}"
                "（目标可能正在改写该变量）"
            )

    def _jlink_write_safe(self, link, address, data):
        aligned_start = int(address) & ~3
        aligned_end = (int(address) + len(data) + 3) & ~3
        size = aligned_end - aligned_start
        was_halted = False
        if hasattr(link, "halted"):
            try:
                was_halted = bool(link.halted())
            except Exception:
                was_halted = False
        halted_by_us = False
        if not was_halted:
            if not hasattr(link, "halt"):
                raise VariableWriteError(
                    "当前 J-Link 库不支持暂停目标，无法安全写入非 32 位对齐变量"
                )
            link.halt()
            halted_by_us = True
        primary_error = None
        try:
            if not hasattr(link, "memory_write32"):
                raise VariableWriteError("当前 J-Link 库不支持 32 位读改写写入")
            original = self._jlink_read_aligned(link, aligned_start, size)
            offset = int(address) - aligned_start
            buffer = bytearray(original)
            buffer[offset:offset + len(data)] = bytes(data)
            words = [
                int.from_bytes(buffer[i * 4:i * 4 + 4], "little")
                for i in range(size // 4)
            ]
            link.memory_write32(aligned_start, words)
            verify = self._jlink_read_aligned(link, aligned_start, size)
            if verify[offset:offset + len(data)] != bytes(data):
                raise VariableWriteError(
                    f"回读校验不一致：写入 {bytes(data).hex()}，"
                    f"回读 {verify[offset:offset + len(data)].hex()}"
                )
        except Exception as exc:
            primary_error = exc
        if halted_by_us:
            try:
                if hasattr(link, "restart"):
                    link.restart()
                else:
                    raise VariableWriteError("当前 J-Link 库不支持恢复目标运行")
            except Exception as exc:
                if not isinstance(exc, VariableWriteError):
                    primary_error = VariableWriteConnectionError(
                        f"写入后恢复目标运行失败：{exc}"
                    )
                elif primary_error is None:
                    primary_error = exc
                else:
                    primary_error = VariableWriteError(
                        f"{primary_error}；恢复目标运行失败：{exc}"
                    )
        if primary_error is not None:
            raise primary_error

    def _write_jlink(self, link, address, data):
        try:
            with self.jlink_lock:
                if _is_word_aligned_write(address, data):
                    self._jlink_write_fast(link, address, data)
                else:
                    self._jlink_write_safe(link, address, data)
        except VariableWriteError:
            raise
        except Exception as exc:
            raise VariableWriteConnectionError(str(exc) or "J-Link 写入失败") from exc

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
                        raise VariableWriteConnectionError("J-Link 链路未连接")
                    self._write_jlink(link, address, data)
                self.finished_signal.emit(key, sequence, True, "", value)
            except VariableWriteError as exc:
                self.finished_signal.emit(key, sequence, False, str(exc), value)
                if isinstance(exc, VariableWriteConnectionError) and self._running:
                    self.link_lost.emit(str(exc))
            except Exception as exc:
                self.finished_signal.emit(key, sequence, False, str(exc), value)
                if self._running:
                    self.link_lost.emit(str(exc))

    def stop(self, wait_ms=300):
        with self._condition:
            self._running = False
            self._pending.clear()
            self._condition.notify_all()
        self._close_openocd_sockets()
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


def _raw_snapshots(paths):
    return [RawHistoryReader(path) for path in paths
            if path and os.path.isfile(path) and os.path.getsize(path) >= 64]


class HistoryQueryWorker(QThread):
    """Read a historical time range from SQLite and reduce it off the GUI thread."""

    result_ready = pyqtSignal(int, object, str)

    def __init__(self, db_path, profile_id, session_id, variables, start_ms, end_ms,
                 max_points=4096, request_id=0, raw_path=""):
        super().__init__()
        self.db_path = db_path
        self.profile_id = int(profile_id)
        self.session_id = session_id
        self.variables = list(variables)
        self.start_ms = float(start_ms)
        self.end_ms = float(end_ms)
        self.max_points = int(max_points)
        self.request_id = int(request_id)
        self.raw_paths = list(raw_path) if isinstance(raw_path, (list, tuple)) else [raw_path]

    def run(self):
        data = {}
        error = ""
        connection = None
        try:
            readers = _raw_snapshots(self.raw_paths)
            for path in self.variables:
                envelope = []
                for reader in readers:
                    segment = reader.envelope_variable(path, self.start_ms, self.end_ms, self.max_points, mark_gaps=True)
                    if not segment:
                        continue
                    if envelope:
                        envelope.append(((envelope[-1][0] + segment[0][0]) / 2, np.nan))
                    envelope.extend(segment)
                if envelope:
                    data[path] = tuple(np.asarray(column, dtype=np.float64)
                                       for column in zip(*envelope))
                    continue
                if connection is None:
                    connection = sqlite3.connect(self.db_path, timeout=2.0)
                    cursor = connection.cursor()
                rows = cursor.execute(
                    "SELECT time_ms, value FROM sample_history "
                    "WHERE profile_id=? AND session_id=? AND variable=? "
                    "AND time_ms>=? AND time_ms<=? ORDER BY time_ms",
                    (self.profile_id, self.session_id, path,
                     self.start_ms, self.end_ms),
                ).fetchall()
                if not rows:
                    continue
                times = [row[0] for row in rows]
                values = [row[1] for row in rows]
                envelope = sample_envelope(times, values, self.max_points)
                if envelope is not None:
                    data[path] = envelope
        except Exception as exc:  # noqa: BLE001 - reported back to the GUI
            error = str(exc)
        finally:
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass
        self.result_ready.emit(self.request_id, data, error)


class CsvExportPrepareWorker(QThread):
    """Collect memory + SQLite samples for CSV export without blocking the GUI."""

    ready_signal = pyqtSignal(object, str, str)

    def __init__(self, database_path, profile_id, session_id, memory_snapshots, parent=None,
                 raw_path=""):
        super().__init__(parent)
        self.database_path = str(database_path)
        self.profile_id = int(profile_id)
        self.session_id = str(session_id or "")
        self.memory_snapshots = list(memory_snapshots or [])
        self.raw_paths = list(raw_path) if isinstance(raw_path, (list, tuple)) else [raw_path]

    @staticmethod
    def _friendly_db_error(error):
        text = str(error or "")
        low = text.lower()
        if "database disk image is malformed" in low:
            return "历史数据库文件损坏（database disk image is malformed），无法读取历史记录"
        if "database is locked" in low or "database table is locked" in low:
            return "历史数据库正被占用（database is locked），暂时无法读取历史记录"
        if "file is not a database" in low:
            return "历史数据库文件不是有效的 SQLite 数据库（file is not a database）"
        if "no such table" in low:
            return "历史数据库缺少 sample_history 表，无法读取历史记录"
        if "unable to open" in low:
            return "无法打开历史数据库文件，无法读取历史记录"
        if "disk i/o error" in low:
            return "历史数据库磁盘读取错误（disk I/O error），无法读取历史记录"
        return f"历史数据库读取失败：{text}"

    def run(self):
        connection = None
        db_warning = ""
        try:
            readers = _raw_snapshots(self.raw_paths)
            cursor = None
            prepared = []
            for channel, path, memory_rows in self.memory_snapshots:
                raw_rows = [row for reader in readers for row in reader.iter_variable(path)]
                if raw_rows:
                    prepared.append((channel, path, raw_rows))
                    continue
                if connection is None:
                    try:
                        connection = sqlite3.connect(self.database_path, timeout=10.0)
                        cursor = connection.cursor()
                    except sqlite3.Error as exc:
                        db_warning = self._friendly_db_error(exc)
                def fetch_rows(session_value):
                    cursor.execute(
                        "SELECT time_ms, value FROM sample_history "
                        "WHERE profile_id=? AND session_id=? AND variable=? "
                        "ORDER BY time_ms, id",
                        (self.profile_id, session_value, path),
                    )
                    rows = []
                    while True:
                        chunk = cursor.fetchmany(4096)
                        if not chunk:
                            break
                        rows.extend(chunk)
                        time.sleep(0.001)
                    return rows

                database_rows = []
                if cursor is not None and not db_warning:
                    try:
                        if self.session_id:
                            database_rows = fetch_rows(self.session_id)
                        if not database_rows and not memory_rows:
                            row = cursor.execute(
                                "SELECT session_id FROM sample_history "
                                "WHERE profile_id=? AND variable=? ORDER BY id DESC LIMIT 1",
                                (self.profile_id, path),
                            ).fetchone()
                            if row is not None:
                                database_rows = fetch_rows(row[0])
                    except sqlite3.Error as exc:
                        db_warning = self._friendly_db_error(exc)
                        database_rows = []
                memory_rows = sorted(
                    ((float(t_value), float(v_value)) for t_value, v_value in memory_rows),
                    key=lambda item: item[0],
                )
                merged_rows = []
                db_index = memory_index = 0
                pending_stamp = None
                pending_value = None
                iteration = 0
                db_count = len(database_rows)
                memory_count = len(memory_rows)
                while db_index < db_count or memory_index < memory_count:
                    if memory_index >= memory_count or (
                        db_index < db_count
                        and float(database_rows[db_index][0]) <= float(memory_rows[memory_index][0])
                    ):
                        stamp_value, data_value = database_rows[db_index]
                        db_index += 1
                    else:
                        stamp_value, data_value = memory_rows[memory_index]
                        memory_index += 1
                    iteration += 1
                    if iteration % 8192 == 0:
                        time.sleep(0.001)
                    rounded_stamp = round(float(stamp_value), 6)
                    rounded_value = float(data_value)
                    if pending_stamp is not None and rounded_stamp == pending_stamp:
                        pending_value = rounded_value
                        continue
                    if pending_stamp is not None:
                        merged_rows.append((pending_stamp, pending_value))
                    pending_stamp = rounded_stamp
                    pending_value = rounded_value
                if pending_stamp is not None:
                    merged_rows.append((pending_stamp, pending_value))
                prepared.append((channel, path, merged_rows))
            self.ready_signal.emit(prepared, "", db_warning)
        except Exception as exc:  # noqa: BLE001
            self.ready_signal.emit(None, str(exc), "")
        finally:
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass


class CsvExportWriteWorker(QThread):
    """Build merged CSV rows and write the file off the GUI thread."""

    finished_signal = pyqtSignal(bool, str, object)

    def __init__(self, snapshots, export_all, selected_index, filename, parent=None):
        super().__init__(parent)
        self.snapshots = list(snapshots or [])
        self.export_all = bool(export_all)
        self.selected_index = int(selected_index or 0)
        self.filename = str(filename)

    def run(self):
        filename = self.filename
        try:
            if not filename.lower().endswith(".csv"):
                filename += ".csv"
            if self.export_all:
                names = []
                used_names = set()
                series_rows = []
                for channel, path, rows in self.snapshots:
                    name = path
                    if name in used_names:
                        name = f"{path} (CH{channel + 1})"
                    used_names.add(name)
                    names.append(name)
                    series_rows.append(rows)
                heap = []
                for series_index, rows in enumerate(series_rows):
                    if rows:
                        heapq.heappush(
                            heap,
                            (float(rows[0][0]), series_index, 0),
                        )
                if not heap:
                    self.finished_signal.emit(False, "暂无采样数据。", {"empty": True})
                    return
                header = ["time_ms", *names]
                line_count = 0
                with open(filename, "w", newline="", encoding="utf-8-sig") as stream:
                    writer = csv.writer(stream)
                    writer.writerow(header)
                    chunk = []
                    while heap:
                        stamp = heap[0][0]
                        row_values = {}
                        while heap and heap[0][0] == stamp:
                            _, series_index, row_index = heapq.heappop(heap)
                            rows = series_rows[series_index]
                            row_values[series_index] = rows[row_index][1]
                            next_index = row_index + 1
                            if next_index < len(rows):
                                heapq.heappush(
                                    heap,
                                    (float(rows[next_index][0]), series_index, next_index),
                                )
                        chunk.append([
                            stamp,
                            *[row_values.get(si, "") for si in range(len(series_rows))],
                        ])
                        line_count += 1
                        if len(chunk) >= 1000:
                            writer.writerows(chunk)
                            chunk = []
                            stream.flush()
                            time.sleep(0.001)
                    if chunk:
                        writer.writerows(chunk)
                        stream.flush()
                time.sleep(0.001)
            else:
                if not 0 <= self.selected_index < len(self.snapshots):
                    raise ValueError("选择的变量不存在")
                _channel, variable, rows = self.snapshots[self.selected_index]
                if not rows:
                    self.finished_signal.emit(False, "暂无采样数据。", {"empty": True})
                    return
                header = ["time_ms", variable]
                with open(filename, "w", newline="", encoding="utf-8-sig") as stream:
                    writer = csv.writer(stream)
                    writer.writerow(header)
                    for offset in range(0, len(rows), 2000):
                        writer.writerows(rows[offset:offset + 2000])
                        stream.flush()
                        time.sleep(0.001)
                line_count = len(rows)
            self.finished_signal.emit(True, "", {
                "filename": filename,
                "lines": line_count,
                "variables": len(self.snapshots),
                "export_all": self.export_all,
            })
        except OSError as exc:
            reason = getattr(exc, "strerror", "") or str(exc)
            self.finished_signal.emit(
                False, f"无法写入 CSV 文件（可能被占用、无权限或磁盘空间不足）：{reason}",
                {"filename": filename},
            )
        except (csv.Error, ValueError) as exc:
            self.finished_signal.emit(False, f"CSV 生成失败：{exc}", {"filename": filename})


class _RemoteChildLink:
    """Minimal parent-side proxy that asks the Rust child to read RAM."""

    remote_child_link = True

    def __init__(self, command_path, response_path, timeout=1.0):
        self.command_path = str(command_path)
        self.response_path = str(response_path)
        self.timeout = float(timeout)
        self._seq = 0

    def _read_chunk(self, address, size, deadline):
        self._seq += 1
        seq = self._seq
        command = f"{seq} R {int(address) & 0xFFFFFFFF} {size}\n"
        for _attempt in range(20):
            try:
                with open(self.command_path, "w", encoding="ascii") as handle:
                    handle.write(command)
                break
            except PermissionError:
                time.sleep(0.0003)
        else:
            with open(self.command_path, "w", encoding="ascii") as handle:
                handle.write(command)
        while time.perf_counter() < deadline:
            try:
                with open(self.response_path, "r", encoding="ascii") as handle:
                    response = handle.read().strip()
            except OSError:
                response = ""
            if response:
                parts = response.split()
                if len(parts) >= 2 and parts[0] == str(seq):
                    if parts[1] == "OK":
                        hex_text = parts[2] if len(parts) >= 3 else ""
                        try:
                            data = bytes.fromhex(hex_text)
                        except ValueError as exc:
                            raise RuntimeError(f"invalid remote layout response: {exc}") from exc
                        if len(data) < size:
                            raise RuntimeError("remote layout read returned too few bytes")
                        return list(data[:size])
                    raise RuntimeError("remote layout read failed: " + " ".join(parts[2:]))
            time.sleep(0.0004)
        raise RuntimeError("remote layout read timeout")

    def memory_read8(self, address, size):
        size = int(size)
        if size <= 0:
            return []
        deadline = time.perf_counter() + max(0.005, float(self.timeout))
        output = []
        remaining = size
        cursor = int(address)
        while remaining > 0:
            if time.perf_counter() >= deadline:
                raise RuntimeError("remote layout read timeout")
            chunk = min(remaining, 1024)
            output.extend(self._read_chunk(cursor, chunk, deadline))
            cursor += chunk
            remaining -= chunk
        return output


class HighSpeedSamplingWorker(QThread):
    data_received = pyqtSignal(list)
    table_signal = pyqtSignal(dict, object)
    layout_signal = pyqtSignal(dict)
    link_lost = pyqtSignal(str)
    warning_signal = pyqtSignal(str)
    rate_signal = pyqtSignal(float)
    pacing_signal = pyqtSignal(float, float)

    def __init__(self, config, active_channels, sample_delay, jlink_instance=None, elf_db=None,
                 jlink_lock=None, openocd_arbiter=None, jlink_session=None, record_path=None):
        super().__init__()
        self.config = config
        self.channels = active_channels
        self.sample_delay = sample_delay
        self.jlink = jlink_instance
        self.jlink_lock = jlink_lock or threading.RLock()
        self.elf_db = elf_db
        self.openocd_arbiter = openocd_arbiter
        self.jlink_session = jlink_session
        self.record_path = str(record_path or "")
        self.record_paths = [self.record_path] if self.record_path else []
        self.running = True
        self.is_link_alive = False
        self.active_socket = None
        self._link_loss_reported = False
        self._readable_ranges = []
        # EmberProbe-style host flow control: keep at most one batch in flight
        # and merge flushes into a bounded pending queue while the GUI is busy.
        self._batch_lock = threading.Lock()
        self._batch_in_flight = False
        self._pending_batch = []
        self._max_pending_packets = 60000
        # Adaptive pacing: keep the probe duty cycle bounded so a target rate
        # the probe cannot sustain backs off instead of hammering continuously.
        self._target_interval = max(0.0, float(sample_delay or 0.0))
        self._effective_interval = self._target_interval
        self._recent_durations = deque(maxlen=32)
        self._consecutive_successes = 0
        self._last_backoff_at = 0.0
        self._pacing_warmup = True
        # Multi-rate table consumer (visible watch rows, ~20 Hz by default).
        self._table_lock = threading.Lock()
        self._table_requests = []
        self._table_interval = 0.2
        self._table_version = 0
        self._table_cursor = 0
        self._cycle_skipped_keys = set()
        self._cycle_deadline_hit = False
        self._layout_lock = threading.Lock()
        self._layout_requests = []
        self._layout_interval = 0.4
        self._layout_next_run = 0.0
        self._layout_cache = {}
        self._layout_forced = False
        self._layout_failed = {}
        # OpenOCD read strategy: native read_memory command, batched join,
        # optional emberprobe_read_scatter, with legacy mdw/mdh/mdb fallback.
        self._openocd_read_cmd = "ocd_read_memory"
        self._openocd_batch_unsupported = False
        self._openocd_scatter = False
        self._openocd_scatter_checked = False
        self._openocd_scatter_rechecked = False
        self._openocd_scatter_failures = 0
        self._plan_cache = {}
        self._jlink_plan_cache = {}
        self._consecutive_read_errors = 0
        self._last_warning_text = ""
        self._last_warning_at = 0.0
        self._integrity_lock = threading.Lock()
        self.integrity_stats = {
            "hardware_read_count": 0,
            "successful_sample_count": 0,
            "rust_produced_count": 0,
            "rust_sent_count": 0,
            "python_received_count": 0,
            "ui_displayed_count": 0,
            "recorded_count": 0,
            "queue_overflow_count": 0,
            "queue_overflow_samples": 0,
            "pending_overflow_dropped": 0,
            "dropped_sample_count": 0,
            "sequence_gap_count": 0,
            "duplicate_sample_count": 0,
            "read_errors": 0,
        }
        self._last_sequence_next = None
        self._last_integrity_warning_at = 0.0

    def _emit_or_buffer(self, batch):
        if not self.running or not batch:
            return
        overflow = 0
        payload = None
        with self._batch_lock:
            self._pending_batch.extend(batch)
            if self._batch_in_flight:
                overflow = len(self._pending_batch) - self._max_pending_packets
                if overflow > 0:
                    del self._pending_batch[:overflow]
                    self.integrity_stats["pending_overflow_dropped"] += overflow
                    self.integrity_stats["dropped_sample_count"] += overflow
                payload = None
            else:
                self._batch_in_flight = True
                payload = self._pending_batch
                self._pending_batch = []
                self.integrity_stats["ui_displayed_count"] += len(payload)
        if overflow > 0:
            self._warn_integrity(
                f"采样接收缓冲溢出：已显式丢弃最旧 {overflow} 个样本（GUI 处理过慢，累计丢弃 {self.integrity_stats['pending_overflow_dropped']}）"
            )
        if payload is not None:
            self.data_received.emit(payload)

    def integrity_snapshot(self):
        with self._integrity_lock:
            return dict(self.integrity_stats)

    def _warn_integrity(self, message):
        now = time.monotonic()
        if now - self._last_integrity_warning_at < 1.0:
            return
        self._last_integrity_warning_at = now
        self.warning_signal.emit(message)

    def ack_batch(self):
        """Release the in-flight batch after the GUI thread consumed it."""
        with self._batch_lock:
            self._batch_in_flight = False

    def set_table_requests(self, requests, interval=0.2):
        """Publish the currently visible watch-table scalar reads."""
        cleaned = []
        seen = set()
        for key, address, size in requests or ():
            try:
                address = int(address)
                size = int(size)
            except (TypeError, ValueError):
                continue
            if address < 0 or size <= 0 or size > 8 or key in seen:
                continue
            seen.add(key)
            cleaned.append((key, address, size))
            if len(cleaned) >= SAMPLING_MAX_TABLE_REQUESTS:
                break
        try:
            interval = max(0.02, float(interval or 0.2))
        except (TypeError, ValueError):
            interval = 0.2
        with self._table_lock:
            if cleaned != self._table_requests:
                self._table_requests = cleaned
                self._table_version += 1
                self._table_cursor = 0
                self._plan_cache.clear()
            self._table_interval = interval

    def set_layout_requests(self, requests, interval=0.4):
        try:
            cleaned = []
            for request in requests or ():
                if not isinstance(request, dict) or not request.get("key"):
                    continue
                info = request.get("info")
                if not isinstance(info, dict):
                    continue
                cleaned.append({
                    "key": str(request["key"]),
                    "address": int(request.get("address", 0) or 0),
                    "info": info,
                })
            interval = max(0.1, float(interval or 0.4))
        except (TypeError, ValueError):
            return
        with self._layout_lock:
            keys = {item["key"] for item in cleaned}
            old = {item["key"] for item in self._layout_requests}
            self._layout_requests = cleaned
            self._layout_interval = interval
            self._layout_forced = True
            if old - keys:
                for stale in old - keys:
                    self._layout_cache.pop(stale, None)
                    self._layout_failed.pop(stale, None)

    def _peek_layout_requests(self):
        with self._layout_lock:
            return list(self._layout_requests)

    def _layout_read_openocd(self, sock, address, size):
        response = self._openocd_request(sock, f"mdb 0x{int(address):x} {int(size)}")
        text = str(response or "")
        if "ERROR" in text.upper() or ":" not in text:
            raise runtime_objects.LayoutReadError("OpenOCD layout read failed")
        values = []
        for line in text.splitlines():
            if ":" in line:
                try:
                    values.extend(int(token, 16) & 0xFF for token in line.split(":", 1)[1].split())
                except ValueError as exc:
                    raise runtime_objects.LayoutReadError("OpenOCD layout data invalid") from exc
        if len(values) < int(size):
            raise runtime_objects.LayoutReadError("OpenOCD layout read returned too few bytes")
        return bytes(values[:int(size)])

    def _layout_read_jlink(self, link, address, size):
        try:
            if getattr(link, "remote_child_link", False):
                values = link.memory_read8(int(address), int(size))
            else:
                with self.jlink_lock:
                    values = link.memory_read8(int(address), int(size))
            if not values or len(values) < int(size):
                raise runtime_objects.LayoutReadError("J-Link layout read returned too few bytes")
            return bytes(int(value) & 0xFF for value in values[:int(size)])
        except runtime_objects.LayoutReadError:
            raise
        except Exception as exc:
            raise runtime_objects.LayoutReadError(str(exc)) from exc

    def _process_layout_requests(self, openocd_sock=None, jlink_link=None):
        requests = self._peek_layout_requests()
        with self._layout_lock:
            forced = self._layout_forced
            self._layout_forced = False
            interval = self._layout_interval
        self._layout_next_run = time.monotonic() + interval
        if not requests:
            return
        remote_layout = bool(getattr(jlink_link, "remote_child_link", False))
        budget_deadline = time.monotonic() + (0.18 if remote_layout else 0.035)
        for request in requests:
            if time.monotonic() >= budget_deadline:
                break
            key = request["key"]
            address = request["address"]
            info = request["info"]
            cache = self._layout_cache.get(key)
            if (cache is not None and not forced and cache.get("address") == address
                    and cache.get("kind") == info.get("kind")):
                read_fn = None
            calls = [0]
            deadline = min(budget_deadline, time.monotonic() + (0.06 if remote_layout else 0.02))

            def read(mem_address, size, _calls=calls, _deadline=deadline):
                calls[0] += 1
                if time.monotonic() >= _deadline or _calls[0] > 96:
                    raise runtime_objects.LayoutReadError("layout scan timed out")
                if openocd_sock is not None:
                    return self._layout_read_openocd(openocd_sock, mem_address, size)
                if jlink_link is not None:
                    if getattr(jlink_link, "remote_child_link", False):
                        jlink_link.timeout = max(0.005, min(0.06, _deadline - time.monotonic()))
                    return self._layout_read_jlink(jlink_link, mem_address, size)
                raise runtime_objects.LayoutReadError("调试后端不可用")

            try:
                if cache is not None and cache.get("address") == address and cache.get("kind") == info.get("kind"):
                    try:
                        signature = runtime_objects.quick_layout_signature(info, address, read)
                        if signature == cache.get("signature"):
                            self._layout_failed.pop(key, None)
                            continue
                    except runtime_objects.LayoutReadError:
                        signature = None
                result = runtime_objects.scan_layout(
                    info, address, read, deadline,
                    rtti_types=getattr(self.elf_db, "rtti_types", None),
                )
                signature = result.get("signature")
                cache_entry = {
                    "address": address, "kind": info.get("kind"),
                    "signature": signature, "result": result,
                }
                self._layout_cache[key] = cache_entry
                self._layout_failed.pop(key, None)
                self.layout_signal.emit({
                    "key": key, "ok": True,
                    "children": result.get("children", []),
                    "note": result.get("note", ""),
                    "signature": signature,
                })
            except runtime_objects.LayoutReadError as exc:
                error_text = str(exc)
                if self._layout_failed.get(key) == error_text:
                    continue
                self._layout_failed[key] = error_text
                self.layout_signal.emit({
                    "key": key, "ok": False, "children": [],
                    "error": error_text, "note": "",
                })
            except Exception as exc:
                error_text = str(exc)
                if self._layout_failed.get(key) == error_text:
                    continue
                self._layout_failed[key] = error_text
                self.layout_signal.emit({
                    "key": key, "ok": False, "children": [],
                    "error": error_text, "note": "",
                })

    def _snapshot_table_requests(self):
        with self._table_lock:
            return list(self._table_requests), self._table_interval, self._table_version

    def _openocd_plan_cost(self, items):
        batches, _groups = self._plan_for(items, self._readable_ranges)
        bytes_total = 0
        commands = 0
        for batch in batches:
            for unit in batch:
                bytes_total += int(unit["byte_count"])
                commands += 1
        return bytes_total, commands

    def _jlink_blocks_for(self, items):
        cache_key = tuple((int(address), int(size)) for _key, address, size in items)
        cache = getattr(self, "_jlink_plan_cache", None)
        if cache is None:
            cache = self._jlink_plan_cache = {}
        cached = cache.get(cache_key)
        if cached is not None:
            return cached
        channels = [
            {"ch_idx": index, "addr": address, "width": size}
            for index, (_key, address, size) in enumerate(items)
        ]
        blocks = build_contiguous_read_blocks(
            channels,
            max_bytes=JLINK_MAX_READ_BLOCK_BYTES,
            max_gap=JLINK_MAX_READ_GAP if self._readable_ranges else 0,
            allowed_ranges=self._readable_ranges,
        )
        if len(cache) >= JLINK_MAX_PLAN_CACHE:
            cache.clear()
        cache[cache_key] = blocks
        return blocks

    def _jlink_plan_cost(self, items):
        budget_bytes = 0
        blocks = self._jlink_blocks_for(items)
        for block_start, block_size, _members in blocks:
            aligned_start = int(block_start) & ~3
            aligned_end = (int(block_start) + int(block_size) + 3) & ~3
            budget_bytes += max(0, aligned_end - aligned_start)
        return budget_bytes, len(blocks)

    def _plan_cost(self, openocd_mode, items):
        if not items:
            return 0, 0
        if openocd_mode:
            return self._openocd_plan_cost(items)
        return self._jlink_plan_cost(items)

    def _select_table_requests(self, openocd_mode, wave_items, requests):
        """Pick a fair table slice that fits the remaining cycle budget."""
        count = len(requests)
        if count == 0:
            return [], 0
        cursor = int(getattr(self, "_table_cursor", 0)) % count
        ordered = list(requests[cursor:]) + list(requests[:cursor])

        def as_items(entries):
            return wave_items + [
                (("t", key), address, size) for key, address, size in entries
            ]

        max_bytes = SAMPLING_CYCLE_MAX_BYTES
        max_commands = SAMPLING_CYCLE_MAX_COMMANDS
        if wave_items:
            # Keep low-rate table reads from creating multi-millisecond gaps in
            # waveform sampling; table rows rotate through the remaining budget.
            wave_cost = self._plan_cost(openocd_mode, wave_items)
            max_bytes = min(max_bytes, wave_cost[0] + 1024)
            max_commands = min(max_commands, wave_cost[1] + 8)
        all_cost = self._plan_cost(openocd_mode, as_items(ordered))
        if all_cost[0] <= max_bytes and all_cost[1] <= max_commands:
            return ordered, 0

        def fits(prefix_count):
            items = wave_items if prefix_count <= 0 else as_items(ordered[:prefix_count])
            cost = self._plan_cost(openocd_mode, items)
            return cost[0] <= max_bytes and cost[1] <= max_commands

        low, high, best = 0, count, 0
        while low <= high:
            middle = (low + high) // 2
            if fits(middle):
                best = middle
                low = middle + 1
            else:
                high = middle - 1
        if best <= 0:
            return [], cursor
        next_cursor = (cursor + best) % count
        if best == count:
            next_cursor = 0
        return ordered[:best], next_cursor

    def _cycle_deadline_seconds(self):
        effective = max(
            0.001,
            self._target_interval,
            self._effective_interval,
        )
        return max(0.02, min(0.25, effective * 8.0))

    def _record_cycle(self, duration_s, now_mono):
        """Adapt the effective sample period with median cost + hysteresis."""
        if self._target_interval <= 0.0:
            return
        self._recent_durations.append(max(0.0, float(duration_s)))
        self._consecutive_successes += 1
        count = len(self._recent_durations)
        if count < 8:
            return
        ordered = sorted(self._recent_durations)
        cost = ordered[count // 2]
        target = self._target_interval
        threshold = 0.85
        required = math.ceil(cost / threshold * 1000.0) / 1000.0
        desired = min(10.0, max(target, required))
        effective = self._effective_interval
        if self._pacing_warmup:
            self._effective_interval = desired
            self._pacing_warmup = False
            self._consecutive_successes = 0
            self._last_backoff_at = now_mono
            return
        if desired > effective * 1.15:
            next_interval = min(10.0, max(effective * 1.10, desired))
            if next_interval > effective:
                self._effective_interval = next_interval
                self._consecutive_successes = 0
                self._last_backoff_at = now_mono
        elif (
            desired < effective * 0.65
            and self._consecutive_successes >= 24
            and now_mono - self._last_backoff_at >= 1.0
        ):
            self._effective_interval = max(target, desired)
            self._consecutive_successes = 0
            self._last_backoff_at = now_mono

    def _record_native_integrity(self, sample_count, start_seq, produced_total,
                                 dropped_samples, overflow_frames, read_errors):
        gap_warning = ""
        with self._integrity_lock:
            stats = self.integrity_stats
            stats["python_received_count"] += int(sample_count)
            stats["successful_sample_count"] += int(sample_count)
            if read_errors is not None:
                stats["read_errors"] = max(stats["read_errors"], int(read_errors))
            if produced_total is not None:
                stats["rust_produced_count"] = max(
                    stats["rust_produced_count"], int(produced_total)
                )
                stats["hardware_read_count"] = stats["rust_produced_count"]
            if dropped_samples is not None:
                stats["queue_overflow_samples"] = max(
                    stats["queue_overflow_samples"], int(dropped_samples)
                )
            if overflow_frames is not None:
                stats["queue_overflow_count"] = max(
                    stats["queue_overflow_count"], int(overflow_frames)
                )
            if dropped_samples is not None and produced_total is not None:
                stats["rust_sent_count"] = max(
                    stats["rust_sent_count"], int(produced_total) - int(dropped_samples)
                )
            if start_seq is not None:
                start_seq = int(start_seq)
                sample_count = int(sample_count)
                expected = self._last_sequence_next
                if expected is None:
                    self._last_sequence_next = start_seq + sample_count
                elif start_seq > expected:
                    gap = start_seq - expected
                    stats["sequence_gap_count"] += 1
                    stats["dropped_sample_count"] += gap
                    gap_warning = (
                        f"采样序列缺口：缺失 {gap} 个样本"
                        f"（队列溢出累计 {stats['queue_overflow_count']} 帧，"
                        f"缺口累计 {stats['dropped_sample_count']}）"
                    )
                    self._last_sequence_next = start_seq + sample_count
                elif start_seq < expected:
                    duplicates = min(expected - start_seq, sample_count)
                    if duplicates > 0:
                        stats["duplicate_sample_count"] += duplicates
                    if start_seq + sample_count > expected:
                        self._last_sequence_next = start_seq + sample_count
                else:
                    self._last_sequence_next = expected + sample_count
        if gap_warning:
            self._warn_integrity(gap_warning)

    def _report_warning(self, message):
        if not self.running or not message:
            return
        now = time.monotonic()
        if message == self._last_warning_text and now - self._last_warning_at < 2.0:
            return
        self._last_warning_text = message
        self._last_warning_at = now
        self.warning_signal.emit(message)

    def _report_link_lost(self, error):
        if self._link_loss_reported or not self.running:
            return
        self._link_loss_reported = True
        message = str(error or "调试后端通信中断")
        self.link_lost.emit(message)

    # ---- OpenOCD read plan -------------------------------------------------
    def _plan_for(self, items, readable_ranges):
        key = (tuple(items), tuple(readable_ranges or ()))
        plan = self._plan_cache.get(key)
        if plan is not None:
            return plan
        plan = compile_openocd_read_batches(items, readable_ranges)
        if len(self._plan_cache) >= 32:
            self._plan_cache.clear()
        self._plan_cache[key] = plan
        return plan

    def _openocd_request(self, sock, command):
        payload = command if isinstance(command, bytes) else str(command).encode("utf-8")
        if not payload.endswith(b"\x1a"):
            payload += b"\x1a"
        sock.sendall(payload)
        return receive_tcl_response(sock)

    def _probe_openocd_scatter(self, sock):
        response = self._openocd_request(sock, "emberprobe_read_scatter version")
        if str(response or "").strip() == "1":
            self._openocd_scatter = True
        self._openocd_scatter_checked = True

    def _openocd_connect(self):
        sock = connect_openocd_tcl(self.config, timeout=0.3)
        sock.settimeout(0.5)
        self.active_socket = sock
        self.is_link_alive = True
        self._openocd_scatter = False
        self._openocd_scatter_checked = False
        self._openocd_scatter_rechecked = False
        self._openocd_scatter_failures = 0
        self._openocd_batch_unsupported = False
        self._openocd_read_cmd = "ocd_read_memory"
        self._plan_cache.clear()
        try:
            self._probe_openocd_scatter(sock)
        except Exception:
            self._openocd_close(sock)
            raise
        return sock

    def _openocd_close(self, sock):
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
        if self.active_socket is sock:
            self.active_socket = None
        self.is_link_alive = False

    def _openocd_switch_read_cmd(self):
        if self._openocd_read_cmd == "ocd_read_memory":
            self._openocd_read_cmd = "read_memory"
            return True
        if self._openocd_read_cmd == "read_memory":
            self._openocd_read_cmd = "legacy"
            return True
        return False

    def _openocd_read_legacy_unit(self, sock, unit):
        bits, elem_bytes, count = unit["shape"]
        command = {32: "mdw", 16: "mdh", 8: "mdb"}[bits]
        command += f" {hex(unit['start'])}"
        if count > 1:
            command += f" {count}"
        response = self._openocd_request(sock, command)
        values = parse_openocd_elements(response, bits, force_hex=True)
        if values is None or len(values) < count:
            return None
        mask = (1 << bits) - 1
        return b"".join(
            int(value & mask).to_bytes(elem_bytes, "little") for value in values[:count]
        )

    def _openocd_decode_native(self, response, unit):
        bits, elem_bytes, count = unit["shape"]
        values = parse_openocd_elements(response, bits)
        if values is None or len(values) != count:
            return None
        mask = (1 << bits) - 1
        return b"".join(
            int(value & mask).to_bytes(elem_bytes, "little") for value in values[:count]
        )

    def _openocd_read_scatter_chunk(self, sock, units):
        segments = " ".join(
            f"{{0x{unit['start']:x} {unit['shape'][0]} {unit['shape'][2]}}}" for unit in units
        )
        response = self._openocd_request(sock, f"emberprobe_read_scatter {segments}")
        text = str(response or "").replace("\r", "")
        lower = text.lower()
        if ("invalid command" in lower or "unknown command" in lower
                or "unsupported" in lower or "error" in lower or "failed" in lower):
            self._openocd_scatter_failures += 1
            if "unsupported" in lower or self._openocd_scatter_failures >= 3:
                self._openocd_scatter = False
            return None
        lines = [line.strip() for line in text.split("\n") if line.strip()]
        if len(lines) != len(units):
            self._openocd_scatter_failures += 1
            if self._openocd_scatter_failures >= 3:
                self._openocd_scatter = False
            return None
        results = {}
        for unit, line in zip(units, lines):
            if (len(line) != unit["byte_count"] * 2
                    or not re.fullmatch(r"[0-9a-fA-F]+", line)):
                self._openocd_scatter_failures += 1
                if self._openocd_scatter_failures >= 3:
                    self._openocd_scatter = False
                return None
            results[unit["index"]] = bytes.fromhex(line)
        self._openocd_scatter_failures = 0
        return results

    def _openocd_read_all(self, sock, items, readable_ranges, deadline=None):
        batches, groups = self._plan_for(items, readable_ranges)
        self._cycle_deadline_hit = False
        self._cycle_skipped_keys = set()
        if not groups:
            return {}
        units = [unit for batch in batches for unit in batch]

        def expired():
            return deadline is not None and time.perf_counter() >= deadline

        def mark_unattempted(attempted):
            skipped_groups = set()
            for unit in units:
                if unit["index"] not in attempted:
                    skipped_groups.add(unit["group"])
            for group_index in skipped_groups:
                for key, _address, _size in groups[group_index]["items"]:
                    self._cycle_skipped_keys.add(key)

        for _attempt in range(4):
            if self._openocd_scatter:
                scatter_results = {}
                attempted = set()
                ok = True
                offset_index = 0
                while offset_index < len(units):
                    if expired():
                        self._cycle_deadline_hit = True
                        ok = False
                        mark_unattempted(attempted)
                        break
                    chunk = []
                    bytes_total = 0
                    while (offset_index < len(units)
                           and len(chunk) < OPENOCD_SCATTER_MAX_SEGMENTS
                           and (not chunk or bytes_total + units[offset_index]["byte_count"]
                                <= OPENOCD_SCATTER_MAX_BYTES)):
                        unit = units[offset_index]
                        chunk.append(unit)
                        bytes_total += unit["byte_count"]
                        offset_index += 1
                    for unit in chunk:
                        attempted.add(unit["index"])
                    chunk_result = self._openocd_read_scatter_chunk(sock, chunk)
                    if chunk_result is None:
                        ok = False
                        break
                    scatter_results.update(chunk_result)
                if ok:
                    return decode_openocd_read_units(units, scatter_results, groups)
                if self._cycle_deadline_hit:
                    return decode_openocd_read_units(units, scatter_results, groups)
            unit_results = {}
            fallback_needed = False
            attempted = set()
            if self._openocd_read_cmd == "legacy":
                for unit in units:
                    if expired():
                        self._cycle_deadline_hit = True
                        mark_unattempted(attempted)
                        break
                    attempted.add(unit["index"])
                    unit_results[unit["index"]] = self._openocd_read_legacy_unit(sock, unit)
                return decode_openocd_read_units(units, unit_results, groups)
            for batch in batches:
                if fallback_needed:
                    break
                if expired():
                    self._cycle_deadline_hit = True
                    mark_unattempted(attempted)
                    break
                if len(batch) == 1 or self._openocd_batch_unsupported:
                    for unit in batch:
                        if expired():
                            self._cycle_deadline_hit = True
                            mark_unattempted(attempted)
                            break
                        attempted.add(unit["index"])
                        response = self._openocd_request(
                            sock,
                            f"{self._openocd_read_cmd} 0x{unit['start']:x} "
                            f"{unit['shape'][0]} {unit['shape'][2]}",
                        )
                        lower = str(response or "").lower()
                        if "invalid command name" in lower or "unknown command" in lower:
                            fallback_needed = True
                            self._openocd_switch_read_cmd()
                            break
                        unit_results[unit["index"]] = self._openocd_decode_native(
                            response, unit
                        )
                    if self._cycle_deadline_hit:
                        break
                    continue
                for unit in batch:
                    attempted.add(unit["index"])
                calls = " ".join(
                    f"[{self._openocd_read_cmd} 0x{unit['start']:x} "
                    f"{unit['shape'][0]} {unit['shape'][2]}]"
                    for unit in batch
                )
                response = self._openocd_request(sock, f'join [list {calls}] "\\n"')
                text = str(response or "").replace("\r", "")
                lower = text.lower()
                if "invalid command name" in lower or "unknown command" in lower:
                    if "join" in lower or "list" in lower:
                        self._openocd_batch_unsupported = True
                        fallback_needed = True
                        continue
                    fallback_needed = True
                    self._openocd_switch_read_cmd()
                    continue
                lines = text.split("\n")
                while lines and lines[-1] == "":
                    lines.pop()
                if len(lines) != len(batch):
                    self._openocd_batch_unsupported = True
                    fallback_needed = True
                    continue
                for unit, line in zip(batch, lines):
                    unit_results[unit["index"]] = self._openocd_decode_native(line, unit)
            if fallback_needed:
                if self._cycle_deadline_hit:
                    return decode_openocd_read_units(units, {}, groups)
                continue
            return decode_openocd_read_units(units, unit_results, groups)
        return decode_openocd_read_units(units, {}, groups)

    HS_CAPTURE_SYMBOL = "mcu_hs_capture"
    HS_CAPTURE_MAGIC = 0x4D485343
    HS_CAPTURE_HEADER_WORDS = 20

    @staticmethod
    def _jlink_direct_readmem(link):
        dll = getattr(link, "_dll", None) if link is not None else None
        reader = getattr(dll, "JLINKARM_ReadMem", None) if dll is not None else None
        return reader if callable(reader) else None

    def _build_jlink_fast_blocks(self, channels):
        """Pre-compile contiguous ReadMem blocks and per-channel decoders."""
        plan_channels = [
            {"ch_idx": ch["ch_idx"], "addr": ch["addr"], "width": ch["width"]}
            for ch in channels
        ]
        try:
            speed_khz = int(jlink_connect_speed_khz(self.config))
        except Exception:
            speed_khz = 4000
        blocks = build_cost_optimized_read_blocks(
            plan_channels,
            allowed_ranges=self._readable_ranges,
            cost_table=jlink_read_cost_model(speed_khz),
        )
        by_idx = {int(ch["ch_idx"]): ch for ch in channels}
        formats = {
            (True, 4): "<f",
            (True, 8): "<d",
            (False, 1): None,
            (False, 2): None,
            (False, 4): None,
            (False, 8): None,
        }
        specs = []
        for block_start, block_size, members in blocks:
            buffer = ctypes.create_string_buffer(int(block_size))
            decoders = []
            for member in members:
                channel = by_idx[int(member["ch_idx"])]
                width = int(channel["width"])
                offset = int(channel["addr"]) - int(block_start)
                is_float = bool(channel.get("is_float"))
                signed = bool(channel.get("is_signed"))
                bit_size = int(channel.get("bit_size", 0) or 0)
                bit_shift = int(channel.get("bit_shift", 0) or 0)
                if bit_size:
                    unsigned_fmt = {1: "<B", 2: "<H", 4: "<I", 8: "<Q"}[width]
                    unpacker = struct.Struct(unsigned_fmt)
                    kind = "bit"
                elif is_float:
                    unpacker = struct.Struct("<f" if width == 4 else "<d")
                    kind = "float"
                else:
                    fmt = {
                        1: "<b" if signed else "<B",
                        2: "<h" if signed else "<H",
                        4: "<i" if signed else "<I",
                        8: "<q" if signed else "<Q",
                    }[width]
                    unpacker = struct.Struct(fmt)
                    kind = "float" if False else "int"
                decoders.append((
                    int(member["ch_idx"]), offset, width, unpacker, kind,
                    bit_size, bit_shift, signed,
                ))
            specs.append((int(block_start), int(block_size), buffer, decoders))
        return specs

    @staticmethod
    def _jlink_can_spawn_sampler(link):
        reader = HighSpeedSamplingWorker._jlink_direct_readmem(link)
        return reader is not None and type(reader).__name__ in ("_FuncPtr", "_CFuncPtr")

    def _service_jlink_auxiliary(self, link, wave_items, aux, enable_table=True, enable_layout=True):
        cycle_start = time.perf_counter()
        now_mono = time.monotonic()
        if cycle_start >= aux["next_table_check"]:
            aux["next_table_check"] = cycle_start + 0.01
            requests, interval, _version = self._snapshot_table_requests()
            aux["table_requests"] = requests
            aux["table_interval"] = interval
        if enable_table and aux["table_requests"] and cycle_start >= aux["next_table_due"]:
            selected, self._table_cursor = self._select_table_requests(
                False, wave_items, aux["table_requests"]
            )
            aux["next_table_due"] = cycle_start + aux["table_interval"]
            if selected:
                table_items = [
                    (("t", key), address, size)
                    for key, address, size in selected
                ]
                try:
                    with self.jlink_lock:
                        results = self._jlink_read_all(link, table_items)
                    self.table_signal.emit(
                        {key: results.get(("t", key)) for key, _a, _s in selected},
                        {key for key, _a, _s in selected},
                    )
                except Exception as exc:  # noqa: BLE001
                    self._report_warning(f"采样表格读取失败，正在重试：{exc}")
        if not enable_layout:
            return
        if self._jlink_aux_layout_due(aux, now_mono):
            try:
                self._process_layout_requests(jlink_link=link)
            except Exception:
                pass

    def _jlink_aux_layout_due(self, aux, now_mono=None):
        cycle_start = time.perf_counter()
        if now_mono is None:
            now_mono = time.monotonic()
        if cycle_start >= aux["next_layout_check"]:
            aux["next_layout_check"] = cycle_start + 0.2
            if self._peek_layout_requests():
                aux["next_layout_due"] = cycle_start
        if now_mono >= aux["next_layout_due"]:
            aux["next_layout_due"] = now_mono + max(0.1, float(self._layout_interval))
            return bool(self._peek_layout_requests())
        return False

    @staticmethod
    def _native_fast_sampler_path():
        # Native children load their own temporary DLL copy (same as pylink),
        # isolating their J-Link session from the parent.  Rust is preferred,
        # then C, then the Python fallback.  Set MCU_STUDIO_NATIVE_SAMPLER=0 to
        # force Python, or =c to force the C child for diagnostics.
        choice = os.environ.get("MCU_STUDIO_NATIVE_SAMPLER", "").strip().lower()
        if choice == "0":
            return None
        names = ["fast_sampler.exe"] if choice == "c" else [
            "fast_sampler_rs.exe", "fast_sampler.exe"
        ]
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        directories = []
        if getattr(sys, "frozen", False):
            base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(sys.executable)))
            directories.append(os.path.join(base, "runtime"))
            directories.append(
                os.path.join(os.path.dirname(os.path.abspath(sys.executable)), "runtime")
            )
        directories.append(os.path.join(root, "runtime"))
        for name in names:
            for directory in directories:
                candidate = os.path.join(directory, name)
                if os.path.isfile(candidate):
                    return candidate
        return None

    def _run_jlink_subprocess_loop(self, link, parsed_channels):
        """Run native fast sampling owning the only J-Link session."""
        if not self._jlink_can_spawn_sampler(link):
            return False
        session = self.jlink_session
        if session is None:
            started_any = False
            consecutive_failures = 0
            while self.running:
                status = self._run_jlink_sampler_child(link, parsed_channels, None, None)
                if getattr(self, "_last_child_started", False):
                    started_any = True
                if status == "layout":
                    if self.running:
                        try:
                            self._process_layout_requests(jlink_link=link)
                        except Exception:
                            pass
                    continue
                if status == "failed":
                    consecutive_failures += 1
                    if consecutive_failures <= 2 and self.running:
                        # Transient probe release race after a previous child
                        # was stopped: give the J-Link DLL a short retry window.
                        time.sleep(0.15)
                        continue
                    return False
                consecutive_failures = 0
                if status == "lost":
                    return True
                if status == "stopped":
                    return started_any
            return started_any
        generation = session.register_sampling_worker(self)
        self.session_generation = generation
        started_any = False
        try:
            consecutive_failures = 0
            while self.running:
                if session.pause_requested(self, generation):
                    session.notify_child_paused(self, generation)
                    if not session.wait_resume(
                        self, generation, lambda: self.running
                    ):
                        break
                    continue
                if not session.acquire_child_session(self, generation):
                    break
                status = self._run_jlink_sampler_child(
                    link, parsed_channels, session, generation
                )
                session.child_ended(self, generation)
                if getattr(self, "_last_child_started", False):
                    started_any = True
                if status == "paused":
                    session.notify_child_paused(self, generation)
                    if not session.wait_resume(
                        self, generation, lambda: self.running
                    ):
                        break
                    continue
                if status == "layout":
                    session.notify_child_paused(self, generation)
                    try:
                        with session.worker_parent_scope(self, generation) as parent_link:
                            try:
                                self._process_layout_requests(jlink_link=parent_link)
                            except Exception:
                                pass
                    finally:
                        session._pause_requested = False
                        session.resume_event.set()
                    continue
                if status == "failed":
                    consecutive_failures += 1
                    if consecutive_failures <= 2 and self.running:
                        time.sleep(0.15)
                        continue
                    return False
                consecutive_failures = 0
                if status == "lost":
                    return True
                if status == "stopped":
                    break
            return started_any
        finally:
            session.unregister_sampling_worker(self)

    def _next_record_path(self):
        # Resuming after a parent-side probe operation spawns another process.
        # Never let File::create truncate the preceding segment.
        current = self.record_paths[-1]
        if not os.path.exists(current):
            return current
        base, ext = os.path.splitext(self.record_path)
        number = len(self.record_paths)
        path = f"{base}-part{number + 1}{ext}"
        while os.path.exists(path):
            number += 1
            path = f"{base}-part{number + 1}{ext}"
        metadata = read_sidecar(self.record_path)
        metadata["recording_id"] = os.path.basename(path)
        metadata["created_at"] = time.time()
        write_sidecar(path, metadata)
        self.record_paths.append(path)
        return path

    def _run_jlink_sampler_child(self, link, parsed_channels, session=None, generation=None):
        """Run one sampler child process instance and report why it ended."""
        if not self._jlink_can_spawn_sampler(link):
            return "failed"
        plan_channels = [
            {"ch_idx": ch["ch_idx"], "addr": ch["addr"], "width": ch["width"]}
            for ch in parsed_channels
        ]
        speed_khz = int(jlink_connect_speed_khz(self.config))
        blocks = build_cost_optimized_read_blocks(
            plan_channels,
            allowed_ranges=self._readable_ranges,
            cost_table=jlink_read_cost_model(speed_khz),
        )
        by_idx = {ch["ch_idx"]: ch for ch in parsed_channels}
        channel_specs = []
        index_by_ch = {}
        for ch in parsed_channels:
            index_by_ch[ch["ch_idx"]] = len(channel_specs)
            channel_specs.append({
                "ch_idx": int(ch["ch_idx"]),
                "addr": int(ch["addr"]),
                "width": int(ch["width"]),
                "is_float": bool(ch.get("is_float")),
                "is_signed": bool(ch.get("is_signed")),
                "bit_size": int(ch.get("bit_size", 0) or 0),
                "bit_shift": int(ch.get("bit_shift", 0) or 0),
            })
        block_specs = []
        for block_start, block_size, members in blocks:
            block_members = []
            for member in members:
                channel = by_idx[int(member["ch_idx"])]
                block_members.append({
                    "index": index_by_ch[int(member["ch_idx"])],
                    "offset": int(channel["addr"]) - int(block_start),
                })
            block_specs.append({
                "start": int(block_start),
                "size": int(block_size),
                "members": block_members,
            })
        listener = None
        connection = None
        process = None
        stderr_file = None
        child_temp_dir = ""
        table_path = ""
        control_in_path = ""
        control_out_path = ""
        remote_link = None
        started = False
        stderr_text = ""
        native_exe = self._native_fast_sampler_path()
        native_mode = bool(native_exe)
        self._sampler_process = None
        self._sampler_connection = None
        watchdog_tripped = False
        try:
            try:
                listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                listener.bind(("127.0.0.1", 0))
                listener.listen(1)
                listener.settimeout(12.0)
            except Exception:
                return "failed"
            port = int(listener.getsockname()[1])
            fd, table_path = tempfile.mkstemp(prefix="mcu_hs_table_", suffix=".txt")
            os.close(fd)
            if native_mode and "fast_sampler_rs" in os.path.basename(native_exe or ""):
                fd, control_in_path = tempfile.mkstemp(prefix="mcu_hs_ctl_in_", suffix=".txt")
                os.close(fd)
                fd, control_out_path = tempfile.mkstemp(prefix="mcu_hs_ctl_out_", suffix=".txt")
                os.close(fd)
                remote_link = _RemoteChildLink(control_in_path, control_out_path)
                self._last_remote_child_link = remote_link
            device = str(
                getattr(self.config, "jlink_connect_device", "")
                or getattr(self.config, "jlink_device", "")
            )
            if native_mode:
                dll_path = jlink_dll_path(getattr(self.config, "jlink_dll_dir", ""))
                config_lines = [
                    f"port={port}",
                    f"dll={dll_path}",
                    f"device={device}",
                    f"speed={speed_khz}",
                    f"interval={float(self._target_interval or 0.0):.9f}",
                    f"table_path={table_path}",
                    f"nch={len(channel_specs)}",
                ]
                if control_in_path:
                    config_lines.append(f"control_path={control_in_path}")
                    config_lines.append(f"control_out_path={control_out_path}")
                if (self.record_path
                        and "fast_sampler_rs" in os.path.basename(native_exe or "")):
                    config_lines.append(f"record_path={self._next_record_path()}")
                for spec in channel_specs:
                    config_lines.append(
                        "ch={ch_idx},{addr},{width},{is_float},{is_signed},{bit_size},{bit_shift}".format(
                            ch_idx=spec["ch_idx"], addr=spec["addr"], width=spec["width"],
                            is_float=int(spec["is_float"]), is_signed=int(spec["is_signed"]),
                            bit_size=spec["bit_size"], bit_shift=spec["bit_shift"],
                        )
                    )
                config_lines.append(f"nblocks={len(block_specs)}")
                for block in block_specs:
                    config_lines.append(
                        f"block={block['start']},{block['size']},{len(block['members'])}"
                    )
                    for member in block["members"]:
                        config_lines.append(f"member={member['offset']},{member['index']}")
                command = [native_exe]
            else:
                config_lines = []
                payload = {
                    "port": port,
                    "table_path": table_path,
                    "jlink_dll_dir": str(getattr(self.config, "jlink_dll_dir", "")),
                    "connect_device": device,
                    "speed_khz": speed_khz,
                    "target_interval": float(self._target_interval or 0.0),
                    "channels": channel_specs,
                    "blocks": block_specs,
                }
                if getattr(sys, "frozen", False):
                    command = [sys.executable, "--fast-sampler"]
                else:
                    command = [sys.executable, "-m", "mcu_studio.fast_sampler"]
            root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            child_temp_dir = tempfile.mkdtemp(prefix="mcu_sampler_")
            env = os.environ.copy()
            env["PYTHONPATH"] = root + os.pathsep + env.get("PYTHONPATH", "")
            # Keep every child-created temporary DLL copy inside a private
            # directory that we delete even when the child must be killed.
            for temp_key in ("TEMP", "TMP", "TMPDIR"):
                env[temp_key] = child_temp_dir
            creationflags = 0x08000000 if os.name == "nt" else 0
            try:
                stderr_file = tempfile.TemporaryFile()
                process = subprocess.Popen(
                    command,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=stderr_file,
                    cwd=root,
                    env=env,
                    creationflags=creationflags,
                )
                self._sampler_process = process
                _ACTIVE_SAMPLER_PROCESSES.add(process)
                if native_mode:
                    process.stdin.write(("\n".join(config_lines) + "\n\n").encode("utf-8"))
                else:
                    process.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
                process.stdin.flush()
                connection, _addr = listener.accept()
                self._sampler_connection = connection
                try:
                    connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    pass
                connection.settimeout(0.05)
            except Exception:
                return "failed"
            finally:
                try:
                    listener.close()
                except Exception:
                    pass
            wave_items = [
                (("w", channel["ch_idx"]), channel["addr"], channel["width"])
                for channel in parsed_channels
            ]
            aux = {
                "table_requests": [],
                "table_interval": 0.2,
                "next_table_due": time.perf_counter(),
                "next_table_check": time.perf_counter(),
                "next_layout_check": time.perf_counter() + 0.1,
                "next_layout_due": time.perf_counter() + 0.4,
            }
            table_keys_by_id = {}
            last_table_version = -1
            channel_order = [int(ch["ch_idx"]) for ch in parsed_channels]
            channel_count = len(channel_order)
            frame_capacity = (
                4 + 8 + 4 + 4 + 512 * (8 + channel_count * 8) + 4 + 512 * 24
            )

            def publish_table():
                nonlocal last_table_version
                requests, interval, version = self._snapshot_table_requests()
                if version == last_table_version:
                    return
                last_table_version = version
                table_keys_by_id.clear()
                lines = [f"interval {float(interval):.6f}"]
                for request_id, (key, address, size) in enumerate(requests, start=1):
                    table_keys_by_id[request_id] = key
                    lines.append(f"{request_id} {int(address)} {int(size)}")
                try:
                    temp_path = table_path + ".tmp"
                    with open(temp_path, "w", encoding="utf-8") as handle:
                        handle.write("\n".join(lines) + "\n")
                    os.replace(temp_path, table_path)
                except OSError:
                    pass

            publish_table()
            last_frame_time = time.perf_counter()

            def service_layout_due():
                if not self._jlink_aux_layout_due(aux):
                    return True
                if remote_link is not None:
                    try:
                        self._process_layout_requests(jlink_link=remote_link)
                    except Exception:
                        pass
                    return True
                return False

            def recv_exact(count):
                nonlocal watchdog_tripped, abort_reason
                chunks = bytearray()
                while len(chunks) < count:
                    if not self.running:
                        return None
                    if session is not None and session.pause_requested(self, generation):
                        abort_reason = "paused"
                        return None
                    if not service_layout_due():
                        abort_reason = "layout"
                        return None
                    try:
                        part = connection.recv(count - len(chunks))
                    except socket.timeout:
                        if time.perf_counter() - last_frame_time > 1.2:
                            watchdog_tripped = True
                            self.terminate_sampler_child()
                            return None
                        publish_table()
                        self._service_jlink_auxiliary(
                            link, wave_items, aux, enable_table=False,
                            enable_layout=False,
                        )
                        continue
                    except OSError:
                        return None
                    if not part:
                        return None
                    chunks.extend(part)
                return bytes(chunks)

            while self.running:
                if session is not None and session.pause_requested(self, generation):
                    abort_reason = "paused"
                    break
                if not service_layout_due():
                    abort_reason = "layout"
                    break
                self._last_child_started = started
                header = recv_exact(4)
                if header is None:
                    break
                frame_length = struct.unpack("<I", header)[0]
                if frame_length <= 0 or frame_length > 64 * 1024 * 1024:
                    raise RuntimeError("fast sampler IPC frame invalid")
                raw = recv_exact(frame_length)
                if raw is None:
                    break
                last_frame_time = time.perf_counter()
                sequence_start = None
                sequence_produced = None
                sequence_dropped = None
                sequence_overflow_frames = None
                sequence_read_errors = None
                if native_mode:
                    if len(raw) < 4:
                        raise RuntimeError("native fast sampler frame too short")
                    magic, = struct.unpack_from("<I", raw, 0)
                    if magic == 0x324D5346:  # FSM2: sequence + integrity counters
                        if len(raw) < 60:
                            raise RuntimeError("native fast sampler frame too short")
                        (magic, rate_value, sample_count, frame_channels,
                         sequence_start, sequence_produced, sequence_dropped,
                         sequence_overflow_frames, sequence_read_errors) = struct.unpack_from(
                            "<IdIIQQQQQ", raw, 0
                        )
                        if frame_channels != channel_count:
                            raise RuntimeError("native fast sampler frame header mismatch")
                        offset = 60
                    elif magic == 0x46534D50:  # legacy FSMP frame
                        magic, rate_value, sample_count, frame_channels = struct.unpack_from(
                            "<IdII", raw, 0
                        )
                        if frame_channels != channel_count:
                            raise RuntimeError("native fast sampler frame header mismatch")
                        offset = 20
                    else:
                        raise RuntimeError("native fast sampler frame header mismatch")
                    batch = []
                    for _sample in range(sample_count):
                        stamp, = struct.unpack_from("<d", raw, offset)
                        offset += 8
                        decoded = struct.unpack_from(f"<{channel_count}d", raw, offset)
                        offset += 8 * channel_count
                        batch.append((
                            stamp,
                            {channel_order[index]: decoded[index] for index in range(channel_count)},
                        ))
                    table_count, = struct.unpack_from("<I", raw, offset)
                    offset += 4
                    table_payload = []
                    for _table in range(table_count):
                        table_id, data_length = struct.unpack_from("<II", raw, offset)
                        offset += 8
                        table_payload.append((table_id, raw[offset:offset + data_length]))
                        offset += data_length
                    measured_rate = float(rate_value) if rate_value > 0 else None
                    self._record_native_integrity(
                        sample_count, sequence_start, sequence_produced,
                        sequence_dropped, sequence_overflow_frames, sequence_read_errors,
                    )
                else:
                    batch, measured_rate, table_payload = pickle.loads(raw)
                    with self._integrity_lock:
                        self.integrity_stats["python_received_count"] += len(batch)
                        self.integrity_stats["successful_sample_count"] = self.integrity_stats["python_received_count"]
                started = True
                if table_payload:
                    table_results = {}
                    for table_id, data in table_payload:
                        table_key = table_id
                        if isinstance(table_id, int):
                            table_key = table_keys_by_id.get(table_id)
                        if table_key is not None:
                            table_results[table_key] = data
                    if table_results:
                        self.table_signal.emit(table_results, set(table_results.keys()))
                if measured_rate is not None:
                    actual_hz = float(measured_rate)
                    target_hz = (1.0 / self._target_interval
                                 if self._target_interval > 0.0 else actual_hz)
                    self.rate_signal.emit(actual_hz)
                    self.pacing_signal.emit(
                        target_hz,
                        min(actual_hz, target_hz) if target_hz > 0 else actual_hz,
                    )
                    self.is_link_alive = True
                if batch:
                    self._emit_or_buffer(batch)
                publish_table()
            self._last_child_started = started
            if abort_reason == "paused":
                return "paused"
            if abort_reason == "layout":
                return "layout"
            if not self.running:
                return "stopped"
            if self.running and not started:
                try:
                    stderr_file.seek(0)
                    stderr_text = stderr_file.read(8192).decode(
                        "utf-8", errors="replace"
                    ).strip()
                except Exception:
                    stderr_text = ""
                return "failed"
            if self.running and (started or watchdog_tripped):
                reason = (
                    "高速采样子进程无响应，已停止采样"
                    if watchdog_tripped else
                    "高速采样子进程已退出，已停止采样"
                )
                if stderr_text:
                    reason += f"：{stderr_text.splitlines()[-1]}"
                self._report_warning(reason)
                self.is_link_alive = False
                self._report_link_lost(reason)
                return "lost"
            return "stopped"
        except Exception as exc:  # noqa: BLE001
            if not started:
                return "failed"
            self._report_warning(f"高速采样子进程异常：{exc}")
            return "lost"
        finally:
            self._sampler_connection = None
            self._sampler_process = None
            if table_path:
                for stale in (table_path, table_path + ".tmp"):
                    try:
                        os.remove(stale)
                    except OSError:
                        pass
            if control_in_path:
                for stale in (control_in_path, control_in_path + ".tmp"):
                    try:
                        os.remove(stale)
                    except OSError:
                        pass
            if control_out_path:
                for stale in (control_out_path, control_out_path + ".tmp"):
                    try:
                        os.remove(stale)
                    except OSError:
                        pass
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass
            if stderr_file is not None:
                try:
                    stderr_file.close()
                except Exception:
                    pass
            if process is not None:
                _ACTIVE_SAMPLER_PROCESSES.discard(process)
                try:
                    if process.stdin is not None:
                        process.stdin.close()
                except Exception:
                    pass
                if process.poll() is None:
                    try:
                        process.wait(timeout=1.5)
                    except Exception:
                        pass
                if process.poll() is None:
                    try:
                        process.kill()
                    except Exception:
                        pass
                try:
                    process.wait(timeout=0.5)
                except Exception:
                    pass
            if child_temp_dir:
                try:
                    shutil.rmtree(child_temp_dir, ignore_errors=True)
                except Exception:
                    pass

    def _run_jlink_fast_loop(self, link, parsed_channels):
        """Max-throughput native J-Link polling loop using direct ReadMem.

        No adaptive safety sleep: when the requested interval is shorter than
        the real read cost the loop runs at the hardware/software limit; when
        the requested interval is achievable it sleeps to the requested period.
        """
        reader = self._jlink_direct_readmem(link)
        if reader is None:
            return False
        specs = self._build_jlink_fast_blocks(parsed_channels)
        if not specs:
            return False
        wave_items = [
            (("w", channel["ch_idx"]), channel["addr"], channel["width"])
            for channel in parsed_channels
        ]
        local_batch = []
        wall_anchor = time.time()
        perf_anchor = time.perf_counter()
        last_flush_time = wall_anchor
        waiter = _DeadlineWaiter(spin_seconds=0.0015)
        rate_window_start = time.perf_counter()
        next_deadline = rate_window_start
        rate_rounds = 0
        next_table_due = time.perf_counter()
        next_table_check = time.perf_counter()
        table_requests = []
        table_interval = 0.2
        next_layout_check = time.perf_counter() + 0.1
        next_layout_due = time.perf_counter() + 0.4
        skipped_packets = 0
        try:
            while self.running:
                cycle_start = time.perf_counter()
                t_now = wall_anchor + (cycle_start - perf_anchor)
                now_mono = time.monotonic()
                # Refresh low-rate table request snapshot at <= 50 Hz.
                if cycle_start >= next_table_check:
                    next_table_check = cycle_start + 0.02
                    table_requests, table_interval, _table_version = self._snapshot_table_requests()
                # Waveform read: one or few contiguous ReadMem calls.
                try:
                    with self.jlink_lock:
                        for block_start, block_size, buffer, _decoders in specs:
                            result = reader(int(block_start), int(block_size), buffer)
                            if isinstance(result, int) and result != int(block_size):
                                raise RuntimeError(
                                    f"J-Link ReadMem 短读/失败：期望 {int(block_size)} 字节，返回 {result}"
                                )
                    packet = {}
                    for block_start, block_size, buffer, decoders in specs:
                        for (ch_idx, offset, width, unpacker, kind,
                             bit_size, bit_shift, signed) in decoders:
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
                    local_batch.append((t_now, packet))
                    self._consecutive_read_errors = 0
                    self.is_link_alive = True
                except Exception as exc:  # noqa: BLE001
                    self._consecutive_read_errors += 1
                    self._report_warning(f"采样读取失败，正在重试：{exc}")
                    if self._consecutive_read_errors >= 3:
                        self.is_link_alive = False
                        self._report_link_lost(exc)
                        break
                    waiter.wait_until(time.perf_counter() + 0.03,
                                      should_stop=lambda: not self.running)
                    continue
                # Low-rate table requests (5 Hz), capped so wave jitter stays small.
                if table_requests and cycle_start >= next_table_due:
                    selected_table, self._table_cursor = self._select_table_requests(
                        False, wave_items, table_requests
                    )
                    next_table_due = cycle_start + table_interval
                    if selected_table:
                        table_items = [
                            (("t", key), address, size)
                            for key, address, size in selected_table
                        ]
                        try:
                            with self.jlink_lock:
                                results = self._jlink_read_all(link, table_items)
                            self.table_signal.emit(
                                {key: results.get(("t", key)) for key, _a, _s in selected_table},
                                {key for key, _a, _s in selected_table},
                            )
                        except Exception as exc:  # noqa: BLE001
                            self._report_warning(f"采样表格读取失败，正在重试：{exc}")
                if cycle_start >= next_layout_check:
                    next_layout_check = cycle_start + 0.1
                    if self._peek_layout_requests():
                        next_layout_due = cycle_start
                if now_mono >= next_layout_due:
                    next_layout_due = now_mono + max(0.1, float(self._layout_interval))
                    try:
                        self._process_layout_requests(jlink_link=link)
                    except Exception:
                        pass
                # Flush packet batches (same flow-control contract as generic loop).
                if len(local_batch) >= 512 or (t_now - last_flush_time > 0.025):
                    if self.running and local_batch:
                        self._emit_or_buffer(local_batch)
                    local_batch, last_flush_time = [], t_now
                rate_rounds += 1
                mono_now = time.perf_counter()
                if mono_now - rate_window_start >= 0.5:
                    elapsed = mono_now - rate_window_start
                    if elapsed > 0:
                        actual_hz = rate_rounds / elapsed
                        self.rate_signal.emit(actual_hz)
                        target_hz = (1.0 / self._target_interval
                                     if self._target_interval > 0.0 else 0.0)
                        self.pacing_signal.emit(
                            target_hz,
                            min(actual_hz, target_hz) if target_hz > 0 else actual_hz,
                        )
                    rate_rounds = 0
                    rate_window_start = mono_now
                # Fixed grid pacing: keep long-term requested rate exact even
                # when an occasional scheduling hiccup delays one cycle.
                target_interval = self._target_interval
                if target_interval > 0.0:
                    next_deadline += target_interval
                    now = time.perf_counter()
                    if next_deadline > now:
                        waiter.wait_until(next_deadline, should_stop=lambda: not self.running)
                    elif now - next_deadline > target_interval:
                        # Requested rate exceeds probe throughput: run at max,
                        # do not accumulate catch-up debt.
                        next_deadline = now
        finally:
            waiter.close()
        return True

    def _hs_capture_configure(self, link, channels):
        """Validate firmware control block and configure ring capture channels."""
        if link is None or self.elf_db is None or not (1 <= len(channels) <= 4):
            return None
        address = int(getattr(self.elf_db, "symbols", {}).get(self.HS_CAPTURE_SYMBOL, 0) or 0)
        if not address:
            return None
        widths = []
        for channel in channels:
            info = None
            try:
                if self.elf_db is not None:
                    info = self.elf_db.resolve(channel.get("path", ""))[1]
            except Exception:
                info = None
            if info is not None and info.get("kind") not in ("scalar", "enum"):
                return None
            if info is not None and info.get("bit_size"):
                return None
            width = int(channel.get("width", 0) or 0)
            if width not in (1, 2, 4):
                return None
            channel_address = int(channel.get("addr", 0) or 0)
            if width == 4 and channel_address % 4 != 0:
                return None
            if width == 2 and channel_address % 2 != 0:
                return None
            widths.append(width)
        try:
            with self.jlink_lock:
                words = [int(word) & 0xFFFFFFFF for word in link.memory_read32(
                    address, self.HS_CAPTURE_HEADER_WORDS
                )]
        except Exception:
            return None
        if len(words) < self.HS_CAPTURE_HEADER_WORDS:
            return None
        magic = words[0]
        version = words[1] & 0xFFFF
        header_size = (words[1] >> 16) & 0xFFFF
        sample_rate = int(words[3]) or 0
        data_address = int(words[16]) or 0
        buffer_words = int(words[17]) or 0
        if (magic != self.HS_CAPTURE_MAGIC or version != 1 or header_size < 80
                or sample_rate <= 0 or data_address == 0 or buffer_words <= 0):
            return None
        channel_count = len(channels)
        usable_samples = buffer_words // channel_count
        if usable_samples < 16:
            return None
        # Cover at least 4 poll intervals; cap at what host can read in chunks.
        desired_capacity = max(64, min(4096, int(sample_rate // 4) or 64))
        capacity = min(usable_samples, desired_capacity)
        if capacity < 16:
            return None
        addresses = [int(channel["addr"]) for channel in channels]
        while len(addresses) < 4:
            addresses.append(0)
        while len(widths) < 4:
            widths.append(4)
        config_words = [
            int(capacity), 0, 0, int(channel_count),
            *[int(x) & 0xFFFFFFFF for x in addresses],
            *[int(x) & 0xFFFFFFFF for x in widths],
        ]
        try:
            with self.jlink_lock:
                link.memory_write32(address + 8, [0])
                link.memory_write32(address + 16, config_words)
                link.memory_write32(address + 8, [1])
        except Exception:
            try:
                with self.jlink_lock:
                    link.memory_write32(address + 8, [0])
            except Exception:
                pass
            return None
        return {
            "address": address,
            "data_address": data_address,
            "rate_hz": float(sample_rate),
            "capacity": int(capacity),
            "channel_count": int(channel_count),
            "channels": list(channels),
        }

    def _hs_capture_disable(self, link, header_address):
        if link is None or not header_address:
            return
        try:
            with self.jlink_lock:
                link.memory_write32(int(header_address) + 8, [0])
        except Exception:
            pass

    def _run_hs_capture(self, link, config_info):
        """High-rate deterministic capture from firmware RAM ring buffer."""
        header_address = int(config_info["address"])
        data_address = int(config_info["data_address"])
        rate_hz = max(1.0, float(config_info["rate_hz"]))
        capacity = int(config_info["capacity"])
        channel_count = int(config_info["channel_count"])
        channels = list(config_info["channels"])
        stride = 4 * channel_count
        anchor_wall = time.time()
        read_seq = 0
        dropped = 0
        target_hz = (1.0 / self._target_interval
                     if self._target_interval > 0.0 else rate_hz)
        self.rate_signal.emit(float(rate_hz))
        self.pacing_signal.emit(float(target_hz), float(rate_hz))
        local_batch = []
        last_flush_time = time.time()
        waiter = _DeadlineWaiter()
        next_poll = time.perf_counter() + 0.015
        next_table_due = time.perf_counter()
        next_rate_report = time.perf_counter() + 0.5
        next_layout_due = time.monotonic() + 0.4
        read_window = 4096  # bytes per ring chunk
        try:
            while self.running:
                cycle_start = time.perf_counter()
                t_now = time.time()
                # 5 Hz table reads (independent of ring sampling)
                table_requests, table_interval, _version = self._snapshot_table_requests()
                if table_requests and cycle_start >= next_table_due:
                    selected_table, self._table_cursor = self._select_table_requests(
                        False, [], table_requests
                    )
                    next_table_due = cycle_start + table_interval
                    if selected_table:
                        table_items = [
                            (("t", key), address, size)
                            for key, address, size in selected_table
                        ]
                        try:
                            with self.jlink_lock:
                                results = self._jlink_read_all(link, table_items)
                            attempted = [request for request in selected_table]
                            self.table_signal.emit(
                                {key: results.get(("t", key)) for key, _a, _s in attempted},
                                {key for key, _a, _s in attempted},
                            )
                        except Exception as exc:  # noqa: BLE001
                            self._report_warning(f"高速缓存模式表格读取失败：{exc}")
                status = None
                if cycle_start >= next_poll:
                    next_poll = cycle_start + 0.015
                    # Reset write_seq to 0 before enabling in configure; read stat.
                    with self.jlink_lock:
                        status = [int(word) & 0xFFFFFFFF for word in link.memory_read32(
                            header_address + 8, 5
                        )]
                    control, fw_rate, fw_capacity, write_seq, fw_dropped = status
                    if (control & 1) == 0:
                        raise RuntimeError("固件高速缓存已停止")
                    if fw_rate > 0:
                        rate_hz = float(fw_rate)
                    if fw_capacity > 0:
                        capacity = min(int(fw_capacity), capacity or int(fw_capacity))
                    write_seq &= 0xFFFFFFFF
                    available = (write_seq - read_seq) & 0xFFFFFFFF
                    if available > capacity:
                        skipped = available - capacity
                        read_seq = (read_seq + skipped) & 0xFFFFFFFF
                        dropped += int(skipped)
                        available = capacity
                    max_samples = max(1, min(512, read_window // stride, capacity))
                    remaining = min(available, max_samples)
                    seq_cursor = read_seq
                    consumed = 0
                    while remaining > 0:
                        slot = seq_cursor % capacity
                        fit = min(remaining, capacity - slot)
                        with self.jlink_lock:
                            words = [int(w) & 0xFFFFFFFF for w in link.memory_read32(
                                data_address + slot * stride, fit * channel_count
                            )]
                        if len(words) < fit * channel_count:
                            raise RuntimeError("高速缓存数据读取不完整")
                        raw = b"".join(word.to_bytes(4, "little") for word in words)
                        for sample_index in range(fit):
                            packet = {}
                            base = sample_index * stride
                            for ch_index, channel in enumerate(channels):
                                value_raw = int.from_bytes(
                                    raw[base + ch_index * 4:base + ch_index * 4 + 4],
                                    "little",
                                )
                                packet[int(channel["ch_idx"])] = decode_sample_value(
                                    value_raw, channel
                                )
                            sample_number = (seq_cursor + sample_index) & 0xFFFFFFFF
                            local_batch.append((
                                anchor_wall + sample_number / rate_hz,
                                packet,
                            ))
                        seq_cursor = (seq_cursor + fit) & 0xFFFFFFFF
                        remaining -= fit
                        consumed += fit
                    read_seq = (read_seq + consumed) & 0xFFFFFFFF
                # Optional runtime container layout scans
                if (self._peek_layout_requests()
                        and time.monotonic() >= next_layout_due):
                    next_layout_due = time.monotonic() + self._layout_interval
                    try:
                        self._process_layout_requests(jlink_link=link)
                    except Exception:
                        pass
                if len(local_batch) >= 512 or (t_now - last_flush_time > 0.025):
                    if self.running and local_batch:
                        self._emit_or_buffer(local_batch)
                    local_batch, last_flush_time = [], t_now
                mono_now = time.perf_counter()
                if mono_now >= next_rate_report:
                    next_rate_report = mono_now + 0.5
                    self.rate_signal.emit(float(rate_hz))
                    target_hz = (1.0 / self._target_interval
                                 if self._target_interval > 0.0 else rate_hz)
                    self.pacing_signal.emit(float(target_hz), float(rate_hz))
                    self.is_link_alive = True
                delay = cycle_start + 0.015 - time.perf_counter()
                if delay > 0:
                    waiter.wait_until(time.perf_counter() + delay,
                                      should_stop=lambda: not self.running)
        finally:
            waiter.close()

    def _jlink_read_all(self, link, items, deadline=None):
        blocks = self._jlink_blocks_for(items)
        self._cycle_deadline_hit = False
        self._cycle_skipped_keys = set()
        raw = {}
        for block_start, block_size, members in blocks:
            if deadline is not None and time.perf_counter() >= deadline:
                self._cycle_deadline_hit = True
                for channel in members:
                    index = int(channel["ch_idx"])
                    if 0 <= index < len(items):
                        self._cycle_skipped_keys.add(items[index][0])
                continue
            aligned_start = int(block_start) & ~3
            aligned_end = (int(block_start) + int(block_size) + 3) & ~3
            word_count = (aligned_end - aligned_start) // 4
            words = link.memory_read32(aligned_start, word_count)
            if not words or len(words) < word_count:
                raise RuntimeError("J-Link contiguous read returned too few words")
            block = b"".join(
                int(word & 0xFFFFFFFF).to_bytes(4, "little")
                for word in words[:word_count]
            )
            for channel in members:
                offset = int(channel["addr"]) - aligned_start
                width = int(channel["width"])
                raw[channel["ch_idx"]] = block[offset:offset + width]
        results = {}
        for index, (key, _address, size) in enumerate(items):
            data = raw.get(index)
            results[key] = data if data is not None and len(data) == size else None
        return results

    def run(self):
        openocd_mode = self.config.backend_mode == "OPENOCD"
        parsed_channels = []
        for ch_idx, (addr_hex, v_type, path) in self.channels.items():
            addr_int = int(addr_hex, 16)
            info = None
            if self.elf_db and not path.startswith(("0x", "0X")):
                try:
                    info = self.elf_db.resolve(path)[1]
                except Exception:
                    pass
            inferred_width, inferred_float, inferred_signed = infer_scalar_from_type_name(v_type)
            width = scalar_size(info) if info else inferred_width
            if width not in (1, 2, 4, 8):
                width = inferred_width
            encoding = int(info.get("encoding", 0) or 0) if info else 0
            parsed_channels.append({
                "ch_idx": ch_idx,
                "addr": addr_int,
                "width": width,
                "is_float": encoding == 0x04 if info else inferred_float,
                "is_signed": encoding in (0x05, 0x06) if info else inferred_signed,
                "byte_read": (width == 2 and addr_int % 2 != 0) or (width >= 4 and addr_int % 4 != 0),
                "bit_size": int(info.get("bit_size", 0) or 0) if info else 0,
                "bit_shift": int(info.get("bit_shift", 0) or 0) if info else 0,
            })
        self._readable_ranges = list(
            getattr(self.elf_db, "readable_ranges", None) or ()
        ) if self.elf_db is not None else []
        if (not openocd_mode and self.jlink is not None
                and bool(getattr(self.config, "hs_capture_enabled", False))
                and self.elf_db is not None
                and parsed_channels):
            hs_info = self._hs_capture_configure(self.jlink, parsed_channels)
            if hs_info is not None:
                try:
                    self._run_hs_capture(self.jlink, hs_info)
                finally:
                    self._hs_capture_disable(self.jlink, hs_info["address"])
                self.active_socket = None
                return
        if (not openocd_mode and self.jlink is not None and parsed_channels
                and self._jlink_direct_readmem(self.jlink) is not None):
            if (bool(getattr(self.config, "fast_sampler_process", True))
                    and self._jlink_can_spawn_sampler(self.jlink)):
                if self._run_jlink_subprocess_loop(self.jlink, parsed_channels):
                    self.active_socket = None
                    return
            handled = self._run_jlink_fast_loop(self.jlink, parsed_channels)
            if handled:
                self.active_socket = None
                return
        wave_items = [
            (("w", channel["ch_idx"]), channel["addr"], channel["width"])
            for channel in parsed_channels
        ]
        wave_active = bool(wave_items)
        fast_single = (
            wave_active and len(parsed_channels) == 1
            and self._target_interval > 0.0
            and (1.0 / self._target_interval) >= 2000.0
        )
        s = None
        if openocd_mode:
            try:
                s = self._openocd_connect()
            except Exception as exc:
                self.is_link_alive = False
                self._report_link_lost(exc)
                return
        elif self.jlink is None:
            self.is_link_alive = False
            self._report_link_lost("J-Link 调试连接已断开")
            return

        local_batch = []
        last_flush_time = time.time()
        waiter = _DeadlineWaiter()
        rate_window_start = time.perf_counter()
        rate_rounds = 0
        next_table_due = time.perf_counter()
        try:
            while self.running:
                cycle_start = time.perf_counter()
                t_now = time.time()
                table_requests, table_interval, _table_version = self._snapshot_table_requests()
                selected_table = []
                table_due = False
                if table_requests and time.perf_counter() + 1e-6 >= next_table_due:
                    selected_table, self._table_cursor = self._select_table_requests(
                        openocd_mode, wave_items, table_requests
                    )
                    # Anchor to cycle_start: setting it after the read would put
                    # next_table_due a few ms past the next loop wake-up and skip
                    # every other table refresh (halving the target Hz).
                    next_table_due = cycle_start + table_interval
                    table_due = bool(selected_table)
                items = list(wave_items)
                if table_due:
                    items.extend((("t", key), address, size)
                                 for key, address, size in selected_table)
                if items:
                    deadline = cycle_start + self._cycle_deadline_seconds()
                    self._cycle_skipped_keys = set()
                    self._cycle_deadline_hit = False
                    try:
                        if openocd_mode:
                            if s is None or not self.is_link_alive:
                                s = self._openocd_connect()
                            results = self._openocd_read_all(
                                s, items, self._readable_ranges, deadline=deadline
                            )
                        else:
                            link = self.jlink
                            if link is None:
                                raise RuntimeError("J-Link 调试连接已断开")
                            with self.jlink_lock:
                                results = self._jlink_read_all(link, items, deadline=deadline)
                            self.is_link_alive = True
                    except Exception as exc:
                        self._consecutive_read_errors += 1
                        self._consecutive_successes = 0
                        self._report_warning(f"采样读取失败，正在重试：{exc}")
                        if openocd_mode:
                            self._openocd_close(s)
                            s = None
                        if self._consecutive_read_errors >= 3:
                            self.is_link_alive = False
                            self._report_link_lost(exc)
                            break
                        if table_due:
                            self.table_signal.emit(
                                {key: None for key, _address, _size in selected_table},
                                {key for key, _address, _size in selected_table},
                            )
                        delay = min(0.2, 0.03 * self._consecutive_read_errors)
                        waiter.wait_until(time.perf_counter() + delay,
                                          should_stop=lambda: not self.running)
                        continue
                    skipped_keys = self._cycle_skipped_keys
                    attempted_table = [
                        request for request in selected_table
                        if ("t", request[0]) not in skipped_keys
                    ]
                    any_valid = any(value is not None for value in results.values())
                    if not any_valid:
                        if not self._cycle_deadline_hit:
                            self._consecutive_read_errors += 1
                            self._consecutive_successes = 0
                            self._report_warning("采样读取返回无效数据，正在重试")
                            if table_due:
                                self.table_signal.emit(
                                    {key: None for key, _address, _size in selected_table},
                                    {key for key, _address, _size in selected_table},
                                )
                            if self._consecutive_read_errors >= 3:
                                self._report_link_lost("采样读取连续失败")
                                break
                            waiter.wait_until(time.perf_counter() + 0.05,
                                              should_stop=lambda: not self.running)
                            continue
                    else:
                        if self._consecutive_read_errors:
                            self._consecutive_read_errors = 0
                            self._last_warning_text = ""
                            self.warning_signal.emit("")
                        if openocd_mode:
                            self.is_link_alive = True
                            if (not self._openocd_scatter
                                    and not self._openocd_scatter_rechecked):
                                self._openocd_scatter_rechecked = True
                                try:
                                    self._probe_openocd_scatter(s)
                                except Exception:
                                    pass
                        packet = {}
                        for channel in parsed_channels:
                            data = results.get(("w", channel["ch_idx"]))
                            if data is not None:
                                raw = int.from_bytes(data, "little")
                                packet[channel["ch_idx"]] = decode_sample_value(raw, channel)
                        if packet:
                            local_batch.append((t_now, packet))
                        if table_due:
                            self.table_signal.emit(
                                {
                                    key: results.get(("t", key))
                                    for key, _address, _size in attempted_table
                                },
                                {key for key, _address, _size in attempted_table},
                            )
                if (self._layout_requests and time.monotonic() >= self._layout_next_run):
                    try:
                        pending_layouts = self._peek_layout_requests()
                    except Exception:
                        pending_layouts = []
                    if pending_layouts:
                        try:
                            if openocd_mode:
                                if s is None or not self.is_link_alive:
                                    s = self._openocd_connect()
                                self._process_layout_requests(openocd_sock=s)
                            else:
                                self._process_layout_requests(jlink_link=self.jlink)
                        except Exception:
                            pass

                if len(local_batch) >= 512 or (t_now - last_flush_time > 0.025):
                    if self.running and local_batch:
                        self._emit_or_buffer(local_batch)
                    local_batch, last_flush_time = [], t_now

                if wave_active:
                    rate_rounds += 1
                    mono_now = time.perf_counter()
                    if mono_now - rate_window_start >= 0.5:
                        elapsed = mono_now - rate_window_start
                        if elapsed > 0:
                            self.rate_signal.emit(rate_rounds / elapsed)
                            target_hz = (1.0 / self._target_interval
                                         if self._target_interval > 0.0 else 0.0)
                            if fast_single:
                                effective_hz = rate_rounds / elapsed if elapsed > 0 else 0.0
                            else:
                                effective_period = max(self._target_interval,
                                                       self._effective_interval)
                                effective_hz = (1.0 / effective_period
                                                if effective_period > 0.0 else 0.0)
                            self.pacing_signal.emit(target_hz, effective_hz)
                        rate_rounds = 0
                        rate_window_start = mono_now
                mono_now = time.perf_counter()
                if wave_active:
                    if fast_single:
                        period = 0.0
                    else:
                        self._record_cycle(mono_now - cycle_start, mono_now)
                        period = max(self._target_interval, self._effective_interval)
                else:
                    period = table_interval if table_requests else 0.05
                if period > 0.0:
                    elapsed_cycle = time.perf_counter() - cycle_start
                    delay = period - elapsed_cycle
                    if delay > 0.0:
                        waiter.wait_until(time.perf_counter() + delay,
                                          should_stop=lambda: not self.running)
        finally:
            waiter.close()
            if openocd_mode:
                self._openocd_close(s)
            else:
                self.active_socket = None

    def terminate_sampler_child(self):
        process = getattr(self, "_sampler_process", None)
        if process is not None and process.poll() is None:
            try:
                process.kill()
            except Exception:
                pass
        connection = getattr(self, "_sampler_connection", None)
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass

    def request_stop(self):
        self.running = False
        with self._batch_lock:
            if self._pending_batch:
                dropped = len(self._pending_batch)
                self.integrity_stats["pending_overflow_dropped"] += dropped
                self.integrity_stats["dropped_sample_count"] += dropped
                self._pending_batch = []
        sock = self.active_socket
        if sock:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass
            self.active_socket = None

    def stop(self, wait_ms=250):
        self.request_stop()
        wait_ms = max(0, int(wait_ms))
        if getattr(self, "record_path", "") and wait_ms < 2000:
            wait_ms = 2000
        stopped = self.wait(wait_ms)
        if not stopped:
            # Last resort after the graceful window: force termination.
            self.terminate_sampler_child()
            stopped = self.wait(300)
        return stopped
