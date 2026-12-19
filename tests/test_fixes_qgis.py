"""Run with QGIS Python: unittest discover -s workspace_ribbon/tests -v."""
from pathlib import Path
import importlib.util
import shutil
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

plugin_root = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('keystone_under_test', plugin_root / '__init__.py',
                                            submodule_search_locations=[str(plugin_root)])
package = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = package
spec.loader.exec_module(package)
from qgis.core import QgsApplication, QgsCoordinateReferenceSystem, QgsEditorWidgetSetup, QgsFeature, QgsFieldConstraints, QgsGeometry, QgsPointXY, QgsPrintLayout
from qgis.core import QgsProject, QgsRectangle, QgsVectorLayer
from qgis.gui import QgsGui, QgsMapCanvas, QgsMessageBar
from qgis.PyQt import sip
from qgis.PyQt.QtGui import QAction, QFont
from qgis.PyQt.QtWidgets import (
    QDockWidget, QLineEdit, QMainWindow, QMenu, QToolBar, QToolButton,
    QVBoxLayout, QWidget,
)
from qgis.PyQt.QtTest import QTest
from keystone_under_test import attributes_pane as A, basemaps as B, coords, layouts as L, locate, modify_features, panes, ribbon
from keystone_under_test.util import Changes


class Form(QWidget):
    def __init__(self, saved):
        super().__init__()
        self.save = Mock(return_value=saved)
        self.hideButtonBox = Mock()
        self.resetValues = Mock()


class KeystoneFixesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QgsApplication.instance() or QgsApplication([], False)
        cls.app.initQgis()
        registry = QgsGui.editorWidgetRegistry()
        if not registry.factories():
            registry.initEditors()

    def setUp(self):
        self.project = QgsProject.instance()
        self.project.clear()
        self.win = QMainWindow()
        self.canvas = QgsMapCanvas(self.win)
        self.iface = Mock()
        self.iface.mainWindow.return_value = self.win
        self.iface.mapCanvas.return_value = self.canvas
        self.iface.messageBar.return_value = QgsMessageBar(self.win)
        self.iface.vectorLayerTools.return_value = None
        self.pane = None
        self.tmp = Path(__file__).resolve().parents[2] / '_scratch' / ('keystone-test-' + uuid4().hex)
        self.tmp.mkdir(parents=True)

    def tearDown(self):
        if self.pane is not None:
            self.pane._clear_form()
            self.pane.stop()
        self.project.clear()
        self.win.deleteLater()
        self.app.processEvents()
        self.assertEqual(self.tmp.parent, Path(__file__).resolve().parents[2] / '_scratch')
        self.assertTrue(self.tmp.name.startswith('keystone-test-'))
        shutil.rmtree(self.tmp)

    def layer(self, name='Features', field='name'):
        layer = QgsVectorLayer('Point?crs=EPSG:3857&field=%s:string' % field, name, 'memory')
        for i in range(2):
            feature = QgsFeature(layer.fields())
            feature[field] = 'before %d' % i
            feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(i, i)))
            layer.dataProvider().addFeatures([feature])
        self.project.addMapLayer(layer)
        return layer

    def attributes(self, saved=False):
        layer = self.layer()
        layer.startEditing()
        layer.selectAll()
        settings = Mock()
        settings.value.return_value = True
        with patch.object(A, 'QgsSettings', return_value=settings):
            self.pane = A.AttributesPane(self.iface)
        self.win.show()
        self.pane.show()
        self.pane.refresh()
        node = self.pane.tree.topLevelItem(0)
        self.pane.tree.setCurrentItem(node.child(0))
        form = Form(saved)
        self.pane._set_form(form, layer, node.child(0).data(0, A.FID_ROLE))
        return layer, form, node

    def test_failed_save_keeps_form_and_restores_tree_selection(self):
        layer, form, node = self.attributes()
        original = node.child(0)
        self.pane.tree.setCurrentItem(node.child(1))
        self.assertIs(self.pane.form, form)
        self.assertIs(self.pane.tree.currentItem(), original)
        self.assertIn('not applied', self.pane.hint.text())
        self.assertFalse(self.pane.discard_button.isHidden())
        self.assertFalse(layer.isModified())

    def test_failed_save_also_blocks_selection_list_refresh(self):
        _, form, node = self.attributes()
        self.pane.refresh()
        self.assertIs(self.pane.form, form)
        self.assertIs(self.pane.tree.topLevelItem(0), node)

    def test_correcting_failed_save_allows_switching_features(self):
        _, form, node = self.attributes()
        self.assertFalse(self.pane.apply())
        form.save.return_value = True
        self.pane.tree.setCurrentItem(node.child(1))
        self.assertIsNot(self.pane.form, form)
        self.assertEqual(self.pane.form_fid, node.child(1).data(0, A.FID_ROLE))
        self.assertTrue(self.pane.discard_button.isHidden())

    def test_discard_reloads_values_without_discarding_layer_edits(self):
        layer, form, _ = self.attributes()
        other = next(fid for fid in layer.selectedFeatureIds() if fid != self.pane.form_fid)
        layer.changeAttributeValue(other, 0, 'already applied')
        self.assertFalse(self.pane.apply())
        self.pane.discard_button.click()
        self.assertIsNot(self.pane.form, form)
        self.assertEqual(layer.getFeature(other)['name'], 'already applied')
        self.assertTrue(layer.isModified())

    def test_real_qgis_hard_constraint_failure_is_retained(self):
        layer, _, node = self.attributes(True)
        layer.setConstraintExpression(0, "\"name\" <> 'invalid'", 'Use a different name')
        layer.setFieldConstraint(0, QgsFieldConstraints.ConstraintExpression, QgsFieldConstraints.ConstraintStrengthHard)
        fid = node.child(0).data(0, A.FID_ROLE)
        self.pane._show_feature(layer, fid)
        native_form = self.pane.form
        editor = native_form.findChild(QLineEdit, 'name')
        editor.selectAll()
        QTest.keyClicks(editor, 'invalid')
        self.assertFalse(self.pane.apply())
        self.assertIs(self.pane.form, native_form)
        self.assertIsNotNone(layer.getFeature(fid)['name'])
        editor.selectAll()
        QTest.keyClicks(editor, 'valid')
        self.assertTrue(self.pane.apply())
        self.assertEqual(layer.getFeature(fid)['name'], 'valid')

    def test_unchecked_layers_are_left_out_of_the_attribute_list(self):
        shown = self.layer('Shown')
        hidden = self.layer('Hidden')
        shown.selectAll()
        hidden.selectAll()
        self.project.layerTreeRoot().findLayer(hidden.id()).setItemVisibilityChecked(False)
        settings = Mock()
        settings.value.return_value = True
        with patch.object(A, 'QgsSettings', return_value=settings):
            self.pane = A.AttributesPane(self.iface)
        self.win.show()
        self.pane.show()
        self.pane.refresh()
        names = [self.pane.tree.topLevelItem(i).text(0)
                 for i in range(self.pane.tree.topLevelItemCount())]
        self.assertTrue(any(name.startswith('Shown') for name in names), names)
        self.assertFalse(any(name.startswith('Hidden') for name in names), names)

    def test_the_next_feature_reuses_the_open_form(self):
        layer = self.layer()
        fids = [feature.id() for feature in layer.getFeatures()]
        settings = Mock()
        settings.value.return_value = True
        with patch.object(A, 'QgsSettings', return_value=settings):
            self.pane = A.AttributesPane(self.iface)
        self.pane._show_feature(layer, fids[0])
        form = self.pane.form
        self.pane._show_feature(layer, fids[1])
        self.assertIs(self.pane.form, form)
        self.assertEqual(self.pane.form_fid, fids[1])
        self.assertEqual(form.feature().id(), fids[1])

    def test_a_record_dropdown_shows_the_name_and_loads_the_list_on_open(self):
        from qgis.PyQt.QtWidgets import QComboBox, QLineEdit
        records = QgsVectorLayer(
            'None?field=GlobalID:string&field=Name:string', 'Records', 'memory')
        self.assertTrue(records.isValid(), records.error().message())
        for key, name in (('aaa', 'Deed A'), ('bbb', 'Deed B'), ('ccc', 'Deed C')):
            feature = QgsFeature(records.fields())
            feature['GlobalID'] = key
            feature['Name'] = name
            records.dataProvider().addFeatures([feature])
        self.project.addMapLayer(records)
        layer = QgsVectorLayer(
            'Point?crs=EPSG:3857&field=name:string&field=CreatedByRecord:string',
            'Parcels', 'memory')
        for key, name in (('aaa', 'one'), ('bbb', 'two')):
            feature = QgsFeature(layer.fields())
            feature['name'] = name
            feature['CreatedByRecord'] = key
            feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(0, 0)))
            layer.dataProvider().addFeatures([feature])
        self.project.addMapLayer(layer)
        index = layer.fields().indexOf('CreatedByRecord')
        layer.setEditorWidgetSetup(index, QgsEditorWidgetSetup('ValueRelation', {
            'Layer': records.id(), 'Key': 'GlobalID', 'Value': 'Name',
            'AllowNull': True, 'OrderByValue': True}))
        layer.startEditing()
        fids = {feature['name']: feature.id() for feature in layer.getFeatures()}
        settings = Mock()
        settings.value.return_value = True
        with patch.object(A, 'QgsSettings', return_value=settings):
            self.pane = A.AttributesPane(self.iface)
        self.win.show()
        self.pane.show()
        self.pane._show_feature(layer, fids['one'])
        form = self.pane.form
        box = self.pane._relation_boxes['CreatedByRecord']
        edit = form.findChild(QLineEdit, 'CreatedByRecord')
        self.assertIsInstance(box, QComboBox)
        self.assertEqual(box.currentText(), 'Deed A')
        self.assertEqual(box.count(), 1)
        self.assertEqual(edit.text(), 'aaa')
        self.assertTrue(edit.isHidden())
        self.assertEqual(layer.editorWidgetSetup(index).type(), 'ValueRelation')
        self.assertNotIn((records.id(), 'GlobalID', 'Name'), A._RELATION_ROWS)
        self.pane._show_feature(layer, fids['two'])
        self.assertIs(self.pane.form, form)
        self.assertEqual(box.currentText(), 'Deed B')
        self.assertEqual(box.count(), 1)
        self.assertEqual(edit.text(), 'bbb')
        box.showPopup()
        box.hidePopup()
        self.assertGreaterEqual(box.count(), 3)
        box.setCurrentText('Deed C')
        self.assertEqual(edit.text(), 'ccc')
        self.assertTrue(self.pane.apply())
        self.assertEqual(layer.getFeature(fids['two'])['CreatedByRecord'], 'ccc')
        box.setCurrentIndex(0)
        self.assertTrue(box._cleared)
        self.assertTrue(self.pane.apply())
        from qgis.core import NULL
        self.assertEqual(layer.getFeature(fids['two'])['CreatedByRecord'], NULL)

    def test_multi_edit_writes_every_selected_feature(self):
        from qgis.PyQt.QtWidgets import QLineEdit
        layer = self.layer()
        layer.startEditing()
        layer.selectAll()
        settings = Mock()
        settings.value.return_value = True
        with patch.object(A, 'QgsSettings', return_value=settings):
            self.pane = A.AttributesPane(self.iface)
        self.win.show()
        self.pane.show()
        self.pane.refresh()
        self.pane.tree.setCurrentItem(self.pane.tree.topLevelItem(0))
        self.assertIsNone(self.pane.form_fid)
        edit = self.pane.form.findChild(QLineEdit, 'name')
        self.assertIsNotNone(edit)
        edit.setText('both')
        self.assertTrue(self.pane.apply())
        self.assertEqual(
            [feature['name'] for feature in layer.getFeatures()],
            ['both', 'both'])
        self.pane.save_timer.stop()
        self.pane._value_changed('name', 'again', False)
        self.assertTrue(self.pane.save_timer.isActive())

    def test_a_relation_reference_uses_the_same_dropdown(self):
        from qgis.core import QgsRelation
        from qgis.PyQt.QtWidgets import QComboBox
        owners = QgsVectorLayer(
            'None?field=id:integer&field=name:string', 'Owners', 'memory')
        for key, name in ((1, 'Ada'), (2, 'Bea')):
            feature = QgsFeature(owners.fields())
            feature.setAttributes([key, name])
            owners.dataProvider().addFeatures([feature])
        owners.setDisplayExpression('"name"')
        self.project.addMapLayer(owners)
        layer = QgsVectorLayer(
            'Point?crs=EPSG:3857&field=owner_id:integer', 'Parcels', 'memory')
        feature = QgsFeature(layer.fields())
        feature.setAttributes([1])
        feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(0, 0)))
        layer.dataProvider().addFeatures([feature])
        self.project.addMapLayer(layer)
        relation = QgsRelation()
        relation.setId('owners')
        relation.setName('owners')
        relation.setReferencingLayer(layer.id())
        relation.setReferencedLayer(owners.id())
        relation.addFieldPair('owner_id', 'id')
        self.project.relationManager().addRelation(relation)
        layer.setEditorWidgetSetup(0, QgsEditorWidgetSetup('RelationReference', {
            'Relation': relation.id(), 'AllowNULL': True}))
        layer.startEditing()
        settings = Mock()
        settings.value.return_value = True
        with patch.object(A, 'QgsSettings', return_value=settings):
            self.pane = A.AttributesPane(self.iface)
        self.win.show()
        self.pane.show()
        fid = next(layer.getFeatures()).id()
        self.pane._show_feature(layer, fid)
        box = self.pane._relation_boxes['owner_id']
        self.assertIsInstance(box, QComboBox)
        self.assertEqual(box.currentText(), 'Ada')

    def test_the_selection_chip_skips_a_layer_with_no_spatial_index(self):
        from qgis.PyQt.QtCore import QPoint
        from qgis.core import Qgis
        from keystone_under_test import explore
        near = self.layer('Near', 'pin')
        self.canvas.setDestinationCrs(near.crs())
        self.canvas.setLayers([near])
        self.canvas.setExtent(QgsRectangle(-5, -5, 5, 5))
        self.canvas.resize(400, 300)
        self.win.show()
        self.app.processEvents()
        pixel = self.canvas.getCoordinateTransform().transform(QgsPointXY(0, 0))
        point = QPoint(int(pixel.x()), int(pixel.y()))
        hits = explore.features_at(self.canvas, point, indexed_only=True)
        if near.hasSpatialIndex() == Qgis.SpatialIndexPresence.NotPresent:
            self.assertFalse(hits)
        else:
            self.assertTrue(hits)

    def test_existing_invalid_value_does_not_trap_a_user_who_has_not_edited_it(self):
        layer, _, node = self.attributes(True)
        fid = node.child(0).data(0, A.FID_ROLE)
        layer.changeAttributeValue(fid, 0, 'invalid')
        layer.setConstraintExpression(0, "\"name\" <> 'invalid'", 'Use a different name')
        layer.setFieldConstraint(0, QgsFieldConstraints.ConstraintExpression, QgsFieldConstraints.ConstraintStrengthHard)
        self.pane._show_feature(layer, fid)
        self.assertTrue(self.pane.apply())
        self.pane.tree.setCurrentItem(node.child(1))
        self.assertEqual(self.pane.form_fid, node.child(1).data(0, A.FID_ROLE))

    def test_failed_basemap_replacement_keeps_previous_layer(self):
        old = self.layer('Old basemap')
        old.setCustomProperty(B.MARKER, True)
        old_id = old.id()
        with patch.object(B, 'QgsRasterLayer', return_value=SimpleNamespace(isValid=lambda: False)):
            B.set_basemap(self.iface, 'Unavailable', 'invalid', '')
        self.assertIs(self.project.mapLayer(old_id), old)

    def test_basemap_extent_stays_on_the_current_map(self):
        self.project.setCrs(QgsCoordinateReferenceSystem('EPSG:2238'))
        self.canvas.setDestinationCrs(self.project.crs())
        self.canvas.setExtent(QgsRectangle(2487615, 258361, 2666950, 588562))
        replacement = QgsVectorLayer('Point?crs=EPSG:3857', 'OpenStreetMap', 'memory')
        replacement.setExtent(QgsRectangle(-20037508, -20037508, 20037508, 20037508))
        with patch.object(B, 'QgsRasterLayer', return_value=replacement):
            B.set_basemap(self.iface, 'OpenStreetMap', 'synthetic', 'credits')
        width = replacement.extent().width()
        self.assertGreater(width, 1000)
        self.assertLess(width, 500000)

    def test_valid_basemap_replacement_removes_only_previous_basemaps(self):
        old = self.layer('Old basemap')
        old.setCustomProperty(B.OLD_MARKER, True)
        old_id = old.id()
        data = self.layer('Keep this data')
        replacement = QgsVectorLayer('Point?crs=EPSG:3857', 'New basemap', 'memory')
        with patch.object(B, 'QgsRasterLayer', return_value=replacement):
            B.set_basemap(self.iface, 'New basemap', 'synthetic', 'Test attribution')
        self.assertIsNone(self.project.mapLayer(old_id))
        self.assertIs(self.project.mapLayer(data.id()), data)
        self.assertIs(self.project.mapLayer(replacement.id()), replacement)
        self.assertEqual(replacement.metadata().rights(), ['Test attribution'])

    def test_explicit_remove_basemap_still_works(self):
        old = self.layer('Old basemap')
        old.setCustomProperty(B.MARKER, True)
        old_id = old.id()
        B.set_basemap(self.iface, 'None', None, '')
        self.assertIsNone(self.project.mapLayer(old_id))

    def test_basemap_registration_failure_also_keeps_previous_layer(self):
        old = self.layer('Old basemap')
        old.setCustomProperty(B.MARKER, True)
        old_id = old.id()
        replacement = QgsVectorLayer('Point?crs=EPSG:3857', 'New basemap', 'memory')
        with patch.object(B, 'QgsRasterLayer', return_value=replacement), \
                patch.object(self.project, 'addMapLayer', return_value=None):
            B.set_basemap(self.iface, 'New basemap', 'synthetic', '')
        self.assertIs(self.project.mapLayer(old_id), old)

    def layouts(self, *names):
        layouts = []
        for name in names:
            layout = QgsPrintLayout(self.project)
            layout.initializeDefaults()
            layout.setName(name)
            self.project.layoutManager().addLayout(layout)
            layouts.append(layout)
        return layouts

    def export_all(self):
        menu = L.export_layouts_menu(self.iface, self.win)
        menu.aboutToShow.emit()
        menu.actions()[-1].trigger()

    def test_batch_names_are_unique_after_sanitizing_and_case_folding(self):
        layouts = self.layouts('Map:A', 'Map?A', 'MAP_A', 'Map_A (2)', 'CON', 'Map .')
        targets = L._pdf_targets(layouts, self.tmp)
        names = [path.name for _, path in targets]
        self.assertEqual(len(set(name.casefold() for name in names)), len(layouts))
        self.assertIn('_CON.pdf', names)
        self.assertTrue(all(path.parent == self.tmp for _, path in targets))
        self.assertEqual(L._safe('Map .'), 'Map')

    def test_export_cancel_preserves_existing_pdf_without_any_export(self):
        self.layouts('Map')
        path = self.tmp / 'Map.pdf'
        path.write_bytes(b'existing PDF')
        with patch.object(L.QFileDialog, 'getExistingDirectory', return_value=str(self.tmp)), \
                patch.object(L.QMessageBox, 'question', return_value=L.QMessageBox.StandardButton.No) as question, \
                patch.object(L, '_export_pdf') as export:
            self.export_all()
        export.assert_not_called()
        self.assertEqual(path.read_bytes(), b'existing PDF')
        self.assertEqual(question.call_args.args[-1], L.QMessageBox.StandardButton.No)

    def test_authorized_replace_and_colliding_layouts_get_distinct_targets(self):
        self.layouts('Map:A', 'Map?A')
        (self.tmp / 'Map_A.pdf').write_bytes(b'existing PDF')
        with patch.object(L.QFileDialog, 'getExistingDirectory', return_value=str(self.tmp)), \
                patch.object(L.QMessageBox, 'question', return_value=L.QMessageBox.StandardButton.Yes), \
                patch.object(L, '_export_pdf', return_value=True) as export:
            self.export_all()
        self.assertEqual(export.call_count, 2)
        self.assertEqual({Path(call.args[2]).name for call in export.call_args_list}, {'Map_A.pdf', 'Map_A (2).pdf'})

    def test_real_batch_export_writes_two_distinct_valid_pdf_files(self):
        self.layouts('Map:A', 'Map?A')
        with patch.object(L.QFileDialog, 'getExistingDirectory', return_value=str(self.tmp)), \
                patch.object(L.QMessageBox, 'question') as question:
            self.export_all()
        question.assert_not_called()
        self.assertEqual({path.name for path in self.tmp.iterdir()}, {'Map_A.pdf', 'Map_A (2).pdf'})
        for path in self.tmp.iterdir():
            self.assertTrue(path.read_bytes().startswith(b'%PDF-'))

    def test_generic_plugin_actions_keep_their_original_state_and_handler(self):
        bar = QToolBar('Any plugin', self.win)
        bar.setObjectName('ExamplePluginTools')
        action = QAction('Run tool', self.win)
        action.setCheckable(True)
        handler = Mock()
        action.triggered.connect(handler)
        bar.addAction(action)
        owner = SimpleNamespace(absorbed=set(), placed=[], changes=Changes())
        owner.mirror = lambda *args, **kwargs: ribbon.Ribbon.mirror(owner, *args, **kwargs)
        groups = ribbon.Ribbon.addin_groups(owner, [bar])
        button = groups[0][1][0][0]
        self.assertIs(button.defaultAction(), action)
        button.click()
        handler.assert_called_once()
        self.assertTrue(action.isChecked())
        action.setEnabled(False)
        self.assertFalse(button.isEnabled())
        self.assertIn('ExamplePluginTools', owner.absorbed)

    def test_core_specs_have_no_plugin_specific_actions_and_locate_uses_project_layers(self):
        self.assertNotIn('@plugin_tabs', [title for title, _ in ribbon.RIBBON])
        specs = [item[0] for _, groups in ribbon.RIBBON for _, items in groups for item in items]
        specs += [item[0] for _, items in modify_features.TOOLS for item in items]
        self.assertFalse(any('plugin:' in source or 'bar:' in source for source in specs))
        first = self.layer('First address layer', 'fulladdr')
        second = self.layer('Second address layer', 'fulladdr')
        self.assertEqual({layer.id() for layer, _ in locate._address_layers()}, {first.id(), second.id()})

    def test_a_click_skips_layers_the_caller_rejects_and_reads_the_label_field(self):
        from qgis.PyQt.QtCore import QPoint
        from keystone_under_test import explore
        near = self.layer('Near', 'pin')
        near.setDisplayExpression('"pin"')
        skipped = self.layer('Skipped', 'pin')
        self.canvas.setDestinationCrs(near.crs())
        self.canvas.setLayers([near, skipped])
        self.canvas.setExtent(QgsRectangle(-5, -5, 5, 5))
        self.canvas.resize(400, 300)
        self.win.show()
        self.app.processEvents()
        pixel = self.canvas.getCoordinateTransform().transform(QgsPointXY(0, 0))
        from keystone_under_test import selection_chip
        self.assertTrue(selection_chip._selectable(near))
        self.assertTrue(explore.features_at(
            self.canvas, QPoint(int(pixel.x()), int(pixel.y())),
            selection_chip._selectable))
        hits = explore.features_at(
            self.canvas, QPoint(int(pixel.x()), int(pixel.y())),
            lambda layer: layer.name() == 'Near')
        self.assertTrue(hits)
        self.assertTrue(all(layer.name() == 'Near' for layer, _f in hits))
        self.assertEqual(hits[0][1]['pin'], 'before 0')

    def test_parcel_search_matches_the_whole_number_before_a_piece_of_it(self):
        layer = QgsVectorLayer(
            'Polygon?crs=EPSG:3857&field=ParcelNumber:string', 'Parcels', 'memory')
        for number, x in (('25-3S-15-00213-001', 0), ('25-3S-15-00213-002', 10)):
            feature = QgsFeature(layer.fields())
            feature['ParcelNumber'] = number
            feature.setGeometry(QgsGeometry.fromPolygonXY([[
                QgsPointXY(x, 0), QgsPointXY(x + 5, 0), QgsPointXY(x + 5, 5),
                QgsPointXY(x, 5), QgsPointXY(x, 0)]]))
            layer.dataProvider().addFeatures([feature])
        self.project.addMapLayer(layer)
        pane = locate.LocatePane(self.iface)
        try:
            exact = pane.find_parcels('25-3S-15-00213-001')
            self.assertEqual(len(exact), 1)
            self.assertIn('25-3S-15-00213-001', exact[0][0])
            piece = pane.find_parcels('00213')
            self.assertEqual(len(piece), 2)
        finally:
            pane.stop()
            pane.deleteLater()

    def test_locate_selects_the_feature_it_opens(self):
        from qgis.PyQt.QtCore import Qt
        from qgis.PyQt.QtWidgets import QTreeWidgetItem
        layer = self.layer('Schools', 'name')
        layer.setDisplayExpression('"name"')
        feature = next(layer.getFeatures())
        pane = locate.LocatePane(self.iface)
        try:
            item = QTreeWidgetItem(['School'])
            item.setData(0, Qt.ItemDataRole.UserRole,
                         ('feature', layer.id(), [feature.id()]))
            pane.go_to(item)
            self.iface.setActiveLayer.assert_called_with(layer)
            self.assertEqual(layer.selectedFeatureIds(), [feature.id()])
        finally:
            pane.stop()
            pane.deleteLater()

    def test_selection_chip_lists_layer_names(self):
        from keystone_under_test import selection_chip as chip
        roads = self.layer('Roads')
        parcels = self.layer('Parcels', 'pin')
        parcels.setDisplayExpression('"pin"')
        road_hits = [(roads, feature) for feature in roads.getFeatures()]
        parcel = next(parcels.getFeatures())
        labels = chip.menu_labels(road_hits + [(parcels, parcel)])
        self.assertEqual(len(labels), 3)
        self.assertTrue(labels[0].startswith('Roads'))
        self.assertTrue(labels[1].startswith('Roads'))
        self.assertNotEqual(labels[0], labels[1])
        self.assertNotIn(roads.id(), labels[0])
        self.assertTrue(labels[2].startswith('Parcels'))
        self.assertNotEqual(labels[2], str(parcel.id()))

    def test_selection_chip_looks_up_on_the_next_turn(self):
        from qgis.PyQt.QtCore import QPoint
        from keystone_under_test import selection_chip as chip
        box = chip.SelectionChip(self.iface)
        calls = []
        box._clicked = lambda pos: calls.append((pos.x(), pos.y()))
        try:
            box._after_highlight(QPoint(3, 4))
            QTest.qWait(50)
            self.assertEqual(calls, [(3, 4)])
            with patch.object(self.canvas, "isDrawing", return_value=True):
                calls.clear()
                box._after_highlight(QPoint(5, 6))
                QTest.qWait(50)
                self.assertEqual(calls, [])
                self.canvas.mapCanvasRefreshed.emit()
                self.assertEqual(calls, [(5, 6)])
                calls.clear()
                box._after_highlight(QPoint(7, 8))
                QTest.qWait(chip.CHIP_WAIT + 80)
                self.assertEqual(calls, [(7, 8)])
        finally:
            box.stop()

    def test_click_search_skips_a_layer_extent_that_misses_the_box(self):
        from keystone_under_test import explore
        layer = self.layer()
        self.assertTrue(explore._misses(layer, QgsRectangle(100, 100, 110, 110)))
        self.assertFalse(explore._misses(layer, QgsRectangle(-1, -1, 2, 2)))
        empty = QgsVectorLayer("Point?crs=EPSG:3857", "Empty", "memory")
        self.assertFalse(explore._misses(empty, QgsRectangle(0, 0, 1, 1)))

    def test_save_all_repaints_the_saved_layer_and_one_joined_to_it(self):
        from qgis.core import QgsVectorLayerJoinInfo
        parcels = self.layer("Parcels")
        owners = self.layer("Owners")
        roads = self.layer("Roads")
        self.assertEqual(
            ribbon.layers_to_repaint([parcels], [parcels, owners, roads]),
            [parcels])
        info = QgsVectorLayerJoinInfo()
        info.setJoinLayer(parcels)
        info.setJoinFieldName("name")
        info.setTargetFieldName("name")
        info.setUsingMemoryCache(True)
        self.assertTrue(owners.addJoin(info))
        got = {layer.name() for layer in ribbon.layers_to_repaint(
            [parcels], [parcels, owners, roads])}
        self.assertEqual(got, {"Parcels", "Owners"})

    def test_attribute_table_dock_setting_turns_on_and_restores(self):
        from qgis.core import QgsSettings
        from keystone_under_test import docked_tables as tables
        settings = QgsSettings()
        before = {key: (settings.contains(key), settings.value(key))
                  for key in (tables.LEGACY_KEY, tables.DOCK_KEY)}
        docker = tables.TableDocker(self.iface)
        try:
            for key in (tables.LEGACY_KEY, tables.DOCK_KEY):
                self.assertEqual(settings.value(key, False, type=bool), True)
        finally:
            docker.stop()
        for key, (present, value) in before.items():
            self.assertEqual(settings.contains(key), present)
            if present:
                self.assertEqual(settings.value(key), value)

    def test_vector_layer_menu_starts_editing_and_the_vertex_tool(self):
        from qgis.core import QgsLayerTreeModel
        from qgis.gui import QgsLayerTreeView
        from keystone_under_test.contents_views import LayerMenuIcons
        layer = QgsVectorLayer(
            'Polygon?crs=EPSG:3857&field=name:string', 'Lots', 'memory')
        self.project.addMapLayer(layer)
        for name in (
                'mActionVertexToolActiveLayer', 'mActionMoveFeature',
                'mActionSplitFeatures', 'mActionReshapeFeatures'):
            action = QAction(self.win)
            action.setObjectName(name)
            action.setCheckable(True)
        view = QgsLayerTreeView(self.win)
        view.setModel(QgsLayerTreeModel(self.project.layerTreeRoot(), view))
        view.setCurrentLayer(layer)
        menu = QMenu()
        menu.addAction('Zoom')
        icons = LayerMenuIcons(view, Changes())
        try:
            icons.dress(menu)
            texts = [a.text() for a in menu.actions() if not a.isSeparator()]
            self.assertEqual(texts[0], 'Edit Vertices')
            self.assertIn('Move', texts)
            self.assertIn('Split', texts)
            self.assertIn('Reshape', texts)
            vertex = self.win.findChild(
                QAction, 'mActionVertexToolActiveLayer')
            hit = Mock()
            vertex.triggered.connect(hit)
            menu.actions()[0].trigger()
            self.assertTrue(layer.isEditable())
            hit.assert_called_once()
            point = self.layer('Points')
            view.setCurrentLayer(point)
            point_menu = QMenu()
            point_menu.addAction('Zoom')
            icons.dress(point_menu)
            point_texts = [a.text() for a in point_menu.actions()
                           if not a.isSeparator()]
            self.assertIn('Edit Vertices', point_texts)
            self.assertNotIn('Split', point_texts)
            self.assertNotIn('Reshape', point_texts)
        finally:
            icons.stop()
            view.deleteLater()

    def test_opening_right_release_does_not_run_the_top_layer_action(self):
        from qgis.PyQt.QtCore import QEvent, QPoint, QPointF, Qt
        from qgis.PyQt.QtGui import QMouseEvent
        from qgis.PyQt.QtWidgets import QApplication
        from qgis.core import QgsLayerTreeModel
        from qgis.gui import QgsLayerTreeView
        from keystone_under_test.contents_views import LayerMenuIcons
        layer = QgsVectorLayer(
            'Point?crs=EPSG:3857&field=name:string', 'Lots', 'memory')
        self.project.addMapLayer(layer)
        action = QAction(self.win)
        action.setObjectName('mActionVertexToolActiveLayer')
        view = QgsLayerTreeView(self.win)
        view.setModel(QgsLayerTreeModel(self.project.layerTreeRoot(), view))
        view.setCurrentLayer(layer)
        menu = QMenu()
        top = menu.addAction('Edit Vertices')
        menu.addAction('Zoom')
        hit = Mock()
        top.triggered.connect(hit)
        icons = LayerMenuIcons(view, Changes())
        hints = QApplication.styleHints()
        previous = hints.contextMenuTrigger()
        hints.setContextMenuTrigger(Qt.ContextMenuTrigger.Release)
        try:
            icons.dress(menu)
            menu.popup(QPoint(300, 200))
            self.app.processEvents()
            local = menu.actionGeometry(top).center()

            def mouse(kind, button):
                return QMouseEvent(
                    kind, QPointF(local), QPointF(menu.mapToGlobal(local)),
                    button,
                    button if kind != QEvent.Type.MouseButtonRelease
                    else Qt.MouseButton.NoButton,
                    Qt.KeyboardModifier.NoModifier)

            QApplication.sendEvent(menu, mouse(
                QEvent.Type.MouseMove, Qt.MouseButton.NoButton))
            QApplication.sendEvent(menu, mouse(
                QEvent.Type.MouseButtonRelease, Qt.MouseButton.RightButton))
            self.app.processEvents()
            hit.assert_not_called()
            self.assertTrue(menu.isVisible())
            QApplication.sendEvent(menu, mouse(
                QEvent.Type.MouseButtonPress, Qt.MouseButton.LeftButton))
            QApplication.sendEvent(menu, mouse(
                QEvent.Type.MouseButtonRelease, Qt.MouseButton.LeftButton))
            self.app.processEvents()
            hit.assert_called_once()
        finally:
            hints.setContextMenuTrigger(previous)
            menu.close()
            icons.stop()
            view.deleteLater()

    def _menu_iface(self, layer):
        self.iface.activeLayer.return_value = layer
        vertex = QAction('Vertices', self.win)
        vertex.setObjectName('mActionVertexTool')
        reshape = QAction('Reshape', self.win)
        reshape.setObjectName('mActionReshapeFeatures')
        toggle = QAction('Toggle', self.win)
        toggle.setObjectName('mActionToggleEditing')
        self.iface.actionVertexTool.return_value = vertex
        self.iface.actionReshapeFeatures.return_value = reshape
        self.iface.actionToggleEditing.return_value = toggle
        self.iface.openFeatureForm = Mock()
        return vertex, reshape, toggle

    def _polygon(self):
        layer = QgsVectorLayer(
            'Polygon?crs=EPSG:3857&field=name:string', 'Lots', 'memory')
        feature = QgsFeature(layer.fields())
        feature['name'] = 'A'
        feature.setGeometry(QgsGeometry.fromWkt(
            'POLYGON((0 0, 10 0, 10 10, 0 10, 0 0))'))
        layer.dataProvider().addFeatures([feature])
        feature = QgsFeature(layer.fields())
        feature['name'] = 'B'
        feature.setGeometry(QgsGeometry.fromWkt(
            'POLYGON((30 30, 40 30, 40 40, 30 40, 30 30))'))
        layer.dataProvider().addFeatures([feature])
        self.project.addMapLayer(layer)
        self.canvas.setDestinationCrs(QgsCoordinateReferenceSystem('EPSG:3857'))
        self.canvas.setExtent(QgsRectangle(-10, -10, 80, 80))
        self.canvas.setLayers([layer])
        return layer

    def test_parse_wkt_ewkt_and_wkb(self):
        from keystone_under_test import canvas_menu as menu
        geom, srid = menu.parse_geometry('POINT(1 2)')
        self.assertEqual(srid, None)
        self.assertAlmostEqual(geom.asPoint().x(), 1)
        self.assertAlmostEqual(geom.asPoint().y(), 2)
        geom, srid = menu.parse_geometry('SRID=4326;POINT(1 2)')
        self.assertEqual(srid, 4326)
        self.assertFalse(geom.isEmpty())
        raw = bytes(geom.asWkb())
        parsed, _srid = menu.parse_geometry(raw.hex())
        self.assertFalse(parsed.isEmpty())
        parsed, _srid = menu.parse_geometry('0x' + raw.hex())
        self.assertFalse(parsed.isEmpty())
        parsed, _srid = menu.parse_geometry('\\x' + raw.hex())
        self.assertFalse(parsed.isEmpty())
        import base64
        parsed, _srid = menu.parse_geometry(base64.b64encode(raw).decode())
        self.assertFalse(parsed.isEmpty())
        parsed, parsed_srid = menu.parse_geometry(raw)
        self.assertFalse(parsed.isEmpty())
        self.assertIsNone(parsed_srid)
        self.assertEqual(menu.parse_geometry('not a geometry'), (None, None))
        self.assertEqual(menu.parse_geometry(''), (None, None))

    def test_dms_without_hemisphere_letters_reads_latitude_first_only_for_locate(self):
        crs = QgsCoordinateReferenceSystem("EPSG:4326")
        # New York, DMS, no N/S/E/W letters: Locate must read it latitude
        # first (as Google Maps does); the status bar's own coordinate box
        # keeps reading the same text longitude first, matching what it shows.
        text = "40 42 46 -74 0 22"
        ny_lat_first = coords.parse_point(text, "dms", crs, lat_first=True)
        self.assertAlmostEqual(ny_lat_first.x(), -74.0061, places=3)
        self.assertAlmostEqual(ny_lat_first.y(), 40.7128, places=3)
        ny_lon_first = coords.parse_point(text, "dms", crs)
        self.assertAlmostEqual(ny_lon_first.x(), 40.7128, places=3)
        self.assertAlmostEqual(ny_lon_first.y(), -74.0061, places=3)
        # An explicit hemisphere letter always wins, whichever order it's in.
        lettered = coords.parse_point("40 42 46N 74 0 22W", "dms", crs)
        self.assertAlmostEqual(lettered.x(), -74.0061, places=3)
        self.assertAlmostEqual(lettered.y(), 40.7128, places=3)

    def test_format_and_parse_round_trip_every_coordinate_unit(self):
        # format_point() and parse_point() must be inverses for every unit,
        # so an ordering or band/column slip (as in the DMS swap above)
        # shows up here even where nothing else exercises that unit.
        crs = QgsCoordinateReferenceSystem("EPSG:4326")
        point = QgsPointXY(-74.0061, 40.7128)  # New York
        for unit in ("dd", "dms", "ddm", "mgrs", "usng", "utm"):
            text = coords.format_point(point, unit, crs)
            back = coords.parse_point(text, unit, crs)
            self.assertAlmostEqual(back.x(), point.x(), places=2,
                                   msg=f"{unit}: {text!r} -> {back.x()}")
            self.assertAlmostEqual(back.y(), point.y(), places=2,
                                   msg=f"{unit}: {text!r} -> {back.y()}")

    def test_coordinate_readout_reuses_one_transform(self):
        # The footer formats the pointer on every mouse move. The second
        # call must not build another transform, and a new project context
        # must not keep the old one.
        crs = QgsCoordinateReferenceSystem("EPSG:3857")
        point = QgsPointXY(-8238000, 4970000)
        coords._transforms.clear()
        with patch.object(coords, "QgsCoordinateTransform",
                          wraps=coords.QgsCoordinateTransform) as made:
            text = coords.format_point(point, "dd", crs)
            self.assertGreater(made.call_count, 0)
            built = made.call_count
            self.assertEqual(coords.format_point(point, "dd", crs), text)
            self.assertEqual(made.call_count, built)
            QgsProject.instance().transformContextChanged.emit()
            coords.format_point(point, "dd", crs)
            self.assertGreater(made.call_count, built)

    def test_quick_access_toolbar_can_be_customized_and_is_kept(self):
        from qgis.core import QgsSettings
        settings = QgsSettings()
        before = {key: (settings.contains(key), settings.value(key))
                  for key in (ribbon.QAT_EXTRA_KEY, ribbon.QAT_REMOVED_KEY)}
        settings.setValue(ribbon.QAT_EXTRA_KEY, "[]")
        settings.setValue(ribbon.QAT_REMOVED_KEY, "[]")
        try:
            self.assertEqual(ribbon.effective_quick_access(), ribbon.QUICK_ACCESS)
            # Add a tool that isn't a default: it lands at the end, kept in settings.
            ribbon._toggle_quick_access("mActionIdentify", add=True)
            self.assertEqual(ribbon.effective_quick_access(),
                             ribbon.QUICK_ACCESS + ["|", "mActionIdentify"])
            # Remove a default: it's gone, and no doubled-up separator is left behind.
            ribbon._toggle_quick_access("mActionUndo", add=False)
            after_remove = ribbon.effective_quick_access()
            self.assertNotIn("mActionUndo", after_remove)
            self.assertNotIn(["|", "|"], [after_remove[i:i + 2] for i in range(len(after_remove) - 1)])
            # Adding it back clears the removal, restoring its original place.
            ribbon._toggle_quick_access("mActionUndo", add=True)
            self.assertEqual(ribbon.effective_quick_access(),
                             ribbon.QUICK_ACCESS + ["|", "mActionIdentify"])
            ribbon._toggle_quick_access("mActionIdentify", add=False)
            self.assertEqual(ribbon.effective_quick_access(), ribbon.QUICK_ACCESS)
        finally:
            for key, (present, value) in before.items():
                settings.setValue(key, value) if present else settings.remove(key)

    def test_hit_prefers_the_selected_feature(self):
        from keystone_under_test import canvas_menu as menu
        layer = self._polygon()
        ids = [feature.id() for feature in layer.getFeatures()]
        near, far = [layer.getFeature(fid) for fid in ids]
        self.assertEqual(menu.choose_feature(layer, [near, far]).id(), near.id())
        layer.selectByIds([far.id()])
        self.assertEqual(menu.choose_feature(layer, [near, far]).id(), far.id())
        hits = menu.features_on_layer(
            self.canvas, layer, QgsPointXY(1, 1), radius=5)
        self.assertEqual([feature.id() for feature in hits], [near.id()])
        table = QgsVectorLayer('None?field=name:string', 'Table', 'memory')
        self.assertFalse(menu.has_geometry(table))

    def test_canvas_menu_edits_copies_and_pastes(self):
        from keystone_under_test import canvas_menu as menu
        from keystone_under_test.util import Changes
        layer = self._polygon()
        vertex, reshape, toggle = self._menu_iface(layer)
        hook = menu.CanvasMenu(self.iface)
        changes = Changes()
        changes.add(hook.stop)
        try:
            popup = QMenu()
            popup.addAction('Copy Coordinate')
            hook.dress(popup, SimpleNamespace(mapPoint=lambda: QgsPointXY(1, 1)))
            texts = [action.text() for action in popup.actions()
                     if not action.isSeparator()]
            self.assertEqual(texts[0], 'Start Editing')
            self.assertIn('Edit Attributes', texts)
            self.assertIn('Edit Vertices', texts)
            self.assertIn('Reshape Features', texts)
            self.assertIn('Copy to Scratch Layer', texts)
            self.assertIn('Paste Geometry', texts)
            self.assertEqual(texts[-1], 'Copy Coordinate')
            reshape_item = next(
                action for action in popup.actions()
                if action.text() == 'Reshape Features')
            self.assertTrue(reshape_item.isEnabled())
            edit_item = next(
                action for action in popup.actions()
                if action.text() == 'Edit Attributes')
            edit_item.trigger()
            self.iface.openFeatureForm.assert_called_once()
            vertex_item = next(
                action for action in popup.actions()
                if action.text() == 'Edit Vertices')
            vertex_hit = Mock()
            vertex.triggered.connect(vertex_hit)
            vertex_item.trigger()
            self.assertTrue(layer.isEditable())
            self.assertEqual(layer.selectedFeatureCount(), 1)
            vertex_hit.assert_called_once()
            toggle_hit = Mock()
            toggle.triggered.connect(toggle_hit)
            popup.actions()[0].trigger()
            toggle_hit.assert_called_once()

            layer.startEditing()
            toggle.setCheckable(True)
            toggle.setChecked(True)
            stop_menu = QMenu()
            hook.dress(stop_menu, SimpleNamespace(
                mapPoint=lambda: QgsPointXY(1, 1)))
            stop_item = next(
                action for action in stop_menu.actions()
                if action.text() == 'Stop Editing')
            stop_item.trigger()
            self.assertEqual(toggle_hit.call_count, 2)
            layer.rollBack()

            point = self.layer('Points')
            self.iface.activeLayer.return_value = point
            point_menu = QMenu()
            hook.dress(point_menu, SimpleNamespace(mapPoint=lambda: QgsPointXY(0, 0)))
            point_reshape = next(
                action for action in point_menu.actions()
                if action.text() == 'Reshape Features')
            self.assertFalse(point_reshape.isEnabled())
            self.assertIn('points', point_reshape.toolTip())

            table = QgsVectorLayer('None?field=name:string', 'Table', 'memory')
            self.project.addMapLayer(table)
            self.iface.activeLayer.return_value = table
            table_menu = QMenu()
            hook.dress(table_menu, SimpleNamespace(mapPoint=lambda: QgsPointXY(0, 0)))
            table_texts = [action.text() for action in table_menu.actions()
                           if not action.isSeparator()]
            self.assertEqual(table_texts, ['Paste Geometry'])

            self.iface.activeLayer.return_value = layer
            copied = menu.copy_to_scratch(
                self.project, layer, list(layer.getFeatures()))
            self.assertEqual(copied.featureCount(), 2)
            self.assertEqual(copied.fields().names(), ['name'])
            self.assertEqual(copied.providerType(), 'memory')
            pasted, fid = menu.paste_geometry(
                self.project, self.canvas, 'SRID=3857;POINT(4 4)', layer)
            self.assertIsNotNone(fid)
            self.assertEqual(pasted.geometryType(), point.geometryType())
            self.assertIn(pasted, self.project.mapLayers().values())
            again, _fid = menu.paste_geometry(
                self.project, self.canvas, 'POINT(6 6)', pasted)
            self.assertEqual(again.id(), pasted.id())
            self.assertEqual(pasted.featureCount(), 2)
            self.assertIsNone(menu.paste_geometry(
                self.project, self.canvas, 'nope', layer)[0])
            reshape_hit = Mock()
            reshape.triggered.connect(reshape_hit)
            reshape_item.trigger()
            reshape_hit.assert_called_once()
        finally:
            changes.undo()

    def test_symbology_pane_classifies_without_replacing_other_renderers(self):
        from qgis.core import (
            QgsCategorizedSymbolRenderer, QgsGraduatedSymbolRenderer,
            QgsRuleBasedRenderer, QgsFillSymbol,
        )
        from qgis.PyQt.QtGui import QColor
        from qgis.gui import QgsSymbolSelectorDialog
        from qgis.core import QgsStyle, QgsMarkerSymbol
        from keystone_under_test import symbology_pane as pane_module

        layer = QgsVectorLayer(
            'Point?crs=EPSG:3857&field=kind:string&field=n:integer',
            'Lots', 'memory')
        for index, kind in enumerate(('road', 'road', 'water')):
            feature = QgsFeature(layer.fields())
            feature['kind'] = kind
            feature['n'] = index * 5
            feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(index, index)))
            layer.dataProvider().addFeature(feature)
        self.project.addMapLayer(layer)

        symbol = QgsFillSymbol.createSimple({
            'color': '0,255,0,255', 'outline_color': '0,0,255,255',
            'outline_width': '0.4'})
        edited = pane_module.recolor(
            symbol, color=QColor('red'), outline=QColor('blue'), size=2)
        self.assertEqual(edited.symbolLayerCount(), symbol.symbolLayerCount())
        self.assertEqual(edited.color().name(), '#ff0000')
        self.assertEqual(edited.symbolLayer(0).strokeColor().name(), '#0000ff')
        self.assertAlmostEqual(edited.symbolLayer(0).strokeWidth(), 2)

        marker = QgsMarkerSymbol.createSimple({
            'name': 'circle', 'color': '0,0,0,255', 'size': '4',
            'outline_color': '0,0,0,255', 'outline_width': '0.4'})
        grown = pane_module.recolor(marker, size=9)
        self.assertAlmostEqual(grown.symbolLayer(0).size(), 9)

        rule = QgsRuleBasedRenderer(QgsRuleBasedRenderer.Rule(symbol.clone()))
        layer.setRenderer(rule)
        pane = pane_module.SymbologyPane(self.iface)
        try:
            pane.show_layer(layer)
            self.assertIsInstance(layer.renderer(), QgsRuleBasedRenderer)
            self.assertIn('does not edit', pane.note_page.text())

            # A dialog left on the window crashes project.clear in this QGIS.
            dialog = QgsSymbolSelectorDialog(
                marker.clone(), QgsStyle.defaultStyle(), layer, None)
            dialog.close()
            sip.delete(dialog)

            pane.primary.setCurrentIndex(pane.primary.findData('unique'))
            renderer = layer.renderer()
            self.assertIsInstance(renderer, QgsCategorizedSymbolRenderer)
            labels = [category.label() for category in renderer.categories()]
            self.assertIn('road', labels)
            self.assertIn('water', labels)
            self.assertNotIn('', labels)
            colors = {category.symbol().color().name()
                      for category in renderer.categories()}
            self.assertGreater(len(colors), 1)
            counts = [pane.table.item(row, 3).text()
                      for row in range(pane.table.rowCount())]
            self.assertIn('2', counts)
            self.assertIn('1', counts)

            pane.primary.setCurrentIndex(pane.primary.findData('graduated'))
            renderer = layer.renderer()
            self.assertIsInstance(renderer, QgsGraduatedSymbolRenderer)
            self.assertGreaterEqual(len(renderer.ranges()), 2)
            self.assertLessEqual(renderer.ranges()[0].lowerValue(), 0)
            self.assertGreaterEqual(renderer.ranges()[-1].upperValue(), 10)

            pane.primary.setCurrentIndex(pane.primary.findData('size'))
            renderer = layer.renderer()
            sizes = [class_range.symbol().size()
                     for class_range in renderer.ranges()]
            self.assertGreater(max(sizes), min(sizes))

            pane._undo_once()
            self.assertEqual(
                pane_module.kind_of(layer.renderer()), 'graduated')
        finally:
            pane.stop()
            pane.deleteLater()

    def test_class_color_keeps_size_and_outline(self):
        from qgis.PyQt.QtGui import QColor
        from qgis.core import QgsMarkerSymbol
        from keystone_under_test import symbology_pane as pane_module

        layer = QgsVectorLayer(
            'Point?crs=EPSG:3857&field=kind:string&field=n:integer',
            'Dots', 'memory')
        for index, kind in enumerate(('road', 'water')):
            feature = QgsFeature(layer.fields())
            feature['kind'] = kind
            feature['n'] = index * 5
            feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(index, index)))
            layer.dataProvider().addFeature(feature)
        marker = QgsMarkerSymbol.createSimple({
            'name': 'circle', 'color': '0,128,0,255', 'size': '8',
            'outline_color': '0,0,255,255', 'outline_width': '0.6'})
        renderer, _truncated = pane_module.unique_renderer(
            layer, 'kind', None, marker)
        classes = renderer.categories()
        sized = pane_module.recolor(classes[0].symbol(), size=11)
        outline = sized.symbolLayer(0).strokeColor().name()
        renderer.updateCategorySymbol(0, sized)
        painted = pane_module.paint_class(renderer, 0, QColor('red'))
        back = painted.categories()[0]
        symbol = back.symbol()
        self.assertEqual(symbol.color().name(), '#ff0000')
        self.assertAlmostEqual(symbol.symbolLayer(0).size(), 11)
        self.assertEqual(symbol.symbolLayer(0).strokeColor().name(), outline)

        sized_renderer = pane_module.graduated_renderer(
            layer, 'n', 3, 'EqualInterval', None, marker,
            size=True, min_size=4, max_size=18)
        before = sized_renderer.ranges()
        kept = [class_range.symbol().symbolLayer(0).size()
                for class_range in before]
        colored = pane_module.paint_size_color(sized_renderer, QColor('blue'))
        ranges = colored.ranges()
        self.assertEqual(
            [class_range.symbol().symbolLayer(0).size() for class_range in ranges],
            kept)
        self.assertEqual(ranges[0].symbol().color().name(), '#0000ff')
        self.assertEqual(ranges[-1].symbol().color().name(), '#0000ff')
        old_limit = pane_module.COUNT_LIMIT
        pane_module.COUNT_LIMIT = 1
        try:
            self.assertIsNone(pane_module.value_counts(layer, 'kind'))
            self.assertIn('skipped', pane_module.counts_note())
        finally:
            pane_module.COUNT_LIMIT = old_limit

    def test_symbol_classes_follow_unique_values_rules_and_ranges(self):
        from qgis.core import (
            NULL, QgsCategorizedSymbolRenderer, QgsGraduatedSymbolRenderer,
            QgsMarkerSymbol, QgsRendererCategory, QgsRendererRange,
            QgsRuleBasedRenderer,
        )
        from keystone_under_test.create_features import symbol_classes

        layer = QgsVectorLayer(
            'Point?crs=EPSG:3857&field=surfacetype:string&field=n:integer',
            'Roads', 'memory')
        symbol = QgsMarkerSymbol.createSimple(
            {'color': '255,0,0,255', 'size': '3', 'name': 'circle'})
        asphalt = QgsRendererCategory('Asphalt', symbol.clone(), 'Asphalt')
        blank = QgsRendererCategory(NULL, symbol.clone(), 'Blank')
        layer.setRenderer(QgsCategorizedSymbolRenderer(
            '"surfacetype"', [asphalt, blank]))
        classes = symbol_classes(layer)
        self.assertEqual([row[0] for row in classes], ['Asphalt'])
        self.assertEqual(classes[0][2], {'surfacetype': 'Asphalt'})

        root = QgsRuleBasedRenderer.Rule(symbol.clone())
        match = QgsRuleBasedRenderer.Rule(symbol.clone())
        match.setFilterExpression("\"surfacetype\" = 'Gravel'")
        match.setLabel('Gravel')
        other = QgsRuleBasedRenderer.Rule(symbol.clone())
        other.setFilterExpression('"surfacetype" IS NOT NULL')
        other.setLabel('rest')
        root.appendChild(match)
        root.appendChild(other)
        layer.setRenderer(QgsRuleBasedRenderer(root))
        classes = symbol_classes(layer)
        self.assertEqual([row[0] for row in classes], ['Gravel'])
        self.assertEqual(classes[0][2], {'surfacetype': 'Gravel'})

        band = QgsRendererRange(0, 10, symbol.clone(), 'low')
        layer.setRenderer(QgsGraduatedSymbolRenderer('n', [band]))
        classes = symbol_classes(layer)
        self.assertEqual(classes[0][0], 'low')
        self.assertEqual(classes[0][2], {})
        self.assertIn('left empty', classes[0][3])

    def test_create_features_waits_for_a_symbol_class(self):
        from qgis.core import QgsCategorizedSymbolRenderer, QgsMarkerSymbol, QgsRendererCategory
        from keystone_under_test.create_features import CreateFeaturesPane

        layer = QgsVectorLayer(
            'Point?crs=EPSG:3857&field=surfacetype:string&field=owner:string'
            '&field=globalid:string',
            'Roads', 'memory')
        symbol = QgsMarkerSymbol.createSimple(
            {'color': '0,128,0,255', 'size': '3', 'name': 'circle'})
        layer.setRenderer(QgsCategorizedSymbolRenderer('surfacetype', [
            QgsRendererCategory('Asphalt', symbol.clone(), 'Asphalt'),
            QgsRendererCategory('Gravel', symbol.clone(), 'Gravel'),
        ]))
        self.project.addMapLayer(layer)
        pane = CreateFeaturesPane(self.iface)
        try:
            self.win.show()
            pane.show()
            pane.refresh()
            self.assertEqual(pane.list.count(), 1)
            pane.list.setCurrentItem(pane.list.item(0))
            pane._layer_clicked(pane.list.currentItem())
            self.assertFalse(layer.isEditable())
            labels = [pane.types.item(i).text() for i in range(pane.types.count())]
            self.assertEqual(labels, ['Any', 'Asphalt', 'Gravel'])
            pane.types.setCurrentRow(labels.index('Asphalt'))
            pane._type_clicked(pane.types.currentItem())
            self.assertTrue(layer.isEditable())
            self.assertEqual(pane._active_presets.get('surfacetype'), 'Asphalt')
            self.assertIn('surfacetype', pane.hint.text())

            feature = QgsFeature(layer.fields())
            feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(1, 1)))
            feature['owner'] = 'kept'
            feature['globalid'] = 'abc'
            self.assertTrue(layer.addFeature(feature))
            pane._apply(layer, feature.id(),
                        {'surfacetype': 'Asphalt', 'owner': 'other'})
            saved = layer.getFeature(feature.id())
            self.assertEqual(saved['surfacetype'], 'Asphalt')
            self.assertEqual(saved['owner'], 'kept')
            self.assertNotIn('globalid', pane._last)
            self.assertTrue(pane.same.isEnabled())
            pane._same_as_last()
            self.assertEqual(pane._active_presets.get('owner'), 'kept')
            pane.refresh()
            self.assertEqual(pane.types.currentItem().text(), 'Asphalt')
            self.app.processEvents()
        finally:
            pane.stop()
            pane.deleteLater()
            self.app.processEvents()

    def test_editor_tracking_fills_empty_created_fields_and_edits_on_save(self):
        import getpass
        from keystone_under_test.editor_tracking import EditorTracking, tracking_fields

        layer = QgsVectorLayer(
            'Point?crs=EPSG:3857&field=name:string&field=created_user:string'
            '&field=created_date:date&field=last_edited_user:string'
            '&field=last_edited_date:string&field=editor_notes:string',
            'Tracked', 'memory')
        self.assertTrue(layer.isValid(), layer.error().message())
        found = tracking_fields(layer)
        self.assertEqual(found['created_user'], 'created_user')
        self.assertEqual(found['edited_user'], 'last_edited_user')
        self.assertNotIn('editor_notes', found.values())
        plain = self.layer()
        self.project.addMapLayer(layer)
        tracker = EditorTracking()
        try:
            self.assertNotIn(plain, tracker._layers)
            self.assertIn(layer, tracker._layers)
            layer.startEditing()
            kept = QgsFeature(layer.fields())
            kept.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(0, 0)))
            kept['name'] = 'kept'
            kept['created_user'] = 'already'
            self.assertTrue(layer.addFeature(kept))
            saved = layer.getFeature(kept.id())
            self.assertEqual(saved['created_user'], 'already')
            self.assertEqual(saved['last_edited_user'], getpass.getuser())
            self.assertTrue(saved['created_date'])
            self.assertTrue(layer.commitChanges(), layer.commitErrors())

            layer.startEditing()
            fid = next(feature.id() for feature in layer.getFeatures()
                       if feature['created_user'] == 'already')
            layer.changeAttributeValue(fid, layer.fields().lookupField('name'), 'renamed')
            self.assertTrue(layer.commitChanges(), layer.commitErrors())
            after = layer.getFeature(fid)
            self.assertEqual(after['created_user'], 'already')
            self.assertEqual(after['name'], 'renamed')
            self.assertEqual(after['last_edited_user'], getpass.getuser())
        finally:
            tracker.stop()

    def test_value_relation_names_drop_when_the_related_layer_changes(self):
        records = QgsVectorLayer(
            'None?field=GlobalID:string&field=Name:string', 'Records', 'memory')
        for key, name in (('aaa', 'Deed A'), ('bbb', 'Deed B')):
            feature = QgsFeature(records.fields())
            feature['GlobalID'] = key
            feature['Name'] = name
            records.dataProvider().addFeatures([feature])
        self.project.addMapLayer(records)
        config = {'Layer': records.id(), 'Key': 'GlobalID', 'Value': 'Name',
                  'OrderByValue': True}
        try:
            rows = A._relation_rows(config)
            self.assertEqual([name for _key, name in rows], ['Deed A', 'Deed B'])
            self.assertIn(records.id(), A._RELATION_WATCHED)
            records.startEditing()
            extra = QgsFeature(records.fields())
            extra['GlobalID'] = 'ddd'
            extra['Name'] = 'Deed D'
            self.assertTrue(records.addFeature(extra))
            self.assertNotIn((records.id(), 'GlobalID', 'Name'), A._RELATION_ROWS)
            again = [name for _key, name in A._relation_rows(config)]
            self.assertIn('Deed D', again)
            layer_id = records.id()
            self.project.removeMapLayer(layer_id)
            self.assertNotIn(layer_id, A._RELATION_WATCHED)
            self.assertFalse(any(key[0] == layer_id for key in A._RELATION_ROWS))
        finally:
            A._RELATION_ROWS.clear()

    def test_locate_can_search_past_the_current_map_and_remembers(self):
        import json
        from qgis.core import QgsSettings
        layer = QgsVectorLayer(
            'Point?crs=EPSG:3857&field=title:string', 'Places', 'memory')
        for x, name in ((0, 'Oak School'), (5000, 'Oak Hall')):
            feature = QgsFeature(layer.fields())
            feature['title'] = name
            feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(x, 0)))
            layer.dataProvider().addFeatures([feature])
        layer.setDisplayExpression('"title"')
        self.project.addMapLayer(layer)
        self.canvas.setDestinationCrs(QgsCoordinateReferenceSystem('EPSG:3857'))
        settings = QgsSettings()
        before = settings.value(locate.RECENT_KEY, None)
        pane = locate.LocatePane(self.iface)
        try:
            near = pane.find_in_other_layers('oak', QgsRectangle(-10, -10, 10, 10))
            whole = pane.find_in_other_layers('oak', None)
            self.assertEqual(sum(len(rows) for _name, rows in near), 1)
            self.assertEqual(sum(len(rows) for _name, rows in whole), 2)
            pane.search.setText('oak')
            pane.run()
            self.assertIn('current map', pane.status.text())
            self.assertIn('display field', pane.status.text())
            self.assertIn('whole project', pane.status.text())
            self.assertFalse(pane.whole.isHidden())
            recent = json.loads(settings.value(locate.RECENT_KEY))
            self.assertEqual(recent[0], 'oak')
        finally:
            pane.stop()
            pane.deleteLater()
            if before is None:
                settings.remove(locate.RECENT_KEY)
            else:
                settings.setValue(locate.RECENT_KEY, before)

    def test_a_click_reads_the_label_and_the_pop_up_reads_the_rest(self):
        from qgis.core import QgsUnsetAttributeValue
        from keystone_under_test.explore import complete_feature, hit_request
        from keystone_under_test.canvas_menu import copy_to_scratch
        layer = QgsVectorLayer(
            'Point?crs=EPSG:3857&field=name:string&field=owner:string',
            'Places', 'memory')
        feature = QgsFeature(layer.fields())
        feature.setAttributes(['School', 'Ada'])
        feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(0, 0)))
        layer.dataProvider().addFeatures([feature])
        layer.setDisplayExpression('"name"')
        self.project.addMapLayer(layer)
        # A memory layer still returns every field. A database click does not.
        thin = next(layer.getFeatures(hit_request(layer, QgsRectangle(-1, -1, 1, 1))))
        owner = layer.fields().indexOf('owner')
        thin.setAttribute(owner, QgsUnsetAttributeValue())
        self.assertTrue(thin.isUnsetValue(owner))
        self.assertEqual(thin['name'], 'School')
        self.assertEqual(complete_feature(layer, thin)['owner'], 'Ada')
        scratch = copy_to_scratch(self.project, layer, [thin])
        self.assertEqual(next(scratch.getFeatures())['owner'], 'Ada')

    def test_street_search_keeps_every_segment_of_a_listed_name(self):
        layer = QgsVectorLayer(
            'LineString?crs=EPSG:3857&field=fullname:string', 'Roads', 'memory')

        def add(name, x):
            feature = QgsFeature(layer.fields())
            feature.setAttributes([name])
            feature.setGeometry(QgsGeometry.fromPolylineXY(
                [QgsPointXY(x, 0), QgsPointXY(x + 1, 0)]))
            ok, added = layer.dataProvider().addFeatures([feature])
            self.assertTrue(ok)
            return added[0].id()

        alpha_1 = add('Alpha St', 0)
        add('Beta St', 10)
        alpha_2 = add('Alpha St', 20)
        self.project.addMapLayer(layer)
        pane = locate.LocatePane(self.iface)
        try:
            with patch.object(locate, 'MAX_RESULTS', 1):
                rows, truncated = pane._streets_in(layer, ['st'])
            self.assertTrue(truncated)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][0], 'Alpha St')
            self.assertCountEqual(rows[0][1][2], [alpha_1, alpha_2])
        finally:
            pane.stop()
            pane.deleteLater()

    def test_snapping_chip_stores_vertex_edge_and_tolerance(self):
        from keystone_under_test.snapping import apply_snap, read_snap
        apply_snap(True, True, 15, False)
        vertex, edge, tolerance, all_layers, _units = read_snap()
        self.assertTrue(vertex)
        self.assertTrue(edge)
        self.assertEqual(tolerance, 15)
        self.assertFalse(all_layers)
        apply_snap(False, True, 8, True)
        vertex, edge, tolerance, all_layers, _units = read_snap()
        self.assertFalse(vertex)
        self.assertTrue(edge)
        self.assertEqual(tolerance, 8)
        self.assertTrue(all_layers)

    def test_snapping_chip_keeps_map_units_and_per_layer_mode(self):
        from qgis.core import Qgis, QgsSnappingConfig
        from keystone_under_test.snapping import apply_snap
        config = QgsSnappingConfig()
        config.setTolerance(500)
        config.setUnits(Qgis.MapToolUnit.Project)
        config.setMode(Qgis.SnappingMode.AdvancedConfiguration)
        config.setEnabled(True)
        self.project.setSnappingConfig(config)
        apply_snap(True, False, 500, None)
        stored = self.project.snappingConfig()
        self.assertEqual(stored.units(), Qgis.MapToolUnit.Project)
        self.assertEqual(stored.mode(), Qgis.SnappingMode.AdvancedConfiguration)
        self.assertEqual(stored.tolerance(), 500)
        apply_snap(True, False, 500, True)
        self.assertEqual(self.project.snappingConfig().mode(),
                         Qgis.SnappingMode.AllLayers)

    def test_empty_sketch_is_the_only_right_click_the_menu_takes(self):
        from keystone_under_test.canvas_menu import _sketch_points

        class Empty:
            def captureCurve(self):
                return None

        class Curve:
            def numPoints(self):
                return 2

        class Drawing:
            def captureCurve(self):
                return Curve()

        self.assertEqual(_sketch_points(Empty()), 0)
        self.assertEqual(_sketch_points(Drawing()), 2)
        self.assertIsNone(_sketch_points(object()))

        class Started:
            """Curve copy is empty, but QGIS has already started the sketch."""

            def captureCurve(self):
                return None

            def size(self):
                return 0

            def isCapturing(self):
                return True

        class Counted:
            def size(self):
                return 2

        self.assertEqual(_sketch_points(Started()), 1)
        self.assertEqual(_sketch_points(Counted()), 2)

    def test_a_right_click_finishes_a_sketch_that_has_started(self):
        """Create Features keeps the right-click that finishes the sketch.

        That tool can report no vertices while the drawing is on screen.
        The menu is recorded and never shown.
        """
        from qgis.PyQt.QtCore import QEvent, QPointF, Qt
        from qgis.PyQt.QtGui import QMouseEvent
        from qgis.gui import QgsMapTool, QgsMapToolCapture, QgsMapToolDigitizeFeature
        from keystone_under_test.canvas_menu import CanvasMenu

        layer = QgsVectorLayer(
            'LineString?crs=EPSG:3857&field=name:string', 'Roads', 'memory')
        self.project.addMapLayer(layer)
        self.canvas.setDestinationCrs(layer.crs())
        self.canvas.setExtent(QgsRectangle(0, 0, 100, 100))
        self.iface.activeLayer.return_value = layer
        opened = []

        class RecordingMenu(QMenu):
            def exec(self, *_args, **_kwargs):
                opened.append(1)
                return None

        class Tool(QgsMapTool):
            # A live C++ digitize tool is a plain map tool from Python, and
            # its capture curve can read as empty after the sketch has started.
            def __init__(self, canvas, points, capturing):
                super().__init__(canvas)
                self._points = points
                self._capturing = capturing

            def size(self):
                return self._points

            def captureCurve(self):
                return None

            def isCapturing(self):
                return self._capturing

        def right_press():
            return QMouseEvent(
                QEvent.Type.MouseButtonPress,
                QPointF(20, 20),
                Qt.MouseButton.RightButton,
                Qt.MouseButton.RightButton,
                Qt.KeyboardModifier.NoModifier)

        hook = CanvasMenu(self.iface)
        digitize = QgsMapToolDigitizeFeature(
            self.canvas, None, QgsMapToolCapture.CaptureMode.CaptureLine)
        try:
            with patch('keystone_under_test.canvas_menu.QMenu', RecordingMenu):
                # No vertices, and not capturing. This is the click the menu
                # was taking while a feature was being drawn.
                self.assertEqual(digitize.size(), 0)
                self.assertFalse(digitize.isCapturing())
                with patch.object(self.canvas, 'mapTool', return_value=digitize):
                    self.assertIs(self.canvas.mapTool(), digitize)
                    self.assertFalse(hook.eventFilter(
                        self.canvas.viewport(), right_press()))
                digitize.addVertex(QgsPointXY(0, 0))
                digitize.addVertex(QgsPointXY(10, 0))
                digitize.startCapturing()
                with patch.object(self.canvas, 'mapTool', return_value=digitize):
                    self.assertFalse(hook.eventFilter(
                        self.canvas.viewport(), right_press()))
                self.assertEqual(opened, [])

                self.canvas.setMapTool(Tool(self.canvas, 2, True))
                self.assertFalse(hook.eventFilter(
                    self.canvas.viewport(), right_press()))
                self.canvas.setMapTool(Tool(self.canvas, 0, True))
                self.assertFalse(hook.eventFilter(
                    self.canvas.viewport(), right_press()))
                self.assertEqual(opened, [])
                self.canvas.setMapTool(Tool(self.canvas, 0, False))
                self.assertTrue(hook.eventFilter(
                    self.canvas.viewport(), right_press()))
                self.assertEqual(opened, [1])
        finally:
            current = self.canvas.mapTool()
            if current is not None:
                self.canvas.unsetMapTool(current)
            hook.stop()

    def test_segment_length_uses_the_last_sketch_vertex(self):
        from qgis.core import QgsCompoundCurve
        from qgis.gui import QgsMapTool
        from unittest.mock import patch
        from keystone_under_test import sketch_toolbar as sketch

        layer = self.layer()
        self.canvas.setDestinationCrs(layer.crs())
        self.iface.activeLayer.return_value = layer
        # The live sketch is a compound curve. It has no pointN.
        curve = QgsCompoundCurve()
        self.assertTrue(curve.fromWkt('CompoundCurve ((0 0, 50 0))'))

        class Tool(QgsMapTool):
            def captureCurve(self):
                return curve

        bar = sketch.SketchToolbar(self.iface)
        try:
            self.canvas.setMapTool(Tool(self.canvas))
            with patch.object(sketch, 'tool_mode', return_value=sketch.CAPTURE):
                bar._on_xy(QgsPointXY(100, 0))
            self.assertEqual(bar.length.text(), '50.0 m')
        finally:
            bar.stop()

    def test_huge_layers_show_an_uncounted_mark(self):
        from keystone_under_test import symbology_pane as pane_module
        self.assertEqual(pane_module.count_text(None, 'road'), '—')
        self.assertEqual(pane_module.count_text({'road': 2}, 'road'), '2')

    def test_contents_search_keeps_the_map_themes_menu(self):
        dock = QDockWidget(self.win)
        body = QWidget()
        body.setLayout(QVBoxLayout())
        dock.setWidget(body)
        themes = QMenu(self.win)
        themes.addAction('Add Theme…')
        themes.addMenu('Replace Theme')
        bar = QToolBar(body)
        hits = []
        tools = {}
        for name in panes.CONTENTS_ICONS:
            if name in ('expand_all', 'collapse_all'):
                action = QAction(name, bar)
                action.setToolTip(name)
                action.triggered.connect(lambda _=False, n=name: hits.append(n))
                bar.addAction(action)
                continue
            tool = QToolButton()
            if name == 'visibility':
                tool.setMenu(themes)
                tool.setToolTip('Manage Map Themes')
                tool.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
            elif name == 'filter_expression':
                menu = QMenu(tool)
                menu.addAction('Edit Filter Expression…')
                tool.setMenu(menu)
                tool.setCheckable(True)
                tool.setToolTip('Filter legend by expression')
            elif name.startswith('filter'):
                menu = QMenu(tool)
                menu.addAction(name)
                tool.setMenu(menu)
            bar.addWidget(tool)
            tools[name] = tool
        model = Mock()
        model.layerTreeNodeFont.return_value = QFont()
        model.testFlag.return_value = False
        view = Mock()
        view.proxyModel.return_value = Mock()
        view.layerTreeModel.return_value = model
        view.viewport.return_value = Mock()
        self.iface.layerTreeView.return_value = view
        self.win.show()
        dock.show()
        self.app.processEvents()
        self.assertTrue(bar.isVisible())
        changes = Changes()

        class Views(QWidget):
            def __init__(self, *_args):
                super().__init__()
                self.header = QWidget()
                self.remove = Mock()

        with patch.object(panes, 'ContentsViews', Views), \
                patch.object(panes, 'LayerMenuIcons'), \
                patch.object(panes, 'RasterLegend'):
            panes._dress_contents(changes, self.iface, dock)
        row = body.findChild(QWidget, 'ArcSkinPaneSearch')
        theme_button = row.layout().itemAt(0).widget()
        filter_button = row.layout().itemAt(1).widget()
        expression = row.layout().itemAt(2).widget()
        expand = row.layout().itemAt(3).widget()
        self.assertIs(theme_button.menu(), themes)
        self.assertEqual(theme_button.toolTip(), 'Manage Map Themes')
        themes.addAction('Night')
        self.assertIn('Night', [a.text() for a in theme_button.menu().actions()])
        texts = [a.text() for a in filter_button.menu().actions()
                 if not a.isSeparator()]
        self.assertEqual(texts, ['filter'])
        self.assertIs(expression, tools['filter_expression'])
        self.assertIn('Edit Filter Expression…',
                      [a.text() for a in expression.menu().actions()])
        expand.click()
        self.assertEqual(hits, ['expand_all'])
        self.assertFalse(bar.isVisible())
        changes.undo()
        self.app.processEvents()
        self.assertFalse(sip.isdeleted(themes))
        self.assertFalse(sip.isdeleted(expression))
        self.assertIn(expression, [bar.widgetForAction(a) for a in bar.actions()])
        self.assertIn('Add Theme…', [a.text() for a in themes.actions()])
        self.assertTrue(bar.isVisible())

    def test_annotation_menu_lists_tools_added_later(self):
        bar = QToolBar('Annotations', self.win)
        bar.addAction(QAction('Select Annotations', bar))
        bar.addSeparator()
        tool = QToolButton(toolTip='Create Marker')
        menu = QMenu(tool)
        menu.addAction('Marker')
        tool.setMenu(menu)
        bar.addWidget(tool)
        shown = QMenu()
        ribbon.fill_annotation_menu(shown, bar)
        menu.addAction('Text')
        ribbon.fill_annotation_menu(shown, bar)
        sub = next(a.menu() for a in shown.actions() if a.menu())
        self.assertEqual([a.text() for a in sub.actions()], ['Marker', 'Text'])
        self.assertEqual(shown.actions()[0].text(), 'Select Annotations')

    def test_toolbar_menu_includes_the_buttons_own_action(self):
        bar = QToolBar('Mesh', self.win)
        tool = QToolButton()
        default = QAction('Edit Mesh', tool)
        tool.setDefaultAction(default)
        menu = QMenu(tool)
        menu.addAction('Settings')
        tool.setMenu(menu)
        bar.addWidget(tool)
        plain = QToolButton()
        plain.addAction(QAction('Select by Polygon', plain))
        bar.addWidget(plain)
        shown = QMenu()
        ribbon.fill_annotation_menu(shown, bar)
        sub = next(a.menu() for a in shown.actions() if a.menu())
        self.assertEqual([a.text() for a in sub.actions()],
                         ['Edit Mesh', 'Settings'])
        self.assertEqual(shown.actions()[-1].text(), 'Select by Polygon')

    def test_snapping_options_opens_the_qgis_dialog(self):
        opened = []
        action = QAction('Snapping Options…', self.win)
        action.setObjectName('mActionSnappingOptions')
        action.triggered.connect(lambda: opened.append(True))
        self.win.addAction(action)
        shell = QWidget(self.win, objectName='mSnappingWidget')
        ribbon.open_snapping_dialog(self.win)
        self.assertEqual(opened, [True])
        self.assertIs(shell.parent(), self.win)

    def test_footer_borrows_rotation_and_puts_it_back(self):
        from qgis.PyQt.QtWidgets import QDoubleSpinBox
        from keystone_under_test import mapview
        rotation = QDoubleSpinBox(objectName='mRotationEdit')
        self.win.statusBar().addPermanentWidget(rotation)
        footer = mapview.MapFooter(self.iface)
        self.assertIs(rotation.parent(), footer)
        footer.remove()
        self.app.processEvents()
        self.assertFalse(sip.isdeleted(rotation))
        self.assertIs(rotation.parent(), self.win.statusBar())

    def test_a_label_tool_can_be_turned_off(self):
        from qgis.PyQt.QtWidgets import QActionGroup
        group = QActionGroup(self.win)
        group.setExclusive(True)
        move = QAction('Move', self.win)
        move.setCheckable(True)
        move.setObjectName('mActionMoveLabel')
        group.addAction(move)
        move.setChecked(True)
        ribbon.release_checked(move)
        self.assertFalse(move.isChecked())
        self.assertTrue(group.isExclusive())

        class Tool:
            def __init__(self, action):
                self._action = action

            def action(self):
                return self._action

        move.setChecked(True)
        ribbon.clear_label_tools(self.win, Tool(move))
        self.assertTrue(move.isChecked())
        select = QAction('Select', self.win)
        select.setCheckable(True)
        select.setObjectName('mActionSelectFeatures')
        group.addAction(select)
        select.setChecked(True)
        ribbon.clear_label_tools(self.win, Tool(None))
        self.assertFalse(select.isChecked())
        self.assertFalse(move.isChecked())


if __name__ == '__main__':
    unittest.main()
