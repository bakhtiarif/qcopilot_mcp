# SPDX-License-Identifier: GPL-2.0-or-later
"""
Cartographic Styling, Halo Labeling, Visual Map Rendering (`Image Vision`),
Automated Print Layout Composer, and 3D Tiles Tools for the Q-Copilot plugins.
"""

from __future__ import annotations

import base64
import os
import re
from typing import Any

from qgis.PyQt.QtCore import QBuffer, QIODevice, QSize, Qt
from qgis.PyQt.QtGui import QColor, QImage

from ..core.brand import PRODUCT
from ..core.compat import add_layer_cartographic, is_vector_layer, qgis_layout_mm_unit, qt_enum, render_unit, stop_and_wait_canvas_rendering
from ..core.connected_folders import resolve_in_connected_folders
from ..core.safe_export import export_tool, write_new_files
from ..core.spatial_harness import resolve_qgis_layer
from ..core.tool_registry import ToolRegistry, ToolSpec, arg_flag, overwrite_danger, tool_error


_NEEDS_REPLACE = "Ask the user, then pass replace=true to replace it."


def _colors(args: dict[str, Any], *names: str) -> tuple[dict[str, QColor], dict[str, Any] | None]:
    """({argument: colour} of the colours that were given, error or None)."""
    from qgis.core import QgsSymbolLayerUtils

    colors = {}
    for name in names:
        text = str(args.get(name) or "").strip()
        if not text:
            continue
        with_alpha = re.fullmatch(r"#[0-9A-Fa-f]{8}", text)  # #AARRGGBB, which parseColor reads as #RRGGBBAA
        color = QColor(text) if with_alpha else QgsSymbolLayerUtils.parseColor(text)
        if not color.isValid():
            return {}, tool_error(f"`{name}` is not a colour: '{text}'. Nothing was changed.", code="BAD_COLOR",
                                  suggestion="Use a hex colour such as '#2563eb'.")
        colors[name] = color
    return colors, None


def _symbol_parts(symbol: Any, name: str) -> list[tuple[Any, str]]:
    """(object, property) pairs behind a setting of `set_layer_style`; empty when this symbol does not have it."""
    from qgis.core import QgsLineSymbol, QgsLineSymbolLayer, QgsMarkerSymbol

    if name == "size":
        return [(symbol, "Size")] if isinstance(symbol, QgsMarkerSymbol) else []
    if isinstance(symbol, QgsLineSymbol):
        return {"color": [(symbol, "Color")], "line_width": [(symbol, "Width")]}.get(name, [])
    layers = symbol.symbolLayers()
    lines = [sl for sl in layers if isinstance(sl, QgsLineSymbolLayer)]  # an outline drawn as a layer of its own
    others = [sl for sl in layers if not isinstance(sl, QgsLineSymbolLayer)]
    if name == "color":
        return [(sl, "Color") for sl in others or lines if not sl.isLocked()]
    line, stroke = ("Color", "StrokeColor") if name == "outline_color" else ("Width", "StrokeWidth")
    return [(sl, line) for sl in lines] + [(sl, stroke) for sl in others if hasattr(sl, "setStrokeWidth")]


def _symbol_values(symbol: Any, name: str) -> tuple[Any, ...]:
    values = [getattr(part, prop[0].lower() + prop[1:])() for part, prop in _symbol_parts(symbol, name)]
    return tuple(v.rgba() if isinstance(v, QColor) else v for v in values)


def _change_symbol(symbol: Any, name: str, value: Any) -> None:
    for part, prop in _symbol_parts(symbol, name):
        getattr(part, f"set{prop}")(value)
        if prop.endswith(("Size", "Width")):
            getattr(part, f"set{prop}Unit")(render_unit("Millimeters"))
        if prop.startswith("Stroke") and hasattr(part, "strokeStyle") and part.strokeStyle() == qt_enum(Qt, "PenStyle.NoPen", "NoPen"):
            part.setStrokeStyle(qt_enum(Qt, "PenStyle.SolidLine", "SolidLine"))


def _restyle(layer: Any, wanted: dict[str, Any], replace: bool) -> dict[str, Any] | None:
    """
    Changes only the `wanted` settings of the layer's own symbols. Classes that look different from each other, or a
    renderer without symbols such as a heatmap, only give way to one symbol with `replace`. Returns an error or None.
    """
    from qgis.core import QgsRenderContext, QgsSingleSymbolRenderer, QgsSymbol

    renderer = layer.renderer().clone() if layer.renderer() is not None else None
    symbols = renderer.symbols(QgsRenderContext()) if renderer is not None else []
    sample = symbols[0] if symbols else QgsSymbol.defaultSymbol(layer.geometryType())
    if sample is None:
        return tool_error(f"'{layer.name()}' has no geometry, so it has no symbols.", code="NO_GEOMETRY")
    if not any(_symbol_parts(sample, name) for name in wanted):
        return tool_error(f"{', '.join(wanted)} does not apply to the symbols of '{layer.name()}'. Nothing was changed.", code="BAD_ARGUMENT",
                          suggestion="`size` is for points, `line_width` for lines and outlines, `outline_color` for points and polygons.")
    differ = [name for name in wanted if len({_symbol_values(s, name) for s in symbols}) > 1]
    if replace and (not symbols or renderer.type() != "singleSymbol"):
        renderer = QgsSingleSymbolRenderer(sample.clone())
        symbols = [renderer.symbol()]
    elif differ or not symbols:
        why = f"its symbols do not all have the same {' and '.join(differ)}" if differ else "it is not drawn with symbols"
        return tool_error(f"'{layer.name()}' keeps its '{renderer.type()}' symbology, because {why}. Nothing was changed.",
                          code="NEEDS_REPLACE", suggestion=f"{_NEEDS_REPLACE} Then the whole layer gets one symbol.")
    for symbol in symbols:
        for name, value in wanted.items():
            _change_symbol(symbol, name, value)
    layer.setRenderer(renderer)
    return None


def _set_layer_style(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import QgsRenderContext

    lyr = resolve_qgis_layer(str(args.get("layer") or ""))
    if lyr is None:
        return tool_error("Layer not found.", code="LAYER_NOT_FOUND")
    wanted, err = _colors(args, "color", "outline_color")
    if err:
        return err
    wanted.update({name: args[name] for name in ("size", "line_width") if args.get(name) is not None})
    opacity = args.get("opacity")
    if not wanted and opacity is None:
        return tool_error("Nothing to change: give color, outline_color, size, line_width or opacity.", code="BAD_ARGUMENT")
    notes = []
    if wanted:
        if not is_vector_layer(lyr):
            return tool_error(f"'{lyr.name()}' is not a vector layer; here only its `opacity` can be set.", code="NOT_A_VECTOR_LAYER",
                              suggestion="Use `set_raster_style` for a raster layer.")
        err = _restyle(lyr, wanted, arg_flag(args, "replace"))
        if err:
            return err
        symbols = lyr.renderer().symbols(QgsRenderContext())
        unused = [name for name in wanted if not _symbol_parts(symbols[0], name)]
        if unused:
            notes.append(f"Not used, because it does not apply to this layer: {', '.join(unused)}.")
        if any(symbol.hasDataDefinedProperties() for symbol in symbols):
            notes.append("Some settings of the symbols are data-defined; these override the new values.")
    if opacity is not None:
        lyr.setOpacity(opacity)
    lyr.triggerRepaint()
    return {"status": "ok", "layer": lyr.name(), **({"note": " ".join(notes)} if notes else {})}


def _new_labels() -> Any:
    """Settings of a layer's first labels: dark text with a white halo, readable on any map."""
    from qgis.core import QgsPalLayerSettings, QgsTextBufferSettings, QgsTextFormat

    halo = QgsTextBufferSettings()
    halo.setEnabled(True)
    halo.setSize(1)
    halo.setColor(QColor("#ffffff"))
    text = QgsTextFormat()
    text.setSize(9)
    text.setColor(QColor("#111827"))
    text.setBuffer(halo)
    settings = QgsPalLayerSettings()
    settings.setFormat(text)
    return settings


def _label_source(layer: Any, text: str) -> tuple[str, bool, dict[str, Any] | None]:
    """(field name or expression, is it an expression, error or None)"""
    from qgis.core import QgsExpression, QgsFeatureRequest

    fields = layer.fields()
    index = fields.lookupField(text)
    if index >= 0:
        return fields.at(index).name(), False, None
    expression = QgsExpression(text)
    unknown = [c for c in expression.referencedColumns() if c != QgsFeatureRequest.ALL_ATTRIBUTES and fields.lookupField(c) < 0]
    if expression.hasParserError() or unknown:
        why = f"the layer has no field {', '.join(repr(c) for c in unknown)}" if unknown else expression.parserErrorString().strip()
        return "", False, tool_error(f"'{text}' is not a field or a valid expression of '{layer.name()}': {why}. Nothing was changed. "
                                     f"Fields: {', '.join(fields.names()[:60])}.", code="BAD_EXPRESSION")
    return text, True, None


def _set_layer_labels(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import QgsVectorLayerSimpleLabeling

    lyr = resolve_qgis_layer(str(args.get("layer") or ""))
    if lyr is None or not is_vector_layer(lyr):
        return tool_error("Vector layer not found.", code="LAYER_NOT_FOUND")
    enabled = arg_flag(args, "enabled", True)
    colors, err = _colors(args, "color", "halo_color")
    if err:
        return err
    given = {k: args[k] for k in ("field_or_expression", "font_size", "halo", "halo_size") if args.get(k) not in (None, "")}
    current = lyr.labeling()
    if enabled and (given or colors or current is None):
        simple = current is not None and current.type() == "simple"
        if current is not None and not simple and not arg_flag(args, "replace"):
            return tool_error(f"'{lyr.name()}' has {current.type()} labels with settings of their own. Nothing was changed.",
                              code="NEEDS_REPLACE", suggestion=_NEEDS_REPLACE)
        settings = current.settings() if simple else _new_labels()
        if "field_or_expression" in given:
            settings.fieldName, settings.isExpression, err = _label_source(lyr, given["field_or_expression"].strip())
            if err:
                return err
        elif not settings.fieldName:
            return tool_error("`field_or_expression` is needed: the layer has no labels yet.", code="BAD_ARGUMENT")
        text = settings.format()
        halo = text.buffer()
        if "font_size" in given:
            text.setSize(given["font_size"])
            text.setSizeUnit(render_unit("Points"))
        if "color" in colors:
            text.setColor(colors["color"])
        if "halo" in given or "halo_size" in given or "halo_color" in colors:
            halo.setEnabled(given.get("halo", True))
        if "halo_size" in given:
            halo.setSize(given["halo_size"])
            halo.setSizeUnit(render_unit("Millimeters"))
        if "halo_color" in colors:
            halo.setColor(colors["halo_color"])
        text.setBuffer(halo)
        settings.setFormat(text)
        lyr.setLabeling(QgsVectorLayerSimpleLabeling(settings))
    lyr.setLabelsEnabled(enabled)
    lyr.triggerRepaint()
    return {"status": "ok", "layer": lyr.name(), "labels_enabled": enabled}


def _qimage_to_base64_png(image: QImage) -> str:
    buf = QBuffer()
    open_wo = qt_enum(QIODevice, "OpenModeFlag.WriteOnly", "WriteOnly")
    buf.open(open_wo)
    image.save(buf, "PNG")
    raw = bytes(buf.data())
    buf.close()
    return base64.b64encode(raw).decode("ascii")


def _render_map(args: dict[str, Any]) -> dict[str, Any]:
    import qgis.core as _qcore
    import qgis.utils
    from qgis.core import QgsLayoutExporter, QgsMapSettings, QgsProject

    stop_and_wait_canvas_rendering()
    proj = QgsProject.instance()
    layout_name = str(args.get("layout_name") or "").strip()
    width = max(320, min(2048, int(args.get("width") or 1024)))
    height = max(240, min(2048, int(args.get("height") or 720)))

    if layout_name:
        layout = proj.layoutManager().layoutByName(layout_name)
        if layout is None:
            return tool_error(f"Print layout '{layout_name}' not found.")
        exporter = QgsLayoutExporter(layout)
        img_settings = QgsLayoutExporter.ImageExportSettings()
        img_settings.dpi = 144
        img = exporter.renderPageToImage(0, QSize(width, height))
        if img is None or img.isNull():
            return tool_error(f"Failed rendering layout '{layout_name}'.")
        return {
            "status": "ok",
            "target": f"layout:{layout_name}",
            "width": img.width(),
            "height": img.height(),
            "image_data_uri": f"data:image/png;base64,{_qimage_to_base64_png(img)}",
        }

    iface = getattr(qgis.utils, "iface", None)
    ms = QgsMapSettings()
    if iface is not None and iface.mapCanvas() is not None:
        ms = QgsMapSettings(iface.mapCanvas().mapSettings())
    else:
        vis_layers = [n.layer() for n in proj.layerTreeRoot().findLayers() if n.isVisible() and n.layer() is not None]
        ms.setLayers(vis_layers)
        ms.setDestinationCrs(proj.crs())
        if vis_layers:
            ms.setExtent(vis_layers[0].extent())
    ms.setOutputSize(QSize(width, height))

    seq_cls = getattr(_qcore, "QgsMapRendererSequentialJob", None) or getattr(_qcore, "QgsMapRendererParallelJob")
    job = seq_cls(ms)
    job.start()
    job.waitForFinished()
    img = job.renderedImage()
    return {
        "status": "ok",
        "target": "canvas",
        "width": img.width(),
        "height": img.height(),
        "image_data_uri": f"data:image/png;base64,{_qimage_to_base64_png(img)}",
    }


def _list_layouts(_args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import QgsProject
    mgr = QgsProject.instance().layoutManager()
    names = [lay.name() for lay in mgr.printLayouts()] if mgr else []
    return {"count": len(names), "layouts": names}


def _north_arrow_svg() -> str:
    """A north arrow from the SVG library that comes with QGIS ('' when none is installed)."""
    from qgis.core import QgsApplication

    for folder in QgsApplication.svgPaths():
        arrows = os.path.join(folder, "arrows")
        if os.path.isdir(arrows):
            names = sorted(n for n in os.listdir(arrows) if n.lower().startswith("northarrow") and n.lower().endswith(".svg"))
            if names:
                return os.path.join(arrows, "NorthArrow_02.svg" if "NorthArrow_02.svg" in names else names[0])
    return ""


def _map_sources(proj: Any) -> list[str]:
    """Rights / attribution text of the layers that are shown, each once."""
    seen: list[str] = []
    for layer in proj.layerTreeRoot().checkedLayers():
        for text in list(layer.metadata().rights()) or []:
            text = str(text).strip()
            if text and text not in seen:
                seen.append(text)
    return seen


def _create_print_layout(args: dict[str, Any]) -> dict[str, Any]:
    import datetime

    import qgis.utils
    from qgis.core import (
        QgsLayoutItemLabel,
        QgsLayoutItemLegend,
        QgsLayoutItemMap,
        QgsLayoutItemPicture,
        QgsLayoutItemScaleBar,
        QgsLayoutPoint,
        QgsLayoutSize,
        QgsPrintLayout,
        QgsProject,
    )

    proj = QgsProject.instance()
    mgr = proj.layoutManager()
    iface = getattr(qgis.utils, "iface", None)
    name = wanted = str(args.get("name") or "").strip() or f"{PRODUCT} Map"
    existing = mgr.layoutByName(name)
    replace = existing is not None and arg_flag(args, "replace")
    if replace:
        if not isinstance(existing, QgsPrintLayout):
            return tool_error(f"'{name}' is a report, not a print layout. Nothing was changed.", code="NOT_A_PRINT_LAYOUT",
                              suggestion="Use another name.")
        if iface is not None and any(window.layout() == existing for window in iface.openLayoutDesigners()):
            return tool_error(f"The layout '{name}' is open in a Layout window. Nothing was changed.", code="LAYOUT_OPEN",
                              suggestion="Ask the user to close that window, or use another name.")
    elif existing is not None:
        number = 2
        while mgr.layoutByName(f"{wanted} ({number})") is not None:
            number += 1
        name = f"{wanted} ({number})"

    layout = QgsPrintLayout(proj)
    layout.initializeDefaults()
    layout.setName(name)

    orientation = str(args.get("orientation") or "landscape").strip().lower()
    paper = str(args.get("paper_size") or "A4").strip().upper()
    page = layout.pageCollection().page(0)
    orient_enum = (
        qt_enum(page, "Orientation.Portrait", "Portrait")
        if orientation == "portrait"
        else qt_enum(page, "Orientation.Landscape", "Landscape")
    )
    page.setPageSize(paper, orient_enum)

    mm_unit = qgis_layout_mm_unit()
    pw = page.pageSize().width()
    ph = page.pageSize().height()

    # 1. Title Label
    title_item = QgsLayoutItemLabel(layout)
    title_item.setText(str(args.get("title") or name))
    title_item.adjustSizeToText()
    title_item.attemptMove(QgsLayoutPoint(12, 8, mm_unit))
    layout.addLayoutItem(title_item)

    # 2. Main Map Frame
    map_item = QgsLayoutItemMap(layout)
    map_w = pw - 74 if orientation == "landscape" else pw - 24
    map_h = ph - 32 if orientation == "landscape" else ph - 70
    map_item.attemptMove(QgsLayoutPoint(12, 20, mm_unit))
    map_item.attemptResize(QgsLayoutSize(map_w, map_h, mm_unit))
    map_item.setFrameEnabled(True)

    if iface is not None and iface.mapCanvas() is not None:
        map_item.zoomToExtent(iface.mapCanvas().extent())
    else:
        lyrs = list(proj.mapLayers().values())
        if lyrs:
            map_item.zoomToExtent(lyrs[0].extent())
    layout.addLayoutItem(map_item)

    # 3. Clean Legend
    if bool(args.get("include_legend", True)):
        legend = QgsLayoutItemLegend(layout)
        legend.setTitle(str(args.get("legend_title") or "Legend"))
        legend.setLinkedMap(map_item)
        if hasattr(legend, "setSyncMode"):  # QGIS 4: setAutoUpdateModel is deprecated
            from qgis.core import Qgis

            legend.setSyncMode(Qgis.LegendSyncMode.AllProjectLayers)
        else:
            legend.setAutoUpdateModel(True)
        leg_x = 16 + map_w if orientation == "landscape" else 12
        leg_y = 20 if orientation == "landscape" else 24 + map_h
        legend.attemptMove(QgsLayoutPoint(leg_x, leg_y, mm_unit))
        layout.addLayoutItem(legend)

    # 4. Scale Bar
    if bool(args.get("include_scalebar", True)):
        sb = QgsLayoutItemScaleBar(layout)
        sb.setStyle("Single Box")
        sb.setLinkedMap(map_item)
        sb.applyDefaultSize()
        sb.attemptMove(QgsLayoutPoint(14, 18 + map_h - 12, mm_unit))
        layout.addLayoutItem(sb)

    # 5. North arrow in the top right corner of the map, turning with the map
    arrow_svg = _north_arrow_svg() if arg_flag(args, "include_north_arrow", True) else ""
    if arrow_svg:
        arrow = QgsLayoutItemPicture(layout)
        arrow.setPicturePath(arrow_svg)
        arrow.setLinkedMap(map_item)
        arrow.setNorthMode(QgsLayoutItemPicture.NorthMode.GridNorth)
        arrow.attemptResize(QgsLayoutSize(12, 16, mm_unit))
        arrow.attemptMove(QgsLayoutPoint(12 + map_w - 16, 24, mm_unit))
        layout.addLayoutItem(arrow)

    # 6. Source, date and CRS under the map
    source_note = ""
    credits = ""
    if arg_flag(args, "include_credits", True):
        sources = [str(args["source_text"]).strip()] if str(args.get("source_text") or "").strip() else _map_sources(proj)
        crs = map_item.crs() if map_item.crs().isValid() else proj.crs()
        parts = [f"Source: {'; '.join(sources)}"] if sources else []
        parts += [f"CRS: {crs.authid()} ({crs.description()})" if crs.isValid() else "CRS: not set",
                  f"Date: {datetime.date.today().isoformat()}"]
        credits = " · ".join(parts)
        label = QgsLayoutItemLabel(layout)
        label.setText(credits)
        label.attemptResize(QgsLayoutSize(map_w, 6, mm_unit))
        label.attemptMove(QgsLayoutPoint(12, ph - 9, mm_unit))
        layout.addLayoutItem(label)
        if not sources:
            source_note = "No layer records its data source (layer metadata rights): pass source_text to name it on the map."

    if replace:
        mgr.removeLayout(existing)  # only now that the new one is complete
    mgr.addLayout(layout)
    out = {"status": "ok", "layout_name": name, "paper_size": paper, "orientation": orientation,
           "north_arrow": bool(arrow_svg), "credits": credits}
    if name != wanted:
        out["note"] = f"The existing layout '{wanted}' was kept; the new one is '{name}'."
    if source_note:
        out["source_note"] = source_note
    return out


_LAYOUT_FILES = (".pdf", ".svg", ".png", ".jpg", ".jpeg", ".tif", ".tiff")


@export_tool
def _export_layout(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import QgsLayoutExporter, QgsProject

    lname = str(args.get("layout_name") or "").strip()
    layout = QgsProject.instance().layoutManager().layoutByName(lname)
    if layout is None:
        return tool_error(f"Layout '{lname}' not found.")

    raw_out = str(args.get("output_path") or "").strip()
    out_p, _, err = resolve_in_connected_folders(raw_out, require_write=True)
    if err:
        return tool_error(err, code="FOLDER_PERMISSION_DENIED")

    ext = os.path.splitext(out_p)[1].lower()
    if ext not in _LAYOUT_FILES:
        return tool_error(f"A layout cannot be exported as '{ext or os.path.basename(out_p)}'. Use one of: {', '.join(_LAYOUT_FILES)}.",
                          code="UNSUPPORTED_FORMAT")

    def save(path: str) -> str:
        exporter = QgsLayoutExporter(layout)
        if ext == ".pdf":
            pdf_s = QgsLayoutExporter.PdfExportSettings()
            pdf_s.dpi = int(args.get("dpi") or 300)
            rc = exporter.exportToPdf(path, pdf_s)
        elif ext == ".svg":
            rc = exporter.exportToSvg(path, QgsLayoutExporter.SvgExportSettings())
        else:
            img_s = QgsLayoutExporter.ImageExportSettings()
            img_s.dpi = int(args.get("dpi") or 200)
            rc = exporter.exportToImage(path, img_s)
        return "" if rc == QgsLayoutExporter.ExportResult.Success else f"QGIS layout error {int(rc)}"

    return {"status": "ok", "layout_name": lname, "output_path": out_p, "files_written": write_new_files(out_p, save, arg_flag(args, "overwrite"))}


def _configure_3d_tiles(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import QgsProject
    try:
        from qgis.core import QgsTiledSceneLayer
    except ImportError:
        return tool_error("QgsTiledSceneLayer requires QGIS 3.34+.")
    url = str(args.get("url") or "").strip()
    name = str(args.get("name") or "3D Tiles Scene").strip()
    lyr = QgsTiledSceneLayer(f"url='{url}'", name, "cesiumtiles")
    if not lyr.isValid():
        lyr = QgsTiledSceneLayer(url, name, "tiledscene")
    if not lyr.isValid():
        return tool_error(f"Failed loading 3D Tiles scene from {url}.")
    add_layer_cartographic(QgsProject.instance(), lyr)
    return {"status": "ok", "layer_name": lyr.name(), "layer_id": lyr.id()}


def register_cartography_layout_tools(registry: ToolRegistry) -> None:
    registry.register(ToolSpec(
        name="set_layer_style",
        category="cartography",
        danger="write",
        dynamic_danger=overwrite_danger,
        description="Change the color, outline, point size, line width or opacity of a layer. Only the given settings change; classes and other symbol settings stay. For data-driven thematic choropleths, prefer `apply_cartographic_theme`.",
        parameters={
            "type": "object",
            "properties": {
                "layer": {"type": "string", "description": "Layer name or ID."},
                "color": {"type": "string", "description": "Hex color (e.g. '#2563eb')."},
                "outline_color": {"type": "string", "description": "Outline hex color of points or polygons."},
                "size": {"type": "number", "minimum": 0, "description": "Point marker size in mm."},
                "line_width": {"type": "number", "minimum": 0, "description": "Width of lines, or of the outline of points and polygons, in mm."},
                "opacity": {"type": "number", "minimum": 0.0, "maximum": 1.0, "description": "Layer opacity (0..1)."},
                "replace": {"type": "boolean", "description": "Replace categorized, graduated, rule-based or heatmap symbology with one symbol (default false). Only when the user asked for it."},
            },
            "required": ["layer"],
        },
        handler=_set_layer_style,
    ))
    registry.register(ToolSpec(
        name="set_layer_labels",
        category="cartography",
        danger="write",
        dynamic_danger=overwrite_danger,
        description="Configure legible halo-buffered map labels on a vector layer from a field name or QGIS expression. Existing labels keep every setting that is not given.",
        parameters={
            "type": "object",
            "properties": {
                "layer": {"type": "string", "description": "Vector layer name or ID."},
                "field_or_expression": {"type": "string", "description": "Field name or QGIS label expression (needed for the first labels of a layer)."},
                "enabled": {"type": "boolean", "description": "Enable or disable labels (default true)."},
                "font_size": {"type": "number", "minimum": 0, "description": "Font size in points (default 9)."},
                "color": {"type": "string", "description": "Text hex color (default '#111827')."},
                "halo": {"type": "boolean", "description": "Draw contrast halo buffer (default true)."},
                "halo_size": {"type": "number", "minimum": 0, "description": "Halo width in mm (default 1.0)."},
                "halo_color": {"type": "string", "description": "Halo hex color (default '#ffffff')."},
                "replace": {"type": "boolean", "description": "Replace rule-based labels with simple ones (default false). Only when the user asked for it."},
            },
            "required": ["layer"],
        },
        handler=_set_layer_labels,
    ))
    registry.register(ToolSpec(
        name="render_map",
        category="cartography",
        danger="read",
        description="Render the live QGIS map canvas or a named Print Layout to PNG for multimodal Image Vision inspection (automatically falls back to Symbolic Cartographic QA on text-only models).",
        parameters={
            "type": "object",
            "properties": {
                "layout_name": {"type": "string", "description": "Optional Print Layout name (omit to render map canvas)."},
                "width": {"type": "integer", "minimum": 320, "maximum": 2048, "description": "Image width px (default 1024)."},
                "height": {"type": "integer", "minimum": 240, "maximum": 2048, "description": "Image height px (default 720)."},
            },
        },
        handler=_render_map,
    ))
    registry.register(ToolSpec(
        name="list_layouts",
        category="cartography",
        danger="read",
        description="List all Print Layouts in the active QGIS project.",
        parameters={"type": "object", "properties": {}},
        handler=_list_layouts,
    ))
    registry.register(ToolSpec(
        name="create_print_layout",
        category="cartography",
        danger="write",
        dynamic_danger=overwrite_danger,
        description="Create a publication-ready QGIS Print Layout (A4/A3 portrait or landscape) with title, framed map canvas, auto-linked legend, and scale bar.",
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Layout name. When it exists, the new layout gets a number behind its name."},
                "replace": {"type": "boolean", "description": "Replace the existing layout of this name (default false). Only when the user asked for it."},
                "title": {"type": "string", "description": "Map title displayed on the page."},
                "paper_size": {"type": "string", "enum": ["A4", "A3", "LETTER"], "description": "Paper size (default 'A4')."},
                "orientation": {"type": "string", "enum": ["landscape", "portrait"], "description": "Page orientation (default 'landscape')."},
                "include_legend": {"type": "boolean", "description": "Include linked map legend (default true)."},
                "legend_title": {"type": "string", "description": "Legend heading (default 'Legend')."},
                "include_scalebar": {"type": "boolean", "description": "Include linked scale bar (default true)."},
                "include_north_arrow": {"type": "boolean", "description": "Include a north arrow that turns with the map (default true)."},
                "include_credits": {"type": "boolean", "description": "Write the data source, the date and the map CRS under the map (default true)."},
                "source_text": {"type": "string", "description": "Data source to print; default: the rights recorded in the shown layers' metadata."},
            },
            "required": ["name"],
        },
        handler=_create_print_layout,
    ))
    registry.register(ToolSpec(
        name="export_layout",
        category="cartography",
        danger="write",
        dynamic_danger=overwrite_danger,
        description="Export a QGIS Print Layout to PDF, PNG, or SVG inside a Read & Write Connected Folder.",
        parameters={
            "type": "object",
            "properties": {
                "layout_name": {"type": "string", "description": "Print Layout name."},
                "output_path": {"type": "string", "description": "Output .pdf/.png/.svg path inside a Read & Write Connected Folder."},
                "dpi": {"type": "integer", "minimum": 72, "maximum": 600, "description": "Export DPI (default 300 for PDF, 200 for PNG)."},
                "overwrite": {"type": "boolean", "description": "Replace an existing file (default false). Only when the user asked for it."},
            },
            "required": ["layout_name", "output_path"],
        },
        handler=_export_layout,
    ))
    registry.register(ToolSpec(
        name="configure_3d_tiles",
        category="cartography",
        danger="write",
        description="Load an OGC 3D Tiles / Cesium / I3S tiled scene URL into the QGIS project (`QgsTiledSceneLayer`).",
        parameters={
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "tileset.json or I3S scene server URL."},
                "name": {"type": "string", "description": "Display layer name."},
            },
            "required": ["url"],
        },
        handler=_configure_3d_tiles,
    ))
