# SPDX-License-Identifier: GPL-2.0-or-later
"""
QGIS Desktop tools that close the remaining gaps with what a person can do in QGIS:

* `identify_at_point`  - Identify Features (vector attributes and raster pixel values at a location)
* `measure`            - Measure Line / Measure Area (ellipsoidal, using the project ellipsoid)
* `set_raster_style`   - Raster Layer Properties > Symbology (gray, pseudocolor, multiband color, hillshade)
* `manage_layer_style` - Layer Styles: Load / Save Style (QML, SLD) and Copy / Paste Style
* `run_pyqgis`         - Python Console: anything else QGIS can do, opened in the console editor for the user to run
"""

from __future__ import annotations

import logging
import math
from typing import Any

from ..core.brand import PRODUCT, LOG_NAME
from ..core.compat import clean_attr_value, is_raster_layer, is_vector_layer, make_coord_transform, qt_enum
from ..core.connected_folders import resolve_in_connected_folders
from ..core.safe_export import export_tool, write_new_files
from ..core.settings import SettingsStore
from ..core.spatial_harness import resolve_qgis_layer
from ..core.tool_registry import ToolRegistry, ToolSpec, arg_flag, overwrite_danger, tool_error
from .editing_tools import _canvas, _iface, _parse_crs, _project, _refresh, _target_layer



def _is_polygon(geometry_type: Any) -> bool:
    """Polygon geometry type across QGIS 3 (QgsWkbTypes.PolygonGeometry) and QGIS 4 (Qgis.GeometryType.Polygon)."""
    value = getattr(geometry_type, "value", geometry_type)
    try:
        return int(value) == 2
    except (TypeError, ValueError):
        return False


# --------------------------------------------------------------------------------------------- identify

def _identify_at_point(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import QgsFeatureRequest, QgsGeometry, QgsPointXY, QgsRectangle

    try:
        x, y = float(args["x"]), float(args["y"])
    except (KeyError, TypeError, ValueError):
        return tool_error("`x` and `y` are required (longitude/latitude when crs is EPSG:4326).", code="BAD_ARGUMENT")
    src = _parse_crs(args.get("crs") or "EPSG:4326")
    if src is None:
        return tool_error(f"Unknown CRS '{args.get('crs')}'.", code="BAD_CRS")
    proj = _project()
    max_feats = max(1, min(50, int(args.get("max_features") or 10)))
    tol_m = float(args["tolerance_m"]) if args.get("tolerance_m") not in (None, "") else None
    mc = _canvas()
    if tol_m is None:
        tol_m = 10.0
        if mc is not None and not mc.mapSettings().destinationCrs().isGeographic():
            tol_m = max(0.5, 5 * float(mc.mapUnitsPerPixel()))  # 5 pixels, like the Identify tool

    if args.get("layers"):
        layers = [resolve_qgis_layer(str(r)) for r in args["layers"]]
        missing = [str(r) for r, l in zip(args["layers"], layers) if l is None]
        if missing:
            return tool_error(f"Layers not found: {', '.join(missing)}", code="LAYER_NOT_FOUND")
    else:
        root = proj.layerTreeRoot()
        layers = [n.layer() for n in root.findLayers() if n.layer() is not None and n.isVisible()]

    results: list[dict[str, Any]] = []
    for lyr in layers:
        xf = make_coord_transform(src, lyr.crs(), proj) if lyr.crs().isValid() and lyr.crs() != src else None
        pt = xf.transform(QgsPointXY(x, y)) if xf else QgsPointXY(x, y)
        if is_vector_layer(lyr):
            tol = tol_m / 111_320.0 if lyr.crs().isGeographic() else tol_m
            rect = QgsRectangle(pt.x() - tol, pt.y() - tol, pt.x() + tol, pt.y() + tol)
            probe = QgsGeometry.fromPointXY(pt)
            polygon = _is_polygon(lyr.geometryType())
            hits = []
            for feat in lyr.getFeatures(QgsFeatureRequest().setFilterRect(rect)):
                g = feat.geometry()
                if g is None or g.isNull():
                    continue
                if (polygon and g.intersects(probe)) or (not polygon and g.distance(probe) <= tol):
                    hits.append({"fid": feat.id(), **{f.name(): clean_attr_value(feat[f.name()]) for f in lyr.fields()}})
                    if len(hits) >= max_feats:
                        break
            if hits:
                results.append({"layer": lyr.name(), "kind": "vector", "features": hits})
        elif is_raster_layer(lyr):
            prov = lyr.dataProvider()
            if not lyr.extent().contains(pt):
                continue
            values = {}
            for band in range(1, lyr.bandCount() + 1):
                res = prov.sample(pt, band)
                val, ok = (res if isinstance(res, tuple) else (res, True))
                values[lyr.bandName(band) or f"Band {band}"] = clean_attr_value(val) if ok else None
            results.append({"layer": lyr.name(), "kind": "raster", "values": values})
    return {"point": [x, y], "crs": src.authid(), "tolerance_m": round(tol_m, 3), "results": results,
            "note": "" if results else "Nothing found at this location in the searched layers."}


# --------------------------------------------------------------------------------------------- measure

def _measure(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import QgsDistanceArea, QgsGeometry, QgsPointXY

    src = _parse_crs(args.get("crs") or "EPSG:4326")
    if src is None:
        return tool_error(f"Unknown CRS '{args.get('crs')}'.", code="BAD_CRS")
    mode = str(args.get("mode") or "").strip().lower()
    if args.get("geometry_wkt"):
        geom = QgsGeometry.fromWkt(str(args["geometry_wkt"]))
        if geom is None or geom.isNull():
            return tool_error("`geometry_wkt` is not valid WKT.", code="BAD_GEOMETRY")
    else:
        try:
            pts = [QgsPointXY(float(p[0]), float(p[1])) for p in args.get("points") or []]
        except (TypeError, ValueError, IndexError):
            return tool_error("`points` must be a list of [x, y].", code="BAD_ARGUMENT")
        if mode == "area":
            if len(pts) < 3:
                return tool_error("Measure Area needs at least 3 points.", code="BAD_ARGUMENT")
            geom = QgsGeometry.fromPolygonXY([pts + [pts[0]]])
        else:
            if len(pts) < 2:
                return tool_error("Measure Line needs at least 2 points.", code="BAD_ARGUMENT")
            geom = QgsGeometry.fromPolylineXY(pts)
    proj = _project()
    da = QgsDistanceArea()
    da.setSourceCrs(src, proj.transformContext())
    ellipsoid = proj.ellipsoid()
    da.setEllipsoid(ellipsoid if ellipsoid and ellipsoid.upper() != "NONE" else "EPSG:7030")
    out: dict[str, Any] = {"ellipsoid": da.ellipsoid(), "crs": src.authid()}
    is_area = mode == "area" or (not mode and _is_polygon(geom.type()))
    if is_area:
        m2 = float(da.measureArea(geom))
        out.update({"area_m2": round(m2, 3), "area_ha": round(m2 / 1e4, 4), "area_km2": round(m2 / 1e6, 6),
                    "perimeter_m": round(float(da.measurePerimeter(geom)), 3)})
    else:
        m = float(da.measureLength(geom))
        out.update({"length_m": round(m, 3), "length_km": round(m / 1000, 6)})
        if not geom.isMultipart():
            line = geom.asPolyline()
            out["segments_m"] = [round(float(da.measureLine(line[i], line[i + 1])), 3) for i in range(len(line) - 1)][:100]
    return out


# --------------------------------------------------------------------------------------------- raster symbology

def _ramp(name: str) -> tuple[Any, dict[str, Any] | None]:
    from qgis.core import QgsStyle

    style = QgsStyle.defaultStyle()
    names = list(style.colorRampNames())
    match = next((n for n in names if n.lower() == name.lower()), None)
    if match is None:
        return None, tool_error(f"Color ramp '{name}' not found.", code="BAD_ARGUMENT", available=names[:80])
    return style.colorRamp(match), None


def _band_min_max(prov: Any, band: int, args: dict[str, Any]) -> tuple[float, float]:
    lo, hi = args.get("min"), args.get("max")
    if lo is None or hi is None:
        stats = prov.bandStatistics(band)
        lo = stats.minimumValue if lo is None else lo
        hi = stats.maximumValue if hi is None else hi
    return float(lo), float(hi)


def _stretch(prov: Any, band: int, lo: float, hi: float) -> Any:
    from qgis.core import QgsContrastEnhancement

    ce = QgsContrastEnhancement(prov.dataType(band))
    ce.setContrastEnhancementAlgorithm(
        qt_enum(QgsContrastEnhancement, "ContrastEnhancementAlgorithm.StretchToMinimumMaximum", "StretchToMinimumMaximum"))
    ce.setMinimumValue(lo)
    ce.setMaximumValue(hi)
    return ce


_RASTER_KINDS = {"singlebandpseudocolor": "singleband_pseudocolor", "singlebandgray": "singleband_gray",
                 "multibandcolor": "multiband_color", "hillshade": "hillshade"}
# The arguments that only one renderer uses
_KIND_OF_ARGUMENT = {
    **dict.fromkeys(("color_ramp", "invert", "classification", "classes"), "singleband_pseudocolor"),
    **dict.fromkeys(("red_band", "green_band", "blue_band"), "multiband_color"),
    **dict.fromkeys(("azimuth", "altitude", "z_factor"), "hillshade"),
}


def _current_raster_style(renderer: Any) -> dict[str, Any]:
    """The style of the layer as arguments of `set_raster_style`, so that a call changes only what it names."""
    kind = _RASTER_KINDS.get(renderer.type()) if renderer is not None else None
    if kind is None:
        return {}
    if kind == "multiband_color":
        bands = {"red_band": renderer.redBand(), "green_band": renderer.greenBand(), "blue_band": renderer.blueBand()}
        return {"renderer": kind, **{k: b for k, b in bands.items() if b > 0}}
    style = {"renderer": kind, "band": renderer.usesBands()[0]}
    stretch = (math.nan, math.nan)
    if kind == "hillshade":
        style.update(azimuth=renderer.azimuth(), altitude=renderer.altitude(), z_factor=renderer.zFactor())
    elif kind == "singleband_pseudocolor":
        stretch = renderer.classificationMin(), renderer.classificationMax()
        shader = renderer.shader()
        ramp = shader.rasterShaderFunction().sourceColorRamp() if shader is not None else None
        if ramp is not None:
            style["ramp"] = ramp.clone()
    elif renderer.contrastEnhancement() is not None:
        contrast = renderer.contrastEnhancement()
        if contrast.contrastEnhancementAlgorithm() != qt_enum(type(contrast), "ContrastEnhancementAlgorithm.NoEnhancement", "NoEnhancement"):
            stretch = contrast.minimumValue(), contrast.maximumValue()
    if all(math.isfinite(v) for v in stretch):
        style["min"], style["max"] = stretch
    return style


def _set_raster_style(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import (
        Qgis,
        QgsColorRampShader,
        QgsHillshadeRenderer,
        QgsMultiBandColorRenderer,
        QgsRasterShader,
        QgsRectangle,
        QgsSingleBandGrayRenderer,
        QgsSingleBandPseudoColorRenderer,
    )

    lyr, err = _target_layer(args, vector=False)
    if err:
        return err
    if not is_raster_layer(lyr):
        return tool_error(f"'{lyr.name()}' is not a raster layer; use set_layer_style or apply_cartographic_theme.", code="NOT_A_RASTER_LAYER")
    opacity = args.get("opacity")
    given = {k: v for k, v in args.items() if k not in ("layer", "opacity") and v not in (None, "")}
    if not given:
        if opacity is None:
            return tool_error("Nothing to change: give renderer, color_ramp, band, min, max or opacity.", code="BAD_ARGUMENT")
        lyr.setOpacity(opacity)
        _refresh(lyr)
        return {"status": "ok", "layer": lyr.name(), "opacity": opacity}
    now = _current_raster_style(lyr.renderer())
    kind = given.get("renderer") or next((_KIND_OF_ARGUMENT[k] for k in given if k in _KIND_OF_ARGUMENT), None)
    if kind is None and "renderer" in now and ("band" in now or "band" not in given):
        kind = now["renderer"]
    kind = kind or "singleband_pseudocolor"
    if now.get("renderer") != kind or given.get("band", now.get("band")) != now.get("band"):
        now = {"band": now["band"]} if "band" in now else {}
    args = {**now, **given}
    prov = lyr.dataProvider()
    band = args.get("band", 1)
    if not 1 <= band <= lyr.bandCount():
        return tool_error(f"Band {band} does not exist (the layer has {lyr.bandCount()} bands).", code="BAD_ARGUMENT")
    info: dict[str, Any] = {}

    if kind == "singleband_pseudocolor":
        ramp, ramp_name = now.get("ramp"), args.get("color_ramp")
        if ramp is None or ramp_name:
            ramp_name = ramp_name or "Spectral"
            ramp, err = _ramp(ramp_name)
            if err:
                return err
        if args.get("invert"):
            ramp.invert()
        lo, hi = _band_min_max(prov, band, args)
        method = args.get("classification", "continuous")
        modes = {
            "continuous": ("ShaderClassificationMethod.Continuous", "Continuous"),
            "equal_interval": ("ShaderClassificationMethod.EqualInterval", "EqualInterval"),
            "quantile": ("ShaderClassificationMethod.Quantile", "Quantile"),
        }
        shader_fn = QgsColorRampShader(lo, hi)
        shader_fn.setSourceColorRamp(ramp.clone())
        interp = getattr(getattr(Qgis, "ShaderInterpolationMethod", None), "Linear", None)
        shader_fn.setColorRampType(interp if interp is not None else qt_enum(QgsColorRampShader, "Type.Interpolated", "Interpolated"))
        cls_enum = getattr(Qgis, "ShaderClassificationMethod", None)
        cls_val = getattr(cls_enum, modes[method][0].split(".")[1], None) if cls_enum is not None else getattr(QgsColorRampShader, modes[method][1])
        shader_fn.setClassificationMode(cls_val)
        classes = int(args.get("classes") or (0 if method == "continuous" else 5))
        shader_fn.classifyColorRamp(classes, band, QgsRectangle(), prov)
        shader = QgsRasterShader()
        shader.setRasterShaderFunction(shader_fn)
        renderer = QgsSingleBandPseudoColorRenderer(prov, band, shader)
        renderer.setClassificationMin(lo)
        renderer.setClassificationMax(hi)
        info = {"min": lo, "max": hi, "color_ramp": ramp_name or "unchanged", "classes": len(shader_fn.colorRampItemList())}
    elif kind == "singleband_gray":
        lo, hi = _band_min_max(prov, band, args)
        renderer = QgsSingleBandGrayRenderer(prov, band)
        renderer.setContrastEnhancement(_stretch(prov, band, lo, hi))
        info = {"min": lo, "max": hi}
    elif kind == "multiband_color":
        bands = [int(args.get(k) or d) for k, d in (("red_band", 1), ("green_band", 2), ("blue_band", 3))]
        if max(bands) > lyr.bandCount():
            return tool_error(f"The layer has only {lyr.bandCount()} bands.", code="BAD_ARGUMENT")
        renderer = QgsMultiBandColorRenderer(prov, *bands)
        setters = (renderer.setRedContrastEnhancement, renderer.setGreenContrastEnhancement, renderer.setBlueContrastEnhancement)
        for setter, b in zip(setters, bands):
            setter(_stretch(prov, b, *_band_min_max(prov, b, args)))
        info = {"bands_rgb": bands}
    else:
        renderer = QgsHillshadeRenderer(prov, band, args.get("azimuth", 315), args.get("altitude", 45))
        renderer.setZFactor(args.get("z_factor", 1))
        info = {"azimuth": renderer.azimuth(), "altitude": renderer.altitude()}

    lyr.setRenderer(renderer)
    if opacity is not None:
        lyr.setOpacity(opacity)
    _refresh(lyr)
    _refresh_legend(lyr)
    return {"status": "ok", "layer": lyr.name(), "renderer": kind, "band": band, **info}


def _refresh_legend(layer: Any) -> None:
    iface = _iface()
    try:
        view = iface.layerTreeView() if iface is not None else None
        if view is not None:
            view.refreshLayerSymbology(layer.id())
    except (AttributeError, RuntimeError):
        pass


# --------------------------------------------------------------------------------------------- layer styles

def _ok_pair(res: Any) -> tuple[bool, str]:
    """QGIS returns (msg, ok) or (ok, msg) or bool depending on the method and version."""
    if isinstance(res, tuple):
        flags = [v for v in res if isinstance(v, bool)]
        msgs = [v for v in res if isinstance(v, str)]
        return (flags[0] if flags else True), (msgs[0] if msgs else "")
    return bool(res), ""


@export_tool
def _manage_layer_style(args: dict[str, Any], settings: SettingsStore) -> dict[str, Any]:
    from qgis.PyQt.QtXml import QDomDocument

    lyr, err = _target_layer(args, vector=False)
    if err:
        return err
    action = str(args.get("action") or "").strip().lower()
    if action == "copy_from":
        src = resolve_qgis_layer(str(args.get("source_layer") or ""))
        if src is None:
            return tool_error(f"Source layer '{args.get('source_layer')}' not found.", code="LAYER_NOT_FOUND")
        doc = QDomDocument("qgis")
        src.exportNamedStyle(doc)
        ok, msg = _ok_pair(lyr.importNamedStyle(doc))
        if not ok:
            return tool_error(f"Paste Style failed: {msg}", code="STYLE_FAILED")
        _refresh(lyr); _refresh_legend(lyr)
        return {"status": "ok", "layer": lyr.name(), "style_from": src.name()}

    write = action.startswith("save")
    target, _cf, perr = resolve_in_connected_folders(str(args.get("path") or ""), require_write=write, settings=settings)
    if perr:
        return tool_error(perr, code="PATH_NOT_ALLOWED", suggestion="Style files are read from and written to Connected Folders only.")
    ext = ".qml" if action.endswith("qml") else ".sld"
    if not target.lower().endswith(ext):
        target += ext
    if write:
        if action == "save_sld" and not is_vector_layer(lyr):
            return tool_error("SLD export is only available for vector layers in QGIS.", code="NOT_A_VECTOR_LAYER")

        def save(path: str) -> str:
            ok, msg = _ok_pair(lyr.saveNamedStyle(path) if action == "save_qml" else lyr.saveSldStyle(path))
            return "" if ok else msg or "QGIS refused"

        write_new_files(target, save, arg_flag(args, "overwrite"))
    else:
        ok, msg = _ok_pair(lyr.loadNamedStyle(target) if action == "load_qml" else lyr.loadSldStyle(target))
        if not ok:
            return tool_error(f"{action} failed: {msg}", code="STYLE_FAILED")
        _refresh(lyr); _refresh_legend(lyr)
    return {"status": "ok", "layer": lyr.name(), "action": action, "path": target}


# --------------------------------------------------------------------------------------------- python console

def _console_editor(code: str, title: str) -> bool:
    """Open `code` in a new tab of the QGIS Python Console editor; True when it worked. Nothing is run."""
    try:
        from console import console as qconsole  # QGIS's own Python Console package
    except ImportError:
        return False
    widget = None
    try:
        dock = getattr(qconsole, "_console", None)
        if dock is None or not dock.isUserVisible():
            qconsole.show_console()  # creates the console, or shows it when it is hidden
            dock = getattr(qconsole, "_console", None)
        widget = getattr(dock, "console", None)
        tabs = getattr(widget, "tabEditorWidget", None)
        if tabs is None:
            return False
        tabs.newTabEditor(tabName=title[:40])
        tab = tabs.currentWidget()
        editor = getattr(tab, "_editor", None) or getattr(tab, "newEditor", None) or getattr(tab, "editor", None)
        if editor is None or not hasattr(editor, "setText"):
            return False
        editor.setText(code)
        button = getattr(widget, "showEditorButton", None) or getattr(widget, "show_editor_action", None)  # QGIS 3 / QGIS 4
        if button is not None and not button.isChecked():
            button.setChecked(True)  # show the editor pane next to the console
        return True
    except (AttributeError, RuntimeError, TypeError) as exc:
        logging.getLogger(LOG_NAME).debug("Python Console editor unavailable: %s", exc)
        return False


def _copy_to_clipboard(text: str) -> bool:
    try:
        from qgis.PyQt.QtWidgets import QApplication
        clip = QApplication.clipboard()
        if clip is None:
            return False
        clip.setText(text)
        return True
    except (ImportError, RuntimeError) as exc:
        logging.getLogger(LOG_NAME).debug("Clipboard unavailable: %s", exc)
        return False


def _run_pyqgis(args: dict[str, Any]) -> dict[str, Any]:
    """Hand PyQGIS code to the QGIS Python Console: the user reviews it and clicks Run Script.

    The plugin never executes the code itself (no exec/eval), so the user stays the one who runs it.
    """
    code = str(args.get("code") or "")
    if not code.strip():
        return tool_error("`code` is required.", code="BAD_ARGUMENT")
    purpose = " ".join(str(args.get("purpose") or "").split())[:200]
    header = f"# Proposed by an AI agent through {PRODUCT}. Review it, then click Run Script in this editor.\n"
    if purpose:
        header += f"# Purpose: {purpose}\n"
    script = f"{header}\n{code.rstrip()}\n"
    opened = _console_editor(script, purpose or "AI script")
    copied = _copy_to_clipboard(script)
    if not opened and not copied:
        return tool_error("Could not open the QGIS Python Console or the clipboard.", code="CONSOLE_UNAVAILABLE",
                          suggestion="Give the user the code in your reply so they can paste it into Plugins > Python Console.")
    where = ("in a new tab of the Python Console editor (Plugins > Python Console)" if opened
             else "on the clipboard; the Python Console editor could not be opened")
    return {
        "status": "waiting_for_user",
        "ran": False,
        "opened_in_console": opened,
        "copied_to_clipboard": copied,
        "instruction": (f"The code is {where}. It has NOT been run. Ask the user to review it and click Run Script, "
                        "then check the result with the other tools (get_project_context, list_layers, get_features, "
                        "render_map...). Do not assume it ran or succeeded until the user confirms."),
    }


# --------------------------------------------------------------------------------------------- registration

def register_qgis_desktop_tools(registry: ToolRegistry, settings: SettingsStore) -> None:
    registry.register(ToolSpec(
        name="identify_at_point",
        category="project",
        danger="read",
        description=("Identify Features: attributes of vector features and pixel values of raster bands at a location "
                     "(searches visible layers unless `layers` is given). Coordinates in `crs` (default EPSG:4326)."),
        parameters={"type": "object", "properties": {
            "x": {"type": "number", "description": "X / longitude."},
            "y": {"type": "number", "description": "Y / latitude."},
            "crs": {"type": "string", "description": "CRS of x/y (default 'EPSG:4326')."},
            "layers": {"type": "array", "items": {"type": "string"}, "description": "Limit to these layers (names or IDs)."},
            "tolerance_m": {"type": "number", "description": "Search radius in meters for points and lines (default: 5 pixels of the Map Canvas)."},
            "max_features": {"type": "integer", "minimum": 1, "maximum": 50},
        }, "required": ["x", "y"]},
        handler=_identify_at_point,
    ))
    registry.register(ToolSpec(
        name="measure",
        category="project",
        danger="read",
        description=("Measure Line / Measure Area on the ellipsoid (project ellipsoid, WGS84 fallback): length and segment "
                     "lengths of a path, or area (m², ha, km²) and perimeter of a polygon, from points or WKT."),
        parameters={"type": "object", "properties": {
            "mode": {"type": "string", "enum": ["distance", "area"], "description": "Default: distance for points, by geometry type for WKT."},
            "points": {"type": "array", "items": {"type": "array", "items": {"type": "number"}}, "description": "[[x, y], ...]."},
            "geometry_wkt": {"type": "string", "description": "LineString or Polygon WKT instead of points."},
            "crs": {"type": "string", "description": "CRS of the coordinates (default 'EPSG:4326')."},
        }},
        handler=_measure,
    ))
    registry.register(ToolSpec(
        name="set_raster_style",
        category="cartography",
        danger="write",
        description=("Raster Layer Properties > Symbology: Singleband pseudocolor (QGIS color ramp, continuous / equal "
                     "interval / quantile), Singleband gray, Multiband color (RGB bands), or Hillshade, with min/max stretch. "
                     "Settings that are not given stay as they are."),
        parameters={"type": "object", "properties": {
            "layer": {"type": "string", "description": "Raster layer name or ID (default: active layer)."},
            "renderer": {"type": "string", "enum": ["singleband_pseudocolor", "singleband_gray", "multiband_color", "hillshade"],
                         "description": "Default: the renderer that the other arguments belong to, else the current one."},
            "band": {"type": "integer", "description": "Band number (default: the current band, else 1)."},
            "color_ramp": {"type": "string", "description": "QGIS color ramp name, e.g. Spectral, Viridis, RdYlGn, Greys, Magma, Turbo."},
            "invert": {"type": "boolean", "description": "Invert the color ramp."},
            "classification": {"type": "string", "enum": ["continuous", "equal_interval", "quantile"]},
            "classes": {"type": "integer", "description": "Number of classes (equal_interval / quantile)."},
            "min": {"type": "number", "description": "Stretch minimum (default for a new renderer: band minimum)."},
            "max": {"type": "number", "description": "Stretch maximum (default for a new renderer: band maximum)."},
            "red_band": {"type": "integer"}, "green_band": {"type": "integer"}, "blue_band": {"type": "integer"},
            "azimuth": {"type": "number", "description": "Hillshade light direction (default 315)."},
            "altitude": {"type": "number", "description": "Hillshade light altitude (default 45)."},
            "z_factor": {"type": "number", "description": "Hillshade Z factor (default 1)."},
            "opacity": {"type": "number", "minimum": 0, "maximum": 1},
        }},
        handler=_set_raster_style,
    ))
    registry.register(ToolSpec(
        name="manage_layer_style",
        category="cartography",
        danger="write",
        dynamic_danger=overwrite_danger,
        description=("Layer Styles: Save Style / Load Style as QML or SLD in a Connected Folder, or Copy Style from another "
                     "layer and paste it onto this one."),
        parameters={"type": "object", "properties": {
            "layer": {"type": "string", "description": "Target layer (default: active layer)."},
            "action": {"type": "string", "enum": ["save_qml", "load_qml", "save_sld", "load_sld", "copy_from"]},
            "path": {"type": "string", "description": "Style file path inside a Connected Folder."},
            "overwrite": {"type": "boolean", "description": "For save_qml and save_sld: replace an existing file (default false). Only when the user asked for it."},
            "source_layer": {"type": "string", "description": "For copy_from: the layer whose style is copied."},
        }, "required": ["action"]},
        handler=lambda a: _manage_layer_style(a, settings),
    ))
    registry.register(ToolSpec(
        name="run_pyqgis",
        category="project",
        danger="read",
        description=("Python Console: write PyQGIS code for anything no other tool covers (plugins, layout items, "
                     "temporal controller, mesh, annotations...). The code is opened in the QGIS Python Console editor "
                     "and copied to the clipboard; it is NOT run by this tool. The user reviews it and clicks Run Script, "
                     "so check the effect afterwards with the other tools. In the code, use `iface`, "
                     "`QgsProject.instance()`, `processing` and Qgs* classes as in the Python Console. Prefer the "
                     "dedicated tools when one exists."),
        parameters={"type": "object", "properties": {
            "code": {"type": "string", "description": "PyQGIS code for the user to review and run in the Python Console."},
            "purpose": {"type": "string", "description": "One sentence for the user explaining what the code does."},
        }, "required": ["code", "purpose"]},
        handler=_run_pyqgis,
    ))
