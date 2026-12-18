# SPDX-License-Identifier: GPL-2.0-or-later
"""
Hands-on QGIS operation tools: what a person does with the mouse and keyboard in QGIS Desktop.

* Feature editing through the layer's edit buffer (Toggle Editing / Save Layer Edits / Rollback Edits),
  so every change shows up in the Attribute Table and can be undone with Ctrl+Z before it is saved.
* Field Calculator and field management (add / delete / rename fields).
* Layer Properties: name, Set Layer CRS, opacity, Provider Feature Filter, scale-dependent visibility, joins.
* Map Canvas navigation (pan, zoom to scale / extent, rotation, Zoom Full / Last / Next / to Selection).
* Project: New, Open, Save / Save As, Project CRS.
* `get_user_context`: what the user is looking at right now (active layer, selection, map view, edits).
"""

from __future__ import annotations

import os
from typing import Any

from ..core.approval import Notice
from ..core.compat import fast_feature_count, is_raster_layer, is_vector_layer, make_coord_transform, qgs_field, qt_enum
from ..core.connected_folders import resolve_in_connected_folders
from ..core.settings import SettingsStore
from ..core.spatial_harness import resolve_qgis_layer
from ..core.tool_registry import ToolRegistry, ToolSpec, arg_flag, overwrite_danger, tool_error
from ..core.unsaved_work import EDIT_PREFIX, layer_losses, project_losses, project_notices, rollback_notices

_MAX_TARGET_PREVIEW = 20
_FIELD_TYPES = ("string", "integer", "long", "double", "bool", "date", "datetime")
_PROJECT_SUFFIXES = (".qgz", ".qgs")


# --------------------------------------------------------------------------------------------- helpers

def _iface() -> Any:
    import qgis.utils
    return getattr(qgis.utils, "iface", None)


def _canvas() -> Any:
    iface = _iface()
    try:
        return iface.mapCanvas() if iface is not None else None
    except (AttributeError, RuntimeError):
        return None


def _project() -> Any:
    from qgis.core import QgsProject
    return QgsProject.instance()


def _target_layer(args: dict[str, Any], *, vector: bool = True) -> tuple[Any, dict[str, Any] | None]:
    """Resolves `layer` (name or ID), falling back to the active layer in the Layers panel."""
    ref = str(args.get("layer") or "").strip()
    lyr = resolve_qgis_layer(ref) if ref else None
    if lyr is None and not ref:
        iface = _iface()
        lyr = iface.activeLayer() if iface is not None else None
        if lyr is None:
            return None, tool_error("No layer given and no active layer in the Layers panel.", code="LAYER_NOT_FOUND")
    if lyr is None:
        return None, tool_error(f"Layer '{ref}' not found. Call `list_layers` for valid names.", code="LAYER_NOT_FOUND")
    if vector and not is_vector_layer(lyr):
        return None, tool_error(f"'{lyr.name()}' is not a vector layer.", code="NOT_A_VECTOR_LAYER")
    return lyr, None


def _parse_crs(value: Any) -> Any:
    from qgis.core import QgsCoordinateReferenceSystem
    if value is None or str(value).strip() == "":
        return None
    text = str(value).strip()
    if text.isdigit():
        text = f"EPSG:{text}"
    crs = QgsCoordinateReferenceSystem(text)
    return crs if crs.isValid() else None


def _refresh(layer: Any = None) -> None:
    if layer is not None:
        try:
            layer.triggerRepaint()
        except RuntimeError:
            pass
    mc = _canvas()
    if mc is not None:
        mc.refresh()


def _edit_summary(layer: Any) -> dict[str, Any]:
    """Pending changes in the edit buffer, as the Attribute Table would show them."""
    out: dict[str, Any] = {"editing": bool(layer.isEditable()), "modified": bool(layer.isModified())}
    eb = layer.editBuffer() if layer.isEditable() else None
    if eb is not None:
        out["pending"] = {
            "added_features": len(eb.addedFeatures()),
            "changed_attribute_values": sum(len(v) for v in eb.changedAttributeValues().values()),
            "changed_geometries": len(eb.changedGeometries()),
            "deleted_features": len(eb.deletedFeatureIds()),
            "added_fields": len(eb.addedAttributes()),
            "deleted_fields": len(eb.deletedAttributeIds()),
        }
    return out


def _start_editing(layer: Any) -> tuple[bool, dict[str, Any] | None]:
    """Toggle Editing ON. Returns (was_already_editing, error)."""
    if layer.isEditable():
        return True, None
    if hasattr(layer, "supportsEditing") and not layer.supportsEditing():
        return False, tool_error(f"'{layer.name()}' does not support editing (read-only data source).", code="NOT_EDITABLE",
                                 suggestion="Save a copy with `export_layer` or run_processing 'native:savefeatures', then edit the copy.")
    if hasattr(layer, "readOnly") and layer.readOnly():
        return False, tool_error(f"'{layer.name()}' is set to read-only in Project Properties.", code="NOT_EDITABLE")
    if not layer.startEditing():
        return False, tool_error(f"Could not start editing '{layer.name()}'.", code="NOT_EDITABLE")
    return False, None


def _finish(layer: Any, was_editing: bool, commit: bool, payload: dict[str, Any]) -> dict[str, Any]:
    """Saves the edits when `commit`, otherwise leaves them pending in the edit buffer."""
    if commit:
        if not layer.commitChanges(not was_editing):
            errors = [str(e) for e in layer.commitErrors()][:8]
            payload.update(_edit_summary(layer))
            return tool_error(
                f"Save Layer Edits failed on '{layer.name()}'; the edits are still pending in the edit buffer.",
                code="COMMIT_FAILED", suggestion="Fix the values or roll back with manage_layer_editing(action='rollback').",
                commit_errors=errors,
            )
        payload["saved"] = True
    else:
        payload["saved"] = False
        payload["note"] = ("Edits are pending in the edit buffer (Toggle Editing is ON): the user can review them in the "
                           "Attribute Table, undo with Ctrl+Z, and keep them with manage_layer_editing(action='save').")
    payload.update(_edit_summary(layer))
    _refresh(layer)
    return payload


def _target_request(layer: Any, args: dict[str, Any]) -> tuple[Any, str, dict[str, Any] | None]:
    """Feature request from exactly one of `fids`, `where` (expression) or `selected`."""
    from qgis.core import QgsExpression, QgsFeatureRequest

    fids = args.get("fids")
    where = str(args.get("where") or "").strip()
    selected = bool(args.get("selected", False))
    given = sum(1 for flag in (bool(fids), bool(where), selected) if flag)
    if given != 1:
        return None, "", tool_error("Give exactly one target: `fids`, `where` (QGIS expression) or `selected: true`.", code="BAD_TARGET")
    if fids:
        try:
            ids = [int(f) for f in (fids if isinstance(fids, list) else [fids])]
        except (TypeError, ValueError):
            return None, "", tool_error("`fids` must be a list of integer feature IDs.", code="BAD_TARGET")
        return QgsFeatureRequest().setFilterFids(ids), f"fids {ids[:6]}", None
    if where:
        expr = QgsExpression(where)
        if expr.hasParserError():
            return None, "", tool_error(f"Invalid expression: {expr.parserErrorString()}", code="BAD_EXPRESSION")
        return QgsFeatureRequest().setFilterExpression(where), f"where {where}", None
    ids = list(layer.selectedFeatureIds())
    if not ids:
        return None, "", tool_error(f"No features are selected on '{layer.name()}'.", code="EMPTY_SELECTION",
                                    suggestion="Select features first (select_features) or use `where`.")
    return QgsFeatureRequest().setFilterFids(ids), "selected features", None


def _make_geometry(layer: Any, wkt: str, crs_ref: Any) -> tuple[Any, dict[str, Any] | None]:
    from qgis.core import QgsGeometry

    geom = QgsGeometry.fromWkt(str(wkt or "").strip())
    if geom is None or geom.isNull():
        return None, tool_error("`geometry_wkt` is not valid WKT (e.g. 'POINT(106.82 -6.17)').", code="BAD_GEOMETRY")
    src_crs = _parse_crs(crs_ref) if crs_ref else None
    if crs_ref and src_crs is None:
        return None, tool_error(f"Unknown CRS '{crs_ref}'.", code="BAD_CRS")
    if src_crs is not None and layer.crs().isValid() and src_crs != layer.crs():
        geom.transform(make_coord_transform(src_crs, layer.crs(), _project()))
    if geom.type() != layer.geometryType():
        return None, tool_error(
            f"Geometry type does not match layer '{layer.name()}'.", code="BAD_GEOMETRY",
            suggestion="Use a WKT of the layer's geometry type (see get_layer_info).",
        )
    return geom, None


def _coerce_feature(layer: Any, feat: Any) -> Any:
    """Single/multi and Z/M conversion to the layer's WKB type."""
    from qgis.core import QgsVectorLayerUtils
    try:
        fixed = QgsVectorLayerUtils.makeFeatureCompatible(feat, layer)
        if fixed:
            return fixed[0]
    except (AttributeError, TypeError):
        pass
    return feat


def _attr_indexes(layer: Any, attrs: dict[str, Any]) -> tuple[dict[int, Any], dict[str, Any] | None]:
    fields = layer.fields()
    out: dict[int, Any] = {}
    for name, value in (attrs or {}).items():
        idx = fields.lookupField(str(name))
        if idx < 0:
            return {}, tool_error(f"Field '{name}' not found on '{layer.name()}'.", code="FIELD_NOT_FOUND",
                                  fields=[f.name() for f in fields][:60])
        out[idx] = value
    return out, None


# --------------------------------------------------------------------------------------------- user context & canvas

def _wgs84_rect(rect: Any, crs: Any) -> list[float] | None:
    from qgis.core import QgsCoordinateReferenceSystem
    try:
        wgs = QgsCoordinateReferenceSystem("EPSG:4326")
        r = rect if crs == wgs else make_coord_transform(crs, wgs, _project()).transformBoundingBox(rect)
        return [round(r.xMinimum(), 6), round(r.yMinimum(), 6), round(r.xMaximum(), 6), round(r.yMaximum(), 6)]
    except Exception:
        return None


def _map_view() -> dict[str, Any] | None:
    mc = _canvas()
    if mc is None:
        return None
    crs = mc.mapSettings().destinationCrs()
    ext = mc.extent()
    ctr = ext.center()
    view: dict[str, Any] = {
        "crs": crs.authid(),
        "extent": [round(ext.xMinimum(), 4), round(ext.yMinimum(), 4), round(ext.xMaximum(), 4), round(ext.yMaximum(), 4)],
        "center": [round(ctr.x(), 4), round(ctr.y(), 4)],
        "scale": round(float(mc.scale()), 1),
        "rotation": round(float(mc.rotation()), 2),
    }
    wgs = _wgs84_rect(ext, crs)
    if wgs:
        view["extent_wgs84"] = wgs
        view["center_wgs84"] = [round((wgs[0] + wgs[2]) / 2, 6), round((wgs[1] + wgs[3]) / 2, 6)]
    tool = mc.mapTool()
    if tool is not None:
        name = tool.toolName() if hasattr(tool, "toolName") else ""
        view["map_tool"] = name or type(tool).__name__
    return view


def _get_user_context(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import QgsFeatureRequest

    max_rows = max(0, min(50, int(args.get("max_selected_rows") or 10)))
    proj = _project()
    iface = _iface()
    out: dict[str, Any] = {
        "project": {
            "file": proj.fileName() or "(unsaved project)",
            "title": proj.title() or "",
            "unsaved_changes": bool(proj.isDirty()),
            "crs": proj.crs().authid() if proj.crs().isValid() else "",
        },
    }
    active = iface.activeLayer() if iface is not None else None
    try:
        if active is not None:
            active.id()
    except RuntimeError:  # layer removed while still referenced
        active = None
    if active is not None:
        row: dict[str, Any] = {"name": active.name(), "id": active.id(), "crs": active.crs().authid()}
        if is_vector_layer(active):
            row["kind"] = "vector"
            row["selected"] = int(active.selectedFeatureCount())
            row.update(_edit_summary(active))
        else:
            row["kind"] = "raster" if is_raster_layer(active) else "other"
        out["active_layer"] = row
    else:
        out["active_layer"] = None

    view = _map_view()
    out["map_canvas"] = view if view is not None else "headless (no map canvas)"
    mc = _canvas()
    if mc is not None:
        out["visible_layers_top_to_bottom"] = [lyr.name() for lyr in mc.layers()][:40]

    selections: list[dict[str, Any]] = []
    editing: list[dict[str, Any]] = []
    for lyr in proj.mapLayers().values():
        if not is_vector_layer(lyr):
            continue
        if lyr.isEditable():
            editing.append({"layer": lyr.name(), **_edit_summary(lyr)})
        n = int(lyr.selectedFeatureCount())
        if n <= 0:
            continue
        sel: dict[str, Any] = {"layer": lyr.name(), "id": lyr.id(), "count": n}
        ids = list(lyr.selectedFeatureIds())
        sel["fids"] = ids[:_MAX_TARGET_PREVIEW]
        bbox = _wgs84_rect(lyr.boundingBoxOfSelected(), lyr.crs())
        if bbox:
            sel["bbox_wgs84"] = bbox
        if lyr is active and max_rows:
            names = [f.name() for f in lyr.fields()][:25]
            rows = []
            for feat in lyr.getFeatures(QgsFeatureRequest().setFilterFids(ids[:max_rows])):
                rows.append({"fid": feat.id(), **{nm: _json_value(feat[nm]) for nm in names}})
            sel["rows"] = rows
        selections.append(sel)
    out["selections"] = selections
    out["layers_in_editing_mode"] = editing
    return out


def _json_value(value: Any) -> Any:
    from ..core.compat import clean_attr_value
    return clean_attr_value(value)


def _set_map_view(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import QgsPointXY, QgsRectangle

    mc = _canvas()
    if mc is None:
        return {"status": "ok", "note": "Headless session: no map canvas to move."}
    dst = mc.mapSettings().destinationCrs()
    src = _parse_crs(args.get("crs") or "EPSG:4326")
    if src is None:
        return tool_error(f"Unknown CRS '{args.get('crs')}'.", code="BAD_CRS")
    xf = make_coord_transform(src, dst, _project()) if src != dst else None
    did: list[str] = []

    zoom = str(args.get("zoom") or "").strip().lower()
    if zoom == "full":
        mc.zoomToFullExtent(); did.append("Zoom Full")
    elif zoom == "last":
        mc.zoomToPreviousExtent(); did.append("Zoom Last")
    elif zoom == "next":
        mc.zoomToNextExtent(); did.append("Zoom Next")
    elif zoom == "selection":
        lyr, err = _target_layer(args)
        if err:
            return err
        if lyr.selectedFeatureCount() == 0:
            return tool_error(f"No features are selected on '{lyr.name()}'.", code="EMPTY_SELECTION")
        mc.zoomToSelected(lyr); did.append(f"Zoom to Selection ({lyr.name()})")
    elif zoom:
        return tool_error("`zoom` must be one of: full, last, next, selection.", code="BAD_ARGUMENT")

    extent = args.get("extent")
    if extent:
        try:
            x0, y0, x1, y1 = (float(v) for v in extent)
        except (TypeError, ValueError):
            return tool_error("`extent` must be [xmin, ymin, xmax, ymax].", code="BAD_ARGUMENT")
        rect = QgsRectangle(x0, y0, x1, y1)
        mc.setExtent(xf.transformBoundingBox(rect) if xf else rect); did.append("extent")
    center = args.get("center")
    if center:
        try:
            pt = QgsPointXY(float(center[0]), float(center[1]))
        except (TypeError, ValueError, IndexError):
            return tool_error("`center` must be [x, y] (longitude, latitude when crs is EPSG:4326).", code="BAD_ARGUMENT")
        mc.setCenter(xf.transform(pt) if xf else pt); did.append("pan")
    if args.get("scale") not in (None, ""):
        scale = float(args["scale"])
        if scale <= 0:
            return tool_error("`scale` is the scale denominator, e.g. 25000 for 1:25,000.", code="BAD_ARGUMENT")
        mc.zoomScale(scale); did.append(f"scale 1:{scale:,.0f}")
    if args.get("rotation") not in (None, ""):
        mc.setRotation(float(args["rotation"])); did.append("rotation")
    if not did:
        return tool_error("Nothing to do: give zoom, extent, center, scale or rotation.", code="BAD_ARGUMENT")
    mc.refresh()
    return {"status": "ok", "applied": did, "map_canvas": _map_view()}


# --------------------------------------------------------------------------------------------- editing

def _edit_features(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import QgsFeature, QgsGeometry, QgsVectorLayerUtils

    lyr, err = _target_layer(args)
    if err:
        return err
    action = str(args.get("action") or "").strip().lower()
    if action not in ("add", "update", "delete"):
        return tool_error("`action` must be add, update or delete.", code="BAD_ARGUMENT")
    attrs, err = _attr_indexes(lyr, args.get("attributes") or {})
    if err:
        return err

    was_editing, err = _start_editing(lyr)
    if err:
        return err
    lyr.beginEditCommand(f"{EDIT_PREFIX}: {action} features")
    try:
        if action == "add":
            items = args.get("features")
            if not items:
                items = [{"geometry_wkt": args.get("geometry_wkt"), "attributes": args.get("attributes") or {}}]
            new_ids: list[int] = []
            for item in items:
                item_attrs, err = _attr_indexes(lyr, item.get("attributes") or {})
                if err:
                    raise _Abort(err)
                geom = None
                if item.get("geometry_wkt"):
                    geom, err = _make_geometry(lyr, item["geometry_wkt"], item.get("geometry_crs") or args.get("geometry_crs"))
                    if err:
                        raise _Abort(err)
                elif lyr.isSpatial():
                    raise _Abort(tool_error("Each new feature on a spatial layer needs `geometry_wkt`.", code="BAD_GEOMETRY"))
                feat = QgsVectorLayerUtils.createFeature(lyr, geom if geom is not None else QgsGeometry(), item_attrs)
                feat = _coerce_feature(lyr, feat)
                if not lyr.addFeature(feat):
                    raise _Abort(tool_error("QGIS refused to add the feature (check geometry type and field values).", code="EDIT_FAILED"))
                new_ids.append(int(feat.id()))
            payload: dict[str, Any] = {"status": "ok", "layer": lyr.name(), "action": "add", "added": len(new_ids),
                                       "new_fids": new_ids[:_MAX_TARGET_PREVIEW]}
        else:
            request, label, err = _target_request(lyr, args)
            if err:
                raise _Abort(err)
            targets = [f for f in lyr.getFeatures(request)]
            if not targets:
                raise _Abort(tool_error(f"No features match {label} on '{lyr.name()}'.", code="NO_MATCH"))
            if action == "delete":
                ids = [f.id() for f in targets]
                if not lyr.deleteFeatures(ids):
                    raise _Abort(tool_error("QGIS refused to delete the features.", code="EDIT_FAILED"))
                payload = {"status": "ok", "layer": lyr.name(), "action": "delete", "deleted": len(ids),
                           "fids": ids[:_MAX_TARGET_PREVIEW], "target": label}
            else:
                geom = None
                if args.get("geometry_wkt"):
                    if len(targets) != 1:
                        raise _Abort(tool_error("A new geometry can only be set on exactly one feature.", code="BAD_TARGET"))
                    geom, err = _make_geometry(lyr, args["geometry_wkt"], args.get("geometry_crs"))
                    if err:
                        raise _Abort(err)
                if not attrs and geom is None:
                    raise _Abort(tool_error("Update needs `attributes` and/or `geometry_wkt`.", code="BAD_ARGUMENT"))
                for feat in targets:
                    for idx, value in attrs.items():
                        lyr.changeAttributeValue(feat.id(), idx, value)
                    if geom is not None:
                        probe = QgsFeature(feat)
                        probe.setGeometry(geom)
                        lyr.changeGeometry(feat.id(), _coerce_feature(lyr, probe).geometry())
                payload = {"status": "ok", "layer": lyr.name(), "action": "update", "updated": len(targets),
                           "fids": [f.id() for f in targets][:_MAX_TARGET_PREVIEW], "target": label}
        lyr.endEditCommand()
    except _Abort as stop:
        lyr.destroyEditCommand()
        if not was_editing and not lyr.isModified():
            lyr.rollBack()
        return stop.error
    return _finish(lyr, was_editing, bool(args.get("commit", False)), payload)


class _Abort(Exception):
    def __init__(self, error: dict[str, Any]) -> None:
        super().__init__(error.get("_error", ""))
        self.error = error


def _manage_layer_editing(args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action") or "status").strip().lower()
    proj = _project()
    if action == "status" and not args.get("layer"):
        rows = [{"layer": lyr.name(), **_edit_summary(lyr)} for lyr in proj.mapLayers().values() if is_vector_layer(lyr) and lyr.isEditable()]
        return {"layers_in_editing_mode": rows}
    if action in ("save", "rollback") and bool(args.get("all_layers", False)):
        done, failed = [], []
        for lyr_ in proj.mapLayers().values():
            if is_vector_layer(lyr_) and lyr_.isEditable():
                ok = lyr_.commitChanges() if action == "save" else lyr_.rollBack()
                (done if ok else failed).append(lyr_.name() if ok else {"layer": lyr_.name(), "errors": [str(e) for e in lyr_.commitErrors()][:5]})
                _refresh(lyr_)
        res: dict[str, Any] = {"status": "ok" if not failed else "partial", "action": action, "layers": done}
        if failed:
            res["failed"] = failed
        return res
    lyr, err = _target_layer(args)
    if err:
        return err
    if action == "start":
        _was, err = _start_editing(lyr)
        return err or {"status": "ok", "layer": lyr.name(), **_edit_summary(lyr)}
    if action == "status":
        return {"layer": lyr.name(), **_edit_summary(lyr)}
    if not lyr.isEditable():
        return {"status": "ok", "layer": lyr.name(), "note": "Layer is not in editing mode; nothing to save or roll back."}
    stop = not bool(args.get("keep_editing", False))
    if action == "save":
        if not lyr.commitChanges(stop):
            return tool_error(f"Save Layer Edits failed on '{lyr.name()}'.", code="COMMIT_FAILED",
                              commit_errors=[str(e) for e in lyr.commitErrors()][:8])
    elif action == "rollback":
        lyr.rollBack(stop)
    else:
        return tool_error("`action` must be start, save, rollback or status.", code="BAD_ARGUMENT")
    _refresh(lyr)
    return {"status": "ok", "layer": lyr.name(), "action": action, **_edit_summary(lyr)}


def _guess_kind(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "long" if abs(value) > 2**31 - 1 else "integer"
    if isinstance(value, float):
        return "double"
    return "string"


def _kind_of_values(values: list[Any]) -> str:
    """Field type that holds every value: one decimal among whole numbers makes it a double, not only the first value counts."""
    kinds = set()
    for value in values:
        if _json_value(value) is None:
            continue
        kinds.add({"QDate": "date", "QDateTime": "datetime"}.get(type(value).__name__) or _guess_kind(value))
    if kinds and kinds <= {"integer", "long", "double"}:
        return "double" if "double" in kinds else "long" if "long" in kinds else "integer"
    return kinds.pop() if len(kinds) == 1 else "string"


def _calculate_field(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import (
        QgsDistanceArea,
        QgsExpression,
        QgsExpressionContext,
        QgsExpressionContextUtils,
        QgsFeatureRequest,
    )

    lyr, err = _target_layer(args)
    if err:
        return err
    fname = str(args.get("field") or "").strip()
    expr_text = str(args.get("expression") or "").strip()
    if not fname or not expr_text:
        return tool_error("`field` and `expression` are required.", code="BAD_ARGUMENT")
    expr = QgsExpression(expr_text)
    if expr.hasParserError():
        return tool_error(f"Invalid expression: {expr.parserErrorString()}", code="BAD_EXPRESSION")

    proj = _project()
    ctx = QgsExpressionContext()
    ctx.appendScopes(QgsExpressionContextUtils.globalProjectLayerScopes(lyr))
    da = QgsDistanceArea()
    da.setSourceCrs(lyr.crs(), proj.transformContext())
    da.setEllipsoid(proj.ellipsoid())
    expr.setGeomCalculator(da)
    expr.setDistanceUnits(proj.distanceUnits())
    expr.setAreaUnits(proj.areaUnits())
    expr.prepare(ctx)

    if args.get("where") or args.get("selected") or args.get("fids"):
        request, label, err = _target_request(lyr, args)
        if err:
            return err
    else:
        request, label = QgsFeatureRequest(), "all features"

    was_editing, err = _start_editing(lyr)
    if err:
        return err
    created = False
    idx = lyr.fields().lookupField(fname)
    values: list[tuple[int, Any]] = []
    for feat in lyr.getFeatures(request):
        ctx.setFeature(feat)
        val = expr.evaluate(ctx)
        if expr.hasEvalError():
            if not was_editing and not lyr.isModified():
                lyr.rollBack()
            return tool_error(f"Expression error on feature {feat.id()}: {expr.evalErrorString()}", code="BAD_EXPRESSION")
        values.append((feat.id(), val))

    lyr.beginEditCommand(f"{EDIT_PREFIX}: Field Calculator {fname}")
    if idx < 0:
        kind = str(args.get("field_type") or "").strip().lower()
        if not kind:
            kind = _kind_of_values([v for _fid, v in values])
        if kind not in _FIELD_TYPES:
            lyr.destroyEditCommand()
            return tool_error(f"`field_type` must be one of {', '.join(_FIELD_TYPES)}.", code="BAD_ARGUMENT")
        if not lyr.addAttribute(qgs_field(fname, kind, int(args.get("length") or 0), int(args.get("precision") or 0))):
            lyr.destroyEditCommand()
            return tool_error(f"Could not add field '{fname}' to '{lyr.name()}'.", code="EDIT_FAILED")
        lyr.updateFields()
        idx = lyr.fields().lookupField(fname)
        created = True
    for fid, val in values:
        lyr.changeAttributeValue(fid, idx, val)
    lyr.endEditCommand()
    payload = {"status": "ok", "layer": lyr.name(), "field": fname, "created_field": created,
               "updated_features": len(values), "target": label,
               "sample": [_json_value(v) for _fid, v in values[:5]]}
    return _finish(lyr, was_editing, bool(args.get("commit", False)), payload)


def _manage_fields(args: dict[str, Any]) -> dict[str, Any]:
    lyr, err = _target_layer(args)
    if err:
        return err
    action = str(args.get("action") or "").strip().lower()
    if action not in ("add", "delete", "rename"):
        return tool_error("`action` must be add, delete or rename.", code="BAD_ARGUMENT")
    was_editing, err = _start_editing(lyr)
    if err:
        return err
    lyr.beginEditCommand(f"{EDIT_PREFIX}: {action} fields")
    done: list[str] = []
    try:
        if action == "add":
            for spec in args.get("fields") or []:
                name = str(spec.get("name") or "").strip()
                kind = str(spec.get("type") or "string").strip().lower()
                if not name or kind not in _FIELD_TYPES:
                    raise _Abort(tool_error(f"Each field needs `name` and `type` ({', '.join(_FIELD_TYPES)}).", code="BAD_ARGUMENT"))
                if lyr.fields().lookupField(name) >= 0:
                    raise _Abort(tool_error(f"Field '{name}' already exists.", code="FIELD_EXISTS"))
                if not lyr.addAttribute(qgs_field(name, kind, int(spec.get("length") or 0), int(spec.get("precision") or 0))):
                    raise _Abort(tool_error(f"Could not add field '{name}'.", code="EDIT_FAILED"))
                lyr.updateFields()
                done.append(name)
        elif action == "delete":
            names = [str(n) for n in (args.get("names") or [])]
            idxs = []
            for name in names:
                idx = lyr.fields().lookupField(name)
                if idx < 0:
                    raise _Abort(tool_error(f"Field '{name}' not found.", code="FIELD_NOT_FOUND"))
                idxs.append(idx)
            if not idxs or not lyr.deleteAttributes(sorted(idxs, reverse=True)):
                raise _Abort(tool_error("Could not delete the fields.", code="EDIT_FAILED"))
            lyr.updateFields()
            done = names
        else:
            old, new = str(args.get("field") or ""), str(args.get("new_name") or "").strip()
            idx = lyr.fields().lookupField(old)
            if idx < 0 or not new:
                raise _Abort(tool_error("Rename needs an existing `field` and a `new_name`.", code="BAD_ARGUMENT"))
            if not lyr.renameAttribute(idx, new):
                raise _Abort(tool_error(f"Could not rename '{old}' (the data source may not support renaming fields).", code="EDIT_FAILED"))
            lyr.updateFields()
            done = [f"{old} -> {new}"]
        lyr.endEditCommand()
    except _Abort as stop:
        lyr.destroyEditCommand()
        if not was_editing and not lyr.isModified():
            lyr.rollBack()
        return stop.error
    payload = {"status": "ok", "layer": lyr.name(), "action": action, "fields": done,
               "all_fields": [f.name() for f in lyr.fields()][:60]}
    return _finish(lyr, was_editing, bool(args.get("commit", False)), payload)


# --------------------------------------------------------------------------------------------- layer properties

def _set_layer_properties(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import QgsVectorLayerJoinInfo

    lyr, err = _target_layer(args, vector=False)
    if err:
        return err
    changed: list[str] = []
    notes: list[str] = []

    if args.get("name"):
        lyr.setName(str(args["name"]).strip()); changed.append("name")
    if args.get("crs"):
        crs = _parse_crs(args["crs"])
        if crs is None:
            return tool_error(f"Unknown CRS '{args['crs']}'.", code="BAD_CRS")
        lyr.setCrs(crs); changed.append("crs")
        notes.append("Set Layer CRS only re-labels the coordinates; it does not reproject them. "
                     "To reproject, run_processing 'native:reprojectlayer'.")
    if args.get("opacity") not in (None, ""):
        lyr.setOpacity(max(0.0, min(1.0, float(args["opacity"])))); changed.append("opacity")
    if "filter" in args and args["filter"] is not None:
        if not is_vector_layer(lyr):
            return tool_error("Provider Feature Filter only applies to vector layers.", code="NOT_A_VECTOR_LAYER")
        if lyr.isEditable():
            return tool_error("Cannot change the filter while the layer is in editing mode.", code="LAYER_EDITING",
                              suggestion="Save or roll back first (manage_layer_editing).")
        if not lyr.setSubsetString(str(args["filter"])):
            return tool_error(f"The data source rejected the filter '{args['filter']}'.", code="BAD_EXPRESSION",
                              suggestion="Use the provider's SQL syntax, e.g. \"population\" > 1000.")
        changed.append("filter")
    if "scale_visibility" in args:
        vis = args["scale_visibility"]
        if vis in (False, None):
            lyr.setScaleBasedVisibility(False)
        else:
            lyr.setScaleBasedVisibility(True)
            if isinstance(vis, dict):
                # QGIS semantics: minimum = most zoomed out (largest denominator), maximum = most zoomed in
                if vis.get("minimum_scale") is not None:
                    lyr.setMinimumScale(float(vis["minimum_scale"]))
                if vis.get("maximum_scale") is not None:
                    lyr.setMaximumScale(float(vis["maximum_scale"]))
        changed.append("scale_visibility")
    join = args.get("add_join")
    if join:
        if not is_vector_layer(lyr):
            return tool_error("Joins only apply to vector layers.", code="NOT_A_VECTOR_LAYER")
        jl = resolve_qgis_layer(str(join.get("join_layer") or ""))
        if jl is None or not is_vector_layer(jl):
            return tool_error(f"Join layer '{join.get('join_layer')}' not found.", code="LAYER_NOT_FOUND")
        jf, tf = str(join.get("join_field") or ""), str(join.get("target_field") or "")
        if jl.fields().lookupField(jf) < 0 or lyr.fields().lookupField(tf) < 0:
            return tool_error("`join_field` must exist on the join layer and `target_field` on this layer.", code="FIELD_NOT_FOUND")
        info = QgsVectorLayerJoinInfo()
        info.setJoinLayer(jl)
        info.setJoinFieldName(jf)
        info.setTargetFieldName(tf)
        info.setUsingMemoryCache(True)
        if join.get("fields"):
            info.setJoinFieldNamesSubset([str(f) for f in join["fields"]])
        info.setPrefix(str(join["prefix"]) if join.get("prefix") is not None else f"{jl.name()}_")
        if not lyr.addJoin(info):
            return tool_error("QGIS could not add the join.", code="EDIT_FAILED")
        changed.append("join")
    if args.get("remove_join"):
        jl = resolve_qgis_layer(str(args["remove_join"]))
        if jl is None or not lyr.removeJoin(jl.id()):
            return tool_error(f"No join to '{args['remove_join']}' on '{lyr.name()}'.", code="NO_MATCH")
        changed.append("remove_join")
    if not changed:
        return tool_error("Nothing to change: give name, crs, opacity, filter, scale_visibility, add_join or remove_join.", code="BAD_ARGUMENT")
    _refresh(lyr)
    out: dict[str, Any] = {"status": "ok", "layer": lyr.name(), "changed": changed, "crs": lyr.crs().authid()}
    if is_vector_layer(lyr):
        out["filter"] = lyr.subsetString()
        out["feature_count"] = fast_feature_count(lyr)
        out["fields"] = [f.name() for f in lyr.fields()][:60]
    if notes:
        out["notes"] = notes
    return out


# --------------------------------------------------------------------------------------------- project

def _refuse_loss(action: str, args: dict[str, Any]) -> dict[str, Any] | None:
    lost = [] if arg_flag(args, "discard_unsaved_changes") else project_losses()
    if not lost:
        return None
    return tool_error(f"{action} would throw away work. {'; '.join(lost)}. Nothing was changed.", code="UNSAVED_CHANGES",
                      suggestion="Ask the user what to keep: save_project, manage_layer_editing(action='save') for edits, export_layer for "
                                 "temporary layers. Pass discard_unsaved_changes=true only when the user wants to lose all of it.")


def _discard_work() -> None:
    proj = _project()
    for lyr_ in proj.mapLayers().values():
        if is_vector_layer(lyr_) and lyr_.isEditable():
            lyr_.rollBack()
    proj.setDirty(False)


def _project_path(raw: str, settings: SettingsStore, *, write: bool) -> tuple[str, dict[str, Any] | None]:
    target, _cf, err = resolve_in_connected_folders(raw, require_write=write, settings=settings)
    if err:
        return "", tool_error(err, code="PATH_NOT_ALLOWED",
                              suggestion="Project files are read from and written to Connected Folders only.")
    if not target.lower().endswith(_PROJECT_SUFFIXES):
        target += ".qgz"
    return target, None


def _save_project(args: dict[str, Any], settings: SettingsStore) -> dict[str, Any]:
    proj = _project()
    raw = str(args.get("path") or "").strip()
    if raw:
        target, err = _project_path(raw, settings, write=True)
        if err:
            return err
        if os.path.exists(target) and os.path.normcase(target) != os.path.normcase(proj.fileName() or "") and not args.get("overwrite"):
            return tool_error(f"'{target}' already exists.", code="FILE_EXISTS", suggestion="Pass overwrite=true to replace it.")
        ok = proj.write(target)
    else:
        if not proj.fileName():
            return tool_error("The project has never been saved; give `path` (Save As).", code="NO_PROJECT_FILE")
        ok = proj.write()
    if not ok:
        return tool_error(f"Could not save the project: {proj.error()}", code="SAVE_FAILED")
    out: dict[str, Any] = {"status": "ok", "project_file": proj.fileName()}
    unsaved = [text for lyr_ in proj.mapLayers().values() for text in layer_losses(lyr_)]
    if unsaved:
        out["note"] = (f"The project file does not contain: {'; '.join(unsaved[:12])}. Save edits with manage_layer_editing(action='save') "
                       "and temporary layers with export_layer.")
    return out


def _project_to_open(args: dict[str, Any], settings: SettingsStore) -> tuple[str, dict[str, Any] | None]:
    target, err = _project_path(str(args.get("path") or ""), settings, write=False)
    if err is None and not os.path.isfile(target):
        err = tool_error(f"Project file not found: {target}", code="FILE_NOT_FOUND")
    return target, err or _refuse_loss("Opening another project", args)


def _open_project(args: dict[str, Any], settings: SettingsStore) -> dict[str, Any]:
    from qgis.core import Qgis, QgsProject

    target, err = _project_to_open(args, settings)
    if err:
        return err
    only_file = qt_enum(Qgis, "ProjectReadFlag.DontResolveLayers") or QgsProject.FlagDontResolveLayers
    probe = QgsProject()
    if not probe.read(target, only_file):
        return tool_error(f"QGIS cannot read this project: {probe.error()}. The current project stays open.", code="OPEN_FAILED")
    _discard_work()
    iface = _iface()
    ok = iface.addProject(target) if iface is not None else _project().read(target)
    if not ok:
        return tool_error(f"QGIS could not open '{target}'.", code="OPEN_FAILED")
    proj = _project()
    return {"status": "ok", "project_file": proj.fileName(), "crs": proj.crs().authid(), "layer_count": len(proj.mapLayers())}


def _check_new_project(args: dict[str, Any]) -> dict[str, Any] | None:
    if args.get("crs") and _parse_crs(args["crs"]) is None:
        return tool_error(f"Unknown CRS '{args['crs']}'.", code="BAD_CRS")
    return _refuse_loss("A new project", args)


def _new_project(args: dict[str, Any]) -> dict[str, Any]:
    err = _check_new_project(args)
    if err:
        return err
    crs = _parse_crs(args.get("crs"))
    _discard_work()
    iface = _iface()
    if iface is not None:
        iface.newProject(False)
    else:
        _project().clear()
    proj = _project()
    if crs is not None:
        proj.setCrs(crs)
    if args.get("title"):
        proj.setTitle(str(args["title"]))
    return {"status": "ok", "project_file": "(unsaved project)", "crs": proj.crs().authid()}


def _set_project_crs(args: dict[str, Any]) -> dict[str, Any]:
    crs = _parse_crs(args.get("crs"))
    if crs is None:
        return tool_error(f"Unknown CRS '{args.get('crs')}'. Use an authority ID such as 'EPSG:32748'.", code="BAD_CRS")
    proj = _project()
    proj.setCrs(crs)
    _refresh()
    return {"status": "ok", "project_crs": crs.authid(), "description": crs.description(),
            "units_are_degrees": bool(crs.isGeographic()), "map_canvas": _map_view()}


# --------------------------------------------------------------------------------------------- registration

_LAYER_PARAM = {"type": "string", "description": "Layer name or ID. Omit to use the active layer in the Layers panel."}
_COMMIT_PARAM = {"type": "boolean", "description": (
    "false (default): keep the changes in the edit buffer (Toggle Editing stays ON) so the user can review and undo them. "
    "true: Save Layer Edits immediately (written to the data source and cannot be undone).")}
_TARGET_PARAMS = {
    "fids": {"type": "array", "items": {"type": "integer"}, "description": "Target feature IDs."},
    "where": {"type": "string", "description": "Target features matching this QGIS expression, e.g. \"status\" = 'draft'."},
    "selected": {"type": "boolean", "description": "Target the currently selected features."},
}


def _editing_danger(args: dict[str, Any]) -> str:
    if args.get("commit") or args.get("action") in ("delete", "save", "rollback"):
        return "destructive"
    return "write"


def _editing_notices(args: dict[str, Any]) -> list[Notice]:
    if args.get("action") != "rollback":
        return []
    return rollback_notices(_project().mapLayers().values() if arg_flag(args, "all_layers") else [_target_layer(args)[0]])


def register_editing_tools(registry: ToolRegistry, settings: SettingsStore) -> None:
    registry.register(ToolSpec(
        name="get_user_context",
        category="project",
        danger="read",
        description=("What the user is looking at right now: active layer, selected features (with attributes of the active "
                     "layer's selection), Map Canvas view (extent, scale, rotation, CRS, WGS84 center), visible layers, "
                     "layers in editing mode with pending edits, and unsaved project changes. Call it whenever the user says "
                     "'this layer', 'the selected ones', 'here' or 'what I see'."),
        parameters={"type": "object", "properties": {
            "max_selected_rows": {"type": "integer", "minimum": 0, "maximum": 50,
                                  "description": "Attribute rows to return for the active layer's selection (default 10)."},
        }},
        handler=_get_user_context,
    ))
    registry.register(ToolSpec(
        name="set_map_view",
        category="project",
        danger="read",
        description=("Navigate the Map Canvas like the Map Navigation toolbar: pan to a center, zoom to an extent or a scale "
                     "(1:N), rotate, or Zoom Full / Zoom Last / Zoom Next / Zoom to Selection. Coordinates are in `crs` "
                     "(default EPSG:4326 longitude/latitude). Returns the new view."),
        parameters={"type": "object", "properties": {
            "zoom": {"type": "string", "enum": ["full", "last", "next", "selection"], "description": "Zoom action."},
            "layer": {"type": "string", "description": "Layer for zoom='selection' (default: active layer)."},
            "center": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2, "description": "[x, y] to pan to."},
            "extent": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4, "description": "[xmin, ymin, xmax, ymax]."},
            "crs": {"type": "string", "description": "CRS of center/extent (default 'EPSG:4326')."},
            "scale": {"type": "number", "description": "Scale denominator, e.g. 25000 for 1:25,000."},
            "rotation": {"type": "number", "description": "Map rotation in degrees."},
        }},
        handler=_set_map_view,
    ))
    registry.register(ToolSpec(
        name="edit_features",
        category="editing",
        danger="write",
        dynamic_danger=_editing_danger,
        description=("Edit features of a vector layer like the Digitizing toolbar and Attribute Table: add features "
                     "(WKT geometry + attributes), update attribute values and/or geometry, or delete features. Targets for "
                     "update/delete: `fids`, `where` expression, or `selected`. Changes go into the edit buffer as one "
                     "undoable step (Ctrl+Z) and stay unsaved unless commit=true."),
        parameters={"type": "object", "properties": {
            "layer": _LAYER_PARAM,
            "action": {"type": "string", "enum": ["add", "update", "delete"]},
            "geometry_wkt": {"type": "string", "description": "WKT geometry for add (one feature) or update, e.g. 'POINT(106.82 -6.17)'."},
            "geometry_crs": {"type": "string", "description": "CRS of the WKT coordinates (default: the layer's CRS), e.g. 'EPSG:4326'."},
            "attributes": {"type": "object", "description": "Field name -> value. For add: the new feature's values; for update: values to set."},
            "features": {"type": "array", "description": "For add: several features instead of geometry_wkt + attributes.",
                         "items": {"type": "object", "properties": {
                             "geometry_wkt": {"type": "string"}, "geometry_crs": {"type": "string"}, "attributes": {"type": "object"}}}},
            **_TARGET_PARAMS,
            "commit": _COMMIT_PARAM,
        }, "required": ["action"]},
        handler=_edit_features,
    ))
    registry.register(ToolSpec(
        name="manage_layer_editing",
        category="editing",
        danger="write",
        dynamic_danger=_editing_danger,
        notices=_editing_notices,
        description=("Toggle Editing, Save Layer Edits or Rollback Edits on a vector layer (or all layers with all_layers=true), "
                     "or report the pending edits (action='status')."),
        parameters={"type": "object", "properties": {
            "layer": _LAYER_PARAM,
            "action": {"type": "string", "enum": ["start", "save", "rollback", "status"]},
            "all_layers": {"type": "boolean", "description": "save/rollback every layer in editing mode."},
            "keep_editing": {"type": "boolean", "description": "Stay in editing mode after save/rollback (default false)."},
        }, "required": ["action"]},
        handler=_manage_layer_editing,
    ))
    registry.register(ToolSpec(
        name="calculate_field",
        category="editing",
        danger="write",
        dynamic_danger=_editing_danger,
        description=("Field Calculator: update an existing field, or create a new field, from a QGIS expression "
                     "(e.g. \"pop\" / ($area / 1e6), upper(\"name\"), $length). Areas and lengths use the project's "
                     "ellipsoid and units like the Field Calculator dialog. Limit with `where`, `selected` or `fids`."),
        parameters={"type": "object", "properties": {
            "layer": _LAYER_PARAM,
            "field": {"type": "string", "description": "Field to update; created when it does not exist."},
            "expression": {"type": "string", "description": "QGIS expression."},
            "field_type": {"type": "string", "enum": list(_FIELD_TYPES), "description": "Type of a new field (default: guessed from the result)."},
            "length": {"type": "integer", "description": "Length of a new field."},
            "precision": {"type": "integer", "description": "Precision of a new decimal field."},
            **_TARGET_PARAMS,
            "commit": _COMMIT_PARAM,
        }, "required": ["field", "expression"]},
        handler=_calculate_field,
    ))
    registry.register(ToolSpec(
        name="manage_fields",
        category="editing",
        danger="write",
        dynamic_danger=_editing_danger,
        description="Add, delete or rename fields of a vector layer (Layer Properties > Fields), through the edit buffer.",
        parameters={"type": "object", "properties": {
            "layer": _LAYER_PARAM,
            "action": {"type": "string", "enum": ["add", "delete", "rename"]},
            "fields": {"type": "array", "description": "For add: the new fields.", "items": {"type": "object", "properties": {
                "name": {"type": "string"}, "type": {"type": "string", "enum": list(_FIELD_TYPES), "description": "Default: string."},
                "length": {"type": "integer"}, "precision": {"type": "integer"}}, "required": ["name"]}},
            "names": {"type": "array", "items": {"type": "string"}, "description": "For delete: field names."},
            "field": {"type": "string", "description": "For rename: current field name."},
            "new_name": {"type": "string", "description": "For rename: new field name."},
            "commit": _COMMIT_PARAM,
        }, "required": ["action"]},
        handler=_manage_fields,
    ))
    registry.register(ToolSpec(
        name="set_layer_properties",
        category="project",
        danger="write",
        description=("Change Layer Properties: rename, Set Layer CRS (no reprojection), opacity, Provider Feature Filter "
                     "(query builder; empty string clears it), scale-dependent visibility, and joins to another layer."),
        parameters={"type": "object", "properties": {
            "layer": _LAYER_PARAM,
            "name": {"type": "string", "description": "New layer name."},
            "crs": {"type": "string", "description": "Assign this CRS to the layer, e.g. 'EPSG:32748' (does not reproject)."},
            "opacity": {"type": "number", "minimum": 0, "maximum": 1},
            "filter": {"type": "string", "description": "Provider Feature Filter, e.g. \"province\" = 'Jawa Barat'; '' removes it."},
            "scale_visibility": {"anyOf": [{"type": "boolean"}, {"type": "object", "properties": {
                "minimum_scale": {"type": "number"}, "maximum_scale": {"type": "number"}}}],
                "description": "false to disable, or scale denominators (minimum = most zoomed out, e.g. 100000; maximum = most zoomed in, e.g. 1000)."},
            "add_join": {"type": "object", "description": "Join the attributes of another layer.", "properties": {
                "join_layer": {"type": "string", "description": "Name or ID of the other layer."},
                "join_field": {"type": "string", "description": "Key field on the other layer."},
                "target_field": {"type": "string", "description": "Key field on this layer."},
                "fields": {"type": "array", "items": {"type": "string"}, "description": "Only these fields of the other layer."},
                "prefix": {"type": "string", "description": "Prefix of the joined fields (default: layer name + '_')."},
            }, "required": ["join_layer", "join_field", "target_field"]},
            "remove_join": {"type": "string", "description": "Name or ID of the joined layer to remove."},
        }},
        handler=_set_layer_properties,
    ))
    registry.register(ToolSpec(
        name="save_project",
        category="project",
        danger="write",
        dynamic_danger=overwrite_danger,
        description=("Save the project (Project > Save), or Save As to `path` inside a Read & Write Connected Folder "
                     "(.qgz by default). Layer edits are saved separately with manage_layer_editing."),
        parameters={"type": "object", "properties": {
            "path": {"type": "string", "description": "Save As target (.qgz or .qgs); omit to save to the current file."},
            "overwrite": {"type": "boolean", "description": "Replace an existing file (default false)."},
        }},
        handler=lambda a: _save_project(a, settings),
    ))
    registry.register(ToolSpec(
        name="open_project",
        category="project",
        danger="destructive",
        description=("Open a .qgz/.qgs project from a Connected Folder (Project > Open). Refuses while unsaved project changes, "
                     "layer edits or temporary layers would be lost, unless discard_unsaved_changes=true; ask the user first."),
        parameters={"type": "object", "properties": {
            "path": {"type": "string", "description": "Project file path."},
            "discard_unsaved_changes": {"type": "boolean", "description": "Throw away unsaved project changes, layer edits and temporary layers. The user is always asked inside QGIS."},
        }, "required": ["path"]},
        handler=lambda a: _open_project(a, settings),
        precheck=lambda a: _project_to_open(a, settings)[1],
        notices=lambda a: project_notices(),
    ))
    registry.register(ToolSpec(
        name="new_project",
        category="project",
        danger="destructive",
        description=("Start a new empty project (Project > New), optionally with a project CRS and title. Refuses while unsaved "
                     "work would be lost, unless discard_unsaved_changes=true; ask the user first."),
        parameters={"type": "object", "properties": {
            "crs": {"type": "string", "description": "Project CRS, e.g. 'EPSG:32748'."},
            "title": {"type": "string", "description": "Project title."},
            "discard_unsaved_changes": {"type": "boolean", "description": "Throw away unsaved project changes, layer edits and temporary layers. The user is always asked inside QGIS."},
        }},
        handler=_new_project,
        precheck=_check_new_project,
        notices=lambda a: project_notices(),
    ))
    registry.register(ToolSpec(
        name="set_project_crs",
        category="project",
        danger="write",
        description="Set the Project CRS (Project Properties > CRS); layers are reprojected on the fly for display.",
        parameters={"type": "object", "properties": {
            "crs": {"type": "string", "description": "Authority ID, e.g. 'EPSG:4326', 'EPSG:32748', 'EPSG:23830'."},
        }, "required": ["crs"]},
        handler=_set_project_crs,
    ))
