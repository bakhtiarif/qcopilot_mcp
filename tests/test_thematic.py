# SPDX-License-Identifier: GPL-2.0-or-later
"""C7: a thematic map draws every feature, keeps the user's layer order, and centres a diverging palette on 0."""
from __future__ import annotations

import unittest

from ._support import QgisTestCase, make_layer, square


def drawn(layer):
    """How many features the layer's renderer draws."""
    from qgis.core import QgsExpressionContextUtils, QgsRenderContext

    ctx = QgsRenderContext()
    ctx.expressionContext().appendScopes(QgsExpressionContextUtils.globalProjectLayerScopes(layer))
    renderer = layer.renderer().clone()
    renderer.startRender(ctx, layer.fields())
    count = 0
    for feature in layer.getFeatures():
        ctx.expressionContext().setFeature(feature)
        count += bool(renderer.willRenderFeature(feature, ctx))
    renderer.stopRender(ctx)
    return count


class ThematicTests(QgisTestCase):
    def provinces(self, values, field="nama:string"):
        return make_layer("provinsi", [square(i * 100, 0) for i in range(len(values))],
                          rows=[[i, v] for i, v in enumerate(values)], fields=f"id:integer,{field}")

    def test_every_category_and_empty_value_is_drawn(self):
        layer = self.provinces([f"Provinsi {i}" for i in range(38)] + [None, None])
        out = self.ok(self.call("apply_cartographic_theme", layer="provinsi", field="nama", scheme="categorized"))
        self.assertEqual(drawn(layer), 40)
        legend = [item.label() for item in layer.renderer().legendSymbolItems()]
        self.assertIn("No data", legend)
        self.assertIn("Other values", legend)
        self.assertIn("Other values", " ".join(out.get("notes", [])))

    def test_numbers_with_empty_values_are_all_drawn(self):
        layer = self.provinces([1.0, 2.0, 5.0, 9.0, 20.0, None, 3.5], field="nilai:double")
        self.ok(self.call("apply_cartographic_theme", layer="provinsi", field="nilai"))
        self.assertEqual(drawn(layer), 7)
        self.assertIn("No data", [item.label() for item in layer.renderer().legendSymbolItems()])

    def test_the_layer_order_of_the_user_stays(self):
        make_layer("titik", ["POINT(0 0)"])
        self.provinces([1.0, 2.0, 3.0], field="nilai:double")
        make_layer("garis", ["LINESTRING(0 0, 1 1)"])
        before = [layer.name() for layer in self.project.layerTreeRoot().layerOrder()]
        self.ok(self.call("apply_cartographic_theme", layer="provinsi", field="nilai"))
        self.assertEqual([layer.name() for layer in self.project.layerTreeRoot().layerOrder()], before)

    def test_a_diverging_palette_is_centred_on_zero(self):
        from qgis.core import QgsGraduatedSymbolRenderer, QgsRuleBasedRenderer

        layer = self.provinces([-10.0, -4.0, -1.0, 0.5, 2.0, 6.0, 12.0, 30.0], field="perubahan:double")
        self.ok(self.call("apply_cartographic_theme", layer="provinsi", field="perubahan", palette="RdBu", classes=6))
        renderer = layer.renderer()
        if isinstance(renderer, QgsRuleBasedRenderer):  # graduated classes plus a "No data" rule
            ranges = [(r.filterExpression(), r.symbol().color()) for r in renderer.rootRule().children() if not r.isElse()
                      and "IS NULL" not in r.filterExpression()]
            self.assertTrue(any(">= 0" in expr or "> 0" in expr for expr, _ in ranges), ranges)
        else:
            self.assertIsInstance(renderer, QgsGraduatedSymbolRenderer)
            self.assertIn(0.0, [r.upperValue() for r in renderer.ranges()])
        colours = {f["perubahan"]: layer.renderer().symbolForFeature(f, _context(layer)).color() for f in layer.getFeatures()}
        self.assertGreater(colours[-1.0].red(), colours[-1.0].blue())  # below zero: the red side
        self.assertGreater(colours[0.5].blue(), colours[0.5].red())  # above zero: the blue side


def _context(layer):
    from qgis.core import QgsExpressionContextUtils, QgsRenderContext

    ctx = QgsRenderContext()
    ctx.expressionContext().appendScopes(QgsExpressionContextUtils.globalProjectLayerScopes(layer))
    layer.renderer().startRender(ctx, layer.fields())
    return ctx


if __name__ == "__main__":
    unittest.main()
