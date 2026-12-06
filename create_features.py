"""Create Features pane, like ArcGIS Pro's.

Every editable layer is listed. Choosing a layer shows its symbol classes
when the symbology is unique values, a simple rule per value, or graduated
ranges. Choosing a class presets that value (a range is not written,
because it is not one value). Clicking a class or a layer with no classes:

* makes the layer active and starts editing on it if needed,
* shows the construction tools for the layer's geometry and starts the
  first one,
* applies the class value, saved project presets, and "Same as last" to
  each new feature (only to fields left empty).

The pane does not list every field.
"""

import json

from qgis.core import (
    NULL, Qgis, QgsCategorizedSymbolRenderer, QgsExpression,
    QgsExpressionNode, QgsGraduatedSymbolRenderer, QgsMessageLog,
    QgsProject, QgsRuleBasedRenderer, QgsVectorLayer, QgsWkbTypes,
)
from qgis.PyQt import sip
from qgis.PyQt.QtCore import QSize, Qt, QTimer
from qgis.PyQt.QtGui import QAction
from qgis.PyQt.QtWidgets import (
    QAbstractItemView, QDockWidget, QFrame, QGridLayout,
    QLabel, QLineEdit, QListWidget, QListWidgetItem, QPushButton,
    QSplitter, QToolButton, QVBoxLayout,
    QWidget,
)

from .symbology_pane import symbol_icon
from .util import pro_icon, tr

OBJECT_NAME = "WorkspaceCreateFeatures"
PRESET_KEY = "presets"           # project entry scope "keystone"
# Same as last copies attributes. These names are ids, so they stay empty.
_SKIP_COPY = {"fid", "ogcfid", "objectid", "globalid", "guid", "uuid"}
SCOPE = "keystone"
OLD_SCOPE = "workspace_ribbon"  # projects saved before the rename
LAYER_ROLE = Qt.ItemDataRole.UserRole
KEY_ROLE = Qt.ItemDataRole.UserRole + 1
PRESET_ROLE = Qt.ItemDataRole.UserRole + 2
CLASS_ROLE = Qt.ItemDataRole.UserRole + 3
NOTE_ROLE = Qt.ItemDataRole.UserRole + 4

# Construction tools: (label, icon, how). ``how`` is a list of QGIS action
# names triggered in order, or "shape:<kind>" for a shape digitizing tool.
POINT_TOOLS = [
    (tr("Point"), "create_feature", ["mActionAddFeature",
                                      "mActionDigitizeWithSegment"]),
]
LINE_TOOLS = [
    (tr("Line"), "create_feature", ["mActionAddFeature",
                                     "mActionDigitizeWithSegment"]),
    (tr("Arc"), "fillet", ["mActionAddFeature", "mActionDigitizeWithCurve"]),
    (tr("Bézier"), "reshape", ["mActionAddFeature",
                                "mActionDigitizeWithBezier"]),
    (tr("Freehand"), "simplify", ["mActionAddFeature",
                                   "mActionStreamDigitize"]),
    (tr("Trace"), "tracing", ["mActionAddFeature",
                               "mActionDigitizeWithSegment", "trace"]),
]
POLYGON_TOOLS = [
    (tr("Polygon"), "create_feature", ["mActionAddFeature",
                                        "mActionDigitizeWithSegment"]),
    (tr("Rectangle"), "rectangle", ["shape:rectangle"]),
    (tr("Circle"), "circle", ["shape:circle"]),
    (tr("Ellipse"), "ellipse", ["shape:ellipse"]),
    (tr("Regular Polygon"), "regular_polygon", ["shape:regular-polygon"]),
    (tr("Freehand"), "simplify", ["mActionAddFeature",
                                   "mActionStreamDigitize"]),
    (tr("Trace"), "tracing", ["mActionAddFeature",
                               "mActionDigitizeWithSegment", "trace"]),
    (tr("Arc"), "fillet", ["mActionAddFeature", "mActionDigitizeWithCurve"]),
]


def _geometry(layer):
    kind = layer.geometryType()
    try:
        from qgis.core import Qgis
        point, line, poly = (Qgis.GeometryType.Point, Qgis.GeometryType.Line,
                             Qgis.GeometryType.Polygon)
    except AttributeError:
        point, line, poly = (QgsWkbTypes.PointGeometry,
                             QgsWkbTypes.LineGeometry,
                             QgsWkbTypes.PolygonGeometry)
    return {point: "point", line: "line", poly: "polygon"}.get(kind)


def _field_name(layer, raw):
    """The real field name for a class attribute, which may be quoted."""
    if not raw:
        return None
    text = str(raw).strip()
    for candidate in (text, text.strip('"')):
        index = layer.fields().lookupField(candidate)
        if index >= 0:
            return layer.fields().field(index).name()
    return None


def _blank_value(value):
    return value in (None, NULL, "")


def _node_is(node, name):
    kind = node.nodeType()
    modern = getattr(getattr(QgsExpressionNode, "NodeType", None), name, None)
    if modern is not None and kind == modern:
        return True
    return kind == getattr(QgsExpressionNode, name, None)


def _equal_clause(expression):
    """``(field, value)`` when ``expression`` is one field equal to a literal."""
    expr = QgsExpression(expression or "")
    root = expr.rootNode() if expr.isValid() else None
    if root is None or not _node_is(root, "ntBinaryOperator"):
        return None
    op = root.op()
    operators = getattr(root, "BinaryOperator", None)
    equal = getattr(operators, "boEQ", None)
    if equal is None or op != equal:
        return None
    left, right = root.opLeft(), root.opRight()
    if not _node_is(left, "ntColumnRef") or not _node_is(right, "ntLiteral"):
        return None
    return left.name(), right.value()


def _layer_symbol(layer):
    renderer = layer.renderer()
    if renderer is None:
        return None
    try:
        symbols = renderer.symbols(layer.createExpressionContext()) \
            if hasattr(renderer, "symbols") else []
        return symbols[0] if symbols else None
    except Exception:  # noqa: BLE001
        return None


def symbol_classes(layer):
    """``[(label, icon, presets, note)]`` from the layer's symbology.

    A unique value or a rule that is one field equal to one value presets
    that field. A graduated range is listed and does not preset a value.
    """
    renderer = layer.renderer()
    out = []
    if isinstance(renderer, QgsCategorizedSymbolRenderer):
        field = _field_name(layer, renderer.classAttribute())
        if field:
            for cat in renderer.categories():
                if _blank_value(cat.value()) or not cat.renderState():
                    continue
                label = cat.label() or str(cat.value())
                out.append((label, symbol_icon(cat.symbol()),
                            {field: cat.value()}, ""))
    elif isinstance(renderer, QgsRuleBasedRenderer):
        for rule in renderer.rootRule().children():
            if not rule.active():
                continue
            parsed = _equal_clause(rule.filterExpression())
            if parsed is None:
                continue
            raw, value = parsed
            field = _field_name(layer, raw)
            if field is None or _blank_value(value):
                continue
            label = rule.label() or str(value)
            out.append((label, symbol_icon(rule.symbol()),
                        {field: value}, ""))
    elif isinstance(renderer, QgsGraduatedSymbolRenderer):
        field = _field_name(layer, renderer.classAttribute())
        for band in renderer.ranges():
            label = band.label() or f"{band.lowerValue()} – {band.upperValue()}"
            note = tr("This class is a range, so {} is left empty.").format(
                field or tr("the field"))
            out.append((label, symbol_icon(band.symbol()), {}, note))
    return out


def load_presets():
    raw, ok = QgsProject.instance().readEntry(SCOPE, PRESET_KEY, "")
    if not (ok and raw):
        raw, ok = QgsProject.instance().readEntry(OLD_SCOPE, PRESET_KEY, "")
    try:
        data = json.loads(raw) if ok and raw else {}
    except (TypeError, ValueError):
        data = {}
    return data if isinstance(data, dict) else {}


class CreateFeaturesPane(QDockWidget):
    """The Create Features dock widget."""

    def __init__(self, iface):
        super().__init__(tr("Create Features"), iface.mainWindow())
        self.setObjectName(OBJECT_NAME)
        self.iface = iface
        self.win = iface.mainWindow()
        self.layers = []           # layers whose signals are connected
        self._slots = {}           # layer id -> feature-added slot
        self.active = None         # (layer, key) of the chosen template
        self.tool_buttons = []
        self._session = {}         # template key -> extra presets for this session
        self._last = {}            # last created feature's attributes

        body = QWidget()
        box = QVBoxLayout(body)
        box.setContentsMargins(4, 4, 4, 4)
        box.setSpacing(4)
        self.search = QLineEdit(placeholderText=tr("Search templates"),
                                clearButtonEnabled=True)
        self.search.addAction(pro_icon("search"),
                              QLineEdit.ActionPosition.LeadingPosition)
        self.search.textChanged.connect(self._filter)
        box.addWidget(self.search)

        split = QSplitter(Qt.Orientation.Vertical)
        self.list = QListWidget()
        self.list.setIconSize(QSize(24, 24))
        self.list.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection)
        self.list.itemClicked.connect(self._layer_clicked)
        split.addWidget(self.list)

        lower = QWidget()
        low = QVBoxLayout(lower)
        low.setContentsMargins(0, 0, 0, 0)
        self.types = QListWidget()
        self.types.setIconSize(QSize(24, 24))
        self.types.setMaximumHeight(160)
        self.types.itemClicked.connect(self._type_clicked)
        self.types.hide()
        low.addWidget(self.types)
        self.heading = QLabel(objectName="WorkspacePaneHeading")
        self.heading.setWordWrap(True)
        low.addWidget(self.heading)
        self.tools = QFrame()
        self.tools_grid = QGridLayout(self.tools)
        self.tools_grid.setContentsMargins(0, 0, 0, 0)
        self.tools_grid.setSpacing(2)
        low.addWidget(self.tools)
        self.hint = QLabel(tr("Pick a layer, then a symbol class, then draw."))
        self.hint.setWordWrap(True)
        low.addWidget(self.hint)
        self.same = QPushButton(tr("Same as last"))
        self.same.setToolTip(tr(
            "Fill the next feature with the attributes of the last one you created."))
        self.same.clicked.connect(self._same_as_last)
        self.same.setEnabled(False)
        low.addWidget(self.same)
        split.addWidget(lower)
        split.setStretchFactor(0, 1)
        split.setStretchFactor(1, 0)
        box.addWidget(split, 1)
        self.setWidget(body)

        self.refresh_timer = QTimer(self, singleShot=True, interval=150)
        self.refresh_timer.timeout.connect(self.refresh)
        project = QgsProject.instance()
        project.layersAdded.connect(self._watch)
        project.layersRemoved.connect(self._schedule)
        project.readProject.connect(self._schedule)
        project.cleared.connect(self._schedule)
        root = project.layerTreeRoot()
        root.layerOrderChanged.connect(self._schedule)
        self._watch(project.mapLayers().values())
        self.visibilityChanged.connect(
            lambda shown: shown and self._schedule())
        self.refresh()

    # ------------------------------------------------------------ layers
    def _watch(self, layers):
        for layer in layers:
            if isinstance(layer, QgsVectorLayer) and layer not in self.layers:
                layer.rendererChanged.connect(self._schedule)
                slot = (lambda fid, lyr=layer: self._feature_added(lyr, fid))
                layer.featureAdded.connect(slot)
                self._slots[layer.id()] = slot
                self.layers.append(layer)
        self._schedule()

    def _schedule(self, *_):
        if not sip.isdeleted(self.refresh_timer):
            self.refresh_timer.start()

    def stop(self):
        project = QgsProject.instance()
        for signal, slot in ((project.layersAdded, self._watch),
                             (project.layersRemoved, self._schedule),
                             (project.readProject, self._schedule),
                             (project.cleared, self._schedule)):
            try:
                signal.disconnect(slot)
            except (TypeError, RuntimeError) as err:
                QgsMessageLog.logMessage(
                    f"create_features.stop: a project signal was already disconnected: {err!r}",
                    "Keystone", Qgis.MessageLevel.Info)
        try:
            project.layerTreeRoot().layerOrderChanged.disconnect(
                self._schedule)
        except (TypeError, RuntimeError) as err:
            QgsMessageLog.logMessage(
                f"create_features.stop: layerOrderChanged was already disconnected: {err!r}",
                "Keystone", Qgis.MessageLevel.Info)
        for layer in self.layers:
            if sip.isdeleted(layer):
                continue
            for signal, slot in ((layer.rendererChanged, self._schedule),
                                 (layer.featureAdded,
                                  self._slots.get(layer.id()))):
                if slot is None:
                    continue
                try:
                    signal.disconnect(slot)
                except (TypeError, RuntimeError) as err:
                    QgsMessageLog.logMessage(
                        f"create_features.stop: a layer signal was already disconnected: {err!r}",
                        "Keystone", Qgis.MessageLevel.Info)
        try:
            self.visibilityChanged.disconnect()
        except (TypeError, RuntimeError):
            pass
        self.refresh_timer.stop()
        self.layers = []
        self._slots = {}

    # ---------------------------------------------------------- templates
    def _ordered_layers(self):
        root = QgsProject.instance().layerTreeRoot()
        out = []
        for node in root.findLayers():
            layer = node.layer()
            if (isinstance(layer, QgsVectorLayer) and layer.isSpatial()
                    and layer.supportsEditing() and _geometry(layer)):
                out.append(layer)
        return out

    def refresh(self):
        if sip.isdeleted(self) or not self.isVisible():
            return
        keep = self.active[0].id() if self.active else None
        self.list.clear()
        target = None
        for layer in self._ordered_layers():
            item = QListWidgetItem(symbol_icon(_layer_symbol(layer)), layer.name())
            item.setData(LAYER_ROLE, layer.id())
            labels = " ".join(label for label, *_rest in symbol_classes(layer))
            item.setData(CLASS_ROLE, labels)
            self.list.addItem(item)
            if layer.id() == keep:
                target = item
        if target is not None:
            self.list.setCurrentItem(target)
            self._show_types(target, start=False)
        self._filter(self.search.text())
        if not self.list.count():
            self.types.hide()
            self.heading.setText(tr("No editable layers in the map."))

    def _filter(self, text):
        text = (text or "").lower()
        for i in range(self.list.count()):
            item = self.list.item(i)
            blob = f"{item.text()} {item.data(CLASS_ROLE) or ''}".lower()
            item.setHidden(bool(text) and text not in blob)

    def _presets_for(self, key, base):
        merged = dict(base)
        merged.update(load_presets().get(key, {}))
        merged.update(self._session.get(key, {}))
        return merged

    def _layer_clicked(self, item):
        self._show_types(item, start=True)

    def _show_types(self, item, start):
        layer = QgsProject.instance().mapLayer(item.data(LAYER_ROLE))
        if layer is None:
            return
        classes = symbol_classes(layer)
        self.types.clear()
        if not classes:
            self.types.hide()
            self._choose(layer, layer.name(), f"{layer.id()}|", {}, "", start)
            return
        self.types.show()
        any_item = QListWidgetItem(tr("Any"))
        any_item.setData(KEY_ROLE, f"{layer.id()}|")
        any_item.setData(PRESET_ROLE, self._presets_for(f"{layer.id()}|", {}))
        any_item.setData(NOTE_ROLE, "")
        self.types.addItem(any_item)
        for label, icon, presets, note in classes:
            key = f"{layer.id()}|{label}"
            row = QListWidgetItem(icon, label)
            row.setData(KEY_ROLE, key)
            row.setData(PRESET_ROLE, self._presets_for(key, presets))
            row.setData(NOTE_ROLE, note)
            self.types.addItem(row)
        self.heading.setText(tr("<b>{}</b> — choose a type").format(layer.name()))
        if not start:
            key = (self.active[1] if self.active and not sip.isdeleted(self.active[0])
                   and self.active[0].id() == layer.id() else None)
            for i in range(self.types.count()):
                row = self.types.item(i)
                if row.data(KEY_ROLE) == key:
                    self.types.setCurrentItem(row)
                    self._choose(layer, row.text(), key, row.data(PRESET_ROLE) or {},
                                 row.data(NOTE_ROLE) or "", False)
                    return
            self.hint.setText(tr(
                "Choose a symbol class. Any leaves the class field empty."))
            return
        self.hint.setText(tr("Choose a symbol class. Any leaves the class field empty."))

    def _type_clicked(self, item):
        layer_item = self.list.currentItem()
        if layer_item is None:
            return
        layer = QgsProject.instance().mapLayer(layer_item.data(LAYER_ROLE))
        if layer is None:
            return
        self._choose(layer, item.text(), item.data(KEY_ROLE),
                     item.data(PRESET_ROLE) or {}, item.data(NOTE_ROLE) or "", True)

    def _choose(self, layer, label, key, presets, note, start):
        self.active = (layer, key)
        self._active_presets = dict(presets)
        self.iface.setActiveLayer(layer)
        if not layer.isEditable() and layer.supportsEditing():
            layer.startEditing()
        self.heading.setText(f"<b>{layer.name()}</b> — {label}" if label != layer.name()
                             else f"<b>{layer.name()}</b>")
        if note:
            self.hint.setText(note)
        elif presets:
            parts = []
            for name, value in presets.items():
                index = layer.fields().lookupField(name)
                alias = layer.attributeDisplayName(index) if index >= 0 else name
                parts.append(f"{alias} = {value}")
            self.hint.setText(tr("New features get {}.").format(", ".join(parts)))
        else:
            self.hint.setText(tr("Draw on the map. No fields are filled in."))
        self._show_tools(layer)
        if start and self.tool_buttons:
            self.tool_buttons[0].click()

    def _same_as_last(self):
        if self.active is None or not self._last:
            return
        key = self.active[1]
        extra = dict(self._session.get(key, {}))
        extra.update(self._last)
        self._session[key] = extra
        stored = dict(self._active_presets)
        stored.update(self._last)
        self._active_presets = stored
        current = self.types.currentItem()
        if current is not None and current.data(KEY_ROLE) == key:
            current.setData(PRESET_ROLE, stored)
        self.hint.setText(self._preset_sentence(self.active[0], stored))

    def _preset_sentence(self, layer, presets):
        parts = []
        for name, value in presets.items():
            index = layer.fields().lookupField(name)
            alias = layer.attributeDisplayName(index) if index >= 0 else name
            parts.append(f"{alias} = {value}")
        return tr("New features get {}.").format(", ".join(parts)) if parts else \
            tr("Draw on the map. No fields are filled in.")

    # --------------------------------------------------------------- tools
    def _show_tools(self, layer):
        while self.tools_grid.count():
            widget = self.tools_grid.takeAt(0).widget()
            if widget is not None:
                widget.deleteLater()
        self.tool_buttons = []
        kind = _geometry(layer)
        tools = {"point": POINT_TOOLS, "line": LINE_TOOLS,
                 "polygon": POLYGON_TOOLS}.get(kind, [])
        for i, (label, icon, how) in enumerate(tools):
            button = QToolButton(autoRaise=True, checkable=True,
                                 text=label, toolTip=label)
            button.setIcon(pro_icon(icon))
            button.setIconSize(QSize(24, 24))
            button.setToolButtonStyle(
                Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
            button.setAutoExclusive(True)
            button.clicked.connect(lambda _c, h=how: self._start_tool(h))
            self.tools_grid.addWidget(button, i // 4, i % 4)
            self.tool_buttons.append(button)

    def _action(self, name):
        return self.win.findChild(QAction, name)

    def _shape_action(self, kind):
        from qgis.PyQt.QtWidgets import QToolBar
        bar = self.win.findChild(QToolBar, "mShapeDigitizeToolBar")
        for button in (bar.findChildren(QToolButton) if bar else []):
            if button.menu():
                for action in button.menu().actions():
                    if str(action.data()).startswith(kind):
                        return action
        return None

    def _start_tool(self, how):
        if self.active is None:
            return
        layer = self.active[0]
        if sip.isdeleted(layer):
            return
        self.iface.setActiveLayer(layer)
        tracing = self._action("EnableTracingAction")
        for step in how:
            if step == "trace":
                if tracing is not None and not tracing.isChecked():
                    tracing.trigger()
                continue
            if step.startswith("shape:"):
                action = self._shape_action(step[6:])
            else:
                action = self._action(step)
            if action is None or not action.isEnabled():
                continue
            if action.isCheckable() and action.isChecked() \
                    and step != "mActionAddFeature":
                continue
            action.trigger()
        if "trace" not in how and tracing is not None and tracing.isChecked():
            tracing.trigger()   # a plain line tool does not trace

    def _current_presets(self):
        return dict(getattr(self, "_active_presets", {}) or {})

    def _feature_added(self, layer, fid):
        if self.active is None or self.active[0] is not layer:
            return
        presets = self._current_presets()
        if presets:
            QTimer.singleShot(0, lambda: self._apply(layer, fid, presets))

    def _apply(self, layer, fid, presets):
        if sip.isdeleted(self) or sip.isdeleted(layer) or not layer.isEditable():
            return
        feature = layer.getFeature(fid)
        if not feature.isValid():
            return
        layer.beginEditCommand(tr("Template attributes"))
        for field, value in presets.items():
            idx = layer.fields().lookupField(field)
            if idx < 0:
                continue
            old = feature.attribute(idx)
            if old is None or str(old) in ("", "NULL"):
                layer.changeAttributeValue(fid, idx, value)
        layer.endEditCommand()
        fresh = layer.getFeature(fid)
        remembered = {}
        for field in layer.fields():
            name = field.name()
            if name.lower().replace("_", "") in _SKIP_COPY:
                continue
            value = fresh.attribute(name)
            if value is None or str(value) in ("", "NULL"):
                continue
            remembered[name] = value
        if remembered:
            self._last = remembered
            self.same.setEnabled(True)


def create_features_pane(iface, changes):
    """Create the pane, tabbed with the Catalog on the right."""
    win = iface.mainWindow()
    pane = CreateFeaturesPane(iface)
    win.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, pane)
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


def show_pane(win, name):
    """Show and raise one of the workspace panes."""
    pane = win.findChild(QDockWidget, name)
    if pane is not None:
        pane.show()
        pane.raise_()
        refresh = getattr(pane, "refresh", None)
        if callable(refresh):
            refresh()
    return pane
