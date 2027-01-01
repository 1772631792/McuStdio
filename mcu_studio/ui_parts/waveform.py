"""Immediate-mode waveform canvas (EmberProbe-style) for McuStudio.

Replaces the pyqtgraph scene tree for the three waveform panels with a single
QWidget that paints grid, ticks, jitter bands, curves, legend, crosshair,
measurement overlays and FFT markers directly with QPainter.  Geometry and
band images are cached per view range so hover/static repaints do no data work.
"""

from .common import (
    QBrush,
    QColor,
    QEvent,
    QFont,
    QFontMetrics,
    QImage,
    QLineF,
    QObject,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPointF,
    QPolygonF,
    QRectF,
    QSize,
    QTextDocument,
    Qt,
    QWidget,
    arrayToQPath,
    math,
    np,
    pyqtSignal,
)


BAND_FILL_ALPHA = 0.28
# Two symmetric 1px fast-path passes give the EmberProbe ~1.7px look at ~2/3
# of the draw cost of three passes (Qt's raster engine only fast-strokes 1px).
_THICK_PASSES = (0.35, -0.35)


def _as_color(value, fallback="#aab2bd"):
    if isinstance(value, QColor):
        return QColor(value)
    if isinstance(value, QPen):
        return QColor(value.color())
    if isinstance(value, QBrush):
        return QColor(value.color())
    if isinstance(value, (tuple, list)):
        try:
            return QColor(*value)
        except (TypeError, ValueError):
            return QColor(fallback)
    if isinstance(value, str):
        color = QColor(value)
        return color if color.isValid() else QColor(fallback)
    return QColor(fallback)


def _as_pen(value, fallback="#aab2bd"):
    if isinstance(value, QPen):
        return QPen(value)
    pen = QPen(_as_color(value, fallback))
    pen.setWidthF(1.7)
    return pen


def _nice_step(span, target):
    if not (math.isfinite(span) and span > 0.0) or target <= 0:
        return 1.0
    raw = float(span) / float(target)
    magnitude = 10.0 ** math.floor(math.log10(raw))
    residual = raw / magnitude
    if residual <= 1.0:
        mult = 1.0
    elif residual <= 2.0:
        mult = 2.0
    elif residual <= 2.5:
        mult = 2.5
    elif residual <= 5.0:
        mult = 5.0
    else:
        mult = 10.0
    return mult * magnitude


def _format_tick(value, step):
    if not math.isfinite(value):
        return ""
    if step >= 1.0:
        decimals = 0
    else:
        decimals = min(6, max(0, int(math.ceil(-math.log10(max(step, 1e-12))))))
    text = f"{value:.{decimals}f}"
    if text.startswith("-") and float(text) == 0.0:
        text = text[1:]
    return text


class WaveformCurve:
    """Lightweight line series with optional min/max jitter bands."""

    def __init__(self, plot, pen=None, name=None, antialias=True):
        self._plot = plot
        self._name = name
        self._pen = _as_pen(pen if pen is not None else "#30d158", "#30d158")
        self._antialias = bool(antialias)
        self.opts = {"pen": self._pen, "antialias": self._antialias}
        self.x = None
        self.y = None
        self.bands = []
        self.visible = True
        self.version = 0
        self.band_version = 0
        self._geom_key = None
        self._path = None
        self._band_key = None
        self._band_images = None

    def name(self):
        return self._name

    def setData(self, x=None, y=None, **kwargs):
        if x is None and "x" in kwargs:
            x = kwargs["x"]
        if y is None and "y" in kwargs:
            y = kwargs["y"]
        x = np.asarray([] if x is None else x, dtype=np.float64)
        if y is None:
            y = np.arange(x.size, dtype=np.float64)
        else:
            y = np.asarray(y, dtype=np.float64)
        self.x = x
        self.y = y
        self.version += 1
        self._geom_key = None
        self._plot._invalidate_layout()
        self._plot.update()

    @property
    def xData(self):
        return self.x

    @property
    def yData(self):
        return self.y

    def setPen(self, pen=None, **kwargs):
        if pen is None:
            return
        self._pen = _as_pen(pen)
        self.opts["pen"] = self._pen
        self._band_key = None
        self._band_images = None
        self._plot.update()

    def setClipToView(self, state=True):
        pass

    def setDownsampling(self, *args, **kwargs):
        pass

    def setVisible(self, visible):
        self.visible = bool(visible)
        self._plot.update()

    def isVisible(self):
        return self.visible

    def set_bands(self, bands):
        self.bands = list(bands) if bands else []
        self.band_version += 1
        self._band_key = None
        self._band_images = None
        self._plot.update()


class _Overlay:
    def __init__(self):
        self._plot = None
        self._visible = True

    def _bind(self, plot):
        self._plot = plot

    def setVisible(self, visible):
        visible = bool(visible)
        if self._visible == visible:
            return
        self._visible = visible
        if self._plot is not None:
            self._plot.update()

    def isVisible(self):
        return self._visible

    def setZValue(self, _z):
        pass


class WaveformLineOverlay(_Overlay):
    """Crosshair InfiniteLine replacement."""

    def __init__(self, angle=0, movable=False, pen=None, **kwargs):
        super().__init__()
        self.angle = angle
        self.vertical = (int(angle) % 180) == 90
        self.pos = 0.0
        self.pen = _as_pen(pen, "#7f8790")
        self._visible = False

    def setPos(self, value):
        if isinstance(value, QPointF):
            pos = float(value.x() if self.vertical else value.y())
        else:
            pos = float(value)
        if self.pos == pos:
            return
        self.pos = pos
        if self._plot is not None:
            self._plot.update()


class WaveformPolylineOverlay(_Overlay):
    """Two-point measurement line replacement."""

    def __init__(self, pen=None, **kwargs):
        super().__init__()
        self.pen = _as_pen(pen, "#bf5af2")
        self.x = []
        self.y = []

    def setData(self, x=None, y=None, **kwargs):
        self.x = list(x) if x is not None else []
        self.y = list(y) if y is not None else []
        if self._plot is not None:
            self._plot.update()

    def getData(self):
        return list(self.x), list(self.y)


class WaveformScatterOverlay(_Overlay):
    """Hover dot / measurement dots / FFT harmonic markers."""

    def __init__(self, size=10, symbol="o", pen=None, brush=None, **kwargs):
        super().__init__()
        self.size = float(size)
        self.symbol = symbol
        self.pen = _as_pen(pen, "#f0f0f0")
        self.no_pen = isinstance(pen, QPen) and pen.style() == Qt.PenStyle.NoPen
        self.default_brush = _as_color(brush, "#30d158")
        self.points = []
        self._visible = False

    def setData(self, x=None, y=None, brush=None, spots=None, **kwargs):
        if spots is not None:
            points = []
            for spot in spots:
                if not isinstance(spot, dict):
                    continue
                pos = spot.get("pos")
                if pos is None or len(pos) < 2:
                    continue
                color = _as_color(spot.get("brush"), "#30d158")
                points.append((float(pos[0]), float(pos[1]), color))
            self.points = points
        else:
            xs = [] if x is None else x
            ys = [] if y is None else y
            colors = None
            if isinstance(brush, (list, tuple)) and brush and not isinstance(brush[0], (int, float)):
                colors = [_as_color(item, "#30d158") for item in brush]
                single = None
            elif brush is not None:
                single = _as_color(brush, "#30d158")
            else:
                single = self.default_brush
            points = []
            for idx, (xi, yi) in enumerate(zip(xs, ys)):
                color = colors[idx] if colors is not None and idx < len(colors) else single
                points.append((float(xi), float(yi), QColor(color)))
            self.points = points
        if self._plot is not None:
            self._plot.update()

    def getData(self):
        xs = [point[0] for point in self.points]
        ys = [point[1] for point in self.points]
        return xs, ys


class WaveformTextOverlay(_Overlay):
    """Hover readout / FFT summary text box."""

    def __init__(self, anchor=(0, 0), color=None, fill=None, border=None, **kwargs):
        super().__init__()
        self.anchor = anchor
        self.color = _as_color(color, "#aab2bd")
        self.fill = _as_color(fill, "#1c1c1e") if fill is not None else None
        self.border = _as_color(border, "#333337") if border is not None else None
        self.pos = (0.0, 0.0)
        self._text = ""
        self._html = ""
        self._is_html = False
        self._doc = None
        self._doc_width = -1.0
        self._visible = False

    def setText(self, text):
        self._text = str(text or "")
        self._html = ""
        self._is_html = False
        self._doc = None
        if self._plot is not None:
            self._plot.update()

    def setHtml(self, text):
        self._html = str(text or "")
        self._text = ""
        self._is_html = True
        self._doc = None
        if self._plot is not None:
            self._plot.update()

    def toPlainText(self):
        if not self._is_html:
            return self._text
        if self._doc is None:
            self._ensure_doc(320.0)
        return self._doc.toPlainText() if self._doc is not None else ""

    def setPos(self, x, y=None):
        if isinstance(x, QPointF):
            self.pos = (float(x.x()), float(x.y()))
        elif y is None:
            self.pos = (float(x), float(x))
        else:
            self.pos = (float(x), float(y))
        if self._plot is not None:
            self._plot.update()

    def _ensure_doc(self, max_width):
        if self._doc is not None and abs(self._doc_width - max_width) < 1.0:
            return self._doc
        doc = QTextDocument()
        doc.setDocumentMargin(0)
        style = (
            f"<div style='color:{self.color.name()}; "
            "font-family:Microsoft YaHei, sans-serif; font-size:9pt'>"
        )
        doc.setHtml(style + self._html + "</div>")
        natural = doc.idealWidth()
        limit = max(40.0, float(max_width))
        if natural > limit:
            doc.setTextWidth(limit)
        self._doc = doc
        self._doc_width = max_width
        return doc

    def document_width(self, max_width):
        doc = self._ensure_doc(max_width)
        natural = doc.idealWidth()
        if natural > max_width:
            return max(40.0, float(max_width))
        return max(40.0, natural)


class WaveformLegend(QObject):
    """Legend model drawn inside the plot; keeps pyqtgraph-like façade."""

    def __init__(self, plot):
        super().__init__(plot)
        self._plot = plot
        self._visible = False
        self.corner = "top-left"
        self._hidden_names = set()
        self.text_color = QColor("#aab2bd")
        self.bg_color = QColor(28, 28, 30, 205)
        self.border_color = QColor("#333337")

    @property
    def items(self):
        result = {}
        for curve in self._plot._curves:
            name = curve.name()
            if name and name not in self._hidden_names:
                result[name] = curve
        return result

    def add_entry(self, name):
        self._hidden_names.discard(name)

    def removeItem(self, name):
        self._hidden_names.add(name)
        if self._plot is not None:
            self._plot.update()

    def setVisible(self, visible):
        visible = bool(visible)
        if self._visible == visible:
            return
        self._visible = visible
        if self._plot is not None:
            self._plot.update()

    def isVisible(self):
        return self._visible

    def setOffset(self, offset):
        try:
            dx, dy = offset
        except (TypeError, ValueError):
            return
        self.corner = ("top-" if dy >= 0 else "bottom-") + ("left" if dx >= 0 else "right")
        if self._plot is not None:
            self._plot.update()

    def configure(self, **kwargs):
        if "labelTextColor" in kwargs and kwargs["labelTextColor"] is not None:
            self.text_color = _as_color(kwargs["labelTextColor"])
        if "brush" in kwargs and kwargs["brush"] is not None:
            self.bg_color = _as_color(kwargs["brush"])
        if "pen" in kwargs and kwargs["pen"] is not None:
            self.border_color = _as_color(kwargs["pen"])
        if "offset" in kwargs:
            self.setOffset(kwargs["offset"])


class _AxisFacade(QObject):
    def __init__(self, plot, name):
        super().__init__(plot)
        self._plot = plot
        self.name = name
        self.labelText = "时间 (ms)" if name == "bottom" else ""
        self.labelUnits = ""
        self.pen_color = QColor("#4f5660")
        self.text_color = QColor("#aab2bd")

    def enableAutoSIPrefix(self, _enable=True):
        pass

    def setPen(self, pen=None, **kwargs):
        self.pen_color = _as_color(pen, "#4f5660")
        self._plot.update()

    def setTextPen(self, pen=None, **kwargs):
        self.text_color = _as_color(pen, "#aab2bd")
        self._plot.update()


class _PlotItemFacade:
    def __init__(self, owner):
        self._owner = owner
        self._menu_enabled = False

    def menuEnabled(self):
        return self._menu_enabled

    def setMenuEnabled(self, enabled):
        self._menu_enabled = bool(enabled)

    def scene(self):
        return self._owner._scene_proxy


class _WaveformViewBox(QObject):
    sigRangeChanged = pyqtSignal(object, object)

    def __init__(self, owner):
        super().__init__(owner)
        self._owner = owner

    def viewRange(self):
        owner = self._owner
        return [list(owner._x_range), list(owner._y_range)]

    def sceneBoundingRect(self):
        left, top, pw, ph = self._owner._layout()
        return QRectF(left, top, pw, ph)

    def mapSceneToView(self, pos):
        owner = self._owner
        left, top, pw, ph = owner._layout()
        x0, x1 = owner._x_range
        y0, y1 = owner._y_range
        fx = (float(pos.x()) - left) / pw if pw > 0 else 0.0
        fy = (float(pos.y()) - top) / ph if ph > 0 else 0.0
        return QPointF(x0 + fx * (x1 - x0), y1 - fy * (y1 - y0))

    def mapViewToScene(self, point):
        owner = self._owner
        left, top, pw, ph = owner._layout()
        x0, x1 = owner._x_range
        y0, y1 = owner._y_range
        x_span = x1 - x0
        y_span = y1 - y0
        fx = (float(point.x()) - x0) / x_span if x_span else 0.0
        fy = (y1 - float(point.y())) / y_span if y_span else 0.0
        return QPointF(left + fx * pw, top + fy * ph)

    def width(self):
        return self._owner._layout()[2]

    def height(self):
        return self._owner._layout()[3]

    def enableAutoRange(self, axis=None, enable=True, x=None, y=None):
        if x is not None or y is not None:
            if y is not None:
                self._owner._y_auto = bool(y)
            return
        self._owner._y_auto = bool(enable)

    def autoRangeEnabled(self):
        return [False, bool(self._owner._y_auto)]

    def setXRange(self, x_min, x_max, padding=0, update=True):
        self._owner.setXRange(x_min, x_max, padding=padding, update=update)

    def setYRange(self, y_min, y_max, padding=0, update=True):
        self._owner.setYRange(y_min, y_max, padding=padding, update=update)

    def setDefaultPadding(self, _padding):
        pass

    def updateAutoRange(self):
        self._owner._update_auto_y()


class _WaveformScene(QObject):
    sigMouseMoved = pyqtSignal(object)
    sigMouseClicked = pyqtSignal(object)


class _PlotClickEvent:
    __slots__ = ("_pos", "_button", "_double")

    def __init__(self, pos, button=Qt.MouseButton.LeftButton, double=False):
        self._pos = QPointF(pos)
        self._button = button
        self._double = bool(double)

    def scenePos(self):
        return QPointF(self._pos)

    def button(self):
        return self._button

    def double(self):
        return self._double

    def accept(self):
        pass


class WaveformPlot(QWidget):
    """Custom immediate-mode waveform plot with pyqtgraph-compatible façade."""

    sigTimeOverviewActivated = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(120, 80)
        self.setMouseTracking(True)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self._x_range = (0.0, 5000.0)
        self._y_range = (0.0, 1.0)
        self._y_auto = True
        self._bg_color = QColor("#111315")
        self._grid_enabled = True
        self._grid_alpha = 0.12
        self._curves = []
        self._named_curves = {}
        self._overlays = []
        self._drag = None
        self._overview = None
        self._ov_drag = None
        self._accent_color = QColor("#0a84ff")
        self._font = QFont("Microsoft YaHei", 9)
        self._font_metrics = QFontMetrics(self._font)
        self._layout_cache = None
        self._base_cache = None
        self._base_key = None
        self._base_pixmap = None
        self._axes = {
            "bottom": _AxisFacade(self, "bottom"),
            "left": _AxisFacade(self, "left"),
        }
        self._legend = WaveformLegend(self)
        self._viewbox = _WaveformViewBox(self)
        self._scene_proxy = _WaveformScene(self)
        self._plot_item = _PlotItemFacade(self)

    # ---- pyqtgraph-compatible façade -------------------------------------
    def getViewBox(self):
        return self._viewbox

    def getPlotItem(self):
        return self._plot_item

    def getAxis(self, name):
        return self._axes.get(name, self._axes["bottom"])

    def scene(self):
        return self._scene_proxy

    def viewport(self):
        return self

    def sizeHint(self):
        return QSize(640, 360)

    def minimumSizeHint(self):
        return QSize(120, 80)

    def setBackground(self, color):
        self._bg_color = _as_color(color, "#111315")
        self.update()

    def showGrid(self, x=True, y=True, alpha=0.12):
        self._grid_enabled = bool(x or y)
        try:
            self._grid_alpha = float(alpha)
        except (TypeError, ValueError):
            self._grid_alpha = 0.12
        self.update()

    def setLabel(self, which, text):
        axis = self._axes.get(which)
        if axis is not None:
            axis.labelText = str(text or "")
            self._invalidate_layout()
            self.update()

    def set_time_overview(self, extent):
        """Set the full time extent shown by the overview bar, or None to hide it."""
        if extent is None:
            new_extent = None
        else:
            try:
                low, high = float(extent[0]), float(extent[1])
            except (TypeError, ValueError, IndexError):
                return
            if not (math.isfinite(low) and math.isfinite(high)) or high <= low:
                new_extent = None
            else:
                new_extent = (low, high)
        if new_extent == self._overview:
            return
        self._overview = new_extent
        if new_extent is None:
            self._ov_drag = None
        self._invalidate_layout()
        self.update()

    def set_view_ranges(self, x_range=None, y_range=None, auto_y=None):
        """Restore a view without emitting range-change signals (used by undo)."""
        changed = False
        if x_range is not None:
            try:
                x0, x1 = float(x_range[0]), float(x_range[1])
            except (TypeError, ValueError, IndexError):
                x0 = x1 = None
            if (x0 is not None and math.isfinite(x0) and math.isfinite(x1)
                    and x1 > x0):
                if self._x_range != (x0, x1):
                    self._x_range = (x0, x1)
                    changed = True
        if y_range is not None:
            try:
                y0, y1 = float(y_range[0]), float(y_range[1])
            except (TypeError, ValueError, IndexError):
                y0 = y1 = None
            if (y0 is not None and math.isfinite(y0) and math.isfinite(y1)
                    and y1 > y0):
                if self._y_range != (y0, y1):
                    self._y_range = (y0, y1)
                    changed = True
        if auto_y is not None:
            auto_y = bool(auto_y)
            if self._y_auto != auto_y:
                self._y_auto = auto_y
                changed = True
        if changed:
            self._invalidate_layout()
            self.update()
        return changed

    def set_auto_y_enabled(self, enabled):
        self._y_auto = bool(enabled)

    def set_accent_color(self, color):
        new_color = _as_color(color, "#0a84ff")
        if new_color == self._accent_color:
            return
        self._accent_color = new_color
        self._invalidate_layout()
        self.update()

    def _overview_rect(self):
        if self._overview is None:
            return None
        left, top, pw, ph = self._layout()
        return QRectF(left, top + ph + 20.0, pw, 7.0)

    def _overview_hit(self, pos):
        rect = self._overview_rect()
        if rect is None:
            return None
        x = float(pos.x())
        y = float(pos.y())
        if y < rect.top() - 6.0 or y > rect.bottom() + 6.0:
            return None
        if x < rect.left() - 7.0 or x > rect.right() + 7.0:
            return None
        low, high = self._overview
        span = high - low
        if span <= 0:
            return None
        width = max(1.0, rect.width())

        def to_px(value):
            clamped = max(low, min(high, float(value)))
            return rect.left() + (clamped - low) / span * width

        left_px = to_px(self._x_range[0])
        right_px = to_px(self._x_range[1])
        if abs(x - left_px) <= 7.0:
            return "left"
        if abs(x - right_px) <= 7.0:
            return "right"
        if left_px <= x <= right_px:
            return "window"
        return "window"

    def addLegend(self, **kwargs):
        self._legend.configure(**kwargs)
        return self._legend

    def addItem(self, item):
        if item is None:
            return
        try:
            item._bind(self)
        except AttributeError:
            pass
        if item not in self._overlays:
            self._overlays.append(item)
        self.update()

    def removeItem(self, item):
        if item is None:
            return
        if item in self._curves:
            self._curves.remove(item)
            if item._name and self._named_curves.get(item._name) is item:
                self._named_curves.pop(item._name, None)
            self.update()
            return
        if item in self._overlays:
            self._overlays.remove(item)
            self.update()

    def plot(self, *args, pen=None, antialias=True, name=None, **kwargs):
        curve = WaveformCurve(self, pen, name, antialias)
        self._curves.append(curve)
        if name:
            self._named_curves[name] = curve
            self._legend.add_entry(name)
        if args:
            if len(args) >= 2:
                curve.setData(args[0], args[1])
            else:
                curve.setData(None, args[0])
        self.update()
        return curve

    def setXRange(self, x_min, x_max, padding=0, update=True):
        try:
            x_min = float(x_min)
            x_max = float(x_max)
        except (TypeError, ValueError):
            return
        if not (math.isfinite(x_min) and math.isfinite(x_max)):
            return
        if x_max <= x_min:
            center = 0.5 * (x_min + x_max)
            x_min, x_max = center - 0.5, center + 0.5
        self._x_range = (x_min, x_max)
        self._invalidate_layout()
        self._viewbox.sigRangeChanged.emit(
            self._viewbox, [list(self._x_range), list(self._y_range)]
        )
        if update:
            self.update()

    def setYRange(self, y_min, y_max, padding=0, update=True):
        try:
            y_min = float(y_min)
            y_max = float(y_max)
        except (TypeError, ValueError):
            return
        if not (math.isfinite(y_min) and math.isfinite(y_max)):
            return
        if y_max <= y_min:
            center = 0.5 * (y_min + y_max)
            bump = max(0.5, abs(center) * 0.05)
            y_min, y_max = center - bump, center + bump
        self._y_auto = False
        self._y_range = (y_min, y_max)
        self._invalidate_layout()
        self._viewbox.sigRangeChanged.emit(
            self._viewbox, [list(self._x_range), list(self._y_range)]
        )
        if update:
            self.update()

    def auto_y_enabled(self):
        return bool(self._y_auto)

    def set_auto_y_range(self, y_min, y_max):
        if not self._y_auto:
            return
        if not (math.isfinite(y_min) and math.isfinite(y_max)) or y_max <= y_min:
            return
        if (abs(self._y_range[0] - y_min) < 1e-12
                and abs(self._y_range[1] - y_max) < 1e-12):
            return
        self._y_range = (float(y_min), float(y_max))
        self._invalidate_layout()
        self._viewbox.sigRangeChanged.emit(
            self._viewbox, [list(self._x_range), list(self._y_range)]
        )
        self.update()

    def _update_auto_y(self):
        if not self._y_auto:
            return
        low = math.inf
        high = -math.inf
        for curve in self._curves:
            if not curve.visible or curve.y is None or curve.y.size == 0:
                continue
            values = curve.y
            finite = values[np.isfinite(values)]
            if finite.size:
                low = min(low, float(np.min(finite)))
                high = max(high, float(np.max(finite)))
            for _xs, top, bottom in curve.bands:
                if len(top):
                    high = max(high, float(np.max(top)))
                    low = min(low, float(np.min(bottom)))
        if low < high and math.isfinite(low) and math.isfinite(high):
            span = high - low
            padding = max(span * 0.08, abs(low) * 0.02, 0.01)
            self.set_auto_y_range(low - padding, high + padding)

    def _invalidate_layout(self):
        self._layout_cache = None

    # ---- geometry helpers ------------------------------------------------
    @staticmethod
    def _nice_ticks(low, high, target):
        if not (math.isfinite(low) and math.isfinite(high)) or high <= low:
            return []
        step = _nice_step(high - low, target)
        if not math.isfinite(step) or step <= 0:
            return []
        start = math.ceil(low / step) * step
        if not math.isfinite(start):
            return []
        ticks = []
        value = start
        for _ in range(64):
            if value > high + step * 1e-6:
                break
            ticks.append((value, step))
            value += step
        return ticks

    def _layout(self):
        width = max(1, self.width())
        height = max(1, self.height())
        y0, y1 = self._y_range
        left_label = self._axes["left"].labelText
        has_overview = self._overview is not None
        key = (width, height, y0, y1, left_label, has_overview)
        cached = self._layout_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        y_ticks = self._nice_ticks(y0, y1, 5)
        fm = self._font_metrics
        max_width = 0
        for value, step in y_ticks:
            max_width = max(max_width, fm.horizontalAdvance(_format_tick(value, step)))
        left = max(54.0, min(104.0, float(max_width) + 12.0))
        if left_label:
            left += 14.0
        top = 14.0
        right = 14.0
        bottom = 54.0 if has_overview else 34.0
        plot_w = max(10.0, float(width) - left - right)
        plot_h = max(10.0, float(height) - top - bottom)
        result = (left, top, plot_w, plot_h)
        self._layout_cache = (key, result)
        return result

    # ---- painting --------------------------------------------------------
    def paintEvent(self, event):
        painter = QPainter(self)
        width = self.width()
        height = self.height()
        if width <= 2 or height <= 2:
            painter.end()
            return
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        left, top, pw, ph = self._layout()
        x0, x1 = self._x_range
        y0, y1 = self._y_range
        x_span = x1 - x0
        y_span = y1 - y0
        sx = pw / x_span if x_span else 0.0
        sy = ph / y_span if y_span else 0.0
        base_key = self._base_cache_key(width, height, left, top, pw, ph, x0, x1, y0, y1)
        if self._base_cache is None or self._base_key != base_key:
            self._render_base_cache(width, height, left, top, pw, ph, x0, x1, y0, y1, sx, sy, base_key)
        painter.drawPixmap(0, 0, self._base_cache)
        plot_rect = QRectF(left, top, pw, ph)
        painter.save()
        painter.setClipRect(plot_rect)
        self._paint_overlays(painter, left, top, pw, ph, x0, x1, y0, y1, sx, sy)
        painter.restore()
        self._paint_text_overlays(painter, left, top, pw, ph, x0, x1, y0, y1, sx, sy)
        painter.end()

    def _base_cache_key(self, width, height, left, top, pw, ph, x0, x1, y0, y1):
        legend = self._legend
        curves = tuple(
            (id(curve), curve.version, curve.band_version, curve.visible,
             curve._pen.color().rgba(), round(curve._pen.widthF(), 3),
             int(getattr(curve._pen.style(), "value", 1)),
             tuple(round(float(v), 3) for v in curve._pen.dashPattern()),
             curve.name())
            for curve in self._curves
        )
        return (
            width, height, round(float(self.devicePixelRatioF() or 1.0), 3),
            self._bg_color.rgba(), self._grid_enabled, round(self._grid_alpha, 4),
            self._axes["bottom"].pen_color.rgba(),
            self._axes["bottom"].text_color.rgba(),
            self._axes["bottom"].labelText,
            self._axes["left"].labelText,
            x0, x1, y0, y1, left, top, pw, ph, curves,
            legend._visible, legend.corner, legend.bg_color.rgba(),
            legend.border_color.rgba(), legend.text_color.rgba(),
            tuple(sorted(legend._hidden_names)),
            self._overview,
            self._accent_color.rgba(),
        )

    def _render_base_cache(self, width, height, left, top, pw, ph,
                           x0, x1, y0, y1, sx, sy, key):
        dpr = float(self.devicePixelRatioF() or 1.0)
        if dpr < 1.0:
            dpr = 1.0
        physical = QSize(int(math.ceil(width * dpr)), int(math.ceil(height * dpr)))
        pixmap = self._base_pixmap
        if (pixmap is None or pixmap.width() != physical.width()
                or pixmap.height() != physical.height()
                or abs(pixmap.devicePixelRatio() - dpr) > 1e-6):
            pixmap = QPixmap(physical)
            pixmap.setDevicePixelRatio(dpr)
            self._base_pixmap = pixmap
        pixmap.fill(self._bg_color)
        bp = QPainter(pixmap)
        bp.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if abs(dpr - 1.0) > 1e-6:
            bp.scale(dpr, dpr)
        self._paint_grid_and_axes(bp, left, top, pw, ph, x0, x1, y0, y1)
        self._paint_time_overview(bp, left, top, pw, ph)
        bp.save()
        bp.setClipRect(QRectF(left, top, pw, ph))
        self._paint_bands(bp, left, top, pw, ph, x0, x1, y0, y1, sx, sy)
        self._paint_curves(bp, left, top, pw, ph, x0, x1, y0, y1, sx, sy)
        bp.restore()
        self._paint_legend(bp, left, top, pw, ph)
        bp.end()
        self._base_cache = pixmap
        self._base_key = key

    def _paint_grid_and_axes(self, painter, left, top, pw, ph, x0, x1, y0, y1):
        axis_color = self._axes["bottom"].pen_color
        text_color = self._axes["bottom"].text_color
        grid_color = QColor(axis_color)
        grid_color.setAlphaF(self._grid_alpha)
        border_color = QColor(axis_color)
        border_color.setAlphaF(0.55)
        x_ticks = self._nice_ticks(x0, x1, max(3, min(8, int(pw / 130.0))))
        y_ticks = self._nice_ticks(y0, y1, 5)
        x_span = x1 - x0 or 1.0
        y_span = y1 - y0 or 1.0
        fm = self._font_metrics
        painter.setFont(self._font)
        if self._grid_enabled:
            painter.setPen(QPen(grid_color, 1))
            for value, _step in y_ticks:
                y_px = top + (y1 - value) / y_span * ph
                painter.drawLine(QLineF(left, y_px, left + pw, y_px))
            for value, _step in x_ticks:
                x_px = left + (value - x0) / x_span * pw
                painter.drawLine(QLineF(x_px, top, x_px, top + ph))
        painter.setPen(QPen(border_color, 1))
        painter.drawRect(QRectF(left, top, pw, ph))
        painter.setPen(QPen(text_color, 1))
        for value, step in x_ticks:
            x_px = left + (value - x0) / x_span * pw
            label = _format_tick(value, step)
            text_w = fm.horizontalAdvance(label)
            painter.drawText(QPointF(x_px - text_w * 0.5, top + ph + 14.0), label)
        for value, step in y_ticks:
            y_px = top + (y1 - value) / y_span * ph
            label = _format_tick(value, step)
            text_w = fm.horizontalAdvance(label)
            painter.drawText(
                QPointF(left - text_w - 7.0, y_px + fm.ascent() * 0.5 - 1.0), label
            )
        x_label = self._axes["bottom"].labelText
        if x_label:
            text_w = fm.horizontalAdvance(x_label)
            painter.drawText(QPointF(left + (pw - text_w) * 0.5, self.height() - 4.0), x_label)
        y_label = self._axes["left"].labelText
        if y_label:
            painter.save()
            painter.translate(10.0, top + ph * 0.5)
            painter.rotate(-90.0)
            text_w = fm.horizontalAdvance(y_label)
            painter.drawText(QPointF(-text_w * 0.5, 3.0), y_label)
            painter.restore()

    def _paint_time_overview(self, painter, left, top, pw, ph):
        if self._overview is None:
            return
        low, high = self._overview
        span = high - low
        if span <= 0 or pw <= 4.0:
            return
        painter.save()
        try:
            rect = QRectF(left, top + ph + 20.0, pw, 7.0)
            track_color = QColor(self._axes["bottom"].pen_color)
            track_color.setAlpha(70)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(track_color))
            painter.drawRoundedRect(rect, 3.5, 3.5)
            x0, x1 = self._x_range
            u0 = (max(low, min(high, float(x0))) - low) / span
            u1 = (max(low, min(high, float(x1))) - low) / span
            left_px = rect.left() + u0 * pw
            right_px = rect.left() + u1 * pw
            if right_px - left_px < 4.0:
                right_px = min(rect.right(), left_px + 4.0)
                left_px = max(rect.left(), right_px - 4.0)
            highlight = QColor(self._accent_color)
            highlight.setAlpha(125)
            painter.setPen(QPen(self._accent_color, 1))
            painter.setBrush(QBrush(highlight))
            painter.drawRoundedRect(QRectF(left_px, rect.top(), right_px - left_px, rect.height()), 3.0, 3.0)
            handle_fill = QColor(self._accent_color)
            handle_border = QColor("#ffffff")
            for px in (left_px, right_px):
                handle = QRectF(px - 3.0, rect.top() - 2.0, 6.0, rect.height() + 4.0)
                painter.setPen(QPen(handle_border, 1))
                painter.setBrush(QBrush(handle_fill))
                painter.drawRoundedRect(handle, 2.5, 2.5)
        finally:
            painter.restore()

    def _curve_geometry(self, curve, left, top, pw, ph, x0, x1, y0, y1, sx, sy):
        key = (curve.version, x0, x1, y0, y1, left, top, pw, ph)
        if curve._geom_key == key and curve._path is not None:
            return curve._path
        x = curve.x
        y = curve.y
        if x is None or y is None or x.size == 0 or y.size == 0:
            curve._geom_key = key
            curve._path = None
            return None
        count = min(x.size, y.size)
        if count < 2:
            curve._geom_key = key
            curve._path = None
            return None
        x_px = left + (x[:count] - x0) * sx
        y_px = top + (y1 - y[:count]) * sy
        np.clip(x_px, left - 8.0, left + pw + 8.0, out=x_px)
        np.clip(y_px, top - 8.0, top + ph + 8.0, out=y_px)
        path = arrayToQPath(x_px, y_px, connect="finite", finiteCheck=True)
        curve._geom_key = key
        curve._path = path
        return path

    def _band_images(self, curve, left, top, pw, ph, x0, x1, y0, y1, sx, sy):
        if not curve.bands:
            return None
        color = curve._pen.color()
        alpha = int(round(BAND_FILL_ALPHA * 255))
        red = (color.red() * alpha + 127) // 255
        green = (color.green() * alpha + 127) // 255
        blue = (color.blue() * alpha + 127) // 255
        rgba32 = np.uint32(blue | (green << 8) | (red << 16) | (alpha << 24))
        key = (curve.version, color.rgba(), x0, x1, y0, y1, left, top, pw, ph)
        if curve._band_key == key and curve._band_images is not None:
            return curve._band_images
        images = []
        plot_right = left + pw
        plot_bottom = top + ph
        for xs, top_data, bottom_data in curve.bands:
            if xs is None or len(xs) < 2:
                continue
            x_px = left + (xs - x0) * sx
            y_a = top + (y1 - bottom_data) * sy
            y_b = top + (y1 - top_data) * sy
            y_top = np.minimum(y_a, y_b)
            y_bottom = np.maximum(y_a, y_b)
            edges = np.empty(xs.size + 1, dtype=np.float64)
            edges[0] = x_px[0] - 0.75
            edges[-1] = x_px[-1] + 0.75
            edges[1:-1] = (x_px[:-1] + x_px[1:]) * 0.5
            x_start = max(int(math.floor(edges[0])), int(math.floor(left)))
            x_end = min(int(math.ceil(edges[-1])), int(math.ceil(plot_right)))
            y_start = max(int(math.floor(float(np.min(y_top)))), int(math.floor(top)))
            y_end = min(int(math.ceil(float(np.max(y_bottom)))), int(math.ceil(plot_bottom)))
            width = x_end - x_start
            height = y_end - y_start
            if width <= 0 or height <= 0:
                continue
            bounds = np.round(edges - x_start).astype(np.int64)
            bounds[0] = 0
            bounds[-1] = width
            bounds = np.maximum.accumulate(bounds)
            bounds = np.clip(bounds, 0, width)
            columns = bounds.tolist()
            rows_top = np.clip(
                np.floor(y_top - y_start).astype(np.int32), 0, height
            ).tolist()
            rows_bottom = np.clip(
                np.ceil(y_bottom - y_start).astype(np.int32), 0, height
            ).tolist()
            image = QImage(width, height, QImage.Format.Format_ARGB32_Premultiplied)
            image.fill(0)
            pointer = image.bits()
            pointer.setsize(width * height * 4)
            pixels = np.frombuffer(pointer, dtype=np.uint32).reshape(height, width)
            for idx in range(xs.size):
                left_col, right_col = columns[idx], columns[idx + 1]
                top_row, bottom_row = rows_top[idx], rows_bottom[idx]
                if right_col > left_col and bottom_row > top_row:
                    pixels[top_row:bottom_row, left_col:right_col] = rgba32
            images.append((image, x_start, y_start))
        curve._band_key = key
        curve._band_images = images
        return images

    def _paint_bands(self, painter, left, top, pw, ph, x0, x1, y0, y1, sx, sy):
        for curve in self._curves:
            if not curve.visible or not curve.bands:
                continue
            images = self._band_images(curve, left, top, pw, ph, x0, x1, y0, y1, sx, sy)
            if not images:
                continue
            for image, x_start, y_start in images:
                painter.drawImage(x_start, y_start, image)

    def _paint_curves(self, painter, left, top, pw, ph, x0, x1, y0, y1, sx, sy):
        for curve in self._curves:
            if not curve.visible:
                continue
            path = self._curve_geometry(curve, left, top, pw, ph, x0, x1, y0, y1, sx, sy)
            if path is None:
                continue
            pen = curve._pen
            stroke = QPen(pen)
            stroke.setWidthF(1.7 if pen.style() != Qt.PenStyle.SolidLine else 1.0)
            stroke.setCosmetic(True)
            stroke.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            stroke.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(stroke)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            passes = (_THICK_PASSES if pen.widthF() > 1.05
                      and pen.style() == Qt.PenStyle.SolidLine else (0.0,))
            if len(passes) == 1:
                painter.drawPath(path)
            else:
                for offset in passes:
                    painter.translate(offset, offset)
                    painter.drawPath(path)
                    painter.translate(-offset, -offset)

    def _paint_overlays(self, painter, left, top, pw, ph, x0, x1, y0, y1, sx, sy):
        for overlay in self._overlays:
            if not overlay._visible:
                continue
            if isinstance(overlay, WaveformLineOverlay):
                pen = QPen(overlay.pen)
                pen.setCosmetic(True)
                painter.setPen(pen)
                if overlay.vertical:
                    x_px = left + (overlay.pos - x0) * sx
                    painter.drawLine(QLineF(x_px, top, x_px, top + ph))
                else:
                    y_px = top + (y1 - overlay.pos) * sy
                    painter.drawLine(QLineF(left, y_px, left + pw, y_px))
            elif isinstance(overlay, WaveformPolylineOverlay):
                if len(overlay.x) < 2 or len(overlay.y) < 2:
                    continue
                points = [
                    QPointF(left + (float(xv) - x0) * sx, top + (y1 - float(yv)) * sy)
                    for xv, yv in zip(overlay.x, overlay.y)
                ]
                pen = QPen(overlay.pen)
                pen.setCosmetic(True)
                painter.setPen(pen)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                path = QPainterPath()
                path.moveTo(points[0])
                for point in points[1:]:
                    path.lineTo(point)
                painter.drawPath(path)
            elif isinstance(overlay, WaveformScatterOverlay):
                size = overlay.size
                for xv, yv, color in overlay.points:
                    px = left + (xv - x0) * sx
                    py = top + (y1 - yv) * sy
                    if overlay.symbol == "t":
                        half = size * 0.42
                        apex = py - size * 0.45
                        base = py + size * 0.35
                        polygon = QPolygonF([
                            QPointF(px, base),
                            QPointF(px - half, apex),
                            QPointF(px + half, apex),
                        ])
                        painter.setBrush(QBrush(color))
                        if overlay.no_pen:
                            painter.setPen(Qt.PenStyle.NoPen)
                        else:
                            painter.setPen(overlay.pen)
                        painter.drawPolygon(polygon)
                    else:
                        if overlay.no_pen:
                            painter.setPen(Qt.PenStyle.NoPen)
                        else:
                            painter.setPen(overlay.pen)
                        painter.setBrush(QBrush(color))
                        radius = size * 0.5
                        painter.drawEllipse(QPointF(px, py), radius, radius)

    def _paint_text_overlays(self, painter, left, top, pw, ph, x0, x1, y0, y1, sx, sy):
        fm = self._font_metrics
        painter.setFont(self._font)
        for overlay in self._overlays:
            if not overlay._visible or not isinstance(overlay, WaveformTextOverlay):
                continue
            if overlay._is_html:
                max_width = max(120.0, pw * 0.72)
                doc = overlay._ensure_doc(max_width)
                doc_w = overlay.document_width(max_width)
                doc_h = max(16.0, doc.size().height())
                x = left + pw - doc_w - 8.0
                y = top + 8.0
                if overlay.fill is not None or overlay.border is not None:
                    painter.setBrush(QBrush(overlay.fill) if overlay.fill is not None
                                     else Qt.BrushStyle.NoBrush)
                    if overlay.border is not None:
                        painter.setPen(QPen(overlay.border, 1))
                    else:
                        painter.setPen(Qt.PenStyle.NoPen)
                    painter.drawRoundedRect(
                        QRectF(x - 6.0, y - 4.0, doc_w + 12.0, doc_h + 8.0), 4.0, 4.0
                    )
                painter.save()
                painter.translate(x, y)
                doc.drawContents(painter, QRectF(0.0, 0.0, doc_w, doc_h))
                painter.restore()
            else:
                text = overlay._text
                if not text:
                    continue
                lines = text.split("\n")
                px = left + (overlay.pos[0] - x0) * sx
                py = top + (y1 - overlay.pos[1]) * sy
                line_h = fm.height()
                text_w = max(fm.horizontalAdvance(line) for line in lines)
                box_w = text_w + 12.0
                box_h = len(lines) * line_h + 8.0
                if px + 10.0 + box_w > left + pw - 2.0:
                    x = px - box_w - 10.0
                else:
                    x = px + 10.0
                if py - top < box_h + 12.0:
                    y = py + 10.0
                else:
                    y = py - box_h - 10.0
                x = max(left + 2.0, min(x, left + pw - box_w - 2.0))
                y = max(top + 2.0, min(y, top + ph - box_h - 2.0))
                if overlay.fill is not None or overlay.border is not None:
                    painter.setBrush(QBrush(overlay.fill) if overlay.fill is not None
                                     else Qt.BrushStyle.NoBrush)
                    if overlay.border is not None:
                        painter.setPen(QPen(overlay.border, 1))
                    else:
                        painter.setPen(Qt.PenStyle.NoPen)
                    painter.drawRoundedRect(QRectF(x, y, box_w, box_h), 4.0, 4.0)
                painter.setPen(QPen(overlay.color, 1))
                for idx, line in enumerate(lines):
                    painter.drawText(
                        QPointF(x + 6.0, y + 4.0 + idx * line_h + fm.ascent()), line
                    )

    def _paint_legend(self, painter, left, top, pw, ph):
        legend = self._legend
        if not legend._visible:
            return
        entries = []
        for curve in self._curves:
            name = curve.name()
            if name and curve.visible and name not in legend._hidden_names:
                entries.append((name, curve._pen.color()))
        if not entries:
            return
        fm = self._font_metrics
        painter.setFont(self._font)
        row_h = max(15.0, float(fm.height()) + 2.0)
        text_w = max(fm.horizontalAdvance(name) for name, _color in entries)
        box_w = min(pw - 8.0, text_w + 38.0)
        box_h = 8.0 + row_h * len(entries)
        if box_w <= 10.0:
            return
        margin_x = 10.0
        margin_y = 8.0
        if legend.corner.endswith("left"):
            x = left + margin_x
        else:
            x = left + pw - margin_x - box_w
        if legend.corner.startswith("top"):
            y = top + margin_y
        else:
            y = top + ph - margin_y - box_h
        x = max(left + 2.0, min(x, left + pw - box_w - 2.0))
        y = max(top + 2.0, min(y, top + ph - box_h - 2.0))
        painter.setPen(QPen(legend.border_color, 1))
        painter.setBrush(QBrush(legend.bg_color))
        painter.drawRoundedRect(QRectF(x, y, box_w, box_h), 5.0, 5.0)
        for idx, (name, color) in enumerate(entries):
            cy = y + 4.0 + row_h * idx + row_h * 0.5
            pen = QPen(color, 1.0)
            pen.setCosmetic(True)
            painter.setPen(pen)
            painter.drawLine(QLineF(x + 8.0, cy, x + 24.0, cy))
            painter.drawLine(QLineF(x + 8.0, cy + 0.5, x + 24.0, cy + 0.5))
            painter.setPen(QPen(legend.text_color, 1))
            text = fm.elidedText(name, Qt.TextElideMode.ElideRight, int(max(16.0, box_w - 34.0)))
            painter.drawText(QPointF(x + 29.0, cy + fm.ascent() * 0.5 - 1.0), text)

    # ---- mouse interaction ----------------------------------------------
    def _update_overview_drag(self, pos):
        drag = self._ov_drag
        if drag is None:
            return False
        rect = self._overview_rect()
        if rect is None or rect.width() <= 1.0:
            self._ov_drag = None
            return False
        low, high = drag["extent"]
        span = high - low
        if span <= 0:
            return True
        delta = (float(pos.x()) - drag["start"]) / rect.width() * span
        orig0, orig1 = drag["x_range"]
        mode = drag["mode"]
        min_span = max(1.0, span / 5000.0)
        if mode == "window":
            width = min(max(orig1 - orig0, min_span), span)
            if width >= span - 1e-9:
                new0, new1 = low, high
            else:
                base0 = max(low, min(high - width, orig0))
                new0 = max(low, min(high - width, base0 + delta))
                new1 = new0 + width
        elif mode == "left":
            fixed_end = max(low + min_span, min(high, orig1))
            start0 = max(low, min(fixed_end - min_span, orig0))
            new0 = max(low, min(fixed_end - min_span, start0 + delta))
            new1 = fixed_end
        else:
            fixed_start = max(low, min(high - min_span, orig0))
            start1 = max(fixed_start + min_span, min(high, orig1))
            new1 = max(fixed_start + min_span, min(high, start1 + delta))
            new0 = fixed_start
        if not (math.isfinite(new0) and math.isfinite(new1)) or new1 <= new0:
            return True
        if abs(new0 - self._x_range[0]) < 1e-12 and abs(new1 - self._x_range[1]) < 1e-12:
            return True
        self._x_range = (new0, new1)
        self._invalidate_layout()
        self.update()
        self._viewbox.sigRangeChanged.emit(
            self._viewbox, [list(self._x_range), list(self._y_range)]
        )
        return True

    def mousePressEvent(self, event):
        pos = event.position()
        if event.button() == Qt.MouseButton.LeftButton:
            hit = self._overview_hit(pos)
            if hit is not None:
                rect = self._overview_rect()
                low, high = self._overview
                span = high - low
                x0, x1 = self._x_range
                if hit == "window":
                    click_time = low + ((float(pos.x()) - rect.left())
                                        / max(1.0, rect.width())) * span
                    if not (x0 <= click_time <= x1):
                        width = min(max(1.0, x1 - x0), span)
                        new0 = max(low, min(high - width, click_time - width * 0.5))
                        new1 = new0 + width
                        self._x_range = (new0, new1)
                        self._invalidate_layout()
                        self.update()
                        self._viewbox.sigRangeChanged.emit(
                            self._viewbox, [list(self._x_range), list(self._y_range)]
                        )
                        x0, x1 = new0, new1
                self._drag = None
                self._ov_drag = {
                    "mode": hit,
                    "start": float(pos.x()),
                    "x_range": (float(x0), float(x1)),
                    "extent": (low, high),
                }
                self.setCursor(
                    Qt.CursorShape.SizeHorCursor if hit in ("left", "right")
                    else Qt.CursorShape.ClosedHandCursor
                )
                event.accept()
                return
        if event.button() in (Qt.MouseButton.LeftButton, Qt.MouseButton.MiddleButton):
            left, top, pw, ph = self._layout()
            if left <= pos.x() <= left + pw and top <= pos.y() <= top + ph:
                self._ov_drag = None
                self._drag = {
                    "button": event.button(),
                    "start": (float(pos.x()), float(pos.y())),
                    "x_range": self._x_range,
                    "y_range": self._y_range,
                    "y_auto": self._y_auto,
                    "vertical": False,
                    "moved": False,
                }
                self.setCursor(Qt.CursorShape.ClosedHandCursor)
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        pos = event.position()
        if self._ov_drag is not None:
            self._update_overview_drag(pos)
            event.accept()
            return
        if self._drag is not None:
            left, top, pw, ph = self._layout()
            dx = float(pos.x()) - self._drag["start"][0]
            dy = float(pos.y()) - self._drag["start"][1]
            if abs(dx) > 2.0 or abs(dy) > 2.0:
                self._drag["moved"] = True
            if self._drag["moved"]:
                x0, x1 = self._drag["x_range"]
                y0, y1 = self._drag["y_range"]
                x_span = x1 - x0
                y_span = y1 - y0
                x_shift = -dx / max(1.0, pw) * x_span
                new_x = (x0 + x_shift, x1 + x_shift)
                if (self._drag["button"] == Qt.MouseButton.LeftButton
                        and (self._drag["vertical"] or abs(dy) > 3.0)):
                    self._drag["vertical"] = True
                    y_shift = dy / max(1.0, ph) * y_span
                    new_y = (y0 + y_shift, y1 + y_shift)
                    self._y_auto = False
                else:
                    # Pure horizontal pan (or middle-button pan) never disables auto-Y.
                    new_y = self._drag["y_range"]
                    self._y_auto = self._drag["y_auto"]
                self._x_range = new_x
                self._y_range = new_y
                self._invalidate_layout()
                self.update()
                self._viewbox.sigRangeChanged.emit(
                    self._viewbox, [list(new_x), list(new_y)]
                )
            event.accept()
            return
        if event.buttons() == Qt.MouseButton.NoButton:
            hit = self._overview_hit(pos)
            if hit is not None:
                self.setCursor(
                    Qt.CursorShape.SizeHorCursor if hit in ("left", "right")
                    else Qt.CursorShape.OpenHandCursor
                )
            else:
                self.unsetCursor()
        self._scene_proxy.sigMouseMoved.emit(QPointF(pos))
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._ov_drag is not None:
            self._ov_drag = None
            self.unsetCursor()
            event.accept()
            return
        drag = self._drag
        self._drag = None
        self.unsetCursor()
        if drag is not None:
            if drag["button"] == Qt.MouseButton.LeftButton and not drag["moved"]:
                self._scene_proxy.sigMouseClicked.emit(
                    _PlotClickEvent(event.position(), event.button(), False)
                )
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            if self._overview_hit(event.position()) is not None:
                self._drag = None
                self._ov_drag = None
                self.unsetCursor()
                self.sigTimeOverviewActivated.emit()
                event.accept()
                return
            self._drag = None
            self._ov_drag = None
            self.unsetCursor()
            self._scene_proxy.sigMouseClicked.emit(
                _PlotClickEvent(event.position(), event.button(), True)
            )
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def wheelEvent(self, event):
        delta = event.angleDelta().y()
        if delta == 0:
            event.ignore()
            return
        left, top, pw, ph = self._layout()
        pos = event.position()
        steps = delta / 120.0
        factor = max(0.2, min(5.0, 0.82 ** steps))
        x0, x1 = self._x_range
        y0, y1 = self._y_range
        zoom_x = True
        zoom_y = True
        if pos.x() < left:
            zoom_x = False
        elif pos.y() > top + ph:
            zoom_y = False
        if pos.x() < left and pos.y() > top + ph:
            zoom_x, zoom_y = True, False
        anchor_x = x0 + (float(pos.x()) - left) / max(1.0, pw) * (x1 - x0)
        anchor_y = y1 - (float(pos.y()) - top) / max(1.0, ph) * (y1 - y0)
        if zoom_x:
            span = x1 - x0
            new_span = max(1.0, span * factor)
            ratio = (anchor_x - x0) / span if span else 0.5
            new_x = (anchor_x - new_span * ratio, anchor_x + new_span * (1.0 - ratio))
            self._x_range = new_x
        else:
            new_x = self._x_range
        if zoom_y:
            span_y = y1 - y0
            new_span_y = max(1e-9, span_y * factor)
            frac = (anchor_y - y0) / span_y if span_y else 0.5
            new_y = (anchor_y - new_span_y * frac, anchor_y + new_span_y * (1.0 - frac))
            self._y_range = new_y
            self._y_auto = False
        else:
            new_y = self._y_range
        self._invalidate_layout()
        self.update()
        self._viewbox.sigRangeChanged.emit(self._viewbox, [list(new_x), list(new_y)])
        event.accept()
