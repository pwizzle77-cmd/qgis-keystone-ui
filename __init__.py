"""Keystone - an organized, ribbon-based workspace for QGIS.

Based on ArcSkin by EnviroSolutions (GPL-2.0-or-later).
"""


def classFactory(iface):  # noqa: N802 (QGIS API name)
    from .i18n import install_translator, remove_translator

    translator = install_translator()
    try:
        from .plugin import KeystonePlugin

        plugin = KeystonePlugin(iface)
    except Exception:
        remove_translator(translator)
        raise
    plugin._translator = translator
    return plugin
