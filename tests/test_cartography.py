# SPDX-License-Identifier: GPL-2.0-or-later
"""Styles, labels and print layouts: what the user made stays, unless replacing it was asked for."""
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

from ._support import QgisTestCase, make_layer, square

POINTS = ["POINT(0 0)", "POINT(5 5)", "POINT(9 9)"]
LINES = ["LINESTRING(0 0,5 5)"]
SQUARES = [square(0, 0), square(200, 0), square(400, 0)]
FIELDS = "id:integer,Nama Kota:string,kelas:string"
ROWS = [[1, "Bogor", "a"], [2, "Depok", "b"], [3, "Bekasi", "a"]]


class StyleCase(QgisTestCase):
    def layer(self, wkts=SQUARES, name="Zona"):
        return make_layer(name, wkts, ROWS[:len(wkts)], FIELDS)

    def categorized(self, layer, colors=("#ff0000", "#00ff00"), sizes=(3, 3)):
        from qgis.core import QgsCategorizedSymbolRenderer, QgsRendererCategory, QgsSymbol
        from qgis.PyQt.QtGui import QColor

        categories = []
        for value, color, size in zip("ab", colors, sizes):
            symbol = QgsSymbol.defaultSymbol(layer.geometryType())
            symbol.setColor(QColor(color))
            if hasattr(symbol, "setSize"):
                symbol.setSize(size)
            categories.append(QgsRendererCategory(value, symbol, f"Class {value}"))
        layer.setRenderer(QgsCategorizedSymbolRenderer("kelas", categories))
        return layer

    def look(self, layer):
        """Renderer type and the colour of every symbol."""
        from qgis.core import QgsRenderContext

        return layer.renderer().type(), [s.color().name() for s in layer.renderer().symbols(QgsRenderContext())]

    def symbol(self, layer):
        return layer.renderer().symbol()


class LayerStyleTests(StyleCase):
    def test_opacity_keeps_the_symbology(self):
        layer = self.categorized(self.layer())
        before = self.look(layer)
        self.ok(self.call("set_layer_style", layer="Zona", opacity=0.4))
        self.assertEqual((self.look(layer), layer.opacity()), (before, 0.4))
        self.assertEqual([c.label() for c in layer.renderer().categories()], ["Class a", "Class b"])

    def test_nothing_to_change_is_an_error(self):
        layer = self.categorized(self.layer())
        before = self.look(layer)
        for args in ({}, {"replace": True}, {"color": ""}):
            with self.subTest(args):
                self.refused(self.call("set_layer_style", layer="Zona", **args), "BAD_ARGUMENT")
        self.assertEqual(self.look(layer), before)

    def test_one_colour_for_all_classes_needs_replace(self):
        layer = self.categorized(self.layer())
        before = self.look(layer)
        message = self.refused(self.call("set_layer_style", layer="Zona", color="#0000ff", opacity=0.5), "NEEDS_REPLACE")
        self.assertIn("Nothing was changed", message)
        self.assertEqual((self.look(layer), layer.opacity()), (before, 1.0))
        self.assertEqual(self.danger("set_layer_style", layer="Zona", color="#0000ff", opacity=0.5), "write")
        self.assertEqual(self.danger("set_layer_style", layer="Zona", color="#0000ff", replace=True), "destructive")
        self.ok(self.call("set_layer_style", layer="Zona", color="#0000ff", replace=True))
        self.assertEqual(self.look(layer), ("singleSymbol", ["#0000ff"]))

    def test_what_is_equal_in_all_classes_can_change_without_replace(self):
        layer = self.categorized(self.layer(POINTS, "Titik"))
        self.ok(self.call("set_layer_style", layer="Titik", size=6))
        self.assertEqual(self.look(layer), ("categorizedSymbol", ["#ff0000", "#00ff00"]))
        self.assertEqual([c.symbol().size() for c in layer.renderer().categories()], [6, 6])
        self.categorized(layer, sizes=(2, 8))
        self.refused(self.call("set_layer_style", layer="Titik", size=6), "NEEDS_REPLACE")
        self.assertEqual([c.symbol().size() for c in layer.renderer().categories()], [2, 8])

    def test_a_single_symbol_keeps_its_other_settings(self):
        from qgis.core import QgsFillSymbol, QgsSingleSymbolRenderer

        layer = self.layer()
        layer.setRenderer(QgsSingleSymbolRenderer(QgsFillSymbol.createSimple(
            {"color": "#ff0000", "outline_color": "#112233", "outline_width": "1.5", "style": "dense4"})))
        self.ok(self.call("set_layer_style", layer="Zona", color="#0000ff"))
        fill = self.symbol(layer).symbolLayer(0)
        self.assertEqual((fill.fillColor().name(), fill.strokeColor().name(), fill.strokeWidth()), ("#0000ff", "#112233", 1.5))
        self.assertEqual(fill.properties()["style"], "dense4")

    def test_outline_of_polygons(self):
        from qgis.core import QgsFillSymbol, QgsSimpleLineSymbolLayer, QgsSingleSymbolRenderer

        layer = self.layer()
        symbol = QgsFillSymbol.createSimple({"color": "#ff0000", "outline_style": "no"})
        layer.setRenderer(QgsSingleSymbolRenderer(symbol))
        self.ok(self.call("set_layer_style", layer="Zona", outline_color="#00ff00", line_width=0.8))
        fill = self.symbol(layer).symbolLayer(0)
        self.assertEqual((fill.fillColor().name(), fill.strokeColor().name(), fill.strokeWidth()), ("#ff0000", "#00ff00", 0.8))
        self.assertEqual(fill.properties()["outline_style"], "solid", "a hidden outline must become visible")
        symbol = QgsFillSymbol([QgsSimpleLineSymbolLayer()])
        layer.setRenderer(QgsSingleSymbolRenderer(symbol))
        self.ok(self.call("set_layer_style", layer="Zona", outline_color="#00ff00", line_width=0.8))
        line = self.symbol(layer).symbolLayer(0)
        self.assertEqual((line.color().name(), line.width()), ("#00ff00", 0.8))

    def test_sizes_are_in_millimetres(self):
        from qgis.core import QgsMarkerSymbol, QgsSingleSymbolRenderer

        layer = self.layer(POINTS, "Titik")
        layer.setRenderer(QgsSingleSymbolRenderer(QgsMarkerSymbol.createSimple({"size": "50", "size_unit": "MapUnit"})))
        self.ok(self.call("set_layer_style", layer="Titik", size=4))
        self.assertEqual((self.symbol(layer).size(), self.symbol(layer).symbolLayer(0).properties()["size_unit"]), (4, "MM"))

    def test_settings_that_do_not_apply_are_reported(self):
        layer = self.layer(LINES, "Jalan")
        result = self.ok(self.call("set_layer_style", layer="Jalan", color="red", size=9, line_width=1.2))
        self.assertEqual((self.symbol(layer).color().name(), self.symbol(layer).width()), ("#ff0000", 1.2))
        self.assertIn("size", result["note"])
        self.refused(self.call("set_layer_style", layer="Jalan", size=9), "BAD_ARGUMENT")

    def test_a_wrong_colour_changes_nothing(self):
        layer = self.categorized(self.layer())
        before = self.look(layer)
        self.refused(self.call("set_layer_style", layer="Zona", color="Merah", opacity=0.2, replace=True), "BAD_COLOR")
        self.assertEqual((self.look(layer), layer.opacity()), (before, 1.0))
        self.ok(self.call("set_layer_style", layer="Zona", color="rgb(0, 0, 255)", replace=True))
        self.assertEqual(self.look(layer), ("singleSymbol", ["#0000ff"]))

    def test_layers_without_plain_symbols(self):
        from qgis.core import QgsHeatmapRenderer, QgsNullSymbolRenderer

        layer = self.layer(POINTS, "Titik")
        for renderer in (QgsHeatmapRenderer(), QgsNullSymbolRenderer()):
            layer.setRenderer(renderer)
            kind = layer.renderer().type()
            self.refused(self.call("set_layer_style", layer="Titik", color="red"), "NEEDS_REPLACE")
            self.assertEqual(layer.renderer().type(), kind)
            self.ok(self.call("set_layer_style", layer="Titik", color="red", replace=True))
            self.assertEqual(self.look(layer), ("singleSymbol", ["#ff0000"]))
        make_layer("Tabel", [None], kind="None")
        self.refused(self.call("set_layer_style", layer="Tabel", color="red"), "NO_GEOMETRY")


class LabelTests(StyleCase):
    def labels(self, layer):
        s = layer.labeling().settings()
        f = s.format()
        return s.fieldName, s.isExpression, f.size(), f.color().name(), f.buffer().enabled()

    def test_only_the_given_settings_change(self):
        layer = self.layer()
        self.ok(self.call("set_layer_labels", layer="Zona", field_or_expression="kelas", font_size=12, color="red", halo=False))
        self.assertEqual(self.labels(layer), ("kelas", False, 12, "#ff0000", False))
        self.ok(self.call("set_layer_labels", layer="Zona", font_size=20))
        self.assertEqual(self.labels(layer), ("kelas", False, 20, "#ff0000", False))
        self.ok(self.call("set_layer_labels", layer="Zona", field_or_expression="id"))
        self.assertEqual(self.labels(layer), ("id", False, 20, "#ff0000", False))

    def test_switching_labels_off_and_on_keeps_them(self):
        layer = self.layer()
        self.ok(self.call("set_layer_labels", layer="Zona", field_or_expression="kelas", font_size=12))
        before = self.labels(layer)
        self.ok(self.call("set_layer_labels", layer="Zona", enabled=False))
        self.assertFalse(layer.labelsEnabled())
        self.ok(self.call("set_layer_labels", layer="Zona", enabled=True))
        self.assertEqual((layer.labelsEnabled(), self.labels(layer)), (True, before))

    def test_first_labels(self):
        layer = self.layer()
        self.refused(self.call("set_layer_labels", layer="Zona", font_size=20), "BAD_ARGUMENT")
        self.assertIsNone(layer.labeling())
        self.ok(self.call("set_layer_labels", layer="Zona", field_or_expression="Nama Kota"))
        self.assertEqual(self.labels(layer), ("Nama Kota", False, 9, "#111827", True))
        self.ok(self.call("set_layer_labels", layer="Zona", field_or_expression="\"Nama Kota\" || ' (' || kelas || ')'"))
        self.assertTrue(self.labels(layer)[1])

    def test_wrong_fields_and_expressions_change_nothing(self):
        layer = self.layer()
        for text in ("nama_kota", "upper(nama)", "Nama Desa", "upper("):
            with self.subTest(text):
                message = self.refused(self.call("set_layer_labels", layer="Zona", field_or_expression=text), "BAD_EXPRESSION")
                self.assertIn("Nama Kota", message)
        self.assertIsNone(layer.labeling())

    def test_rule_based_labels_need_replace(self):
        from qgis.core import QgsPalLayerSettings, QgsRuleBasedLabeling

        layer = self.layer()
        layer.setLabeling(QgsRuleBasedLabeling(QgsRuleBasedLabeling.Rule(QgsPalLayerSettings())))
        args = {"layer": "Zona", "field_or_expression": "kelas"}
        self.refused(self.call("set_layer_labels", **args), "NEEDS_REPLACE")
        self.ok(self.call("set_layer_labels", layer="Zona", enabled=True))
        self.assertEqual((layer.labeling().type(), layer.labelsEnabled()), ("rule-based", True))
        self.assertEqual(self.danger("set_layer_labels", replace=True, **args), "destructive")
        self.ok(self.call("set_layer_labels", replace=True, **args))
        self.assertEqual(self.labels(layer)[0], "kelas")


class RasterStyleTests(QgisTestCase):
    def setUp(self):
        super().setUp()
        from osgeo import gdal

        gdal.DontUseExceptions()
        path = str(self.tmp / "dem.tif")
        data = gdal.GetDriverByName("GTiff").Create(path, 4, 4, 3, gdal.GDT_Byte)
        for band in (1, 2, 3):
            data.GetRasterBand(band).WriteRaster(0, 0, 4, 4, bytes(range(band, band + 16)))
        data = None
        self.raster = self.open_layer(path, "DEM", provider="gdal")

    def style(self, **args):
        return self.call("set_raster_style", layer="DEM", **args)

    def ramp(self):
        return self.raster.renderer().shader().rasterShaderFunction().sourceColorRamp().properties()

    def test_opacity_keeps_the_symbology(self):
        before = self.raster.renderer().type()
        self.ok(self.style(opacity=0.3))
        self.assertEqual((self.raster.renderer().type(), round(self.raster.opacity(), 2)), (before, 0.3))
        self.refused(self.style(), "BAD_ARGUMENT")
        self.assertEqual(self.raster.renderer().type(), before)

    def test_a_new_stretch_keeps_band_and_ramp(self):
        self.ok(self.style(color_ramp="Viridis", band=2))
        ramp = self.ramp()
        self.ok(self.style(min=3, max=9))
        renderer = self.raster.renderer()
        self.assertEqual((renderer.type(), renderer.usesBands(), self.ramp()), ("singlebandpseudocolor", [2], ramp))
        self.assertEqual((renderer.classificationMin(), renderer.classificationMax()), (3, 9))

    def test_light_direction(self):
        self.ok(self.style(renderer="hillshade", azimuth=0, altitude=0))
        self.assertEqual((self.raster.renderer().azimuth(), self.raster.renderer().altitude()), (0, 0))
        self.ok(self.style(azimuth=90))
        self.assertEqual((self.raster.renderer().azimuth(), self.raster.renderer().altitude()), (90, 0))
        self.ok(self.style(renderer="singleband_gray"))
        self.ok(self.style(renderer="hillshade"))
        self.assertEqual((self.raster.renderer().azimuth(), self.raster.renderer().altitude()), (315, 45))


class LayoutCase(StyleCase):
    def setUp(self):
        super().setUp()
        self.manager = self.project.layoutManager()

    def own_layout(self, name="Peta", pages=1):
        """A layout of the user with one label on it."""
        from qgis.core import QgsLayoutItemLabel, QgsLayoutItemPage, QgsPrintLayout

        layout = QgsPrintLayout(self.project)
        layout.initializeDefaults()
        layout.setName(name)
        for _ in range(pages - 1):
            page = QgsLayoutItemPage(layout)
            page.setPageSize("A5")
            layout.pageCollection().addPage(page)
        label = QgsLayoutItemLabel(layout)
        label.setText("made by hand")
        layout.addLayoutItem(label)
        self.manager.addLayout(layout)
        return layout

    def texts(self, name):
        """Label texts, without the source / CRS / date line a new layout gets (tested in test_layout_credits)."""
        return [i.text() for i in self.manager.layoutByName(name).items()
                if hasattr(i, "text") and not i.text().startswith(("Source: ", "CRS: "))]

    def names(self):
        return sorted(lay.name() for lay in self.manager.layouts())


class LayoutTests(LayoutCase):
    def test_a_layout_of_the_user_stays(self):
        mine = self.own_layout()
        result = self.ok(self.call("create_print_layout", name="Peta", title="New"))
        self.assertEqual((self.names(), result["layout_name"]), (["Peta", "Peta (2)"], "Peta (2)"))
        self.assertIs(self.manager.layoutByName("Peta"), mine)
        self.assertEqual((self.texts("Peta"), self.texts("Peta (2)")), (["made by hand"], ["New"]))
        self.assertIn("Peta", result["note"])
        self.assertNotIn("note", self.ok(self.call("create_print_layout", name="Other")))

    def test_replace(self):
        self.own_layout()
        args = {"name": "Peta", "title": "New", "replace": True}
        self.assertEqual(self.danger("create_print_layout", name="Peta"), "write")
        self.assertEqual(self.danger("create_print_layout", **args), "destructive")
        self.ok(self.call("create_print_layout", **args))
        self.assertEqual((self.names(), self.texts("Peta")), (["Peta"], ["New"]))

    def test_an_open_layout_or_a_report_is_not_replaced(self):
        import qgis.utils
        from qgis.core import QgsReport

        mine = self.own_layout()
        window = SimpleNamespace(layout=lambda: mine)
        iface = SimpleNamespace(openLayoutDesigners=lambda: [window], mapCanvas=lambda: None)
        with mock.patch.object(qgis.utils, "iface", iface, create=True):
            self.refused(self.call("create_print_layout", name="Peta", replace=True), "LAYOUT_OPEN")
            self.assertEqual(self.ok(self.call("create_print_layout", name="Peta"))["layout_name"], "Peta (2)")
        report = QgsReport(self.project)
        report.setName("Laporan")
        self.manager.addLayout(report)
        self.refused(self.call("create_print_layout", name="Laporan", replace=True), "NOT_A_PRINT_LAYOUT")
        self.assertEqual((self.names(), self.texts("Peta")), (["Laporan", "Peta", "Peta (2)"], ["made by hand"]))


class OutputFileTests(LayoutCase):
    """Exported layouts and saved styles only replace a file when that was asked for."""

    def mine(self, name):
        (self.folder / name).write_bytes(b"mine")
        return self.folder / name

    def test_an_existing_file_needs_overwrite(self):
        self.own_layout()
        self.layer()
        for tool, name, args in (
            ("export_layout", "a.pdf", {"layout_name": "Peta", "output_path": "a.pdf"}),
            ("export_layout", "a.png", {"layout_name": "Peta", "output_path": "a.png"}),
            ("export_layout", "a.svg", {"layout_name": "Peta", "output_path": "a.svg"}),
            ("manage_layer_style", "a.qml", {"layer": "Zona", "action": "save_qml", "path": "a"}),
            ("manage_layer_style", "a.sld", {"layer": "Zona", "action": "save_sld", "path": "a.sld"}),
            ("workspace_write_file", "a.md", {"file_path": "a.md", "content": "new"}),
        ):
            with self.subTest(name):
                path = self.mine(name)
                self.refused(self.call(tool, **args), "FILE_EXISTS")
                self.assertEqual(path.read_bytes(), b"mine")
                self.assertEqual((self.danger(tool, **args), self.danger(tool, overwrite=True, **args)), ("write", "destructive"))
                self.ok(self.call(tool, overwrite=True, **args))
                self.assertNotEqual(path.read_bytes(), b"mine")
                path.unlink()
                self.ok(self.call(tool, **args))
                self.assertTrue(path.is_file())
        self.assertEqual(self.files(), ["a.md", "a.pdf", "a.png", "a.qml", "a.sld", "a.svg"])

    def test_every_page_of_a_layout_is_checked(self):
        self.own_layout(pages=2)
        path = self.mine("a_2.png")
        self.assertIn("a_2.png", self.refused(self.call("export_layout", layout_name="Peta", output_path="a.png"), "FILE_EXISTS"))
        self.assertEqual((self.files(), path.read_bytes()), (["a_2.png"], b"mine"))
        result = self.ok(self.call("export_layout", layout_name="Peta", output_path="a.png", overwrite=True))
        self.assertEqual((self.files(), len(result["files_written"])), (["a.png", "a_2.png"], 2))

    def test_a_failed_export_keeps_the_old_file(self):
        from qgis.core import QgsLayoutExporter

        self.own_layout()
        path = self.mine("a.pdf")
        failed = QgsLayoutExporter.ExportResult.MemoryError
        with mock.patch.object(QgsLayoutExporter, "exportToPdf", lambda *a: failed):
            self.refused(self.call("export_layout", layout_name="Peta", output_path="a.pdf", overwrite=True), "EXPORT_FAILED")
        self.assertEqual((self.files(), path.read_bytes()), (["a.pdf"], b"mine"))

    def test_file_types_of_a_layout(self):
        self.own_layout()
        for name in ("a", "a.docx"):
            with self.subTest(name):
                self.assertIn(".pdf", self.refused(self.call("export_layout", layout_name="Peta", output_path=name), "UNSUPPORTED_FORMAT"))
        self.ok(self.call("export_layout", layout_name="Peta", output_path="Peta.JPG", dpi=96))
        self.assertEqual(self.files(), ["Peta.JPG"])


if __name__ == "__main__":
    unittest.main()
