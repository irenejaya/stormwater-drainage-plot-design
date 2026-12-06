# -*- coding: utf-8 -*-
"""Main dock widget: layer/field setup, pick-a-pipe, path list, profile plot."""

import csv
import json
import os

from qgis.core import (
    Qgis,
    QgsApplication,
    QgsMapLayerProxyModel,
    QgsMapRendererParallelJob,
    QgsMapSettings,
    QgsProject,
    QgsRectangle,
    QgsSnappingConfig,
    QgsTask,
    QgsTolerance,
    QgsVectorLayer,
)
from qgis.gui import (
    QgsCollapsibleGroupBox,
    QgsDockWidget,
    QgsHighlight,
    QgsMapLayerComboBox,
    QgsVertexMarker,
)
from qgis.PyQt.QtCore import (
    QBuffer, QByteArray, QEvent, QIODevice, QObject, QPointF, Qt, QSize, QTimer, QUrl,
)
from qgis.PyQt.QtGui import (
    QColor, QDesktopServices, QFont, QFontMetricsF, QIcon, QPainter, QPalette, QPixmap,
)
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..constants import MESSAGE_TAG, PLUGIN_NAME
from ..core import design as design_core
from ..core import field_utils, pit_model, profile_export, scene3d
from ..core.chainage import build_chainage, path_length, point_at_distance
from ..core.ground_sampler import find_ground_gaps, sample_ground_along_path
from ..core.invert_interp import resolve_continuous_inverts
from ..core.network_graph import build_pipe_graph
from ..core.pit_model import match_pits_to_path
from ..core.plot_builder import pipe_tooltip, pit_tooltip
from ..core.profile_model import ProfileData
from ..core.trace import (
    MAX_PATHS, Path, collect_upstream_network, enumerate_upstream_paths, order_selected_chain,
    split_selected_paths,
)
from .layer_list import LayerListWidget
from .plot_view import ProfilePlotView
from .viewer_server import ViewerServer

# Map scale used when clicking a pit in the plot (a point has no extent to fit).
PIT_ZOOM_SCALE = 250
# The browser 3D viewer's page and scripts, served by ViewerServer.
VIEWER_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "viewer")
# JPEG quality of the QGIS map laid on the 3D ground.
MAP_JPEG_QUALITY = 85

class _CountBadge(QLabel):
    """"N layers" text pinned to the top-right of a collapsible box's title row.

    It is a sibling of the box, not a child: a collapsed ``QgsCollapsibleGroupBox``
    hides all of its children, and the count should stay visible then.
    """

    def __init__(self, box):
        super().__init__(box.parentWidget())
        self._box = box
        self.setStyleSheet("color: gray;")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        box.installEventFilter(self)
        self.set_count(0)

    def set_count(self, count):
        self.setText("No layers" if count == 0 else f"{count} layer{'s' if count != 1 else ''}")
        self._place()

    def eventFilter(self, obj, event):
        if event.type() in (QEvent.Type.Resize, QEvent.Type.Move, QEvent.Type.Show):
            self._place()
        return False

    def _place(self):
        self.adjustSize()
        geometry = self._box.geometry()
        self.move(max(0, geometry.right() - self.width() - 10), geometry.top() + 2)
        self.show()
        self.raise_()


class StormwaterDrainageDockWidget(QgsDockWidget):
    def __init__(self, iface, parent=None):
        super().__init__(PLUGIN_NAME, parent)
        self.setObjectName("StormwaterDrainageDockWidget")
        self._iface = iface
        self._canvas = iface.mapCanvas()

        self._graph = None
        self._paths = []
        self._ch_max = 0.0
        self._plotted_selected = False  # the last run was "Plot selected pipes only"
        self._separate_paths = False    # its paths are separate runs, aligned per group
        self._upstream_pipes = []
        self._pit_records = []
        self._highlight = None
        self._highlight_key = None
        self._current_profile = None
        self._pinned = False  # a clicked plot feature keeps its map highlight
        self._chainage_marker = None

        # 3D view: built in a background task, served to the browser locally.
        self._viewer_server = None
        self._scene = None
        self._scene_id = 0
        self._scene_task = None
        self._scene_generation = 0  # bumped to ignore a task that finishes after close
        self._scene_crs = None
        # The QGIS map laid on the 3D ground, drawn when the viewer asks for it.
        self._map_job = None        # QgsMapRendererParallelJob drawing it now
        self._map_redraw = False    # draw again when that job finishes
        self._map_image = None      # (scene id, JPEG bytes)
        self._map_error = None

        # Design mode: pipes are digitised straight into a design layer.
        self._design_layer = None
        self._design_active = False
        self._design_records = []
        self._design_stations = ([], [])
        self._design_ground = []
        self._updating_table = False
        self._updating_design = False
        # Edit signals arrive in bursts (one per feature/attribute) - coalesce
        # them into a single rebuild.
        self._design_refresh_timer = QTimer(self)
        self._design_refresh_timer.setSingleShot(True)
        self._design_refresh_timer.setInterval(150)
        self._design_refresh_timer.timeout.connect(self._refresh_design_from_layer)

        self._build_ui()

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        root = QWidget(self)
        self.setWidget(root)
        root_layout = QVBoxLayout(root)

        self._tabs = QTabWidget()
        self._tabs.addTab(self._build_settings_tab(), "Settings")
        self._plot_tab = self._build_plot_tab()
        self._tabs.addTab(self._plot_tab, "Plot")
        self._design_tab = self._build_design_tab()
        self._tabs.addTab(self._design_tab, "Design")
        # Taller tab row gives the corner Run Plot button (and its margins)
        # more room to breathe - the corner widget is squeezed to whatever
        # height the tab bar itself has.
        self._tabs.tabBar().setStyleSheet("QTabBar::tab { height: 28px; }")
        root_layout.addWidget(self._tabs)

        # Corner widget (not inside either tab) so Run Plot is always
        # reachable without switching away from the Plot tab first. Wrapped in
        # a margin container - a corner widget otherwise sits flush against
        # the panel edge with no breathing room.
        self._run_button = QToolButton()
        self._run_button.setIcon(QgsApplication.getThemeIcon("mActionStart.svg"))
        self._run_button.setToolTip("Run Plot")
        self._run_button.setAutoRaise(True)
        self._run_button.setIconSize(QSize(20, 20))
        self._run_button.clicked.connect(self._on_run)
        corner = QWidget()
        corner_layout = QHBoxLayout(corner)
        corner_layout.setContentsMargins(6, 4, 10, 4)
        corner_layout.addStretch(1)
        corner_layout.addWidget(self._icon_button(
            "mActionRefresh.svg",
            "Refresh the plot from the current layer values (keeps the selected path and zoom)",
            self._on_refresh,
            fallback_text="Refresh",
        ))
        corner_layout.addWidget(self._icon_button(
            "mActionZoomFullExtent.svg",
            "Zoom full (fit the whole profile)",
            lambda: self._plot_view.zoom_full(),
            fallback_text="Zoom full",
        ))
        # The word "3D" says what this button does more plainly than any
        # theme icon. It is drawn as an icon so it lines up with the rest,
        # a little wider than them so the letters can be as tall as possible.
        open_3d = self._icon_button(
            self._text_icon("3D", self, QSize(26, 20)),
            "Open the plotted network in 3D, in your web browser. Click a pipe "
            "or pit there to find it on the map.",
            self._on_open_3d,
            fallback_text="3D",
        )
        open_3d.setIconSize(QSize(26, 20))
        corner_layout.addWidget(open_3d)
        divider = QFrame()
        divider.setFrameShape(QFrame.Shape.VLine)
        divider.setFrameShadow(QFrame.Shadow.Sunken)
        corner_layout.addWidget(divider)
        corner_layout.addWidget(self._icon_button(
            "mActionSharingExport.svg",
            "Export the plotted profile to CSV (ground/invert/obvert series "
            "plus a per-pipe band table)",
            self._on_export_profile,
            fallback_text="Export CSV",
        ))
        corner_layout.addWidget(self._icon_button(
            "mActionDeselectAll.svg",
            "Deselect features from all layers, ready to select another pipe to trace",
            self._on_deselect_all,
            fallback_text="Deselect all",
        ))
        # Run Plot is added last so it always stays hard right.
        corner_layout.addWidget(self._run_button)
        self._tabs.setCornerWidget(corner, Qt.Corner.TopRightCorner)

    def _build_settings_tab(self):
        content = QWidget()
        outer = QVBoxLayout(content)

        columns = QHBoxLayout()

        # ---- Left column: pipe layers + shared field mapping ----
        left_box = QGroupBox("Pipe Input")
        left_layout = QVBoxLayout(left_box)
        self._pipe_layers = LayerListWidget(
            QgsMapLayerProxyModel.Filter.LineLayer, validator=self._validate_pipe_layer
        )
        self._pipe_layers.changed.connect(self._on_pipe_layers_changed)
        left_layout.addWidget(self._pipe_layers)

        left_form = QFormLayout()
        left_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        self._id_combo = QComboBox()
        left_form.addRow("ID field:", self._id_combo)
        self._us_combo = QComboBox()
        left_form.addRow("US_Invert field:", self._us_combo)
        self._ds_combo = QComboBox()
        left_form.addRow("DS_Invert field:", self._ds_combo)
        self._type_combo = QComboBox()
        left_form.addRow("Type field:", self._type_combo)
        self._width_combo = QComboBox()
        left_form.addRow("Width/Diameter field:", self._width_combo)
        self._height_combo = QComboBox()
        left_form.addRow("Height field:", self._height_combo)
        self._number_combo = QComboBox()
        left_form.addRow("Number_of field:", self._number_combo)
        left_config = self._field_config_box(left_form, self._on_pipe_layers_changed)
        left_layout.addWidget(left_config)
        self._pipe_count = _CountBadge(left_config)
        left_layout.addStretch(1)

        # ---- Right column: pit layers + shared field mapping ----
        right_box = QGroupBox("Pits Input")
        right_layout = QVBoxLayout(right_box)
        self._pit_layers = LayerListWidget(
            QgsMapLayerProxyModel.Filter.PointLayer, validator=self._validate_pit_layer
        )
        self._pit_layers.changed.connect(self._on_pit_layers_changed)
        right_layout.addWidget(self._pit_layers)

        right_form = QFormLayout()
        right_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        self._pit_id_combo = QComboBox()
        right_form.addRow("ID field:", self._pit_id_combo)
        self._pit_type_combo = QComboBox()
        right_form.addRow("Type field (NULL/node = junction):", self._pit_type_combo)
        self._pit_us_combo = QComboBox()
        right_form.addRow("US_Invert field:", self._pit_us_combo)
        self._pit_ds_combo = QComboBox()
        right_form.addRow("DS_Invert field:", self._pit_ds_combo)
        self._pit_inlet_combo = QComboBox()
        right_form.addRow("Inlet_Type field:", self._pit_inlet_combo)
        self._pit_number_combo = QComboBox()
        right_form.addRow("Number_of field:", self._pit_number_combo)
        self._pit_conn_combo = QComboBox()
        right_form.addRow("Conn_1D_2D field:", self._pit_conn_combo)
        right_config = self._field_config_box(right_form, self._on_pit_layers_changed)
        right_layout.addWidget(right_config)
        self._pit_count = _CountBadge(right_config)
        right_layout.addStretch(1)

        # Make every field widget fill its column instead of collapsing to its
        # icon/content width.
        for combo in (
            self._id_combo, self._us_combo, self._ds_combo, self._type_combo,
            self._width_combo, self._height_combo, self._number_combo,
            self._pit_id_combo, self._pit_type_combo, self._pit_us_combo,
            self._pit_ds_combo, self._pit_inlet_combo, self._pit_number_combo,
            self._pit_conn_combo,
        ):
            combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            combo.setMinimumWidth(140)

        # Equal-width columns that grow/shrink together with the dock.
        columns.addWidget(left_box, 1)
        columns.addWidget(right_box, 1)
        outer.addLayout(columns)

        # ---- Elevation input + Run settings (below both columns) ----
        dem_box = QGroupBox("Elevation input")
        dem_layout = QVBoxLayout(dem_box)
        dem_form = QFormLayout()
        dem_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        self._dem_combo = QgsMapLayerComboBox()
        self._dem_combo.setFilters(QgsMapLayerProxyModel.Filter.RasterLayer)
        self._dem_combo.setAllowEmptyLayer(True)
        self._dem_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._dem_combo.setMinimumWidth(140)
        dem_form.addRow("Ground (DEM):", self._dem_combo)
        dem_layout.addLayout(dem_form)
        outer.addWidget(dem_box)

        run_box = QGroupBox("Run settings")
        run_layout = QVBoxLayout(run_box)
        run_form = QFormLayout()
        run_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        self._mode_combo = QComboBox()
        self._mode_combo.addItem("Trace upstream from selected pipe")
        self._mode_combo.addItem("Plot selected pipes only")
        self._mode_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        run_form.addRow("Mode:", self._mode_combo)
        run_layout.addLayout(run_form)

        hint = QLabel(
            "<b>Trace upstream</b> mode: select the downstream-most pipe on "
            "the map. <b>Selected pipes only</b> mode: select every pipe you "
            "want plotted. One connected line gives one path; separate lines "
            "and branches each get their own path. "
            "Then click <b>Run Plot</b> (top-right of the panel). With "
            "<b>Highlight only selected path</b> on, the map then shows only "
            "the current path, so select again before the next run."
        )
        hint.setWordWrap(True)
        hint.setTextFormat(Qt.TextFormat.RichText)
        run_layout.addWidget(hint)
        outer.addWidget(run_box)
        outer.addStretch(1)

        # Scrollable so the dock doesn't need to grow taller than before to
        # fit pipe fields + pits + elevation + run settings all at once.
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(content)
        return scroll

    def _build_plot_tab(self):
        tab = QWidget()
        layout = QVBoxLayout(tab)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        self._plot_view = ProfilePlotView()
        self._plot_view.pipeClicked.connect(self._on_plot_pipe_clicked)
        self._plot_view.pipeHovered.connect(self._on_plot_pipe_hovered)
        self._plot_view.pipeUnhovered.connect(self._on_plot_pipe_unhovered)
        self._plot_view.pitClicked.connect(self._on_plot_pit_clicked)
        self._plot_view.pitHovered.connect(self._on_plot_pit_hovered)
        self._plot_view.pinCleared.connect(self._on_plot_pin_cleared)
        self._plot_view.groundHovered.connect(self._on_plot_ground_hovered)
        splitter.addWidget(self._plot_view)

        side_panel = QWidget()
        side_layout = QVBoxLayout(side_panel)
        side_layout.setContentsMargins(4, 0, 0, 0)
        self._highlight_check = QCheckBox("Highlight only selected path")
        self._highlight_check.setChecked(True)
        self._highlight_check.toggled.connect(self._on_highlight_toggled)
        side_layout.addWidget(self._highlight_check)
        self._label_network_check = QCheckBox("Label network")
        self._label_network_check.toggled.connect(self._on_label_network_toggled)
        side_layout.addWidget(self._label_network_check)
        self._crosshair_check = QCheckBox("Show crosshair")
        self._crosshair_check.setChecked(False)
        self._crosshair_check.toggled.connect(self._on_crosshair_toggled)
        side_layout.addWidget(self._crosshair_check)
        self._legend_check = QCheckBox("Show legend")
        self._legend_check.setChecked(True)
        self._legend_check.toggled.connect(self._on_legend_toggled)
        side_layout.addWidget(self._legend_check)
        paths_row = QHBoxLayout()
        paths_row.addWidget(QLabel("Paths"))
        paths_row.addStretch(1)
        self._prev_path_button = self._icon_button(
            "mActionArrowUp.svg", "Previous path", lambda: self._step_path(-1), fallback_text="▲"
        )
        self._next_path_button = self._icon_button(
            "mActionArrowDown.svg", "Next path", lambda: self._step_path(1), fallback_text="▼"
        )
        paths_row.addWidget(self._prev_path_button)
        paths_row.addWidget(self._next_path_button)
        side_layout.addLayout(paths_row)
        self._path_list = QListWidget()
        self._path_list.currentRowChanged.connect(self._on_path_selected)
        self._path_list.currentRowChanged.connect(self._update_path_buttons)
        side_layout.addWidget(self._path_list)
        self._update_path_buttons()
        splitter.addWidget(side_panel)

        splitter.setStretchFactor(0, 4)
        splitter.setStretchFactor(1, 1)
        layout.addWidget(splitter)
        return tab

    def _build_design_tab(self):
        tab = QWidget()
        layout = QVBoxLayout(tab)

        controls = QGroupBox("Design layer")
        controls_layout = QVBoxLayout(controls)

        layer_row = QHBoxLayout()
        start_button = QPushButton("Start pipe layer")
        start_button.setToolTip(
            "Create an empty line layer carrying this tool's pipe schema and "
            "begin digitising into it."
        )
        start_button.clicked.connect(self._on_start_design_layer)
        layer_row.addWidget(start_button)
        layer_row.addWidget(QLabel("Design layer:"))
        self._design_layer_combo = QgsMapLayerComboBox()
        self._design_layer_combo.setFilters(QgsMapLayerProxyModel.Filter.LineLayer)
        self._design_layer_combo.setAllowEmptyLayer(True)
        self._design_layer_combo.setLayer(None)
        self._design_layer_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._design_layer_combo.setMinimumWidth(160)
        self._design_layer_combo.layerChanged.connect(self._on_design_layer_selected)
        layer_row.addWidget(self._design_layer_combo, 1)
        self._draw_button = self._icon_button(
            "mActionToggleEditing.svg",
            "Draw pipes - put the design layer into edit mode with snapping on "
            "and start QGIS's Add Line tool. Every line you draw becomes one pipe.",
            self._on_design_draw,
            fallback_text="Draw pipes",
        )
        layer_row.addWidget(self._draw_button)
        layer_row.addWidget(self._icon_button(
            "mActionSaveEdits.svg", "Save edits", self._on_design_save_edits,
            fallback_text="Save edits",
        ))
        controls_layout.addLayout(layer_row)

        row = QHBoxLayout()
        row.addWidget(QLabel("Cover (m):"))
        self._cover_spin = QDoubleSpinBox()
        self._cover_spin.setRange(0.0, 20.0)
        self._cover_spin.setSingleStep(0.05)
        self._cover_spin.setDecimals(2)
        self._cover_spin.setValue(0.60)
        self._cover_spin.valueChanged.connect(self._on_design_options_changed)
        row.addWidget(self._cover_spin)
        row.addWidget(QLabel("Diameter (mm):"))
        self._dia_spin = QDoubleSpinBox()
        self._dia_spin.setRange(0.0, 5000.0)
        self._dia_spin.setSingleStep(75.0)
        self._dia_spin.setDecimals(0)
        self._dia_spin.setValue(375.0)
        self._dia_spin.valueChanged.connect(self._on_design_options_changed)
        row.addWidget(self._dia_spin)
        row.addWidget(QLabel("Slope (%):"))
        self._slope_spin = QDoubleSpinBox()
        self._slope_spin.setRange(0.0, 50.0)
        self._slope_spin.setSingleStep(0.1)
        self._slope_spin.setDecimals(2)
        self._slope_spin.setValue(1.00)
        self._slope_spin.valueChanged.connect(self._on_design_options_changed)
        row.addWidget(self._slope_spin)
        row.addStretch(1)
        controls_layout.addLayout(row)

        hint = QLabel(
            "1. Pick a <b>Ground (DEM)</b> on the Settings tab. "
            "2. <b>Start pipe layer</b> (or choose an existing design layer), "
            "then <b>Draw pipes</b> - digitise with QGIS's normal Add Line "
            "tool, snapping on, one line per pipe. Each finished pipe is "
            "graded from the settings above and plotted straight away. "
            "3. Edit any white cell below, or edit the layer in QGIS, then hit "
            "<b>Recalculate inverts</b> to re-grade the whole chain."
        )
        hint.setWordWrap(True)
        hint.setTextFormat(Qt.TextFormat.RichText)
        controls_layout.addWidget(hint)
        layout.addWidget(controls)

        self._design_table = QTableWidget(0, len(design_core.COLUMN_HEADERS))
        self._design_table.setHorizontalHeaderLabels(design_core.COLUMN_HEADERS)
        self._design_table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Stretch
        )
        self._design_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._design_table.itemChanged.connect(self._on_design_table_edited)
        self._design_table.itemSelectionChanged.connect(self._on_design_row_selected)
        layout.addWidget(self._design_table)

        buttons = QHBoxLayout()
        buttons.addWidget(self._icon_button(
            "mActionDeleteSelectedFeatures.svg", "Delete selected pipe",
            self._on_design_delete_selected, fallback_text="Delete selected pipe",
        ))
        buttons.addWidget(self._icon_button(
            "mActionCalculateField.svg",
            "Recalculate inverts - re-derive every US/DS invert from the current "
            "alignment geometry, ground cover, diameter and slope.",
            self._on_design_recalculate, fallback_text="Recalculate inverts",
        ))
        show_button = QPushButton("Show design plot")
        show_button.clicked.connect(lambda: self._reload_design_plot(switch_tab=True))
        buttons.addWidget(show_button)
        buttons.addStretch(1)
        csv_button = QPushButton("Export CSV...")
        csv_button.clicked.connect(self._on_design_export_csv)
        buttons.addWidget(csv_button)
        layout.addLayout(buttons)
        return tab

    # --------------------------------------------------------------- state
    @staticmethod
    def _field_config_box(form, on_reset):
        """Collapsed, unticked group holding a field-mapping form.

        Unticked, the fields stay greyed out and keep their auto-detected
        (TUFLOW-name) choice, so a TUFLOW layer needs no setup. Ticking makes
        them editable; unticking again restores the auto-detected choice.
        """
        box = QgsCollapsibleGroupBox("Field configurations")
        box.setCheckable(True)
        box.setChecked(False)
        box.setCollapsed(True)
        box.setLayout(form)
        box.toggled.connect(lambda checked: on_reset() if not checked else None)
        return box

    @staticmethod
    def _icon_button(icon_name, tooltip, slot, fallback_text=""):
        """Flat QGIS-themed tool button, falling back to text if the icon is
        missing from the active theme. ``icon_name`` is a theme icon name or
        a ready-made QIcon."""
        button = QToolButton()
        icon = QgsApplication.getThemeIcon(icon_name) if isinstance(icon_name, str) else icon_name
        if icon.isNull():
            button.setText(fallback_text or tooltip)
        else:
            button.setIcon(icon)
            button.setIconSize(QSize(20, 20))
        button.setToolTip(tooltip)
        button.setAutoRaise(True)
        button.clicked.connect(slot)
        return button

    @staticmethod
    def _text_icon(text, widget, size):
        """``text`` in bold as an icon of ``size`` (a QSize), centred on the
        letters themselves rather than the font's line height, so it sits
        level with the theme icons beside it. Drawn in the theme's button
        text colour, so it suits dark themes too."""
        font = QFont(widget.font())
        font.setBold(True)
        width, height = size.width(), size.height()
        font.setPixelSize(height)
        ink = QFontMetricsF(font).tightBoundingRect(text)
        while font.pixelSize() > 6 and (ink.width() > width - 2 or ink.height() > height - 6):
            font.setPixelSize(font.pixelSize() - 1)
            ink = QFontMetricsF(font).tightBoundingRect(text)
        color = widget.palette().color(QPalette.ColorRole.ButtonText)
        icon = QIcon()
        for ratio in (1.0, 2.0):  # crisp on standard and high-DPI screens
            pixmap = QPixmap(round(width * ratio), round(height * ratio))
            pixmap.setDevicePixelRatio(ratio)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            painter.setFont(font)
            painter.setPen(color)
            painter.drawText(QPointF((width - ink.width()) / 2 - ink.left(),
                                     (height - ink.height()) / 2 - ink.top()), text)
            painter.end()
            icon.addPixmap(pixmap)
        return icon

    def _validate_pipe_layer(self, layer):
        existing = self._pipe_layers.layers()
        if not existing:
            return True, ""
        chosen = [
            c.currentText()
            for c in (
                self._id_combo, self._us_combo, self._ds_combo, self._type_combo,
                self._width_combo, self._height_combo, self._number_combo,
            )
            if c.currentText()
        ]
        layer_fields_lower = {f.name().lower() for f in layer.fields()}
        missing = [name for name in chosen if name.lower() not in layer_fields_lower]
        if missing:
            return False, (
                f"'{layer.name()}' is missing field(s) already mapped for the "
                f"pipe layers: {', '.join(missing)}."
            )
        return True, ""

    def _validate_pit_layer(self, layer):
        existing = self._pit_layers.layers()
        if not existing:
            return True, ""
        chosen = [
            c.currentText()
            for c in (
                self._pit_id_combo, self._pit_type_combo, self._pit_us_combo,
                self._pit_ds_combo, self._pit_inlet_combo, self._pit_number_combo,
                self._pit_conn_combo,
            )
            if c.currentText()
        ]
        layer_fields_lower = {f.name().lower() for f in layer.fields()}
        missing = [name for name in chosen if name.lower() not in layer_fields_lower]
        if missing:
            return False, (
                f"'{layer.name()}' is missing field(s) already mapped for the "
                f"pit layers: {', '.join(missing)}."
            )
        return True, ""

    def _on_pipe_layers_changed(self):
        layers = self._pipe_layers.layers()
        self._pipe_count.set_count(len(layers))
        field_utils.populate_common_field_combo(self._id_combo, layers, field_utils.ID_FIELD_CANDIDATES)
        field_utils.populate_common_field_combo(self._us_combo, layers, field_utils.US_INVERT_CANDIDATES)
        field_utils.populate_common_field_combo(self._ds_combo, layers, field_utils.DS_INVERT_CANDIDATES)
        field_utils.populate_common_field_combo(self._type_combo, layers, field_utils.TYPE_FIELD_CANDIDATES)
        field_utils.populate_common_field_combo(self._width_combo, layers, field_utils.WIDTH_FIELD_CANDIDATES)
        field_utils.populate_common_field_combo(self._height_combo, layers, field_utils.HEIGHT_FIELD_CANDIDATES)
        field_utils.populate_common_field_combo(self._number_combo, layers, field_utils.NUMBER_FIELD_CANDIDATES)
        self._graph = None

    def _on_pit_layers_changed(self):
        layers = self._pit_layers.layers()
        self._pit_count.set_count(len(layers))
        field_utils.populate_common_field_combo(self._pit_id_combo, layers, field_utils.PIT_ID_FIELD_CANDIDATES)
        field_utils.populate_common_field_combo(self._pit_type_combo, layers, field_utils.PIT_TYPE_FIELD_CANDIDATES)
        field_utils.populate_common_field_combo(self._pit_us_combo, layers, field_utils.US_INVERT_CANDIDATES)
        field_utils.populate_common_field_combo(self._pit_ds_combo, layers, field_utils.DS_INVERT_CANDIDATES)
        field_utils.populate_common_field_combo(self._pit_inlet_combo, layers, field_utils.PIT_INLET_FIELD_CANDIDATES)
        field_utils.populate_common_field_combo(self._pit_number_combo, layers, field_utils.NUMBER_FIELD_CANDIDATES)
        field_utils.populate_common_field_combo(self._pit_conn_combo, layers, field_utils.CONN_1D_2D_CANDIDATES)
        self._pit_records = []

    def _on_deselect_all(self):
        """Deselect features on every layer, like QGIS's own "Deselect
        Features from All Layers", plus clearing this panel's map highlight
        and hover marker."""
        # QgisInterface doesn't expose this action, so look it up on the main
        # window to get exactly the native behaviour (including mesh layers).
        action = self._iface.mainWindow().findChild(QObject, "mActionDeselectAll")
        if action is not None and hasattr(action, "trigger"):
            action.trigger()
        else:
            for layer in QgsProject.instance().mapLayers().values():
                if isinstance(layer, QgsVectorLayer):
                    layer.removeSelection()
        self._plot_view.clear_pin()  # also drops the pinned map highlight
        if self._highlight is not None:
            self._highlight.hide()
            self._highlight = None
        self._highlight_key = None
        if self._chainage_marker is not None:
            self._chainage_marker.hide()
        self._canvas.refresh()

    def _pipe_layer_specs(self):
        return [
            {
                "layer": layer,
                "id_field": self._id_combo.currentText() or None,
                "us_field": self._us_combo.currentText() or None,
                "ds_field": self._ds_combo.currentText() or None,
                "type_field": self._type_combo.currentText() or None,
                "width_field": self._width_combo.currentText() or None,
                "height_field": self._height_combo.currentText() or None,
                "number_field": self._number_combo.currentText() or None,
            }
            for layer in self._pipe_layers.layers()
        ]

    def _build_pit_records(self):
        """Pit records (every type) from every configured pit layer."""
        pit_layers = self._pit_layers.layers()
        if not pit_layers:
            return []
        pit_specs = [
            {
                "layer": layer,
                "id_field": self._pit_id_combo.currentText() or None,
                "type_field": self._pit_type_combo.currentText() or None,
                "us_field": self._pit_us_combo.currentText() or None,
                "ds_field": self._pit_ds_combo.currentText() or None,
                "inlet_field": self._pit_inlet_combo.currentText() or None,
                "number_field": self._pit_number_combo.currentText() or None,
                "conn_field": self._pit_conn_combo.currentText() or None,
            }
            for layer in pit_layers
        ]
        records, _issues = pit_model.build_pit_records(pit_specs)
        return records

    # ------------------------------------------------------------- refresh
    def _on_refresh(self):
        """Redraw the open plot from the layers' current values.

        Does not re-trace from the map selection (the dock changes that to
        highlight the current path). Instead each path's pipes are looked up
        again, by layer and feature id, in a freshly built network, so edited
        inverts, sizes, lengths and pits are picked up while the selected path
        and your zoom stay put.
        """
        bar = self._iface.messageBar()
        if self._design_active:
            self._reload_design_plot()
            return
        if not self._paths:
            bar.pushMessage(MESSAGE_TAG, "Nothing to refresh yet - run a plot first.",
                            level=Qgis.MessageLevel.Info, duration=4)
            return
        try:
            graph = build_pipe_graph(self._pipe_layer_specs())
        except Exception as exc:  # noqa: BLE001 - surface any build error to the user
            QMessageBox.critical(self, MESSAGE_TAG, f"Failed to rebuild the pipe network: {exc}")
            return

        def current(pipes):
            found = []
            for pipe in pipes:
                try:
                    record = graph.records_by_key.get((pipe.layer.id(), pipe.fid))
                except RuntimeError:  # the layer was deleted
                    record = None
                if record is not None:
                    found.append(record)
            return found

        paths = [Path(label=p.label, pipes=pipes, group=p.group)
                 for p in self._paths if (pipes := current(p.pipes))]
        if not paths:
            bar.pushMessage(MESSAGE_TAG, "The plotted pipes are no longer in the input layers.",
                            level=Qgis.MessageLevel.Warning, duration=6)
            return

        row = self._path_list.currentRow()
        label = self._paths[row].label if 0 <= row < len(self._paths) else None
        self._graph = graph
        self._paths = paths
        self._upstream_pipes = current(self._upstream_pipes)
        self._pit_records = self._build_pit_records()
        self._ch_max = max(path_length(p.pipes) for p in paths)
        row = next((i for i, p in enumerate(paths) if p.label == label), 0)
        self._path_list.blockSignals(True)
        self._path_list.clear()
        for path in paths:
            self._path_list.addItem(f"{path.label} ({len(path.pipes)} pipes)")
        self._path_list.setCurrentRow(row)
        self._path_list.blockSignals(False)
        self._update_path_buttons()
        self._on_path_selected(row)  # same path name, so the chart keeps its zoom
        bar.pushMessage(MESSAGE_TAG, "Plot refreshed from the layers.",
                        level=Qgis.MessageLevel.Success, duration=3)

    def _on_run(self):
        pipe_layers = self._pipe_layers.layers()
        if not pipe_layers:
            QMessageBox.warning(self, MESSAGE_TAG, "Add at least one pipe layer first.")
            return

        selected_only = self._mode_combo.currentIndex() == 1
        selected_ids_by_layer = {layer: layer.selectedFeatureIds() for layer in pipe_layers}
        if not any(selected_ids_by_layer.values()):
            QMessageBox.warning(
                self,
                MESSAGE_TAG,
                "Select the pipes to plot on the map first, then "
                "click Run Plot." if selected_only else
                "Select the downstream pipe on the map first, then click Run Plot.",
            )
            return

        layer_specs = self._pipe_layer_specs()
        try:
            self._graph = build_pipe_graph(layer_specs)
        except Exception as exc:  # noqa: BLE001 - surface any build error to the user
            QMessageBox.critical(self, MESSAGE_TAG, f"Failed to build pipe network: {exc}")
            return

        seeds = []
        for layer, ids in selected_ids_by_layer.items():
            for fid in ids:
                record = self._graph.records_by_key.get((layer.id(), fid))
                if record is not None:
                    seeds.append(record)
        if not seeds:
            QMessageBox.warning(
                self, MESSAGE_TAG, "Selected feature(s) are not part of the mapped pipe network."
            )
            return

        split_groups = []
        if selected_only:
            # One connected line plots exactly as it always has. Anything else
            # (separate lines, branches) is split into one path per run.
            chain = order_selected_chain(seeds)
            self._separate_paths = chain is None
            if chain is not None:
                self._paths = [Path(label="Selected pipes", pipes=chain)]
                self._upstream_pipes = chain
                message = f"Plotting {len(chain)} selected pipe(s)."
            else:
                runs, groups, split_groups, capped = split_selected_paths(seeds)
                self._paths = [Path(label=f"Selected {i + 1}", pipes=run, group=group)
                               for i, (run, group) in enumerate(zip(runs, groups))]
                self._upstream_pipes = list(seeds)
                message = f"Plotted {len(seeds)} selected pipes as {len(runs)} separate paths."
                if capped:
                    message += f" Only the first {MAX_PATHS} are listed."
        else:
            # Enumerate plottable long-section paths from the first selected pipe.
            self._paths = enumerate_upstream_paths(self._graph, seeds[0])
            # Whole upstream network (used when the highlight toggle is off).
            collected = {}
            for seed in seeds:
                for pipe in collect_upstream_network(self._graph, seed):
                    collected[(pipe.layer.id(), pipe.fid)] = pipe
            self._upstream_pipes = list(collected.values())
            message = f"{len(self._paths)} upstream path(s) found from the selected pipe."
            self._separate_paths = False
        self._plotted_selected = selected_only

        # Pit records (every type) from every configured pit layer.
        self._pit_records = self._build_pit_records()

        # Right-align every path on a shared outlet chainage, so left -> right
        # always reads upstream -> downstream and the outlet stays put when
        # switching paths (matches the TUFLOW long-plot behaviour).
        self._ch_max = max((path_length(p.pipes) for p in self._paths), default=0.0)
        self._path_list.blockSignals(True)
        self._path_list.clear()
        for path in self._paths:
            self._path_list.addItem(f"{path.label} ({len(path.pipes)} pipes)")
        self._path_list.blockSignals(False)
        self._update_path_buttons()
        # A new run always starts fitted to the whole plot, not at the old zoom.
        self._plot_view.reset_view()
        if self._paths:
            self._path_list.setCurrentRow(0)
            self._tabs.setCurrentWidget(self._plot_tab)
        self._iface.messageBar().pushMessage(
            MESSAGE_TAG,
            message,
            level=Qgis.MessageLevel.Success,
            duration=6,
        )
        for ends in split_groups:
            ids = ", ".join(pipe.id_label for pipe in ends[:5]) + (" ..." if len(ends) > 5 else "")
            self._iface.messageBar().pushMessage(
                MESSAGE_TAG,
                f"Selected pipes that are connected end in more than one place downstream "
                f"({ids}). One of the pipes there may be digitised against the flow, so "
                "check its direction.",
                level=Qgis.MessageLevel.Warning,
                duration=10,
            )

    def _step_path(self, delta):
        """Select the previous (-1) or next (+1) path."""
        row = min(max(self._path_list.currentRow() + delta, 0), self._path_list.count() - 1)
        if row >= 0 and row != self._path_list.currentRow():
            self._path_list.setCurrentRow(row)

    def _update_path_buttons(self, *_args):
        row, count = self._path_list.currentRow(), self._path_list.count()
        self._prev_path_button.setEnabled(row > 0)
        self._next_path_button.setEnabled(0 <= row < count - 1)

    def _on_path_selected(self, row):
        if row < 0 or row >= len(self._paths):
            return
        # Plotting a traced path takes over the view from design mode.
        self._design_active = False
        path = self._paths[row]
        profile = self._build_profile(path)
        self._current_profile = profile
        self._plot_view.load_profile(
            profile,
            label_pipes=self._label_network_check.isChecked(),
            show_crosshair=self._crosshair_check.isChecked(),
            show_legend=self._legend_check.isChecked(),
        )
        self._apply_highlight()

    def _on_label_network_toggled(self, _checked):
        self._reload_plot()

    def _on_crosshair_toggled(self, _checked):
        self._reload_plot()

    def _on_legend_toggled(self, _checked):
        self._reload_plot()

    def _on_highlight_toggled(self, _checked):
        self._apply_highlight()

    def _apply_highlight(self):
        """Select only the current path when the toggle is on, else the whole
        traced upstream network."""
        row = self._path_list.currentRow()
        if self._highlight_check.isChecked() and 0 <= row < len(self._paths):
            self._select_pipes_on_map(self._paths[row].pipes)
        elif self._upstream_pipes:
            self._select_pipes_on_map(self._upstream_pipes)

    def _build_profile(self, path):
        # Paths that share a downstream end are right-aligned on it, so the
        # outlet keeps its chainage when switching paths. Separate selected
        # runs only share it within their own group, so each group's longest
        # path starts at 0.
        if self._separate_paths:
            longest = max(path_length(p.pipes) for p in self._paths if p.group == path.group)
            offset = max(longest - path_length(path.pipes), 0.0)
        else:
            offset = max(self._ch_max - path_length(path.pipes), 0.0)
        us_stations, ds_stations = build_chainage(path.pipes, start_station=offset)
        pipes, unresolved = resolve_continuous_inverts(path.pipes, us_stations, ds_stations)
        if unresolved:
            self._iface.messageBar().pushMessage(
                MESSAGE_TAG,
                f"Continuous (-99999) inverts could not be interpolated for "
                f"{', '.join(unresolved[:5])}{' ...' if len(unresolved) > 5 else ''} in "
                f"{path.label}: no real invert at one or both ends of the run on this path, "
                "so those pipes are not drawn.",
                level=Qgis.MessageLevel.Warning,
                duration=10,
            )
        dem_layer = self._dem_combo.currentLayer()
        ground_xy = []
        step = 1.0
        if dem_layer:
            # Sample at the DEM cell size (like TUFLOW's DrapeData) - finer than a
            # cell just stair-steps and looks jagged.
            step = max(dem_layer.rasterUnitsPerPixelX(), dem_layer.rasterUnitsPerPixelY())
            ground_xy = sample_ground_along_path(dem_layer, path.pipes, us_stations, step=step)
        pits = []
        if self._pit_records:
            pits, _pit_issues = match_pits_to_path(
                pipes, us_stations, ds_stations, self._pit_records, ground_xy
            )
        self._warn_if_ground_incomplete(
            dem_layer, path, ground_xy, us_stations[0], ds_stations[-1], step
        )
        return ProfileData(
            path_label=path.label,
            pipes=pipes,
            us_stations=us_stations,
            ds_stations=ds_stations,
            ground_xy=ground_xy,
            pits=pits,
        )

    def _warn_if_ground_incomplete(self, dem_layer, path, ground_xy, start, end, step):
        """Tell the user when the DEM doesn't cover the whole path."""
        if dem_layer is None or not path.pipes:
            return
        if not ground_xy:
            gaps = [(start, end)]
        else:
            gaps = find_ground_gaps(ground_xy, start, end, max(step * 5.0, 10.0))
        if not gaps:
            return
        missing = sum(b - a for a, b in gaps)
        spans = ", ".join(f"{a:.0f}-{b:.0f} m" for a, b in gaps[:3])
        self._iface.messageBar().pushMessage(
            MESSAGE_TAG,
            f"DEM '{dem_layer.name()}' has no ground data for {missing:.0f} m of "
            f"{path.label} (chainage {spans}). Check the DEM covers the whole path "
            "and is in the same CRS as the pipes.",
            level=Qgis.MessageLevel.Warning,
            duration=10,
        )

    # ---------------------------------------------------------- design mode
    def _design_rise(self):
        return self._dia_spin.value() / 1000.0

    def _reload_plot(self):
        """Redraw whichever mode is currently showing (design or traced path)."""
        if self._design_active:
            self._reload_design_plot()
            return
        row = self._path_list.currentRow()
        if 0 <= row < len(self._paths):
            self._on_path_selected(row)

    def _on_start_design_layer(self):
        existing = [
            layer.name() for layer in QgsProject.instance().mapLayers().values()
        ]
        name = design_core.LAYER_NAME
        suffix = 2
        while name in existing:
            name = f"{design_core.LAYER_NAME} {suffix}"
            suffix += 1
        layer = design_core.create_design_layer(
            QgsProject.instance().crs().authid(),
            self._design_rise(),
            self._slope_spin.value(),
            name=name,
        )
        QgsProject.instance().addMapLayer(layer)
        self._design_layer_combo.setLayer(layer)
        self._on_design_draw()

    def _on_design_layer_selected(self, layer):
        if layer is None:
            self._set_design_layer(None)
            return
        missing = design_core.missing_fields(layer)
        if missing:
            QMessageBox.warning(
                self, MESSAGE_TAG,
                f"'{layer.name()}' is missing the design field(s): "
                f"{', '.join(missing)}.\n\n"
                "Use 'Start pipe layer' to create a layer with the right schema.",
            )
            self._design_layer_combo.setLayer(None)
            return
        self._set_design_layer(layer)
        self._design_active = True
        self._reload_design_plot()

    def _set_design_layer(self, layer):
        if self._design_layer is not None:
            for signal, slot in self._design_signal_slots(self._design_layer):
                try:
                    signal.disconnect(slot)
                except (TypeError, RuntimeError):
                    continue
        self._design_layer = layer
        self._design_records = []
        self._design_stations = ([], [])
        self._design_ground = []
        if layer is None:
            self._design_active = False
            self._updating_table = True
            self._design_table.setRowCount(0)
            self._updating_table = False
            return
        # Any edit made in QGIS itself keeps the table and plot in step.
        for signal, slot in self._design_signal_slots(layer):
            signal.connect(slot)

    def _design_signal_slots(self, layer):
        return (
            (layer.featureAdded, self._schedule_design_refresh),
            (layer.featuresDeleted, self._schedule_design_refresh),
            (layer.geometryChanged, self._schedule_design_refresh),
            (layer.attributeValueChanged, self._schedule_design_refresh),
            (layer.editCommandEnded, self._schedule_design_refresh),
            (layer.afterCommitChanges, self._schedule_design_refresh),
            (layer.afterRollBack, self._schedule_design_refresh),
        )

    def _schedule_design_refresh(self, *_args):
        """Coalesce edit signals - one refresh per burst, not per feature."""
        if self._updating_design or not self._design_active:
            return
        self._design_refresh_timer.start()

    def _refresh_design_from_layer(self):
        if not self._design_layer_alive():
            return
        self._grade_new_segments()
        self._reload_design_plot()

    def _design_layer_alive(self):
        layer = self._design_layer
        if layer is None:
            return False
        try:
            return QgsProject.instance().mapLayer(layer.id()) is not None
        except RuntimeError:  # layer already deleted underneath us
            self._design_layer = None
            return False

    def _grade_new_segments(self):
        """Give freshly digitised pipes inverts without touching existing ones."""
        if not self._design_layer_alive() or self._dem_combo.currentLayer() is None:
            return
        records, us_stations, _ds, ground_xy = self._design_profile_parts()
        if not records:
            return
        self._updating_design = True
        try:
            design_core.recalculate_inverts(
                self._design_layer, records, us_stations, ground_xy,
                self._cover_spin.value(), self._slope_spin.value(), only_missing=True,
            )
        finally:
            self._updating_design = False

    def _on_design_draw(self):
        if not self._design_layer_alive():
            QMessageBox.information(
                self, MESSAGE_TAG,
                "Start a pipe layer (or pick one) before drawing.",
            )
            return
        if self._dem_combo.currentLayer() is None:
            QMessageBox.warning(
                self, MESSAGE_TAG,
                "Choose a Ground (DEM) raster on the Settings tab first - the "
                "design inverts are derived from it.",
            )
            return
        layer = self._design_layer
        design_core.configure_for_digitising(
            layer, self._design_rise(), self._slope_spin.value()
        )
        self._enable_snapping(layer)
        self._iface.setActiveLayer(layer)
        if not layer.isEditable():
            layer.startEditing()
        self._design_active = True
        self._iface.actionAddFeature().trigger()
        self._iface.messageBar().pushMessage(
            MESSAGE_TAG,
            "Draw one line per pipe. Snapping is on, so start each pipe on the "
            "end of the last one - every finished line is graded and plotted.",
            level=Qgis.MessageLevel.Info,
            duration=8,
        )

    def _enable_snapping(self, layer, tolerance_px=12.0):
        project = QgsProject.instance()
        config = project.snappingConfig()
        config.setEnabled(True)
        enum_attr = design_core.enum_attr
        mode = enum_attr(QgsSnappingConfig, "SnappingMode.AllLayers", "AllLayers") or enum_attr(
            Qgis, "SnappingMode.AllLayers"
        )
        if mode is not None:
            config.setMode(mode)
        snap_type = enum_attr(
            QgsSnappingConfig, "SnappingTypes.VertexFlag", "VertexFlag", "Vertex"
        ) or enum_attr(Qgis, "SnappingType.Vertex")
        if snap_type is not None:
            setter = getattr(config, "setTypeFlag", None) or getattr(config, "setType", None)
            if setter is not None:
                setter(snap_type)
        config.setTolerance(tolerance_px)
        units = enum_attr(QgsTolerance, "UnitType.Pixels", "Pixels")
        if units is not None:
            config.setUnits(units)
        project.setSnappingConfig(config)

    def _on_design_save_edits(self):
        if not self._design_layer_alive():
            return
        layer = self._design_layer
        if layer.isEditable():
            layer.commitChanges()
        self._reload_design_plot()

    def _on_design_row_selected(self):
        """Mirror the table selection onto the map."""
        if self._updating_table or not self._design_layer_alive():
            return
        rows = {item.row() for item in self._design_table.selectedItems()}
        fids = [
            self._design_records[row].fid
            for row in rows
            if 0 <= row < len(self._design_records)
        ]
        self._updating_design = True
        try:
            self._design_layer.selectByIds(fids)
        finally:
            self._updating_design = False

    def _on_design_delete_selected(self):
        if not self._design_layer_alive():
            return
        rows = sorted({item.row() for item in self._design_table.selectedItems()})
        fids = [
            self._design_records[row].fid
            for row in rows
            if 0 <= row < len(self._design_records)
        ]
        if not fids:
            QMessageBox.information(self, MESSAGE_TAG, "Select a row first.")
            return
        layer = self._design_layer
        was_editing = layer.isEditable()
        if not was_editing:
            layer.startEditing()
        layer.deleteFeatures(fids)
        if not was_editing:
            layer.commitChanges()
        self._reload_design_plot()

    def _design_profile_parts(self):
        """(records, us_stations, ds_stations, ground_xy) for the design layer."""
        layer = self._design_layer
        records = design_core.records_from_layer(layer)
        us_stations, ds_stations = build_chainage(records)
        ground_xy = []
        dem_layer = self._dem_combo.currentLayer()
        if dem_layer is not None and records:
            cell = max(dem_layer.rasterUnitsPerPixelX(), dem_layer.rasterUnitsPerPixelY())
            ground_xy = sample_ground_along_path(dem_layer, records, us_stations, step=cell)
        return records, us_stations, ds_stations, ground_xy

    def _reload_design_plot(self, switch_tab=False):
        if not self._design_layer_alive():
            return
        records, us_stations, ds_stations, ground_xy = self._design_profile_parts()
        self._updating_design = True
        try:
            design_core.write_derived(
                self._design_layer, records, us_stations, ds_stations, ground_xy
            )
        finally:
            self._updating_design = False
        self._design_records = records
        self._design_stations = (us_stations, ds_stations)
        self._design_ground = ground_xy
        self._design_active = True

        profile = ProfileData(
            path_label="Design alignment",
            pipes=records,
            us_stations=us_stations,
            ds_stations=ds_stations,
            ground_xy=ground_xy,
            pits=[],
        )
        self._current_profile = profile
        self._plot_view.load_profile(
            profile,
            label_pipes=self._label_network_check.isChecked(),
            show_crosshair=self._crosshair_check.isChecked(),
            show_legend=self._legend_check.isChecked(),
            design={"cover": self._cover_spin.value(), "rise": self._design_rise()},
        )
        self._refresh_design_table()
        if switch_tab:
            self._tabs.setCurrentWidget(self._plot_tab)

    def _on_design_options_changed(self, *_args):
        # The chart redraws the min-cover line itself, so no reload is needed.
        self._plot_view.design_set_options(self._cover_spin.value(), self._design_rise())

    def _on_design_recalculate(self, switch_tab=False):
        if not self._design_layer_alive():
            QMessageBox.information(
                self, MESSAGE_TAG, "Draw an alignment on the map first."
            )
            return
        if self._dem_combo.currentLayer() is None:
            QMessageBox.warning(
                self, MESSAGE_TAG,
                "Choose a Ground (DEM) raster on the Settings tab - inverts "
                "are derived from ground level.",
            )
            return
        records, us_stations, _ds_stations, ground_xy = self._design_profile_parts()
        if not records:
            return
        self._updating_design = True
        try:
            design_core.recalculate_inverts(
                self._design_layer, records, us_stations, ground_xy,
                self._cover_spin.value(), self._slope_spin.value(),
            )
        finally:
            self._updating_design = False
        self._reload_design_plot(switch_tab=switch_tab)

    def _refresh_design_table(self):
        if not self._design_layer_alive():
            self._design_table.setRowCount(0)
            return
        us_stations, ds_stations = self._design_stations
        rows = design_core.table_rows(
            self._design_layer, self._design_records, us_stations, ds_stations,
            self._design_ground,
        )
        self._updating_table = True
        self._design_table.setRowCount(len(rows))
        for r, row in enumerate(rows):
            for c, text in enumerate(row):
                item = QTableWidgetItem(text)
                if c not in design_core.EDITABLE_COLUMNS:
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    item.setBackground(QColor(245, 245, 245))
                self._design_table.setItem(r, c, item)
        self._updating_table = False

    def _on_design_table_edited(self, item):
        if self._updating_table or not self._design_layer_alive():
            return
        field = design_core.EDITABLE_COLUMNS.get(item.column())
        if field is None or item.row() >= len(self._design_records):
            return
        record = self._design_records[item.row()]
        text = item.text().strip()

        if field in design_core.TEXT_FIELDS:
            value = text
        else:
            try:
                value = float(text)
            except ValueError:
                self._refresh_design_table()
                return
            if field in design_core.INT_FIELDS:
                value = int(value)

        layer = self._design_layer
        index = layer.fields().indexOf(field)
        if index < 0:
            return
        self._updating_design = True
        try:
            design_core.apply_attribute_changes(layer, {record.fid: {index: value}})
        finally:
            self._updating_design = False
        self._reload_design_plot()

    def _on_design_export_csv(self):
        if not self._design_layer_alive() or not self._design_records:
            QMessageBox.information(self, MESSAGE_TAG, "Nothing designed yet.")
            return
        path, _filter = QFileDialog.getSaveFileName(
            self, "Export design", "pipe_design.csv", "CSV files (*.csv)"
        )
        if not path:
            return
        us_stations, ds_stations = self._design_stations
        try:
            with open(path, "w", newline="", encoding="utf-8") as handle:
                writer = csv.writer(handle)
                writer.writerow(design_core.COLUMN_HEADERS)
                writer.writerows(design_core.table_rows(
                    self._design_layer, self._design_records, us_stations,
                    ds_stations, self._design_ground,
                ))
        except OSError as exc:
            QMessageBox.critical(self, MESSAGE_TAG, f"Could not write the CSV: {exc}")
            return
        self._iface.messageBar().pushMessage(
            MESSAGE_TAG, f"Design exported to {path}",
            level=Qgis.MessageLevel.Success, duration=6,
        )

    # ---------------------------------------------------------- map linking
    def _on_export_profile(self):
        """Export whatever is currently plotted - traced path or design."""
        profile = self._current_profile
        if profile is None or not profile.pipes:
            QMessageBox.information(
                self, MESSAGE_TAG, "Plot a profile first, then export it."
            )
            return
        safe_label = "".join(
            char if char.isalnum() or char in "-_" else "_"
            for char in profile.path_label
        ) or "profile"
        path, _filter = QFileDialog.getSaveFileName(
            self, "Export profile", f"{safe_label}.csv", "CSV files (*.csv)"
        )
        if not path:
            return
        try:
            profile_path, pipes_path = profile_export.export_profile(profile, path)
        except OSError as exc:
            QMessageBox.critical(self, MESSAGE_TAG, f"Could not write the CSV: {exc}")
            return
        self._iface.messageBar().pushMessage(
            MESSAGE_TAG,
            f"Exported {os.path.basename(profile_path)} and "
            f"{os.path.basename(pipes_path)}.",
            level=Qgis.MessageLevel.Success,
            duration=8,
        )

    def _select_pipes_on_map(self, pipes):
        # Clear every configured pipe layer first - the new selection might
        # not touch all of them (e.g. switching to a path that only uses one
        # of several layers).
        for layer in self._pipe_layers.layers():
            layer.removeSelection()
        by_layer = {}
        for pipe in pipes:
            by_layer.setdefault(pipe.layer, []).append(pipe.fid)
        for layer, fids in by_layer.items():
            layer.selectByIds(fids)


    def _on_plot_pipe_clicked(self, index):
        pipe = self._pipe_at(index)
        if pipe is not None:
            self._pinned = True  # stays highlighted until cleared from the plot
            self._highlight_pipe(pipe, zoom=True)

    def _on_plot_pipe_hovered(self, index):
        if self._pinned:
            return  # the pinned feature keeps the map highlight
        pipe = self._pipe_at(index)
        if pipe is not None:
            self._highlight_pipe(pipe, zoom=False)

    def _on_plot_pipe_unhovered(self):
        if self._chainage_marker is not None:
            self._chainage_marker.hide()
        if not self._pinned:
            self._hide_highlight()

    def _on_plot_pin_cleared(self):
        """"Clear highlight" in the plot: drop the pinned map highlight."""
        self._pinned = False
        self._hide_highlight()
        self._canvas.refresh()

    def _hide_highlight(self):
        if self._highlight is not None:
            self._highlight.hide()
            self._highlight = None
        self._highlight_key = None

    def _on_plot_ground_hovered(self, chainage):
        point = self._point_at_chainage(chainage)
        if point is None:
            return
        if self._chainage_marker is None:
            self._chainage_marker = QgsVertexMarker(self._canvas)
            self._chainage_marker.setIconType(QgsVertexMarker.IconType.ICON_CIRCLE)
            self._chainage_marker.setIconSize(10)
            self._chainage_marker.setPenWidth(2)
            self._chainage_marker.setColor(QColor(255, 0, 0))
            self._chainage_marker.setFillColor(QColor(255, 0, 0))
        self._chainage_marker.setCenter(point)
        self._chainage_marker.show()
        self._canvas.refresh()

    def _point_at_chainage(self, chainage):
        """Map a hovered Ground-line chainage back to a point on the pipe line."""
        profile = self._current_profile
        if profile is None:
            return None
        for pipe, us, ds in zip(profile.pipes, profile.us_stations, profile.ds_stations):
            if us <= chainage <= ds:
                span = ds - us
                fraction = (chainage - us) / span if span > 0 else 0.0
                return point_at_distance(pipe.vertices, fraction * pipe.length)
        return None

    def _pipe_at(self, index):
        if self._design_active:
            pipes = self._design_records
        else:
            row = self._path_list.currentRow()
            if row < 0 or row >= len(self._paths):
                return None
            pipes = self._paths[row].pipes
        if index < 0 or index >= len(pipes):
            return None
        return pipes[index]

    def _highlight_pipe(self, pipe, zoom=False):
        layer = pipe.layer
        # Hover fires repeatedly - skip re-highlighting the same feature.
        # fid alone isn't globally unique across layers, so key on both.
        key = (layer.id(), pipe.fid)
        if key == self._highlight_key and not zoom:
            return
        feature = layer.getFeature(pipe.fid)
        if not feature.isValid():
            return
        geometry = feature.geometry()
        self._show_highlight(layer, geometry, key)

        if zoom:
            extent = geometry.boundingBox()
            extent.scale(1.8)
            self._canvas.setExtent(extent)
        self._canvas.refresh()

    def _on_plot_pit_clicked(self, index):
        pit = self._pit_at(index)
        if pit is not None:
            self._pinned = True
            self._highlight_pit(pit, zoom=True)

    def _on_plot_pit_hovered(self, index):
        if self._pinned:
            return
        pit = self._pit_at(index)
        if pit is not None:
            self._highlight_pit(pit, zoom=False)

    def _pit_at(self, index):
        profile = self._current_profile
        if profile is None or not 0 <= index < len(profile.pits):
            return None
        return profile.pits[index]

    def _highlight_pit(self, pit, zoom=False):
        layer = pit.layer
        if layer is None or pit.fid is None:
            return
        key = (layer.id(), pit.fid)
        if key == self._highlight_key and not zoom:
            return
        feature = layer.getFeature(pit.fid)
        if not feature.isValid():
            return
        self._show_highlight(layer, feature.geometry(), key)

        if zoom:
            # A point has no extent to zoom to, so centre on it at a fixed
            # scale (never zooming out if the map is already closer).
            self._canvas.setCenter(self._canvas.mapSettings().layerToMapCoordinates(layer, pit.point))
            if self._canvas.scale() > PIT_ZOOM_SCALE:
                self._canvas.zoomScale(PIT_ZOOM_SCALE)
        self._canvas.refresh()

    def _show_highlight(self, layer, geometry, key):
        if self._highlight is not None:
            self._highlight.hide()
        highlight = QgsHighlight(self._canvas, geometry, layer)
        highlight.setColor(QColor(255, 0, 0))
        highlight.setWidth(4)
        highlight.setFillColor(QColor(255, 0, 0, 80))
        highlight.show()
        self._highlight = highlight
        self._highlight_key = key

    # ------------------------------------------------------------- 3D view
    def _on_open_3d(self):
        """Open the plotted network in 3D, in the web browser.

        Shows what the plot traced (the whole upstream network, or the selected
        chain), or the design alignment in design mode. The scene is built in a
        background task so QGIS stays responsive, then served to the browser
        from a local server. Rendering happens in the browser, outside QGIS.
        """
        bar = self._iface.messageBar()
        if self._scene_task is not None:
            bar.pushMessage(MESSAGE_TAG, "The 3D view is still being built.",
                            level=Qgis.MessageLevel.Info, duration=4)
            return
        if self._design_active:
            pipes, graph, pit_records = list(self._design_records), None, []
            title = "Design alignment"
        else:
            pipes, graph, pit_records = list(self._upstream_pipes), self._graph, list(self._pit_records)
            if self._paths and self._plotted_selected:
                title = "Selected pipes"
            elif self._paths:
                title = f"Upstream of {self._paths[0].pipes[-1].id_label}"
            else:
                title = "Network"
        if not pipes:
            QMessageBox.information(
                self, MESSAGE_TAG,
                "Run a plot first. The 3D view shows the network the plot traced "
                "(or the design alignment in design mode).",
            )
            return

        # The map laid on the 3D ground is drawn in the pipes' own CRS, which is
        # the one the scene (and the DEM read) uses.
        try:
            crs = pipes[0].layer.crs()
        except RuntimeError:  # its layer has been removed since the plot
            crs = QgsProject.instance().crs()

        dem = None
        dem_layer = self._dem_combo.currentLayer()
        if dem_layer is not None:
            extent = dem_layer.extent()
            dem = scene3d.DemSource(
                # A provider is not thread-safe: the task gets its own clone.
                provider=dem_layer.dataProvider().clone(),
                extent=(extent.xMinimum(), extent.yMinimum(), extent.xMaximum(), extent.yMaximum()),
                cell=max(dem_layer.rasterUnitsPerPixelX(), dem_layer.rasterUnitsPerPixelY()),
                make_rect=QgsRectangle,
            )

        self._scene_generation += 1
        generation = self._scene_generation
        task = QgsTask.fromFunction(
            "Building 3D network view",
            self._build_scene_task,
            pipes, graph, pit_records, dem, title,
            on_finished=lambda exception, scene=None: self._on_scene_built(generation, exception, scene, crs),
        )
        self._scene_task = task
        QgsApplication.taskManager().addTask(task)
        bar.pushMessage(
            MESSAGE_TAG,
            f"Building the 3D view of {len(pipes)} pipe(s). It opens in your web browser when ready.",
            level=Qgis.MessageLevel.Info, duration=4,
        )

    @staticmethod
    def _build_scene_task(task, pipes, graph, pit_records, dem, title):
        return scene3d.build_scene(
            pipes, graph, pit_records, dem=dem, title=title,
            progress=task.setProgress, is_canceled=task.isCanceled,
        )

    def _on_scene_built(self, generation, exception, scene, crs):
        if generation != self._scene_generation:
            return  # the panel was closed (or a newer build started) meanwhile
        self._scene_task = None
        bar = self._iface.messageBar()
        if exception is not None:
            bar.pushMessage(MESSAGE_TAG, f"Could not build the 3D view: {exception}",
                            level=Qgis.MessageLevel.Critical, duration=10)
            return
        if scene is None:
            return  # cancelled
        if not scene.payload:
            bar.pushMessage(MESSAGE_TAG, "None of the plotted pipes has invert levels, so "
                            "there is nothing to show in 3D.",
                            level=Qgis.MessageLevel.Warning, duration=8)
            return

        if self._viewer_server is None:
            self._viewer_server = ViewerServer(VIEWER_DIR, self)
            self._viewer_server.set_pick_handler(self._on_viewer_pick)
            self._viewer_server.set_map_handler(self._on_viewer_map)
        if not self._viewer_server.start():
            QMessageBox.critical(self, MESSAGE_TAG, "Could not start the local server for the "
                                 f"3D view: {self._viewer_server.error_text()}")
            return
        self._scene_id += 1
        scene.payload["sceneId"] = self._scene_id
        self._scene = scene
        self._scene_crs = crs
        self._map_image = None
        self._map_error = None
        self._map_redraw = False  # a redraw asked for by the previous view
        self._viewer_server.set_scene(scene.payload, scene.ground)
        scene.payload = None  # the server keeps the encoded copy; picks only need pipes/pits
        QDesktopServices.openUrl(QUrl(self._viewer_server.url()))

        bar.pushMessage(
            MESSAGE_TAG,
            f"3D view opened in your web browser ({len(scene.pipes)} pipes, {len(scene.pits)} pits). "
            "Click a pipe or pit there to find it on this map.",
            level=Qgis.MessageLevel.Success, duration=8,
        )
        if scene.skipped:
            ids = ", ".join(scene.skipped[:5]) + (" ..." if len(scene.skipped) > 5 else "")
            bar.pushMessage(
                MESSAGE_TAG,
                f"{len(scene.skipped)} pipe(s) have no usable invert and are not drawn in 3D: {ids}",
                level=Qgis.MessageLevel.Warning, duration=10,
            )

    def _on_viewer_pick(self, query):
        """A pipe or pit was clicked in the browser: highlight and zoom to it
        here, and send its details back for the viewer's info panel."""
        scene = self._scene
        try:
            scene_id = int(query.get("scene", -1))
            index = int(query.get("i", -1))
        except ValueError:
            return {"ok": False, "message": "Bad request."}
        if scene is None or scene_id != self._scene_id:
            return {"ok": False, "message": "This 3D view is out of date. Reload the page to "
                                            "see the latest one from QGIS."}

        kind = query.get("kind")
        if kind == "pipe" and 0 <= index < len(scene.pipes):
            feature = scene.pipes[index]
            title, rows = pipe_tooltip(feature)
            show = self._highlight_pipe
        elif kind == "pit" and 0 <= index < len(scene.pits):
            feature = scene.pits[index]
            title, rows = pit_tooltip(feature)
            show = self._highlight_pit
        else:
            return {"ok": False, "message": "Nothing to show."}

        rows = [[label, value] for label, value in rows]
        try:
            rows.append(["Layer", feature.layer.name()])
            show(feature, zoom=True)
        except RuntimeError:  # the layer has been removed from the project
            return {"ok": False, "title": title, "rows": rows,
                    "message": "Its layer is no longer in the QGIS project."}
        return {"ok": True, "title": title, "rows": rows}

    def _on_viewer_map(self, query):
        """The viewer wants the QGIS map to lay on its ground.

        ``draw=1`` (sent when Map is ticked) starts drawing it afresh, so it
        matches the QGIS map as it is now. Until the image is ready the reply
        is 202 and the viewer asks again; then it is the image, as a JPEG.
        """
        scene = self._scene
        if scene is None or query.get("scene") != str(self._scene_id):
            return self._map_reply(409, "This 3D view is out of date. Reload the page to see "
                                        "the latest one from QGIS.")
        if scene.map_extent is None:
            return self._map_reply(404, "There is no ground to lay the map on. Pick a "
                                        "Ground (DEM) layer and open the 3D view again.")
        if query.get("draw"):
            self._map_image = None
            self._map_error = None
            if self._map_job is None:
                self._draw_map()
            else:
                self._map_redraw = True  # the running one may predate a change in QGIS
        if self._map_job is not None:
            return 202, b"{}", "application/json"
        if self._map_image is not None and self._map_image[0] == self._scene_id:
            return 200, self._map_image[1], "image/jpeg"
        return self._map_reply(404, self._map_error or "The map has not been drawn. Tick Map again.")

    @staticmethod
    def _map_reply(status, message):
        return status, json.dumps({"message": message}).encode("utf-8"), "application/json"

    def _map_layers(self):
        """The layers shown on the QGIS map, top first, less the pipe, pit,
        design and Ground layers: the 3D view draws all of those itself."""
        skip = {layer.id() for layer in self._pipe_layers.layers() + self._pit_layers.layers()}
        dem_layer = self._dem_combo.currentLayer()
        if dem_layer is not None:
            skip.add(dem_layer.id())
        if self._design_layer_alive():
            skip.add(self._design_layer.id())
        return [layer for layer in self._canvas.layers() if layer.id() not in skip]

    def _draw_map(self):
        """Draw the QGIS map over the 3D ground's extent, in the background.

        It looks as the map canvas would zoomed to the network (same layers,
        styles and background, labels and lines the same size relative to the
        map) but sharper: up to 4096 pixels across, north up, in the pipes'
        CRS. QGIS draws it on its own threads; ``_on_map_drawn`` picks it up.
        """
        scene = self._scene
        if scene is None or scene.map_extent is None:
            return
        layers = self._map_layers()
        if not layers:
            self._map_error = ("No layers are shown on the QGIS map apart from the pipe, pit and "
                               "Ground layers. Turn on a street map or aerial layer, then tick Map again.")
            return
        settings = QgsMapSettings(self._canvas.mapSettings())
        settings.setLayers(layers)
        settings.setDestinationCrs(self._scene_crs)
        settings.setRotation(0)
        # The image has several times the canvas's pixels, so it gets several
        # times its DPI, or labels would shrink to specks in the 3D view.
        canvas_pixels = max(self._canvas.width(), self._canvas.height(), 1)
        sharper = max(1.0, max(scene.map_size) / canvas_pixels)
        settings.setDevicePixelRatio(1)
        settings.setOutputDpi(settings.outputDpi() * sharper)
        settings.setOutputSize(QSize(*scene.map_size))
        settings.setExtent(QgsRectangle(*scene.map_extent))
        background = settings.backgroundColor()
        background.setAlpha(255)  # a JPEG has no see-through
        settings.setBackgroundColor(background)

        job = QgsMapRendererParallelJob(settings)
        scene_id = self._scene_id
        job.finished.connect(lambda: self._on_map_drawn(job, scene_id))
        self._map_job = job
        job.start()

    def _on_map_drawn(self, job, scene_id):
        if job is not self._map_job:
            return
        self._map_job = None
        if self._map_redraw:
            self._map_redraw = False
            self._draw_map()
            return
        data = QByteArray()
        buffer = QBuffer(data)
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        job.renderedImage().save(buffer, "JPG", MAP_JPEG_QUALITY)
        buffer.close()
        self._map_image = (scene_id, data.data())

    # ------------------------------------------------------------- cleanup
    def closeEvent(self, event):
        if self._highlight is not None:
            self._highlight.hide()
        if self._chainage_marker is not None:
            self._chainage_marker.hide()
        if self._scene_task is not None:
            self._scene_generation += 1  # ignore its result
            try:
                self._scene_task.cancel()
            except RuntimeError:  # already finished and deleted by the task manager
                pass
            self._scene_task = None
        if self._map_job is not None:
            self._map_redraw = False
            self._map_job.cancel()  # waits for its drawing threads to stop
            self._map_job = None
        if self._viewer_server is not None:
            self._viewer_server.stop()
        super().closeEvent(event)
