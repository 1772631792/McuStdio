"""Build the main.py + mcu_studio package as a single Windows executable."""

from __future__ import annotations

import os
from pathlib import Path
import json
import re
import shutil
import subprocess
import sys
import tempfile


# Change this value to set the generated executable name.
# Do not include the .exe suffix.
APP_NAME = "Mcu_Studio"


PROJECT_ROOT = Path(__file__).resolve().parent
ENTRY_SCRIPT = PROJECT_ROOT / "main.py"
PACKAGE_DIR = PROJECT_ROOT / "mcu_studio"
SPEC_FILE = PROJECT_ROOT / "packaging" / "Mcu_Studio.spec"
ICON_PNG = PROJECT_ROOT / "assets" / "mcu_studio_anime.png"
ICON_FILE = PROJECT_ROOT / "assets" / "mcu_studio_anime.ico"
ARTIFACTS_DIR = PROJECT_ROOT / "artifacts"
BUILD_ROOT = ARTIFACTS_DIR / "build"
DIST_DIR = PROJECT_ROOT / "dist"

REQUIRED_SOURCE_FILES = (
    ENTRY_SCRIPT,
    PACKAGE_DIR / "__init__.py",
    PACKAGE_DIR / "core.py",
    PACKAGE_DIR / "workers.py",
    PACKAGE_DIR / "ui.py",
    # The facade delegates to these packages; a missing one would only surface
    # as a runtime ImportError inside the packaged EXE.
    PACKAGE_DIR / "ai_bridge.py",
    PACKAGE_DIR / "fast_sampler.py",
    PACKAGE_DIR / "history_recording.py",
    PACKAGE_DIR / "ui_parts" / "recording_browser.py",
    PACKAGE_DIR / "ui_parts" / "__init__.py",
    PACKAGE_DIR / "ui_parts" / "window" / "__init__.py",
    PROJECT_ROOT / "mcp" / "__init__.py",
    PROJECT_ROOT / "mcp" / "server.py",
    PROJECT_ROOT / "mcp" / "tools.py",
    PROJECT_ROOT / "mcp" / "bridge_client.py",
    PROJECT_ROOT / "mcp" / "configs.py",
    PROJECT_ROOT / "mcp" / "cli.py",
    PACKAGE_DIR / "native" / "c" / "fast_sampler.c",
    PACKAGE_DIR / "native" / "rust" / "fast_sampler.rs",
    SPEC_FILE,
    ICON_PNG,
    ICON_FILE,
)

OTHER_QT_BINDINGS = (
    "PySide6",
    "shiboken6",
    "PyQt5",
    "PySide2",
    "shiboken2",
)


def validate_app_name(name: str) -> str:
    name = name.strip()
    if not name:
        raise ValueError("APP_NAME cannot be empty")
    if name.lower().endswith(".exe"):
        raise ValueError("APP_NAME must not include the .exe suffix")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", name):
        raise ValueError("APP_NAME may contain only letters, numbers, '.', '_' and '-'")
    return name


def validate_project_layout() -> None:
    """Fail early when the maintained source layout is incomplete."""
    missing = [path.relative_to(PROJECT_ROOT) for path in REQUIRED_SOURCE_FILES if not path.is_file()]
    if missing:
        missing_text = ", ".join(str(path) for path in missing)
        raise FileNotFoundError(f"Missing required project files: {missing_text}")


def validate_output_available(executable: Path) -> None:
    """Report a running/locked previous build before PyInstaller does expensive work."""
    if not executable.exists():
        return
    try:
        with executable.open("ab"):
            pass
    except PermissionError as exc:
        raise RuntimeError(
            f"Cannot replace {executable.name}; close the running packaged application first."
        ) from exc


def _find_tool(env_var: str, executable: str, extra_candidates=()):
    override = os.environ.get(env_var, "").strip()
    if override and os.path.isfile(override):
        return override
    found = shutil.which(executable)
    if found:
        return found
    for candidate in extra_candidates:
        if candidate and os.path.isfile(candidate):
            return candidate
    return None


def _install_native_binary(temp_path: Path, output_path: Path) -> None:
    """Replace output atomically; tolerate a running old sampler locking it."""
    try:
        os.replace(temp_path, output_path)
        return
    except PermissionError:
        backup = output_path.with_name(
            f"{output_path.stem}.old-{os.getpid()}{output_path.suffix}"
        )
        try:
            os.replace(output_path, backup)
        except OSError:
            backup = None
        try:
            os.replace(temp_path, output_path)
        except OSError:
            if backup is not None and not output_path.exists():
                os.replace(backup, output_path)
            raise
        if backup is not None:
            try:
                backup.unlink()
            except OSError:
                pass


def build_native_samplers() -> None:
    """Compile native C and zero-dependency Rust sampler children into runtime/."""
    runtime_dir = PROJECT_ROOT / "runtime"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    c_source = PACKAGE_DIR / "native" / "c" / "fast_sampler.c"
    rust_source = PACKAGE_DIR / "native" / "rust" / "fast_sampler.rs"
    c_output = runtime_dir / "fast_sampler.exe"
    rust_output = runtime_dir / "fast_sampler_rs.exe"

    gcc = _find_tool("MCU_STUDIO_GCC", "gcc", (
        "D:/Environment/mingw64/bin/gcc.exe",
    ))
    if gcc:
        temp_c = runtime_dir / f"fast_sampler.build-{os.getpid()}.exe"
        run_command([
            gcc, "-O2", "-static", "-std=c11", str(c_source),
            "-o", str(temp_c), "-lws2_32", "-lwinmm",
        ], os.environ.copy())
        _install_native_binary(temp_c, c_output)
        print(f"Native C sampler built: {c_output}")
    elif not c_output.is_file():
        raise FileNotFoundError(
            "No gcc found to build runtime/fast_sampler.exe and no prebuilt binary exists"
        )

    rustc = _find_tool("MCU_STUDIO_RUSTC", "rustc", (
        os.path.expanduser("~/.cargo/bin/rustc.exe"),
    ))
    if rustc:
        temp_rs = runtime_dir / f"fast_sampler_rs.build-{os.getpid()}.exe"
        run_command([
            rustc, "--edition", "2021",
            "-C", "opt-level=3", "-C", "lto=fat", "-C", "codegen-units=1",
            "-C", "panic=abort", "-C", "debuginfo=0", "-C", "strip=symbols",
            str(rust_source), "-o", str(temp_rs),
        ], os.environ.copy())
        _install_native_binary(temp_rs, rust_output)
        print(f"Native Rust sampler built: {rust_output}")
    elif not rust_output.is_file():
        raise FileNotFoundError(
            "No rustc found to build runtime/fast_sampler_rs.exe and no prebuilt binary exists"
        )


def run_command(command: list[str], env: dict[str, str]) -> None:
    print("\n>", subprocess.list2cmdline(command), flush=True)
    subprocess.run(command, cwd=PROJECT_ROOT, env=env, check=True)


def inspect_archive(executable: Path, env: dict[str, str]) -> None:
    viewer = shutil.which("pyi-archive_viewer")
    if viewer:
        command = [viewer, "-l", str(executable)]
    else:
        command = [
            sys.executable,
            "-m",
            "PyInstaller.utils.cliutils.archive_viewer",
            "-l",
            str(executable),
        ]

    result = subprocess.run(
        command,
        cwd=PROJECT_ROOT,
        env=env,
        check=True,
        capture_output=True,
        text=True,
        errors="replace",
    )
    archive_listing = result.stdout + result.stderr
    unwanted = [name for name in OTHER_QT_BINDINGS if name.lower() in archive_listing.lower()]
    if unwanted:
        raise RuntimeError(
            "The executable contains another Qt binding: " + ", ".join(unwanted)
        )
    if "PyQt6" not in archive_listing:
        raise RuntimeError("PyQt6 was not found in the packaged executable")


def inspect_onedir(release_dir: Path) -> None:
    """Audit Qt bindings in a PyInstaller one-directory distribution."""
    relative_files = [
        path.relative_to(release_dir).as_posix().casefold()
        for path in release_dir.rglob("*")
        if path.is_file()
    ]
    unwanted = [
        name for name in OTHER_QT_BINDINGS
        if any(name.casefold() in relative_path for relative_path in relative_files)
    ]
    if unwanted:
        raise RuntimeError(
            "The portable directory contains another Qt binding: " + ", ".join(unwanted)
        )
    if not any("/pyqt6/" in f"/{relative_path}" for relative_path in relative_files):
        raise RuntimeError("PyQt6 was not found in the portable directory")


def run_packaged_self_test(executable: Path, env: dict[str, str]) -> None:
    """Make missing frozen imports fail by exit code instead of an error dialog."""
    with tempfile.TemporaryDirectory(prefix="mcu_studio_self_test_") as directory:
        report_path = Path(directory) / "report.json"
        test_env = env.copy()
        test_env["QT_QPA_PLATFORM"] = "offscreen"
        test_env["MCU_STUDIO_DATA_DIR"] = directory
        result = subprocess.run(
            [str(executable), "--self-test", str(report_path)],
            cwd=PROJECT_ROOT,
            env=test_env,
            timeout=90,
        )
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(
                f"Packaged self-test did not produce a valid report (exit {result.returncode})"
            ) from exc
        if result.returncode != 0 or not report.get("ok"):
            raise RuntimeError("Packaged self-test failed:\n" + str(report.get("error") or report))


def main() -> int:
    app_name = validate_app_name(APP_NAME)
    validate_project_layout()
    build_native_samplers()

    executable = DIST_DIR / f"{app_name}.exe"
    validate_output_available(executable)

    env = os.environ.copy()
    env["MCU_STUDIO_APP_NAME"] = app_name
    env["MCU_STUDIO_ENTRY_SCRIPT"] = str(ENTRY_SCRIPT)
    env["MCU_STUDIO_ICON_PNG"] = str(ICON_PNG)
    env["MCU_STUDIO_ICON_FILE"] = str(ICON_FILE)
    env["PYQTGRAPH_QT_LIB"] = "PyQt6"
    env["QT_API"] = "pyqt6"

    work_dir = BUILD_ROOT / app_name
    command = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--workpath",
        str(work_dir),
        "--distpath",
        str(DIST_DIR),
        str(SPEC_FILE),
    ]

    run_command(command, env)
    if not executable.is_file():
        raise FileNotFoundError(f"PyInstaller did not create: {executable}")

    inspect_archive(executable, env)
    run_packaged_self_test(executable, env)
    print(f"\nEntry point: {ENTRY_SCRIPT}")
    print(f"Application icon: {ICON_FILE}")
    print(f"Build succeeded: {executable}")
    print("Qt audit passed: PyQt6 only.")
    print("Packaged startup self-test passed.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, subprocess.CalledProcessError, ValueError) as exc:
        print(f"\nBuild failed: {exc}", file=sys.stderr)
        raise SystemExit(1)
