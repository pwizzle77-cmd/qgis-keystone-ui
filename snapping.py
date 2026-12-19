"""Read and write the project snapping settings the sketch chip edits.

Vertex, edge, the tolerance in the project's own units, and, only when
the user changes it, whether every visible layer snaps or only the active
one. Map units and per-layer snapping are left as they are.
"""

from qgis.core import Qgis, QgsProject, QgsSnappingConfig, QgsTolerance, QgsUnitTypes

from .i18n import tr


def _flag(name):
    modern = getattr(getattr(Qgis, "SnappingType", None), name, None)
    if modern is not None:
        return modern
    return getattr(QgsSnappingConfig, name)


def _mode(all_layers):
    modes = getattr(Qgis, "SnappingMode", None)
    if modes is not None:
        return modes.AllLayers if all_layers else modes.ActiveLayer
    legacy = QgsSnappingConfig.SnappingMode
    return legacy.AllLayers if all_layers else legacy.ActiveLayer


def _named_units(modern, legacy):
    found = []
    unit = getattr(getattr(Qgis, "MapToolUnit", None), modern, None)
    if unit is not None:
        found.append(unit)
    unit = getattr(getattr(QgsTolerance, "UnitType", None), legacy, None)
    if unit is not None:
        found.append(unit)
    return tuple(found)


def is_pixel_tolerance(units):
    """True when ``units`` is a pixel tolerance on this QGIS version."""
    return units in _named_units("Pixels", "Pixels")


def unit_suffix(units):
    """Suffix for the tolerance box: pixels, layer units, or the map unit."""
    if units in _named_units("Pixels", "Pixels"):
        return tr(" px")
    if units in _named_units("Layer", "LayerUnits"):
        return tr(" layer units")
    try:
        name = QgsUnitTypes.toAbbreviatedString(
            QgsProject.instance().crs().mapUnits())
    except Exception:
        name = ""
    return f" {name}" if name else ""


def read_snap():
    """``(vertex, edge, tolerance, all_layers, units)``."""
    config = QgsProject.instance().snappingConfig()
    flags = config.typeFlag() if hasattr(config, "typeFlag") else config.type()
    vertex = bool(flags & _flag("Vertex"))
    edge = bool(flags & _flag("Segment"))
    all_layers = config.mode() == _mode(True)
    return (vertex, edge, float(config.tolerance()), all_layers,
            config.units())


def _flags(names):
    """A snapping-type flag. QGIS 4 rejects a plain int in setTypeFlag."""
    kind = type(_flag("Vertex"))
    flags = kind(0)
    for name in names:
        flags = kind(int(flags | _flag(name)))
    return flags


def apply_snap(vertex, edge, tolerance, all_layers=None):
    """Store the chip's choices. Snapping is turned on when either kind is set.

    ``all_layers`` None leaves the snapping mode alone, so a tolerance
    change does not replace per-layer snapping or map units.
    """
    config = QgsProject.instance().snappingConfig()
    names = []
    if vertex:
        names.append("Vertex")
    if edge:
        names.append("Segment")
    flags = _flags(names)
    if hasattr(config, "setTypeFlag"):
        config.setTypeFlag(flags)
    else:
        config.setType(flags)
    config.setTolerance(float(tolerance))
    if all_layers is not None:
        config.setMode(_mode(all_layers))
    config.setEnabled(bool(vertex or edge))
    QgsProject.instance().setSnappingConfig(config)
