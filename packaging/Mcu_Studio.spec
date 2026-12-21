# -*- mode: python ; coding: utf-8 -*-

import os

project_root = os.path.abspath(os.path.join(SPECPATH, '..'))
entry_script = os.environ.get(
    'MCU_STUDIO_ENTRY_SCRIPT',
    os.path.join(project_root, 'main.py'),
)
icon_file = os.environ.get(
    'MCU_STUDIO_ICON_FILE',
    os.path.join(project_root, 'assets', 'mcu_studio_anime.ico'),
)
icon_png = os.environ.get(
    'MCU_STUDIO_ICON_PNG',
    os.path.join(project_root, 'assets', 'mcu_studio_anime.png'),
)
app_name = os.environ.get('MCU_STUDIO_APP_NAME', 'Mcu_Studio')
onedir_build = os.environ.get('MCU_STUDIO_ONEDIR') == '1'

# pyqtgraph can discover several installed Qt bindings. Pin both common
# selectors before Analysis so PyInstaller's hooks consistently choose PyQt6.
os.environ['PYQTGRAPH_QT_LIB'] = 'PyQt6'
os.environ['QT_API'] = 'pyqt6'

a = Analysis(
    [entry_script],
    pathex=[project_root],
    binaries=[],
    datas=[
        (icon_png, 'assets'),
        (os.path.join(project_root, 'runtime', 'fast_sampler.exe'), 'runtime'),
        (os.path.join(project_root, 'runtime', 'fast_sampler_rs.exe'), 'runtime'),
    ],
    hiddenimports=[
        'pylink', 'elftools', 'mcu_studio.ai_bridge', 'mcu_studio.fast_sampler',
        'mcp', 'mcp.server', 'mcp.tools', 'mcp.bridge_client', 'mcp.configs', 'mcp.cli',
        'mcu_studio.ui_parts.mcp_dialog',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # pyqtgraph can optionally import every installed Qt/scientific binding.
    # This application uses PyQt6 + numpy only; collecting the alternatives
    # adds conflicting runtimes and makes the one-file bundle fragile.
    excludes=[
        'PySide6', 'shiboken6',
        'PyQt5', 'PySide2', 'shiboken2',
        'matplotlib', 'scipy',
        # Recent pyqtgraph imports QtOpenGL helpers during normal startup even
        # when plots use the raster path, so those Qt modules must be present.
        'PyQt6.QtPdf', 'PyQt6.QtTest',
        'pyqtgraph.examples', 'pyqtgraph.console', 'pyqtgraph.jupyter',
        'pyqtgraph.opengl',
    ],
    noarchive=False,
    optimize=1,
)

# Qt 6 on Windows links against the OS-provided ICU ABI.  The build host also
# has Poppler's unrelated ICU 78 on PATH; PyInstaller otherwise collects that
# as generic `icuuc.dll`, and Qt6Core fails with WinError 127 at startup.
a.binaries = [
    entry for entry in a.binaries
    if os.path.basename(entry[0]).lower() != 'icuuc.dll'
    and not os.path.basename(entry[0]).lower().startswith('icudt')
    and os.path.basename(entry[0]).lower() not in {
        'qt6pdf.dll',
        'qpdf.dll', 'qgif.dll', 'qicns.dll', 'qtga.dll',
        'qtiff.dll', 'qwbmp.dll', 'qwebp.dll',
    }
]
# Application strings are Chinese and no QTranslator is installed. Native
# Windows dialogs use the OS language, so bundling every Qt locale is unused.
a.datas = [
    entry for entry in a.datas
    if '/translations/' not in entry[0].replace('\\', '/').lower()
]
pyz = PYZ(a.pure)

exe_options = dict(
    name=app_name,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=[icon_file],
)

if onedir_build:
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        **exe_options,
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.datas,
        strip=False,
        upx=False,
        upx_exclude=[],
        name=app_name,
    )
else:
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.datas,
        [],
        **exe_options,
    )
