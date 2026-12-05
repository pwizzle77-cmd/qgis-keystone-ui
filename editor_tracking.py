"""Fill empty editor-tracking fields when a feature is created or saved.

Only fields that already exist are touched, and only when they are empty
(created) or when the feature was changed (last edited). A layer with none
of these names is left alone.
"""

from qgis.core import Qgis, QgsMessageLog, QgsProject, QgsVectorLayer
from qgis.PyQt import sip
from qgis.PyQt.QtCore import QDate, QDateTime, QMetaType, Qt

from .util import tr

_ROLES = (
    ("created_user", ("created_user", "creator", "createdby")),
    ("created_date", ("created_date", "creationdate", "created_at")),
    ("edited_user", ("last_edited_user", "edited_user", "editor", "lasteditedby")),
    ("edited_date", ("last_edited_date", "edit_date", "edited_at", "lastediteddate")),
)
_CREATED = {"created_user", "created_date"}


def tracking_fields(layer):
    """``{role: field name}`` for the tracking fields this layer has."""
    by_lower = {field.name().lower(): field.name() for field in layer.fields()}
    found = {}
    for role, names in _ROLES:
        for name in names:
            if name in by_lower:
                found[role] = by_lower[name]
                break
    return found


def _user():
    import getpass
    try:
        return getpass.getuser()
    except Exception:  # noqa: BLE001 - a locked-down account
        return ""


def _value(field, role):
    kind = field.type()
    date_types = {QMetaType.Type.QDate}
    time_types = {QMetaType.Type.QDateTime}
    if kind in date_types:
        return QDate.currentDate()
    if kind in time_types:
        return QDateTime.currentDateTime()
    if role.endswith("user"):
        return _user()
    return QDateTime.currentDateTime().toString(Qt.DateFormat.ISODate)


def _empty(value):
    return value is None or str(value) in ("", "NULL")


def stamp(layer, fid, roles):
    """Write ``roles`` on ``fid``. Created fields are filled only when empty.
    Last-edited fields are always written. Returns True when a value changed."""
    fields = tracking_fields(layer)
    if not fields or not layer.isEditable() or sip.isdeleted(layer):
        return False
    feature = layer.getFeature(fid)
    if not feature.isValid():
        return False
    pending = {}
    for role in roles:
        name = fields.get(role)
        if not name:
            continue
        index = layer.fields().lookupField(name)
        if index < 0:
            continue
        if role in _CREATED and not _empty(feature.attribute(index)):
            continue
        pending[index] = _value(layer.fields().field(index), role)
    if not pending:
        return False
    # featureAdded and beforeCommitChanges can already be inside a command.
    nested = hasattr(layer, "isEditCommandActive") and layer.isEditCommandActive()
    if not nested:
        layer.beginEditCommand(tr("Editor tracking"))
    try:
        for index, value in pending.items():
            layer.changeAttributeValue(fid, index, value)
    finally:
        if not nested:
            layer.endEditCommand()
    return True


class EditorTracking:
    """Watches every vector layer until ``stop``."""

    def __init__(self):
        self._layers = {}
        self._dirty = {}    # layer -> feature ids the user changed
        self._added = {}    # layer -> feature ids added since the last save
        self._stamping = set()
        project = QgsProject.instance()
        self._project = project
        project.layersAdded.connect(self._watch)
        project.layersRemoved.connect(self._forget)
        self._watch(project.mapLayers().values())

    def stop(self):
        try:
            self._project.layersAdded.disconnect(self._watch)
            self._project.layersRemoved.disconnect(self._forget)
        except (TypeError, RuntimeError) as err:
            QgsMessageLog.logMessage(
                f"editor_tracking.stop: {err!r}", "Keystone", Qgis.MessageLevel.Info)
        for layer in list(self._layers):
            self._forget([layer])

    def _watch(self, layers):
        for layer in layers:
            if not isinstance(layer, QgsVectorLayer) or layer in self._layers:
                continue
            if not tracking_fields(layer):
                continue
            added = lambda fid, lyr=layer: self._added_feature(lyr, fid)
            commit = lambda lyr=layer: self._commit(lyr)
            mark = lambda *args, lyr=layer: self._mark(lyr, args[0] if args else None)
            done = lambda lyr=layer: self._clear(lyr)
            layer.featureAdded.connect(added)
            layer.beforeCommitChanges.connect(commit)
            layer.attributeValueChanged.connect(mark)
            layer.geometryChanged.connect(mark)
            after = getattr(layer, "afterCommitChanges", None)
            if after is not None:
                after.connect(done)
            self._layers[layer] = (added, commit, mark, done)
            self._dirty[layer] = set()
            self._added[layer] = set()

    def _forget(self, layers):
        # layersRemoved passes ids. stop() passes the layer objects.
        targets = []
        for item in layers:
            if isinstance(item, str):
                targets.extend(
                    layer for layer in list(self._layers)
                    if not sip.isdeleted(layer) and layer.id() == item)
            else:
                targets.append(item)
        for layer in targets:
            slots = self._layers.pop(layer, None)
            self._dirty.pop(layer, None)
            self._added.pop(layer, None)
            if slots is None or sip.isdeleted(layer):
                continue
            added, commit, mark, done = slots
            pairs = [
                (layer.featureAdded, added),
                (layer.beforeCommitChanges, commit),
                (layer.attributeValueChanged, mark),
                (layer.geometryChanged, mark),
            ]
            after = getattr(layer, "afterCommitChanges", None)
            if after is not None:
                pairs.append((after, done))
            for signal, slot in pairs:
                try:
                    signal.disconnect(slot)
                except (TypeError, RuntimeError):
                    pass

    def _mark(self, layer, fid):
        if fid is None or layer in self._stamping:
            return
        self._dirty.setdefault(layer, set()).add(fid)

    def _clear(self, layer):
        self._dirty[layer] = set()
        self._added[layer] = set()

    def _added_feature(self, layer, fid):
        self._added.setdefault(layer, set()).add(fid)
        if layer in self._stamping:
            return
        self._stamping.add(layer)
        try:
            stamp(layer, fid, ("created_user", "created_date",
                               "edited_user", "edited_date"))
        finally:
            self._stamping.discard(layer)

    def _commit(self, layer):
        # shortcut: reading the edit buffer or a custom property from this
        # signal crashes QGIS 4.4 after a date was written. Remembered ids
        # are used instead. Drop this when that signal can touch the layer.
        if layer in self._stamping:
            return
        fids = set(self._dirty.get(layer, ())) - set(self._added.get(layer, ()))
        if not fids:
            return
        self._stamping.add(layer)
        try:
            for fid in fids:
                stamp(layer, fid, ("edited_user", "edited_date"))
        finally:
            self._stamping.discard(layer)


def watch_editor_tracking(_iface, changes):
    tracker = EditorTracking()
    changes.add(tracker.stop)
    return tracker
