"""Shared standard-library, Qt, core, worker and spectrum imports."""
import sys
import csv
import json
import socket
import re
import time
import struct
import os
import xml.etree.ElementTree as ET
import bisect
import math
import threading
import html
import numpy as np 

from PyQt6.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout, 
                             QHBoxLayout, QTreeWidget, QTreeWidgetItem, 
                             QPushButton, QComboBox as _QComboBox, QLabel, QLineEdit,
                             QHeaderView, QMenu, QMessageBox as _QMessageBox, QDialog, QFileDialog,
                             QFormLayout, QCheckBox as _QCheckBox, QSplitter, QTextEdit,
                             QRadioButton, QButtonGroup, QTabWidget, QFrame, QTabBar,
                             QStyle, QStyleOptionButton, QProgressBar, QSlider, QScrollArea,
                             QSpinBox, QInputDialog, QAbstractItemView, QGridLayout,
                             QTableWidget, QTableWidgetItem, QGraphicsPathItem)
from PyQt6.QtCore import (QTimer, Qt, QEvent, QObject, pyqtSignal, QVariantAnimation, QMutex,
                          QMutexLocker, QPoint, QPointF, QRectF, QSize, QThread, QEventLoop,
                          QMimeData, QLineF)
from PyQt6.QtGui import (QFont, QFontMetrics, QKeyEvent, QIntValidator, QDoubleValidator, QColor,
                         QAction, QPen, QIcon, QPainter, QPalette, QPainterPath,
                         QPixmap, QRegion, QDrag, QBrush, QImage, QTransform, QPolygonF,
                         QTextDocument)

import pyqtgraph as pg
from pyqtgraph.functions import arrayToQPath

from .. import __version__

from ..core import (
    ElfDatabase,
    FifoLock,
    LiveWatchDB,
    ProjectConfig,
    SampleBuffer,
    connect_openocd_tcl,
    decode_cpuid,
    build_merged_csv_rows,
    default_openocd_executable,
    discover_jlink_directories,
    discover_openocd_executables,
    discover_openocd_configs,
    elf_firmware_fingerprint,
    elf_flash_segments,
    file_sha256,
    format_probe_chip,
    jlink_connect_speed_khz,
    jlink_flash_boost_khz,
    parse_target_voltage,
    infer_scalar_from_type_name,
    jlink_dll_path,
    launch_openocd,
    receive_tcl_response,
    scalar_size,
    stop_managed_openocd,
    type_label,
    validate_openocd_config,
)
from ..workers import (BackendCloseWorker, BackendReconnectWorker, DebuggerDiscoveryWorker,
                      CsvExportPrepareWorker, CsvExportWriteWorker,
                      ElfFlashWorker, ElfParseWorker, HistoryClearWorker, HistoryQueryWorker,
                      HighSpeedSamplingWorker, LowSpeedReadWorker, OpenOcdFlashWorker,
                      SampleHistoryWriter, VariableWriteWorker)
from ..spectrum import (DEFAULT_FFT_SETTINGS, WINDOW_LABELS, analyze_spectrum,
                       normalize_fft_settings, spectrum_display_values)

pg.setConfigOptions(useOpenGL=False, antialias=True)

FIRMWARE_FILE_FILTER = "ELF / AXF 固件 (*.elf *.axf);;所有文件 (*)"

try:
    import pylink
except ImportError:
    pylink = None


def register_runtime_type(owner, info):
    """Keep recursive C++ type graphs out of Qt item data (QVariant)."""
    store = getattr(owner, "_runtime_types", None)
    if not isinstance(store, dict):
        store = {}
        try:
            owner._runtime_types = store
        except Exception:
            return None
    key = id(info)
    store[key] = info
    return key


def runtime_type_by_key(owner, key):
    store = getattr(owner, "_runtime_types", None)
    if not isinstance(store, dict) or key is None:
        return None
    return store.get(key)
