# -*- coding: utf-8 -*-
"""Native (QPainter) long-section chart.

Draws the ground, invert line, conduit band, pits and design minimum-cover
line straight into a Qt widget - no web view, no JavaScript, nothing to
install. Axes, grid and curves are rendered into a cached pixmap that is only
rebuilt when the data, view, size or theme change; pointer moves repaint just
the light overlay (highlight, tooltip, crosshair) on top of it.

Public interface (used by the dock):

* ``load_profile(profile, ...)``, ``design_set_options(cover, rise)``, ``clear()``
* ``pipeClicked(int)``, ``pipeHovered(int)``, ``pitClicked(int)``, ``pitHovered(int)``,
  ``pipeUnhovered()`` and ``groundHovered(float)`` - pipe and pit indices are
  positions in ``profile.pipes`` / ``profile.pits``. ``pipeUnhovered`` also
  clears a pit or ground hover.

Interaction: hover for tooltips, click a pipe or pit to pin it (it stays
highlighted, with its tooltip open, until you click blank space or the ground,
or right-click and choose "Clear highlight"; only one at a time), left-drag to
pan (keeps the pin), wheel to zoom (Shift = elevation only, Ctrl = chainage
only), double-click or Home to zoom to everything, right-click for image export.
"""

import math

from qgis.PyQt.QtCore import QEvent, QPointF, QRectF, QSize, Qt, pyqtSignal
from qgis.PyQt.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QGuiApplication,
    QImage,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QPixmap,
    QPolygonF,
)
from qgis.PyQt.QtWidgets import QApplication, QFileDialog, QMenu, QSizePolicy, QWidget

from ..core.chainage import elevation_at_chainage
from ..core.plot_builder import (
    COVER_COLOR,
    GROUND_COLOR,
    INVERT_COLOR,
    PIPE_FILL,
    PIPE_LINE,
    PIT_COLOR,
    data_extent,
    pipe_rise,
    pipe_tooltip,
    pit_tooltip,
)
from .plot_axes import minor_step, minor_ticks, tick_decimals, ticks

EXPORT_SCALE = 2.0
CLICK_SLOP_PX = 4.0       # a press that moves less than this is a click, not a pan
PIPE_HIT_PX = 5.0         # how close to a thin pipe still counts as over it
PIT_HIT_PX = 5.0
GROUND_HIT_PX = 8.0
JUNCTION_DARKEN = 118     # junction pits: the pipe band colour, darkened (100 = identical)
CROSSHAIR_WIDTH = 1.5     # px (was 1.0)
HIGHLIGHT_COLOR = QColor("#e83e3e")


def _polygon(points):
    return QPolygonF([QPointF(x, y) for x, y in points])


def _nearest_on_segment(px, py, x0, y0, x1, y1):
    dx, dy = x1 - x0, y1 - y0
    length_sq = dx * dx + dy * dy
    t = 0.0 if length_sq == 0 else max(0.0, min(1.0, ((px - x0) * dx + (py - y0) * dy) / length_sq))
    return x0 + t * dx, y0 + t * dy


def _segment_distance(px, py, x0, y0, x1, y1):
    nx, ny = _nearest_on_segment(px, py, x0, y0, x1, y1)
    return math.hypot(px - nx, py - ny)


class ProfilePlotView(QWidget):
    """Elevation vs chainage chart for a pipe long-section."""

    pipeClicked = pyqtSignal(int)
    pipeHovered = pyqtSignal(int)
    pipeUnhovered = pyqtSignal()
    pitClicked = pyqtSignal(int)    # index into profile.pits
    pitHovered = pyqtSignal(int)
    pinCleared = pyqtSignal()       # the pinned (clicked) pipe/pit was cleared
    groundHovered = pyqtSignal(float)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMinimumSize(240, 160)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)

        self._profile = None
        self._pipes = []          # (index, us, ds, us_inv, ds_inv, rise) for drawable pipes
        self._design = None
        self._label_pipes = False
        self._show_crosshair = False
        self._show_legend = True
        self._loaded_label = None

        self.view = (0.0, 1.0, 0.0, 1.0)
        self.auto_view = True
        self._plot_rect = QRectF()
        self._cache = None
        self._dirty = True

        self._cursor = None
        self._hover = None        # ("pipe", i) | ("pit", pit, i) | ("ground", chainage, z)
        self._map_target = None   # what the map is currently showing for the hover
        # The one clicked pipe/pit that stays highlighted, with its tooltip,
        # until cleared: ("pipe", i) | ("pit", i), anchored at (chainage, elevation).
        self._pin = None
        self._pin_anchor = None
        self._press_pos = None
        self._press_view = None
        self._panning = False

    # ------------------------------------------------------------------ API
    def sizeHint(self):
        return QSize(640, 320)

    def is_available(self):
        return True

    def load_profile(self, profile, label_pipes=False, show_crosshair=False,
                     show_legend=True, design=None):
        """Display ``profile`` (ProfileData). A view the user has zoomed or
        panned is kept when the same path is redrawn (toggles, design edits)."""
        self._set_hover(None)
        self._profile = profile
        self._design = dict(design) if design is not None else None
        self._label_pipes = label_pipes
        self._show_crosshair = show_crosshair
        self._show_legend = show_legend
        self._pipes = []
        for index, pipe in enumerate(profile.pipes):
            if pipe.us_invert is None or pipe.ds_invert is None:
                continue  # no resolvable invert (e.g. an unresolved -99999) - not drawn
            self._pipes.append((
                index, profile.us_stations[index], profile.ds_stations[index],
                pipe.us_invert, pipe.ds_invert, pipe_rise(pipe),
            ))
        if self._pin is not None and (profile.path_label != self._loaded_label
                                      or not self._pin_exists()):
            self.clear_pin()  # a different path, or the pinned item is gone
        if self.auto_view or profile.path_label != self._loaded_label:
            self.auto_view = True
            self._fit()
        self._loaded_label = profile.path_label
        self._invalidate()

    def design_set_options(self, cover, rise):
        if self._design is None:
            return
        self._design["cover"] = float(cover)
        self._design["rise"] = float(rise)
        self._invalidate()

    def clear(self):
        self._set_hover(None)
        self.clear_pin()
        self._profile = None
        self._pipes = []
        self._design = None
        self._loaded_label = None
        self.auto_view = True
        self._invalidate()

    def reset_view(self):
        """Forget any zoom/pan and the pinned item so the next profile loads
        fitted to the window."""
        self.clear_pin()
        self.auto_view = True
        self._loaded_label = None

    # --------------------------------------------------------------- pinning
    def has_pin(self):
        return self._pin is not None

    def clear_pin(self):
        """Drop the pinned (clicked) highlight and tooltip."""
        if self._pin is None:
            return
        self._pin = None
        self._pin_anchor = None
        self.update()
        self.pinCleared.emit()

    def _set_pin(self, kind, index, pos):
        self._pin = (kind, index)
        self._pin_anchor = self._to_data(pos.x(), pos.y())
        self.update()

    def _pin_exists(self):
        kind, index = self._pin
        if kind == "pipe":
            return any(entry[0] == index for entry in self._pipes)
        return self._profile is not None and 0 <= index < len(self._profile.pits)

    def zoom_full(self):
        self.auto_view = True
        self._fit()
        self._invalidate()

    # ------------------------------------------------------------- geometry
    def _fit(self):
        extent = data_extent(self._profile, self._design) if self._profile else None
        if extent is None:
            self.view = (0.0, 1.0, 0.0, 1.0)
            return
        xmin, xmax, ymin, ymax = extent
        if xmax - xmin < 1e-6:
            xmin, xmax = xmin - 1.0, xmax + 1.0
        if ymax - ymin < 1e-6:
            ymin, ymax = ymin - 0.5, ymax + 0.5
        xpad = (xmax - xmin) * 0.02
        ypad = (ymax - ymin) * 0.08
        self.view = (xmin - xpad, xmax + xpad, ymin - ypad, ymax + ypad)

    def _invalidate(self):
        self._dirty = True
        self.update()

    def _layout(self, width, height, fm):
        xmin, xmax, ymin, ymax = self.view
        top = fm.height() * 1.6 + 12
        bottom = fm.height() * 2 + 12
        h_est = max(60.0, height - top - bottom)
        y_ticks, y_step = ticks(ymin, ymax, max(3, int(h_est / (fm.height() * 1.6))))
        decimals = tick_decimals(y_step)
        labels = ["{:.{}f}".format(v, decimals) for v in y_ticks]
        label_w = max([fm.horizontalAdvance(t) for t in labels] + [fm.horizontalAdvance("0")])
        left = 6 + fm.height() + 6 + label_w + 6
        right = 14
        rect = QRectF(left, top, max(10.0, width - left - right), max(10.0, height - top - bottom))
        return rect, y_ticks, y_step, labels

    def _to_px(self, x, y):
        r = self._plot_rect
        xmin, xmax, ymin, ymax = self.view
        return (r.left() + (x - xmin) / (xmax - xmin) * r.width(),
                r.top() + (ymax - y) / (ymax - ymin) * r.height())

    def _to_data(self, px, py):
        r = self._plot_rect
        xmin, xmax, ymin, ymax = self.view
        return (xmin + (px - r.left()) / r.width() * (xmax - xmin),
                ymax - (py - r.top()) / r.height() * (ymax - ymin))

    def _colors(self):
        palette = self.palette()
        bg = palette.color(QPalette.ColorRole.Base)
        fg = palette.color(QPalette.ColorRole.Text)

        def mix(t):
            return QColor(int(bg.red() * (1 - t) + fg.red() * t),
                          int(bg.green() * (1 - t) + fg.green() * t),
                          int(bg.blue() * (1 - t) + fg.blue() * t))
        return {"bg": bg, "fg": fg, "grid": mix(0.14), "minor": mix(0.06),
                "axis": mix(0.55), "muted": mix(0.6)}

    # ------------------------------------------------------------ rendering
    def _render_static(self):
        dpr = self.devicePixelRatioF()
        pixmap = QPixmap(max(1, int(self.width() * dpr)), max(1, int(self.height() * dpr)))
        pixmap.setDevicePixelRatio(dpr)
        pixmap.fill(self._colors()["bg"])
        painter = QPainter(pixmap)
        try:
            self._paint_scene(painter, self.width(), self.height())
        finally:
            painter.end()
        self._cache = pixmap
        self._dirty = False

    def _paint_scene(self, p, width, height):
        colors = self._colors()
        font = self.font()
        fm = QFontMetricsF(font)
        rect, y_ticks, y_step, y_labels = self._layout(width, height, fm)
        self._plot_rect = rect
        xmin, xmax, ymin, ymax = self.view
        p.setFont(font)

        x_ticks, x_step = ticks(xmin, xmax, max(2, int(rect.width() / 80)))
        self._paint_grid(p, colors, fm, rect, x_ticks, x_step, y_ticks, y_step, y_labels, width)

        if self._profile is None:
            return
        p.setClipRect(rect.adjusted(-1, -1, 1, 1))
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        self._paint_pipes(p, fm)
        self._paint_lines(p)
        self._paint_pits(p)
        p.setClipping(False)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)

        bold = QFont(font)
        bold.setBold(True)
        bold.setPointSizeF(font.pointSizeF() + 1.5)
        p.setFont(bold)
        p.setPen(QPen(colors["fg"]))
        title = self._profile.path_label
        p.drawText(QPointF(rect.left(), 6 + QFontMetricsF(bold).ascent()), title)
        p.setFont(font)

        if self._show_legend:
            self._paint_legend(p, fm, rect, colors)

    def _paint_grid(self, p, colors, fm, rect, x_ticks, x_step, y_ticks, y_step, y_labels, width):
        xmin, xmax, ymin, ymax = self.view
        minor_pen = QPen(colors["minor"])
        p.setPen(minor_pen)
        for v in minor_ticks(xmin, xmax, x_step, minor_step(x_step, rect.width() / (xmax - xmin))):
            x, _ = self._to_px(v, ymin)
            p.drawLine(QPointF(x, rect.top()), QPointF(x, rect.bottom()))
        for v in minor_ticks(ymin, ymax, y_step, minor_step(y_step, rect.height() / (ymax - ymin))):
            _, y = self._to_px(xmin, v)
            p.drawLine(QPointF(rect.left(), y), QPointF(rect.right(), y))

        grid_pen = QPen(colors["grid"])
        text_pen = QPen(colors["fg"])
        for v, label in zip(y_ticks, y_labels):
            _, y = self._to_px(xmin, v)
            p.setPen(grid_pen)
            p.drawLine(QPointF(rect.left(), y), QPointF(rect.right(), y))
            p.setPen(text_pen)
            p.drawText(QPointF(rect.left() - 6 - fm.horizontalAdvance(label),
                               y + fm.ascent() / 2 - 1), label)
        decimals = tick_decimals(x_step)
        for v in x_ticks:
            x, _ = self._to_px(v, ymin)
            p.setPen(grid_pen)
            p.drawLine(QPointF(x, rect.top()), QPointF(x, rect.bottom()))
            p.setPen(text_pen)
            label = "{:.{}f}".format(v, decimals)
            text_w = fm.horizontalAdvance(label)
            p.drawText(QPointF(min(max(x - text_w / 2, 2.0), width - text_w - 2.0),
                               rect.bottom() + fm.ascent() + 4), label)

        p.setPen(QPen(colors["axis"]))
        p.drawRect(rect)
        p.setPen(text_pen)
        x_title = "Chainage (m)"
        y_title = "Elevation (m)"
        p.drawText(QPointF(rect.center().x() - fm.horizontalAdvance(x_title) / 2,
                           rect.bottom() + fm.height() + fm.ascent() + 6), x_title)
        p.save()
        p.translate(4 + fm.ascent(), rect.center().y())
        p.rotate(-90)
        p.drawText(QPointF(-fm.horizontalAdvance(y_title) / 2, 0), y_title)
        p.restore()

    def _pipe_polygon(self, us, ds, us_inv, ds_inv, rise):
        return _polygon([
            self._to_px(us, us_inv), self._to_px(ds, ds_inv),
            self._to_px(ds, ds_inv + rise), self._to_px(us, us_inv + rise),
        ])

    def _paint_pipes(self, p, fm):
        p.setBrush(QColor(*PIPE_FILL))
        p.setPen(QPen(QColor(PIPE_LINE), 1.0))
        for _index, us, ds, us_inv, ds_inv, rise in self._pipes:
            p.drawPolygon(self._pipe_polygon(us, ds, us_inv, ds_inv, rise))
        p.setBrush(Qt.BrushStyle.NoBrush)

        if not self._label_pipes:
            return
        p.setPen(QPen(QColor("#333333")))
        last_right = -math.inf
        for index, us, ds, us_inv, ds_inv, rise in self._pipes:
            text = self._profile.pipes[index].id_label
            x, y = self._to_px((us + ds) / 2.0, max(us_inv, ds_inv) + rise)
            left = x - fm.horizontalAdvance(text) / 2
            if left < last_right + 4:
                continue  # would overlap the previous label
            p.drawText(QPointF(left, y - 5), text)
            last_right = left + fm.horizontalAdvance(text)

    def _paint_lines(self, p):
        profile = self._profile
        if profile.ground_xy:
            p.setPen(QPen(QColor(GROUND_COLOR), 2.0))
            p.drawPolyline(_polygon([self._to_px(s, z) for s, z in profile.ground_xy]))
            if self._design is not None:
                depth = self._design.get("cover", 0.0) + self._design.get("rise", 0.0)
                pen = QPen(QColor(COVER_COLOR), 1.0)
                pen.setStyle(Qt.PenStyle.DotLine)
                p.setPen(pen)
                p.drawPolyline(_polygon([self._to_px(s, z - depth) for s, z in profile.ground_xy]))
        if self._pipes:
            path = QPainterPath()
            for _index, us, ds, us_inv, ds_inv, _rise in self._pipes:
                x0, y0 = self._to_px(us, us_inv)
                x1, y1 = self._to_px(ds, ds_inv)
                path.moveTo(x0, y0)
                path.lineTo(x1, y1)
            p.setPen(QPen(QColor(INVERT_COLOR), 2.0))
            p.drawPath(path)

    def _junction_color(self):
        """The pipe band's colour as it actually appears (its translucent fill
        blended over the chart background), one step darker so junction pits
        read as part of the pipe system without disappearing."""
        bg = self._colors()["bg"]
        red, green, blue, alpha = PIPE_FILL
        keep = alpha / 255.0
        band = QColor(
            round(red * keep + bg.red() * (1 - keep)),
            round(green * keep + bg.green() * (1 - keep)),
            round(blue * keep + bg.blue() * (1 - keep)),
        )
        return band.darker(JUNCTION_DARKEN)

    def _paint_pits(self, p):
        # Junction pits first, so an open pit at the same spot is drawn on top.
        for color, wanted in ((self._junction_color(), True), (QColor(PIT_COLOR), False)):
            p.setPen(QPen(color, 5.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.FlatCap))
            for pit in self._profile.pits:
                if pit.is_junction != wanted:
                    continue
                x, y_bottom = self._to_px(pit.chainage, pit.bottom)
                _, y_top = self._to_px(pit.chainage, pit.top)
                p.drawLine(QPointF(x, y_bottom), QPointF(x, y_top))

    def _legend_entries(self):
        entries = []
        if self._profile.ground_xy:
            entries.append(("Ground", "line", QColor(GROUND_COLOR)))
        if self._pipes:
            entries.append(("Invert", "line", QColor(INVERT_COLOR)))
            entries.append(("Pipes", "box", None))
        if any(not pit.is_junction for pit in self._profile.pits):
            entries.append(("Open pits", "pit", QColor(PIT_COLOR)))
        if any(pit.is_junction for pit in self._profile.pits):
            entries.append(("Junction pits", "pit", self._junction_color()))
        if self._design is not None and self._profile.ground_xy:
            entries.append(("Min cover", "dots", QColor(COVER_COLOR)))
        return entries

    def _paint_legend(self, p, fm, rect, colors):
        entries = self._legend_entries()
        if not entries:
            return
        swatch, pad, line_h = 24.0, 8.0, fm.height() + 3
        width = pad * 3 + swatch + max(fm.horizontalAdvance(e[0]) for e in entries)
        height = pad * 2 + line_h * len(entries) - 3
        box = QRectF(rect.right() - width - 8, rect.top() + 8, width, height)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        fill = QColor(colors["bg"])
        fill.setAlpha(190)
        p.setBrush(fill)
        p.setPen(QPen(colors["grid"]))
        p.drawRect(box)
        p.setBrush(Qt.BrushStyle.NoBrush)
        y = box.top() + pad
        for name, kind, color in entries:
            mid = y + fm.height() / 2
            x0 = box.left() + pad
            if kind == "box":
                p.setBrush(QColor(*PIPE_FILL))
                p.setPen(QPen(QColor(PIPE_LINE), 1.0))
                p.drawRect(QRectF(x0 + swatch / 2 - 7, mid - 6, 14, 12))
                p.setBrush(Qt.BrushStyle.NoBrush)
            elif kind == "pit":
                p.setPen(QPen(color, 4.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.FlatCap))
                p.drawLine(QPointF(x0 + swatch / 2, mid - 6), QPointF(x0 + swatch / 2, mid + 6))
            else:
                pen = QPen(color, 2.0 if kind == "line" else 1.0)
                if kind == "dots":
                    pen.setStyle(Qt.PenStyle.DotLine)
                p.setPen(pen)
                p.drawLine(QPointF(x0, mid), QPointF(x0 + swatch, mid))
            p.setPen(QPen(colors["fg"]))
            p.drawText(QPointF(x0 + swatch + pad, y + fm.ascent()), name)
            y += line_h
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)

    def paintEvent(self, event):
        dpr = self.devicePixelRatioF()
        if (self._dirty or self._cache is None
                or self._cache.size() != QSize(int(self.width() * dpr), int(self.height() * dpr))):
            self._render_static()
        painter = QPainter(self)
        try:
            painter.drawPixmap(0, 0, self._cache)
            self._paint_overlay(painter)
        finally:
            painter.end()

    # -------------------------------------------------------------- overlay
    def _paint_overlay(self, p):
        if self._profile is None:
            return
        rect = self._plot_rect
        fm = QFontMetricsF(self.font())
        self._paint_pin(p, fm, rect)
        if self._cursor is None or not rect.contains(self._cursor):
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        # Zoomed in, a hovered pipe or pit can extend past the plot area; keep
        # its highlight inside the axes like the rest of the chart.
        p.setClipRect(rect.adjusted(-1, -1, 1, 1))
        hover = self._hover
        if hover is not None and hover[0] == "pipe":
            self._draw_highlight(p, "pipe", hover[1])
        elif hover is not None and hover[0] == "pit":
            self._draw_highlight(p, "pit", hover[2])
        elif hover is not None and hover[0] == "ground" and not self._show_crosshair:
            x, y = self._to_px(hover[1], hover[2])
            p.setPen(QPen(QColor(GROUND_COLOR), 2.0))
            p.setBrush(QColor(255, 255, 255, 220))
            p.drawEllipse(QPointF(x, y), 4.5, 4.5)
        p.setClipping(False)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)

        cursor = self._cursor
        if self._show_crosshair:
            self._paint_crosshair(p, fm, rect, cursor)
        elif hover is not None and not self._is_pinned(hover):
            title, rows = self._tooltip_content(hover)
            self._paint_tooltip(p, fm, cursor, title, rows)

    def _is_pinned(self, hover):
        if self._pin is None:
            return False
        if hover[0] == "pipe":
            return self._pin == ("pipe", hover[1])
        if hover[0] == "pit":
            return self._pin == ("pit", hover[2])
        return False

    def _draw_highlight(self, p, kind, index):
        p.setPen(QPen(HIGHLIGHT_COLOR, 2.0))
        p.setBrush(Qt.BrushStyle.NoBrush)
        if kind == "pipe":
            _i, us, ds, us_inv, ds_inv, rise = self._pipes_by_index()[index]
            p.drawPolygon(self._pipe_polygon(us, ds, us_inv, ds_inv, rise))
        else:
            pit = self._profile.pits[index]
            x, y_bottom = self._to_px(pit.chainage, pit.bottom)
            _, y_top = self._to_px(pit.chainage, pit.top)
            p.drawRect(QRectF(x - 4, y_top - 2, 8, y_bottom - y_top + 4))

    def _paint_pin(self, p, fm, rect):
        """The pinned pipe/pit: highlighted, with its tooltip kept open."""
        if self._pin is None:
            return
        kind, index = self._pin
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setClipRect(rect.adjusted(-1, -1, 1, 1))
        self._draw_highlight(p, kind, index)
        p.setClipping(False)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        anchor = QPointF(*self._to_px(*self._pin_anchor))
        if rect.contains(anchor):  # hidden while panned/zoomed out of view
            hover = ("pipe", index) if kind == "pipe" else ("pit", None, index)
            title, rows = self._tooltip_content(hover)
            self._paint_tooltip(p, fm, anchor, title, rows)

    def _paint_crosshair(self, p, fm, rect, cursor):
        """Freehand crosshair with a live chainage / elevation readout."""
        chainage, elevation = self._to_data(cursor.x(), cursor.y())
        pen = QPen(HIGHLIGHT_COLOR, CROSSHAIR_WIDTH)
        pen.setStyle(Qt.PenStyle.DashLine)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(pen)
        p.drawLine(QPointF(cursor.x(), rect.top()), QPointF(cursor.x(), rect.bottom()))
        p.drawLine(QPointF(rect.left(), cursor.y()), QPointF(rect.right(), cursor.y()))
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        self._paint_tooltip(p, fm, cursor, None, [("Elevation", "{:.2f} m".format(elevation)),
                                                  ("Chainage", "{:.2f} m".format(chainage))])

    def _tooltip_content(self, hover):
        kind = hover[0]
        if kind == "pipe":
            return pipe_tooltip(self._profile.pipes[hover[1]])
        if kind == "pit":
            return pit_tooltip(self._profile.pits[hover[2]])
        return "Ground", [("Elevation", "{:.2f} m".format(hover[2])),
                          ("Chainage", "{:.1f} m".format(hover[1]))]

    def _paint_tooltip(self, p, fm, anchor, title, rows):
        """A card: bold title, then label (muted, left) / value (right) rows."""
        pad_x, pad_y, gap = 10.0, 8.0, 18.0
        line_h = fm.height() + 2
        bold = QFont(self.font())
        bold.setBold(True)
        bold_fm = QFontMetricsF(bold)
        label_w = max(fm.horizontalAdvance(label) for label, _v in rows)
        value_w = max(fm.horizontalAdvance(value) for _l, value in rows)
        inner_w = max(label_w + gap + value_w,
                      bold_fm.horizontalAdvance(title) if title else 0.0)
        width = inner_w + pad_x * 2
        title_h = (bold_fm.height() + 6) if title else 0.0
        height = pad_y * 2 + title_h + line_h * len(rows) - 2

        x = anchor.x() + 16
        y = anchor.y() + 16
        if x + width > self.width() - 4:
            x = anchor.x() - 16 - width
        if y + height > self.height() - 4:
            y = anchor.y() - 16 - height
        box = QRectF(max(4.0, x), max(4.0, y), width, height)

        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(0, 0, 0, 28))
        p.drawRoundedRect(box.translated(1.5, 2.0), 5, 5)  # soft shadow
        p.setBrush(QColor(255, 255, 255, 250))
        p.setPen(QPen(QColor(0, 0, 0, 60), 1.0))
        p.drawRoundedRect(box, 5, 5)

        y_text = box.top() + pad_y
        if title:
            p.setFont(bold)
            p.setPen(QPen(QColor("#111111")))
            p.drawText(QPointF(box.left() + pad_x, y_text + bold_fm.ascent()), title)
            p.setFont(self.font())
            rule_y = y_text + bold_fm.height() + 2
            p.setPen(QPen(QColor(0, 0, 0, 40), 1.0))
            p.drawLine(QPointF(box.left() + pad_x, rule_y), QPointF(box.right() - pad_x, rule_y))
            y_text += title_h
        for label, value in rows:
            baseline = y_text + fm.ascent()
            p.setPen(QPen(QColor("#666666")))
            p.drawText(QPointF(box.left() + pad_x, baseline), label)
            p.setPen(QPen(QColor("#111111")))
            p.drawText(QPointF(box.right() - pad_x - fm.horizontalAdvance(value), baseline), value)
            y_text += line_h
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)

    def _pipes_by_index(self):
        return {entry[0]: entry for entry in self._pipes}

    # ---------------------------------------------------------- hit testing
    def _hit_test(self, pos):
        if self._profile is None or not self._plot_rect.contains(pos):
            return None
        px, py = pos.x(), pos.y()
        for index, pit in enumerate(self._profile.pits):
            x, y_bottom = self._to_px(pit.chainage, pit.bottom)
            _, y_top = self._to_px(pit.chainage, pit.top)
            top_px, bottom_px = sorted((y_top, y_bottom))
            if abs(px - x) <= PIT_HIT_PX and top_px - PIT_HIT_PX <= py <= bottom_px + PIT_HIT_PX:
                return ("pit", pit, index)
        for index, us, ds, us_inv, ds_inv, rise in self._pipes:
            polygon = self._pipe_polygon(us, ds, us_inv, ds_inv, rise)
            if polygon.containsPoint(QPointF(px, py), Qt.FillRule.OddEvenFill):
                return ("pipe", index)
            x0, y0 = self._to_px(us, us_inv + rise / 2.0)
            x1, y1 = self._to_px(ds, ds_inv + rise / 2.0)
            if _segment_distance(px, py, x0, y0, x1, y1) <= PIPE_HIT_PX:
                return ("pipe", index)
        ground = self._profile.ground_xy
        if ground and ground[0][0] <= self._to_data(px, py)[0] <= ground[-1][0]:
            chainage = self._to_data(px, py)[0]
            z = elevation_at_chainage(ground, chainage)
            if z is not None and abs(self._to_px(chainage, z)[1] - py) <= GROUND_HIT_PX:
                return ("ground", chainage, z)
        return None

    def _set_hover(self, hit):
        """Update the hover state and emit the matching signals."""
        self._hover = hit
        # Pipes, pits and the ground line all drive the map.
        target = None
        if hit is not None:
            if hit[0] == "pipe":
                target = ("pipe", hit[1])
            elif hit[0] == "pit":
                target = ("pit", hit[2])
            elif hit[0] == "ground":
                target = ("ground", None)
        if target != self._map_target:
            if self._map_target is not None:
                self.pipeUnhovered.emit()
            if target is not None and target[0] == "pipe":
                self.pipeHovered.emit(target[1])
            elif target is not None and target[0] == "pit":
                self.pitHovered.emit(target[1])
        if target is not None and target[0] == "ground":
            self.groundHovered.emit(hit[1])
        self._map_target = target

    # ---------------------------------------------------------- interaction
    @staticmethod
    def _event_pos(event):
        if hasattr(event, "position"):
            return QPointF(event.position())
        if hasattr(event, "localPos"):
            return QPointF(event.localPos())
        if hasattr(event, "posF"):
            return QPointF(event.posF())
        return QPointF(event.pos())

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_pos = self._event_pos(event)
            self._press_view = self.view
            self._panning = False
            self.setFocus()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        pos = self._event_pos(event)
        if self._press_pos is not None:
            moved = math.hypot(pos.x() - self._press_pos.x(), pos.y() - self._press_pos.y())
            if not self._panning and moved > CLICK_SLOP_PX:
                self._panning = True
                self.setCursor(Qt.CursorShape.ClosedHandCursor)
            if self._panning:
                self._pan(pos)
        self._cursor = pos
        if self._panning:
            self._set_hover(None)
        else:
            self._set_hover(self._hit_test(pos))
        self.update()

    def _pan(self, pos):
        xmin, xmax, ymin, ymax = self._press_view
        rect = self._plot_rect
        dx = (pos.x() - self._press_pos.x()) * (xmax - xmin) / max(rect.width(), 1.0)
        dy = (pos.y() - self._press_pos.y()) * (ymax - ymin) / max(rect.height(), 1.0)
        self.view = (xmin - dx, xmax - dx, ymin + dy, ymax + dy)
        self.auto_view = False
        self._invalidate()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._press_pos is not None:
            was_panning = self._panning
            self._press_pos = None
            self._panning = False
            self.unsetCursor()
            if not was_panning:
                hit = self._hit_test(self._event_pos(event))
                if hit is not None and hit[0] == "pipe":
                    self._set_pin("pipe", hit[1], self._event_pos(event))
                    self.pipeClicked.emit(hit[1])
                elif hit is not None and hit[0] == "pit":
                    self._set_pin("pit", hit[2], self._event_pos(event))
                    self.pitClicked.emit(hit[2])
                else:
                    # A plain click on blank space or the ground line means the
                    # user has moved on. (A drag is a pan and keeps the pin.)
                    self.clear_pin()
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.zoom_full()

    def leaveEvent(self, event):
        self._cursor = None
        self._set_hover(None)
        self.update()
        super().leaveEvent(event)

    def wheelEvent(self, event):
        delta = event.angleDelta().y()
        if delta == 0 or self._profile is None:
            return
        pos = self._event_pos(event)
        cx, cy = self._to_data(pos.x(), pos.y())
        factor = 0.8 ** (delta / 120.0)
        modifiers = event.modifiers()
        xmin, xmax, ymin, ymax = self.view
        if not modifiers & Qt.KeyboardModifier.ShiftModifier:
            xmin, xmax = cx - (cx - xmin) * factor, cx + (xmax - cx) * factor
        if not modifiers & Qt.KeyboardModifier.ControlModifier:
            ymin, ymax = cy - (cy - ymin) * factor, cy + (ymax - cy) * factor
        if xmax - xmin < 1e-6 or ymax - ymin < 1e-6:
            return
        self.view = (xmin, xmax, ymin, ymax)
        self.auto_view = False
        self._invalidate()
        event.accept()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Home, Qt.Key.Key_0):
            self.zoom_full()
            return
        super().keyPressEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._dirty = True

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.PaletteChange, QEvent.Type.StyleChange,
                            QEvent.Type.FontChange):
            self._invalidate()

    def contextMenuEvent(self, event):
        menu = QMenu(self)
        clear = menu.addAction("Clear highlight", self.clear_pin)
        clear.setEnabled(self.has_pin())
        menu.addSeparator()
        menu.addAction("Zoom full", self.zoom_full)
        menu.addSeparator()
        menu.addAction("Save as PNG…", lambda: self.save_image("png"))
        menu.addAction("Save as JPEG…", lambda: self.save_image("jpg"))
        menu.addAction("Save as SVG (vector)…", lambda: self.save_image("svg"))
        menu.addSeparator()
        menu.addAction("Copy to clipboard", self.copy_image)
        menu.exec(event.globalPos())

    # --------------------------------------------------------------- export
    def render_image(self, scale=EXPORT_SCALE, opaque=False):
        """The chart (without hover overlay) as a QImage at ``scale`` x screen size."""
        width, height = self.width(), self.height()
        fmt = QImage.Format.Format_RGB32 if opaque else QImage.Format.Format_ARGB32_Premultiplied
        image = QImage(max(1, int(width * scale)), max(1, int(height * scale)), fmt)
        image.setDevicePixelRatio(scale)
        image.fill(self._colors()["bg"])
        painter = QPainter(image)
        try:
            self._paint_scene(painter, width, height)
        finally:
            painter.end()
        return image

    def save_svg(self, path):
        from qgis.PyQt.QtSvg import QSvgGenerator

        generator = QSvgGenerator()
        generator.setFileName(path)
        generator.setSize(self.size())
        generator.setViewBox(QRectF(0, 0, self.width(), self.height()))
        generator.setTitle(self._profile.path_label if self._profile else "Long section")
        painter = QPainter(generator)
        try:
            painter.fillRect(QRectF(0, 0, self.width(), self.height()), self._colors()["bg"])
            self._paint_scene(painter, self.width(), self.height())
        finally:
            painter.end()
        return True

    def export_to(self, path, fmt):
        fmt = fmt.lower()
        if fmt == "svg":
            return self.save_svg(path)
        if fmt in ("jpg", "jpeg"):
            return self.render_image(opaque=True).save(path, "JPG", 95)
        return self.render_image().save(path, "PNG")

    def save_image(self, fmt="png"):
        filters = {"png": "PNG image (*.png)", "jpg": "JPEG image (*.jpg *.jpeg)",
                   "svg": "SVG vector image (*.svg)"}
        path, _ = QFileDialog.getSaveFileName(self, "Export plot image", "long_section." + fmt,
                                              filters[fmt])
        if not path:
            return False
        extensions = {"png": (".png",), "jpg": (".jpg", ".jpeg"), "svg": (".svg",)}[fmt]
        if not path.lower().endswith(extensions):
            path += extensions[0]
        return self.export_to(path, fmt)

    def copy_image(self):
        (QGuiApplication.clipboard() or QApplication.clipboard()).setImage(self.render_image())
