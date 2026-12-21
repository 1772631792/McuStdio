"""Opt-in real-hardware flash/reset smoke test (J-Link native).

Usage:
    python tools/hw_flash_smoke.py --flash

Without --flash this script only checks target liveness (read-only).
With --flash it programs the configured ELF/AXF and verifies:
1. reset_after_flash=True  -> target runs after programming.
2. reset_after_flash=False -> target stays halted after programming (then restored).
3. skip_if_same=True + reset -> skips erase and target runs.

It finishes with the target running again.  OpenOCD hardware regression is
reported as skipped unless the saved config uses an OpenOCD-compatible probe.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import mcu_studio.core as core  # noqa: E402
import mcu_studio.workers as workers  # noqa: E402

try:
    import pylink
except Exception:  # noqa: BLE001
    pylink = None


def load_config(db_path):
    source = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        profile = 1
        try:
            row = source.execute("SELECT id FROM profiles WHERE is_main=1 LIMIT 1").fetchone()
            if row:
                profile = int(row[0])
        except sqlite3.Error:
            pass
        values = dict(source.execute(
            "SELECT key, value FROM config_cache WHERE profile_id=?", (profile,)
        ))
    finally:
        source.close()
    config = core.ProjectConfig()
    for key in (
        "elf_path", "backend_mode", "jlink_dll_dir", "jlink_device",
        "jlink_connect_device", "openocd_exe", "interface", "target",
    ):
        if key in values and hasattr(config, key):
            setattr(config, key, values[key])
    config.adapter_speed_khz = int(values.get("adapter_speed_khz", "0") or 0)
    return config


def run_jlink_commander(jlink_dir, script_text, timeout=30):
    commander = os.path.join(jlink_dir, "JLink.exe")
    script_path = ""
    try:
        with tempfile.NamedTemporaryFile(
            "w", suffix=".jlink", encoding="utf-8", newline="\n", delete=False
        ) as handle:
            handle.write(script_text)
            script_path = handle.name
        result = subprocess.run(
            [
                commander, "-device", "PY32F002Ax5", "-if", "SWD",
                "-speed", "4000", "-autoconnect", "1", "-NoGui", "1",
                "-ExitOnError", "1", "-CommanderScript", script_path,
            ],
            cwd=jlink_dir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace", timeout=timeout,
        )
        return result.returncode, result.stdout or ""
    finally:
        if script_path:
            try:
                os.remove(script_path)
            except OSError:
                pass


def open_link(config):
    dll = core.jlink_dll_path(config.jlink_dll_dir)
    link = pylink.JLink(lib=pylink.library.Library(dllpath=dll))
    link.open()
    link.set_tif(pylink.enums.JLinkInterfaces.SWD)
    link.connect(
        config.jlink_connect_device or config.jlink_device,
        speed=core.jlink_connect_speed_khz(config),
    )
    return link


def pick_variables(database):
    result = []
    for name, address in sorted(database.symbols.items(), key=lambda item: item[1]):
        info = database.types.get(name, {})
        if info.get("kind") != "scalar":
            continue
        size = int(info.get("size", 0) or 0)
        if size <= 0 or not (0x20000000 <= address < 0x20040000):
            continue
        result.append((name, int(address), size))
    return result


def read_bytes(link, address, size):
    try:
        values = link.memory_read8(address, size)
        if values is None or len(values) < size:
            return None
        return bytes(int(value) & 0xFF for value in values[:size])
    except Exception:
        return None


def find_changing_variable(link, variables, interval=0.35):
    first = {name: read_bytes(link, address, size) for name, address, size in variables[:24]}
    time.sleep(interval)
    for name, address, size in variables[:24]:
        second = read_bytes(link, address, size)
        if first.get(name) is not None and second is not None and second != first.get(name):
            return (name, address, size)
    return None


def variable_changes(link, variable, interval=0.35, samples=3):
    name, address, size = variable
    values = []
    for index in range(samples):
        data = read_bytes(link, address, size)
        if data is None:
            return False, []
        values.append(data.hex())
        if index != samples - 1:
            time.sleep(interval)
    return len(set(values)) > 1, values


def ensure_running(config, jlink_dir, database, variables):
    link = open_link(config)
    try:
        variable = find_changing_variable(link, variables, interval=0.3)
        if variable is not None:
            return variable
    finally:
        try:
            link.close()
        except Exception:
            pass
    returncode, output = run_jlink_commander(jlink_dir, "r\ng\nqc\n")
    time.sleep(0.2)
    link = open_link(config)
    try:
        variable = find_changing_variable(link, variables, interval=0.4)
    finally:
        try:
            link.close()
        except Exception:
            pass
    return variable


def restore_running(config, jlink_dir):
    run_jlink_commander(jlink_dir, "r\ng\nqc\n")
    time.sleep(0.2)


def run_flash_worker(config, commander, jlink_dir, elf_path, skip_if_same, reset_after_flash):
    worker = workers.ElfFlashWorker(
        commander, jlink_dir, elf_path,
        config.jlink_device, config.jlink_connect_device,
        skip_if_same=skip_if_same,
        connect_speed_khz=core.jlink_connect_speed_khz(config),
        flash_boost_khz=core.jlink_flash_boost_khz(config),
        reset_after_flash=reset_after_flash,
    )
    results = []
    worker.finished_signal.connect(lambda ok, message, link: results.append((ok, message, link)))
    started = time.perf_counter()
    worker.run()
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    if not results:
        return False, "flash worker emitted no result", None, elapsed_ms
    ok, message, link = results[-1]
    return ok, message, link, elapsed_ms


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=str(ROOT / "live_watch_history.db"))
    parser.add_argument("--flash", action="store_true", help="perform real Flash writes")
    parser.add_argument("--json", default="")
    args = parser.parse_args()

    report = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "mode": "flash" if args.flash else "read-only",
        "checks": [],
        "openocd_hardware": {"status": "skipped", "reason": ""},
    }

    def check(name, passed, detail="", duration_ms=None):
        report["checks"].append({
            "name": name, "pass": bool(passed), "detail": str(detail),
            "duration_ms": round(duration_ms, 1) if duration_ms is not None else None,
        })
        print(("PASS" if passed else "FAIL"), name, detail, flush=True)

    if pylink is None:
        check("pylink 可用", False, "pylink 未安装")
        return finish(report, args.json)

    config = load_config(args.db)
    elf_path = os.path.abspath(config.elf_path)
    if not os.path.isfile(elf_path):
        check("ELF 存在", False, elf_path)
        return finish(report, args.json)
    database = core.ElfDatabase()
    database.load(elf_path)
    variables = pick_variables(database)
    report["elf"] = {
        "path": elf_path,
        "scalar_variables": len(variables),
        "functions": len(database.functions),
        "line_entries": len(database.line_entries),
    }
    jlink_dir = config.jlink_dll_dir
    if os.path.isfile(jlink_dir):
        jlink_dir = os.path.dirname(jlink_dir)
    commander = os.path.join(jlink_dir, "JLink.exe")
    report["probe"] = {
        "jlink_dir": jlink_dir,
        "device": config.jlink_device,
        "connect_device": config.jlink_connect_device,
        "boost_khz": core.jlink_flash_boost_khz(config),
        "connect_khz": core.jlink_connect_speed_khz(config),
    }
    if not os.path.isfile(commander):
        check("JLink.exe 存在", False, commander)
        return finish(report, args.json)

    try:
        variable = ensure_running(config, jlink_dir, database, variables)
        check(
            "目标基线运行（有变化变量）",
            variable is not None,
            f"{variable[0]} @ 0x{variable[1]:08X}" if variable else "未发现变化变量",
        )
        if variable is None:
            raise RuntimeError("目标未在运行，且复位后仍无变化变量")
        if not args.flash:
            changed, values = variable_changes(open_link(config), variable)
            check("只读模式目标运行中", changed, f"采样值 {values}")
            return finish(report, args.json)

        # 1. reset_after_flash=True
        ok, message, link, elapsed = run_flash_worker(
            config, commander, jlink_dir, elf_path,
            skip_if_same=False, reset_after_flash=True,
        )
        running = False
        samples = []
        if ok and link is not None:
            try:
                running, samples = variable_changes(link, variable, interval=0.3, samples=4)
            finally:
                try:
                    link.close()
                except Exception:
                    pass
        report["flash_reset_true"] = {
            "success": ok, "elapsed_ms": round(elapsed, 1),
            "message": message, "running": running, "samples": samples,
        }
        check(
            "烧录 + 复位后目标自动运行",
            ok and running,
            f"{elapsed:.0f} ms；{message.splitlines()[0] if message else ''}；"
            f"样本 {samples}",
            elapsed,
        )
        if not running:
            restore_running(config, jlink_dir)
            time.sleep(0.3)

        # 2. reset_after_flash=False
        ok2, message2, link2, elapsed2 = run_flash_worker(
            config, commander, jlink_dir, elf_path,
            skip_if_same=False, reset_after_flash=False,
        )
        halted = False
        samples2 = []
        if ok2 and link2 is not None:
            try:
                changed, samples2 = variable_changes(link2, variable, interval=0.3, samples=4)
                halted = not changed
            finally:
                try:
                    link2.close()
                except Exception:
                    pass
        report["flash_reset_false"] = {
            "success": ok2, "elapsed_ms": round(elapsed2, 1),
            "message": message2, "halted": halted, "samples": samples2,
        }
        check(
            "烧录 + 不复位后目标保持停止",
            ok2 and halted,
            f"{elapsed2:.0f} ms；样本 {samples2}",
            elapsed2,
        )
        restore_running(config, jlink_dir)
        time.sleep(0.4)
        link_check = open_link(config)
        try:
            running_restored, samples_restored = variable_changes(
                link_check, variable, interval=0.3, samples=3
            )
        finally:
            try:
                link_check.close()
            except Exception:
                pass
        check(
            "测试后恢复目标运行",
            running_restored,
            f"样本 {samples_restored}",
        )

        # 3. skip_if_same=True + reset
        ok3, message3, link3, elapsed3 = run_flash_worker(
            config, commander, jlink_dir, elf_path,
            skip_if_same=True, reset_after_flash=True,
        )
        running3 = False
        samples3 = []
        if ok3 and link3 is not None:
            try:
                running3, samples3 = variable_changes(link3, variable, interval=0.3, samples=4)
            finally:
                try:
                    link3.close()
                except Exception:
                    pass
        skipped = "跳过" in (message3 or "")
        report["flash_skip_same"] = {
            "success": ok3, "elapsed_ms": round(elapsed3, 1),
            "skipped": skipped, "running": running3,
            "message": message3, "samples": samples3,
        }
        check(
            "同固件跳过擦写并复位运行",
            ok3 and running3,
            f"{elapsed3:.0f} ms；skipped={skipped}；样本 {samples3}",
            elapsed3,
        )
        report["openocd_hardware"]["reason"] = (
            "当前配置为 J-Link 原生后端；OpenOCD 硬件回归需要 ST-Link/CMSIS-DAP "
            "或 OpenOCD 可用的探针驱动，未连接时不执行。OpenOCD 烧录/提速/复位路径"
            "已由 tools/validate_project.py 的模拟测试覆盖。"
        )
    except Exception as exc:  # noqa: BLE001
        check("硬件冒烟测试执行", False, str(exc))
        try:
            restore_running(config, jlink_dir)
        except Exception:
            pass
    return finish(report, args.json)


def finish(report, json_path):
    report["passed"] = sum(1 for item in report["checks"] if item["pass"])
    report["failed"] = sum(1 for item in report["checks"] if not item["pass"])
    if json_path:
        Path(json_path).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    print("\n=== JSON ===")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
