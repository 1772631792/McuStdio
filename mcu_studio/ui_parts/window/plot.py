"""Waveform/FFT rendering, measurements, cursors and plot context menus."""

from ...history_recording import gap_threshold_ms
from ..common import (
    DEFAULT_FFT_SETTINGS,
    HistoryQueryWorker,
    QAbstractItemView,
    QBrush,
    QColor,
    QDialog,
    QDoubleValidator,
    QEvent,
    QFont,
    QFormLayout,
    QFrame,
    QGraphicsPathItem,
    QGridLayout,
    QHeaderView,
    QHBoxLayout,
    QIcon,
    QImage,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMutexLocker,
    QObject,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPointF,
    QPushButton,
    QRectF,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTimer,
    QTransform,
    QVBoxLayout,
    QWidget,
    Qt,
    SampleBuffer,
    WINDOW_LABELS,
    analyze_spectrum,
    bisect,
    html,
    json,
    math,
    normalize_fft_settings,
    np,
    pg,
    spectrum_display_values,
    time,
)
from ..widgets import (
    QCheckBox,
    QComboBox,
    QMessageBox,
    RoundedMenu,
)


# Nominal EmberProbe-like curve width. WaveformPlot draws each curve as three
# sub-pixel shifted 1px fast-path passes, which looks ~1.7px and avoids Qt's
# slow wide-antialiased-pen stroker.
CURVE_PEN_WIDTH = 1.7
BAND_FILL_ALPHA = 0.28

PLOT_Y_MODE_LABELS = {
    "auto_full": "自动全屏",
    "auto_center": "自动居中",
    "fixed_full": "单次全屏",
    "fixed_center": "单次居中",
    "free": "自由缩放",
}
DEFAULT_PLOT_Y_MODES = ("auto_full", "auto_full", "auto_full")
CURVE_LINE_STYLES = (("solid", "实线"), ("dash", "虚线"), ("dot", "点线"))
CURVE_BASES = (("DEC", "DEC"), ("HEX", "HEX"), ("BIN", "BIN"))
PLOT_UNDO_LIMIT = 20
PLOT_UNDO_GROUP_SECONDS = 0.45


def _format_display_number(value, base="DEC"):
    """Format a displayed (gain-scaled) value in DEC, HEX or BIN."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if not math.isfinite(number):
        return str(number)
    base = str(base or "DEC").upper()
    if base in ("HEX", "BIN"):
        radix = 16 if base == "HEX" else 2
        if abs(number - round(number)) < 1e-9:
            integer = int(round(number))
            if base == "HEX":
                return f"-0x{-integer:X}" if integer < 0 else f"0x{integer:X}"
            return f"-0b{-integer:b}" if integer < 0 else f"0b{integer:b}"
        sign = "-" if number < 0 else ""
        magnitude = abs(number)
        integer = int(magnitude)
        fraction = magnitude - integer
        digits = ""
        alphabet = "0123456789ABCDEF" if radix == 16 else "01"
        for _ in range(4 if radix == 16 else 6):
            fraction *= radix
            digit = int(fraction)
            digits += alphabet[digit]
            fraction -= digit
        prefix = "0x" if radix == 16 else "0b"
        int_text = f"{integer:X}" if radix == 16 else f"{integer:b}"
        return f"{sign}{prefix}{int_text}.{digits.rstrip('0') or '0'}"
    if abs(number - round(number)) < 1e-9 and abs(number) < 1e15:
        return str(int(round(number)))
    return f"{number:.6g}"


class _PlotPaintProbe(QObject):
    """Measure real viewport paint duration for EmberProbe-style pacing."""

    def __init__(self, owner):
        super().__init__(owner)
        self._owner = owner
        self._start = None

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Paint and self._start is None:
            self._start = time.perf_counter()
            QTimer.singleShot(0, self._finish)
        return False

    def _finish(self):
        start = self._start
        if start is None:
            return
        self._start = None
        elapsed = (time.perf_counter() - start) * 1000.0
        owner = self._owner
        previous = getattr(owner, "_plot_paint_ms", 0.0)
        owner._plot_paint_ms = (elapsed if previous <= 0.0
                                else previous + 0.2 * (elapsed - previous))


def _create_plot_curve(plot_widget, pen, name=None, antialias=True):
    """Create a curve on the immediate-mode WaveformPlot canvas."""
    return plot_widget.plot(pen=pen, antialias=antialias, name=name)


def _plot_envelope(x_values, y_values, max_points=4000, fast=False):
    """Reduce a series into stable absolute power-of-two time columns.

    Mirrors EmberProbe's columnBin + envelopeIndices: each column keeps its
    first, minimum, maximum and last sample, and column edges stay on absolute
    multiples of a power-of-two width so scrolling does not shift them.
    """
    x_values = np.asarray(x_values, dtype=np.float64)
    y_values = np.asarray(y_values, dtype=np.float64)
    count = min(x_values.size, y_values.size)
    if count == 0:
        return None
    x_values, y_values = x_values[:count], y_values[:count]
    if not (np.isfinite(x_values).all() and np.isfinite(y_values).all()):
        finite = np.isfinite(x_values) & np.isfinite(y_values)
        x_values, y_values = x_values[finite], y_values[finite]
        count = x_values.size
        if count == 0:
            return None
    column_count = max(1, int(max_points) // 4)
    span = float(x_values[-1] - x_values[0])
    raw_bin = span / column_count if span > 0 else 1.0
    bin_width = 2.0 ** math.ceil(math.log2(raw_bin)) if raw_bin > 0 else 1.0
    while True:
        bin_index = np.floor(x_values * (1.0 / bin_width)).astype(np.int64)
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
    minimum = np.minimum.reduceat(y_values, starts)
    maximum = np.maximum.reduceat(y_values, starts)
    # Always retain the actual extremum indices. Guessing order from the
    # endpoints and using a shared bin centre creates artificial verticals.
    positions = np.arange(count, dtype=np.int64)
    min_index = np.minimum.reduceat(
        np.where(y_values == np.repeat(minimum, lengths), positions, count), starts
    )
    max_index = np.minimum.reduceat(
        np.where(y_values == np.repeat(maximum, lengths), positions, count), starts
    )
    candidates = np.vstack((starts, min_index, max_index, ends)).T
    candidates.sort(axis=1)
    keep = np.ones(candidates.shape, dtype=bool)
    keep[:, 1:] = candidates[:, 1:] != candidates[:, :-1]
    per_column = keep.sum(axis=1)
    point_column = np.repeat(np.arange(starts.size, dtype=np.int64), per_column)
    indices = candidates[keep]
    column_last = np.cumsum(per_column) - 1
    column_first = column_last - per_column + 1
    return (
        x_values[indices], y_values[indices], point_column, column_first,
        column_last, bin_index[starts], minimum, maximum, float(bin_width),
    )


def _mark_raw_gaps(x, y, timestamps, count):
    """Break the display path only. Leave the source buffers and exports intact."""
    if x is None or len(x) < 2:
        return x, y
    delta = np.diff(x)
    if not np.any(delta > 5.0):
        return x, y
    tail = timestamps[max(0, count - 129):count]
    limit = gap_threshold_ms(np.diff(np.asarray(tail, dtype=float)))
    indices = np.flatnonzero(delta > limit)
    if not indices.size:
        return x, y
    return (np.insert(x, indices + 1, x[indices] + delta[indices] * 0.5),
            np.insert(y, indices + 1, np.nan))


def _render_segments(x, y, budget, px_per_y):
    """Never join two captures across a missing/invalid sample."""
    if y is None or not len(y):
        return None
    valid = np.isfinite(y) & np.isfinite(x)
    if valid.all():
        spans = [(0, len(y))]
    else:
        edges = np.flatnonzero(np.diff(valid, prepend=False, append=False))
        spans = zip(edges[::2], edges[1::2])
    xs, ys, bands = [], [], []
    low, high = np.inf, -np.inf
    for start, end in spans:
        env = _plot_envelope(x[start:end], y[start:end],
                             max(8, budget * (end - start) // len(y)))
        if env is None:
            continue
        low = min(low, float(np.min(env[1])))
        high = max(high, float(np.max(env[1])))
        lx, ly, regions = _jitter_band_series(env, px_per_y)
        if xs:
            xs.append([np.nan])
            ys.append([np.nan])
        xs.append(lx)
        ys.append(ly)
        bands.extend(regions)
    if not xs:
        return None
    if len(xs) == 1:
        return xs[0], ys[0], bands, low, high
    return np.concatenate(xs), np.concatenate(ys), bands, low, high


def _jitter_band_series(envelope, px_per_y, min_run=3, trend_radius=3):
    """Split a reduced envelope into trend line + high-frequency bands.

    Port of EmberProbe's jitterBands(): runs of consecutive noisy columns
    (>=2px column range with direction reversals) collapse into a translucent
    min/max band whose line follows a moving-average midpoint. Calm columns,
    isolated spikes and monotonic edges keep the exact envelope.
    Returns (line_x, line_y, bands) where bands are (xs, top, bottom) arrays.
    """
    (x_arr, y_arr, point_column, column_first, column_last,
     column_bin, column_min, column_max, bin_width) = envelope
    columns = column_bin.size
    if columns < min_run or px_per_y <= 0.0 or y_arr.size < 2:
        return x_arr, y_arr, []
    steps = np.sign(np.diff(y_arr))
    up = np.concatenate(([0], np.cumsum(steps > 0)))
    down = np.concatenate(([0], np.cumsum(steps < 0)))
    heights = (column_max - column_min) * px_per_y
    low_index = np.maximum(0, column_first - 1)
    high_index = np.minimum(y_arr.size - 1, column_last + 1)
    has_up = (up[high_index] - up[low_index]) > 0
    has_down = (down[high_index] - down[low_index]) > 0
    noisy = (heights >= 2.0) & has_up & has_down
    if not noisy.any():
        return x_arr, y_arr, []
    index = 1
    while index < columns:
        if noisy[index] or not noisy[index - 1]:
            index += 1
            continue
        end = index
        while end < columns and not noisy[end]:
            end += 1
        contiguous = (end < columns and noisy[end]
                      and column_bin[end] - column_bin[index - 1] == end - index + 1)
        if contiguous and end - index <= 2:
            noisy[index:end] = True
        index = max(end, index + 1)
    in_band = np.zeros(columns, dtype=bool)
    trend_values = np.zeros(columns, dtype=np.float64)
    centers = (column_bin.astype(np.float64) + 0.5) * bin_width
    bands = []
    index = 0
    while index < columns:
        if not noisy[index]:
            index += 1
            continue
        end = index + 1
        while end < columns and noisy[end] and column_bin[end] == column_bin[end - 1] + 1:
            end += 1
        if end - index >= min_run:
            in_band[index:end] = True
            midpoints = (column_min[index:end] + column_max[index:end]) * 0.5
            size = end - index
            cumulative = np.concatenate(([0.0], np.cumsum(midpoints)))
            offsets = np.arange(size)
            left = np.maximum(0, offsets - trend_radius)
            right = np.minimum(size - 1, offsets + trend_radius)
            trend_values[index:end] = (
                (cumulative[right + 1] - cumulative[left]) / (right - left + 1)
            )
            bands.append((
                centers[index:end].copy(),
                column_max[index:end].copy(),
                column_min[index:end].copy(),
            ))
        index = end
    if not bands:
        return x_arr, y_arr, []
    point_bin = column_bin[point_column]
    keep = ~in_band[point_column]
    line_x = x_arr[keep]
    line_y = y_arr[keep]
    band_columns = np.flatnonzero(in_band)
    if band_columns.size:
        kept_key = (point_column[keep]
                    + (line_x - point_bin[keep] * bin_width) / bin_width)
        band_key = band_columns.astype(np.float64) + 0.5
        keys = np.concatenate((kept_key, band_key))
        order = np.argsort(keys, kind="stable")
        line_x = np.concatenate((line_x, centers[band_columns]))[order]
        line_y = np.concatenate((line_y, trend_values[band_columns]))[order]
    return line_x, line_y, bands


def compute_interval_statistics(values):
    """Mean/variance/extremes for one variable inside the selected interval."""
    array = np.asarray(values, dtype=float)
    if array.size == 0:
        return {}
    maximum = float(np.max(array))
    minimum = float(np.min(array))
    return {
        "count": int(array.size),
        "mean": float(np.mean(array)),
        "std": float(np.std(array)),
        "variance": float(np.var(array)),
        "min": minimum,
        "max": maximum,
        "peak_to_peak": maximum - minimum,
        "first": float(array[0]),
        "last": float(array[-1]),
    }


def compute_step_response_metrics(times, values, step_from, step_to):
    """Classic step-response numbers from a sampled segment.

    ``step_from`` / ``step_to`` are user-supplied set values.  Rising and
    falling steps both work because progress is normalised with the signed
    amplitude.  Returns ``None`` when the segment is too short or the set
    values are identical.
    """
    stamps = np.asarray(times, dtype=float)
    samples = np.asarray(values, dtype=float)
    if stamps.size < 2 or samples.size != stamps.size:
        return None
    amplitude = float(step_to) - float(step_from)
    if not np.isfinite(amplitude) or abs(amplitude) < 1e-12:
        return None
    progress = (samples - float(step_from)) / amplitude
    start = float(stamps[0])

    def crossing(threshold):
        hits = np.flatnonzero(progress >= threshold)
        return float(stamps[int(hits[0])]) - start if hits.size else None

    delay_time = crossing(0.5)
    t10 = crossing(0.1)
    t90 = crossing(0.9)
    rise_time = (t90 - t10) if (t10 is not None and t90 is not None) else None

    peak_index = int(np.argmax(progress))
    peak_time = float(stamps[peak_index]) - start
    overshoot = max(0.0, (float(progress[peak_index]) - 1.0) * 100.0)

    out_of_band = np.flatnonzero(np.abs(progress - 1.0) > 0.02)
    if out_of_band.size == 0:
        settling_time = 0.0
    elif int(out_of_band[-1]) >= samples.size - 1:
        settling_time = None
    else:
        settling_time = float(stamps[int(out_of_band[-1]) + 1]) - start

    tail_size = max(1, samples.size // 10)
    steady_state = float(np.mean(samples[-tail_size:]))
    return {
        "rise_time_ms": rise_time,
        "delay_time_ms": delay_time,
        "peak_time_ms": peak_time,
        "overshoot_pct": overshoot,
        "settling_time_ms": settling_time,
        "steady_state": steady_state,
        "steady_error": steady_state - float(step_to),
        "peak_value": float(np.max(samples)),
        "min_value": float(np.min(samples)),
    }


class _WindowPlotMixin:
    # ---- curve display style (base / gain / line) -----------------------
    def _curve_display(self, path):
        settings = getattr(self, "curve_display_settings", None)
        if not isinstance(settings, dict):
            settings = {}
            self.curve_display_settings = settings
        cached = settings.get(path)
        if cached is not None:
            return cached
        base = str(self.db.get_config(f"curve_base:{path}", "DEC") or "DEC").upper()
        if base not in ("DEC", "HEX", "BIN"):
            base = "DEC"
        try:
            gain = float(self.db.get_config(f"curve_gain:{path}", "1"))
            if not math.isfinite(gain) or abs(gain) > 1e12:
                gain = 1.0
        except (TypeError, ValueError):
            gain = 1.0
        line = str(self.db.get_config(f"curve_line_style:{path}", "solid") or "solid").lower()
        if line not in ("solid", "dash", "dot"):
            line = "solid"
        cached = {"base": base, "gain": gain, "line": line}
        settings[path] = cached
        return cached

    def _curve_pen(self, path):
        style_name = self._curve_display(path)["line"]
        style = {
            "solid": Qt.PenStyle.SolidLine,
            "dash": Qt.PenStyle.DashLine,
            "dot": Qt.PenStyle.DotLine,
        }.get(style_name, Qt.PenStyle.SolidLine)
        pen = QPen(QColor(self._curve_color(path)), CURVE_PEN_WIDTH, style)
        pen.setCosmetic(True)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        if style_name == "dash":
            pen.setDashPattern([3.0, 2.0])
        elif style_name == "dot":
            pen.setDashPattern([1.0, 1.8])
        return pen

    def _curve_scaled_value(self, path, raw_value):
        return float(raw_value) * float(self._curve_display(path)["gain"])

    def _curve_draw_value(self, plot_idx, path, raw_value):
        scaled = self._curve_scaled_value(path, raw_value)
        if not getattr(self, "plot_normalize_enabled", False):
            return scaled
        bounds = getattr(self, "_plot_normalization_bounds", None)
        if isinstance(bounds, list) and 0 <= plot_idx < len(bounds):
            lo, hi = bounds[plot_idx].get(path, (None, None))
            if lo is not None and hi is not None:
                if hi > lo:
                    return (scaled - lo) / (hi - lo)
                return 0.5
        return 0.5

    def _curve_value_from_draw(self, plot_idx, path, draw_value):
        """Recover gain-scaled raw value from a plotted Y coordinate."""
        value = float(draw_value)
        if not getattr(self, "plot_normalize_enabled", False):
            return value
        bounds = getattr(self, "_plot_normalization_bounds", None)
        if isinstance(bounds, list) and 0 <= plot_idx < len(bounds):
            lo, hi = bounds[plot_idx].get(path, (None, None))
            if lo is not None and hi is not None:
                if hi > lo:
                    return float(lo) + value * (float(hi) - float(lo))
                return float(lo)
        return value

    def _format_curve_display(self, path, display_value):
        return _format_display_number(display_value, self._curve_display(path)["base"])

    def set_curve_base(self, path, base):
        base = str(base or "").upper()
        if base not in ("DEC", "HEX", "BIN"):
            return
        self._curve_display(path)["base"] = base
        self.db.save_config(f"curve_base:{path}", base)
        self.hover_last_point = [None, None, None]
        for overlay in getattr(self, "hover_labels", []):
            overlay.setVisible(False)
        for plot_idx in range(3):
            if self.measurement_points[plot_idx]:
                self._render_measurement(plot_idx)
        if hasattr(self, "lbl_status_text"):
            self.lbl_status_text.setText(f"{path} 波形显示进制：{base}")

    def set_curve_gain(self, path, gain):
        try:
            value = float(gain)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(value) or abs(value) > 1e12:
            return False
        self._curve_display(path)["gain"] = value
        self.db.save_config(f"curve_gain:{path}", f"{value:g}")
        self.hover_last_point = [None, None, None]
        self.clear_measurements()
        if hasattr(self, "lbl_status_text"):
            self.lbl_status_text.setText(f"{path} 波形临时增益：×{value:g}（原始采样和导出不变）")
        self.update_plot_canvas(force=True)
        return True

    def _prompt_curve_gain(self, path):
        current = float(self._curve_display(path)["gain"])
        value, ok = QInputDialog.getDouble(
            self,
            "波形临时增益",
            f"{path} 的临时增益倍数（只影响当前波形显示与读数，不改采样和 CSV 导出）：",
            current,
            -1e6,
            1e6,
            3,
        )
        if ok:
            self.set_curve_gain(path, value)

    def set_curve_line_style(self, path, style):
        style = str(style or "").lower()
        if style not in ("solid", "dash", "dot"):
            return
        self._curve_display(path)["line"] = style
        self.db.save_config(f"curve_line_style:{path}", style)
        pen = self._curve_pen(path)
        for curves in self.plot_curves_dict:
            curve = curves.get(path)
            if curve is not None:
                curve.setPen(pen)
        if hasattr(self, "lbl_status_text"):
            label = dict(CURVE_LINE_STYLES).get(style, style)
            self.lbl_status_text.setText(f"{path} 曲线线型：{label}")

    # ---- Y fit modes (single/auto, center/full) --------------------------
    def _ensure_plot_y_modes(self):
        modes = getattr(self, "plot_y_modes", None)
        if not isinstance(modes, list) or len(modes) != 3:
            modes = list(DEFAULT_PLOT_Y_MODES)
            self.plot_y_modes = modes
        for idx in range(3):
            if modes[idx] not in PLOT_Y_MODE_LABELS:
                modes[idx] = "auto_full"
        return modes

    def _plot_y_mode(self, plot_idx):
        return self._ensure_plot_y_modes()[int(plot_idx)]

    def _fit_plot_y_range(self, low, high, center=False):
        try:
            low = float(low)
            high = float(high)
        except (TypeError, ValueError):
            return None
        if not (math.isfinite(low) and math.isfinite(high)):
            return None
        if high < low:
            low, high = high, low
        span = high - low
        if span <= 0:
            padding = max(abs(low) * 0.1, 1.0)
            return low - padding, high + padding
        if center:
            middle = (low + high) * 0.5
            return middle - span, middle + span
        return self._padded_y_range(low, high)

    def _current_plot_x_range(self, plot_idx):
        try:
            ranges = self.plot_widgets[plot_idx].getViewBox().viewRange()
            return float(ranges[0][0]), float(ranges[0][1])
        except (AttributeError, IndexError, TypeError, ValueError, RuntimeError):
            state = self._plot_view_state(plot_idx)
            span = max(1.0, float(state.get("span", self.max_display_duration_ms)))
            if state.get("follow", True):
                max_x = self._plot_data_max_ms(plot_idx)
                if max_x is None:
                    max_x = span
                return max_x - span, max_x
            end = state.get("end")
            max_x = float(end) if end is not None else span
            return max_x - span, max_x

    def _visible_curve_bounds(self, plot_idx, x0, x1):
        pw = self.plot_widgets[plot_idx]
        low = math.inf
        high = -math.inf
        for curve in getattr(pw, "_curves", []):
            if not getattr(curve, "visible", True):
                continue
            x = getattr(curve, "x", None)
            y = getattr(curve, "y", None)
            if x is None or y is None or len(x) == 0 or len(y) == 0:
                continue
            try:
                x_arr = np.asarray(x, dtype=float)
                y_arr = np.asarray(y, dtype=float)
                count = min(x_arr.size, y_arr.size)
                if count:
                    x_arr = x_arr[:count]
                    y_arr = y_arr[:count]
                    mask = (x_arr >= x0 - 1e-9) & (x_arr <= x1 + 1e-9) & np.isfinite(y_arr)
                    if mask.any():
                        low = min(low, float(np.min(y_arr[mask])))
                        high = max(high, float(np.max(y_arr[mask])))
                for xs, top, bottom in getattr(curve, "bands", []):
                    if xs is None or len(xs) == 0:
                        continue
                    xs_arr = np.asarray(xs, dtype=float)
                    band_mask = (xs_arr >= x0 - 1e-9) & (xs_arr <= x1 + 1e-9)
                    if not band_mask.any():
                        continue
                    for values in (top, bottom):
                        if values is None:
                            continue
                        arr = np.asarray(values, dtype=float)
                        if arr.size != xs_arr.size:
                            continue
                        selected = arr[band_mask]
                        selected = selected[np.isfinite(selected)]
                        if selected.size:
                            low = min(low, float(np.min(selected)))
                            high = max(high, float(np.max(selected)))
            except (TypeError, ValueError, IndexError, RuntimeError):
                continue
        if math.isfinite(low) and math.isfinite(high) and low <= high:
            return low, high
        return self._memory_bounds_for_plot(plot_idx, x0, x1)

    def _memory_bounds_for_plot(self, plot_idx, x0, x1):
        """Fallback fit source for hidden or not-yet-rendered plots."""
        normalizing = bool(getattr(self, "plot_normalize_enabled", False))
        samples = []
        with QMutexLocker(self.buffer_mutex):
            ch_paths = list(getattr(self, "ch_paths", []))
            for path in self.plot_active_paths[plot_idx]:
                try:
                    channel_idx = ch_paths.index(path)
                except ValueError:
                    continue
                timestamps = self.ch_time_stamps[channel_idx]
                values = self.ch_buffers[channel_idx]
                count = min(len(timestamps), len(values))
                if count <= 0:
                    continue
                start = self._plot_find_start(timestamps, x0, count)
                end = self._plot_find_end(timestamps, x1, count)
                if end <= start:
                    continue
                try:
                    array = np.asarray(values[start:end], dtype=float).copy()
                except (TypeError, ValueError):
                    continue
                if array.size:
                    samples.append((path, array))
        low = math.inf
        high = -math.inf
        for path, array in samples:
            finite = array[np.isfinite(array)]
            if not finite.size:
                continue
            gain = float(self._curve_display(path)["gain"])
            if abs(gain - 1.0) > 1e-15:
                finite = finite * gain
            if normalizing:
                n_lo = float(np.min(finite))
                n_hi = float(np.max(finite))
                if n_hi > n_lo:
                    finite = (finite - n_lo) / (n_hi - n_lo)
                else:
                    finite = np.full(finite.size, 0.5)
            low = min(low, float(np.min(finite)))
            high = max(high, float(np.max(finite)))
        if math.isfinite(low) and math.isfinite(high) and low <= high:
            return low, high
        return None

    def _apply_plot_y_range_guarded(self, plot_idx, lower, upper):
        pw = self.plot_widgets[plot_idx]
        self._plot_range_guard = getattr(self, "_plot_range_guard", 0) + 1
        try:
            if hasattr(pw, "set_auto_y_enabled"):
                pw.set_auto_y_enabled(False)
            pw.setYRange(lower, upper, padding=0)
        finally:
            self._plot_range_guard = max(0, getattr(self, "_plot_range_guard", 1) - 1)

    def _apply_plot_auto_y_guarded(self, plot_idx, lower, upper, enabled=True):
        pw = self.plot_widgets[plot_idx]
        self._plot_range_guard = getattr(self, "_plot_range_guard", 0) + 1
        try:
            if hasattr(pw, "set_auto_y_enabled"):
                pw.set_auto_y_enabled(bool(enabled))
            pw.set_auto_y_range(lower, upper)
        finally:
            self._plot_range_guard = max(0, getattr(self, "_plot_range_guard", 1) - 1)

    def apply_plot_y_adapt(self, plot_idx, center=False, auto=False, record_undo=True, refresh=True):
        plot_idx = int(plot_idx)
        if not 0 <= plot_idx < 3 or self.plot_modes[plot_idx] != "time":
            return False
        pw = self.plot_widgets[plot_idx]
        x0, x1 = self._current_plot_x_range(plot_idx)
        bounds = self._visible_curve_bounds(plot_idx, x0, x1)
        if bounds is None:
            return False
        mode = ("auto_" if auto else "fixed_") + ("center" if center else "full")
        if record_undo:
            self._push_plot_undo(
                plot_idx, snapshot=self._snapshot_plot_view(plot_idx), continuous=False
            )
        desired = self._fit_plot_y_range(bounds[0], bounds[1], center=bool(center))
        if desired is None:
            return False
        y_lower, y_upper = desired
        self._ensure_plot_y_modes()[plot_idx] = mode
        if auto:
            self.canvas_fixed_ranges[plot_idx] = None
            self._apply_plot_auto_y_guarded(plot_idx, y_lower, y_upper, enabled=True)
        else:
            self.canvas_fixed_ranges[plot_idx] = (x0, x1, y_lower, y_upper)
            self._apply_plot_y_range_guarded(plot_idx, y_lower, y_upper)
        self.active_plot_idx = plot_idx
        self._clear_plot_view_render_key(plot_idx)
        self._remember_plot_snapshot(plot_idx)
        if refresh:
            self._refresh_plot_status()
            self.schedule_workspace_save()
            self.update_plot_canvas(force=True)
        return True

    # ---- undo stack / snapshots -----------------------------------------
    def _ensure_plot_undo_state(self):
        stacks = getattr(self, "plot_undo_stacks", None)
        if not isinstance(stacks, list) or len(stacks) != 3:
            stacks = [[], [], []]
            self.plot_undo_stacks = stacks
        times = getattr(self, "plot_undo_last_time", None)
        if not isinstance(times, list) or len(times) != 3:
            times = [-999.0, -999.0, -999.0]
            self.plot_undo_last_time = times
        snapshots = getattr(self, "plot_last_view_snapshots", None)
        if not isinstance(snapshots, list) or len(snapshots) != 3:
            snapshots = [None, None, None]
            self.plot_last_view_snapshots = snapshots
        return stacks, times, snapshots

    def _snapshot_plot_view(self, plot_idx):
        pw = self.plot_widgets[plot_idx]
        state = self._plot_view_state(plot_idx)
        try:
            ranges = pw.getViewBox().viewRange()
            x_range = (float(ranges[0][0]), float(ranges[0][1]))
            y_range = (float(ranges[1][0]), float(ranges[1][1]))
        except (AttributeError, IndexError, TypeError, ValueError, RuntimeError):
            x_range = None
            y_range = None
        return {
            "view": {
                "span": max(1.0, float(state.get("span", self.max_display_duration_ms))),
                "follow": bool(state.get("follow", True)),
                "end": state.get("end"),
                "all_history": bool(state.get("all_history", False)),
            },
            "x_range": x_range,
            "y_range": y_range,
            "fixed": self.canvas_fixed_ranges[plot_idx],
            "y_mode": self._plot_y_mode(plot_idx),
            "y_auto": bool(pw.auto_y_enabled()) if hasattr(pw, "auto_y_enabled") else False,
        }

    def _remember_plot_snapshot(self, plot_idx):
        _, _, snapshots = self._ensure_plot_undo_state()
        try:
            snapshots[plot_idx] = self._snapshot_plot_view(plot_idx)
        except Exception:  # noqa: BLE001
            pass

    def _push_plot_undo(self, plot_idx, snapshot=None, continuous=False):
        if getattr(self, "_plot_undo_restoring", False):
            return
        stacks, times, snapshots = self._ensure_plot_undo_state()
        plot_idx = int(plot_idx)
        if not 0 <= plot_idx < 3:
            return
        if snapshot is None:
            snapshot = snapshots[plot_idx]
        if snapshot is None:
            return
        now = time.monotonic()
        if continuous and (now - times[plot_idx]) < PLOT_UNDO_GROUP_SECONDS:
            times[plot_idx] = now
            return
        stack = stacks[plot_idx]
        if not stack or stack[-1] != snapshot:
            stack.append(snapshot)
            if len(stack) > PLOT_UNDO_LIMIT:
                del stack[:-PLOT_UNDO_LIMIT]
        times[plot_idx] = now if continuous else -999.0

    def _clear_plot_undo(self):
        stacks, times, _snapshots = self._ensure_plot_undo_state()
        for idx in range(3):
            stacks[idx] = []
            times[idx] = -999.0

    def undo_plot_view(self, plot_idx=None):
        stacks, _times, _snapshots = self._ensure_plot_undo_state()
        idx = int(self.active_plot_idx if plot_idx is None else plot_idx)
        if not 0 <= idx < 3 or not stacks[idx]:
            if hasattr(self, "lbl_status_text"):
                self.lbl_status_text.setText("撤销：没有可恢复的波形视图")
            return False
        snapshot = stacks[idx].pop()
        times = getattr(self, "plot_undo_last_time", None)
        if isinstance(times, list) and len(times) == 3:
            times[idx] = -999.0
        self._plot_undo_restoring = True
        try:
            state = self._plot_view_state(idx)
            view = snapshot.get("view") or {}
            state["span"] = max(1.0, float(view.get("span", self.max_display_duration_ms)))
            state["follow"] = bool(view.get("follow", True))
            state["end"] = view.get("end")
            state["all_history"] = bool(view.get("all_history", False))
            self.canvas_fixed_ranges[idx] = snapshot.get("fixed")
            self._ensure_plot_y_modes()[idx] = snapshot.get("y_mode", "auto_full")
            pw = self.plot_widgets[idx]
            if hasattr(pw, "set_view_ranges"):
                pw.set_view_ranges(
                    None,
                    snapshot.get("y_range"),
                    snapshot.get("y_auto"),
                )
            if state["follow"]:
                clocks = getattr(self, "_plot_follow_clocks", None)
                if isinstance(clocks, list) and len(clocks) == 3:
                    clocks[idx] = None
            self._clear_plot_view_render_key(idx)
            self._schedule_plot_history(idx)
        finally:
            self._plot_undo_restoring = False
        self.active_plot_idx = idx
        self._refresh_plot_status()
        if hasattr(self, "lbl_status_text"):
            self.lbl_status_text.setText(f"已撤销 CH{idx + 1} 上一视图")
        self.update_plot_canvas(force=True)
        self._remember_plot_snapshot(idx)
        return True

    # ---- normalization ---------------------------------------------------
    def toggle_plot_normalization(self, checked=None):
        current = bool(getattr(self, "plot_normalize_enabled", False))
        enabled = (not current) if checked is None else bool(checked)
        if enabled == current:
            button = getattr(self, "btn_normalize", None)
            if button is not None:
                button.blockSignals(True)
                button.setChecked(enabled)
                button.blockSignals(False)
            return
        saved = getattr(self, "_plot_normalize_saved", None)
        if not isinstance(saved, list) or len(saved) != 3:
            saved = [None, None, None]
            self._plot_normalize_saved = saved
        if enabled:
            for idx in range(3):
                pw = self.plot_widgets[idx]
                try:
                    y_range = pw.getViewBox().viewRange()[1]
                    y_range = (float(y_range[0]), float(y_range[1]))
                except (AttributeError, IndexError, TypeError, ValueError, RuntimeError):
                    y_range = (0.0, 1.0)
                saved[idx] = {
                    "y_range": y_range,
                    "y_auto": bool(pw.auto_y_enabled()) if hasattr(pw, "auto_y_enabled") else False,
                    "mode": self._plot_y_mode(idx),
                    "fixed": self.canvas_fixed_ranges[idx],
                }
                self._ensure_plot_y_modes()[idx] = "auto_full"
                self.canvas_fixed_ranges[idx] = None
                if hasattr(pw, "set_auto_y_enabled"):
                    pw.set_auto_y_enabled(True)
            self._plot_normalization_bounds = [{}, {}, {}]
        else:
            for idx in range(3):
                item = saved[idx]
                pw = self.plot_widgets[idx]
                if isinstance(item, dict):
                    self._ensure_plot_y_modes()[idx] = item.get("mode", "auto_full")
                    self.canvas_fixed_ranges[idx] = item.get("fixed")
                    if hasattr(pw, "set_view_ranges"):
                        pw.set_view_ranges(None, item.get("y_range"), item.get("y_auto"))
                else:
                    self._ensure_plot_y_modes()[idx] = "auto_full"
                    self.canvas_fixed_ranges[idx] = None
            self._plot_normalization_bounds = [{}, {}, {}]
        self.plot_normalize_enabled = enabled
        button = getattr(self, "btn_normalize", None)
        if button is not None:
            button.blockSignals(True)
            button.setChecked(enabled)
            button.blockSignals(False)
        self._clear_plot_undo()
        self.hover_last_point = [None, None, None]
        for overlay in getattr(self, "hover_labels", []):
            overlay.setVisible(False)
        self.clear_measurements()
        for idx in range(3):
            self._clear_plot_view_render_key(idx)
        if hasattr(self, "lbl_status_text"):
            self.lbl_status_text.setText(
                "波形显示：已开启归一化（按当前可见范围映射到 0~1）"
                if enabled else "波形显示：已恢复原始数值"
            )
        self._refresh_plot_status()
        self.schedule_workspace_save()
        self.update_plot_canvas(force=True)

    def _refresh_plot_status(self):
        label = getattr(self, "lbl_plot_state", None)
        if label is None:
            return
        idx = int(getattr(self, "active_plot_idx", 0) or 0)
        if not 0 <= idx < 3:
            idx = 0
        state = self._plot_view_state(idx)
        if getattr(self, "is_frozen", False):
            view_name = "冻结"
        elif state.get("follow", True):
            view_name = "跟随"
        else:
            view_name = "历史"
        parts = [view_name]
        if getattr(self, "plot_normalize_enabled", False):
            parts.append("归一化")
        parts.append(PLOT_Y_MODE_LABELS.get(self._plot_y_mode(idx), "自动全屏"))
        label.setText(" · ".join(parts))
        label.setToolTip(
            f"当前活动视图 CH{idx + 1}。右键波形可切换单次/自动居中或全屏适配；"
            "Ctrl+Z 撤销上一视图（最多 20 步）。"
        )

    def toggle_freeze(self):
        self.is_frozen = not self.is_frozen
        self.btn_freeze.setChecked(self.is_frozen)
        if self.is_frozen:
            self.btn_freeze.setText("继续")
        else:
            self.btn_freeze.setText("暂停")
            for index in range(3):
                self._plot_view_state(index).update(follow=True, end=None)
            self._plot_follow_clocks = [None] * 3
            if self.measurement_mode:
                self.measurement_mode = False
                self.btn_measure.setChecked(False)
                self.btn_measure.setText("测量")
                self.btn_measure.setToolTip(
                    "进入两点测量模式（不自动暂停，可用空格先暂停）；依次点击两个采样点显示横轴与纵轴差值"
                )
                self.clear_measurements()
            for i in range(3):
                if self.v_lines[i]: self.v_lines[i].setVisible(False)
                if self.h_lines[i]: self.h_lines[i].setVisible(False)
                if self.hover_dots[i]: self.hover_dots[i].setVisible(False)
                if self.hover_labels[i]: self.hover_labels[i].setVisible(False)
        self._clear_plot_undo()
        for idx in range(3):
            self._remember_plot_snapshot(idx)
        self._refresh_plot_status()

    @staticmethod
    def _padded_y_range(y_min, y_max):
        y_span = float(y_max) - float(y_min)
        if not np.isfinite(y_span) or y_span <= 0:
            padding = max(abs(float(y_min)) * 0.1, 1.0)
        else:
            padding = max(y_span * 0.08, abs(float(y_min)) * 0.02, 0.01)
        return float(y_min) - padding, float(y_max) + padding

    def toggle_measurement_mode(self, enabled):
        """Enter/leave two-point delta measurement without changing pause state."""
        self.measurement_mode = bool(enabled)
        self.btn_measure.setChecked(self.measurement_mode)
        self.clear_measurements()
        if self.measurement_mode:
            for plot_idx in range(3):
                self.v_lines[plot_idx].setVisible(False)
                self.h_lines[plot_idx].setVisible(False)
                self.hover_dots[plot_idx].setVisible(False)
                self.hover_labels[plot_idx].setVisible(False)
            self.btn_measure.setText("测量中")
            self.btn_measure.setToolTip(
                "在曲线上依次点击两个采样点（建议先按空格暂停）；第三次点击开始下一次测量"
            )
            self.lbl_measurement_result.setText("测量：请点击第一个采样点")
            self.lbl_measurement_result.setToolTip(
                "测量模式已开启：在波形上依次点击两个采样点；空格暂停/继续不会自动触发。"
            )
        else:
            self.btn_measure.setText("测量")
            self.btn_measure.setToolTip(
                "进入两点测量模式（不自动暂停，可用空格先暂停）；依次点击两个采样点显示横轴与纵轴差值"
            )
            self.lbl_measurement_result.setText("测量：未开启")
            self.lbl_measurement_result.setToolTip("")

    def clear_measurements(self):
        self.measurement_points = [[], [], []]
        for line in getattr(self, "measurement_lines", []):
            line.setData([], [])
        for dots in getattr(self, "measurement_dots", []):
            dots.setData([], [])
            dots.setVisible(False)
        if hasattr(self, "lbl_measurement_result"):
            self.lbl_measurement_result.setText(
                "测量：请点击第一个采样点" if self.measurement_mode else "测量：未开启"
            )
        self._refresh_measurement_detail()

    def _nearest_visible_sample(self, plot_idx, scene_pos, max_distance=34.0):
        """Return the visible sample closest to a scene click in screen pixels."""
        pw = self.plot_widgets[plot_idx]
        view_box = pw.getViewBox()
        x_mouse = view_box.mapSceneToView(scene_pos).x()
        candidates_to_map = []
        with QMutexLocker(self.buffer_mutex):
            for path in self.plot_active_paths[plot_idx]:
                try:
                    channel_idx = self.ch_paths.index(path)
                except ValueError:
                    continue
                timestamps = self.ch_time_stamps[channel_idx]
                values = self.ch_buffers[channel_idx]
                count = min(len(timestamps), len(values))
                if not count:
                    continue
                index = bisect.bisect_left(timestamps, x_mouse, 0, count)
                candidates = {max(0, min(count - 1, index)), max(0, min(count - 1, index - 1))}
                for candidate in candidates:
                    x_value = float(timestamps[candidate])
                    raw_value = float(values[candidate])
                    if not np.isfinite(x_value) or not np.isfinite(raw_value):
                        continue
                    draw_value = self._curve_draw_value(plot_idx, path, raw_value)
                    if not np.isfinite(draw_value):
                        continue
                    candidates_to_map.append((x_value, draw_value, plot_idx, path))
        best = None
        best_distance_sq = float(max_distance) ** 2
        for candidate in candidates_to_map:
            sample_scene = view_box.mapViewToScene(QPointF(candidate[0], candidate[1]))
            distance_sq = ((sample_scene.x() - scene_pos.x()) ** 2
                           + (sample_scene.y() - scene_pos.y()) ** 2)
            if distance_sq <= best_distance_sq:
                best_distance_sq = distance_sq
                best = candidate
        return best

    def handle_measurement_click(self, event, plot_idx):
        if event.button() != Qt.MouseButton.LeftButton or self.layout_switching:
            return
        if getattr(event, "double", lambda: False)():
            self.handle_plot_double_click(plot_idx)
            event.accept()
            return
        if (self.measurement_mode and self.plot_modes[plot_idx] == "time"):
            pw = self.plot_widgets[plot_idx]
            if pw.isHidden() or not pw.isVisible():
                return
            point = self._nearest_visible_sample(plot_idx, event.scenePos())
            if point is None:
                return
            points = self.measurement_points[plot_idx]
            if len(points) >= 2:
                points.clear()
            points.append(point)
            self._render_measurement(plot_idx)
            event.accept()
            return
        # Pausing stays on Space / the pause button. A single click only moves
        # the readout crosshair while the chart is already frozen.
        self.active_plot_idx = int(plot_idx)
        if self.is_frozen:
            try:
                self.handle_plot_mouse_move(event.scenePos(), plot_idx, max_distance=1e9)
            except Exception:  # noqa: BLE001
                pass
            self._refresh_plot_status()
        event.accept()

    def handle_plot_double_click(self, plot_idx):
        """Double-click: resume live, follow latest samples, then fit visible Y."""
        if self.layout_switching:
            return
        plot_idx = int(plot_idx)
        if not 0 <= plot_idx < 3:
            return
        self.active_plot_idx = plot_idx
        if self.is_frozen:
            self.toggle_freeze()
        targets = [idx for idx in range(3) if self.plot_modes[idx] == "time"]
        if not targets:
            return
        for idx in targets:
            self._push_plot_undo(
                idx, snapshot=self._snapshot_plot_view(idx), continuous=False
            )
        for idx in targets:
            state = self._plot_view_state(idx)
            state["follow"] = True
            state["end"] = None
            clocks = getattr(self, "_plot_follow_clocks", None)
            if isinstance(clocks, list) and len(clocks) == 3:
                clocks[idx] = None
            self._clear_plot_view_render_key(idx)
            self._schedule_plot_history(idx)
        self.update_plot_canvas(force=True)
        adapted = 0
        for idx in targets:
            if self.apply_plot_y_adapt(
                idx, center=False, auto=False, record_undo=False, refresh=False
            ):
                adapted += 1
        self._refresh_plot_status()
        self.schedule_workspace_save()
        self.update_plot_canvas(force=True)
        if hasattr(self, "lbl_status_text"):
            self.lbl_status_text.setText(
                f"已跟随最新并适配 {adapted} 个波形视图"
                if adapted else "已跟随最新数据"
            )

    def _render_measurement(self, plot_idx):
        points = self.measurement_points[plot_idx]
        line = self.measurement_lines[plot_idx]
        dots = self.measurement_dots[plot_idx]
        if not points:
            line.setData([], [])
            dots.setData([], [])
            dots.setVisible(False)
            self._refresh_measurement_detail()
            return
        x_values = [point[0] for point in points]
        y_values = [point[1] for point in points]
        brushes = [pg.mkBrush(self._curve_color(point[3])) for point in points]
        dots.setData(x_values, y_values, brush=brushes)
        dots.setVisible(True)
        if len(points) == 1:
            line.setData([], [])
            point = points[0]
            value_y = self._curve_value_from_draw(point[2], point[3], point[1])
            value_text = self._format_curve_display(point[3], value_y)
            self.lbl_measurement_result.setText(
                f"P1 · CH{point[2] + 1}   t {point[0]:.2f} ms   y {value_text}"
            )
            self.lbl_measurement_result.setToolTip(point[3])
            self._refresh_measurement_detail()
            return
        # Always order the two points left-to-right on the time axis, no matter
        # which one the user clicked first.
        first, second = sorted(points[:2], key=lambda point: float(point[0]))
        delta_x = second[0] - first[0]
        first_value = self._curve_value_from_draw(first[2], first[3], first[1])
        second_value = self._curve_value_from_draw(second[2], second[3], second[1])
        delta_y = second_value - first_value
        line.setData([first[0], second[0]], [first[1], second[1]])
        base_first = self._curve_display(first[3])["base"]
        base_second = self._curve_display(second[3])["base"]
        if base_first == base_second:
            delta_text = _format_display_number(delta_y, base_first)
            if delta_y >= 0 and not delta_text.startswith(("+", "-")):
                delta_text = "+" + delta_text
        else:
            delta_text = f"{delta_y:+.6g}"
        self.lbl_measurement_result.setText(
            f"Δt {delta_x:+.2f} ms    ΔY {delta_text}"
        )
        self.lbl_measurement_result.setToolTip(
            f"P1: {first[3]} = {self._format_curve_display(first[3], first_value)}\n"
            f"P2: {second[3]} = {self._format_curve_display(second[3], second_value)}"
        )
        self._refresh_measurement_detail()

    def _measurement_panel_style(self):
        if self.is_dark_theme:
            return {
                "bg": "#1c1c1e", "card": "#242426", "border": "#3a3a3c",
                "text": "#f2f2f7", "muted": "#98989f", "accent": "#0a84ff",
                "alt": "#202022",
            }
        return {
            "bg": "#f2f2f7", "card": "#ffffff", "border": "#d1d1d6",
            "text": "#1c1c1e", "muted": "#636366", "accent": "#007aff",
            "alt": "#f7f8fa",
        }

    def open_measurement_detail(self, plot_idx=0):
        """Open the non-modal measurement panel; point picking keeps working."""
        plot_idx = int(plot_idx)
        if self.plot_modes[plot_idx] == "fft":
            self.set_plot_mode(plot_idx, "time")
        self._measurement_detail_plot = plot_idx
        if not self.measurement_mode:
            self.toggle_measurement_mode(True)
        dialog = getattr(self, "_measurement_detail_dialog", None)
        if dialog is None:
            dialog = self._build_measurement_detail_dialog()
            self._measurement_detail_dialog = dialog
        dialog.show()
        self._refresh_measurement_detail()
        dialog.raise_()
        dialog.activateWindow()

    def _build_measurement_detail_dialog(self):
        colors = self._measurement_panel_style()
        dialog = QDialog(self)
        dialog.setWindowTitle("测量分析")
        dialog.setModal(False)
        dialog.setMinimumWidth(1180)
        dialog.resize(1320, 560)
        dialog.setStyleSheet(
            f"QDialog {{ background-color: {colors['bg']}; }}"
            f"QLabel {{ color: {colors['text']}; background: transparent; font-size: 14px; }}"
            f"QLabel#measureKey {{ color: {colors['muted']}; font-size: 14px; }}"
            f"QLabel#measureValue {{ color: {colors['text']}; font-size: 16px; font-weight: 700; "
            f"font-family: Consolas, 'Cascadia Mono', monospace; }}"
            f"QLabel#measureHint {{ color: {colors['muted']}; font-size: 13px; }}"
            f"QTabWidget::pane {{ border: 1px solid {colors['border']}; border-radius: 12px; "
            f"background-color: {colors['card']}; top: -1px; }}"
            f"QTabBar::tab {{ background: transparent; color: {colors['muted']}; border: 1px solid transparent; "
            f"border-radius: 8px; padding: 8px 20px; font-size: 15px; font-weight: 600; margin-right: 4px; }}"
            f"QTabBar::tab:selected {{ color: {colors['text']}; background-color: {colors['card']}; "
            f"border-color: {colors['border']}; }}"
            f"QTabBar::tab:hover {{ color: {colors['text']}; }}"
            f"QTableWidget {{ background-color: transparent; border: 0; "
            f"alternate-background-color: {colors['alt']}; }}"
            f"QTableWidget::item {{ padding: 4px 8px; border-bottom: 1px solid {colors['border']}; }}"
            f"QHeaderView::section {{ background-color: transparent; color: {colors['muted']}; border: 0; "
            f"border-bottom: 1px solid {colors['border']}; padding: 8px 10px; font-size: 13px; font-weight: 700; }}"
            f"QLineEdit {{ background-color: {colors['bg']}; color: {colors['text']}; "
            f"border: 1px solid {colors['border']}; border-radius: 7px; padding: 5px 9px; "
            f"font-size: 15px; font-family: Consolas, 'Cascadia Mono', monospace; }}"
            f"QLineEdit:disabled {{ color: {colors['muted']}; }}"
            f"QPushButton {{ background-color: {colors['card']}; color: {colors['text']}; "
            f"border: 1px solid {colors['border']}; border-radius: 7px; padding: 6px 14px; font-size: 14px; }}"
            f"QPushButton:hover {{ border-color: {colors['accent']}; }}"
        )
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)

        header = QHBoxLayout()
        title = QLabel("测量分析")
        title.setStyleSheet(f"font-size: 19px; font-weight: 700; color: {colors['text']};")
        header.addWidget(title)
        header.addStretch()
        self._measure_detail_curve = QComboBox()
        self._measure_detail_curve.setMinimumWidth(220)
        header.addWidget(self._measure_detail_curve)
        layout.addLayout(header)

        self._measure_detail_hint = QLabel("")
        self._measure_detail_hint.setObjectName("measureHint")
        self._measure_detail_hint.setWordWrap(True)
        layout.addWidget(self._measure_detail_hint)

        tabs = QTabWidget()
        self._measure_detail_tabs = tabs

        interval_page = QWidget()
        interval_layout = QVBoxLayout(interval_page)
        interval_layout.setContentsMargins(10, 10, 10, 10)
        interval_layout.setSpacing(8)
        table = QTableWidget(0, 11)
        self._measure_detail_table = table
        table.setHorizontalHeaderLabels(
            ["变量", "通道", "采样点", "均值", "标准差", "方差",
             "最小值", "最大值", "峰峰值", "首值", "末值"]
        )
        table.verticalHeader().setVisible(False)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        table.setShowGrid(False)
        table.setAlternatingRowColors(True)
        table.verticalHeader().setDefaultSectionSize(42)
        table.setMinimumHeight(300)
        header_view = table.horizontalHeader()
        header_view.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header_view.setStretchLastSection(False)
        for column, width in enumerate([200, 56, 72, 110, 110, 110, 110, 110, 110, 116, 116]):
            table.setColumnWidth(column, width)
        interval_layout.addWidget(table)
        tabs.addTab(interval_page, "区间测量")

        step_page = QWidget()
        step_layout = QVBoxLayout(step_page)
        step_layout.setContentsMargins(14, 12, 14, 12)
        step_layout.setSpacing(10)
        inputs = QHBoxLayout()
        inputs.setSpacing(10)
        from_label = QLabel("设定初值")
        from_label.setObjectName("measureKey")
        inputs.addWidget(from_label)
        self._measure_detail_step_from = QLineEdit()
        self._measure_detail_step_from.setPlaceholderText("如 0.0")
        inputs.addWidget(self._measure_detail_step_from, 1)
        inputs.addSpacing(12)
        to_label = QLabel("设定终值")
        to_label.setObjectName("measureKey")
        inputs.addWidget(to_label)
        self._measure_detail_step_to = QLineEdit()
        self._measure_detail_step_to.setPlaceholderText("如 1.0")
        inputs.addWidget(self._measure_detail_step_to, 1)
        step_layout.addLayout(inputs)

        self._measure_detail_step_hint = QLabel("")
        self._measure_detail_step_hint.setObjectName("measureHint")
        self._measure_detail_step_hint.setWordWrap(True)
        step_layout.addWidget(self._measure_detail_step_hint)

        step_keys = ["上升时间 10%→90%", "延迟时间 0→50%", "峰值时间",
                     "超调量", "调节时间 ±2%", "稳态值", "稳态误差"]
        step_grid = QGridLayout()
        step_grid.setHorizontalSpacing(16)
        step_grid.setVerticalSpacing(8)
        step_grid.setColumnStretch(0, 1)
        step_grid.setColumnStretch(1, 2)
        step_grid.setAlignment(Qt.AlignmentFlag.AlignTop)
        self._measure_detail_step = {}
        for row, key in enumerate(step_keys):
            key_label = QLabel(key)
            key_label.setObjectName("measureKey")
            value_label = QLabel("—")
            value_label.setObjectName("measureValue")
            value_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            value_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            step_grid.addWidget(key_label, row, 0)
            step_grid.addWidget(value_label, row, 1)
            self._measure_detail_step[key] = value_label
        step_layout.addLayout(step_grid)
        step_layout.addStretch(1)
        tabs.addTab(step_page, "阶跃响应")
        tabs.setCurrentIndex(0)
        layout.addWidget(tabs, 1)

        footer = QHBoxLayout()
        tip = QLabel("在波形上点击两个采样点设置区间（左→右自动排序），面板与列表会自动重算；面板打开时仍可操作波形。")
        tip.setObjectName("measureHint")
        tip.setWordWrap(True)
        footer.addWidget(tip, 1)
        close_button = QPushButton("关闭")
        close_button.clicked.connect(dialog.hide)
        footer.addWidget(close_button)
        layout.addLayout(footer)

        self._measure_detail_loading = False
        self._measure_detail_curve.currentTextChanged.connect(
            lambda _text: self._refresh_measurement_detail()
        )
        self._measure_detail_tabs.currentChanged.connect(
            lambda index: self._measurement_detail_tab_changed(index)
        )
        self._measure_detail_step_from.textChanged.connect(
            lambda _text: self._refresh_measurement_detail()
        )
        self._measure_detail_step_to.textChanged.connect(
            lambda _text: self._refresh_measurement_detail()
        )
        return dialog

    def _measurement_detail_tab_changed(self, index):
        if getattr(self, "_measure_detail_loading", False):
            return
        if index == 1:
            combo = self._measure_detail_curve
            if combo.currentData() is None and combo.count() > 1:
                combo.blockSignals(True)
                combo.setCurrentIndex(1)
                combo.blockSignals(False)
        self._refresh_measurement_detail()

    def _measurement_series(self, path, start_ms, end_ms):
        with QMutexLocker(self.buffer_mutex):
            try:
                channel = self.ch_paths.index(path)
            except ValueError:
                return None, None
            times = np.asarray(self.ch_time_stamps[channel], dtype=float)
            values = np.asarray(self.ch_buffers[channel], dtype=float)
        if start_ms is None or times.size == 0:
            return times, values
        low = int(np.searchsorted(times, float(start_ms), side="left"))
        high = int(np.searchsorted(times, float(end_ms), side="right"))
        low = max(0, min(low, times.size))
        high = max(low, min(high, times.size))
        return times[low:high], values[low:high]

    @staticmethod
    def _format_measurement_value(value, digits=6):
        return "—" if value is None else f"{value:.{digits}g}"

    def _set_step_detail_metrics(self, metrics):
        labels = getattr(self, "_measure_detail_step", None)
        if not labels:
            return
        if metrics is None:
            for label in labels.values():
                label.setText("—")
            return

        def time_text(value):
            return "—" if value is None else f"{value:.2f} ms"

        labels["上升时间 10%→90%"].setText(time_text(metrics["rise_time_ms"]))
        labels["延迟时间 0→50%"].setText(time_text(metrics["delay_time_ms"]))
        labels["峰值时间"].setText(time_text(metrics["peak_time_ms"]))
        labels["超调量"].setText(f"{metrics['overshoot_pct']:.2f} %")
        labels["调节时间 ±2%"].setText(time_text(metrics["settling_time_ms"]))
        labels["稳态值"].setText(f"{metrics['steady_state']:.6g}")
        labels["稳态误差"].setText(f"{metrics['steady_error']:+.6g}")

    def _fill_measurement_table(self, target_paths, start_ms, end_ms, has_interval, colors):
        table = self._measure_detail_table
        channel_map = {}
        for slot, active in enumerate(getattr(self, "plot_active_paths", [])):
            for path in active:
                channel_map.setdefault(path, [])
                label = f"CH{slot + 1}"
                if label not in channel_map[path]:
                    channel_map[path].append(label)
        fmt = self._format_measurement_value

        def stats_text(value):
            return fmt(value, 5)
        any_data = False
        table.setUpdatesEnabled(False)
        try:
            table.setRowCount(len(target_paths))
            for row_index, path in enumerate(target_paths):
                times, values = self._measurement_series(path, start_ms, end_ms)
                cells = ["—"] * 11
                cells[0] = f"● {path}"
                cells[1] = "/".join(channel_map.get(path, [])) or "—"
                if times is not None and times.size:
                    any_data = True
                    stats = compute_interval_statistics(values)
                    cells[2] = f"{stats['count']:,}"
                    cells[3] = stats_text(stats["mean"])
                    cells[4] = stats_text(stats["std"])
                    cells[5] = stats_text(stats["variance"])
                    cells[6] = stats_text(stats["min"])
                    cells[7] = stats_text(stats["max"])
                    cells[8] = stats_text(stats["peak_to_peak"])
                    cells[9] = stats_text(stats["first"])
                    cells[10] = stats_text(stats["last"])
                for column, text in enumerate(cells):
                    item = QTableWidgetItem(text)
                    if column >= 2:
                        item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                        font = QFont("Consolas", 12)
                        font.setBold(column >= 3)
                    else:
                        item.setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
                        font = QFont()
                        font.setPointSize(11)
                        font.setBold(column == 0)
                    item.setFont(font)
                    if column == 0:
                        item.setForeground(QColor(self._curve_color(path)))
                    elif column == 1:
                        item.setForeground(QColor(colors["muted"]))
                    table.setItem(row_index, column, item)
        finally:
            table.setUpdatesEnabled(True)
        return any_data

    def _refresh_measurement_detail(self):
        dialog = getattr(self, "_measurement_detail_dialog", None)
        if dialog is None or not dialog.isVisible():
            return
        if getattr(self, "_measure_detail_loading", False):
            return
        self._measure_detail_loading = True
        try:
            colors = self._measurement_panel_style()
            plot_idx = int(getattr(self, "_measurement_detail_plot", 0) or 0)
            combo = self._measure_detail_curve
            paths = []
            for active in getattr(self, "plot_active_paths", []):
                for path in active:
                    if path in self.ch_paths and path not in paths:
                        paths.append(path)
            if not paths:
                paths = [path for path in self.ch_paths if path]
            entries = []
            if len(paths) > 1:
                entries.append((f"全部变量（{len(paths)}）", None))
            entries.extend((path, path) for path in paths)
            listed = [(combo.itemText(index), combo.itemData(index)) for index in range(combo.count())]
            if listed != entries:
                combo.blockSignals(True)
                previous = combo.currentData()
                combo.clear()
                for label, data in entries:
                    combo.addItem(label, data)
                target = next(
                    (index for index, (_label, data) in enumerate(entries) if data == previous),
                    0,
                )
                combo.setCurrentIndex(target if entries else -1)
                combo.blockSignals(False)
            selected = combo.currentData()
            if selected is None and len(paths) > 1:
                target_paths = list(paths)
            else:
                target_paths = [selected] if selected else []
            target_paths = [path for path in target_paths if path]
            points = self.measurement_points[plot_idx] if plot_idx < len(self.measurement_points) else []
            if len(points) >= 2:
                bounds = sorted(float(point[0]) for point in points[:2])
                start_ms, end_ms = bounds[0], bounds[1]
                has_interval = True
            else:
                start_ms = end_ms = None
                has_interval = False
            if not target_paths:
                self._measure_detail_hint.setText(
                    "当前没有勾选显示的通道变量；请先把变量绑定到 CH1–CH3。"
                )
                self._measure_detail_table.setRowCount(0)
                self._set_step_detail_metrics(None)
                return
            interval_text = (
                f"区间 {start_ms:.2f} → {end_ms:.2f} ms（按左→右排序）"
                if has_interval else "未选满两个测量点，先按全部数据统计"
            )
            self._measure_detail_hint.setText(
                f"{interval_text} · 切换测量点自动重算 · 变量数：{len(target_paths)}"
            )
            any_data = self._fill_measurement_table(
                target_paths, start_ms, end_ms, has_interval, colors
            )
            if not any_data:
                self._measure_detail_hint.setText(
                    self._measure_detail_hint.text() + " · 暂无采样数据（开始采样后自动显示）"
                )

            step_labels = self._measure_detail_step
            from_field = self._measure_detail_step_from
            to_field = self._measure_detail_step_to
            step_context = None
            if selected:
                times, values = self._measurement_series(selected, start_ms, end_ms)
                if times is not None and times.size:
                    step_context = (times, values)
            if step_context is None:
                from_field.setEnabled(False)
                to_field.setEnabled(False)
                self._measure_detail_step_hint.setText(
                    "请在右上角选择单个变量（当前为“全部变量”）；阶跃响应按单变量计算。"
                )
                self._set_step_detail_metrics(None)
            else:
                from_field.setEnabled(True)
                to_field.setEnabled(True)
                times, values = step_context
                from_text = from_field.text().strip()
                to_text = to_field.text().strip()
                if not from_text and not to_text:
                    from_text = self._format_measurement_value(float(values[0]))
                    to_text = self._format_measurement_value(float(values[-1]))
                    for field, text in ((from_field, from_text), (to_field, to_text)):
                        field.blockSignals(True)
                        field.setText(text)
                        field.blockSignals(False)
                try:
                    step_from = float(from_text)
                    step_to = float(to_text)
                except ValueError:
                    self._measure_detail_step_hint.setText(
                        f"{selected} · 设定初值/终值需为数字。"
                    )
                    self._set_step_detail_metrics(None)
                    return
                self._measure_detail_step_hint.setText(
                    f"{selected} · 按设定值 {step_from:g} → {step_to:g} 计算（切换测量点自动重算）"
                )
                metrics = compute_step_response_metrics(times, values, step_from, step_to)
                self._set_step_detail_metrics(metrics)
        finally:
            self._measure_detail_loading = False

    def _save_fft_state(self):
        state = {
            "modes": list(self.plot_modes),
            "settings": [normalize_fft_settings(item) for item in self.fft_settings],
        }
        self.db.save_config(
            self.FFT_STATE_KEY,
            json.dumps(state, ensure_ascii=False, separators=(",", ":")),
        )

    def _apply_plot_mode_visuals(self, plot_idx):
        if plot_idx >= len(getattr(self, "plot_widgets", [])):
            return
        frequency_mode = self.plot_modes[plot_idx] == "fft"
        plot = self.plot_widgets[plot_idx]
        plot.setLabel('bottom', '频率 (Hz)' if frequency_mode else '时间 (ms)')
        if frequency_mode:
            scale = normalize_fft_settings(self.fft_settings[plot_idx])["scale"]
            labels = {
                "percent": "相对基波 (%)",
                "amplitude": "幅值",
                "dbc": "相对基波 (dBc)",
            }
            plot.setLabel('left', labels[scale])
        else:
            plot.setLabel('left', '')
        self.fft_summary_items[plot_idx].setVisible(frequency_mode)
        self.fft_harmonic_markers[plot_idx].setVisible(frequency_mode)
        if frequency_mode and hasattr(plot, "set_time_overview"):
            plot.set_time_overview(None)
        for overlay in (self.v_lines[plot_idx], self.h_lines[plot_idx],
                        self.hover_dots[plot_idx], self.hover_labels[plot_idx]):
            overlay.setVisible(False)

    def set_plot_mode(self, plot_idx, mode):
        if not 0 <= int(plot_idx) < 3 or mode not in ("time", "fft"):
            return
        if self.plot_modes[plot_idx] == mode:
            return
        if mode == "fft" and self.measurement_mode:
            self.toggle_measurement_mode(False)
        self.plot_modes[plot_idx] = mode
        self.hover_last_point[plot_idx] = None
        self.canvas_fixed_ranges[plot_idx] = None
        self.active_plot_idx = plot_idx
        self._clear_plot_undo()
        self.fft_last_update[plot_idx] = 0.0
        self.fft_results[plot_idx] = {}
        if mode == "time":
            # FFT plotting sets an explicit Y range; restore live Y mode.
            try:
                if self._plot_y_mode(plot_idx) in ("auto_full", "auto_center"):
                    self.plot_widgets[plot_idx].getViewBox().enableAutoRange(
                        axis=pg.ViewBox.YAxis, enable=True
                    )
            except (AttributeError, IndexError):
                pass
        self._apply_plot_mode_visuals(plot_idx)
        self._save_fft_state()
        self.schedule_workspace_save()
        self.update_plot_canvas(force=True)

    def _position_fft_summary(self, plot_idx):
        if (plot_idx >= len(getattr(self, "fft_summary_items", []))
                or self.plot_modes[plot_idx] != "fft"):
            return
        try:
            x_range, y_range = self.plot_widgets[plot_idx].getViewBox().viewRange()
            self.fft_summary_items[plot_idx].setPos(x_range[1], y_range[1])
        except (IndexError, RuntimeError):
            pass

    def configure_fft(self, plot_idx):
        settings = normalize_fft_settings(self.fft_settings[plot_idx])
        dialog = QDialog(self)
        dialog.setWindowTitle(f"CH{plot_idx + 1} · FFT 参数")
        dialog.setMinimumWidth(500)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(22, 20, 22, 18)
        layout.setSpacing(13)
        form = QFormLayout()

        window_combo = QComboBox()
        for key, label in WINDOW_LABELS.items():
            window_combo.addItem(label, key)
        window_combo.setCurrentIndex(max(0, window_combo.findData(settings["window"])))
        size_combo = QComboBox()
        size_combo.addItem("自动（按已有数据取 2 的幂）", 0)
        for size in (128, 256, 512, 1024, 2048, 4096, 8192):
            size_combo.addItem(f"{size} 点", size)
        size_combo.setCurrentIndex(max(0, size_combo.findData(settings["fft_size"])))
        scale_combo = QComboBox()
        scale_combo.addItem("相对基波百分比", "percent")
        scale_combo.addItem("线性幅值", "amplitude")
        scale_combo.addItem("相对基波 dBc", "dbc")
        scale_combo.setCurrentIndex(max(0, scale_combo.findData(settings["scale"])))
        display_max_edit = QLineEdit(f'{settings["display_max_hz"]:g}')
        fundamental_min_edit = QLineEdit(f'{settings["fundamental_min_hz"]:g}')
        fundamental_max_edit = QLineEdit(f'{settings["fundamental_max_hz"]:g}')
        db_floor_edit = QLineEdit(f'{settings["db_floor"]:g}')
        for edit in (display_max_edit, fundamental_min_edit, fundamental_max_edit, db_floor_edit):
            edit.setValidator(QDoubleValidator(edit))
        harmonic_count = QSpinBox()
        harmonic_count.setRange(2, 30)
        harmonic_count.setValue(settings["harmonic_count"])
        search_bins = QSpinBox()
        search_bins.setRange(0, 8)
        search_bins.setValue(settings["harmonic_search_bins"])
        remove_dc = QCheckBox("去除平均值，避免直流分量遮挡低频信号")
        remove_dc.setChecked(settings["remove_dc"])

        form.addRow("窗函数", window_combo)
        form.addRow("分析点数", size_combo)
        form.addRow("纵轴", scale_combo)
        form.addRow("显示最高频率", display_max_edit)
        form.addRow("基波搜索下限", fundamental_min_edit)
        form.addRow("基波搜索上限", fundamental_max_edit)
        form.addRow("分析谐波次数", harmonic_count)
        form.addRow("谐波峰值搜索 ±频点", search_bins)
        form.addRow("dBc 显示下限", db_floor_edit)
        layout.addLayout(form)
        layout.addWidget(remove_dc)
        note = QLabel(
            "频率填写 0 表示自动使用奈奎斯特频率。Hann 适合一般频谱观察；"
            "Flat Top 更适合比较幅值。基波应限制在预期频段内，避免把较强谐波误认为基波。"
        )
        note.setWordWrap(True)
        note.setObjectName("fieldHint")
        layout.addWidget(note)
        actions = QHBoxLayout()
        defaults = QPushButton("恢复推荐值")
        cancel = QPushButton("取消")
        apply_button = QPushButton("应用")
        apply_button.setObjectName("primaryButton")
        actions.addWidget(defaults)
        actions.addStretch()
        actions.addWidget(cancel)
        actions.addWidget(apply_button)
        layout.addLayout(actions)

        def restore_defaults():
            window_combo.setCurrentIndex(window_combo.findData(DEFAULT_FFT_SETTINGS["window"]))
            size_combo.setCurrentIndex(size_combo.findData(0))
            scale_combo.setCurrentIndex(scale_combo.findData("percent"))
            display_max_edit.setText("0")
            fundamental_min_edit.setText("0.5")
            fundamental_max_edit.setText("0")
            harmonic_count.setValue(10)
            search_bins.setValue(2)
            db_floor_edit.setText("-100")
            remove_dc.setChecked(True)

        defaults.clicked.connect(restore_defaults)
        cancel.clicked.connect(dialog.reject)
        apply_button.clicked.connect(dialog.accept)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            candidate = normalize_fft_settings({
                "window": window_combo.currentData(),
                "fft_size": size_combo.currentData(),
                "scale": scale_combo.currentData(),
                "display_max_hz": float(display_max_edit.text() or 0),
                "fundamental_min_hz": float(fundamental_min_edit.text() or 0),
                "fundamental_max_hz": float(fundamental_max_edit.text() or 0),
                "harmonic_count": harmonic_count.value(),
                "harmonic_search_bins": search_bins.value(),
                "db_floor": float(db_floor_edit.text() or -100),
                "remove_dc": remove_dc.isChecked(),
            })
        except ValueError:
            QMessageBox.warning(self, "FFT 参数无效", "频率和 dBc 下限必须是有效数字。")
            return
        if (candidate["fundamental_max_hz"] > 0.0
                and candidate["fundamental_max_hz"] <= candidate["fundamental_min_hz"]):
            QMessageBox.warning(self, "FFT 参数无效", "基波搜索上限必须大于下限；填写 0 可自动使用最高频率。")
            return
        self.fft_settings[plot_idx] = candidate
        self.fft_last_update[plot_idx] = 0.0
        self._apply_plot_mode_visuals(plot_idx)
        self._save_fft_state()
        if self.plot_modes[plot_idx] != "fft":
            self.set_plot_mode(plot_idx, "fft")
        else:
            self.update_plot_canvas(force=True)

    def _format_fft_summary(self, plot_idx, results):
        if not results:
            return "<div style='padding:7px 9px'><b>FFT</b><br>等待有效采样数据</div>"
        rows = []
        first_result = next(iter(results.values()))
        rows.append(
            f"<span style='color:#8e99a8'>FFT {first_result['fft_size']} 点 · "
            f"Δf {first_result['resolution_hz']:.4g} Hz · "
            f"Fs {first_result['sample_rate_hz']:.4g} Hz</span>"
        )
        for path, result in results.items():
            color = self._curve_color(path)
            rows.append(
                f"<b style='color:{color}'>{html.escape(path)}</b>　"
                f"基波 {result['fundamental_frequency_hz']:.5g} Hz　"
                f"幅值 {result['fundamental_amplitude']:.5g}　"
                f"THD {result['thd_percent']:.3g}%"
            )
            harmonic_parts = [
                f"H{item['order']} {item['percent']:.3g}%"
                for item in result["harmonics"][1:]
            ]
            for start in range(0, len(harmonic_parts), 5):
                rows.append("　".join(harmonic_parts[start:start + 5]))
        return "<div style='padding:7px 9px; line-height:1.35'>" + "<br>".join(rows) + "</div>"

    def _update_fft_plot(self, plot_idx):
        now = time.monotonic()
        if now - self.fft_last_update[plot_idx] < 0.25:
            return
        self.fft_last_update[plot_idx] = now
        settings = normalize_fft_settings(self.fft_settings[plot_idx])
        copy_count = settings["fft_size"] or 4096
        snapshots = {}
        with QMutexLocker(self.buffer_mutex):
            for path in self.plot_active_paths[plot_idx]:
                if path not in self.ch_paths:
                    continue
                channel_idx = self.ch_paths.index(path)
                snapshots[path] = (
                    list(self.ch_time_stamps[channel_idx][-copy_count:]),
                    list(self.ch_buffers[channel_idx][-copy_count:]),
                )

        plot = self.plot_widgets[plot_idx]
        curves_map = self.plot_curves_dict[plot_idx]
        for curve in curves_map.values():
            if hasattr(curve, "set_bands"):
                curve.set_bands([])
        for path in list(curves_map):
            if path not in self.plot_active_paths[plot_idx]:
                self.plot_legends[plot_idx].removeItem(path)
                plot.removeItem(curves_map.pop(path))
                self._remove_plot_band(plot_idx, path)
        results = {}
        waiting = []
        all_y = []
        marker_spots = []
        maximum_frequency = 0.0
        for path, (timestamps, samples) in snapshots.items():
            result = analyze_spectrum(timestamps, samples, settings)
            if not result.get("ok"):
                waiting.append(f"{path}：{result.get('reason', '数据不足')}")
                if path in curves_map:
                    curves_map[path].setData([], [])
                continue
            results[path] = result
            display_max = settings["display_max_hz"] or result["nyquist_hz"]
            display_max = min(display_max, result["nyquist_hz"])
            maximum_frequency = max(maximum_frequency, display_max)
            frequencies = result["frequencies"]
            display_values = spectrum_display_values(
                result["amplitudes"], result["fundamental_amplitude"],
                settings["scale"], settings["db_floor"],
            )
            visible = frequencies <= display_max
            x_values, y_values = frequencies[visible], display_values[visible]
            if path not in curves_map:
                curves_map[path] = _create_plot_curve(plot, self._curve_pen(path), name=path)
                curves_map[path].setClipToView(True)
            curves_map[path].setData(x_values, y_values)
            if hasattr(curves_map[path], "set_bands"):
                curves_map[path].set_bands([])
            all_y.append(y_values)
            for harmonic in result["harmonics"]:
                if harmonic["frequency_hz"] > display_max:
                    continue
                marker_y = spectrum_display_values(
                    [harmonic["amplitude"]], result["fundamental_amplitude"],
                    settings["scale"], settings["db_floor"],
                )[0]
                marker_spots.append({
                    "pos": (harmonic["frequency_hz"], float(marker_y)),
                    "brush": pg.mkBrush(self._curve_color(path)),
                    "data": (path, harmonic["order"]),
                })
        for path in self.plot_active_paths[plot_idx]:
            if path not in snapshots and path in curves_map:
                curves_map[path].setData([], [])

        self.fft_results[plot_idx] = results
        self.plot_legends[plot_idx].setVisible(bool(self.plot_active_paths[plot_idx]))
        self.fft_harmonic_markers[plot_idx].setData(spots=marker_spots)
        self.fft_harmonic_markers[plot_idx].setVisible(bool(marker_spots))
        if results:
            self.fft_summary_items[plot_idx].setHtml(self._format_fft_summary(plot_idx, results))
            plot.setXRange(0.0, max(maximum_frequency, 1.0), padding=0)
            if settings["scale"] == "dbc":
                plot.setYRange(settings["db_floor"], 5.0, padding=0)
            elif settings["scale"] == "percent":
                finite_max = max((float(np.max(values)) for values in all_y if values.size), default=100.0)
                plot.setYRange(0.0, max(105.0, finite_max * 1.08), padding=0)
            else:
                finite_max = max((float(np.max(values)) for values in all_y if values.size), default=1.0)
                plot.setYRange(0.0, max(finite_max * 1.08, 1e-9), padding=0)
        else:
            message = "<br>".join(html.escape(item) for item in waiting[:4]) or "当前通道暂无变量"
            self.fft_summary_items[plot_idx].setHtml(
                f"<div style='padding:7px 9px'><b>FFT</b><br>{message}</div>"
            )
        self.fft_summary_items[plot_idx].setVisible(True)
        self._position_fft_summary(plot_idx)

    def start_canvas_auto_adapt(self, quiet=False):
        if not any(self.ch_paths):
            if quiet:
                if hasattr(self, "lbl_status_text"):
                    self.lbl_status_text.setText("双击自适应：请先把变量绑定到波形通道")
                return
            QMessageBox.information(self, "一键自适应画布", "请先把至少一个变量绑定到波形通道。")
            return
        self.finish_canvas_auto_adapt()

    def _place_plot_legend_away_from_data(self, plot_idx, x_values, y_values, x_range, y_range):
        """Choose the least occupied plot corner for the compact legend."""
        x_values = np.asarray(x_values, dtype=float)
        y_values = np.asarray(y_values, dtype=float)
        finite = np.isfinite(x_values) & np.isfinite(y_values)
        if not finite.any():
            return
        x_values, y_values = x_values[finite], y_values[finite]
        x_lower, x_upper = x_range
        y_lower, y_upper = y_range
        x_span = max(float(x_upper) - float(x_lower), 1e-12)
        y_span = max(float(y_upper) - float(y_lower), 1e-12)
        x_norm = np.clip((x_values - x_lower) / x_span, 0.0, 1.0)
        y_norm = np.clip((y_values - y_lower) / y_span, 0.0, 1.0)
        scores = {
            "top-left": int(np.count_nonzero((x_norm <= 0.42) & (y_norm >= 0.68))),
            "top-right": int(np.count_nonzero((x_norm >= 0.58) & (y_norm >= 0.68))),
            "bottom-left": int(np.count_nonzero((x_norm <= 0.42) & (y_norm <= 0.32))),
            "bottom-right": int(np.count_nonzero((x_norm >= 0.58) & (y_norm <= 0.32))),
        }
        # Stable tie order avoids the legend jumping between equally empty corners.
        order = ("top-left", "top-right", "bottom-left", "bottom-right")
        corner = min(order, key=lambda name: (scores[name], order.index(name)))
        offsets = {
            "top-left": (10, 8),
            "top-right": (-10, 8),
            "bottom-left": (10, -8),
            "bottom-right": (-10, -8),
        }
        self.plot_legends[plot_idx].setOffset(offsets[corner])
        self.plot_legend_corners[plot_idx] = corner

    def _plot_view_state(self, plot_idx):
        states = getattr(self, "plot_view_states", None)
        default_span = float(getattr(self, "max_display_duration_ms", 5000.0))
        if not isinstance(states, list) or len(states) != 3:
            states = [{"span": default_span, "follow": True, "end": None,
                       "all_history": False} for _ in range(3)]
            self.plot_view_states = states
        state = states[plot_idx]
        state.setdefault("span", default_span)
        state.setdefault("follow", True)
        state.setdefault("end", None)
        state.setdefault("all_history", False)
        return state

    def _reset_plot_view_states(self):
        states = getattr(self, "plot_view_states", None)
        if isinstance(states, list) and len(states) == 3:
            for state in states:
                state["span"] = float(self.max_display_duration_ms)
                state["follow"] = True
                state["all_history"] = False
                state["end"] = None
        clocks = getattr(self, "_plot_follow_clocks", None)
        if isinstance(clocks, list):
            for idx in range(len(clocks)):
                clocks[idx] = None

    def _plot_history_state(self, plot_idx):
        states = getattr(self, "plot_history_states", None)
        if not isinstance(states, list) or len(states) != 3:
            states = [{
                "paths": (), "bounds": None, "data": {},
                "pending_id": 0, "pending_key": None, "scheduled_key": None,
                "pending_paths": (), "pending_bounds": None, "error": "",
            } for _ in range(3)]
            self.plot_history_states = states
        return states[plot_idx]

    def _invalidate_plot_history(self, stop_timers=True):
        if stop_timers:
            timers = getattr(self, "_plot_history_timers", None)
            if isinstance(timers, list):
                for timer in timers:
                    timer.stop()
        self.plot_history_states = None

    def _plot_history_timers_list(self):
        timers = getattr(self, "_plot_history_timers", None)
        if not isinstance(timers, list) or len(timers) != 3:
            timers = []
            for idx in range(3):
                timer = QTimer(self)
                timer.setSingleShot(True)
                timer.setInterval(120)
                timer.timeout.connect(lambda i=idx: self._request_plot_history(i))
                timers.append(timer)
            self._plot_history_timers = timers
        return timers

    def _schedule_plot_history(self, plot_idx, key=None):
        state = self._plot_history_state(plot_idx)
        if key is None:
            key = state.get("scheduled_key") or state.get("pending_key") or True
        if state.get("pending_key") == key or state.get("scheduled_key") == key:
            return
        state["scheduled_key"] = key
        self._plot_history_timers_list()[plot_idx].start()

    def _clear_plot_view_render_key(self, plot_idx):
        keys = getattr(self, "_plot_render_keys", None)
        if isinstance(keys, list) and len(keys) == 3:
            keys[plot_idx] = None

    def _plot_data_max_ms(self, plot_idx):
        for path in self.plot_active_paths[plot_idx]:
            try:
                index = self.ch_paths.index(path)
            except ValueError:
                continue
            stamps = self.ch_time_stamps[index]
            if stamps:
                return float(stamps[-1])
        return None

    @staticmethod
    def _history_query_bounds(need_start, need_end, span):
        bucket = max(1000.0, 2.0 ** math.floor(math.log2(max(float(span), 1.0))))
        start = max(0.0, math.floor(max(0.0, need_start) / bucket) * bucket)
        end = math.ceil(max(need_end, need_start) / bucket) * bucket
        end = max(end, need_end)
        return start, end

    @staticmethod
    def _history_need_range(min_x, max_x, follow_live, mem_first):
        if follow_live and mem_first is None:
            return None
        view_start = max(min_x, 0.0)
        view_end = max_x
        if view_end <= view_start:
            return None
        if mem_first is None:
            return (view_start, view_end) if not follow_live else None
        hist_end = min(view_end, float(mem_first))
        if hist_end - view_start <= 0.5:
            return None
        return view_start, hist_end

    def _plot_current_view_range(self, plot_idx):
        view = self._plot_view_state(plot_idx)
        default_span = float(self.max_display_duration_ms)
        follow_live = bool(view.get("follow", True))
        if follow_live:
            data_max_ms = self._plot_data_max_ms(plot_idx)
            if view.get("all_history"):
                max_x = (data_max_ms if data_max_ms is not None
                         else (time.time() - self.start_time) * 1000.0)
                return 0.0, max_x, max(max_x, 1.0), True, data_max_ms
            span = max(1.0, float(view.get("span", default_span)))
            clocks = getattr(self, "_plot_follow_clocks", None)
            edge = None
            if (isinstance(clocks, list) and len(clocks) == 3
                    and isinstance(clocks[plot_idx], dict)):
                edge = clocks[plot_idx].get("edge")
            if edge is None:
                edge = (data_max_ms if data_max_ms is not None
                        else (time.time() - self.start_time) * 1000.0)
            max_x = float(edge)
            return max_x - span, max_x, span, True, data_max_ms
        span = max(1.0, float(view.get("span", default_span)))
        end = view.get("end")
        max_x = float(end) if end is not None else span
        return max_x - span, max_x, span, False, None

    def _combine_plot_series(self, path, t_data, v_data, count, min_x, max_x,
                             follow_live, mem_first, history_state):
        history_part = None
        cached = history_state.get("data") if isinstance(history_state, dict) else None
        bounds = history_state.get("bounds") if isinstance(history_state, dict) else None
        if isinstance(cached, dict) and path in cached:
            entry = cached[path]
            if isinstance(entry, (tuple, list)) and len(entry) == 2:
                hx = entry[0]
                hy = entry[1]
                if hx is not None and hy is not None and len(hx) and len(hy):
                    use_start = max(min_x, 0.0)
                    use_end = max_x
                    if bounds is not None:
                        use_start = max(use_start, float(bounds[0]))
                        use_end = min(use_end, float(bounds[1]))
                    if mem_first is not None:
                        use_end = min(use_end, float(mem_first))
                    if use_end > use_start:
                        lo = int(np.searchsorted(hx, use_start, side="left"))
                        hi = int(np.searchsorted(hx, use_end, side="right"))
                        if lo > 0:
                            lo -= 1
                        if hi > lo:
                            history_part = (hx[lo:hi], hy[lo:hi])
        mem_part = None
        if count > 0:
            mem_start = min_x
            if history_part is not None and mem_first is not None:
                mem_start = max(min_x, float(mem_first))
            start_idx = self._plot_find_start(t_data, mem_start, count)
            end_idx = count if follow_live else self._plot_find_end(t_data, max_x, count)
            if end_idx > start_idx:
                tx, vy = self._plot_data_view(t_data, v_data, start_idx, end_idx)
                mem_part = _mark_raw_gaps(tx, vy, t_data, count)
        if history_part is not None and mem_part is not None and mem_part[0] is not None:
            mem_x, mem_y = mem_part
            if len(mem_x) > 120_000 and np.isfinite(mem_y).all():
                reduced = _plot_envelope(mem_x, mem_y, 4096, fast=True)
                if reduced is not None:
                    mem_x, mem_y = reduced[0], reduced[1]
            cutoff = np.searchsorted(history_part[0], mem_x[0], side="left")
            return (np.concatenate((history_part[0][:cutoff], mem_x)),
                    np.concatenate((history_part[1][:cutoff], mem_y)))
        if history_part is not None:
            return history_part
        if mem_part is not None and mem_part[0] is not None:
            return mem_part
        return None, None

    def _request_plot_history(self, plot_idx):
        if self.layout_switching:
            return
        hstate = self._plot_history_state(plot_idx)
        min_x, max_x, span, follow_live, _data_max = self._plot_current_view_range(plot_idx)
        query_paths = []
        need_start = None
        need_end = None
        ch_paths = self.ch_paths
        for path in self.plot_active_paths[plot_idx]:
            if path not in ch_paths:
                continue
            query_paths.append(path)
            channel_idx = ch_paths.index(path)
            stamps = self.ch_time_stamps[channel_idx]
            values = self.ch_buffers[channel_idx]
            count = min(len(stamps), len(values))
            mem_first = float(stamps[0]) if count > 0 else None
            need = self._history_need_range(min_x, max_x, follow_live, mem_first)
            if need is None:
                continue
            if need_start is None or need[0] < need_start:
                need_start = need[0]
            if need_end is None or need[1] > need_end:
                need_end = need[1]
        if not query_paths or need_start is None:
            hstate["scheduled_key"] = None
            return
        q_start, q_end = self._history_query_bounds(need_start, need_end, span)
        paths_tuple = tuple(query_paths)
        bounds = hstate.get("bounds")
        if (hstate.get("paths") == paths_tuple and bounds is not None
                and bounds[0] <= need_start + 1e-6 and bounds[1] >= need_end - 1e-6):
            hstate["scheduled_key"] = None
            return
        key = (paths_tuple, round(q_start, 3), round(q_end, 3))
        if hstate.get("pending_key") == key:
            return
        counter = int(getattr(self, "_plot_history_request_counter", 0)) + 1
        self._plot_history_request_counter = counter
        raw_path = ""
        try:
            raw_path = self._raw_history_paths()
        except Exception:
            raw_path = ""
        worker = HistoryQueryWorker(
            self.db.path, self.db.active_profile_id, getattr(self, "history_session_id", ""),
            query_paths, q_start, q_end, 4096, counter, raw_path=raw_path,
        )
        try:
            worker.setParent(self)
        except (RuntimeError, TypeError):
            pass
        worker.result_ready.connect(self._plot_history_finished)
        workers = getattr(self, "_history_query_workers", None)
        if not isinstance(workers, set):
            workers = set()
            self._history_query_workers = workers
        workers.add(worker)

        def _cleanup(source=worker):
            if source in workers:
                workers.discard(source)
            source.deleteLater()

        worker.finished.connect(_cleanup)
        hstate["pending_id"] = counter
        hstate["pending_key"] = key
        hstate["pending_paths"] = paths_tuple
        hstate["pending_bounds"] = (q_start, q_end)
        hstate["scheduled_key"] = None
        hstate["error"] = ""
        worker.start()

    def _plot_history_finished(self, request_id, data, error):
        states = getattr(self, "plot_history_states", None)
        if not isinstance(states, list) or len(states) != 3:
            return
        for plot_idx, state in enumerate(states):
            if state.get("pending_id") != request_id:
                continue
            state["pending_id"] = 0
            state["pending_key"] = None
            state["scheduled_key"] = None
            if error:
                state["error"] = str(error)
                break
            state["error"] = ""
            state["paths"] = state.get("pending_paths", ())
            state["bounds"] = state.get("pending_bounds")
            state["data"] = data if isinstance(data, dict) else {}
            self._clear_plot_view_render_key(plot_idx)
            QTimer.singleShot(0, self._refresh_plot_after_history)
            break

    def _refresh_plot_after_history(self):
        if self.layout_switching:
            return
        try:
            self.update_plot_canvas(force=bool(self.is_frozen))
        except Exception:
            pass

    def _handle_plot_range_changed(self, plot_idx):
        if getattr(self, "_plot_range_guard", 0) > 0 or self.layout_switching:
            return
        if plot_idx >= len(self.plot_modes) or self.plot_modes[plot_idx] == "fft":
            return
        pw = self.plot_widgets[plot_idx]
        try:
            view_box = pw.getViewBox()
            ranges = view_box.viewRange()
            x_range = ranges[0]
            y_range = ranges[1]
        except (AttributeError, IndexError, RuntimeError):
            return
        x0, x1 = float(x_range[0]), float(x_range[1])
        y0, y1 = float(y_range[0]), float(y_range[1])
        if not (math.isfinite(x0) and math.isfinite(x1)) or x1 <= x0:
            return
        if not (math.isfinite(y0) and math.isfinite(y1)) or y1 <= y0:
            return
        programmatic = getattr(self, "_plot_programmatic_x", None)
        if (not isinstance(programmatic, list) or len(programmatic) != 3
                or programmatic[plot_idx] is None):
            return
        last0, last1 = programmatic[plot_idx]
        tolerance = max(1e-6, abs(last1 - last0) * 0.01)
        x_changed = not (abs(x0 - last0) <= tolerance and abs(x1 - last1) <= tolerance)
        stacks, _times, snapshots = self._ensure_plot_undo_state()
        last_snapshot = snapshots[plot_idx]
        previous_y = last_snapshot.get("y_range") if isinstance(last_snapshot, dict) else None
        y_changed = False
        if previous_y is not None:
            try:
                old0, old1 = float(previous_y[0]), float(previous_y[1])
                y_tolerance = max(1e-9, abs(old1 - old0) * 1e-4)
                y_changed = abs(y0 - old0) > y_tolerance or abs(y1 - old1) > y_tolerance
            except (TypeError, ValueError):
                y_changed = True
        if not x_changed and not y_changed:
            return
        self.active_plot_idx = plot_idx
        if isinstance(last_snapshot, dict):
            self._push_plot_undo(plot_idx, snapshot=last_snapshot, continuous=True)
        state = self._plot_view_state(plot_idx)
        if x_changed:
            was_following = bool(state.get("follow", True))
            span = max(1.0, x1 - x0)
            state["span"] = span
            state["end"] = x1
            state["all_history"] = False
            data_max = self._plot_data_max_ms(plot_idx)
            if data_max is not None:
                width = max(1.0, float(view_box.width() or pw.width()))
                follow_tolerance = span * 8.0 / width
                # Dragging past the newest sample should re-attach to live
                # follow instead of parking on empty space.
                state["follow"] = (data_max - x1) <= follow_tolerance
                if state["follow"]:
                    state["end"] = data_max
            else:
                state["follow"] = False
            if isinstance(programmatic, list) and len(programmatic) == 3:
                programmatic[plot_idx] = (x0, x1)
            if state["follow"] and not was_following:
                clocks = getattr(self, "_plot_follow_clocks", None)
                if isinstance(clocks, list) and len(clocks) == 3:
                    clocks[plot_idx] = None
        if y_changed:
            # Manual Y zoom/pan switches the view to free Y; X-only gestures
            # keep the active auto/fixed Y mode.
            self._ensure_plot_y_modes()[plot_idx] = "free"
            self.canvas_fixed_ranges[plot_idx] = None
            if hasattr(pw, "set_auto_y_enabled"):
                pw.set_auto_y_enabled(False)
        self._clear_plot_view_render_key(plot_idx)
        self._remember_plot_snapshot(plot_idx)
        self._refresh_plot_status()
        if x_changed:
            self._schedule_plot_history(plot_idx)
            QTimer.singleShot(0, lambda idx=plot_idx: self._refresh_plot_after_user_view(idx))

    def _refresh_plot_after_user_view(self, plot_idx):
        if self.layout_switching:
            return
        try:
            self.update_plot_canvas(force=bool(self.is_frozen))
        except Exception:
            pass

    def set_plot_time_window(self, plot_idx, seconds):
        if not 0 <= int(plot_idx) < 3:
            return
        self._push_plot_undo(
            plot_idx, snapshot=self._snapshot_plot_view(plot_idx), continuous=False
        )
        state = self._plot_view_state(plot_idx)
        if int(seconds) <= 0:
            state["all_history"] = True
            state["span"] = float(getattr(self, "max_display_duration_ms", 5000.0))
        else:
            state["all_history"] = False
            state["span"] = float(seconds) * 1000.0
        state["follow"] = True
        state["end"] = None
        self.active_plot_idx = int(plot_idx)
        clocks = getattr(self, "_plot_follow_clocks", None)
        if isinstance(clocks, list) and len(clocks) == 3:
            clocks[plot_idx] = None
        self._clear_plot_view_render_key(plot_idx)
        self._schedule_plot_history(plot_idx)
        self._refresh_plot_status()
        self.update_plot_canvas(force=True)
        self._remember_plot_snapshot(plot_idx)

    def follow_latest_plot(self, plot_idx):
        if not 0 <= int(plot_idx) < 3:
            return
        self._push_plot_undo(
            plot_idx, snapshot=self._snapshot_plot_view(plot_idx), continuous=False
        )
        state = self._plot_view_state(plot_idx)
        state["follow"] = True
        state["end"] = None
        self.active_plot_idx = int(plot_idx)
        clocks = getattr(self, "_plot_follow_clocks", None)
        if isinstance(clocks, list) and len(clocks) == 3:
            clocks[plot_idx] = None
        self._clear_plot_view_render_key(plot_idx)
        self._schedule_plot_history(plot_idx)
        self._refresh_plot_status()
        self.update_plot_canvas(force=True)
        self._remember_plot_snapshot(plot_idx)

    def follow_latest_from_overview(self, plot_idx):
        """Double-click on the bottom time overview bar: jump to latest data."""
        plot_idx = int(plot_idx)
        if not 0 <= plot_idx < 3 or self.layout_switching:
            return
        if self.plot_modes[plot_idx] != "time":
            return
        self.active_plot_idx = plot_idx
        self.follow_latest_plot(plot_idx)
        if hasattr(self, "lbl_status_text"):
            self.lbl_status_text.setText(f"CH{plot_idx + 1} 已跟随最新数据")

    def finish_canvas_auto_adapt(self):
        adapted = 0
        for plot_idx in range(3):
            if self.plot_modes[plot_idx] != "time":
                continue
            if self.apply_plot_y_adapt(
                plot_idx, center=False, auto=False, record_undo=True, refresh=False
            ):
                adapted += 1
        if adapted:
            self._refresh_plot_status()
            self.schedule_workspace_save()
            if hasattr(self, "lbl_status_text"):
                self.lbl_status_text.setText(f"已适配 {adapted} 个波形视图")
            self.update_plot_canvas(force=True)
        elif hasattr(self, "lbl_status_text"):
            self.lbl_status_text.setText("暂无有效波形数据，稍后再试")

    def reset_canvas_adapt_ranges(self):
        self.canvas_fixed_ranges = [None, None, None]
        self._plot_normalization_bounds = [{}, {}, {}]
        self._reset_plot_view_states()
        self._invalidate_plot_history()
        self._clear_plot_undo()
        keys = getattr(self, "_plot_render_keys", None)
        if isinstance(keys, list) and len(keys) == 3:
            keys[:] = [None, None, None]
        for plot_idx, plot_widget in enumerate(getattr(self, 'plot_widgets', [])):
            if self.plot_modes[plot_idx] == "fft":
                continue
            try: plot_widget.getViewBox().enableAutoRange(axis=pg.ViewBox.YAxis, enable=True)
            except Exception: pass

    @staticmethod
    def _plot_data_view(timestamps, values, start_idx, stop=None):
        count = min(len(timestamps), len(values))
        if stop is not None:
            count = min(count, max(0, int(stop)))
        if start_idx >= count:
            return None, None
        if isinstance(timestamps, SampleBuffer) and isinstance(values, SampleBuffer):
            return timestamps.view_slice(start_idx, count), values.view_slice(start_idx, count)
        return (
            np.asarray(timestamps[start_idx:count], dtype=np.float64),
            np.asarray(values[start_idx:count], dtype=np.float64),
        )

    @staticmethod
    def _plot_find_start(timestamps, value, count):
        if isinstance(timestamps, SampleBuffer):
            return min(int(timestamps.searchsorted(value)), count)
        return bisect.bisect_left(timestamps, value, 0, count)

    @staticmethod
    def _plot_find_end(timestamps, value, count):
        if isinstance(timestamps, SampleBuffer):
            view = timestamps.view_slice(0, count)
            return min(int(np.searchsorted(view, value, side="right")), count)
        return bisect.bisect_right(timestamps, value, 0, count)

    @staticmethod
    def _downsample_plot_arrays(x_values, y_values, max_points=4000):
        """Return peak-preserving display data with a bounded render cost.

        Bins use an absolute power-of-two time grid (same idea as EmberProbe's
        ``columnBin``) so the reduced envelope does not shimmer while the live
        window scrolls; each bin keeps its first, minimum, maximum and last
        sample, mirroring ``envelopeIndices``.
        """
        envelope = _plot_envelope(x_values, y_values, max_points)
        if envelope is None:
            return np.asarray([], dtype=np.float64), np.asarray([], dtype=np.float64)
        return envelope[0], envelope[1]

    def _plot_band_items(self, plot_idx):
        band_dict = getattr(self, "plot_band_dict", None)
        if not isinstance(band_dict, list) or len(band_dict) != 3:
            band_dict = [{}, {}, {}]
            self.plot_band_dict = band_dict
        return band_dict[plot_idx]

    def _remove_plot_band(self, plot_idx, path):
        curves = getattr(self, "plot_curves_dict", None)
        if not isinstance(curves, list) or plot_idx >= len(curves):
            return
        curve = curves[plot_idx].get(path)
        if curve is not None and hasattr(curve, "set_bands"):
            curve.set_bands([])

    def _clear_plot_bands(self, plot_idx):
        curves = getattr(self, "plot_curves_dict", None)
        if not isinstance(curves, list) or plot_idx >= len(curves):
            return
        for curve in curves[plot_idx].values():
            if hasattr(curve, "set_bands"):
                curve.set_bands([])

    def _update_plot_band(self, plot_idx, pw, path, bands, band_items):
        curve = self.plot_curves_dict[plot_idx].get(path)
        if curve is not None and hasattr(curve, "set_bands"):
            curve.set_bands(bands)

    @classmethod
    def _display_plot_data(cls, timestamps, values, start_idx, max_points=4000):
        """Return peak-preserving display data with a bounded render cost."""
        x_values, y_values = cls._plot_data_view(timestamps, values, start_idx)
        if x_values is None:
            return np.asarray([], dtype=np.float64), np.asarray([], dtype=np.float64)
        return cls._downsample_plot_arrays(x_values, y_values, max_points)

    def _install_plot_paint_probes(self):
        probe = _PlotPaintProbe(self)
        self._plot_paint_probe = probe
        for pw in self.plot_widgets:
            pw.viewport().installEventFilter(probe)

    def _follow_plot_edge(self, plot_idx, data_max_ms, now_s):
        """Return the smooth-follow right edge for one live plot.

        Port of EmberProbe's follow clock: the view edge trails the newest
        committed sample by about one commit interval and keeps advancing at
        real-time speed between sample bursts, so the trace glides instead of
        jumping one sample spacing per frame. It never passes the newest
        sample and settles once sampling stops.
        """
        clocks = getattr(self, "_plot_follow_clocks", None)
        if not isinstance(clocks, list) or len(clocks) != 3:
            clocks = [None, None, None]
            self._plot_follow_clocks = clocks
        if data_max_ms is None:
            clocks[plot_idx] = None
            return None
        data_max_ms = float(data_max_ms)
        clock = clocks[plot_idx]
        if clock is None or data_max_ms < clock["data_max"] - 1e-6:
            clock = {"edge": data_max_ms, "data_max": data_max_ms,
                     "committed": now_s, "last": now_s, "interval": 0.08}
            clocks[plot_idx] = clock
            return clock["edge"]
        elapsed = max(0.0, now_s - clock["last"])
        if elapsed > 0.5:
            # Resumed after a freeze/pause: restart the clock at live data.
            clock.update(edge=data_max_ms, data_max=data_max_ms,
                         committed=now_s, last=now_s, interval=0.08)
            return clock["edge"]
        if data_max_ms > clock["data_max"] + 1e-9:
            commit_gap = max(0.0, now_s - clock["committed"])
            if commit_gap <= 2.0:
                clock["interval"] += 0.2 * (commit_gap - clock["interval"])
            else:
                clock["interval"] = 0.08
            clock["committed"] = now_s
            clock["data_max"] = data_max_ms
        data_max = clock["data_max"]
        edge = clock["edge"]
        target = (data_max - clock["interval"] * 1000.0 - 16.0
                  + max(0.0, now_s - clock["committed"]) * 1000.0)
        rate = max(0.9, min(1.1, 1.0 + (target - edge) / 1000.0))
        clock["edge"] = edge = max(edge, min(data_max, edge + elapsed * 1000.0 * rate))
        clock["last"] = now_s
        return edge

    def update_plot_canvas(self, force=False):
        if (self.is_frozen and not force) or self.layout_switching:
            if self.is_frozen and not force and not self.layout_switching:
                self._plot_last_tick = time.perf_counter()
            return
        frame_start = time.perf_counter()
        timer = getattr(self, "timer_plot", None)
        previous_tick = getattr(self, "_plot_last_tick", None)
        self._plot_last_tick = frame_start
        layout_id = self.current_layout_id
        for plot_idx in range(3):
            visible = plot_idx == 0 or (plot_idx == 1 and layout_id >= 2) or (plot_idx == 2 and layout_id >= 3)
            if visible and self.plot_modes[plot_idx] == "fft":
                self._update_fft_plot(plot_idx)

        render_keys = getattr(self, "_plot_render_keys", None)
        if not isinstance(render_keys, list) or len(render_keys) != 3:
            render_keys = [None, None, None]
            self._plot_render_keys = render_keys

        snapshots = []
        with QMutexLocker(self.buffer_mutex):
            for i in range(3):
                if self.plot_modes[i] == "fft":
                    continue
                active_paths = list(self.plot_active_paths[i])
                self.plot_legends[i].setVisible(bool(active_paths))
                if i >= 1 and layout_id < 2:
                    continue
                if i == 2 and layout_id < 3:
                    continue
                pw = self.plot_widgets[i]
                if pw.isHidden() or not pw.isVisible() or pw.width() <= 20 or pw.height() <= 20:
                    continue
                try:
                    if not pw.getPlotItem().scene():
                        continue
                except Exception:
                    continue
                fixed_range = self.canvas_fixed_ranges[i]
                ch_paths = self.ch_paths
                ch_index_by_path = {path: index for index, path in enumerate(ch_paths)}
                ch_idx = next((ch_index_by_path[path] for path in active_paths
                               if path in ch_index_by_path), -1)
                view_state = self._plot_view_state(i)
                follow_live = bool(view_state.get("follow", True))
                x_span = max(1.0, float(view_state.get("span", self.max_display_duration_ms)))
                data_max_ms = None
                if ch_idx != -1 and self.ch_time_stamps[ch_idx]:
                    data_max_ms = self.ch_time_stamps[ch_idx][-1]
                if follow_live:
                    edge_ms = self._follow_plot_edge(i, data_max_ms, frame_start)
                    if view_state.get("all_history"):
                        max_x = (edge_ms if edge_ms is not None
                                 else (time.time() - self.start_time) * 1000.0)
                        min_x = 0.0
                        x_span = max(max_x, 1.0)
                    elif edge_ms is None:
                        # No waveform data yet: keep the empty axis scrolling.
                        max_x = (time.time() - self.start_time) * 1000.0
                        min_x = max_x - x_span
                    else:
                        max_x = edge_ms
                        min_x = max_x - x_span
                else:
                    end = view_state.get("end")
                    max_x = float(end) if end is not None else x_span
                    min_x = max_x - x_span
                history_state = self._plot_history_state(i)
                query_paths = []
                need_start = None
                need_end = None
                curves = []
                versions = []
                for path in active_paths:
                    target_ch = ch_index_by_path.get(path, -1)
                    version = (path, 0, None)
                    x_view = y_view = None
                    if target_ch != -1:
                        t_data = self.ch_time_stamps[target_ch]
                        v_data = self.ch_buffers[target_ch]
                        count = min(len(t_data), len(v_data))
                        mem_first = float(t_data[0]) if count > 0 else None
                        if count > 0:
                            version = (path, count, float(t_data[count - 1]))
                        query_paths.append(path)
                        need = self._history_need_range(min_x, max_x, follow_live, mem_first)
                        if need is not None:
                            if need_start is None or need[0] < need_start:
                                need_start = need[0]
                            if need_end is None or need[1] > need_end:
                                need_end = need[1]
                        x_view, y_view = self._combine_plot_series(
                            path, t_data, v_data, count, min_x, max_x,
                            follow_live, mem_first, history_state,
                        )
                    if x_view is not None:
                        curves.append((path, x_view, y_view))
                    versions.append(version)
                history_request = None
                if query_paths and need_start is not None:
                    q_start, q_end = self._history_query_bounds(need_start, need_end, x_span)
                    bounds = history_state.get("bounds")
                    covered = (history_state.get("paths") == tuple(query_paths)
                               and bounds is not None
                               and bounds[0] <= need_start + 1e-6
                               and bounds[1] >= need_end - 1e-6)
                    pending_key = history_state.get("pending_key")
                    request_key = (tuple(query_paths), round(q_start, 3), round(q_end, 3))
                    if not covered and pending_key != request_key:
                        history_request = request_key
                key = (layout_id, tuple(active_paths), fixed_range,
                       pw.width(), pw.height(), tuple(versions))
                if curves:
                    # Smooth-follow scrolling changes the view even without new
                    # samples; quantize so a settled axis stops repainting.
                    key = key + (round(min_x * 4.0), round(max_x * 4.0))
                elif active_paths:
                    # Keep the empty live axis scrolling like before.
                    key = key + (int(time.time() * 20.0),)
                snapshots.append((i, pw, active_paths, curves, min_x, max_x,
                                  fixed_range, key, history_request))

        drew_any = False
        for (i, pw, active_paths, curves, min_x, max_x,
             fixed_range, key, history_request) in snapshots:
            if history_request is not None:
                self._schedule_plot_history(i, history_request)
            if not force and render_keys[i] == key:
                continue
            curves_map = self.plot_curves_dict[i]
            band_items = self._plot_band_items(i)
            self._plot_range_guard = getattr(self, "_plot_range_guard", 0) + 1
            try:
                pw.setXRange(min_x, max_x, padding=0)
                for pk in list(curves_map.keys()):
                    if pk not in active_paths and pk in curves_map:
                        self.plot_legends[i].removeItem(pk)
                        pw.removeItem(curves_map[pk])
                        del curves_map[pk]
                        self._remove_plot_band(i, pk)

                # First/min/max/last envelope points per absolute pixel-aligned
                # column; noisy runs become translucent min/max bands.
                max_points = max(1600, min(6000, int(pw.width()) * 4))
                view_box = pw.getViewBox()
                y_range = (fixed_range[2:4] if fixed_range is not None
                           else view_box.viewRange()[1])
                y_span = float(y_range[1]) - float(y_range[0])
                plot_height = float(view_box.height() or pw.height())
                px_per_y = plot_height / y_span if y_span > 0 else 0.0
                visible_y_min = np.inf
                visible_y_max = -np.inf
                curved_paths = set()
                normalize_enabled = bool(getattr(self, "plot_normalize_enabled", False))
                norm_bounds = {}
                for path, x_view, y_view in curves:
                    try:
                        y_work = np.asarray(y_view, dtype=float)
                    except (TypeError, ValueError):
                        y_work = None
                    gain = float(self._curve_display(path)["gain"])
                    if y_work is not None and abs(gain - 1.0) > 1e-15:
                        y_work = y_work * gain
                    if normalize_enabled and y_work is not None:
                        finite = y_work[np.isfinite(y_work)]
                        if finite.size:
                            n_lo = float(np.min(finite))
                            n_hi = float(np.max(finite))
                        else:
                            n_lo, n_hi = 0.0, 1.0
                        norm_bounds[path] = (n_lo, n_hi)
                        if n_hi > n_lo:
                            y_work = (y_work - n_lo) / (n_hi - n_lo)
                        else:
                            y_work = np.where(np.isfinite(y_work), 0.5, np.nan)
                    series = _render_segments(x_view, y_work, max_points, px_per_y)
                    if series is None:
                        curve = curves_map.get(path)
                        if curve is not None:
                            curve.setData([], [])
                        self._update_plot_band(i, pw, path, [], band_items)
                        curved_paths.add(path)
                        continue
                    line_x, line_y, bands, y_lo, y_hi = series
                    visible_y_min = min(visible_y_min, y_lo)
                    visible_y_max = max(visible_y_max, y_hi)
                    if path not in curves_map:
                        curves_map[path] = _create_plot_curve(
                            pw, self._curve_pen(path), name=path
                        )
                        curves_map[path].setClipToView(True)
                    curves_map[path].setData(line_x, line_y)
                    self._update_plot_band(i, pw, path, bands, band_items)
                    curved_paths.add(path)
                norm_list = getattr(self, "_plot_normalization_bounds", None)
                if not isinstance(norm_list, list) or len(norm_list) != 3:
                    norm_list = [{}, {}, {}]
                    self._plot_normalization_bounds = norm_list
                norm_list[i] = norm_bounds
                for path in active_paths:
                    if path not in curved_paths:
                        self._update_plot_band(i, pw, path, [], band_items)

                mode = self._plot_y_mode(i)
                y_bounds_valid = visible_y_min <= visible_y_max
                if mode == "free":
                    self.canvas_fixed_ranges[i] = None
                    if hasattr(pw, "set_auto_y_enabled") and not self.is_frozen:
                        pw.set_auto_y_enabled(False)
                elif mode.startswith("fixed"):
                    center = mode == "fixed_center"
                    if fixed_range is None:
                        if y_bounds_valid:
                            fitted = self._fit_plot_y_range(
                                visible_y_min, visible_y_max, center=center
                            )
                            if fitted is not None:
                                y_lower, y_upper = fitted
                                self.canvas_fixed_ranges[i] = (
                                    min_x, max_x, y_lower, y_upper
                                )
                                self._apply_plot_y_range_guarded(i, y_lower, y_upper)
                    elif y_bounds_valid:
                        y_lower, y_upper = fixed_range[2], fixed_range[3]
                        if visible_y_min < y_lower or visible_y_max > y_upper:
                            # One-shot fit keeps its Y range while the waveform
                            # fits, but expands when new peaks would be clipped.
                            fitted = self._fit_plot_y_range(
                                visible_y_min, visible_y_max, center=center
                            )
                            if fitted is not None:
                                y_lower, y_upper = fitted
                                self.canvas_fixed_ranges[i] = (
                                    fixed_range[0], fixed_range[1], y_lower, y_upper
                                )
                                self._apply_plot_y_range_guarded(i, y_lower, y_upper)
                else:
                    # Auto fit modes; frozen views keep their current Y range.
                    self.canvas_fixed_ranges[i] = None
                    if y_bounds_valid and not self.is_frozen:
                        fitted = self._fit_plot_y_range(
                            visible_y_min, visible_y_max,
                            center=(mode == "auto_center"),
                        )
                        if fitted is not None:
                            y_lower, y_upper = fitted
                            self._apply_plot_auto_y_guarded(
                                i, y_lower, y_upper, enabled=True
                            )
                if self.plot_modes[i] == "time" and hasattr(pw, "set_time_overview"):
                    data_max_overview = self._plot_data_max_ms(i)
                    overview_high = max(
                        float(max_x),
                        float(data_max_overview) if data_max_overview is not None else 0.0,
                        1.0,
                    )
                    pw.set_time_overview((0.0, overview_high))
                elif hasattr(pw, "set_time_overview"):
                    pw.set_time_overview(None)
                programmatic = getattr(self, "_plot_programmatic_x", None)
                if not isinstance(programmatic, list) or len(programmatic) != 3:
                    programmatic = [None, None, None]
                    self._plot_programmatic_x = programmatic
                programmatic[i] = (min_x, max_x)
                render_keys[i] = key
                drew_any = True
            except Exception:
                pass
            finally:
                self._plot_range_guard = max(
                    0, getattr(self, "_plot_range_guard", 1) - 1
                )

        if not self.layout_switching:
            for idx in range(3):
                if idx < len(getattr(self, "plot_widgets", [])):
                    self._remember_plot_snapshot(idx)

        frame_ms = (time.perf_counter() - frame_start) * 1000.0
        previous_prep = getattr(self, "_plot_work_ms", 0.0)
        prep_ms = (frame_ms if previous_prep <= 0.0
                   else previous_prep + 0.2 * (frame_ms - previous_prep))
        self._plot_work_ms = prep_ms
        if timer is not None and timer.isActive() and drew_any:
            # EmberProbe's draw() rule: interval = clamp(2 x drawDuration,
            # 16..80 ms). Paint time comes from _PlotPaintProbe.
            draw_ms = prep_ms + getattr(self, "_plot_paint_ms", 0.0)
            target = int(max(16, min(80, round(draw_ms * 2.0))))
            if target != int(timer.interval()):
                timer.setInterval(target)

    def _nearest_fft_sample(self, plot_idx, scene_pos, max_distance=34.0):
        result_map = self.fft_results[plot_idx]
        if not result_map:
            return None
        settings = normalize_fft_settings(self.fft_settings[plot_idx])
        view_box = self.plot_widgets[plot_idx].getViewBox()
        mouse_frequency = view_box.mapSceneToView(scene_pos).x()
        candidates = []
        for path, result in result_map.items():
            frequencies = result["frequencies"]
            amplitudes = result["amplitudes"]
            display_values = spectrum_display_values(
                amplitudes, result["fundamental_amplitude"],
                settings["scale"], settings["db_floor"],
            )
            index = int(np.searchsorted(frequencies, mouse_frequency))
            for candidate in {max(0, min(len(frequencies) - 1, index)),
                              max(0, min(len(frequencies) - 1, index - 1))}:
                candidates.append({
                    "path": path,
                    "frequency": float(frequencies[candidate]),
                    "display_value": float(display_values[candidate]),
                    "amplitude": float(amplitudes[candidate]),
                    "harmonic": None,
                })
            for harmonic in result["harmonics"]:
                harmonic_display = spectrum_display_values(
                    [harmonic["amplitude"]], result["fundamental_amplitude"],
                    settings["scale"], settings["db_floor"],
                )[0]
                candidates.append({
                    "path": path,
                    "frequency": float(harmonic["frequency_hz"]),
                    "display_value": float(harmonic_display),
                    "amplitude": float(harmonic["amplitude"]),
                    "harmonic": harmonic,
                })

        best = None
        best_distance_sq = float(max_distance) ** 2
        for candidate in candidates:
            scene_point = view_box.mapViewToScene(QPointF(
                candidate["frequency"], candidate["display_value"]
            ))
            distance_sq = ((scene_point.x() - scene_pos.x()) ** 2
                           + (scene_point.y() - scene_pos.y()) ** 2)
            if distance_sq <= best_distance_sq:
                best_distance_sq = distance_sq
                best = candidate
        return best

    def _handle_fft_mouse_move(self, pos, plot_idx):
        plot = self.plot_widgets[plot_idx]
        if plot.isHidden() or not plot.isVisible() or plot.width() <= 20 or plot.height() <= 20:
            return
        view_box = plot.getViewBox()
        if not view_box.sceneBoundingRect().contains(pos):
            return
        nearest = self._nearest_fft_sample(plot_idx, pos)
        if nearest is None:
            self.hover_dots[plot_idx].setVisible(False)
            self.hover_labels[plot_idx].setVisible(False)
            return
        frequency = nearest["frequency"]
        display_value = nearest["display_value"]
        path = nearest["path"]
        point_key = (path, frequency, display_value, bool(nearest["harmonic"]))
        if point_key == self.hover_last_point[plot_idx]:
            return
        self.hover_last_point[plot_idx] = point_key
        self.v_lines[plot_idx].setPos(frequency)
        self.v_lines[plot_idx].setVisible(True)
        self.h_lines[plot_idx].setPos(display_value)
        self.h_lines[plot_idx].setVisible(True)
        self.hover_dots[plot_idx].setData(
            [frequency], [display_value], brush=pg.mkBrush(self._curve_color(path))
        )
        self.hover_dots[plot_idx].setVisible(True)
        scale = normalize_fft_settings(self.fft_settings[plot_idx])["scale"]
        display_text = (
            f"{display_value:.4g}%" if scale == "percent" else
            (f"{display_value:.4g} dBc" if scale == "dbc" else f"{display_value:.6g}")
        )
        harmonic = nearest["harmonic"]
        if harmonic:
            details = (
                f"H{harmonic['order']} · {frequency:.6g} Hz\n"
                f"相对基波 {harmonic['percent']:.4g}% · 幅值 {harmonic['amplitude']:.6g}"
            )
        else:
            details = (
                f"f: {frequency:.6g} Hz · {display_text}\n"
                f"线性幅值 {nearest['amplitude']:.6g}"
            )
        self.hover_labels[plot_idx].setText(f" {path}\n {details} ")
        self.hover_labels[plot_idx].setPos(frequency, display_value)
        self.hover_labels[plot_idx].setVisible(True)

    def handle_plot_mouse_move(self, pos, plot_idx, max_distance=34.0):
        if 0 <= plot_idx < 3 and getattr(self, "active_plot_idx", 0) != plot_idx:
            self.active_plot_idx = plot_idx
            try:
                self._refresh_plot_status()
            except Exception:  # noqa: BLE001
                pass
        if not self.is_frozen or self.layout_switching: return
        if self.plot_modes[plot_idx] == "fft":
            try:
                self._handle_fft_mouse_move(pos, plot_idx)
            except (IndexError, KeyError, TypeError, ValueError, RuntimeError):
                pass
            return
        if self.measurement_mode:
            return
        pw = self.plot_widgets[plot_idx]
        if pw.isHidden() or not pw.isVisible() or pw.width() <= 20 or pw.height() <= 20: return

        try:
            if not pw.getPlotItem().scene(): return
            view_box = pw.getViewBox()
            if not view_box.sceneBoundingRect().contains(pos):
                return
            mouse_point = view_box.mapSceneToView(pos)
            if self.v_lines[plot_idx]:
                self.v_lines[plot_idx].setPos(mouse_point.x())
                self.v_lines[plot_idx].setVisible(True)
            if self.h_lines[plot_idx]:
                self.h_lines[plot_idx].setPos(mouse_point.y())
                self.h_lines[plot_idx].setVisible(True)

            nearest = self._nearest_visible_sample(
                plot_idx, pos, max_distance=max_distance
            )
            if nearest is None:
                self.hover_dots[plot_idx].setVisible(False)
                self.hover_labels[plot_idx].setVisible(False)
                return
            exact_x, draw_y, _display_channel, path = nearest
            scaled_value = self._curve_value_from_draw(plot_idx, path, draw_y)
            point_key = (path, exact_x, draw_y, scaled_value)
            if point_key == self.hover_last_point[plot_idx]:
                return
            self.hover_last_point[plot_idx] = point_key

            if self.hover_dots[plot_idx]:
                self.hover_dots[plot_idx].setData(
                    [exact_x], [draw_y], brush=pg.mkBrush(self._curve_color(path))
                )
                self.hover_dots[plot_idx].setVisible(True)

            if self.hover_labels[plot_idx]:
                value_text = self._format_curve_display(path, scaled_value)
                gain = self._curve_display(path)["gain"]
                gain_text = f" (×{gain:g})" if abs(gain - 1.0) > 1e-12 else ""
                self.hover_labels[plot_idx].setText(
                    f" {path}\n t: {exact_x:.1f} ms  ·  v: {value_text}{gain_text} "
                )
                self.hover_labels[plot_idx].setPos(exact_x, draw_y)
                self.hover_labels[plot_idx].setVisible(True)
        except Exception:
            pass

    def show_plot_context_menu(self, pos, plot_idx):
        """Show only MCU Studio actions; never expose pyqtgraph's internal menu."""
        if self.layout_switching:
            return
        pw = self.plot_widgets[plot_idx]
        if pw.isHidden() or not pw.isVisible():
            return
        self.active_plot_idx = int(plot_idx)
        self._refresh_plot_status()

        menu = RoundedMenu(self)
        menu.setStyleSheet(self.popup_menu_style)
        stacks, _times, _snapshots = self._ensure_plot_undo_state()
        undo_action = menu.addAction("撤销上一视图    Ctrl+Z")
        undo_action.setEnabled(bool(stacks[plot_idx]))
        menu.addSeparator()
        scalar_items = self._debug_scalar_items()
        channel_menu = menu.addMenu(f"添加变量到 CH{plot_idx + 1}")
        if not scalar_items:
            unavailable = channel_menu.addAction("调试窗口中暂无标量变量")
            unavailable.setEnabled(False)
        else:
            for _slot, title, items in scalar_items:
                window_menu = channel_menu.addMenu(title)
                for item in items:
                    path = item.data(0, Qt.ItemDataRole.UserRole) or item.text(0)
                    action = window_menu.addAction(path)
                    action.setCheckable(True)
                    action.setChecked(path in self.plot_active_paths[plot_idx])
                    action.triggered.connect(
                        lambda checked=False, tree_item=item, target_plot=plot_idx:
                        self.bind_tree_item_to_channel(target_plot, tree_item)
                        if checked else self.set_plot_channel_visible(
                            tree_item.data(0, Qt.ItemDataRole.UserRole) or tree_item.text(0),
                            target_plot,
                            False,
                        )
                    )
            channel_menu.addSeparator()
            clear_from_channel_menu = channel_menu.addAction(
                f"清空 CH{plot_idx + 1} 全部变量"
            )
            clear_from_channel_menu.setEnabled(bool(self.plot_active_paths[plot_idx]))
        if not scalar_items:
            clear_from_channel_menu = None

        clear_plot_action = menu.addAction(f"清空 CH{plot_idx + 1} 全部变量")
        clear_plot_action.setEnabled(bool(self.plot_active_paths[plot_idx]))
        menu.addSeparator()
        visible_menu = menu.addMenu("本图显示通道")
        for path in list(self.plot_active_paths[plot_idx]):
            action = visible_menu.addAction(self._color_icon(self._curve_color(path)), path)
            action.setCheckable(True)
            action.setChecked(True)
            action.triggered.connect(
                lambda checked, p=path, target_plot=plot_idx:
                self.set_plot_channel_visible(p, target_plot, checked)
            )
        if not self.plot_active_paths[plot_idx]:
            empty = visible_menu.addAction("当前 CH 暂无变量")
            empty.setEnabled(False)

        color_menu = menu.addMenu("曲线颜色")
        if self.plot_active_paths[plot_idx]:
            for path in self.plot_active_paths[plot_idx]:
                path_menu = color_menu.addMenu(path)
                path_menu.setIcon(self._color_icon(self._curve_color(path)))
                self._populate_curve_color_menu(path_menu, path)
        else:
            empty = color_menu.addAction("当前 CH 暂无变量")
            empty.setEnabled(False)

        style_actions = {}
        style_menu = menu.addMenu("变量显示样式")
        if self.plot_active_paths[plot_idx]:
            for path in self.plot_active_paths[plot_idx]:
                path_menu = style_menu.addMenu(path)
                curve_style = self._curve_display(path)
                base_menu = path_menu.addMenu("显示进制")
                for base_key, base_label in CURVE_BASES:
                    action = base_menu.addAction(base_label)
                    action.setCheckable(True)
                    action.setChecked(base_key == curve_style["base"])
                    style_actions[action] = (
                        lambda variable=path, selected=base_key:
                        self.set_curve_base(variable, selected)
                    )
                line_menu = path_menu.addMenu("线型")
                for line_key, line_label in CURVE_LINE_STYLES:
                    action = line_menu.addAction(line_label)
                    action.setCheckable(True)
                    action.setChecked(line_key == curve_style["line"])
                    style_actions[action] = (
                        lambda variable=path, selected=line_key:
                        self.set_curve_line_style(variable, selected)
                    )
                gain_action = path_menu.addAction(f"临时增益…（当前 ×{curve_style['gain']:g}）")
                style_actions[gain_action] = (
                    lambda variable=path: self._prompt_curve_gain(variable)
                )
                plus_action = path_menu.addAction("增益 +0.1")
                style_actions[plus_action] = (
                    lambda variable=path:
                    self.set_curve_gain(variable, self._curve_display(variable)["gain"] + 0.1)
                )
                minus_action = path_menu.addAction("增益 -0.1")
                style_actions[minus_action] = (
                    lambda variable=path:
                    self.set_curve_gain(variable, self._curve_display(variable)["gain"] - 0.1)
                )
        else:
            empty = style_menu.addAction("当前 CH 暂无变量")
            empty.setEnabled(False)

        menu.addSeparator()
        display_menu = menu.addMenu("显示模式")
        time_action = display_menu.addAction("时域波形")
        time_action.setCheckable(True)
        time_action.setChecked(self.plot_modes[plot_idx] == "time")
        fft_action = display_menu.addAction("频域分析（FFT）")
        fft_action.setCheckable(True)
        fft_action.setChecked(self.plot_modes[plot_idx] == "fft")
        fft_settings_action = menu.addAction("FFT 参数…")
        fft_settings_action.setEnabled(bool(self.plot_active_paths[plot_idx]))
        menu.addSeparator()
        measure_action = menu.addAction("两点差值测量")
        measure_action.setCheckable(True)
        measure_action.setChecked(self.measurement_mode)
        measure_action.setEnabled(self.plot_modes[plot_idx] == "time")
        detail_action = menu.addAction("测量分析（区间统计 / 阶跃响应）…")
        detail_action.setEnabled(self.plot_modes[plot_idx] == "time")
        adapt_menu = menu.addMenu("纵轴适配")
        adapt_actions = {}
        current_mode = self._plot_y_mode(plot_idx)
        for label, center, auto, mode_key in (
            ("单次居中留白", True, False, "fixed_center"),
            ("单次全屏适配", False, False, "fixed_full"),
            ("自动居中留白", True, True, "auto_center"),
            ("自动全屏适配", False, True, "auto_full"),
        ):
            action = adapt_menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(current_mode == mode_key)
            action.setEnabled(self.plot_modes[plot_idx] == "time")
            adapt_actions[action] = (center, auto)
        adapt_menu.addSeparator()
        fit_now_action = adapt_menu.addAction("按当前可见曲线适配（不改时间窗）")
        fit_now_action.setEnabled(self.plot_modes[plot_idx] == "time")
        normalize_action = menu.addAction("归一化曲线（0~1 比较）")
        normalize_action.setCheckable(True)
        normalize_action.setChecked(bool(getattr(self, "plot_normalize_enabled", False)))
        normalize_action.setEnabled(self.plot_modes[plot_idx] == "time")
        window_menu = menu.addMenu("时间窗口")
        window_actions = {}
        for label, seconds in (("5 秒", 5), ("10 秒", 10), ("30 秒", 30),
                               ("60 秒", 60), ("全部历史", 0)):
            action = window_menu.addAction(label)
            action.setEnabled(self.plot_modes[plot_idx] == "time")
            window_actions[action] = seconds
        follow_action = menu.addAction("跟随最新数据")
        follow_action.setEnabled(
            self.plot_modes[plot_idx] == "time"
            and not self._plot_view_state(plot_idx).get("follow", True)
        )
        clear_action = menu.addAction("清除测量标记")
        clear_action.setEnabled(any(self.measurement_points))
        menu.addSeparator()
        export_action = menu.addAction("导出采样 CSV…")
        replay_action = menu.addAction("全速录波历史…")
        clear_history_action = menu.addAction("清空历史采样数据…")
        chosen = menu.exec(pw.mapToGlobal(pos))
        if chosen is None:
            return
        if chosen == undo_action:
            self.undo_plot_view(plot_idx)
        elif chosen == clear_plot_action or (
            clear_from_channel_menu is not None and chosen == clear_from_channel_menu
        ):
            self.clear_plot_channel_variables(plot_idx)
        elif chosen == time_action:
            self.set_plot_mode(plot_idx, "time")
        elif chosen == fft_action:
            self.set_plot_mode(plot_idx, "fft")
        elif chosen == fft_settings_action:
            self.configure_fft(plot_idx)
        elif chosen == measure_action:
            self.toggle_measurement_mode(measure_action.isChecked())
        elif chosen == detail_action:
            self.open_measurement_detail(plot_idx)
        elif chosen in adapt_actions:
            center, auto = adapt_actions[chosen]
            if not self.apply_plot_y_adapt(plot_idx, center=center, auto=auto):
                if hasattr(self, "lbl_status_text"):
                    self.lbl_status_text.setText("纵轴适配：当前视图暂无有效波形数据")
        elif chosen == fit_now_action:
            if not self.apply_plot_y_adapt(plot_idx, center=False, auto=False):
                if hasattr(self, "lbl_status_text"):
                    self.lbl_status_text.setText("纵轴适配：当前视图暂无有效波形数据")
        elif chosen == normalize_action:
            self.toggle_plot_normalization(normalize_action.isChecked())
        elif chosen in style_actions:
            style_actions[chosen]()
        elif chosen == follow_action:
            self.follow_latest_plot(plot_idx)
        elif chosen in window_actions:
            self.set_plot_time_window(plot_idx, window_actions[chosen])
        elif chosen == clear_action:
            self.clear_measurements()
        elif chosen == export_action:
            self.export_variable_csv()
        elif chosen == replay_action:
            from ..recording_browser import RecordingBrowser
            browser = RecordingBrowser(self)
            browser.show()
        elif chosen == clear_history_action:
            self.clear_saved_history(background=True)

    def clear_plot_channel_variables(self, plot_idx):
        """Remove every variable bound to one waveform channel in one action."""
        plot_idx = int(plot_idx)
        paths = list(self.plot_active_paths[plot_idx])
        if not paths:
            return False
        self.plot_active_paths[plot_idx] = []
        for path in paths:
            if not any(path in active for active in self.plot_active_paths):
                self._remove_sampled_path(path)
        self.clear_measurements()
        self.refresh_ui_channel_bar()
        self.schedule_workspace_save()
        self.restart_sampling_thread()
        if hasattr(self, "lbl_status_text"):
            self.lbl_status_text.setText(f"已清空 CH{plot_idx + 1} 全部变量")
        return True

    def set_plot_channel_visible(self, path, plot_idx, visible):
        active_paths = self.plot_active_paths[plot_idx]
        if visible and path not in active_paths:
            active_paths.append(path)
        elif not visible and path in active_paths:
            active_paths.remove(path)
        if not any(path in paths for paths in self.plot_active_paths):
            self._remove_sampled_path(path)
        self.clear_measurements()
        self.refresh_ui_channel_bar()
        self.schedule_workspace_save()
        self.restart_sampling_thread()

    def _remove_sampled_path(self, path):
        if path not in self.ch_paths:
            return
        with QMutexLocker(self.buffer_mutex):
            if path not in self.ch_paths:
                return
            sample_idx = self.ch_paths.index(path)
            self.ch_paths.pop(sample_idx)
            self.ch_types.pop(sample_idx)
            self.ch_addrs.pop(sample_idx)
            self.ch_buffers.pop(sample_idx)
            self.ch_time_stamps.pop(sample_idx)
        for plot_idx, curves in enumerate(self.plot_curves_dict):
            curve = curves.pop(path, None)
            if curve is not None:
                self.plot_legends[plot_idx].removeItem(path)
                self.plot_widgets[plot_idx].removeItem(curve)
            self._remove_plot_band(plot_idx, path)

    def _color_icon(self, color):
        pixmap = QPixmap(14, 14)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(color))
        painter.drawEllipse(2, 2, 10, 10)
        painter.end()
        return QIcon(pixmap)

    def _curve_color(self, path):
        color = self.curve_colors.get(path)
        if color:
            return color
        saved = self.db.get_config(f"curve_color:{path}", "").strip()
        if saved and QColor(saved).isValid():
            color = QColor(saved).name()
        else:
            used = set(self.curve_colors.values())
            color = next((candidate for candidate in self.curve_palette if candidate not in used), None)
            if color is None:
                color = self.curve_palette[len(self.curve_colors) % len(self.curve_palette)]
            self.db.save_config(f"curve_color:{path}", color)
        self.curve_colors[path] = color
        return color

    def _populate_curve_color_menu(self, menu, path):
        current = self._curve_color(path)
        for color, name in zip(self.curve_palette, self.curve_color_names):
            action = menu.addAction(self._color_icon(color), name)
            action.setCheckable(True)
            action.setChecked(color.casefold() == current.casefold())
            action.triggered.connect(
                lambda _checked=False, variable=path, selected=color:
                self.set_curve_color(variable, selected)
            )

    def set_curve_color(self, path, color):
        normalized = QColor(color).name()
        self.curve_colors[path] = normalized
        self.db.save_config(f"curve_color:{path}", normalized)
        band_color = QColor(normalized)
        band_color.setAlphaF(BAND_FILL_ALPHA)
        band_dict = getattr(self, "plot_band_dict", None)
        for plot_idx, curves in enumerate(self.plot_curves_dict):
            curve = curves.get(path)
            if curve is not None:
                curve.setPen(self._curve_pen(path))
            if isinstance(band_dict, list) and len(band_dict) == 3:
                band_item = band_dict[plot_idx].get(path)
                if band_item is not None:
                    band_item.set_color(band_color)
        self.update_plot_canvas()
