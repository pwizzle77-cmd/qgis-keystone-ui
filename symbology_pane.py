"""Symbology pane, like ArcGIS Pro's.

One dock for the active vector layer:

* **Primary symbology** — Single Symbol, Unique Values, Graduated Colors,
  Graduated Symbols.
* The field, color scheme, method and class count sit in the pane. The map
  updates as they change. A class swatch sets that class's color.
* **Format symbol** opens QGIS's symbol editor for outlines, markers and
  anything the simple controls do not cover. **More options** opens the
  QGIS layer styling panel (rule-based, rasters, manual breaks).

Opening the pane does not replace a renderer it does not edit.
"""

from qgis.core import (
    NULL, Qgis, QgsCategorizedSymbolRenderer, QgsClassificationEqualInterval,
    QgsClassificationJenks, QgsClassificationPrettyBreaks,
    QgsClassificationQuantile, QgsClassificationStandardDeviation,
    QgsFeatureRequest, QgsGraduatedSymbolRenderer, QgsMapLayer,
    QgsProject, QgsRendererCategory, QgsSingleSymbolRenderer, QgsStyle,
    QgsMessageLog, QgsSymbolLayerUtils, QgsVectorLayer,
)
from qgis.PyQt import sip
from qgis.PyQt.QtCore import QSize, Qt, QTimer
from qgis.PyQt.QtGui import QAction, QColor, QIcon, QPainter, QPen, QPixmap
from qgis.PyQt.QtWidgets import (
    QColorDialog, QComboBox, QDockWidget, QDoubleSpinBox, QHBoxLayout,
    QLabel, QLineEdit, QPushButton, QSpinBox, QStackedWidget, QTableWidget,
    QTableWidgetItem, QToolButton, QVBoxLayout, QWidget,
)

from .symbology import pro_symbol
from .util import pro_icon, tr

OBJECT_NAME = "WorkspaceSymbology"
# shortcut: unique values stop at 1024, upgrade if a field with more classes should still classify
MAX_VALUES = 1024
# shortcut: counts read every feature, skipped above 50,000, upgrade if those layers need counts
COUNT_LIMIT = 50000
ROLE = Qt.ItemDataRole.UserRole
_RAMP_ICONS = {}

METHODS = (
    ("Jenks", tr("Natural Breaks (Jenks)"), QgsClassificationJenks),
    ("Quantile", tr("Quantile"), QgsClassificationQuantile),
    ("EqualInterval", tr("Equal Interval"), QgsClassificationEqualInterval),
    ("StdDev", tr("Standard Deviation"), QgsClassificationStandardDeviation),
    ("Pretty", tr("Pretty Breaks"), QgsClassificationPrettyBreaks),
)
_METHOD_BY_ID = {key: cls for key, _label, cls in METHODS}


def kind_of(renderer):
    """``single``, ``unique``, ``graduated``, ``size``, or ``other``."""
    if isinstance(renderer, QgsSingleSymbolRenderer):
        return "single"
    if isinstance(renderer, QgsCategorizedSymbolRenderer):
        return "unique"
    if isinstance(renderer, QgsGraduatedSymbolRenderer):
        if renderer.graduatedMethod() == QgsGraduatedSymbolRenderer.GraduatedMethod.Size:
            return "size"
        return "graduated"
    return "other"


def _is_null(value):
    if value is None or value == NULL:
        return True
    try:
        return bool(value.isNull())
    except AttributeError:
        return False


def list_fields(layer, numeric=False):
    """Field names worth classifying. ``numeric`` keeps number fields."""
    names = []
    for field in layer.fields():
        if "binary" in field.typeName().lower() or "bytea" in field.typeName().lower():
            continue
        if numeric and not field.isNumeric():
            continue
        names.append(field.name())
    return names


def template_symbol(layer):
    """A symbol to build the next renderer from.

    A classified layer contributes its first color onto a new default.
    The color is read in this call: the category owns the symbol, and the
    symbol is gone once that category is discarded.
    """
    renderer = layer.renderer() if layer is not None else None
    if isinstance(renderer, QgsSingleSymbolRenderer) and renderer.symbol() is not None:
        return renderer.symbol().clone()
    color = None
    if isinstance(renderer, QgsCategorizedSymbolRenderer) and renderer.categories():
        color = renderer.categories()[0].symbol().color()
    elif isinstance(renderer, QgsGraduatedSymbolRenderer) and renderer.ranges():
        color = renderer.ranges()[0].symbol().color()
    symbol = pro_symbol(layer)
    if color is not None:
        return recolor(symbol, color=color)
    return symbol


def recolor(symbol, color=None, outline=None, size=None):
    """Copy ``symbol`` with a new fill, outline, or size on its first layer.

    Extra symbol layers and their other properties stay.
    """
    clone = symbol.clone()
    layer = clone.symbolLayer(0) if clone.symbolLayerCount() else None
    if color is not None:
        clone.setColor(color)
        if layer is not None and hasattr(layer, "setFillColor"):
            layer.setFillColor(color)
    if outline is not None and layer is not None and hasattr(layer, "setStrokeColor"):
        layer.setStrokeColor(outline)
    if size is not None and layer is not None:
        if hasattr(layer, "setSize"):
            layer.setSize(size)
        elif clone.type() == Qgis.SymbolType.Fill and hasattr(layer, "setStrokeWidth"):
            layer.setStrokeWidth(size)
        elif hasattr(layer, "setWidth"):
            layer.setWidth(size)
    return clone


def paint_class(renderer, index, color):
    """A copy of ``renderer`` with class ``index`` in ``color``.

    The class list has to stay alive while its symbol is copied. Dropping
    the list and then cloning the symbol crashes this QGIS.
    """
    if renderer is None or color is None:
        return renderer
    clone = renderer.clone()
    kind = kind_of(clone)
    if kind == "unique":
        classes = clone.categories()
        write = clone.updateCategorySymbol
    elif kind in ("graduated", "size"):
        classes = clone.ranges()
        write = clone.updateRangeSymbol
    else:
        return clone
    if index < 0 or index >= len(classes):
        return clone
    symbol = classes[index].symbol()
    if symbol is None:
        return clone
    write(index, recolor(symbol, color=color))
    return clone


def paint_size_color(renderer, color):
    """A copy of a graduated renderer. Every class takes ``color``; sizes stay.

    The source symbol is left as it is. Replacing it frees symbol layers the
    classes still use, and closing the project then crashes.
    shortcut: the next Classify rebuilds from the old source color, upgrade
    if that color should follow this button.
    """
    if not isinstance(renderer, QgsGraduatedSymbolRenderer) or color is None:
        return renderer
    clone = renderer.clone()
    classes = clone.ranges()
    for index, class_range in enumerate(classes):
        symbol = class_range.symbol()
        if symbol is not None:
            clone.updateRangeSymbol(index, recolor(symbol, color=color))
    return clone


def symbol_parts(symbol):
    """``(color, outline or None, size, size is outline width)``."""
    layer = symbol.symbolLayer(0) if symbol.symbolLayerCount() else None
    color = symbol.color()
    outline = layer.strokeColor() if layer is not None and hasattr(layer, "strokeColor") else None
    if symbol.type() == Qgis.SymbolType.Line:
        outline = None
    if layer is not None and hasattr(layer, "size"):
        return color, outline, layer.size(), False
    if symbol.type() == Qgis.SymbolType.Fill and layer is not None and hasattr(layer, "strokeWidth"):
        return color, outline, layer.strokeWidth(), True
    if layer is not None and hasattr(layer, "width"):
        return color, outline, layer.width(), False
    return color, outline, 1.0, False


def ramp_choices():
    """``(name, ramp)`` of the ArcSkin ramps, or the first style ramps."""
    style = QgsStyle.defaultStyle()
    names = [name for name in style.colorRampNames() if name.startswith("ArcSkin")]
    if not names:
        names = list(style.colorRampNames())[:24]
    found = []
    for name in names:
        ramp = style.colorRamp(name)
        if ramp is not None:
            found.append((name, ramp))
    return found


def ramp_icon(name, ramp):
    icon = _RAMP_ICONS.get(name)
    if icon is None:
        icon = QgsSymbolLayerUtils.colorRampPreviewIcon(ramp.clone(), QSize(96, 14))
        _RAMP_ICONS[name] = icon
    return icon


def symbol_icon(symbol):
    """A small swatch. QGIS's own preview crashes on graduated symbols."""
    if symbol is None:
        return QIcon()
    pixmap = QPixmap(36, 22)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    color = symbol.color()
    layer = symbol.symbolLayer(0) if symbol.symbolLayerCount() else None
    outline = layer.strokeColor() if layer is not None and hasattr(layer, "strokeColor") else QColor("#666666")
    if symbol.type() == Qgis.SymbolType.Line:
        painter.setPen(QPen(color, 3))
        painter.drawLine(4, 11, 32, 11)
    elif symbol.type() == Qgis.SymbolType.Marker:
        painter.setPen(QPen(outline))
        painter.setBrush(color)
        painter.drawEllipse(9, 2, 18, 18)
    else:
        painter.setPen(QPen(outline))
        painter.setBrush(color)
        painter.drawRect(4, 3, 28, 16)
    painter.end()
    return QIcon(pixmap)


def _paint(renderer, ramp):
    if ramp is None:
        return
    renderer.setSourceColorRamp(ramp.clone())
    renderer.updateColorRamp(ramp.clone())


def unique_renderer(layer, field, ramp, symbol, max_values=MAX_VALUES):
    """Categorized renderer for ``field``. Returns ``(renderer, truncated)``."""
    index = layer.fields().indexFromName(field)
    raw = list(layer.uniqueValues(index, max_values + 1))
    truncated = len(raw) > max_values
    has_null = any(_is_null(value) for value in raw)
    values = [value for value in raw if not _is_null(value)][:max_values]
    categories = QgsCategorizedSymbolRenderer.createCategories(
        values, symbol.clone(), layer, field)
    renderer = QgsCategorizedSymbolRenderer(field, categories)
    _paint(renderer, ramp)
    if not has_null:
        for row in range(len(renderer.categories()) - 1, -1, -1):
            if _is_null(renderer.categories()[row].value()):
                renderer.deleteCategory(row)
    else:
        for row, category in enumerate(renderer.categories()):
            if _is_null(category.value()) and not category.label():
                renderer.updateCategoryLabel(row, tr("<Null>"))
    return renderer, truncated


def value_counts(layer, field):
    """Value to feature count, or None when the layer is too large."""
    if layer.featureCount() > COUNT_LIMIT:
        return None
    index = layer.fields().indexFromName(field)
    request = QgsFeatureRequest().setFlags(QgsFeatureRequest.Flag.NoGeometry)
    request.setSubsetOfAttributes([index])
    counts = {}
    for feature in layer.getFeatures(request):
        value = feature[field]
        counts[value] = counts.get(value, 0) + 1
    return counts


def counts_note():
    """Why the count column is a dash, or an empty string when counts exist."""
    return tr("Counts are skipped on layers over {0} features.").format(COUNT_LIMIT)


def count_text(counts, value):
    if counts is None:
        return "—"
    if value in counts:
        return str(counts[value])
    if _is_null(value):
        for key, count in counts.items():
            if _is_null(key):
                return str(count)
        return "0"
    text = str(value)
    for key, count in counts.items():
        if str(key) == text:
            return str(count)
    return "0"


def graduated_renderer(layer, field, classes, method_id, ramp, symbol,
                       size=False, min_size=4.0, max_size=18.0):
    """Graduated color or size renderer. None when no classes can be built."""
    order = [method_id]
    if method_id != "EqualInterval":
        order.append("EqualInterval")
    built = None
    for key in order:
        cls = _METHOD_BY_ID.get(key, QgsClassificationEqualInterval)
        renderer = QgsGraduatedSymbolRenderer()
        renderer.setClassAttribute(field)
        renderer.setSourceSymbol(symbol.clone())
        if ramp is not None:
            renderer.setSourceColorRamp(ramp.clone())
        renderer.setClassificationMethod(cls())
        if size:
            renderer.setGraduatedMethod(
                QgsGraduatedSymbolRenderer.GraduatedMethod.Size)
        else:
            renderer.setGraduatedMethod(
                QgsGraduatedSymbolRenderer.GraduatedMethod.Color)
        renderer.updateClasses(layer, int(classes))
        if ramp is not None and not size:
            renderer.updateColorRamp(ramp.clone())
        if size and renderer.ranges():
            lo, hi = (min_size, max_size) if min_size <= max_size else (max_size, min_size)
            renderer.setSymbolSizes(lo, hi)
        if renderer.ranges():
            return renderer
        built = renderer
    return built if built is not None and built.ranges() else None


def single_renderer(symbol):
    return QgsSingleSymbolRenderer(symbol.clone())


def parse_class_value(layer, field, text):
    """A typed class value, or NULL for a blank or ``<Null>``."""
    text = (text or "").strip()
    if text.lower() in ("", "<null>", "null"):
        return NULL
    field_obj = layer.fields().field(layer.fields().indexFromName(field))
    if field_obj is not None and field_obj.isNumeric():
        try:
            number = float(text)
        except ValueError:
            return text
        if "int" in field_obj.typeName().lower():
            return int(number)
        return number
    return text


class SymbologyPane(QDockWidget):
    """The Symbology dock widget."""

    def __init__(self, iface):
        super().__init__(tr("Symbology"), iface.mainWindow())
        self.setObjectName(OBJECT_NAME)
        self.iface = iface
        self._layer_id = ""
        self._watched = None
        self._menu_view = None
        self._follow = False
        self._loading = False
        self._writing = False
        self._dirty = False
        self._undo = []
        self._redo = []

        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(4)
        self.layer_name = QLabel()
        self.layer_name.setWordWrap(True)
        layout.addWidget(self.layer_name)
        layout.addWidget(QLabel(tr("Primary symbology")))
        self.primary = QComboBox()
        self.primary.addItem(tr("Single Symbol"), "single")
        self.primary.addItem(tr("Unique Values"), "unique")
        self.primary.addItem(tr("Graduated Colors"), "graduated")
        self.primary.addItem(tr("Graduated Symbols"), "size")
        self.primary.currentIndexChanged.connect(self._primary_changed)
        layout.addWidget(self.primary)

        self.stack = QStackedWidget()
        self.single_page = self._build_single()
        self.class_page = self._build_classes()
        self.note_page = QLabel()
        self.note_page.setWordWrap(True)
        self.note_page.setMargin(8)
        self.stack.addWidget(self.single_page)
        self.stack.addWidget(self.class_page)
        self.stack.addWidget(self.note_page)
        layout.addWidget(self.stack, 1)

        row = QHBoxLayout()
        self.undo_button = QToolButton()
        self.undo_button.setIcon(pro_icon("undo"))
        self.undo_button.setToolTip(tr("Undo the last symbology change"))
        self.undo_button.clicked.connect(self._undo_once)
        self.redo_button = QToolButton()
        self.redo_button.setIcon(pro_icon("redo"))
        self.redo_button.setToolTip(tr("Redo"))
        self.redo_button.clicked.connect(self._redo_once)
        self.more_button = QPushButton(tr("More options"))
        self.more_button.setToolTip(tr(
            "Open QGIS layer styling for rule-based symbols, rasters, "
            "and manual class breaks."))
        self.more_button.clicked.connect(self._open_qgis)
        row.addWidget(self.undo_button)
        row.addWidget(self.redo_button)
        row.addStretch(1)
        row.addWidget(self.more_button)
        layout.addLayout(row)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)
        self.setWidget(body)

        self.class_timer = QTimer(self, singleShot=True, interval=200)
        self.class_timer.timeout.connect(self._classify_graduated)
        self.visibilityChanged.connect(self._visibility)
        self._watch_iface()
        project = QgsProject.instance()
        project.layerWillBeRemoved.connect(self._layer_removed)

    def _build_single(self):
        page = QWidget()
        box = QVBoxLayout(page)
        self.swatch = QToolButton()
        self.swatch.setIconSize(QSize(72, 44))
        self.swatch.setToolTip(tr("Format symbol"))
        self.swatch.clicked.connect(self._format_symbol)
        box.addWidget(self.swatch, 0, Qt.AlignmentFlag.AlignLeft)
        colors = QHBoxLayout()
        colors.addWidget(QLabel(tr("Color")))
        self.color_button = QPushButton()
        self.color_button.setFixedSize(36, 22)
        self.color_button.clicked.connect(lambda: self._pick_part("color"))
        colors.addWidget(self.color_button)
        self.outline_label = QLabel(tr("Outline"))
        colors.addWidget(self.outline_label)
        self.outline_button = QPushButton()
        self.outline_button.setFixedSize(36, 22)
        self.outline_button.clicked.connect(lambda: self._pick_part("outline"))
        colors.addWidget(self.outline_button)
        colors.addStretch(1)
        box.addLayout(colors)
        size_row = QHBoxLayout()
        self.size_label = QLabel(tr("Size"))
        size_row.addWidget(self.size_label)
        self.size_spin = QDoubleSpinBox()
        self.size_spin.setRange(0, 80)
        self.size_spin.setDecimals(2)
        self.size_spin.setSingleStep(0.5)
        self.size_spin.valueChanged.connect(self._size_changed)
        size_row.addWidget(self.size_spin)
        size_row.addStretch(1)
        box.addLayout(size_row)
        format_button = QPushButton(tr("Format symbol"))
        format_button.clicked.connect(self._format_symbol)
        box.addWidget(format_button, 0, Qt.AlignmentFlag.AlignLeft)
        box.addStretch(1)
        return page

    def _build_classes(self):
        page = QWidget()
        box = QVBoxLayout(page)
        box.setContentsMargins(0, 0, 0, 0)
        field_row = QHBoxLayout()
        field_row.addWidget(QLabel(tr("Field")))
        self.field = QComboBox()
        self.field.currentIndexChanged.connect(self._field_changed)
        field_row.addWidget(self.field, 1)
        box.addLayout(field_row)

        self.method_row = QWidget()
        method_layout = QHBoxLayout(self.method_row)
        method_layout.setContentsMargins(0, 0, 0, 0)
        method_layout.addWidget(QLabel(tr("Method")))
        self.method = QComboBox()
        for key, label, _cls in METHODS:
            self.method.addItem(label, key)
        self.method.currentIndexChanged.connect(self._field_changed)
        method_layout.addWidget(self.method, 1)
        method_layout.addWidget(QLabel(tr("Classes")))
        self.classes = QSpinBox()
        self.classes.setRange(1, 32)
        self.classes.setValue(5)
        self.classes.valueChanged.connect(lambda _v: self.class_timer.start())
        method_layout.addWidget(self.classes)
        box.addWidget(self.method_row)

        self.ramp_row = QWidget()
        ramp_layout = QHBoxLayout(self.ramp_row)
        ramp_layout.setContentsMargins(0, 0, 0, 0)
        ramp_layout.addWidget(QLabel(tr("Color scheme")))
        self.ramp = QComboBox()
        self.ramp.setIconSize(QSize(96, 14))
        self._fill_ramps()
        self.ramp.currentIndexChanged.connect(self._ramp_changed)
        ramp_layout.addWidget(self.ramp, 1)
        box.addWidget(self.ramp_row)

        self.size_row = QWidget()
        size_layout = QHBoxLayout(self.size_row)
        size_layout.setContentsMargins(0, 0, 0, 0)
        size_layout.addWidget(QLabel(tr("Color")))
        self.size_color = QPushButton()
        self.size_color.setFixedSize(36, 22)
        self.size_color.clicked.connect(self._pick_size_color)
        size_layout.addWidget(self.size_color)
        size_layout.addWidget(QLabel(tr("Min")))
        self.min_size = QDoubleSpinBox()
        self.min_size.setRange(0.2, 80)
        self.min_size.setValue(4)
        self.min_size.valueChanged.connect(lambda _v: self.class_timer.start())
        size_layout.addWidget(self.min_size)
        size_layout.addWidget(QLabel(tr("Max")))
        self.max_size = QDoubleSpinBox()
        self.max_size.setRange(0.2, 80)
        self.max_size.setValue(18)
        self.max_size.valueChanged.connect(lambda _v: self.class_timer.start())
        size_layout.addWidget(self.max_size)
        box.addWidget(self.size_row)

        buttons = QHBoxLayout()
        self.add_all = QPushButton(tr("Add all values"))
        self.add_all.clicked.connect(self._field_changed)
        self.remove_class = QPushButton(tr("Remove"))
        self.remove_class.clicked.connect(self._remove_class)
        buttons.addWidget(self.add_all)
        buttons.addWidget(self.remove_class)
        buttons.addStretch(1)
        box.addLayout(buttons)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(
            [tr("Symbol"), tr("Value"), tr("Label"), tr("Count")])
        self.table.verticalHeader().hide()
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setColumnWidth(0, 48)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.itemChanged.connect(self._label_edited)
        self.table.cellClicked.connect(self._swatch_clicked)
        box.addWidget(self.table, 1)

        add = QHBoxLayout()
        self.add_value = QLineEdit()
        self.add_value.setPlaceholderText(tr("Add a value"))
        self.add_value.returnPressed.connect(self._add_value)
        add_button = QPushButton(tr("Add"))
        add_button.clicked.connect(self._add_value)
        add.addWidget(self.add_value, 1)
        add.addWidget(add_button)
        self.add_row = QWidget()
        add_host = QVBoxLayout(self.add_row)
        add_host.setContentsMargins(0, 0, 0, 0)
        add_host.addLayout(add)
        box.addWidget(self.add_row)
        return page

    def _fill_ramps(self):
        self._ramps = {}
        self.ramp.blockSignals(True)
        self.ramp.clear()
        for name, ramp in ramp_choices():
            self._ramps[name] = ramp.clone()
            self.ramp.addItem(ramp_icon(name, ramp), name, name)
        if not self._ramps:
            from qgis.core import QgsGradientColorRamp
            ramp = QgsGradientColorRamp(QColor("#2c7bb6"), QColor("#d7191c"))
            self._ramps["Blue to red"] = ramp
            self.ramp.addItem(ramp_icon("Blue to red", ramp), tr("Blue to red"), "Blue to red")
        self.ramp.addItem(tr("Keep current colors"), "")
        self.ramp.blockSignals(False)

    def _watch_iface(self):
        view = None
        try:
            view = self.iface.layerTreeView()
        except Exception:  # noqa: BLE001 — tests pass a partial iface
            view = None
        signal = getattr(view, "contextMenuAboutToShow", None)
        if signal is not None and hasattr(signal, "connect"):
            try:
                signal.connect(self._dress_menu)
                self._menu_view = view
            except (TypeError, RuntimeError):
                self._menu_view = None
        current = getattr(self.iface, "currentLayerChanged", None)
        if current is not None and hasattr(current, "connect"):
            try:
                current.connect(self._active_changed)
                self._follow = True
            except (TypeError, RuntimeError):
                self._follow = False

    def stop(self):
        self._watch(None)
        project = QgsProject.instance()
        try:
            project.layerWillBeRemoved.disconnect(self._layer_removed)
        except (TypeError, RuntimeError):
            pass
        if self._menu_view is not None:
            try:
                self._menu_view.contextMenuAboutToShow.disconnect(self._dress_menu)
            except (TypeError, RuntimeError):
                pass
        if self._follow:
            try:
                self.iface.currentLayerChanged.disconnect(self._active_changed)
            except (TypeError, RuntimeError):
                pass

    def _dress_menu(self, menu):
        layer = self._menu_view.currentLayer() if self._menu_view is not None else None
        if not isinstance(layer, QgsVectorLayer) or not layer.isSpatial():
            return
        action = QAction(pro_icon("symbology"), tr("Symbology"), menu)
        action.triggered.connect(lambda _on=False, lay=layer: self.open_on(lay))
        first = menu.actions()[0] if menu.actions() else None
        menu.insertAction(first, action)

    def open_on(self, layer):
        try:
            self.iface.setActiveLayer(layer)
        except Exception as err:  # noqa: BLE001 — a test double may not have it
            QgsMessageLog.logMessage(
                f"symbology could not activate the layer: {err!r}",
                "Keystone", Qgis.MessageLevel.Info)
        self.show_layer(layer)
        self.show()
        self.raise_()

    def _active_changed(self, layer):
        if not self.isVisible():
            self._dirty = True
            return
        self.show_layer(layer)

    def _visibility(self, shown):
        if shown and self._dirty:
            self._dirty = False
            active = self.iface.activeLayer() if callable(
                getattr(self.iface, "activeLayer", None)) else None
            self.show_layer(active)

    def _layer_removed(self, layer_id):
        if layer_id == self._layer_id:
            self._undo.clear()
            self._redo.clear()
            self.show_layer(None)

    def show_layer(self, layer):
        """Show ``layer``. A raster or a rule renderer is described, not replaced."""
        if not isinstance(layer, QgsMapLayer) or sip.isdeleted(layer):
            self._layer_id = ""
            self._watch(None)
            self._load()
            return
        if layer.id() != self._layer_id:
            self._undo.clear()
            self._redo.clear()
        self._layer_id = layer.id()
        self._watch(layer if isinstance(layer, QgsVectorLayer) else None)
        self._load()

    def _layer(self):
        if not self._layer_id:
            return None
        layer = QgsProject.instance().mapLayer(self._layer_id)
        if layer is None or sip.isdeleted(layer):
            return None
        return layer

    def _watch(self, layer):
        if self._watched is not None and not sip.isdeleted(self._watched):
            try:
                self._watched.rendererChanged.disconnect(self._external)
            except (TypeError, RuntimeError):
                pass
        self._watched = None
        if isinstance(layer, QgsVectorLayer):
            layer.rendererChanged.connect(self._external)
            self._watched = layer

    def _external(self):
        if self._writing:
            return
        if self.isVisible():
            self._load()
        else:
            self._dirty = True

    def _chosen_ramp(self):
        ramp = self._ramps.get(self.ramp.currentData() or "")
        return ramp.clone() if ramp is not None else None

    def _sync_buttons(self):
        self.undo_button.setEnabled(bool(self._undo))
        self.redo_button.setEnabled(bool(self._redo))

    def _commit(self, renderer, record=True):
        layer = self._layer()
        if layer is None or renderer is None or not isinstance(layer, QgsVectorLayer):
            return
        if record and layer.renderer() is not None:
            self._undo.append(layer.renderer().clone())
            if len(self._undo) > 40:
                del self._undo[0]
            self._redo.clear()
        self._writing = True
        try:
            layer.setRenderer(renderer)
            layer.triggerRepaint()
            layer.emitStyleChanged()
            view = None
            try:
                view = self.iface.layerTreeView()
            except Exception:  # noqa: BLE001
                view = None
            if view is not None and hasattr(view, "refreshLayerSymbology"):
                view.refreshLayerSymbology(layer.id())
        finally:
            self._writing = False
        self._sync_buttons()
        self._load()

    def _undo_once(self):
        layer = self._layer()
        if not self._undo or layer is None or layer.renderer() is None:
            return
        self._redo.append(layer.renderer().clone())
        self._commit(self._undo.pop(), record=False)

    def _redo_once(self):
        layer = self._layer()
        if not self._redo or layer is None or layer.renderer() is None:
            return
        self._undo.append(layer.renderer().clone())
        self._commit(self._redo.pop(), record=False)

    def _load(self):
        self._loading = True
        try:
            self._load_body()
        finally:
            self._loading = False
        self._sync_buttons()

    def _load_body(self):
        layer = self._layer()
        self.hint.clear()
        if not isinstance(layer, QgsVectorLayer) or not layer.isSpatial():
            self.layer_name.setText(tr("No vector layer selected"))
            self.stack.setCurrentWidget(self.note_page)
            self.note_page.setText(tr(
                "Select a vector layer in Contents. Rasters and other "
                "layers stay in More options."))
            self.primary.setEnabled(False)
            return
        self.primary.setEnabled(True)
        self.layer_name.setText(layer.name())
        renderer = layer.renderer()
        kind = kind_of(renderer)
        self._select_primary(kind)
        if kind == "single":
            self.stack.setCurrentWidget(self.single_page)
            self._show_symbol(renderer.symbol())
            return
        if kind in ("unique", "graduated", "size"):
            self.stack.setCurrentWidget(self.class_page)
            self._show_classes(layer, renderer, kind)
            return
        self.stack.setCurrentWidget(self.note_page)
        self.note_page.setText(tr(
            "This layer uses a symbology this pane does not edit. "
            "Pick a primary symbology to replace it, or use More options."))

    def _select_primary(self, kind):
        self.primary.blockSignals(True)
        if kind == "other":
            if self.primary.findData("other") < 0:
                self.primary.addItem(tr("Current symbology"), "other")
            self.primary.setCurrentIndex(self.primary.findData("other"))
        else:
            other = self.primary.findData("other")
            if other >= 0:
                self.primary.removeItem(other)
            index = self.primary.findData(kind)
            if index >= 0:
                self.primary.setCurrentIndex(index)
        self.primary.blockSignals(False)

    def _show_symbol(self, symbol):
        if symbol is None:
            return
        color, outline, size, outline_width = symbol_parts(symbol)
        self.swatch.setIcon(symbol_icon(symbol))
        self._paint_button(self.color_button, color)
        has_outline = outline is not None
        self.outline_label.setVisible(has_outline)
        self.outline_button.setVisible(has_outline)
        if has_outline:
            self._paint_button(self.outline_button, outline)
        self.size_label.setText(tr("Outline width") if outline_width else (
            tr("Width") if symbol.type() == Qgis.SymbolType.Line else tr("Size")))
        self.size_spin.blockSignals(True)
        self.size_spin.setValue(float(size))
        self.size_spin.blockSignals(False)

    def _show_classes(self, layer, renderer, kind):
        numeric = kind in ("graduated", "size")
        self.method_row.setVisible(numeric)
        self.ramp_row.setVisible(kind != "size")
        self.size_row.setVisible(kind == "size")
        self.add_all.setVisible(kind == "unique")
        self.add_row.setVisible(kind == "unique")
        self._refill_fields(layer, numeric, renderer.classAttribute())
        if numeric:
            method = renderer.classificationMethod()
            index = self.method.findData(method.id() if method is not None else "")
            self.method.blockSignals(True)
            if index >= 0:
                self.method.setCurrentIndex(index)
            self.method.blockSignals(False)
            self.classes.blockSignals(True)
            count = len(renderer.ranges()) or self.classes.value()
            self.classes.setValue(min(32, max(1, count)))
            self.classes.blockSignals(False)
        if kind == "size":
            color, _outline, _size, _width = symbol_parts(template_symbol(layer))
            self._paint_button(self.size_color, color)
            self.min_size.blockSignals(True)
            self.max_size.blockSignals(True)
            self.min_size.setValue(renderer.minSymbolSize() or 4)
            self.max_size.setValue(renderer.maxSymbolSize() or 18)
            self.min_size.blockSignals(False)
            self.max_size.blockSignals(False)
        self.table.blockSignals(True)
        self.table.setRowCount(0)
        if kind == "unique":
            self.table.setColumnCount(4)
            self.table.setHorizontalHeaderLabels(
                [tr("Symbol"), tr("Value"), tr("Label"), tr("Count")])
            counts = value_counts(layer, renderer.classAttribute())
            if counts is None:
                self.hint.setText(counts_note())
            for row, category in enumerate(renderer.categories()):
                self._add_row_item(row, category.symbol(), _value_text(category.value()),
                                   category.label(), count_text(counts, category.value()))
        else:
            self.table.setColumnCount(2)
            self.table.setHorizontalHeaderLabels([tr("Symbol"), tr("Label")])
            for row, class_range in enumerate(renderer.ranges()):
                self._add_row_item(row, class_range.symbol(), "", class_range.label(), "")
        self.table.blockSignals(False)

    def _add_row_item(self, index, symbol, value, label, count):
        row = self.table.rowCount()
        self.table.insertRow(row)
        swatch = QTableWidgetItem()
        swatch.setIcon(symbol_icon(symbol))
        swatch.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
        swatch.setData(ROLE, index)
        self.table.setItem(row, 0, swatch)
        if self.table.columnCount() == 4:
            value_item = QTableWidgetItem(value)
            value_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            self.table.setItem(row, 1, value_item)
            label_item = QTableWidgetItem(label)
            label_item.setData(ROLE, index)
            self.table.setItem(row, 2, label_item)
            count_item = QTableWidgetItem(count)
            count_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            if count == "—":
                count_item.setToolTip(tr(
                    "This layer has too many features to count each class."))
            self.table.setItem(row, 3, count_item)
        else:
            label_item = QTableWidgetItem(label)
            label_item.setData(ROLE, index)
            self.table.setItem(row, 1, label_item)

    def _refill_fields(self, layer, numeric, current):
        names = list_fields(layer, numeric=numeric)
        self.field.blockSignals(True)
        self.field.clear()
        self.field.addItems(names)
        if current in names:
            self.field.setCurrentText(current)
        self.field.blockSignals(False)
        return self.field.currentText() if names else ""

    def _primary_changed(self):
        if self._loading:
            return
        kind = self.primary.currentData()
        layer = self._layer()
        if kind == "other" or not isinstance(layer, QgsVectorLayer):
            self._load()
            return
        if kind == "single":
            self._commit(single_renderer(template_symbol(layer)))
            return
        if kind == "unique":
            self._classify_unique(layer)
            return
        self._classify_graduated()

    def _field_changed(self):
        if self._loading:
            return
        layer = self._layer()
        if layer is None or layer.renderer() is None:
            return
        if kind_of(layer.renderer()) == "unique" or self.primary.currentData() == "unique":
            self._classify_unique(layer)
        else:
            self._classify_graduated()

    def _classify_unique(self, layer):
        if not isinstance(layer, QgsVectorLayer):
            return
        field = self._refill_fields(layer, False, self.field.currentText())
        if not field:
            self.hint.setText(tr("This layer has no fields to classify."))
            return
        ramp = self._chosen_ramp()
        renderer, truncated = unique_renderer(
            layer, field, ramp, template_symbol(layer))
        self._commit(renderer)
        if truncated:
            note = tr(
                "This field has more than {0} values. The first {0} are "
                "listed. A number field can use Graduated Colors instead."
            ).format(MAX_VALUES)
            if layer.featureCount() > COUNT_LIMIT:
                note = note + " " + counts_note()
            self.hint.setText(note)

    def _classify_graduated(self):
        if self._loading:
            return
        layer = self._layer()
        if not isinstance(layer, QgsVectorLayer):
            return
        if self.primary.currentData() not in ("graduated", "size"):
            return
        size = self.primary.currentData() == "size"
        field = self._refill_fields(layer, True, self.field.currentText())
        if not field:
            self.hint.setText(tr("Graduated symbols need a number field."))
            return
        ramp = None if size else self._chosen_ramp()
        renderer = graduated_renderer(
            layer, field, self.classes.value(), self.method.currentData(),
            ramp, template_symbol(layer), size=size,
            min_size=self.min_size.value(), max_size=self.max_size.value())
        if renderer is None:
            self.hint.setText(tr("Those values could not be classified."))
            return
        self._commit(renderer)

    def _ramp_changed(self):
        if self._loading:
            return
        layer = self._layer()
        renderer = layer.renderer() if layer is not None else None
        ramp = self._chosen_ramp()
        kind = kind_of(renderer)
        if ramp is None:
            return
        if kind in ("unique", "graduated"):
            clone = renderer.clone()
            clone.setSourceColorRamp(ramp.clone())
            clone.updateColorRamp(ramp.clone())
            self._commit(clone)
            return
        self._field_changed()

    def _size_changed(self):
        if self._loading:
            return
        layer = self._layer()
        renderer = layer.renderer() if isinstance(layer, QgsVectorLayer) else None
        if not isinstance(renderer, QgsSingleSymbolRenderer) or renderer.symbol() is None:
            return
        symbol = recolor(renderer.symbol(), size=self.size_spin.value())
        self._commit(single_renderer(symbol))

    def _pick_part(self, part):
        layer = self._layer()
        renderer = layer.renderer() if isinstance(layer, QgsVectorLayer) else None
        if not isinstance(renderer, QgsSingleSymbolRenderer) or renderer.symbol() is None:
            return
        color, outline, _size, _width = symbol_parts(renderer.symbol())
        current = color if part == "color" else outline
        if current is None:
            return
        picked = QColorDialog.getColor(
            current, self, tr("Color"), QColorDialog.ColorDialogOption.ShowAlphaChannel)
        if not picked.isValid():
            return
        if part == "color":
            symbol = recolor(renderer.symbol(), color=picked)
        else:
            symbol = recolor(renderer.symbol(), outline=picked)
        self._commit(single_renderer(symbol))

    def _pick_size_color(self):
        layer = self._layer()
        renderer = layer.renderer() if isinstance(layer, QgsVectorLayer) else None
        if not isinstance(renderer, QgsGraduatedSymbolRenderer):
            return
        source = template_symbol(layer)
        color, _outline, _size, _width = symbol_parts(source)
        picked = QColorDialog.getColor(color, self, tr("Color"))
        if not picked.isValid():
            return
        self._commit(paint_size_color(renderer, picked))

    def _swatch_clicked(self, row, column):
        if self._loading or column != 0:
            return
        item = self.table.item(row, 0)
        index = item.data(ROLE) if item is not None else None
        if index is None:
            return
        layer = self._layer()
        renderer = layer.renderer() if layer is not None else None
        if renderer is None:
            return
        kind = kind_of(renderer)
        if kind == "unique":
            classes = renderer.categories()
        elif kind in ("graduated", "size"):
            classes = renderer.ranges()
        else:
            return
        if index < 0 or index >= len(classes) or classes[index].symbol() is None:
            return
        picked = QColorDialog.getColor(
            classes[index].symbol().color(), self, tr("Color"))
        if not picked.isValid():
            return
        self._commit(paint_class(renderer, index, picked))

    def _label_edited(self, item):
        if self._loading:
            return
        label_column = 2 if self.table.columnCount() == 4 else 1
        if item.column() != label_column:
            return
        index = item.data(ROLE)
        layer = self._layer()
        if index is None or layer is None or layer.renderer() is None:
            return
        renderer = layer.renderer().clone()
        text = item.text()
        if kind_of(renderer) == "unique":
            if renderer.categories()[index].label() == text:
                return
            renderer.updateCategoryLabel(index, text)
        else:
            if renderer.ranges()[index].label() == text:
                return
            renderer.updateRangeLabel(index, text)
        self._commit(renderer)

    def _remove_class(self):
        layer = self._layer()
        if layer is None or layer.renderer() is None:
            return
        rows = sorted({item.row() for item in self.table.selectedItems()}, reverse=True)
        if not rows:
            return
        renderer = layer.renderer().clone()
        kind = kind_of(renderer)
        for row in rows:
            item = self.table.item(row, 0)
            index = item.data(ROLE) if item is not None else row
            if kind == "unique":
                renderer.deleteCategory(index)
            else:
                renderer.deleteClass(index)
        self._commit(renderer)

    def _add_value(self):
        layer = self._layer()
        renderer = layer.renderer() if isinstance(layer, QgsVectorLayer) else None
        if not isinstance(renderer, QgsCategorizedSymbolRenderer):
            return
        field = renderer.classAttribute()
        value = parse_class_value(layer, field, self.add_value.text())
        symbol = template_symbol(layer)
        clone = renderer.clone()
        label = tr("<Null>") if _is_null(value) else str(value)
        clone.addCategory(QgsRendererCategory(value, symbol.clone(), label))
        self.add_value.clear()
        self._commit(clone)

    def _format_symbol(self):
        from qgis.gui import QgsSymbolSelectorDialog
        layer = self._layer()
        if not isinstance(layer, QgsVectorLayer) or layer.renderer() is None:
            return
        renderer = layer.renderer()
        kind = kind_of(renderer)
        if kind == "single":
            symbol = renderer.symbol().clone()
            target = "single"
            index = None
        else:
            row = self.table.currentRow()
            item = self.table.item(row, 0) if row >= 0 else None
            index = item.data(ROLE) if item is not None else 0
            if kind == "unique" and renderer.categories():
                color = renderer.categories()[index].symbol().color()
            elif renderer.ranges():
                color = renderer.ranges()[index].symbol().color()
            else:
                return
            symbol = recolor(pro_symbol(layer), color=color)
            target = kind
        dialog = QgsSymbolSelectorDialog(
            symbol, QgsStyle.defaultStyle(), layer, self)
        dialog.setWindowTitle(tr("Format Symbol"))
        if not dialog.exec():
            return
        if target == "single":
            self._commit(single_renderer(symbol))
            return
        clone = layer.renderer().clone()
        if target == "unique":
            clone.updateCategorySymbol(index, symbol)
        else:
            clone.updateRangeSymbol(index, symbol)
        self._commit(clone)

    def _open_qgis(self):
        layer = self._layer()
        if layer is not None:
            try:
                self.iface.setActiveLayer(layer)
            except Exception as err:  # noqa: BLE001
                QgsMessageLog.logMessage(
                    f"symbology could not activate the layer: {err!r}",
                    "Keystone", Qgis.MessageLevel.Info)
        window = self.iface.mainWindow()
        dock = window.findChild(QDockWidget, "LayerStyling") if window is not None else None
        if dock is not None:
            dock.show()
            dock.raise_()

    @staticmethod
    def _paint_button(button, color):
        button.setStyleSheet(
            "background-color: rgba(%d,%d,%d,%d); border: 1px solid #666;"
            % (color.red(), color.green(), color.blue(), color.alpha()))


def _value_text(value):
    if _is_null(value):
        return tr("<Null>")
    return str(value)


def symbology_pane(iface, changes):
    """Create the pane, tabbed with the Catalog on the right."""
    from qgis.PyQt.QtCore import Qt as _Qt
    win = iface.mainWindow()
    pane = SymbologyPane(iface)
    win.addDockWidget(_Qt.DockWidgetArea.RightDockWidgetArea, pane)
    catalog = win.findChild(QDockWidget, "Browser")
    if catalog is not None and not catalog.isFloating():
        win.tabifyDockWidget(catalog, pane)
    pane.hide()

    def remove():
        pane.stop()
        win.removeDockWidget(pane)
        pane.deleteLater()

    changes.add(remove)
    return pane
