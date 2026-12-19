"""Attributes pane, like ArcGIS Pro's: the selected features of every
checked map layer in a list, and the fields of the one picked in that list stacked
vertically for quick editing.

* The list groups the selected features by layer ("Parcels (3)"), each
  named by the layer's display expression. Click a feature to edit it;
  click a layer to change a field on all its selected features at once
  (QGIS's multi-edit form).
* The fields use the layer's own attribute form (value maps, lookup
  drop-downs, date pickers, constraints), so the pane edits exactly as the
  layer's form does.
* Auto Apply (on by default): a changed value is written to the layer as
  soon as you stop typing; a click in the fields of a layer that is not in
  edit mode starts editing on it. Save Edits still commits to the data
  source, as in Pro. With Auto Apply off, Apply writes the changes.
* The pane opens by itself when features are selected with a Select tool
  or Select By Attributes / Form; while open it follows every selection.
"""

from qgis.core import (
    NULL, Qgis, QgsEditorWidgetSetup, QgsExpression, QgsExpressionContext,
    QgsExpressionContextUtils, QgsFeatureRequest, QgsMessageLog, QgsProject,
    QgsSettings, QgsValueRelationFieldFormatter, QgsVectorLayer,
)
from qgis.gui import QgsAttributeEditorContext, QgsAttributeForm, QgsEditorWidgetWrapper
from qgis.PyQt import sip
from qgis.PyQt.QtCore import QEvent, QObject, Qt, QTimer
from qgis.PyQt.QtGui import QAction, QCursor
from qgis.PyQt.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDockWidget, QLabel, QLineEdit,
    QScrollArea, QSizePolicy, QSplitter, QToolButton, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout, QHBoxLayout, QWidget,
)

from .util import pro_icon, tr

OBJECT_NAME = "WorkspaceAttributes"
AUTO_KEY = "keystone/attributes_auto_apply"
MAX_LISTED = 1000          # features listed per layer
SAVE_DELAY = 700           # ms after the last keystroke before applying
SELECT_TOOLS = {
    "mActionSelectFeatures", "mActionSelectPolygon", "mActionSelectFreehand",
    "mActionSelectRadius", "mActionSelectByExpression",
    "mActionSelectByForm",
}
SELECT_DIALOGS = {"QgsExpressionSelectionDialog", "QgsSelectByFormDialog"}
LAYER_ROLE = Qt.ItemDataRole.UserRole
FID_ROLE = Qt.ItemDataRole.UserRole + 1


def _layer_editable(layer):
    return layer.supportsEditing() and not layer.readOnly()


# (related layer id, key field, value field) -> [(key, label), ...]
# Dropped when that layer gains or loses a feature, so a new record shows up
# without reloading Keystone.
_RELATION_ROWS = {}
_RELATION_WATCHED = set()
_PROJECT_HOOKED = False
_SLOW_WIDGETS = {"ValueRelation", "RelationReference"}


def _blank(value):
    return value is None or value == ""


def _text_lookups(layer):
    """Build the form with a text field where the layer uses a lookup list.

    The layer's own setup is restored before this returns. The form keeps the
    text fields it just created. A value-relation combo refills every related
    row on each feature (the record list is tens of thousands of rows).
    """
    saved = []
    plain = QgsEditorWidgetSetup("TextEdit", {})
    for index in range(layer.fields().count()):
        setup = layer.editorWidgetSetup(index)
        if setup.type() in _SLOW_WIDGETS:
            saved.append((index, setup))
            layer.setEditorWidgetSetup(index, plain)
    return saved


def _restore_setups(layer, saved):
    for index, setup in saved:
        layer.setEditorWidgetSetup(index, setup)


def _one_relation(config, column, value):
    """The related row whose ``column`` equals ``value``, or None."""
    if _blank(value) or not column:
        return None
    related = QgsValueRelationFieldFormatter.resolveLayer(
        config, QgsProject.instance())
    if related is None:
        return None
    fields = related.fields()
    request = QgsFeatureRequest()
    request.setFilterExpression("%s = %s" % (
        QgsExpression.quotedColumnRef(column), QgsExpression.quotedValue(value)))
    request.setFlags(QgsFeatureRequest.Flag.NoGeometry)
    request.setSubsetOfAttributes([i for i in (
        fields.indexFromName(config.get("Key") or ""),
        fields.indexFromName(config.get("Value") or "")) if i >= 0])
    request.setLimit(1)
    return next(related.getFeatures(request), None)


def _forget_relations(layer_id):
    """Drop cached value-relation rows for one layer."""
    for key in list(_RELATION_ROWS):
        if key[0] == layer_id:
            _RELATION_ROWS.pop(key, None)


def _layers_gone(layer_ids):
    """A removed layer must be watched again if the project reloads it."""
    for layer_id in layer_ids or []:
        _RELATION_WATCHED.discard(layer_id)
        _forget_relations(layer_id)


def _hook_project():
    global _PROJECT_HOOKED
    if _PROJECT_HOOKED:
        return
    _PROJECT_HOOKED = True
    QgsProject.instance().layersRemoved.connect(_layers_gone)


def _watch_relation(related):
    _hook_project()
    if related is None or related.id() in _RELATION_WATCHED:
        return
    _RELATION_WATCHED.add(related.id())

    def drop(*_args):
        _forget_relations(related.id())

    for signal in (related.featureAdded, related.featuresDeleted,
                   related.committedFeaturesAdded, related.committedFeaturesRemoved):
        signal.connect(drop)


def _display_field(layer):
    """A single label field, when the layer's display expression is one column."""
    if layer is None:
        return None
    try:
        names = QgsExpression(layer.displayExpression() or "").referencedColumns()
    except Exception:  # noqa: BLE001 - a broken display expression
        return None
    names = [name for name in names if layer.fields().lookupField(name) >= 0]
    if len(names) == 1:
        return names[0]
    return None


def _lookup_config(setup):
    """Value-relation config for a value relation or a relation reference.

    A relation reference stores a relation id. The dropdown needs the parent
    layer, the key field, and a label field.
    """
    if setup is None:
        return None
    config = setup.config()
    if setup.type() == "ValueRelation":
        return config
    if setup.type() != "RelationReference":
        return None
    relation = QgsProject.instance().relationManager().relation(
        str(config.get("Relation") or ""))
    if relation is None or not relation.isValid():
        return None
    referenced = relation.referencedLayer()
    pairs = relation.fieldPairs() or {}
    if referenced is None or not pairs:
        return None
    key = next(iter(pairs.values()))
    return {
        "Layer": referenced.id(),
        "Key": key,
        "Value": _display_field(referenced) or key,
        "AllowNull": config.get("AllowNull", config.get("AllowNULL", True)),
        "OrderByValue": True,
    }


def _relation_rows(config):
    """Every key and label for a value-relation setup, fetched once."""
    ident = (str(config.get("Layer")), config.get("Key"), config.get("Value"))
    cached = _RELATION_ROWS.get(ident)
    if cached is not None:
        return cached
    related = QgsValueRelationFieldFormatter.resolveLayer(
        config, QgsProject.instance())
    _watch_relation(related)
    rows = []
    if related is not None:
        key_name = config.get("Key") or ""
        value_name = config.get("Value") or ""
        fields = related.fields()
        request = QgsFeatureRequest()
        request.setFlags(QgsFeatureRequest.Flag.NoGeometry)
        request.setSubsetOfAttributes([i for i in (
            fields.indexFromName(key_name), fields.indexFromName(value_name))
            if i >= 0])
        for feature in related.getFeatures(request):
            label = feature[value_name]
            rows.append((feature[key_name],
                         "" if label is None else str(label)))
        if config.get("OrderByValue", True):
            rows.sort(key=lambda row: row[1].casefold())
    _RELATION_ROWS[ident] = rows
    return rows


class _RelationBox(QComboBox):
    """The current related row, with the full list loaded on open."""

    def __init__(self, config, edit):
        super().__init__(edit.parentWidget())
        self.setObjectName("relation:" + edit.objectName())
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumContentsLength(1)
        self.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._config = config
        self._edit = edit
        self._loaded = False
        self._filling = False
        self._cleared = False
        self.currentIndexChanged.connect(self._picked)

    def show_current(self, key, name):
        self._filling = True
        if not self._loaded:
            self.clear()
            label = name or (tr("(no selection)") if _blank(key) else str(key))
            self.addItem(label, key)
            self.setCurrentIndex(0)
        else:
            index = self.findData(key)
            if index < 0:
                self.addItem(name or str(key), key)
                index = self.count() - 1
            self.setCurrentIndex(index)
        self._filling = False

    def showPopup(self):  # noqa: N802 (Qt API name)
        if not self._loaded:
            self._load()
        super().showPopup()

    def _load(self):
        current = self.currentData()
        self._filling = True
        self.clear()
        if self._config.get("AllowNull", True):
            self.addItem(tr("(no selection)"), None)
        for key, name in _relation_rows(self._config):
            self.addItem(name or str(key), key)
        self._loaded = True
        index = self.findData(current)
        if index < 0 and not _blank(current):
            self.addItem(str(current), current)
            index = self.count() - 1
        self.setCurrentIndex(index)
        self._filling = False

    def _picked(self, _index):
        if self._filling:
            return
        key = self.currentData()
        self._cleared = _blank(key)
        self._edit.setText("" if self._cleared else str(key))


def _place_relation_box(edit, box):
    """Put ``box`` where ``edit`` is. ``edit`` stays in the form and holds the key."""
    parent = edit.parentWidget()
    while parent is not None:
        layout = parent.layout()
        if layout is not None and layout.indexOf(edit) != -1:
            layout.replaceWidget(edit, box)
            edit.hide()
            return True
        parent = parent.parentWidget()
    return False


def layer_is_checked(layer):
    """True when the layer's box is checked, and every group above it too."""
    root = QgsProject.instance().layerTreeRoot()
    node = root.findLayer(layer.id())
    if node is None:
        return False
    while node is not None and node.parent() is not None:
        if not node.itemVisibilityChecked():
            return False
        node = node.parent()
    return True


class _EditOnClick(QObject):
    """A press on the pane's fields starts editing when the layer is read-only.

    QGIS disables those widgets, so they would never see the click. The
    filter sits on the form's own widgets: an application-wide filter ran
    this Python code on every mouse move and every paint in QGIS.
    """

    def __init__(self, pane):
        super().__init__(pane)
        self.pane = pane
        self.watched = []
        # Disabled fields never receive the click; the scroll viewport does.
        pane.scroll.viewport().installEventFilter(self)

    def watch(self, form):
        """Also watch containers inside the form. They get the click when a field is disabled and they themselves are enabled."""
        self.unwatch()
        if form is None or sip.isdeleted(form):
            return
        widgets = [form] + form.findChildren(QWidget)
        for widget in widgets:
            widget.installEventFilter(self)
        self.watched = widgets

    def unwatch(self):
        for widget in self.watched:
            if not sip.isdeleted(widget):
                widget.removeEventFilter(self)
        self.watched = []

    def eventFilter(self, watched, event):  # noqa: N802 (Qt API name)
        if event.type() == QEvent.Type.MouseButtonPress:
            self.pane.pressed_in(watched)
        return False

    def stop(self):
        self.unwatch()
        view = self.pane.scroll.viewport()
        if view is not None and not sip.isdeleted(view):
            view.removeEventFilter(self)


class AttributesPane(QDockWidget):
    """The Attributes dock widget."""

    def __init__(self, iface):
        super().__init__(tr("Attributes"), iface.mainWindow())
        self.setObjectName(OBJECT_NAME)
        self.iface = iface
        self.canvas = iface.mapCanvas()
        self.layers = []       # layers whose selectionChanged is connected
        self.form = None
        self.form_layer = None
        self.form_fid = None
        self._relation_boxes = {}
        self._form_pending = False
        self._opening = False  # a select tool / dialog made the selection
        self._dirty = False    # selection changed while the pane was hidden

        body = QWidget()
        box = QVBoxLayout(body)
        box.setContentsMargins(4, 4, 4, 4)
        box.setSpacing(4)

        bar = QHBoxLayout()
        bar.setSpacing(2)
        self.zoom_button = self._tool("zoom_selected", tr("Zoom to"),
                                      self.zoom_to)
        self.flash_button = self._tool("identify", tr("Flash"), self.flash)
        self.unselect_button = self._tool(
            "clear_selection", tr("Remove from selection"), self.unselect)
        self.table_button = self._tool(
            "attribute_table", tr("Open the attribute table (selected)"),
            self.open_table)
        for button in (self.zoom_button, self.flash_button,
                       self.unselect_button, self.table_button):
            bar.addWidget(button)
        bar.addStretch(1)
        self.auto = QCheckBox(tr("Auto Apply"))
        self.auto.setToolTip(tr("Write each change to the layer right away; "
                                "a click in the fields starts editing"))
        self.auto.setChecked(QgsSettings().value(AUTO_KEY, True, type=bool))
        self.auto.toggled.connect(self._auto_toggled)
        bar.addWidget(self.auto)
        self.apply_button = QToolButton(text=tr("Apply"))
        self.apply_button.clicked.connect(self.apply)
        bar.addWidget(self.apply_button)
        self.discard_button = QToolButton(text=tr("Discard pending values"))
        self.discard_button.setToolTip(tr("Reload from the layer. Previously applied layer edits are kept."))
        self.discard_button.clicked.connect(self._discard_pending)
        self.discard_button.hide()
        bar.addWidget(self.discard_button)
        box.addLayout(bar)

        self.splitter = QSplitter(Qt.Orientation.Vertical)
        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.setRootIsDecorated(True)
        self.tree.currentItemChanged.connect(self._item_changed)
        self.splitter.addWidget(self.tree)
        self.scroll = QScrollArea(widgetResizable=True)
        self.scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self.splitter.addWidget(self.scroll)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 3)
        box.addWidget(self.splitter, 1)

        self.hint = QLabel(objectName="WorkspaceAttributesHint")
        self.hint.setWordWrap(True)
        box.addWidget(self.hint)
        self.setWidget(body)
        self.visibilityChanged.connect(
            lambda shown: shown and self._dirty and self.refresh())

        self.save_timer = QTimer(self, singleShot=True, interval=SAVE_DELAY)
        self.save_timer.timeout.connect(self.apply)
        self.refresh_timer = QTimer(self, singleShot=True, interval=80)
        self.refresh_timer.timeout.connect(self.refresh)
        self.click_filter = _EditOnClick(self)

        project = QgsProject.instance()
        project.layersAdded.connect(self._watch)
        project.layersWillBeRemoved.connect(self._unwatch)
        project.layerTreeRoot().visibilityChanged.connect(self._map_changed)
        self._watch(project.mapLayers().values())
        self._auto_toggled(self.auto.isChecked())
        self.refresh()

    # ------------------------------------------------------------ helpers
    def _tool(self, icon, tip, slot):
        button = QToolButton(autoRaise=True, toolTip=tip)
        button.setIcon(pro_icon(icon))
        button.clicked.connect(slot)
        return button

    def _watch(self, layers):
        for layer in layers:
            if isinstance(layer, QgsVectorLayer) and layer not in self.layers:
                layer.selectionChanged.connect(self._selection_changed)
                self.layers.append(layer)

    def _unwatch(self, layer_ids):
        for layer in list(self.layers):
            if sip.isdeleted(layer) or layer.id() in layer_ids:
                self._disconnect(layer)
                self.layers.remove(layer)
        if self.form_layer is not None and (
                sip.isdeleted(self.form_layer)
                or self.form_layer.id() in layer_ids):
            self._clear_form()
        self.refresh_timer.start()

    def _disconnect(self, layer):
        if sip.isdeleted(layer):
            return
        try:
            layer.selectionChanged.disconnect(self._selection_changed)
        except (TypeError, RuntimeError) as err:
            QgsMessageLog.logMessage(
                f"attributes_pane._disconnect: selectionChanged was already disconnected: {err!r}",
                "Keystone", Qgis.MessageLevel.Info)

    def stop(self):
        """Disconnect everything (the pane is being removed)."""
        self.save_timer.stop()
        self.apply()
        self.click_filter.stop()
        project = QgsProject.instance()
        for signal, slot in ((project.layersAdded, self._watch),
                             (project.layersWillBeRemoved, self._unwatch),
                             (project.layerTreeRoot().visibilityChanged, self._map_changed)):
            try:
                signal.disconnect(slot)
            except (TypeError, RuntimeError) as err:
                QgsMessageLog.logMessage(
                    f"attributes_pane.stop: a project signal was already disconnected: {err!r}",
                    "Keystone", Qgis.MessageLevel.Info)
        for layer in self.layers:
            self._disconnect(layer)
        self.layers = []
        self._clear_form()

    # ---------------------------------------------------------- selection
    def _selection_changed(self, *_):
        if not self.isVisible() and self._made_by_select_tool():
            self._opening = True
        self.refresh_timer.start()

    def _map_changed(self, *_):
        self.refresh_timer.start()

    def _made_by_select_tool(self):
        tool = self.canvas.mapTool()
        action = tool.action() if tool is not None else None
        if action is not None and action.objectName() in SELECT_TOOLS:
            return True
        window = QApplication.activeWindow()
        return (window is not None
                and window.metaObject().className() in SELECT_DIALOGS)

    def refresh(self):
        """Rebuild the list from the current selections."""
        if sip.isdeleted(self):
            return
        if not self.isVisible() and not self._opening:
            self._dirty = True   # rebuilt when the pane is shown
            return
        if not self.apply():
            return
        self._dirty = False
        keep = (self.form_layer, self.form_fid)
        self.tree.blockSignals(True)
        self.tree.clear()
        first = None
        target = None
        total = 0
        for layer in self.layers:
            if sip.isdeleted(layer) or layer.selectedFeatureCount() == 0:
                continue
            if not layer_is_checked(layer):
                continue
            count = layer.selectedFeatureCount()
            total += count
            node = QTreeWidgetItem([f"{layer.name()} ({count})"])
            node.setData(0, LAYER_ROLE, layer.id())
            node.setToolTip(0, tr("Click to edit all {} selected features "
                                  "of {} at once").format(count, layer.name()))
            self.tree.addTopLevelItem(node)
            expression = QgsExpression(layer.displayExpression())
            context = QgsExpressionContext(
                QgsExpressionContextUtils.globalProjectLayerScopes(layer))
            request = QgsFeatureRequest().setFilterFids(
                layer.selectedFeatureIds()[:MAX_LISTED])
            if not expression.needsGeometry():
                request.setFlags(QgsFeatureRequest.Flag.NoGeometry)
            indexes = [layer.fields().indexFromName(name)
                       for name in expression.referencedColumns()]
            request.setSubsetOfAttributes([i for i in indexes if i >= 0])
            for feature in layer.getFeatures(request):
                context.setFeature(feature)
                label = expression.evaluate(context)
                label = str(label) if label not in (None, "") else str(
                    feature.id())
                item = QTreeWidgetItem(node, [label])
                item.setData(0, LAYER_ROLE, layer.id())
                item.setData(0, FID_ROLE, feature.id())
                if first is None:
                    first = item
                if keep == (layer, feature.id()):
                    target = item
            if count > MAX_LISTED:
                more = QTreeWidgetItem(node, [tr("… {} more").format(
                    count - MAX_LISTED)])
                more.setFlags(Qt.ItemFlag.NoItemFlags)
            node.setExpanded(True)
        self.tree.blockSignals(False)
        if total == 0:
            self._clear_form()
            self.hint.setText(tr("Select features to see their attributes."))
        else:
            self.tree.setCurrentItem(target or first)
        for button in (self.zoom_button, self.flash_button,
                       self.unselect_button, self.table_button):
            button.setEnabled(total > 0)
        if self._opening and total:
            self._opening = False
            self.show()
            self.raise_()
        self._opening = False

    def _item_changed(self, current, previous):
        self.save_timer.stop()
        if not self.apply():
            self.tree.blockSignals(True)
            self.tree.setCurrentItem(previous)
            self.tree.blockSignals(False)
            return
        if current is None:
            self._clear_form()
            return
        layer = QgsProject.instance().mapLayer(current.data(0, LAYER_ROLE))
        if layer is None:
            self._clear_form()
            return
        fid = current.data(0, FID_ROLE)
        if fid is None:
            self._show_multi(layer)
        else:
            self._show_feature(layer, fid)

    # --------------------------------------------------------------- forms
    def _clear_form(self):
        self.discard_button.hide()
        self._form_pending = False
        self.click_filter.unwatch()
        if self.form is not None and not sip.isdeleted(self.form):
            self.form.deleteLater()
        self.form = None
        self.form_layer = None
        self.form_fid = None
        self._relation_boxes = {}
        self.scroll.takeWidget()

    def _context(self):
        context = QgsAttributeEditorContext()
        context.setVectorLayerTools(self.iface.vectorLayerTools())
        context.setMapCanvas(self.canvas)
        context.setMainMessageBar(self.iface.messageBar())
        return context

    def _new_form(self, layer, feature):
        saved = _text_lookups(layer)
        try:
            return QgsAttributeForm(layer, feature, self._context())
        finally:
            # Restoring the lookup widget notifies the form, which would
            # rebuild the combo we just avoided.
            layer.blockSignals(True)
            try:
                _restore_setups(layer, saved)
            finally:
                layer.blockSignals(False)

    def _show_relation_names(self, layer, feature):
        """Show each lookup as its label. The hidden text field keeps the key."""
        if self.form is None or sip.isdeleted(self.form) or self.form_fid is None:
            return
        added = False
        for index in range(layer.fields().count()):
            setup = layer.editorWidgetSetup(index)
            config = _lookup_config(setup)
            if config is None:
                continue
            field_name = layer.fields().at(index).name()
            edit = self.form.findChild(QLineEdit, field_name)
            if edit is None:
                continue
            key = feature[index]
            found = _one_relation(config, config.get("Key") or "", key)
            name = ""
            if found is not None:
                raw = found[config.get("Value")]
                name = "" if raw is None else str(raw)
            elif not _blank(key):
                name = str(key)
            box = self._relation_boxes.get(field_name)
            if box is None or sip.isdeleted(box):
                box = _RelationBox(config, edit)
                if not _place_relation_box(edit, box):
                    box.deleteLater()
                    continue
                self._relation_boxes[field_name] = box
                added = True
            box.show_current(key, name)
        if added:
            self.click_filter.watch(self.form)

    def _set_form(self, form, layer, fid):
        self._clear_form()
        form.hideButtonBox()
        self.form, self.form_layer, self.form_fid = form, layer, fid
        self.scroll.setWidget(form)
        self.click_filter.watch(form)
        self._update_hint()

    def _show_feature(self, layer, fid):
        feature = layer.getFeature(fid)
        form = self.form
        # Keep this form. Value-relation lists load when their dropdown opens.
        if (form is not None and not sip.isdeleted(form)
                and self.form_layer is layer and self.form_fid is not None
                and hasattr(form, "setFeature")):
            form.blockSignals(True)
            form.setFeature(feature)
            form.blockSignals(False)
            self.form_fid = fid
            self._show_relation_names(layer, feature)
            self._update_hint()
            return
        form = self._new_form(layer, feature)
        form.widgetValueChanged.connect(self._value_changed)
        self._set_form(form, layer, fid)
        self._show_relation_names(layer, feature)

    def _show_multi(self, layer):
        ids = layer.selectedFeatureIds()
        form = self.form
        if (form is not None and not sip.isdeleted(form)
                and self.form_layer is layer and self.form_fid is None
                and hasattr(form, "setMultiEditFeatureIds")):
            form.blockSignals(True)
            form.setMultiEditFeatureIds(ids)
            form.blockSignals(False)
            self._update_hint()
            return
        form = self._new_form(layer, layer.getFeature(ids[0]))
        form.setMode(QgsAttributeEditorContext.Mode.MultiEditMode)
        form.blockSignals(True)
        form.setMultiEditFeatureIds(ids)
        form.blockSignals(False)
        form.widgetValueChanged.connect(self._value_changed)
        self._set_form(form, layer, None)

    def _update_hint(self):
        layer = self.form_layer
        if layer is None:
            return
        if self.form_fid is None:
            text = tr(
                "Editing all selected features of {}. Changes are applied "
                "as you go; Save Edits writes them to the data."
            ).format(layer.name()) if self.auto.isChecked() else tr(
                "Editing all selected features of {}. Change a field, "
                "then Apply.").format(layer.name())
        elif layer.isEditable():
            text = tr("Changes are applied as you go; Save Edits writes "
                      "them to the data.") if self.auto.isChecked() else tr(
                "Press Apply to write your changes to the layer.")
        elif _layer_editable(layer):
            text = tr("Click a field to start editing {}.").format(
                layer.name())
        else:
            text = tr("{} cannot be edited.").format(layer.name())
        self.hint.setText(text)

    def pressed_in(self, widget):
        """Start editing when the fields of a read-only layer are clicked."""
        form, layer = self.form, self.form_layer
        if (form is None or layer is None or sip.isdeleted(form)
                or sip.isdeleted(layer) or layer.isEditable()
                or not self.auto.isChecked() or not _layer_editable(layer)):
            return
        inside = widget is form or form.isAncestorOf(widget)
        # A disabled field hands the click to the scroll viewport.
        over = (widget is self.scroll.viewport()
                and form.rect().contains(form.mapFromGlobal(QCursor.pos())))
        if inside or over:
            layer.startEditing()   # the form enables its widgets itself
            self.iface.setActiveLayer(layer)
            self._update_hint()

    def _value_changed(self, _attribute, _value, changed):
        # A layer-wide edit reports the change flag as false. The call is the edit.
        if not changed and self.form_fid is not None:
            return
        self._form_pending = True
        if self.auto.isChecked():
            self.save_timer.start()

    def _write_null_lookups(self):
        """(no selection) is an empty string in the text field. Store a null."""
        layer, fid = self.form_layer, self.form_fid
        if layer is None or fid is None or sip.isdeleted(layer):
            return
        feature = layer.getFeature(fid)
        if not feature.isValid():
            return
        for name, box in list(self._relation_boxes.items()):
            if box is None or sip.isdeleted(box) or not box._cleared:
                continue
            box._cleared = False
            index = layer.fields().lookupField(name)
            if index < 0 or feature.attribute(index) == NULL:
                continue
            layer.changeAttributeValue(fid, index, NULL)

    def apply(self):
        """Write the form's changes to the layer (edit buffer)."""
        form, layer = self.form, self.form_layer
        if (form is None or layer is None or sip.isdeleted(form)
                or sip.isdeleted(layer) or not layer.isEditable()):
            return True
        # Embedded QGIS forms can return True without saving when a hard constraint fails.
        blocked = self._form_pending and any(
            editor.isBlockingCommit() for editor in form.findChildren(QgsEditorWidgetWrapper))
        if blocked or not form.save():
            self.hint.setText(tr("Changes were not applied. Correct the highlighted values, "
                                 "then Apply, or discard the pending values before switching features."))
            self.discard_button.show()
            return False
        self._write_null_lookups()
        self.discard_button.hide()
        self._form_pending = False
        self._update_hint()
        layer.triggerRepaint()
        return True

    def _discard_pending(self):
        self.save_timer.stop()
        if self.form is not None and not sip.isdeleted(self.form):
            self.form.resetValues()
        self._clear_form()
        self.refresh()

    def _auto_toggled(self, on):
        QgsSettings().setValue(AUTO_KEY, on)
        self.apply_button.setVisible(not on)
        self._update_hint()

    # ------------------------------------------------------------- toolbar
    def _current(self):
        item = self.tree.currentItem()
        if item is None:
            return None, []
        layer = QgsProject.instance().mapLayer(item.data(0, LAYER_ROLE))
        if layer is None:
            return None, []
        fid = item.data(0, FID_ROLE)
        return layer, ([fid] if fid is not None
                       else layer.selectedFeatureIds())

    def zoom_to(self):
        layer, fids = self._current()
        if layer is not None and fids:
            self.canvas.zoomToFeatureIds(layer, fids)

    def flash(self):
        layer, fids = self._current()
        if layer is not None and fids:
            self.canvas.flashFeatureIds(layer, fids)

    def unselect(self):
        layer, fids = self._current()
        if layer is not None and fids:
            layer.deselect(fids)

    def open_table(self):
        layer, _ = self._current()
        if layer is None:
            return
        self.iface.setActiveLayer(layer)
        action = self.iface.mainWindow().findChild(
            QAction, "mActionOpenTableSelected")
        if action is not None:
            action.trigger()
        else:
            self.iface.showAttributeTable(layer)


def attributes_pane(iface, changes):
    """Create the Attributes pane, docked right and tabbed with the
    Catalog like Pro's; removed when the workspace is switched off."""
    win = iface.mainWindow()
    pane = AttributesPane(iface)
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
