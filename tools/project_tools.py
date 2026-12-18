# SPDX-License-Identifier: GPL-2.0-or-later
"""
Core QGIS Project, Layer Inspection, Expression, Selection, Layer Tree, and Data I/O Tools.
"""

from __future__ import annotations

import math
import os
from typing import Any

from ..core.compat import (
    CARTOGRAPHIC_TIER_NAMES,
    add_layer_cartographic,
    build_no_geom_request,
    clean_attr_value,
    expression_problem,
    fast_feature_count,
    is_raster_layer,
    is_run_cancelled,
    is_vector_layer,
    layer_cartographic_rank,
    make_coord_transform,
    qgis_no_geometry_flag,
    sanitize_windows_filename,
    sort_layer_tree_cartographic,
    stop_and_wait_canvas_rendering,
    sync_canvas_after_layer_load,
)
from ..core.safe_export import (
    FILE_DRIVERS,
    ExportError,
    check_file_type,
    export_files,
    export_tables,
    export_tool,
    file_extension,
    file_notes,
    output_crs,
    vector_layers,
)
from ..core.spatial_harness import layer_wgs84_bounds, resolve_qgis_layer
from ..core.tool_registry import ToolRegistry, ToolSpec, arg_flag, overwrite_danger, tool_error
from ..core.unsaved_work import removal_losses, removal_notices


MAX_CONTEXT_LAYERS = 40


def collect_live_project_context() -> dict[str, Any]:
    """Builds compact automatic spatial telemetry `<qgis_project_context>` for every user turn."""
    try:
        import qgis.utils
        from qgis.core import QgsProject, QgsWkbTypes
        proj = QgsProject.instance()
        if proj is None:
            return {}
        iface = getattr(qgis.utils, "iface", None)
        canvas_info: dict[str, Any] = {}
        if iface is not None and iface.mapCanvas() is not None:
            mc = iface.mapCanvas()
            ext = mc.extent()
            canvas_info = {
                "crs": mc.mapSettings().destinationCrs().authid(),
                "extent": [round(ext.xMinimum(), 5), round(ext.yMinimum(), 5), round(ext.xMaximum(), 5), round(ext.yMaximum(), 5)],
                "scale": round(float(mc.scale()), 1),
            }

        layers_out: list[dict[str, Any]] = []
        root = proj.layerTreeRoot()
        ordered_lyrs: list[Any] = []
        seen_ids: set[str] = set()
        if root is not None and hasattr(root, "findLayers"):
            for tn in list(root.findLayers() or []):
                tl = tn.layer()
                if tl is not None and tl.id() not in seen_ids:
                    ordered_lyrs.append(tl)
                    seen_ids.add(tl.id())
        for ml in list(proj.mapLayers().values()):
            if ml.id() not in seen_ids:
                ordered_lyrs.append(ml)
                seen_ids.add(ml.id())
        for lyr in ordered_lyrs[:MAX_CONTEXT_LAYERS]:
            node = root.findLayer(lyr.id()) if root else None
            vis = bool(node.isVisible()) if node is not None else True
            row: dict[str, Any] = {
                "name": lyr.name(),
                "id": lyr.id(),
                "visible": vis,
                "crs": lyr.crs().authid() if lyr.crs().isValid() else "UNKNOWN",
                "is_geographic_degrees": bool(lyr.crs().isValid() and lyr.crs().isGeographic()),
                "provider": lyr.providerType(),
            }
            if is_vector_layer(lyr):
                row["kind"] = "vector"
                row["geometry"] = QgsWkbTypes.geometryDisplayString(lyr.geometryType())
                fc_fast = fast_feature_count(lyr)
                row["features"] = fc_fast if fc_fast is not None else "remote_stream"
                row["selected"] = int(lyr.selectedFeatureCount()) if hasattr(lyr, "selectedFeatureCount") else 0
                row["fields"] = [f.name() for f in lyr.fields()][:25]
            elif is_raster_layer(lyr):
                row["kind"] = "raster"
                row["bands"] = int(lyr.bandCount())
                row["width_px"] = int(lyr.width())
                row["height_px"] = int(lyr.height())
            else:
                row["kind"] = "other"
            layers_out.append(row)

        out = {
            # which project this QGIS has open: with two QGIS windows the agent can tell them apart
            "project_name": proj.title() or proj.baseName() or None,
            "project_file": proj.fileName() or "(unsaved project)",
            "project_crs": proj.crs().authid() if proj.crs().isValid() else None,
            "ellipsoid": proj.ellipsoid() if proj.ellipsoid() and proj.ellipsoid() != "NONE" else None,
            "canvas": canvas_info,
            "layer_count": len(proj.mapLayers()),
            "layers": layers_out,
        }
        if len(ordered_lyrs) > len(layers_out):
            out["layers_omitted"] = len(ordered_lyrs) - len(layers_out)
            out["note"] = f"Only the first {len(layers_out)} layers are listed; call `get_layer_info` for the others."
        return out
    except Exception:
        return {}


def _get_project_context(_args: dict[str, Any]) -> dict[str, Any]:
    return collect_live_project_context()


def _list_layers(args: dict[str, Any]) -> dict[str, Any]:
    include_ext = bool(args.get("include_extent", True))
    ctx = collect_live_project_context()
    if include_ext:
        for row in ctx.get("layers", []):
            lyr = resolve_qgis_layer(row["id"])
            if lyr is not None:
                wb = layer_wgs84_bounds(lyr)
                if wb:
                    row["bbox_wgs84"] = [round(v, 5) for v in wb]
    return {"count": ctx.get("layer_count", 0), "layers": ctx.get("layers", [])}


def _get_layer_info(args: dict[str, Any]) -> dict[str, Any]:
    ref = str(args.get("layer") or "").strip()
    lyr = resolve_qgis_layer(ref)
    if lyr is None:
        return tool_error(f"Layer '{ref}' not found.", code="LAYER_NOT_FOUND")
    from qgis.core import QgsWkbTypes

    ext = lyr.extent()
    info: dict[str, Any] = {
        "name": lyr.name(),
        "id": lyr.id(),
        "provider": lyr.providerType(),
        "crs": lyr.crs().authid() if lyr.crs().isValid() else "UNKNOWN",
        "is_geographic_degrees": bool(lyr.crs().isValid() and lyr.crs().isGeographic()),
        "extent_native": [ext.xMinimum(), ext.yMinimum(), ext.xMaximum(), ext.yMaximum()] if (ext and not ext.isNull()) else None,
        "bbox_wgs84": layer_wgs84_bounds(lyr),
    }
    if is_vector_layer(lyr):
        info["kind"] = "vector"
        info["geometry_type"] = QgsWkbTypes.geometryDisplayString(lyr.geometryType())
        info["wkb_type"] = QgsWkbTypes.displayString(lyr.wkbType())
        fc_info = fast_feature_count(lyr)
        info["feature_count"] = fc_info if fc_info is not None else "remote_stream"
        info["selected_count"] = int(lyr.selectedFeatureCount()) if hasattr(lyr, "selectedFeatureCount") else 0
        info["fields"] = [
            {"name": f.name(), "type": f.typeName(), "is_numeric": bool(f.isNumeric()), "length": f.length(), "precision": f.precision()}
            for f in lyr.fields()
        ]
    elif is_raster_layer(lyr):
        info["kind"] = "raster"
        info["band_count"] = int(lyr.bandCount())
        info["width_px"] = int(lyr.width())
        info["height_px"] = int(lyr.height())
        info["pixel_size_x"] = lyr.rasterUnitsPerPixelX()
        info["pixel_size_y"] = lyr.rasterUnitsPerPixelY()
    return info


def _get_features(args: dict[str, Any]) -> dict[str, Any]:
    ref = str(args.get("layer") or "").strip()
    lyr = resolve_qgis_layer(ref)
    if lyr is None or not hasattr(lyr, "getFeatures"):
        return tool_error(f"Vector layer '{ref}' not found.", code="LAYER_NOT_FOUND")
    from qgis.core import QgsFeatureRequest

    expr = str(args.get("expression") or "").strip()
    limit = max(1, min(500, int(args.get("limit") or 50)))
    offset = max(0, int(args.get("offset") or 0))
    include_geom = bool(args.get("include_geometry_wkt", False))
    cols = [str(c).strip() for c in (args.get("fields") or []) if str(c).strip()]

    req = QgsFeatureRequest()
    if expr:
        problem = expression_problem(expr, lyr)
        if problem:
            return tool_error(problem, code="BAD_EXPRESSION", suggestion="Fix the expression; field names are case-sensitive.")
        req.setFilterExpression(expr)
    if not include_geom:
        req.setFlags(qgis_no_geometry_flag())

    all_fnames = [f.name() for f in lyr.fields()]
    keep_fnames = [c for c in cols if c in all_fnames] if cols else all_fnames

    rows: list[dict[str, Any]] = []
    seen = 0
    for feat in lyr.getFeatures(req):
        if seen < offset:
            seen += 1
            continue
        rec: dict[str, Any] = {"_fid": int(feat.id())}
        for fn in keep_fnames:
            rec[fn] = clean_attr_value(feat[fn])
        if include_geom and feat.hasGeometry():
            rec["_wkt"] = feat.geometry().asWkt(6)[:800]
        rows.append(rec)
        seen += 1
        if len(rows) >= limit:
            break

    return {"layer": lyr.name(), "returned": len(rows), "offset": offset, "features": rows}


def _get_field_statistics(args: dict[str, Any]) -> dict[str, Any]:
    ref = str(args.get("layer") or "").strip()
    field = str(args.get("field") or "").strip()
    lyr = resolve_qgis_layer(ref)
    if lyr is None or not hasattr(lyr, "fields"):
        return tool_error(f"Vector layer '{ref}' not found.", code="LAYER_NOT_FOUND")
    from qgis.core import QgsField
    flds = lyr.fields()
    idx = flds.indexFromName(field)
    if idx < 0:
        return tool_error(f"Field '{field}' not found on '{lyr.name()}'. Available: {[f.name() for f in flds]}")

    fld = QgsField(flds.field(idx))
    req_attr = build_no_geom_request([idx])
    nulls = 0
    if fld.isNumeric():
        vals: list[float] = []
        for r_i, feat in enumerate(lyr.getFeatures(req_attr)):
            if (r_i & 1023) == 0 and is_run_cancelled():
                return tool_error("Statistics scan cancelled by user.", code="CANCELLED")
            v = clean_attr_value(feat[idx])
            if v is None:
                nulls += 1
                continue
            try:
                fv = float(v)
                if math.isfinite(fv):
                    vals.append(fv)
                else:
                    nulls += 1
            except (TypeError, ValueError):
                nulls += 1
        if not vals:
            return {"layer": lyr.name(), "field": field, "count": 0, "null_count": nulls}
        vals.sort()
        n = len(vals)
        mean = sum(vals) / n
        median = vals[n // 2] if n % 2 == 1 else 0.5 * (vals[n // 2 - 1] + vals[n // 2])
        stdev = math.sqrt(sum((x - mean) ** 2 for x in vals) / n)
        return {
            "layer": lyr.name(),
            "field": field,
            "type": "numeric",
            "count": n,
            "null_count": nulls,
            "min": vals[0],
            "max": vals[-1],
            "sum": sum(vals),
            "mean": mean,
            "median": median,
            "stdev": stdev,
        }

    freq: dict[str, int] = {}
    for r_i, feat in enumerate(lyr.getFeatures(req_attr)):
        if (r_i & 1023) == 0 and is_run_cancelled():
            return tool_error("Statistics scan cancelled by user.", code="CANCELLED")
        v = clean_attr_value(feat[idx])
        if v is None or str(v) == "":
            nulls += 1
        else:
            k = str(v)
            freq[k] = freq.get(k, 0) + 1
    top = sorted(freq.items(), key=lambda item: (-item[1], item[0]))[:30]
    return {
        "layer": lyr.name(),
        "field": field,
        "type": "categorical",
        "unique_count": len(freq),
        "null_count": nulls,
        "top_values": [{"value": k, "count": c} for k, c in top],
    }


def _evaluate_expression(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import QgsExpression, QgsExpressionContext, QgsExpressionContextUtils

    expr_str = str(args.get("expression") or "").strip()
    ref = str(args.get("layer") or "").strip()
    lyr = resolve_qgis_layer(ref) if ref else None
    if ref and lyr is None:
        return tool_error(f"Layer '{ref}' not found.", code="LAYER_NOT_FOUND", suggestion="Call `list_layers` for the exact names.")
    problem = expression_problem(expr_str, lyr if lyr is not None and hasattr(lyr, "getFeatures") else None)
    if problem:
        return tool_error(problem, code="BAD_EXPRESSION", suggestion="Fix the expression; field names are case-sensitive.")
    exp = QgsExpression(expr_str)
    ctx = QgsExpressionContext()
    ctx.appendScopes(QgsExpressionContextUtils.globalProjectLayerScopes(lyr))
    if lyr is not None and hasattr(lyr, "getFeatures"):
        limit = max(1, min(50, int(args.get("limit") or 10)))
        exp.prepare(ctx)
        out = []
        for feat in lyr.getFeatures():
            ctx.setFeature(feat)
            val = exp.evaluate(ctx)
            if exp.hasEvalError():
                return tool_error(f"Expression error on feature {feat.id()}: {exp.evalErrorString()}", code="BAD_EXPRESSION")
            out.append({"fid": int(feat.id()), "value": clean_attr_value(val)})
            if len(out) >= limit:
                break
        return {"expression": expr_str, "layer": lyr.name(), "results": out}
    val = exp.evaluate(ctx)
    if exp.hasEvalError():
        return tool_error(f"Evaluation error: {exp.evalErrorString()}", code="BAD_EXPRESSION")
    return {"expression": expr_str, "value": clean_attr_value(val)}


def _select_features(args: dict[str, Any]) -> dict[str, Any]:
    lyr = resolve_qgis_layer(str(args.get("layer") or ""))
    if lyr is None or not hasattr(lyr, "selectByExpression"):
        return tool_error("Vector layer not found.")
    if bool(args.get("clear", False)):
        lyr.removeSelection()
        return {"layer": lyr.name(), "selected_count": 0}
    expr = str(args.get("expression") or "").strip()
    problem = expression_problem(expr, lyr)
    if problem:
        return tool_error(problem, code="BAD_EXPRESSION", suggestion="Fix the expression; field names are case-sensitive.")
    lyr.selectByExpression(expr)
    return {"layer": lyr.name(), "expression": expr, "selected_count": int(lyr.selectedFeatureCount())}


def _zoom_to_layer(args: dict[str, Any]) -> dict[str, Any]:
    import qgis.utils
    from qgis.core import QgsProject

    lyr = resolve_qgis_layer(str(args.get("layer") or ""))
    if lyr is None:
        return tool_error("Layer not found.")
    iface = getattr(qgis.utils, "iface", None)
    if iface is None or iface.mapCanvas() is None:
        return {"status": "ok", "layer": lyr.name(), "note": "Headless session"}
    mc = iface.mapCanvas()
    ext = lyr.extent()
    if bool(args.get("selected_only", False)) and hasattr(lyr, "boundingBoxOfSelected") and lyr.selectedFeatureCount() > 0:
        ext = lyr.boundingBoxOfSelected()
    dst_crs = mc.mapSettings().destinationCrs()
    if lyr.crs().isValid() and dst_crs.isValid() and lyr.crs() != dst_crs:
        xf = make_coord_transform(lyr.crs(), dst_crs, QgsProject.instance())
        ext = xf.transformBoundingBox(ext)
    ext.scale(1.06)
    mc.setExtent(ext)
    mc.refresh()
    return {"status": "ok", "layer": lyr.name()}


def _set_layer_visibility(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import QgsProject
    lyr = resolve_qgis_layer(str(args.get("layer") or ""))
    if lyr is None:
        return tool_error("Layer not found.")
    node = QgsProject.instance().layerTreeRoot().findLayer(lyr.id())
    if node is not None:
        node.setItemVisibilityChecked(bool(args.get("visible", True)))
    return {"status": "ok", "layer": lyr.name(), "visible": bool(args.get("visible", True))}


def _layer_to_remove(args: dict[str, Any]) -> tuple[Any, dict[str, Any] | None]:
    """(layer, error or None); a name that several layers have is refused, because only one of them is meant."""
    from qgis.core import QgsProject

    ref = str(args.get("layer") or "").strip()
    layer = resolve_qgis_layer(ref)
    if layer is None:
        return None, tool_error(f"Layer '{ref}' not found.", code="LAYER_NOT_FOUND", suggestion="Call `list_layers` for the exact names.")
    project = QgsProject.instance()
    same = [layer] if layer.id() == ref else project.mapLayersByName(ref) or [
        lyr for lyr in project.mapLayers().values() if lyr.name().strip().lower() == ref.lower()]
    if len(same) > 1:
        return None, tool_error(f"{len(same)} layers are called '{layer.name()}'. Nothing was removed.", code="AMBIGUOUS_LAYER",
                                suggestion="Find out which one is meant and call again with its ID.",
                                layers=[{"id": lyr.id(), "name": lyr.name(), "feature_count": fast_feature_count(lyr)} for lyr in same[:20]])
    return layer, None


def _is_removal(args: dict[str, Any]) -> bool:
    return args.get("action") == "remove_layer"


def _manage_layer_tree(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import QgsProject
    proj = QgsProject.instance()
    root = proj.layerTreeRoot()
    action = str(args.get("action") or "").strip().lower()
    if action == "create_group":
        gname = str(args.get("group_name") or "New Group").strip()
        grp = root.findGroup(gname) or root.addGroup(gname)
        return {"status": "ok", "group": grp.name()}
    if action == "move_to_group":
        lyr = resolve_qgis_layer(str(args.get("layer") or ""))
        if lyr is None:
            return tool_error("Layer not found.")
        gname = str(args.get("group_name") or "Group").strip()
        grp = root.findGroup(gname) or root.addGroup(gname)
        add_layer_cartographic(proj, lyr, target_group=grp)
        return {"status": "ok", "layer": lyr.name(), "group": gname}
    if action == "order_layers":
        gname = str(args.get("group_name") or "").strip()
        target_grp = root.findGroup(gname) if gname else root
        if gname and target_grp is None:
            return tool_error(f"Layer Group '{gname}' not found.")
        notes = sort_layer_tree_cartographic(target_grp, recursive=not bool(gname))
        return {"status": "ok", "ordered": bool(notes), "notes": notes or ["Layer Panel order already follows Point -> Line -> Polygon -> Raster -> Basemap."]}
    if action == "remove_layer":
        lyr, err = _layer_to_remove(args)
        if err:
            return err
        out, lost = {"status": "ok", "removed_layer": lyr.name()}, removal_losses(lyr)
        stop_and_wait_canvas_rendering()
        proj.removeMapLayer(lyr.id())
        return {**out, "lost": lost} if lost else out
    if action == "set_active_layer":
        import qgis.utils
        lyr = resolve_qgis_layer(str(args.get("layer") or ""))
        if lyr is None:
            return tool_error("Layer not found.")
        iface = getattr(qgis.utils, "iface", None)
        if iface is not None:
            iface.setActiveLayer(lyr)
        return {"status": "ok", "active_layer": lyr.name()}
    if action == "duplicate_layer":
        from qgis.core import QgsFeatureRequest
        from qgis.PyQt.QtXml import QDomDocument
        lyr = resolve_qgis_layer(str(args.get("layer") or ""))
        if lyr is None:
            return tool_error("Layer not found.")
        # Memory layers keep their features only in RAM: materialize a real copy, like Layers panel > Duplicate Layer
        dup = lyr.materialize(QgsFeatureRequest()) if lyr.providerType() == "memory" and hasattr(lyr, "materialize") else lyr.clone()
        doc = QDomDocument("qgis")
        lyr.exportNamedStyle(doc)
        dup.importNamedStyle(doc)
        dup.setName(str(args.get("new_name") or f"{lyr.name()} copy"))
        proj.addMapLayer(dup, False)
        node = root.findLayer(lyr.id())
        parent = node.parent() if node is not None else root
        idx = parent.children().index(node) if node is not None else 0
        parent.insertLayer(idx, dup)
        return {"status": "ok", "layer": dup.name(), "id": dup.id()}
    if action == "rename_group":
        grp = root.findGroup(str(args.get("group_name") or ""))
        if grp is None or not args.get("new_name"):
            return tool_error("rename_group needs an existing `group_name` and a `new_name`.")
        grp.setName(str(args["new_name"]))
        return {"status": "ok", "group": grp.name()}
    return tool_error(f"Unsupported action '{action}'.")


def _manage_bookmarks_and_themes(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import QgsProject
    proj = QgsProject.instance()
    action = str(args.get("action") or "list_themes").strip().lower()
    tc = proj.mapThemeCollection()
    if action == "list_themes":
        return {"map_themes": list(tc.mapThemes())}
    if action.endswith("_bookmark") or action == "list_bookmarks":
        return _bookmarks(action, args)
    if action == "apply_theme":
        tname = str(args.get("name") or "").strip()
        if tname not in tc.mapThemes():
            return tool_error(f"Map theme '{tname}' not found. Existing: {list(tc.mapThemes())}")
        root = proj.layerTreeRoot()
        model = None
        import qgis.utils
        iface = getattr(qgis.utils, "iface", None)
        if iface is not None and hasattr(iface, "layerTreeView"):
            model = iface.layerTreeView().layerTreeModel()
        if model is not None:
            tc.applyTheme(tname, root, model)
        return {"status": "ok", "applied_theme": tname}
    return {"map_themes": list(tc.mapThemes())}


_THEME_DANGER = {"apply_theme": "write", "add_bookmark": "write", "remove_bookmark": "destructive"}


def _bookmark_row(bookmark: Any, scope: str) -> dict[str, Any]:
    ext = bookmark.extent()
    return {"id": bookmark.id(), "name": bookmark.name(), "group": bookmark.group(), "scope": scope,
            "crs": ext.crs().authid() if ext.crs().isValid() else None,
            "extent": [round(v, 6) for v in (ext.xMinimum(), ext.yMinimum(), ext.xMaximum(), ext.yMaximum())]}


def _bookmarks(action: str, args: dict[str, Any]) -> dict[str, Any]:
    """Spatial Bookmarks: the project's own, plus the user's bookmarks for reading and zooming."""
    import qgis.utils
    from qgis.core import (QgsApplication, QgsBookmark, QgsCoordinateReferenceSystem, QgsProject, QgsRectangle,
                           QgsReferencedRectangle)

    project_bm = QgsProject.instance().bookmarkManager()
    managers = [("project", project_bm), ("user", QgsApplication.bookmarkManager())]
    if action == "list_bookmarks":
        return {"bookmarks": [_bookmark_row(b, scope) for scope, m in managers for b in m.bookmarks()]}
    iface = getattr(qgis.utils, "iface", None)
    canvas = iface.mapCanvas() if iface is not None else None
    name = str(args.get("name") or "").strip()
    if action == "add_bookmark":
        if not name:
            return tool_error("Give the bookmark a `name`.", code="BAD_ARGUMENT")
        extent = args.get("extent")
        if extent:
            crs = QgsCoordinateReferenceSystem(str(args.get("crs") or "")) if args.get("crs") else QgsProject.instance().crs()
            if not crs.isValid():
                return tool_error(f"Unknown CRS '{args.get('crs')}'.", code="BAD_ARGUMENT")
            rect = QgsReferencedRectangle(QgsRectangle(*[float(v) for v in extent]), crs)
        elif canvas is not None:
            rect = QgsReferencedRectangle(canvas.extent(), canvas.mapSettings().destinationCrs())
        else:
            return tool_error("Give `extent` [xmin, ymin, xmax, ymax]: there is no Map Canvas to take the view from.", code="BAD_ARGUMENT")
        bookmark = QgsBookmark()
        bookmark.setName(name)
        bookmark.setGroup(str(args.get("group") or ""))
        bookmark.setExtent(rect)
        added = project_bm.addBookmark(bookmark)  # (id, ok) in PyQGIS
        new_id, ok = added if isinstance(added, tuple) else (added, bool(added))
        if not ok:
            return tool_error(f"QGIS did not add the bookmark '{name}'.")
        return {"status": "ok", "id": new_id, "name": name, "scope": "project"}
    ref = str(args.get("id") or name)
    scopes = managers if action == "zoom_to_bookmark" else managers[:1]  # only the project's own bookmarks are removed
    found = [(scope, m, b) for scope, m in scopes for b in m.bookmarks() if ref in (b.id(), b.name())]
    if not found:
        return tool_error(f"Bookmark '{ref}' not found.", code="NOT_FOUND", suggestion="Call with action='list_bookmarks'.")
    if len(found) > 1:
        return tool_error(f"{len(found)} bookmarks are called '{ref}'. Nothing was done.", code="AMBIGUOUS_BOOKMARK",
                          bookmarks=[_bookmark_row(b, scope) for scope, _m, b in found])
    scope, manager, bookmark = found[0]
    if action == "remove_bookmark":
        manager.removeBookmark(bookmark.id())
        return {"status": "ok", "removed": bookmark.name()}
    if canvas is None:
        return {"status": "ok", "bookmark": _bookmark_row(bookmark, scope), "note": "Headless session: no Map Canvas to zoom."}
    canvas.setReferencedExtent(bookmark.extent())
    canvas.refresh()
    return {"status": "ok", "zoomed_to": bookmark.name()}


def _add_data(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import QgsProject, QgsRasterLayer, QgsVectorLayer

    uri = str(args.get("uri") or "").strip()
    if not uri:
        return tool_error("Provide `uri` (file path, /vsicurl/ COG URL, WFS/WMS/XYZ URI, or GeoJSON URL).")
    provider = str(args.get("provider") or "auto").strip().lower()
    name = str(args.get("name") or os.path.splitext(os.path.basename(uri.split("|")[0].rstrip("/")))[0] or "Layer").strip()

    lyr = None
    if provider == "auto":
        low = uri.lower()
        if any(low.endswith(ext) for ext in (".tif", ".tiff", ".img", ".asc", ".jp2", ".vrt")) or "type=xyz" in low:
            r_prov = "wms" if "type=xyz" in low else "gdal"
            lyr = QgsRasterLayer(uri, name, r_prov)
        else:
            lyr = QgsVectorLayer(uri, name, "ogr")
            if not lyr.isValid():
                lyr = QgsRasterLayer(uri, name, "gdal")
    elif provider in ("gdal", "wms", "wcs"):
        lyr = QgsRasterLayer(uri, name, provider)
    else:
        lyr = QgsVectorLayer(uri, name, provider)

    if lyr is None or not lyr.isValid():
        return tool_error(f"QGIS could not open `{uri}` with provider `{provider}`.")
    proj = QgsProject.instance()
    add_layer_cartographic(proj, lyr)
    canvas_sync = sync_canvas_after_layer_load(lyr, zoom_if_needed=True)
    tier = CARTOGRAPHIC_TIER_NAMES.get(layer_cartographic_rank(lyr), "layer")
    return {"status": "ok", "layer_name": lyr.name(), "layer_id": lyr.id(), "crs": lyr.crs().authid(), "cartographic_tier": tier, "canvas_sync": canvas_sync}


@export_tool
def _export_layer(args: dict[str, Any]) -> dict[str, Any]:
    from ..core.connected_folders import resolve_in_connected_folders

    def writable(path: str) -> str:
        resolved, _, err = resolve_in_connected_folders(path, require_write=True)
        if err:
            raise ExportError(err, "FOLDER_PERMISSION_DENIED")
        return resolved

    ref, raw_out = str(args.get("layer") or "").strip(), str(args.get("output_path") or "").strip()
    if not ref or not raw_out:
        raise ExportError("Provide both `layer` and `output_path`.", "MISSING_PATH")
    layer = vector_layers([ref])[0]
    path = writable(raw_out)
    if os.path.isdir(path):
        path = writable(os.path.join(path, sanitize_windows_filename(layer.name()) + ".gpkg"))
    elif not file_extension(path):
        path = writable(path + ".gpkg")
    ext = file_extension(path)
    check_file_type(ext)
    options = {"overwrite": arg_flag(args, "overwrite"), "crs": output_crs(args.get("target_crs"), [layer], ext)}
    if ext == ".gpkg":
        table = sanitize_windows_filename(str(args.get("table_name") or "").strip() or layer.name())
        row = export_tables([(layer, table)], path, **options)[0]
    else:
        row = export_files([(layer, path)], **options)[0]
        row.pop("file")
    return {"status": "ok", "output_path": path, "driver": FILE_DRIVERS[ext], **row, "notes": file_notes(ext)}


def register_project_tools(registry: ToolRegistry) -> None:
    registry.register(ToolSpec(
        name="get_project_context",
        category="project",
        danger="read",
        description="Read live QGIS project spatial telemetry: project CRS, ellipsoid, canvas extent & scale, and all layers with geometry types, CRS, feature counts, and fields.",
        parameters={"type": "object", "properties": {}},
        handler=_get_project_context,
    ))
    registry.register(ToolSpec(
        name="list_layers",
        category="project",
        danger="read",
        description="List all layers in the QGIS project with IDs, visibility, CRS, feature counts, and WGS84 bounding boxes.",
        parameters={"type": "object", "properties": {"include_extent": {"type": "boolean", "description": "Include WGS84 bounding boxes (default true)."}}},
        handler=_list_layers,
    ))
    registry.register(ToolSpec(
        name="get_layer_info",
        category="project",
        danger="read",
        description="Inspect full schema and spatial metadata of a vector or raster layer (fields, numeric types, CRS, units, native & WGS84 extent, pixel resolution).",
        parameters={"type": "object", "properties": {"layer": {"type": "string", "description": "Layer name or ID."}}, "required": ["layer"]},
        handler=_get_layer_info,
    ))
    registry.register(ToolSpec(
        name="get_features",
        category="project",
        danger="read",
        description="Query attribute rows (and optional WKT geometry) from a vector layer with QGIS expression filtering and pagination.",
        parameters={
            "type": "object",
            "properties": {
                "layer": {"type": "string", "description": "Vector layer name or ID."},
                "expression": {"type": "string", "description": "Optional QGIS filter expression (e.g. \"luas_ha > 10 AND kelas = 'A'\")."},
                "fields": {"type": "array", "items": {"type": "string"}, "description": "Optional subset of attribute columns."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 500, "description": "Max rows to return (default 50)."},
                "offset": {"type": "integer", "minimum": 0, "description": "Pagination offset (default 0)."},
                "include_geometry_wkt": {"type": "boolean", "description": "Include truncated WKT geometry (default false)."},
            },
            "required": ["layer"],
        },
        handler=_get_features,
    ))
    registry.register(ToolSpec(
        name="get_field_statistics",
        category="project",
        danger="read",
        description="Compute summary statistics (count, nulls, min, max, sum, mean, median, stdev for numeric; top frequency table for categorical) on a layer attribute.",
        parameters={
            "type": "object",
            "properties": {
                "layer": {"type": "string", "description": "Vector layer name or ID."},
                "field": {"type": "string", "description": "Attribute column name."},
            },
            "required": ["layer", "field"],
        },
        handler=_get_field_statistics,
    ))
    registry.register(ToolSpec(
        name="evaluate_expression",
        category="project",
        danger="read",
        description="Evaluate a QGIS expression (`QgsExpression`) standalone or across sample features of a layer.",
        parameters={
            "type": "object",
            "properties": {
                "expression": {"type": "string", "description": "QGIS expression string (e.g. '$area / 10000')."},
                "layer": {"type": "string", "description": "Optional layer name or ID."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "description": "Max features to evaluate when layer is set."},
            },
            "required": ["expression"],
        },
        handler=_evaluate_expression,
    ))
    registry.register(ToolSpec(
        name="select_features",
        category="project",
        danger="write",
        description="Select features on a vector layer matching a QGIS expression, or clear selection.",
        parameters={
            "type": "object",
            "properties": {
                "layer": {"type": "string", "description": "Vector layer name or ID."},
                "expression": {"type": "string", "description": "QGIS filter expression."},
                "clear": {"type": "boolean", "description": "Clear existing selection if true."},
            },
            "required": ["layer"],
        },
        handler=_select_features,
    ))
    registry.register(ToolSpec(
        name="zoom_to_layer",
        category="project",
        danger="read",
        description="Zoom the QGIS map canvas to a layer (or its selected features), transforming CRS automatically.",
        parameters={
            "type": "object",
            "properties": {
                "layer": {"type": "string", "description": "Layer name or ID."},
                "selected_only": {"type": "boolean", "description": "Zoom only to selected features (default false)."},
            },
            "required": ["layer"],
        },
        handler=_zoom_to_layer,
    ))
    registry.register(ToolSpec(
        name="set_layer_visibility",
        category="project",
        danger="write",
        description="Show or hide a layer in the QGIS Layers panel.",
        parameters={
            "type": "object",
            "properties": {
                "layer": {"type": "string", "description": "Layer name or ID."},
                "visible": {"type": "boolean", "description": "Visibility state."},
            },
            "required": ["layer", "visible"],
        },
        handler=_set_layer_visibility,
    ))
    registry.register(ToolSpec(
        name="manage_layer_tree",
        category="project",
        danger="write",
        dynamic_danger=lambda a: "destructive" if _is_removal(a) else "write",
        precheck=lambda a: _layer_to_remove(a)[1] if _is_removal(a) else None,
        notices=lambda a: removal_notices(_layer_to_remove(a)[0]) if _is_removal(a) else [],
        description="Organize the QGIS Layers panel: order layers cartographically (Point -> Line -> Polygon -> Raster -> Basemap), create or rename Layer Groups, move layers into groups, Set Active Layer, Duplicate Layer, or Remove Layer.",
        parameters={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["create_group", "rename_group", "move_to_group", "remove_layer", "order_layers", "set_active_layer", "duplicate_layer"], "description": "Layer tree action."},
                "layer": {"type": "string", "description": "Layer name or ID (for move_to_group / remove_layer / set_active_layer / duplicate_layer)."},
                "new_name": {"type": "string", "description": "New name for rename_group or duplicate_layer."},
                "group_name": {"type": "string", "description": "Optional target Layer Group name."},
            },
            "required": ["action"],
        },
        handler=_manage_layer_tree,
    ))
    registry.register(ToolSpec(
        name="manage_bookmarks_and_themes",
        category="project",
        danger="read",
        dynamic_danger=lambda a: _THEME_DANGER.get(str(a.get("action") or "").strip().lower(), "read"),
        description=("Map Themes (list, apply) and Spatial Bookmarks (list, zoom to, add to the project, remove from the project). "
                     "Applying a theme changes which layers are visible."),
        parameters={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list_themes", "apply_theme", "list_bookmarks", "zoom_to_bookmark", "add_bookmark",
                                                      "remove_bookmark"], "description": "Operation (default list_themes)."},
                "name": {"type": "string", "description": "Theme or bookmark name."},
                "id": {"type": "string", "description": "Bookmark ID from list_bookmarks, when several have the same name."},
                "extent": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4,
                           "description": "add_bookmark: [xmin, ymin, xmax, ymax]; default the current map view."},
                "crs": {"type": "string", "description": "add_bookmark: CRS of `extent` (default the project CRS)."},
                "group": {"type": "string", "description": "add_bookmark: optional bookmark group."},
            },
        },
        handler=_manage_bookmarks_and_themes,
    ))
    registry.register(ToolSpec(
        name="add_data",
        category="project",
        danger="write",
        description="Load a geospatial URI into the QGIS project (supports /vsicurl/ COG rasters, GeoJSON URLs, OGR/GDAL paths, and OWS service URIs).",
        parameters={
            "type": "object",
            "properties": {
                "uri": {"type": "string", "description": "Data source URI or URL."},
                "name": {"type": "string", "description": "Display name for the new layer."},
                "provider": {"type": "string", "description": "Provider key ('auto', 'ogr', 'gdal', 'wms', 'wfs', 'oapif', 'vectortile', 'postgres')."},
            },
            "required": ["uri"],
        },
        handler=_add_data,
    ))
    registry.register(ToolSpec(
        name="export_layer",
        category="project",
        danger="write",
        dynamic_danger=overwrite_danger,
        description="Export a vector layer to a Read & Write Connected Folder (.gpkg, .geojson, .shp, .fgb, .csv, .kml, .xlsx). In an existing GeoPackage only the table of this layer is added; other tables stay as they are.",
        parameters={
            "type": "object",
            "properties": {
                "layer": {"type": "string", "description": "Layer name or ID."},
                "output_path": {"type": "string", "description": "Output file path inside a Read & Write Connected Folder; its extension decides the file type."},
                "target_crs": {"type": "string", "description": "Optional target EPSG code (e.g. 'EPSG:32748')."},
                "table_name": {"type": "string", "description": "Optional table name in a GeoPackage (default: the layer name)."},
                "overwrite": {"type": "boolean", "description": "Replace an existing table (GeoPackage) or file of the same name (default false). Only when the user asked for it."},
            },
            "required": ["layer", "output_path"],
        },
        handler=_export_layer,
    ))
    registry.register(ToolSpec(
        name="ask_user",
        category="project",
        danger="read",
        description="Ask the user a structured multiple-choice question in the chat UI when critical parameters or disambiguations are needed.",
        parameters={
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "Clear question text."},
                "options": {"type": "array", "items": {"type": "string"}, "description": "2 to 5 concise choices."},
            },
            "required": ["question", "options"],
        },
        handler=lambda a: {"asked": a.get("question")},
    ))
