"""ELF metadata, persisted configuration, and backend utilities."""

from __future__ import annotations

import os
import hashlib
import ipaddress
import json
import math
import re
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import string
from collections import deque
from pathlib import Path
from typing import Any, Dict

import numpy as np

try:
    import winreg
except ImportError:
    winreg = None

try:
    from elftools.dwarf.descriptions import describe_form_class
    from elftools.dwarf.dwarf_expr import DWARFExprParser
    from elftools.elf.elffile import ELFFile
except ImportError as exc:
    ELFFile = None
    DWARFExprParser = None
    describe_form_class = None
    ELFTOOLS_IMPORT_ERROR = exc
else:
    ELFTOOLS_IMPORT_ERROR = None

MAX_ARRAY_ELEMENTS = 4096
MAX_TYPE_DEPTH = 24
ELF_MAX_FILE_BYTES = 512 * 1024 * 1024
ELF_MAX_SYMBOLS = 200000
ELF_MAX_CUS = 4096
ELF_MAX_DIES = 1500000
ELF_MAX_DWARF_VARIABLES = 100000
ELF_MAX_LINE_ENTRIES = 200000
ELF_PARSE_BUDGET_SECONDS = 30.0
TCL_TERMINATOR = b"\x1a"
PORTABLE_MARKER = "portable-mode.flag"


class FifoLock:
    """Fair FIFO lock shared by OpenOCD sampling rounds, reads and writes.

    A waiting write or single read gets the probe before the next sampling
    round, while sampling rounds only try to acquire non-blockingly and yield
    when another consumer is waiting.
    """

    def __init__(self):
        self._condition = threading.Condition()
        self._locked = False
        self._waiters = deque()

    def acquire(self, timeout=None, should_stop=None):
        ticket = object()
        deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
        with self._condition:
            self._waiters.append(ticket)
            try:
                while self._locked or self._waiters[0] is not ticket:
                    if should_stop is not None and should_stop():
                        return False
                    if deadline is not None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            return False
                        self._condition.wait(min(remaining, 0.05) if should_stop is not None else remaining)
                    elif should_stop is not None:
                        self._condition.wait(0.05)
                    else:
                        self._condition.wait()
                self._locked = True
                self._waiters.popleft()
                return True
            finally:
                if ticket in self._waiters:
                    try:
                        self._waiters.remove(ticket)
                    except ValueError:
                        pass
                    self._condition.notify_all()

    def has_waiters(self):
        with self._condition:
            return bool(self._waiters)

    def release(self):
        with self._condition:
            self._locked = False
            self._condition.notify_all()


class SampleBuffer:
    """List-compatible sampling history backed by a growing NumPy array.

    Waveform rendering can slice it as a NumPy view instead of converting a
    large Python list every frame, while sampling/export code can still use
    ``append``, ``len``, indexing and slicing exactly like a list.
    """

    __slots__ = ("_data", "_length")

    def __init__(self, values=None, capacity=1024):
        if values is None:
            self._data = np.empty(max(0, int(capacity)), dtype=np.float64)
            self._length = 0
            return
        array = np.array(values, dtype=np.float64, copy=True)
        self._length = int(array.size)
        if array.size >= int(capacity):
            self._data = array
        else:
            buffer = np.empty(int(capacity), dtype=np.float64)
            buffer[:array.size] = array
            self._data = buffer

    def __len__(self):
        return self._length

    def __bool__(self):
        return self._length > 0

    def append(self, value):
        length = self._length
        data = self._data
        if length >= data.size:
            grown = np.empty(max(data.size * 2, 1024), dtype=np.float64)
            grown[:length] = data[:length]
            data = self._data = grown
        data[length] = float(value)
        self._length = length + 1

    def __getitem__(self, index):
        if isinstance(index, slice):
            start, stop, step = index.indices(self._length)
            return SampleBuffer(self._data[start:stop:step])
        position = int(index)
        if position < 0:
            position += self._length
        if position < 0 or position >= self._length:
            raise IndexError(index)
        return float(self._data[position])

    def __iter__(self):
        return iter(self._data[:self._length].tolist())

    def __array__(self, dtype=None, copy=None):
        view = self._data[:self._length]
        if dtype is not None and view.dtype != np.dtype(dtype):
            view = view.astype(dtype)
        if copy:
            view = view.copy()
        return view

    def view_slice(self, start=0, stop=None):
        begin = max(0, int(start))
        end = self._length if stop is None else min(max(0, int(stop)), self._length)
        if begin >= end:
            return self._data[:0]
        return self._data[begin:end]

    def searchsorted(self, value):
        if self._length <= 0:
            return 0
        return int(np.searchsorted(self._data[:self._length], value, side="left"))


def sample_envelope(x_values, y_values, max_points=4096):
    """Peak-preserving first/min/max/last envelope on an absolute time grid.

    Shared by the layered-history worker so disk history is reduced off the
    GUI thread; returns ``(x_array, y_array)`` or ``None`` when empty.
    """
    xs = np.asarray(x_values, dtype=np.float64)
    ys = np.asarray(y_values, dtype=np.float64)
    count = min(xs.size, ys.size)
    if count == 0:
        return None
    xs, ys = xs[:count], ys[:count]
    finite = np.isfinite(xs) & np.isfinite(ys)
    if not finite.all():
        xs, ys = xs[finite], ys[finite]
        count = xs.size
        if count == 0:
            return None
    column_count = max(1, int(max_points) // 4)
    span = float(xs[-1] - xs[0])
    raw_bin = span / column_count if span > 0 else 1.0
    bin_width = 2.0 ** math.ceil(math.log2(raw_bin)) if raw_bin > 0 else 1.0
    while True:
        bin_index = np.floor(xs / bin_width).astype(np.int64)
        starts = np.flatnonzero(
            np.concatenate(([True], bin_index[1:] != bin_index[:-1]))
        )
        if starts.size <= column_count:
            break
        bin_width *= 2.0
    ends = np.empty_like(starts)
    ends[:-1] = starts[1:] - 1
    ends[-1] = count - 1
    lengths = ends - starts + 1
    minimum = np.minimum.reduceat(ys, starts)
    maximum = np.maximum.reduceat(ys, starts)
    positions = np.arange(count, dtype=np.int64)
    min_index = np.minimum.reduceat(
        np.where(ys == np.repeat(minimum, lengths), positions, count), starts
    )
    max_index = np.minimum.reduceat(
        np.where(ys == np.repeat(maximum, lengths), positions, count), starts
    )
    candidates = np.vstack((starts, min_index, max_index, ends)).T
    candidates.sort(axis=1)
    keep = np.ones(candidates.shape, dtype=bool)
    keep[:, 1:] = candidates[:, 1:] != candidates[:, :-1]
    indices = candidates[keep]
    return xs[indices], ys[indices]


def application_data_dir():
    """Return a writable data directory without cluttering the EXE directory."""
    override = os.environ.get("MCU_STUDIO_DATA_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()

    launch_dir = Path(sys.argv[0]).resolve().parent
    if getattr(sys, "frozen", False):
        if (launch_dir / PORTABLE_MARKER).is_file():
            return launch_dir / "data"
        # A single-file release should keep using an explicitly supplied
        # database beside the EXE. Only new installs fall back to AppData.
        if (launch_dir / "live_watch_history.db").is_file():
            return launch_dir
        local_app_data = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        if local_app_data:
            return Path(local_app_data) / "McuStudio"
        return Path.home() / "AppData" / "Local" / "McuStudio"
    return launch_dir


def receive_tcl_response(sock, chunk_size=4096, max_bytes=1024 * 1024):
    """Read one complete OpenOCD TCL response, including fragmented packets."""
    chunks = bytearray()
    while TCL_TERMINATOR not in chunks:
        block = sock.recv(chunk_size)
        if not block:
            raise ConnectionError("OpenOCD TCL connection closed")
        chunks.extend(block)
        if len(chunks) > max_bytes:
            raise RuntimeError("OpenOCD TCL response exceeded the 1 MiB safety limit")
    return bytes(chunks).split(TCL_TERMINATOR, 1)[0].decode("utf-8", errors="replace").strip()


def openocd_scripts_dir(executable):
    executable_dir = os.path.dirname(os.path.abspath(executable))
    candidates = (
        os.path.abspath(os.path.join(executable_dir, "../share/openocd/scripts")),
        os.path.abspath(os.path.join(executable_dir, "scripts")),
    )
    return next((path for path in candidates if os.path.isdir(path)), candidates[0])


def discover_openocd_configs(executable, subfolder):
    """Return cfg paths relative to OpenOCD's interface/target directory."""
    root = Path(openocd_scripts_dir(executable)) / subfolder
    if not root.is_dir():
        return []
    return sorted(
        (path.relative_to(root).as_posix() for path in root.rglob("*.cfg") if path.is_file()),
        key=str.casefold,
    )


def default_openocd_executable():
    """Locate the repository/release OpenOCD without depending on the CWD."""
    launch_dir = Path(sys.argv[0]).resolve().parent
    project_dir = Path(__file__).resolve().parent.parent
    candidates = (
        launch_dir / "runtime" / "OpenOCD" / "bin" / "openocd.exe",
        launch_dir / "OpenOCD" / "bin" / "openocd.exe",
        launch_dir.parent / "runtime" / "OpenOCD" / "bin" / "openocd.exe",
        project_dir / "runtime" / "OpenOCD" / "bin" / "openocd.exe",
    )
    match = next((path for path in candidates if path.is_file()), candidates[0])
    return os.path.normpath(str(match))


def _unique_existing_paths(candidates, validator):
    """Return normalized valid paths in priority order without duplicates."""
    results = []
    seen = set()
    for candidate in candidates:
        if not candidate:
            continue
        path = os.path.normpath(os.path.abspath(os.path.expandvars(os.path.expanduser(str(candidate)))))
        key = os.path.normcase(path)
        if key in seen:
            continue
        seen.add(key)
        try:
            validator(path)
        except (OSError, ValueError):
            continue
        results.append(path)
    return results


def discover_jlink_directories(preferred="", current=""):
    """Find usable SEGGER installations, keeping saved/user paths first."""
    candidates = [preferred, current]
    if winreg is not None:
        registry_keys = (
            r"SOFTWARE\SEGGER\J-Link",
            r"SOFTWARE\WOW6432Node\SEGGER\J-Link",
        )
        for key_name in registry_keys:
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_name) as key:
                    for value_name in ("InstallPath", "Path", "InstallDir"):
                        try:
                            candidates.append(winreg.QueryValueEx(key, value_name)[0])
                        except OSError:
                            pass
            except OSError:
                pass
    commander = shutil.which("JLink.exe")
    if commander:
        candidates.append(os.path.dirname(commander))
    # Probe SEGGER locations on every local fixed drive, not only the system
    # drive referenced by ProgramFiles: J-Link is often installed on D:.
    segger_program_dirs = [
        Path(base) for base in filter(
            None, (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)"))
        )
    ]
    for drive_root in fixed_drive_roots():
        drive = Path(drive_root)
        segger_program_dirs.extend((drive / "Program Files", drive / "Program Files (x86)"))
        candidates.append(drive / "SEGGER" / "JLink")
        if (drive / "SEGGER").is_dir():
            candidates.extend(sorted((drive / "SEGGER").glob("JLink*"), reverse=True))
    for base in segger_program_dirs:
        segger = base / "SEGGER"
        candidates.append(segger / "JLink")
        if segger.is_dir():
            candidates.extend(sorted(segger.glob("JLink*"), reverse=True))

    def validate(directory):
        jlink_dll_path(directory)

    return _unique_existing_paths(candidates, validate)


def discover_openocd_executables(preferred="", current=""):
    """Find OpenOCD executables, preferring the persisted project choice."""
    candidates = [preferred, current, default_openocd_executable(), shutil.which("openocd.exe")]
    program_files = [os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")]
    for base in filter(None, program_files):
        root = Path(base)
        candidates.extend((
            root / "OpenOCD" / "bin" / "openocd.exe",
            root / "xPacks" / "OpenOCD" / "bin" / "openocd.exe",
        ))
        stm_plugins = root / "STMicroelectronics" / "STM32Cube" / "STM32CubeIDE" / "plugins"
        if stm_plugins.is_dir():
            candidates.extend(stm_plugins.glob("com.st.stm32cube.ide.mcu.externaltools.openocd.win32_*/tools/bin/openocd.exe"))
    user_profile = Path(os.environ.get("USERPROFILE", ""))
    xpack_root = user_profile / ".local" / "xPacks" / "@xpack-dev-tools" / "openocd"
    if xpack_root.is_dir():
        candidates.extend(sorted(xpack_root.glob("*/.content/bin/openocd.exe"), reverse=True))
    chocolatey = os.environ.get("ChocolateyInstall")
    if chocolatey:
        candidates.append(Path(chocolatey) / "bin" / "openocd.exe")

    def validate(executable):
        if os.path.basename(executable).casefold() != "openocd.exe" or not os.path.isfile(executable):
            raise FileNotFoundError(executable)

    return _unique_existing_paths(candidates, validate)


def fixed_drive_roots():
    """Return local fixed-drive roots without touching network volumes."""
    if sys.platform != "win32":
        return [os.path.abspath(os.sep)]
    try:
        import ctypes
        drive_type = ctypes.windll.kernel32.GetDriveTypeW
        return [
            f"{letter}:\\" for letter in string.ascii_uppercase
            if os.path.isdir(f"{letter}:\\") and drive_type(f"{letter}:\\") == 3
        ]
    except (AttributeError, OSError):
        return [f"{letter}:\\" for letter in string.ascii_uppercase if os.path.isdir(f"{letter}:\\")]


def scan_debugger_installations(stop_requested=None, progress=None):
    """Search every local fixed disk for OpenOCD and J-Link from a background thread.

    A shallow pass over all drives runs first (Program Files, SEGGER folders at
    the drive root and similar layouts), then a full walk.  This matters when a
    probe tool lives on D: and the dialog closes long before a full C: walk ends.
    """
    stop_requested = stop_requested or (lambda: False)
    openocd_paths = []
    jlink_paths = []
    openocd_seen = set()
    jlink_seen = set()
    skipped_names = {
        "$recycle.bin", "system volume information", "windows", "winsxs",
        "node_modules", ".git", "__pycache__", ".cache", "temp", "tmp",
        "appdata",
    }
    visited = 0
    last_report = 0
    shallow_depth = 3

    def report(force=False, drive=""):
        nonlocal last_report
        if not progress:
            return
        if force or visited - last_report >= 2500:
            last_report = visited
            progress(list(jlink_paths), list(openocd_paths), visited, drive)

    def inspect(root, filenames):
        lower_files = {name.casefold(): name for name in filenames}
        openocd_name = lower_files.get("openocd.exe")
        if openocd_name:
            candidate = os.path.normpath(os.path.join(root, openocd_name))
            key = os.path.normcase(candidate)
            if key not in openocd_seen:
                openocd_seen.add(key)
                openocd_paths.append(candidate)
        if "jlink_x64.dll" in lower_files or "jlinkarm.dll" in lower_files:
            candidate = os.path.normpath(root)
            key = os.path.normcase(candidate)
            if key not in jlink_seen:
                try:
                    jlink_dll_path(candidate)
                except (OSError, ValueError):
                    pass
                else:
                    jlink_seen.add(key)
                    jlink_paths.append(candidate)
        return bool(openocd_name)

    drives = fixed_drive_roots()
    # Pass 1: shallow search on every drive (root + three directory levels).
    for drive in drives:
        base = drive.rstrip("\\/")
        for root, directories, filenames in os.walk(drive, topdown=True, followlinks=False):
            if stop_requested():
                return jlink_paths, openocd_paths
            relative = "" if root == drive else os.path.relpath(root, base)
            depth = 0 if relative in ("", ".") else relative.count(os.sep) + 1
            if depth >= shallow_depth:
                directories[:] = []
            else:
                directories[:] = [
                    name for name in directories
                    if name.casefold() not in skipped_names and not name.startswith("$Windows.~")
                ]
            visited += 1
            if inspect(root, filenames) or visited - last_report >= 2500:
                report(force=True, drive=drive)
        report(force=True, drive=drive)
    # Pass 2: full walk (skipped directories stayed untouched, e.g. AppData).
    for drive in drives:
        for root, directories, filenames in os.walk(drive, topdown=True, followlinks=False):
            if stop_requested():
                return jlink_paths, openocd_paths
            directories[:] = [
                name for name in directories
                if name.casefold() not in skipped_names and not name.startswith("$Windows.~")
            ]
            visited += 1
            if inspect(root, filenames) or visited - last_report >= 2500:
                report(force=True, drive=drive)
    if progress:
        progress(list(jlink_paths), list(openocd_paths), visited, "")
    return jlink_paths, openocd_paths


def resolve_openocd_config(executable, value, subfolder):
    value = str(value or "").strip()
    if not value:
        raise ValueError(f"OpenOCD {subfolder} cfg 不能为空")
    if os.path.isabs(value):
        path = os.path.abspath(os.path.expanduser(value))
    else:
        relative = value.replace("\\", "/")
        prefix = f"{subfolder}/"
        if relative.casefold().startswith(prefix.casefold()):
            path = os.path.join(openocd_scripts_dir(executable), *relative.split("/"))
        else:
            path = os.path.join(openocd_scripts_dir(executable), subfolder, *relative.split("/"))
    if not os.path.isfile(path):
        raise FileNotFoundError(f"找不到 OpenOCD {subfolder} cfg：{path}")
    return os.path.normpath(path)


def validate_openocd_config(config):
    executable_value = str(config.openocd_exe or "").strip()
    if not executable_value:
        raise FileNotFoundError("OpenOCD 路径未设置")
    executable = os.path.abspath(os.path.expanduser(executable_value))
    if not os.path.isfile(executable):
        raise FileNotFoundError(f"找不到 OpenOCD：{executable or '(未设置)'}")
    if os.path.basename(executable).casefold() != "openocd.exe":
        raise ValueError(f"OpenOCD 路径必须指向 openocd.exe：{executable}")
    try:
        host = str(ipaddress.ip_address(str(config.openocd_host).strip()))
    except ValueError as exc:
        raise ValueError(f"无效的 OpenOCD 监听地址：{config.openocd_host}") from exc
    if not ipaddress.ip_address(host).is_loopback:
        raise ValueError("OpenOCD TCL 仅允许绑定本机回环地址")
    port = int(config.tcl_port)
    if not 1 <= port <= 65535:
        raise ValueError(f"无效的 OpenOCD TCL 端口：{port}")
    return {
        "executable": executable,
        "scripts": openocd_scripts_dir(executable),
        "interface": resolve_openocd_config(executable, config.interface, "interface"),
        "target": resolve_openocd_config(executable, config.target, "target"),
        "host": host,
        "port": port,
    }


def jlink_connect_speed_khz(config):
    """Return the configured native J-Link interface speed in kHz."""
    try:
        speed = int(getattr(config, "adapter_speed_khz", 0) or 0)
    except (TypeError, ValueError):
        speed = 0
    return speed if speed > 0 else 4000


FLASH_SPEED_KHZ = {
    "stlink": 24000,
    "jlink": 15000,
    "cmsis-dap": 10000,
}


def flash_boost_speed_khz(config):
    """Pick the temporary flash boost clock like EmberProbe does."""
    try:
        configured = int(getattr(config, "adapter_speed_khz", 0) or 0)
    except (TypeError, ValueError):
        configured = 0
    if configured > 0:
        return configured
    interface_name = os.path.basename(str(getattr(config, "interface", "") or "")).casefold()
    if "stlink" in interface_name:
        return FLASH_SPEED_KHZ["stlink"]
    if "jlink" in interface_name:
        return FLASH_SPEED_KHZ["jlink"]
    if "cmsis-dap" in interface_name or "daplink" in interface_name:
        return FLASH_SPEED_KHZ["cmsis-dap"]
    return 0


def jlink_flash_boost_khz(config):
    """Flash boost target for the native J-Link Commander path."""
    try:
        configured = int(getattr(config, "adapter_speed_khz", 0) or 0)
    except (TypeError, ValueError):
        configured = 0
    return configured if configured > 0 else FLASH_SPEED_KHZ["jlink"]


FLASH_BOOST_PROC = (
    r"proc _mcu_flash_boost {khz} { "
    r"if {$khz <= 0 || [catch { set t [target current]; "
    r"expr {[$t cget -type] in {cortex_m hla_target} && "
    r"[transport select] in {swd hla_swd dapdirect_swd}} } ok] || !$ok} { return 0 }; "
    r"if {![regexp {(\d+)\s*kHz} [adapter speed] -> base] || $base >= $khz} { return 0 }; "
    r"if {[catch {read_memory 0xE000ED00 32 1} expected]} { return 0 }; "
    r"if {[catch {adapter speed $khz}] || [catch {read_memory 0xE000ED00 32 1} actual] "
    r"|| $actual ne $expected} { catch {adapter speed $base}; return 0 }; "
    r"if {![regexp {(\d+)\s*kHz} [adapter speed] -> now] || $now <= $base} { return 0 }; "
    r"echo MCU_FLASH_SPEED=$now; return $base }; "
)
FLASH_SLOW_PROC = (
    r"proc _mcu_flash_slow {} { echo MCU_FLASH_STAGE=speed_fallback; "
    r"adapter speed $::_mcu_flash_base; set ::_mcu_flash_base 0; "
    r"set ::_mcu_flash_khz 0; reset init }; "
)


def build_openocd_flash_program_command(elf_path, speed_khz, program_args="verify reset exit"):
    """Build the OpenOCD Tcl wrapper that boosts flash clock and falls back."""
    khz = max(0, int(speed_khz or 0))
    if khz <= 0:
        return f'program "{elf_path}" {program_args}'
    return (
        FLASH_BOOST_PROC
        + FLASH_SLOW_PROC
        + r"proc _mcu_flash_program {file} { "
        + f"set ::_mcu_flash_khz {khz}; set ::_mcu_flash_base 0; "
        + r'local proc reset {args} { if {[llength $args] == 0} { set args [list run] }; echo MCU_FLASH_STAGE=reset_[lindex $args 0]; upcall reset {*}$args }; '
        + r'local proc flash {args} { if {[llength $args] != 3 || [lindex $args 0] ne "write_image" '
        + r'|| [lindex $args 1] ne "erase"} { return [upcall flash {*}$args] }; '
        + r"set ::_mcu_flash_base [_mcu_flash_boost $::_mcu_flash_khz]; "
        + r"if {!$::_mcu_flash_base} { echo MCU_FLASH_STAGE=program; return [upcall flash {*}$args] }; "
        + r"echo MCU_FLASH_STAGE=program_boost; if {![catch {upcall flash {*}$args}]} { return }; "
        + r"_mcu_flash_slow; echo MCU_FLASH_STAGE=program; upcall flash {*}$args }; "
        + r"local proc verify_image {args} { if {!$::_mcu_flash_base} { return [upcall verify_image {*}$args] }; "
        + r"echo MCU_FLASH_STAGE=verify_boost; if {![catch {upcall verify_image {*}$args}]} { return }; "
        + r"_mcu_flash_slow; echo MCU_FLASH_STAGE=program; upcall flash write_image erase {*}$args; "
        + r"echo MCU_FLASH_STAGE=verify; upcall verify_image {*}$args }; "
        + r"echo MCU_FLASH_STAGE=init; program $file "
        + program_args
        + r' }; _mcu_flash_program "'
        + str(elf_path)
        + '"'
    )


def file_sha256(path, chunk_size=1024 * 1024):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        while True:
            chunk = stream.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def elf_firmware_fingerprint(path):
    """Identify an ELF/AXF file by path, size, mtime and content hash."""
    if not path:
        return None
    absolute = os.path.abspath(path)
    try:
        stat = os.stat(absolute)
        digest = file_sha256(absolute)
    except (OSError, TypeError, ValueError):
        return None
    return {
        "path": absolute,
        "size": int(stat.st_size),
        "mtime_ns": int(stat.st_mtime_ns),
        "sha256": digest,
    }


def elf_flash_segments(path, max_bytes=64 * 1024 * 1024):
    """Return ``(address, bytes)`` pairs for ELF loadable file content."""
    if ELFFile is None:
        raise RuntimeError("缺少 pyelftools，无法校验 ELF 内容")
    segments = []
    total = 0
    with open(path, "rb") as stream:
        elf = ELFFile(stream)
        for segment in elf.iter_segments():
            if segment.header.p_type != "PT_LOAD":
                continue
            data = segment.data()
            if not data:
                continue
            address = int(segment.header.p_paddr) or int(segment.header.p_vaddr)
            total += len(data)
            if total > max_bytes:
                raise ValueError("ELF 可加载内容过大，跳过擦除前校验")
            segments.append((address, bytes(data)))
    return segments


def parse_target_voltage(text):
    """Extract a target reference voltage (volts) from probe log text."""
    match = re.search(
        r"(?:target\s+voltage|vtarget|vtref)\s*[:=]?\s*=?\s*(\d+(?:\.\d+)?)\s*(v|mv)?",
        str(text or ""),
        re.IGNORECASE,
    )
    if not match:
        return None
    try:
        value = float(match.group(1))
    except (TypeError, ValueError):
        return None
    if (match.group(2) or "").lower() == "mv" or value > 100.0:
        value /= 1000.0
    return value if math.isfinite(value) else None


CORTEX_M_PARTS = {
    0xC20: "Cortex-M0",
    0xC60: "Cortex-M0+",
    0xC21: "Cortex-M1",
    0xC23: "Cortex-M3",
    0xC24: "Cortex-M4",
    0xC27: "Cortex-M7",
    0xD20: "Cortex-M23",
    0xD21: "Cortex-M33",
    0xD22: "Cortex-M55",
    0xD23: "Cortex-M85",
    0xD24: "Cortex-M52",
    0xD31: "Cortex-M35P",
}
CPUID_IMPLEMENTERS = {
    0x41: "ARM",
    0x44: "DEC",
    0x4A: "Fujitsu",
    0x51: "Qualcomm",
    0x56: "Marvell",
    0x69: "Intel",
    0xC0: "NXP",
    0x20: "ST",
}


def decode_cpuid(word):
    """Decode the Cortex-M CPUID register (SCB->CPUID, 0xE000ED00)."""
    try:
        value = int(word) & 0xFFFFFFFF
    except (TypeError, ValueError):
        return None
    implementer = (value >> 24) & 0xFF
    variant = (value >> 20) & 0xF
    partno = (value >> 4) & 0xFFF
    revision = value & 0xF
    return {
        "raw": f"0x{value:08X}",
        "core": CORTEX_M_PARTS.get(partno, ""),
        "partno": f"0x{partno:X}",
        "implementer": CPUID_IMPLEMENTERS.get(implementer, f"0x{implementer:02X}"),
        "revision": f"r{variant}p{revision}",
    }


def format_probe_chip(cpuid):
    if not cpuid:
        return ""
    core = cpuid.get("core") or f"part {cpuid.get('partno', '')}".strip()
    implementer = cpuid.get("implementer", "")
    revision = cpuid.get("revision", "")
    parts = [part for part in (implementer, core, revision) if part]
    return " ".join(parts)


def connect_openocd_tcl(config, timeout=0.5):
    """Connect to the configured TCL service and verify that it is OpenOCD."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    sock.settimeout(timeout)
    try:
        sock.connect((config.openocd_host, int(config.tcl_port)))
        sock.sendall(b"version\x1a")
        response = receive_tcl_response(sock)
        if "Open On-Chip Debugger" not in response:
            raise ConnectionError("TCL 端口响应不是 OpenOCD")
        return sock
    except Exception:
        sock.close()
        raise


def _openocd_log_tail(config, limit=4000):
    handle = getattr(config, "openocd_log_handle", None)
    if handle:
        try:
            handle.flush()
        except OSError:
            pass
    path = getattr(config, "openocd_log_path", "")
    if not path or not os.path.isfile(path):
        return ""
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")[-limit:]
    except OSError:
        return ""


def _close_openocd_log(config, remove=True):
    handle = getattr(config, "openocd_log_handle", None)
    if handle:
        try:
            handle.close()
        except OSError:
            pass
    config.openocd_log_handle = None
    path = getattr(config, "openocd_log_path", "")
    if remove and path:
        try:
            os.remove(path)
        except OSError:
            pass
        config.openocd_log_path = ""


def launch_openocd(config, startup_timeout=5.0):
    """Start, identify, and retain only the configured OpenOCD instance."""
    details = validate_openocd_config(config)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind((details["host"], details["port"]))
        except OSError as exc:
            raise RuntimeError(
                f"OpenOCD TCL 端口 {details['host']}:{details['port']} 已被占用；"
                "为避免误连其他调试进程，已取消启动。"
            ) from exc

    startupinfo = subprocess.STARTUPINFO() if os.name == "nt" else None
    creationflags = 0
    if config.show_log_window:
        creationflags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
    elif startupinfo is not None:
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    popen_kwargs = {}
    if not config.show_log_window:
        descriptor, log_path = tempfile.mkstemp(prefix="mcu_studio_openocd_", suffix=".log")
        log_handle = os.fdopen(descriptor, "w+", encoding="utf-8", errors="replace")
        config.openocd_log_path = log_path
        config.openocd_log_handle = log_handle
        popen_kwargs.update(stdout=log_handle, stderr=subprocess.STDOUT)
    try:
        config.openocd_process = subprocess.Popen(
            [details["executable"]] + config.get_openocd_args(),
            cwd=os.path.dirname(details["executable"]),
            startupinfo=startupinfo,
            creationflags=creationflags,
            **popen_kwargs,
        )
        deadline = time.monotonic() + max(0.5, float(startup_timeout))
        last_error = ""
        while time.monotonic() < deadline:
            return_code = config.openocd_process.poll()
            if return_code is not None:
                log = _openocd_log_tail(config)
                raise RuntimeError(
                    f"OpenOCD 启动失败，退出码 {return_code}。\n{log or '没有可用日志。'}"
                )
            try:
                test_socket = connect_openocd_tcl(config, timeout=0.3)
                test_socket.close()
                return config.openocd_process
            except (OSError, RuntimeError, ConnectionError) as exc:
                last_error = str(exc)
                time.sleep(0.1)
        log = _openocd_log_tail(config)
        raise RuntimeError(
            f"OpenOCD 在 {startup_timeout:.1f} 秒内未就绪：{last_error}\n"
            f"{log or '没有可用日志。'}"
        )
    except Exception:
        stop_managed_openocd(config)
        raise


def stop_managed_openocd(config):
    process = getattr(config, "openocd_process", None)
    try:
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2.0)
    finally:
        config.openocd_process = None
        _close_openocd_log(config)


def jlink_dll_path(jlink_dir):
    """Return the DLL matching this Python process; never fall back across bitness."""
    directory_value = str(jlink_dir or "").strip()
    if not directory_value:
        raise FileNotFoundError("J-Link 目录未设置")
    directory = os.path.abspath(os.path.expanduser(directory_value))
    if not os.path.isdir(directory):
        raise FileNotFoundError(f"找不到 J-Link 目录：{directory or '(未设置)'}")
    dll_name = "JLink_x64.dll" if struct.calcsize("P") == 8 else "JLinkARM.dll"
    path = os.path.join(directory, dll_name)
    if not os.path.isfile(path):
        raise FileNotFoundError(
            f"当前 Python 为 {struct.calcsize('P') * 8} 位，需要同位数 J-Link DLL：{path}"
        )
    return path


def infer_scalar_from_type_name(v_type):
    """Fallback width/float/sign when DWARF type info is unavailable.

    Handles 64-bit types (double / long long / int64) correctly instead of
    reading them as 4 bytes, and treats "unsigned" spellings as unsigned.
    """
    normalized = str(v_type or "").replace("_t", "").strip().lower()
    width = 4
    if (
        "double" in normalized or "float64" in normalized
        or "long long" in normalized or "longlong" in normalized
        or "int64" in normalized or "uint64" in normalized
    ):
        width = 8
    elif "int16" in normalized or "short" in normalized or "half" in normalized:
        width = 2
    elif "int8" in normalized or "char" in normalized or "bool" in normalized:
        width = 1
    is_float = "float" in normalized or "double" in normalized
    is_signed = (
        "int" in normalized
        and "uint" not in normalized
        and "unsigned" not in normalized
    )
    return width, is_float, is_signed


def decode_sample_value(raw_value, channel):
    bit_size = int(channel.get("bit_size", 0) or 0)
    if bit_size:
        shift = int(channel.get("bit_shift", 0) or 0)
        value = (int(raw_value) >> shift) & ((1 << bit_size) - 1)
        if channel.get("is_signed") and value & (1 << (bit_size - 1)):
            value -= 1 << bit_size
        return float(value)
    width = channel["width"]
    if channel["is_float"]:
        if width == 8:
            return struct.unpack("<d", int(raw_value).to_bytes(8, "little"))[0]
        return struct.unpack("<f", struct.pack("<I", int(raw_value) & 0xFFFFFFFF))[0]
    bits = width * 8
    value = int(raw_value) & ((1 << bits) - 1)
    if channel["is_signed"] and value & (1 << (bits - 1)):
        value -= 1 << bits
    return float(value)


def decode_openocd_memory_response(response, channels, block_start=None, word_count=None):
    """Decode OpenOCD mdw/mdh/mdb output with the same scalar rules as J-Link."""
    if "ERROR" in response.upper():
        raise RuntimeError("OpenOCD memory read failed")
    lines = [line.strip() for line in response.splitlines() if ":" in line]
    packet = {}
    if block_start is not None:
        words = []
        for line in lines:
            words.extend(int(token, 16) for token in line.split(":", 1)[1].strip().split())
        expected = int(word_count or 0)
        if len(words) < expected:
            raise RuntimeError("OpenOCD block read returned too few words")
        for channel in channels:
            offset = channel["addr"] - block_start
            index, byte_offset = divmod(offset, 4)
            raw_value = (words[index] >> (byte_offset * 8)) & ((1 << (channel["width"] * 8)) - 1)
            packet[channel["ch_idx"]] = decode_sample_value(raw_value, channel)
        return packet

    if len(lines) != len(channels):
        raise RuntimeError("OpenOCD returned an unexpected number of memory rows")
    for line, channel in zip(lines, channels):
        tokens = line.split(":", 1)[1].strip().split()
        if channel.get("byte_read") or channel["width"] > 4:
            if len(tokens) < channel["width"]:
                raise RuntimeError("OpenOCD byte read returned too few bytes")
            raw_value = int.from_bytes(
                bytes(int(token, 16) & 0xFF for token in tokens[:channel["width"]]), "little"
            )
        else:
            if not tokens:
                raise RuntimeError("OpenOCD memory read returned no value")
            raw_value = int(tokens[0], 16)
        packet[channel["ch_idx"]] = decode_sample_value(raw_value, channel)
    return packet


def build_openocd_bulk_read_command(requests):
    """Merge one low-speed refresh round into a single TCL command.

    ``requests`` holds ``(key, address, size)`` tuples.  Naturally aligned
    scalars use OpenOCD's width-specific mdw/mdh commands; everything else
    keeps the original byte-wise mdb output.
    """
    commands = []
    plan = []
    for key, address, size in requests:
        address = int(address)
        size = int(size)
        if size <= 0:
            raise ValueError("invalid memory read size")
        if size == 4 and address % 4 == 0:
            commands.append(f"mdw {hex(address)}")
            plan.append((key, "mdw", size, 1))
        elif size == 2 and address % 2 == 0:
            commands.append(f"mdh {hex(address)}")
            plan.append((key, "mdh", size, 1))
        elif size == 8 and address % 4 == 0:
            commands.append(f"mdw {hex(address)}")
            commands.append(f"mdw {hex(address + 4)}")
            plan.append((key, "mdw2", size, 2))
        elif size == 1:
            commands.append(f"mdb {hex(address)}")
            plan.append((key, "mdb", size, 1))
        else:
            commands.append(f"mdb {hex(address)} {size}")
            plan.append((key, "mdb", size, size))
    if not commands:
        return b"\x1a", plan
    return (" ; ".join(commands) + "\x1a").encode("utf-8"), plan


def decode_openocd_bulk_read_response(response, plan):
    """Decode merged low-speed mdw/mdh/mdb output back into raw bytes."""
    if "ERROR" in response.upper():
        raise RuntimeError("OpenOCD memory read failed")
    tokens = []
    for line in response.splitlines():
        if ":" not in line:
            continue
        for token in line.split(":", 1)[1].split():
            try:
                tokens.append(int(token, 16))
            except ValueError as exc:
                raise RuntimeError("OpenOCD memory read returned invalid data") from exc
    results = {}
    cursor = 0
    for key, kind, size, count in plan:
        if cursor + count > len(tokens):
            raise RuntimeError("OpenOCD byte read returned too few bytes")
        chunk = tokens[cursor:cursor + count]
        cursor += count
        if kind == "mdw":
            data = (int(chunk[0]) & 0xFFFFFFFF).to_bytes(4, "little")
        elif kind == "mdh":
            data = (int(chunk[0]) & 0xFFFF).to_bytes(2, "little")
        elif kind == "mdw2":
            data = (
                (int(chunk[0]) & 0xFFFFFFFF).to_bytes(4, "little")
                + (int(chunk[1]) & 0xFFFFFFFF).to_bytes(4, "little")
            )
        else:
            data = bytes(int(token) & 0xFF for token in chunk)
        results[key] = data[:int(size)]
    return results


def build_openocd_write_command(address, data):
    """Build one width-aware OpenOCD write command string (single TCL RTT)."""
    address = int(address)
    data = bytes(data)
    size = len(data)
    if size == 4 and address % 4 == 0:
        value = int.from_bytes(data, "little")
        return f"mww {hex(address)} 0x{value:08x}\x1a".encode("utf-8")
    if size == 2 and address % 2 == 0:
        value = int.from_bytes(data, "little")
        return f"mwh {hex(address)} 0x{value:04x}\x1a".encode("utf-8")
    if size == 8 and address % 4 == 0:
        low = int.from_bytes(data[:4], "little")
        high = int.from_bytes(data[4:], "little")
        return (
            f"mww {hex(address)} 0x{low:08x} ; "
            f"mww {hex(address + 4)} 0x{high:08x}\x1a"
        ).encode("utf-8")
    commands = [
        f"mwb {hex(address + offset)} {value}"
        for offset, value in enumerate(data)
    ]
    return (" ; ".join(commands) + "\x1a").encode("utf-8")


def type_label(type_info: Dict[str, Any]) -> str:
    return str(type_info.get("name") or type_info.get("kind", "<unknown>"))


def scalar_size(type_info: Dict[str, Any]) -> int:
    if type_info.get("kind") not in ("scalar", "enum", "pointer"):
        return 0
    return int(type_info.get("size", 0) or 0)


class ElfDatabase:
    """Direct ELF symbol/DWARF reader. No source-project scan is required."""

    def __init__(self):
        self.path = ""
        self.symbols = {}
        self.types = {}
        self._type_cache = {}
        self._expr_parser = None
        self.allocated_ranges = []
        self.readable_ranges = []
        self.writable_ranges = []
        self.pointer_size = 4
        self.rtti_types = {}
        self.diagnostics = []
        self.functions = []
        self.line_entries = []

    @staticmethod
    def _text(value, default=""):
        return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else (str(value) if value is not None else default)

    def _diag(self, code, message, severity="warning"):
        if len(self.diagnostics) >= 100:
            return
        entry = {"code": str(code), "severity": str(severity), "message": str(message)}
        if entry not in self.diagnostics:
            self.diagnostics.append(entry)

    def lookup_function(self, address):
        """Return the nearest function symbol covering address, if known."""
        address = int(address) & ~1
        best = None
        for function in self.functions:
            start = int(function.get("address", 0) or 0)
            size = int(function.get("size", 0) or 0)
            if start <= address and (size <= 0 or address < start + size):
                if best is None or start >= int(best.get("address", 0) or 0):
                    best = function
        return best

    def address_to_line(self, address):
        """Map an instruction address to the nearest recorded (source, line)."""
        address = int(address)
        import bisect
        entries = self.line_entries
        if not entries:
            return None
        addresses = [entry[0] for entry in entries]
        index = bisect.bisect_right(addresses, address) - 1
        if index < 0:
            return None
        line_address, source_file, line_number = entries[index]
        return {"source_file": source_file, "line": int(line_number), "address": int(line_address)}

    def _member_offset(self, attr):
        if attr is None: return 0
        try:
            form_class = describe_form_class(attr.form)
        except Exception:
            form_class = None
        if form_class == "constant" or isinstance(attr.value, int):
            try: return int(attr.value)
            except (TypeError, ValueError): return 0
        if form_class in ("exprloc", "block") and self._expr_parser:
            try:
                ops = self._expr_parser.parse_expr(attr.value)
                if len(ops) == 1 and ops[0].op_name == "DW_OP_plus_uconst": return int(ops[0].args[0])
            except Exception: pass
        return 0

    @staticmethod
    def _find_nested_member(entries, wanted, base=0):
        for entry in entries or ():
            entry_type = entry.get("type")
            entry_offset = base + int(entry.get("offset", 0) or 0)
            if entry.get("name") == wanted:
                return entry_offset, entry_type
            if (isinstance(entry_type, dict)
                    and entry_type.get("kind") in ("struct", "union")):
                found = ElfDatabase._find_nested_member(
                    entry_type.get("members", ()), wanted, entry_offset
                )
                if found is not None:
                    return found
        return None

    @classmethod
    def _type_align(cls, info):
        if not isinstance(info, dict):
            return 1
        explicit = int(info.get("align", 0) or 0)
        if explicit > 0:
            return explicit
        kind = info.get("kind")
        if kind in ("scalar", "enum", "pointer"):
            size = int(info.get("storage_size") or info.get("size") or 1)
            return min(max(1, size), 8)
        if kind == "stl_ptr":
            return int(info.get("pointer_size", 4) or 4)
        if kind in ("stl_string", "stl_vector", "stl_list", "stl_tree", "stl_unordered", "stl_deque"):
            return int(info.get("pointer_size", 4) or 4)
        if kind in ("struct", "union"):
            aligns = [
                cls._type_align(member.get("type"))
                for member in info.get("members", ())
            ]
            return max(aligns) if aligns else 1
        if kind == "array":
            return cls._type_align(info.get("element"))
        if kind == "stl_tuple":
            aligns = [cls._type_align(item) for item in info.get("elements", ())]
            return max(aligns) if aligns else 1
        return 1

    @staticmethod
    def _align_up(value, alignment):
        alignment = max(1, int(alignment or 1))
        return (int(value) + alignment - 1) // alignment * alignment

    @staticmethod
    def _find_allocator_value_type(template_params):
        for param in reversed(list(template_params or ())):
            if not isinstance(param, dict):
                continue
            nested = param.get("template_params") or ()
            if nested and isinstance(nested[0], dict):
                first = nested[0]
                if first.get("kind") in ("struct", "union") and first.get("members"):
                    return first
        return None

    @staticmethod
    def _find_template_class(template_params, name_part):
        stack = list(template_params or ())
        seen = set()
        while stack:
            current = stack.pop()
            if not isinstance(current, dict) or id(current) in seen:
                continue
            seen.add(id(current))
            if name_part in str(current.get("name", "")):
                return current
            stack.extend(current.get("template_params") or ())
        return None

    def _bitfield_member(self, child, member_type, byte_offset):
        """Attach bitfield extraction metadata to a copied member type."""
        attrs = child.attributes
        if "DW_AT_bit_size" not in attrs:
            return byte_offset, member_type
        bit_size = int(attrs["DW_AT_bit_size"].value)
        if bit_size <= 0:
            return byte_offset, member_type
        storage_bits = max(1, int(member_type.get("size", 4) or 4) * 8)
        if "DW_AT_data_bit_offset" in attrs:
            data_bit = int(attrs["DW_AT_data_bit_offset"].value)
            byte_offset = data_bit // 8
            bit_shift = data_bit % 8
        elif "DW_AT_bit_offset" in attrs:
            raw_offset = int(attrs["DW_AT_bit_offset"].value)
            bit_shift = max(0, storage_bits - raw_offset - bit_size)
        else:
            bit_shift = 0
        underlying_size = int(member_type.get("size", 0) or 0)
        cover_size = max(1, (bit_shift + bit_size + 7) // 8)
        if underlying_size:
            cover_size = min(cover_size, underlying_size)
        field_type = dict(member_type)
        field_type["size"] = cover_size
        field_type["bit_size"] = bit_size
        field_type["bit_shift"] = bit_shift
        field_type["storage_size"] = underlying_size
        return byte_offset, field_type

    def _parse_type(self, die):
        if die is None: return {"kind": "unknown", "name": "<unknown>", "size": 0}
        if die.offset in self._type_cache: return self._type_cache[die.offset]
        info = {"kind": "unknown", "name": "<unknown>", "size": 0}
        self._type_cache[die.offset] = info
        attrs = die.attributes
        name_attr = attrs.get("DW_AT_name")
        name = self._text(name_attr.value) if name_attr else ""
        size = int(attrs["DW_AT_byte_size"].value) if "DW_AT_byte_size" in attrs else 0
        explicit_align = 0
        if "DW_AT_alignment" in attrs:
            try:
                explicit_align = int(attrs["DW_AT_alignment"].value)
            except (TypeError, ValueError):
                explicit_align = 0

        def referenced():
            return self._parse_type(die.get_DIE_from_attribute("DW_AT_type")) if "DW_AT_type" in attrs else {"kind": "unknown", "name": "<unknown>", "size": 0}

        if die.tag == "DW_TAG_base_type":
            parsed = {"kind": "scalar", "name": name or "<scalar>", "size": size,
                      "encoding": int(attrs["DW_AT_encoding"].value) if "DW_AT_encoding" in attrs else 0}
        elif die.tag == "DW_TAG_enumeration_type":
            values = {}
            for child in die.iter_children():
                if child.tag == "DW_TAG_enumerator":
                    n, v = child.attributes.get("DW_AT_name"), child.attributes.get("DW_AT_const_value")
                    if n is not None and v is not None: values[int(v.value)] = self._text(n.value)
            parsed = {"kind": "enum", "name": name or "<enum>", "size": size or 4, "values": values}
        elif die.tag == "DW_TAG_pointer_type":
            target = referenced()
            parsed = {"kind": "pointer", "name": f"{type_label(target)} *", "size": size or 4, "target": target}
        elif die.tag in ("DW_TAG_reference_type", "DW_TAG_rvalue_reference_type"):
            target = referenced()
            parsed = {"kind": "pointer", "name": f"{type_label(target)} &", "size": size or 4,
                      "target": target, "is_reference": True}
        elif die.tag == "DW_TAG_array_type":
            parsed = referenced()
            dimensions = []
            for child in die.iter_children():
                if child.tag != "DW_TAG_subrange_type": continue
                if "DW_AT_count" in child.attributes: dimensions.append(int(child.attributes["DW_AT_count"].value))
                elif "DW_AT_upper_bound" in child.attributes: dimensions.append(int(child.attributes["DW_AT_upper_bound"].value) + 1)
            for count in reversed(dimensions or [0]):
                parsed = {"kind": "array", "name": f"{type_label(parsed)}[{count or '?'}]",
                          "size": int(parsed.get("size", 0)) * count, "count": count, "element": parsed}
        elif die.tag in ("DW_TAG_structure_type", "DW_TAG_class_type", "DW_TAG_union_type"):
            kind = "union" if die.tag == "DW_TAG_union_type" else "struct"
            direct_members = []
            base_members = []
            template_params = []
            base_template_params = []
            base_types = []
            polymorphic = False
            vptr_offset = None
            for child in die.iter_children():
                if (child.tag in ("DW_TAG_template_type_param", "DW_TAG_template_type_parameter")
                        and "DW_AT_type" in child.attributes):
                    template_params.append(
                        self._parse_type(child.get_DIE_from_attribute("DW_AT_type"))
                    )
                    continue
                if child.tag in ("DW_TAG_GNU_template_parameter_pack",
                                 "DW_TAG_template_parameter_pack"):
                    for pack_child in child.iter_children():
                        if (pack_child.tag in ("DW_TAG_template_type_param",
                                               "DW_TAG_template_type_parameter")
                                and "DW_AT_type" in pack_child.attributes):
                            template_params.append(
                                self._parse_type(
                                    pack_child.get_DIE_from_attribute("DW_AT_type")
                                )
                            )
                    continue
                if child.tag == "DW_TAG_subprogram":
                    virtuality = child.attributes.get("DW_AT_virtuality")
                    if virtuality is not None:
                        try:
                            if int(virtuality.value) != 0:
                                polymorphic = True
                        except (TypeError, ValueError):
                            pass
                    continue
                if child.tag == "DW_TAG_inheritance" and "DW_AT_type" in child.attributes:
                    base_type = self._parse_type(child.get_DIE_from_attribute("DW_AT_type"))
                    base_types.append((base_type, 0 if kind == "union" else self._member_offset(
                        child.attributes.get("DW_AT_data_member_location"))))
                    if not base_template_params and base_type.get("template_params"):
                        base_template_params = list(base_type.get("template_params") or ())
                    base_offset = 0 if kind == "union" else self._member_offset(
                        child.attributes.get("DW_AT_data_member_location")
                    )
                    base_stem = re.sub(
                        r"\W+", "_", str(type_label(base_type) or "base")
                    ).strip("_") or "base"
                    for base_member in base_type.get("members", ()):
                        inherited = dict(base_member)
                        inherited["offset"] = base_offset + int(base_member.get("offset", 0) or 0)
                        inherited["inherited"] = True
                        inherited["base_name"] = base_stem
                        base_members.append(inherited)
                    continue
                if child.tag != "DW_TAG_member" or "DW_AT_type" not in child.attributes:
                    continue
                n = child.attributes.get("DW_AT_name")
                member_name = self._text(n.value, "<anonymous>") if n else "<anonymous>"
                member_type = self._parse_type(child.get_DIE_from_attribute("DW_AT_type"))
                offset = 0 if kind == "union" else self._member_offset(
                    child.attributes.get("DW_AT_data_member_location")
                )
                if member_name.startswith("_vptr"):
                    polymorphic = True
                    if vptr_offset is None:
                        vptr_offset = int(offset)
                    continue
                offset, field_type = self._bitfield_member(child, member_type, offset)
                direct_members.append({
                    "name": member_name,
                    "offset": offset,
                    "type": field_type,
                })
            promoted_members = []
            for member in direct_members:
                member_type = member.get("type")
                if (member.get("name") == "<anonymous>"
                        and isinstance(member_type, dict)
                        and member_type.get("kind") in ("struct", "union")
                        and member_type.get("members")):
                    for anonymous_child in member_type.get("members", ()):
                        promoted = dict(anonymous_child)
                        promoted["offset"] = int(member.get("offset", 0) or 0) + int(
                            anonymous_child.get("offset", 0) or 0
                        )
                        promoted["promoted_anonymous"] = True
                        promoted_members.append(promoted)
                else:
                    promoted_members.append(member)
            direct_members = promoted_members
            seen_names = {m["name"] for m in direct_members if m["name"] != "<anonymous>"}
            members = list(direct_members)
            for inherited in base_members:
                inherited_name = inherited["name"]
                if inherited_name in seen_names:
                    base_stem = re.sub(r"\W+", "_", str(inherited.get("base_name") or "base")).strip("_") or "base"
                    candidate = f"{base_stem}__{inherited_name}"
                    suffix = 2
                    while candidate in seen_names:
                        candidate = f"{base_stem}__{inherited_name}_{suffix}"
                        suffix += 1
                    inherited = dict(inherited)
                    inherited["name"] = candidate
                    inherited_name = candidate
                seen_names.add(inherited_name)
                members.append(inherited)
            parsed = {"kind": kind, "name": name or f"<anonymous {kind}>", "size": size, "members": members}
            if not template_params and base_template_params:
                template_params = base_template_params
            if template_params:
                parsed["template_params"] = template_params
            for base_type, base_offset in base_types:
                if isinstance(base_type, dict) and base_type.get("polymorphic"):
                    polymorphic = True
                    if vptr_offset is None:
                        vptr_offset = int(base_offset) + int(base_type.get("vptr_offset", 0) or 0)
                    break
            if polymorphic:
                parsed["polymorphic"] = True
                parsed["vptr_offset"] = int(vptr_offset or 0)
            short_name = re.sub(
                r"^(?:std::(?:__1::|__cxx11::|__debug::)?)", "", name
            )
            if kind == "struct" and (
                short_name.startswith("array<") and short_name.endswith(">")
            ):
                elems = next((m for m in members if m["name"] == "_M_elems"), None)
                elem_type = elems.get("type") if elems else None
                if isinstance(elem_type, dict) and elem_type.get("kind") == "array":
                    parsed = dict(elem_type)
                    parsed["name"] = name
                    parsed["size"] = size or int(elem_type.get("size", 0) or 0)
                    parsed["stl_array"] = True
            if kind == "struct" and short_name.startswith("vector<"):
                element_type = template_params[0] if template_params else None
                start_field = self._find_nested_member(members, "_M_start")
                finish_field = self._find_nested_member(members, "_M_finish")
                is_bool_vector = bool(
                    (isinstance(element_type, dict)
                     and element_type.get("name") == "bool")
                    or "vector<bool" in name
                )
                if is_bool_vector:
                    bool_info = None
                    if (start_field and finish_field
                            and isinstance(start_field[1], dict)
                            and isinstance(finish_field[1], dict)):
                        s_wrap = [{"name": "it", "offset": 0, "type": start_field[1]}]
                        f_wrap = [{"name": "it", "offset": 0, "type": finish_field[1]}]
                        s_ptr = self._find_nested_member(s_wrap, "_M_p")
                        s_off = self._find_nested_member(s_wrap, "_M_offset")
                        f_ptr = self._find_nested_member(f_wrap, "_M_p")
                        f_off = self._find_nested_member(f_wrap, "_M_offset")
                        if s_ptr and s_off and f_ptr and f_off and isinstance(s_ptr[1], dict):
                            bool_info = {
                                "kind": "stl_vector_bool",
                                "name": name,
                                "size": size,
                                "start_offset": start_field[0],
                                "iter_p_offset": s_ptr[0],
                                "iter_offset_offset": s_off[0],
                                "finish_p_offset": finish_field[0] + f_ptr[0],
                                "finish_offset_offset": finish_field[0] + f_off[0],
                                "pointer_size": int(s_ptr[1].get("size", 4) or 4),
                                "offset_size": int((s_off[1] or {}).get("size", 4) or 4),
                            }
                    parsed = bool_info or {
                        "kind": "stl_unsupported", "name": name, "size": size,
                        "reason": "std::vector<bool> 布局无法识别",
                    }
                elif (isinstance(element_type, dict) and start_field and finish_field
                      and isinstance(start_field[1], dict)
                      and isinstance(finish_field[1], dict)
                      and start_field[1].get("kind") == "pointer"
                      and finish_field[1].get("kind") == "pointer"):
                    pointer_size = int(start_field[1].get("size", 0) or 0)
                    if pointer_size > 0:
                        parsed = {
                            "kind": "stl_vector",
                            "name": name,
                            "size": size,
                            "element": element_type,
                            "start_offset": start_field[0],
                            "finish_offset": finish_field[0],
                            "pointer_size": pointer_size,
                        }
                if (not isinstance(parsed, dict) or parsed.get("kind") in ("struct", "unknown")) and isinstance(element_type, dict):
                    # libc++ uses __begin_/__end_ (often via inherited __vector_base).
                    begin_field = self._find_nested_member(members, "__begin_")
                    end_field = self._find_nested_member(members, "__end_")
                    if (begin_field and end_field
                            and isinstance(begin_field[1], dict)
                            and isinstance(end_field[1], dict)
                            and begin_field[1].get("kind") == "pointer"
                            and end_field[1].get("kind") == "pointer"):
                        parsed = {
                            "kind": "stl_vector",
                            "name": name,
                            "size": size,
                            "element": element_type,
                            "start_offset": begin_field[0],
                            "finish_offset": end_field[0],
                            "pointer_size": int(begin_field[1].get("size", 4) or 4),
                            "libcxx": True,
                        }
            if kind == "struct" and (
                short_name == "string" or short_name.startswith("basic_string<")
            ):
                ptr_field = self._find_nested_member(members, "_M_p")
                length_field = self._find_nested_member(members, "_M_string_length")
                buffer_field = self._find_nested_member(members, "_M_local_buf")
                if ptr_field and length_field:
                    parsed = {
                        "kind": "stl_string",
                        "name": name,
                        "size": size,
                        "ptr_offset": ptr_field[0],
                        "pointer_size": int((ptr_field[1] or {}).get("size", 4) or 4),
                        "length_offset": length_field[0],
                        "length_size": int((length_field[1] or {}).get("size", 4) or 4),
                        "buffer_offset": buffer_field[0] if buffer_field else None,
                        "char_size": 1,
                    }
            if kind == "struct" and short_name.startswith("list<"):
                element_type = template_params[0] if template_params else None
                node_field = self._find_nested_member(members, "_M_node")
                if isinstance(element_type, dict) and node_field and isinstance(node_field[1], dict):
                    node_type = node_field[1]
                    wrapper = [{"name": "node", "offset": 0, "type": node_type}]
                    next_field = self._find_nested_member(wrapper, "_M_next")
                    prev_field = self._find_nested_member(wrapper, "_M_prev")
                    size_field = self._find_nested_member(wrapper, "_M_size")
                    if next_field and prev_field:
                        pointer_size = int((next_field[1] or {}).get("size", 4) or 4)
                        align = self._type_align(element_type)
                        value_offset = self._align_up(
                            max(pointer_size, int(prev_field[0]) + pointer_size), align
                        )
                        parsed = {
                            "kind": "stl_list",
                            "name": name,
                            "size": size,
                            "element": element_type,
                            "sentinel_offset": node_field[0],
                            "next_offset": next_field[0],
                            "prev_offset": prev_field[0],
                            "value_offset": value_offset,
                            "pointer_size": pointer_size,
                            "size_field_offset": (
                                node_field[0] + size_field[0] if size_field else None
                            ),
                            "size_field_size": (
                                int((size_field[1] or {}).get("size", 4) or 4)
                                if size_field else 4
                            ),
                        }
            if kind == "struct" and (
                short_name.startswith(("map<", "multimap<", "set<", "multiset<"))
            ):
                header_field = self._find_nested_member(members, "_M_header")
                node_count_field = self._find_nested_member(members, "_M_node_count")
                if header_field and isinstance(header_field[1], dict):
                    wrapper = [{"name": "header", "offset": 0, "type": header_field[1]}]
                    parent_field = self._find_nested_member(wrapper, "_M_parent")
                    left_field = self._find_nested_member(wrapper, "_M_left")
                    right_field = self._find_nested_member(wrapper, "_M_right")
                    if parent_field and left_field and right_field:
                        pointer_size = int((parent_field[1] or {}).get("size", 4) or 4)
                        is_map = short_name.startswith(("map<", "multimap<"))
                        value_type = (
                            self._find_allocator_value_type(template_params)
                            if is_map else None
                        )
                        if value_type is None and is_map and len(template_params) >= 2:
                            key_type, mapped_type = template_params[0], template_params[1]
                            offset = self._align_up(
                                int(key_type.get("size", 4) or 4),
                                self._type_align(mapped_type),
                            )
                            value_type = {
                                "kind": "struct",
                                "name": f"pair<{type_label(key_type)}, {type_label(mapped_type)}>",
                                "size": offset + int(mapped_type.get("size", 0) or 0),
                                "members": [
                                    {"name": "first", "offset": 0, "type": key_type},
                                    {"name": "second", "offset": offset, "type": mapped_type},
                                ],
                            }
                        if value_type is None and not is_map and template_params:
                            value_type = template_params[0]
                        if isinstance(value_type, dict):
                            value_align = self._type_align(value_type)
                            parsed = {
                                "kind": "stl_tree",
                                "name": name,
                                "size": size,
                                "header_offset": header_field[0],
                                "parent_offset": parent_field[0],
                                "left_offset": left_field[0],
                                "right_offset": right_field[0],
                                "node_count_offset": node_count_field[0] if node_count_field else None,
                                "node_value_offset": self._align_up(
                                    4 + 3 * pointer_size, value_align
                                ),
                                "value_type": value_type,
                                "pointer_size": pointer_size,
                            }
            if kind == "struct" and (
                short_name.startswith((
                    "unordered_map<", "unordered_multimap<",
                    "unordered_set<", "unordered_multiset<",
                ))
            ):
                buckets_field = self._find_nested_member(members, "_M_buckets")
                bucket_count_field = self._find_nested_member(members, "_M_bucket_count")
                before_field = self._find_nested_member(members, "_M_before_begin")
                count_field = self._find_nested_member(members, "_M_element_count")
                if buckets_field and bucket_count_field and before_field and count_field:
                    pointer_size = int((buckets_field[1] or {}).get("size", 4) or 4)
                    before_type = before_field[1]
                    nxt_field = None
                    if isinstance(before_type, dict):
                        nxt_field = self._find_nested_member(
                            [{"name": "before", "offset": 0, "type": before_type}],
                            "_M_nxt",
                        )
                    node_type = self._find_template_class(template_params, "_Hash_node")
                    value_type = None
                    cache_hash = False
                    if isinstance(node_type, dict):
                        node_params = node_type.get("template_params") or ()
                        if node_params and isinstance(node_params[0], dict):
                            value_type = node_params[0]
                        cache_hash = bool(re.search(r",\s*true\s*>$", str(node_type.get("name", ""))))
                    if value_type is None:
                        is_map = short_name.startswith("unordered_map<") or short_name.startswith("unordered_multimap<")
                        if is_map and len(template_params) >= 2:
                            key_type, mapped_type = template_params[0], template_params[1]
                            offset = self._align_up(
                                int(key_type.get("size", 4) or 4),
                                self._type_align(mapped_type),
                            )
                            value_type = {
                                "kind": "struct",
                                "name": f"pair<{type_label(key_type)}, {type_label(mapped_type)}>",
                                "size": offset + int(mapped_type.get("size", 0) or 0),
                                "members": [
                                    {"name": "first", "offset": 0, "type": key_type},
                                    {"name": "second", "offset": offset, "type": mapped_type},
                                ],
                            }
                        elif template_params:
                            value_type = template_params[0]
                    if isinstance(value_type, dict):
                        value_align = self._type_align(value_type)
                        parsed = {
                            "kind": "stl_unordered",
                            "name": name,
                            "size": size,
                            "buckets_offset": buckets_field[0],
                            "bucket_count_offset": bucket_count_field[0],
                            "before_begin_offset": before_field[0],
                            "next_offset": (
                                before_field[0] + nxt_field[0] if nxt_field else before_field[0]
                            ),
                            "node_count_offset": count_field[0],
                            "node_value_offset": self._align_up(
                                pointer_size + (pointer_size if cache_hash else 0),
                                value_align,
                            ),
                            "value_type": value_type,
                            "pointer_size": pointer_size,
                            "cache_hash_code": cache_hash,
                        }
            if kind == "struct" and short_name.startswith("deque<"):
                element_type = template_params[0] if template_params else None
                start_field = self._find_nested_member(members, "_M_start")
                finish_field = self._find_nested_member(members, "_M_finish")
                if isinstance(element_type, dict) and start_field and finish_field:
                    start_type, finish_type = start_field[1], finish_field[1]
                    if isinstance(start_type, dict) and isinstance(finish_type, dict):
                        s_wrap = [{"name": "it", "offset": 0, "type": start_type}]
                        f_wrap = [{"name": "it", "offset": 0, "type": finish_type}]
                        s_cur = self._find_nested_member(s_wrap, "_M_cur")
                        s_first = self._find_nested_member(s_wrap, "_M_first")
                        s_last = self._find_nested_member(s_wrap, "_M_last")
                        s_node = self._find_nested_member(s_wrap, "_M_node")
                        f_cur = self._find_nested_member(f_wrap, "_M_cur")
                        if s_cur and s_first and s_last and s_node and f_cur:
                            element_size = max(1, int(element_type.get("size", 0) or 0))
                            pointer_size = int((s_cur[1] or {}).get("size", 4) or 4)
                            block_size = max(1, 512 // element_size) if element_size < 512 else 1
                            parsed = {
                                "kind": "stl_deque",
                                "name": name,
                                "size": size,
                                "element": element_type,
                                "element_size": element_size,
                                "pointer_size": pointer_size,
                                "block_size": block_size,
                                "start_offset": start_field[0],
                                "finish_offset": finish_field[0],
                                "iter_cur_offset": s_cur[0],
                                "iter_first_offset": s_first[0],
                                "iter_last_offset": s_last[0],
                                "iter_node_offset": s_node[0],
                                "finish_cur_offset": finish_field[0] + f_cur[0],
                            }
            if kind == "struct" and short_name.startswith(
                ("unique_ptr<", "shared_ptr<", "weak_ptr<")
            ):
                element_type = template_params[0] if template_params else None
                if isinstance(element_type, dict):
                    if short_name.startswith("unique_ptr<"):
                        pointer_offset = 0
                    else:
                        ptr_field = self._find_nested_member(members, "_M_ptr")
                        pointer_offset = ptr_field[0] if ptr_field else 0
                    parsed = {
                        "kind": "stl_ptr",
                        "name": name,
                        "size": size,
                        "element": element_type,
                        "pointer_offset": pointer_offset,
                        "pointer_size": getattr(self, "pointer_size", 4) or 4,
                    }
            if kind == "struct" and short_name.startswith("optional<"):
                element_type = template_params[0] if template_params else None
                engaged_field = self._find_nested_member(members, "_M_engaged")
                payload_field = self._find_nested_member(members, "_M_payload")
                if isinstance(element_type, dict) and engaged_field:
                    parsed = {
                        "kind": "stl_optional",
                        "name": name,
                        "size": size,
                        "element": element_type,
                        "engaged_offset": engaged_field[0],
                        "engaged_size": int((engaged_field[1] or {}).get("size", 1) or 1),
                        "value_offset": payload_field[0] if payload_field else 0,
                    }
            if kind == "struct" and short_name.startswith("variant<"):
                index_field = self._find_nested_member(members, "_M_index")
                union_field = self._find_nested_member(members, "_M_u")
                if index_field and template_params:
                    parsed = {
                        "kind": "stl_variant",
                        "name": name,
                        "size": size,
                        "alternatives": list(template_params),
                        "index_offset": index_field[0],
                        "index_size": int((index_field[1] or {}).get("size", 1) or 1),
                        "value_offset": union_field[0] if union_field else 0,
                    }
            if kind == "struct" and short_name.startswith("tuple<"):
                elements = list(template_params)
                if elements:
                    offsets = []
                    offset = 0
                    max_align = 1
                    for element in elements:
                        align = self._type_align(element)
                        offset = self._align_up(offset, align)
                        offsets.append(offset)
                        offset += int(element.get("size", 0) or 0)
                        max_align = max(max_align, align)
                    parsed = {
                        "kind": "stl_tuple",
                        "name": name,
                        "size": size or self._align_up(offset, max_align),
                        "elements": elements,
                        "offsets": offsets,
                    }
        elif die.tag == "DW_TAG_typedef":
            parsed = dict(referenced()); parsed["name"] = name or type_label(parsed)
        elif die.tag in ("DW_TAG_const_type", "DW_TAG_volatile_type", "DW_TAG_restrict_type", "DW_TAG_atomic_type"):
            parsed = referenced()
        else:
            parsed = {"kind": "unknown", "name": name or die.tag.replace("DW_TAG_", ""), "size": size}
        if explicit_align > 0:
            parsed["align"] = explicit_align
        if parsed is not info: info.clear(); info.update(parsed)
        return info

    @staticmethod
    def _decode_rtti_name(encoded):
        text = str(encoded or "")
        if not text:
            return ""

        def parse_parts(value, pos, nested=False):
            parts = []
            while pos < len(value):
                if nested and value[pos] == "E":
                    return "::".join(parts), pos + 1
                if not value[pos].isdigit():
                    if value[pos] == "I":
                        return "::".join(parts), len(value)
                    return ("::".join(parts) if parts else ""), pos
                end = pos
                while end < len(value) and value[end].isdigit():
                    end += 1
                length = int(value[pos:end])
                name = value[end:end + length]
                if len(name) < length:
                    return "", pos
                parts.append(name)
                pos = end + length
            return "::".join(parts), pos

        if text.startswith("N"):
            return parse_parts(text, 1, True)[0]
        return parse_parts(text, 0, False)[0]

    @staticmethod
    def _decode_local_static_name(symbol_name):
        match = re.match(r"^_ZL(\d+)(.*)$", str(symbol_name or ""))
        if not match:
            return ""
        length = int(match.group(1))
        body = match.group(2)
        return body[:length] if len(body) >= length else ""

    @staticmethod
    def _inferred_symbol_type(size):
        size = int(size or 0)
        if size in (1, 2, 4, 8):
            return {
                "kind": "scalar", "name": f"uint{size * 8}_t",
                "size": size, "encoding": 7,
            }
        if size > 0:
            return {
                "kind": "array", "name": f"uint8_t[{size}]",
                "size": size, "count": size,
                "element": {
                    "kind": "scalar", "name": "uint8_t",
                    "size": 1, "encoding": 7,
                },
            }
        return None

    def _refresh_type_labels(self, info, seen=None):
        if not isinstance(info, dict):
            return
        seen = set() if seen is None else seen
        if id(info) in seen:
            return
        seen.add(id(info))
        kind = info.get("kind")
        if kind == "pointer":
            target = info.get("target")
            self._refresh_type_labels(target, seen)
            if isinstance(target, dict):
                suffix = " &" if info.get("is_reference") else " *"
                info["name"] = f"{type_label(target)}{suffix}"
        elif kind == "array":
            element = info.get("element")
            self._refresh_type_labels(element, seen)
            if isinstance(element, dict):
                info["name"] = f"{type_label(element)}[{info.get('count') or '?'}]"
        elif kind in ("struct", "union"):
            for member in info.get("members", ()):
                self._refresh_type_labels(member.get("type"), seen)
        elif kind == "stl_vector":
            self._refresh_type_labels(info.get("element"), seen)
        elif kind in (
            "stl_list", "stl_string", "stl_deque", "stl_optional", "stl_ptr"
        ):
            self._refresh_type_labels(info.get("element"), seen)
        elif kind in ("stl_tree", "stl_unordered"):
            self._refresh_type_labels(info.get("value_type"), seen)
        elif kind == "stl_variant":
            for alternative in info.get("alternatives", ()):
                self._refresh_type_labels(alternative, seen)
        elif kind == "stl_tuple":
            for element in info.get("elements", ()):
                self._refresh_type_labels(element, seen)
        elif kind in ("struct", "union") or info.get("template_params"):
            for parameter in info.get("template_params", ()):
                self._refresh_type_labels(parameter, seen)

    def load(self, path):
        if ELFFile is None: raise RuntimeError(f"缺少 pyelftools：{ELFTOOLS_IMPORT_ERROR}\n请执行 pip install pyelftools")
        symbols, types = {}, {}
        symbol_entries = []
        rtti_types = {}
        rtti_wanted = {}
        functions = []
        line_entries = []
        self.diagnostics = []
        self.rtti_types = {}
        self.functions = []
        self.line_entries = []
        try:
            file_size = os.path.getsize(path)
        except OSError:
            file_size = 0
        if file_size > ELF_MAX_FILE_BYTES:
            raise RuntimeError(
                f"ELF/AXF 文件过大（{file_size / (1024 * 1024):.1f} MB，"
                f"上限 {ELF_MAX_FILE_BYTES // (1024 * 1024)} MB）"
            )
        parse_deadline = time.monotonic() + ELF_PARSE_BUDGET_SECONDS
        with open(path, "rb") as stream:
            try:
                elf = ELFFile(stream)
            except Exception as exc:  # noqa: BLE001
                self._diag("ELF_INVALID", f"不是有效的 ELF/AXF 文件：{exc}", "error")
                raise RuntimeError(f"ELF/AXF 解析失败：{exc}") from exc
            machine = elf.header.get("e_machine", "")
            if machine not in ("EM_ARM", 40):
                self._diag(
                    "NON_ARM",
                    f"e_machine={machine} 非 ARM，解析结果可能不准确",
                )
            self.pointer_size = 4 if int(elf.elfclass) == 32 else 8
            allocated_ranges = []
            writable_ranges = []
            for section in elf.iter_sections():
                flags = int(section.header.sh_flags)
                size = int(section.header.sh_size)
                if flags & 0x2 and size > 0:
                    start = int(section.header.sh_addr)
                    end = start + size
                    allocated_ranges.append((start, end))
                    if flags & 0x1:
                        writable_ranges.append((start, end))

            def address_is_allocated(address):
                return any(start <= int(address) < end for start, end in allocated_ranges)

            symbol_count = 0
            symbol_budget_hit = False
            current_object_file = ""
            for section in elf.iter_sections():
                if section.header.sh_type not in ("SHT_SYMTAB", "SHT_DYNSYM"): continue
                for symbol in section.iter_symbols():
                    if symbol_count >= ELF_MAX_SYMBOLS:
                        symbol_budget_hit = True
                        break
                    symbol_count += 1
                    entry = symbol.entry
                    symbol_name = symbol.name or ""
                    st_type = entry["st_info"]["type"]
                    st_bind = entry["st_info"]["bind"]
                    shndx = entry["st_shndx"]
                    if st_type == "STT_FILE" and st_bind == "STB_LOCAL":
                        current_object_file = symbol_name
                        continue
                    if not symbol_name or shndx in ("SHN_UNDEF", "SHN_ABS"):
                        continue
                    value = int(entry["st_value"])
                    size = int(entry.get("st_size", 0) or 0)
                    if st_type == "STT_FUNC":
                        function_address = (value & ~1) if value else 0
                        if function_address and address_is_allocated(function_address):
                            functions.append({
                                "name": symbol_name,
                                "address": function_address,
                                "size": size,
                                "local": st_bind == "STB_LOCAL",
                                "object_file": current_object_file,
                            })
                        continue
                    if not address_is_allocated(value):
                        continue
                    section_flags = 0
                    if isinstance(shndx, int):
                        try:
                            section_flags = int(elf.get_section(shndx).header.sh_flags)
                        except Exception:
                            section_flags = 0
                    untyped_local_data = (
                        st_type == "STT_NOTYPE" and st_bind == "STB_LOCAL"
                        and size > 0 and not symbol_name.startswith("$")
                        and (section_flags & 0x3) == 0x3
                    )
                    if st_type != "STT_OBJECT" and not untyped_local_data:
                        continue
                    if symbol_name.startswith("_ZTI") and len(symbol_name) > 4:
                        decoded = self._decode_rtti_name(symbol_name[4:])
                        if decoded:
                            rtti_wanted.setdefault(decoded.rsplit("::", 1)[-1], []).append(value)
                    if st_type == "STT_OBJECT":
                        symbols.setdefault(symbol_name, value)
                    if value and (size > 0 or untyped_local_data):
                        symbol_entries.append({
                            "name": symbol_name,
                            "address": value,
                            "size": size,
                            "local": st_bind == "STB_LOCAL",
                            "object_file": current_object_file,
                        })
                if symbol_budget_hit:
                    break
            if symbol_budget_hit:
                self._diag(
                    "SYMBOL_BUDGET",
                    f"符号数量超过上限 {ELF_MAX_SYMBOLS}，其余符号已跳过",
                )
            pending_types = {}
            if elf.has_dwarf_info():
                try:
                    dwarf = elf.get_dwarf_info()
                    self._expr_parser = DWARFExprParser(dwarf.structs)
                    self._type_cache = {}
                except Exception as exc:  # noqa: BLE001
                    dwarf = None
                    self._diag("DWARF_INVALID", f"DWARF 初始化失败：{exc}")

                def variable_address(variable_die, cu):
                    location = variable_die.attributes.get("DW_AT_location")
                    if location is None:
                        return None
                    try:
                        if describe_form_class(location.form) not in ("exprloc", "block"):
                            return None
                        operations = self._expr_parser.parse_expr(location.value)
                        for operation in operations:
                            if operation.op_name == "DW_OP_addr" and operation.args:
                                return int(operation.args[0])
                            if operation.op_name in ("DW_OP_addrx", "DW_OP_GNU_addr_index") and operation.args:
                                index = int(operation.args[0])
                                return int(dwarf.get_addr(cu, index))
                    except Exception:  # noqa: BLE001
                        return None
                    return None

                def resolve_symbol_address(variable_name, is_static):
                    exact = [entry for entry in symbol_entries
                             if entry["name"] == variable_name]
                    if len({entry["address"] for entry in exact}) == 1:
                        return exact[0]["address"]
                    candidates = [
                        entry for entry in symbol_entries
                        if entry["name"].startswith(variable_name + ".")
                        or (entry["name"].startswith("_ZL")
                            and self._decode_local_static_name(entry["name"]) == variable_name)
                        or entry["name"] == variable_name
                    ]
                    if is_static:
                        local_candidates = [entry for entry in candidates if entry["local"]]
                        if local_candidates:
                            candidates = local_candidates
                    addresses = {entry["address"] for entry in candidates}
                    return next(iter(addresses)) if len(addresses) == 1 else None

                def has_symbol_candidate(variable_name):
                    for entry in symbol_entries:
                        name = entry["name"]
                        if (name == variable_name
                                or name.startswith(variable_name + ".")
                                or (name.startswith("_ZL")
                                    and self._decode_local_static_name(name) == variable_name)):
                            return True
                    return False

                pending_types = {}

                def unique_storage_alias(variable_name, source_file, address):
                    stem = os.path.splitext(os.path.basename(source_file or "static"))[0]
                    stem = re.sub(r"\W+", "_", stem).strip("_") or "static"
                    if stem[0].isdigit():
                        stem = f"file_{stem}"
                    candidate = f"{stem}__{variable_name}"
                    suffix = 2
                    while candidate in symbols and symbols[candidate] != address:
                        candidate = f"{stem}__{variable_name}_{suffix}"
                        suffix += 1
                    return candidate

                if dwarf is not None:
                    try:
                        cu_list = list(dwarf.iter_CUs())
                    except Exception as exc:  # noqa: BLE001
                        self._diag("DWARF_INVALID", f"DWARF CU 读取失败：{exc}")
                        cu_list = []
                    total_dies = 0
                    dwarf_variable_count = 0
                    line_entry_count = 0
                    budget_stop = False
                    for cu_index, cu in enumerate(cu_list):
                        if cu_index >= ELF_MAX_CUS:
                            self._diag("CU_BUDGET", f"DWARF CU 数量超过上限 {ELF_MAX_CUS}")
                            break
                        if time.monotonic() > parse_deadline:
                            self._diag("PARSE_BUDGET", "ELF/DWARF 解析超过时间预算，已提前结束")
                            break
                        if budget_stop:
                            break
                        try:
                            top_die = cu.get_top_DIE()
                        except Exception as exc:  # noqa: BLE001
                            self._diag("CU_INVALID", f"跳过损坏的 CU：{exc}")
                            continue
                        source_attr = top_die.attributes.get("DW_AT_name")
                        cu_source_file = (
                            os.path.basename(self._text(source_attr.value))
                            if source_attr else ""
                        )
                        cu_version = 5
                        try:
                            cu_version = int(cu.header.get("version", 5))
                        except Exception:
                            pass
                        file_map = None
                        line_program = None

                        def ensure_cu_files():
                            nonlocal file_map, line_program, line_entry_count
                            if file_map is not None:
                                return
                            file_map = {}
                            try:
                                line_program = dwarf.line_program_for_CU(cu)
                            except Exception:
                                line_program = None
                            if line_program is None:
                                return
                            try:
                                entries = line_program.header.get("file_entry", [])
                            except Exception:
                                entries = []
                            for file_index, entry in enumerate(entries, start=1):
                                name = self._text(getattr(entry, "name", b"")).replace("\\", "/")
                                if name:
                                    file_map[file_index] = name
                            try:
                                rows = line_program.get_entries()
                            except Exception:
                                rows = []
                            for row in rows:
                                if line_entry_count >= ELF_MAX_LINE_ENTRIES:
                                    self._diag(
                                        "LINE_BUDGET",
                                        f"调试行表条目超过上限 {ELF_MAX_LINE_ENTRIES}，其余已跳过",
                                    )
                                    break
                                state = getattr(row, "state", None)
                                if state is None:
                                    continue
                                address = getattr(state, "address", None)
                                line_number = int(getattr(state, "line", 0) or 0)
                                file_index = int(getattr(state, "file", 0) or 0)
                                if address is None or not any(start <= int(address) < end for start, end in allocated_ranges):
                                    continue
                                file_name = file_map.get(file_index, cu_source_file)
                                if line_number > 0:
                                    line_entries.append((int(address), file_name, line_number))
                                    line_entry_count += 1

                        try:
                            for die in cu.iter_DIEs():
                                total_dies += 1
                                if total_dies > ELF_MAX_DIES:
                                    self._diag(
                                        "DIE_BUDGET",
                                        f"DWARF DIE 数量超过上限 {ELF_MAX_DIES}，其余已跳过",
                                    )
                                    budget_stop = True
                                    break
                                if total_dies % 512 == 0 and time.monotonic() > parse_deadline:
                                    self._diag("PARSE_BUDGET", "ELF/DWARF 解析超过时间预算，已提前结束")
                                    budget_stop = True
                                    break
                                if (die.tag in ("DW_TAG_structure_type", "DW_TAG_class_type")
                                        and "DW_AT_name" in die.attributes
                                        and not die.attributes.get("DW_AT_declaration")):
                                    class_name = self._text(die.attributes["DW_AT_name"].value)
                                    if class_name in rtti_wanted:
                                        try:
                                            parsed_class = self._parse_type(die)
                                            self._refresh_type_labels(parsed_class)
                                            for rtti_address in rtti_wanted[class_name]:
                                                rtti_types[int(rtti_address)] = dict(parsed_class)
                                        except Exception as exc:  # noqa: BLE001
                                            self._diag("TYPE_PARSE_FAILED", f"{class_name}: {exc}")
                                if die.tag == "DW_TAG_subprogram":
                                    name_attr = die.attributes.get("DW_AT_name")
                                    low_pc = die.attributes.get("DW_AT_low_pc")
                                    if name_attr is not None and low_pc is not None:
                                        try:
                                            function_address = int(low_pc.value) & ~1
                                            function_size = 0
                                            high_pc = die.attributes.get("DW_AT_high_pc")
                                            if high_pc is not None:
                                                try:
                                                    if describe_form_class(high_pc.form) == "constant":
                                                        function_size = int(high_pc.value)
                                                    else:
                                                        function_size = max(
                                                            0, int(high_pc.value) - function_address
                                                        )
                                                except Exception:
                                                    function_size = 0
                                            if function_address and any(start <= int(function_address) < end for start, end in allocated_ranges):
                                                functions.append({
                                                    "name": self._text(name_attr.value),
                                                    "address": function_address,
                                                    "size": function_size,
                                                    "local": False,
                                                    "object_file": cu_source_file,
                                                })
                                        except Exception:
                                            pass
                                    continue
                                if die.tag != "DW_TAG_variable":
                                    continue
                                if (die.attributes.get("DW_AT_declaration")
                                        and die.attributes["DW_AT_declaration"].value):
                                    continue
                                declaration = (
                                    die.get_DIE_from_attribute("DW_AT_specification")
                                    if "DW_AT_specification" in die.attributes else None
                                )
                                n = die.attributes.get("DW_AT_name") or (
                                    declaration.attributes.get("DW_AT_name")
                                    if declaration else None
                                )
                                if not n:
                                    continue
                                variable_name = self._text(n.value)
                                type_die = die if "DW_AT_type" in die.attributes else declaration
                                if type_die is None or "DW_AT_type" not in type_die.attributes:
                                    continue
                                if dwarf_variable_count >= ELF_MAX_DWARF_VARIABLES:
                                    self._diag(
                                        "VARIABLE_BUDGET",
                                        f"DWARF 变量超过上限 {ELF_MAX_DWARF_VARIABLES}，其余已跳过",
                                    )
                                    budget_stop = True
                                    break
                                dwarf_variable_count += 1
                                external = die.attributes.get("DW_AT_external") or (
                                    declaration.attributes.get("DW_AT_external")
                                    if declaration else None
                                )
                                is_static = not bool(external and external.value)
                                ensure_cu_files()
                                decl_file = die.attributes.get("DW_AT_decl_file") or (
                                    declaration.attributes.get("DW_AT_decl_file")
                                    if declaration else None
                                )
                                source_file = cu_source_file
                                if decl_file is not None:
                                    try:
                                        file_index = int(decl_file.value)
                                        # DWARF5 keeps 1-based line-table file indices
                                        # after pyelftools header normalization; fall back
                                        # to 0-based when needed.
                                        source_file = file_map.get(file_index) or cu_source_file
                                    except Exception:
                                        pass
                                address = variable_address(die, cu)
                                if address is None:
                                    address = resolve_symbol_address(variable_name, is_static)
                                if address is None:
                                    address = symbols.get(variable_name)
                                try:
                                    parsed_type = self._parse_type(
                                        type_die.get_DIE_from_attribute("DW_AT_type")
                                    )
                                    self._refresh_type_labels(parsed_type)
                                except Exception as exc:  # noqa: BLE001
                                    self._diag("TYPE_PARSE_FAILED", f"{variable_name}: {exc}")
                                    continue
                                if address is None or not address_is_allocated(address):
                                    if not has_symbol_candidate(variable_name):
                                        # Automatic/local variables with location lists or
                                        # register locations are not static watch roots.
                                        continue
                                    if variable_name not in pending_types:
                                        pending_type = dict(parsed_type)
                                        pending_type.update({
                                            "is_static": is_static,
                                            "source_file": source_file,
                                            "original_name": variable_name,
                                        })
                                        pending_types[variable_name] = pending_type
                                    continue
                                storage_name = variable_name
                                if variable_name in types and symbols.get(variable_name) != address:
                                    existing_type = types[variable_name]
                                    if not is_static and existing_type.get("is_static"):
                                        existing_alias = unique_storage_alias(
                                            variable_name,
                                            existing_type.get("source_file", ""),
                                            symbols[variable_name],
                                        )
                                        symbols[existing_alias] = symbols[variable_name]
                                        types[existing_alias] = types.pop(variable_name)
                                    else:
                                        storage_name = unique_storage_alias(
                                            variable_name, source_file, address
                                        )
                                variable_type = dict(parsed_type)
                                variable_type.update({
                                    "is_static": is_static,
                                    "source_file": source_file,
                                    "original_name": variable_name,
                                })
                                symbols[storage_name] = int(address)
                                types[storage_name] = variable_type
                        except Exception as exc:  # noqa: BLE001
                            self._diag("CU_SKIPPED", f"跳过解析失败的 CU：{exc}")
                            continue
                    if budget_stop:
                        self._diag("PARSE_STOPPED", "解析因预算限制提前结束，结果可能不完整")
                    if pending_types:
                        self._diag(
                            "DWARF_ADDRESS_UNRESOLVED",
                            f"{len(pending_types)} 个 DWARF 变量无法从位置表达式取得地址，已尝试符号表回退",
                            "info",
                        )
            else:
                self._diag("DWARF_MISSING", "ELF 不含 DWARF 调试信息，已退化为符号表模式", "info")
        # Now use the symbol table as the authoritative variable list,
        # like EmberProbe: attach DWARF types by address first, then by
        # normalized symbol name, and finally infer from symbol size.
        used_addresses = {
            int(symbols[name]) for name in types
            if name in symbols
        }
        for entry in symbol_entries:
            address_value = int(entry["address"])
            if address_value in used_addresses:
                continue
            symbol_name = entry["name"]
            if symbol_name in types:
                used_addresses.add(address_value)
                continue
            base_name = symbol_name
            if entry["local"]:
                base_name = re.sub(r"\.\d+$", "", symbol_name)
                decoded = self._decode_local_static_name(symbol_name)
                if decoded:
                    base_name = decoded
            if (not base_name or base_name.startswith("$")
                    or not re.match(r"^[A-Za-z_]\w*$", base_name)):
                continue
            variable_type = pending_types.get(base_name)
            if variable_type is None:
                inferred = self._inferred_symbol_type(entry["size"])
                if inferred is None:
                    continue
                variable_type = dict(inferred)
                variable_type.update({
                    "is_static": bool(entry["local"]),
                    "source_file": str(entry.get("object_file", "") or "").replace("\\", "/"),
                    "original_name": base_name,
                })
            else:
                variable_type = dict(variable_type)
            storage_name = base_name
            if storage_name in symbols and symbols[storage_name] != address_value:
                candidate = f"{base_name}__0x{address_value:x}"
                suffix = 2
                while candidate in symbols and symbols[candidate] != address_value:
                    candidate = f"{base_name}__0x{address_value:x}_{suffix}"
                    suffix += 1
                storage_name = candidate
            symbols[storage_name] = address_value
            types[storage_name] = variable_type
            used_addresses.add(address_value)
        if not symbols:
            detail = "；".join(
                f"{item['code']}: {item['message']}"
                for item in self.diagnostics[:3]
            )
            raise RuntimeError(
                "ELF 中没有可用的全局数据符号"
                + (f"（{detail}）" if detail else "")
            )
        # Deduplicate functions by (address, name), keep symbol-table order.
        unique_functions = {}
        for function in functions:
            key = (int(function.get("address", 0) or 0), str(function.get("name", "")))
            if key not in unique_functions:
                unique_functions[key] = function
        self.functions = sorted(
            unique_functions.values(), key=lambda item: (item["address"], item["name"])
        )
        # Deduplicate line entries at the same address (keep the last row).
        line_map = {}
        for entry in line_entries:
            line_map[int(entry[0])] = (int(entry[0]), str(entry[1]), int(entry[2]))
        self.line_entries = sorted(line_map.values(), key=lambda item: item[0])
        self.path, self.symbols, self.types = os.path.abspath(path), symbols, types
        self.allocated_ranges = sorted(allocated_ranges)
        merged_readable = []
        for range_start, range_end in self.allocated_ranges:
            if merged_readable and range_start <= merged_readable[-1][1]:
                merged_readable[-1] = (
                    merged_readable[-1][0], max(merged_readable[-1][1], range_end)
                )
            else:
                merged_readable.append((range_start, range_end))
        self.readable_ranges = merged_readable
        self.rtti_types = rtti_types
        self.writable_ranges = sorted(writable_ranges)

    def resolve(self, expression):
        match = re.match(r"^([A-Za-z_]\w*)", expression.strip())
        if not match: raise ValueError("无效变量表达式")
        root = match.group(1)
        if root not in self.symbols: raise KeyError(f"找不到变量：{root}")
        if root not in self.types: raise KeyError(f"变量 {root} 没有 DWARF 类型信息，请使用带 -g 的 ELF")
        address, info, pos = self.symbols[root], self.types[root], match.end()
        while pos < len(expression):
            rest = expression[pos:]
            index_match = re.match(r"^\[(\d+)\]", rest)
            if index_match:
                if info.get("kind") == "stl_tuple":
                    index = int(index_match.group(1))
                    elements = info.get("elements", ())
                    offsets = info.get("offsets", ())
                    if not 0 <= index < len(elements):
                        raise IndexError("tuple 下标越界")
                    address += int(offsets[index])
                    info = elements[index]
                    pos += index_match.end()
                    continue
                if info.get("kind") != "array": raise ValueError(f"{expression[:pos]} 不是数组")
                index, count = int(index_match.group(1)), int(info.get("count", 0))
                if not 0 <= index < count: raise IndexError("数组下标越界")
                element = info["element"]; address += index * int(element.get("size", 0)); info = element; pos += index_match.end(); continue
            member_match = re.match(r"^\.([A-Za-z_]\w*)", rest)
            if member_match:
                if info.get("kind") not in ("struct", "union"): raise ValueError(f"{expression[:pos]} 不是结构体/联合体")
                member = next((m for m in info.get("members", []) if m["name"] == member_match.group(1)), None)
                if member is None: raise KeyError(f"找不到成员：{member_match.group(1)}")
                address += int(member["offset"]); info = member["type"]; pos += member_match.end(); continue
            raise ValueError(f"无法解析：{expression[pos:]}")
        return address, info

    def flatten(self, root):
        address, root_info = self.resolve(root)
        records = []
        def visit(path, addr, info, depth, visited):
            records.append({"path": path, "type": type_label(info), "offset": addr - address, "info": info})
            if depth >= MAX_TYPE_DEPTH or id(info) in visited: return
            visited = set(visited); visited.add(id(info))
            if info.get("kind") == "array":
                element = info.get("element", {}); element_size = int(element.get("size", 0) or 0)
                for i in range(min(int(info.get("count", 0) or 0), MAX_ARRAY_ELEMENTS)):
                    visit(f"{path}[{i}]", addr + i * element_size, element, depth + 1, visited)
            elif info.get("kind") in ("struct", "union"):
                for member in info.get("members", []):
                    visit(f"{path}.{member['name']}", addr + int(member["offset"]), member["type"], depth + 1, visited)
            elif info.get("kind") == "stl_tuple":
                for index, element in enumerate(info.get("elements", [])):
                    offset = int((info.get("offsets") or [])[index] if index < len(info.get("offsets") or []) else 0)
                    visit(f"{path}[{index}]", addr + offset, element, depth + 1, visited)
        visit(root, address, root_info, 0, set())
        return records


def build_merged_csv_rows(snapshots):
    """Build a wide CSV table: ``time_ms`` plus one column per variable.

    ``snapshots`` uses the export dialog format
    ``[(channel_index, variable_path, [(time_ms, value), ...]), ...]``.
    Timestamps are rounded to 6 decimals (same as the single-variable merge)
    and a timestamp missing a variable's value leaves that cell empty.
    """
    series = []
    used_names = set()
    for channel, path, rows in snapshots:
        name = path
        if name in used_names:
            name = f"{path} (CH{channel + 1})"
        used_names.add(name)
        series.append((name, {round(float(t), 6): float(value) for t, value in rows}))
    timeline = sorted({stamp for _name, mapping in series for stamp in mapping})
    header = ["time_ms", *[name for name, _mapping in series]]
    table = [
        [stamp, *[mapping.get(stamp, "") for _name, mapping in series]]
        for stamp in timeline
    ]
    return header, table



def _safe_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


class ProjectConfig:
    def __init__(self):
        self.elf_path = ""
        self.backend_mode = "JLINK" 
        self.openocd_exe = ""
        self.interface = ""  
        self.target = ""     
        self.jlink_dll_dir = ""        
        self.jlink_device = "Cortex-M0+" 
        self.jlink_connect_device = "Cortex-M0+"
        self.adapter_speed_khz = 0
        self.reset_after_flash = True
        self.hs_capture_enabled = False
        self.openocd_host = "127.0.0.1"
        self.tcl_port = 6666
        self.show_log_window = False  
        self.openocd_process = None
        self.openocd_log_handle = None
        self.openocd_log_path = ""
        self.theme_mode = "DARK"

    def get_openocd_args(self):
        details = validate_openocd_config(self)
        search_dirs = [details["scripts"]]
        for config_path in (details["interface"], details["target"]):
            config_dir = os.path.dirname(config_path)
            if config_dir not in search_dirs:
                search_dirs.append(config_dir)
        args = []
        for search_dir in search_dirs:
            args.extend(("-s", search_dir))
        args.extend((
            "-c", f"bindto {details['host']}",
            "-c", f"tcl port {details['port']}",
            "-c", "gdb port disabled",
            "-c", "telnet port disabled",
            "-f", details["interface"],
        ))
        args.extend(("-f", details["target"]))
        try:
            speed = int(getattr(self, "adapter_speed_khz", 0) or 0)
        except (TypeError, ValueError):
            speed = 0
        if speed > 0:
            args.extend(("-c", f"adapter speed {speed}"))
        return args

class LiveWatchDB:
    def __init__(self):
        base_dir = application_data_dir()
        base_dir.mkdir(parents=True, exist_ok=True)
        self.path = str(base_dir / "live_watch_history.db")
        self.conn = sqlite3.connect(self.path)
        self.cursor = self.conn.cursor()
        # DELETE keeps the persistent state in one visible .db file. SQLite's
        # rollback journal exists only while a transaction is being committed.
        self.cursor.execute("PRAGMA journal_mode=DELETE")
        self.cursor.execute("PRAGMA synchronous=NORMAL")
        self._initialize_profile_schema()
        self._vars_cache = None

    def _table_columns(self, table):
        return {row[1] for row in self.cursor.execute(f'PRAGMA table_info("{table}")')}

    def _initialize_profile_schema(self):
        """Create profiles and migrate the former single-configuration schema."""
        self.cursor.execute('''
            CREATE TABLE IF NOT EXISTS profiles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                is_main INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )''')
        self.cursor.execute(
            "INSERT OR IGNORE INTO profiles(id, name, is_main) VALUES (1, '主配置', 1)"
        )
        self.cursor.execute('CREATE TABLE IF NOT EXISTS app_meta (key TEXT PRIMARY KEY, value TEXT)')

        table_specs = {
            "variables": (
                {"name", "type", "offset", "base_var", "tab_idx"},
                '''CREATE TABLE variables (
                    profile_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    type TEXT,
                    offset INTEGER,
                    base_var TEXT,
                    tab_idx INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (profile_id, name, tab_idx)
                )''',
                "INSERT INTO variables(profile_id, name, type, offset, base_var, tab_idx) "
                "SELECT 1, name, type, offset, base_var, tab_idx FROM {legacy}",
            ),
            "config_cache": (
                {"key", "value"},
                '''CREATE TABLE config_cache (
                    profile_id INTEGER NOT NULL,
                    key TEXT NOT NULL,
                    value TEXT,
                    PRIMARY KEY (profile_id, key)
                )''',
                "INSERT INTO config_cache(profile_id, key, value) "
                "SELECT 1, key, value FROM {legacy}",
            ),
            "c_code_cache": (
                {"id", "code"},
                '''CREATE TABLE c_code_cache (
                    profile_id INTEGER NOT NULL,
                    id INTEGER NOT NULL,
                    code TEXT,
                    PRIMARY KEY (profile_id, id)
                )''',
                "INSERT INTO c_code_cache(profile_id, id, code) "
                "SELECT 1, id, code FROM {legacy}",
            ),
            "sample_history": (
                {"id", "session_id", "time_ms", "variable", "value"},
                '''CREATE TABLE sample_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    profile_id INTEGER NOT NULL,
                    session_id TEXT NOT NULL,
                    time_ms REAL NOT NULL,
                    variable TEXT NOT NULL,
                    value REAL NOT NULL
                )''',
                "INSERT INTO sample_history(id, profile_id, session_id, time_ms, variable, value) "
                "SELECT id, 1, session_id, time_ms, variable, value FROM {legacy}",
            ),
        }
        for table, (legacy_columns, create_sql, migrate_sql) in table_specs.items():
            columns = self._table_columns(table)
            if columns and "profile_id" not in columns:
                legacy = f"{table}_single_profile_legacy"
                self.cursor.execute(f'DROP TABLE IF EXISTS "{legacy}"')
                self.cursor.execute(f'ALTER TABLE "{table}" RENAME TO "{legacy}"')
                self.cursor.execute(create_sql)
                if legacy_columns.issubset(columns):
                    self.cursor.execute(migrate_sql.format(legacy=legacy))
                self.cursor.execute(f'DROP TABLE "{legacy}"')
            elif not columns:
                self.cursor.execute(create_sql)

        self.cursor.execute(
            '''CREATE TABLE IF NOT EXISTS raw_recordings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                profile_id INTEGER NOT NULL,
                session_id TEXT NOT NULL,
                path TEXT NOT NULL,
                start_time REAL,
                wall_start REAL,
                sample_count INTEGER DEFAULT 0,
                channel_count INTEGER DEFAULT 0,
                target_hz REAL,
                swd_khz INTEGER,
                elf_path TEXT,
                elf_sha256 TEXT,
                complete INTEGER DEFAULT 0,
                gap_samples INTEGER DEFAULT 0,
                dropped_samples INTEGER DEFAULT 0,
                file_size INTEGER DEFAULT 0,
                recorded_at REAL,
                metadata_json TEXT
            )'''
        )
        expected_index_columns = ["profile_id", "session_id", "variable", "time_ms"]
        existing_index_columns = [
            row[2]
            for row in self.cursor.execute(
                "PRAGMA index_info('idx_sample_history_lookup')"
            ).fetchall()
        ]
        if existing_index_columns != expected_index_columns:
            self.cursor.execute("DROP INDEX IF EXISTS idx_sample_history_lookup")
            self.cursor.execute(
                'CREATE INDEX idx_sample_history_lookup '
                'ON sample_history(profile_id, session_id, variable, time_ms)'
            )
        row = self.cursor.execute(
            "SELECT value FROM app_meta WHERE key='active_profile_id'"
        ).fetchone()
        try:
            active_profile_id = int(row[0]) if row else 1
        except (TypeError, ValueError):
            active_profile_id = 1
        if not self.cursor.execute(
            "SELECT 1 FROM profiles WHERE id=?", (active_profile_id,)
        ).fetchone():
            active_profile_id = 1
        self.active_profile_id = active_profile_id
        self.cursor.execute(
            "INSERT OR REPLACE INTO app_meta(key, value) VALUES ('active_profile_id', ?)",
            (str(active_profile_id),),
        )
        self.conn.commit()

    def list_profiles(self):
        return self.cursor.execute(
            "SELECT id, name, is_main FROM profiles ORDER BY is_main DESC, id"
        ).fetchall()

    def create_profile(self, name):
        name = str(name or "").strip()
        if not name:
            raise ValueError("配置名称不能为空")
        if len(name) > 40:
            raise ValueError("配置名称不能超过 40 个字符")
        try:
            self.cursor.execute("INSERT INTO profiles(name, is_main) VALUES (?, 0)", (name,))
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"配置名称已存在：{name}") from exc
        profile_id = int(self.cursor.lastrowid)
        self.conn.commit()
        self.set_active_profile(profile_id)
        return profile_id

    def set_active_profile(self, profile_id):
        profile_id = int(profile_id)
        if not self.cursor.execute("SELECT 1 FROM profiles WHERE id=?", (profile_id,)).fetchone():
            raise ValueError("配置不存在")
        self.active_profile_id = profile_id
        self.cursor.execute(
            "INSERT OR REPLACE INTO app_meta(key, value) VALUES ('active_profile_id', ?)",
            (str(profile_id),),
        )
        self.cursor.execute(
            "UPDATE profiles SET updated_at=CURRENT_TIMESTAMP WHERE id=?", (profile_id,)
        )
        self.conn.commit()
        self._invalidate_vars_cache()

    def delete_profile(self, profile_id):
        profile_id = int(profile_id)
        row = self.cursor.execute(
            "SELECT is_main FROM profiles WHERE id=?", (profile_id,)
        ).fetchone()
        if row is None:
            raise ValueError("配置不存在")
        if int(row[0]):
            raise ValueError("主配置不能删除")
        with self.conn:
            for table in ("variables", "config_cache", "c_code_cache", "sample_history", "raw_recordings"):
                self.conn.execute(f'DELETE FROM "{table}" WHERE profile_id=?', (profile_id,))
            self.conn.execute("DELETE FROM profiles WHERE id=?", (profile_id,))
        if self.active_profile_id == profile_id:
            self.set_active_profile(1)
        self._invalidate_vars_cache()

    def clear_profile(self, profile_id=None):
        profile_id = int(profile_id or self.active_profile_id)
        if not self.cursor.execute("SELECT 1 FROM profiles WHERE id=?", (profile_id,)).fetchone():
            raise ValueError("配置不存在")
        with self.conn:
            for table in ("variables", "config_cache", "c_code_cache", "sample_history", "raw_recordings"):
                self.conn.execute(f'DELETE FROM "{table}" WHERE profile_id=?', (profile_id,))
        self._invalidate_vars_cache()

    def _invalidate_vars_cache(self):
        self._vars_cache = None

    def save_var(self, name, var_type, offset=0, base_var="", tab_idx=0):
        self.cursor.execute("INSERT OR REPLACE INTO variables (profile_id, name, type, offset, base_var, tab_idx) VALUES (?, ?, ?, ?, ?, ?)", (self.active_profile_id, name, var_type, offset, base_var, tab_idx))
        self.conn.commit()
        self._invalidate_vars_cache()

    def delete_var(self, name, tab_idx=0):
        self.cursor.execute("DELETE FROM variables WHERE profile_id=? AND name=? AND tab_idx=?", (self.active_profile_id, name, tab_idx))
        self.conn.commit()
        self._invalidate_vars_cache()

    def get_all_vars(self):
        if self._vars_cache is None:
            self.cursor.execute("SELECT name, type, offset, base_var, tab_idx FROM variables WHERE profile_id=?", (self.active_profile_id,))
            self._vars_cache = self.cursor.fetchall()
        return list(self._vars_cache)

    def get_var_map(self, tab_idx):
        return {
            row[0]: (row[2], row[3], row[1])
            for row in self.get_all_vars()
            if int(row[4]) == int(tab_idx)
        }

    def get_var_type(self, name, tab_idx):
        for row in self.get_all_vars():
            if row[0] == name and int(row[4]) == int(tab_idx):
                return row[1]
        return None

    def replace_root_vars(self, root, tab_idx, records):
        """Replace one expanded root in a single transaction."""
        self.cursor.execute(
            "DELETE FROM variables WHERE profile_id=? AND tab_idx=? AND "
            "(name=? OR substr(name, 1, length(?) + 1)=? || '.' "
            "OR substr(name, 1, length(?) + 1)=? || '[')",
            (self.active_profile_id, tab_idx, root, root, root, root, root),
        )
        self.cursor.executemany(
            "INSERT OR REPLACE INTO variables (profile_id, name, type, offset, base_var, tab_idx) VALUES (?, ?, ?, ?, ?, ?)",
            ((self.active_profile_id, record["path"], record["type"], record["offset"], root, tab_idx) for record in records),
        )
        self.conn.commit()
        self._invalidate_vars_cache()

    def save_config(self, key, value):
        self.cursor.execute("INSERT OR REPLACE INTO config_cache (profile_id, key, value) VALUES (?, ?, ?)", (self.active_profile_id, key, value))
        self.conn.commit()

    def get_config(self, key, default=""):
        self.cursor.execute("SELECT value FROM config_cache WHERE profile_id=? AND key=?", (self.active_profile_id, key))
        row = self.cursor.fetchone()
        return row[0] if row else default

    def save_c_code(self, code):
        self.cursor.execute("INSERT OR REPLACE INTO c_code_cache (profile_id, id, code) VALUES (?, 1, ?)", (self.active_profile_id, code))
        self.conn.commit()

    def get_c_code(self):
        self.cursor.execute("SELECT code FROM c_code_cache WHERE profile_id=? AND id=1", (self.active_profile_id,))
        row = self.cursor.fetchone()
        return row[0] if row else ""

    def get_sample_history(self, variable, session_id=None):
        if session_id is None:
            self.cursor.execute(
                "SELECT session_id FROM sample_history WHERE profile_id=? AND variable=? ORDER BY id DESC LIMIT 1",
                (self.active_profile_id, variable),
            )
            row = self.cursor.fetchone()
            if row is None:
                return []
            session_id = row[0]
        self.cursor.execute(
            "SELECT time_ms, value FROM sample_history "
            "WHERE profile_id=? AND session_id=? AND variable=? ORDER BY time_ms, id",
            (self.active_profile_id, session_id, variable),
        )
        return self.cursor.fetchall()

    def register_raw_recording(self, record):
        """Insert or update the authoritative full-speed raw recording index."""
        self.cursor.execute(
            "INSERT INTO raw_recordings("
            "profile_id, session_id, path, start_time, wall_start, sample_count, "
            "channel_count, target_hz, swd_khz, elf_path, elf_sha256, complete, "
            "gap_samples, dropped_samples, file_size, recorded_at, metadata_json"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                int(record.get("profile_id", self.active_profile_id)),
                str(record.get("session_id", "")),
                str(record.get("path", "")),
                _safe_float(record.get("start_time")),
                _safe_float(record.get("wall_start")),
                int(record.get("sample_count", 0) or 0),
                int(record.get("channel_count", 0) or 0),
                _safe_float(record.get("target_hz")),
                int(record.get("swd_khz", 0) or 0),
                str(record.get("elf_path", "") or ""),
                str(record.get("elf_sha256", "") or ""),
                1 if record.get("complete") else 0,
                int(record.get("gap_samples", 0) or 0),
                int(record.get("dropped_samples", 0) or 0),
                int(record.get("file_size", 0) or 0),
                _safe_float(record.get("recorded_at", time.time())),
                json.dumps(record.get("metadata", {}) or {}, ensure_ascii=False),
            ),
        )
        self.conn.commit()

    def list_raw_recordings(self, session_id=None):
        """Keep distinct files even when several captures share a window session."""
        sql = ("SELECT id, session_id, path, wall_start, sample_count, channel_count, "
               "swd_khz, complete FROM raw_recordings WHERE profile_id=?")
        args = [self.active_profile_id]
        if session_id is not None:
            sql += " AND session_id=?"
            args.append(str(session_id))
        result = self.cursor.execute(sql + " ORDER BY id DESC", args)
        names = [col[0] for col in result.description]
        return [dict(zip(names, row)) for row in result.fetchall()]

    def get_raw_recording(self, session_id, profile_id=None):
        target = self.active_profile_id if profile_id is None else int(profile_id)
        row = self.cursor.execute(
            "SELECT profile_id, session_id, path, start_time, wall_start, sample_count, "
            "channel_count, target_hz, swd_khz, elf_path, elf_sha256, complete, "
            "gap_samples, dropped_samples, file_size, recorded_at, metadata_json "
            "FROM raw_recordings WHERE profile_id=? AND session_id=? "
            "ORDER BY id DESC LIMIT 1",
            (target, str(session_id or "")),
        ).fetchone()
        if row is None:
            return None
        keys = (
            "profile_id", "session_id", "path", "start_time", "wall_start",
            "sample_count", "channel_count", "target_hz", "swd_khz", "elf_path",
            "elf_sha256", "complete", "gap_samples", "dropped_samples",
            "file_size", "recorded_at", "metadata_json",
        )
        record = dict(zip(keys, row))
        record["complete"] = bool(record["complete"])
        return record

    def get_raw_recording_path(self, session_id, profile_id=None):
        record = self.get_raw_recording(session_id, profile_id)
        if not record:
            return ""
        path = str(record.get("path", "") or "")
        return path if path and os.path.isfile(path) else ""

    def latest_raw_recording(self, profile_id=None):
        target = self.active_profile_id if profile_id is None else int(profile_id)
        row = self.cursor.execute(
            "SELECT session_id FROM raw_recordings WHERE profile_id=? "
            "ORDER BY id DESC LIMIT 1",
            (target,),
        ).fetchone()
        if row is None:
            return None
        return self.get_raw_recording(row[0], target)

    def clear_sample_history(self, profile_id=None, vacuum=True):
        """Delete stored waveform history for one profile without touching config."""
        target = self.active_profile_id if profile_id is None else int(profile_id)
        self.cursor.execute(
            "SELECT COUNT(*) FROM sample_history WHERE profile_id=?", (target,)
        )
        removed = int(self.cursor.fetchone()[0])
        self.cursor.execute(
            "DELETE FROM sample_history WHERE profile_id=?", (target,)
        )
        self.conn.commit()
        if vacuum:
            try:
                self.conn.execute("VACUUM")
            except sqlite3.Error:
                pass
        return removed
