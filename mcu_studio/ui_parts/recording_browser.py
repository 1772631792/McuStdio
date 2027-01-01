"""Browse independent full-rate captures without changing the live workspace."""

import os
import time
from pathlib import Path

import pyqtgraph as pg
from PyQt6.QtCore import QObject, QRunnable, QThreadPool, QTimer, Qt, pyqtSignal
from PyQt6.QtWidgets import (QComboBox, QDialog, QFileDialog, QHBoxLayout,
                             QLabel, QPushButton, QVBoxLayout)

from ..history_recording import RawHistoryReader


class _Signals(QObject):
    done = pyqtSignal(int, object, str)


class _ReadTask(QRunnable):
    def __init__(self, generation, read):
        super().__init__()
        self.generation = generation
        self.read = read
        self.signals = _Signals()

    def run(self):
        try:
            result = self.read()
        except Exception as exc:
            self.signals.done.emit(self.generation, None, str(exc))
        else:
            self.signals.done.emit(self.generation, result, "")


class RecordingBrowser(QDialog):
    def __init__(self, window):
        super().__init__(window)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle("全速录波历史")
        self.resize(960, 560)
        self.generation = 0
        self.reader = None
        layout = QVBoxLayout(self)
        bar = QHBoxLayout()
        layout.addLayout(bar)
        self.files = QComboBox()
        self.files.setMinimumContentsLength(28)
        self.files.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.channels = QComboBox()
        bar.addWidget(self.files, 2)
        bar.addWidget(self.channels, 1)
        for text, callback in [("打开文件…", self.browse), ("刷新", self.refresh),
                               ("全部", self.overview), ("导出全部 CSV…", self.export)]:
            button = QPushButton(text)
            button.clicked.connect(callback)
            bar.addWidget(button)
            if text.startswith("导出"):
                self.export_button = button
        self.graph = pg.PlotWidget(background="#101924")
        self.graph.showGrid(x=True, y=True, alpha=0.2)
        self.graph.setLabel("bottom", "时间 (ms)")
        self.line = self.graph.plot(pen=pg.mkPen("#52d8ca", width=1.4), connect="finite")
        layout.addWidget(self.graph)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.draw_range)
        self.graph.getViewBox().sigXRangeChanged.connect(self.schedule)
        self.files.currentIndexChanged.connect(self.load)
        self.channels.currentIndexChanged.connect(self.overview)
        self.refresh()

    def refresh(self):
        previous = self.files.currentData()
        self.files.blockSignals(True)
        self.files.clear()
        active = getattr(self.parent(), "_active_raw_recording", None)
        if active:
            for path in reversed(getattr(self.parent().worker, "record_paths", [active["path"]])):
                if os.path.isfile(path):
                    self.files.addItem("当前采样 · " + Path(path).stem[-12:], path)
        for row in self.parent().db.list_raw_recordings():
            date = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(row["wall_start"]))
            flag = "" if row["complete"] else " · 未完整"
            self.files.addItem(
                f"#{row['id']}   {date}   {row['channel_count']} 通道   {row['sample_count']:,} 组{flag}",
                row["path"])
        if previous and self.files.findData(previous) >= 0:
            self.files.setCurrentIndex(self.files.findData(previous))
        self.files.blockSignals(False)
        self.load()

    def browse(self):
        path, _ = QFileDialog.getOpenFileName(self, "打开全速录波", "", "原始录波 (*.mcraw)")
        if path:
            self.open_file(path)

    def open_file(self, path):
        index = self.files.findData(path)
        if index < 0:
            self.files.insertItem(0, Path(path).name, path)
            index = 0
        if self.files.currentIndex() == index:
            self.load()
        else:
            self.files.setCurrentIndex(index)

    def load(self):
        self.generation += 1
        self.timer.stop()
        self.line.clear()
        self.reader = None
        self.channels.clear()
        path = self.files.currentData()
        self.files.setToolTip(path or "")
        self.graph.setTitle("")
        if not path:
            self.status.setText("还没有录波。可以打开已有的 .mcraw 文件。")
            return
        self.status.setText("正在读取录波…")

        def read():
            reader = RawHistoryReader(path)
            return reader, reader.summary(verify_crc=True)
        self.submit(read, self.loaded)

    def submit(self, read, done):
        job = _ReadTask(self.generation, read)
        job.signals.done.connect(done, Qt.ConnectionType.QueuedConnection)
        QThreadPool.globalInstance().start(job)

    def loaded(self, generation, payload, error):
        if generation != self.generation:
            return
        if error or not payload[1]["sample_count"]:
            self.status.setText(error or "暂无完整数据块，请稍后刷新。")
            return
        self.reader, info = payload
        base = self.reader.start_time_epoch()
        self.bounds = ((info["first_time"] - base) * 1000, (info["last_time"] - base) * 1000)
        state = "计数与 CRC 校验通过" if info["verified"] else (
            "旧版文件，CRC 校验通过" if info["complete"] else "正在写入或文件不完整，请核对")
        self.status.setText(f"{info['sample_count']:,} 组    {state}    滚轮缩放，拖动平移")
        self.graph.setTitle(f"{self.reader.header['channel_count']} 通道 · {self.reader.metadata.get('swd_khz', 0)} kHz")
        self.channels.blockSignals(True)
        self.channels.addItems([c["path"] for c in self.reader.channel_defs()])
        self.channels.blockSignals(False)
        self.overview()

    def overview(self):
        if self.reader:
            a, b = self.bounds
            self.graph.setXRange(a, max(a + 0.001, b), padding=0)
            self.graph.enableAutoRange(axis="y")
            self.schedule()

    def schedule(self, *_):
        if self.reader:
            self.generation += 1
            self.timer.start(90)

    def draw_range(self):
        reader = self.reader
        if not reader:
            return
        start, end = self.graph.viewRange()[0]
        variable = self.channels.currentText()
        pixels = max(256, self.graph.width())
        self.submit(lambda: reader.envelope_variable(variable, start, end, pixels, mark_gaps=True), self.drawn)

    def drawn(self, generation, points, error):
        if generation == self.generation:
            if error:
                self.status.setText(error)
            if points:
                self.line.setData(*zip(*points))
            else:
                self.line.clear()

    def export(self):
        reader = self.reader
        if not reader:
            return
        name, _ = QFileDialog.getSaveFileName(self, "导出全部通道", "recording.csv", "CSV (*.csv)")
        if not name:
            return
        if not name.lower().endswith(".csv"):
            self.status.setText("导出文件名需要以 .csv 结尾")
            return
        self.export_button.setEnabled(False)
        self.submit(lambda: reader.export_csv(name), self.exported)

    def exported(self, generation, count, error):
        self.export_button.setEnabled(True)
        self.status.setText(error or f"已导出 {count:,} 组原始数据")
