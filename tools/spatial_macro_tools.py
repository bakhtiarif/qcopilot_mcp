# SPDX-License-Identifier: GPL-2.0-or-later
"""
Gold-Standard Composite Macro-Tools & DAG Pre-Flight Planner (Clean-Room, Windows & Qt5/Qt6 Hardened).

Fixes all Windows & Qt6 edge cases:
- Uses `qgs_field(...)` (`QMetaType.Type` on Qt6 / `QVariant` on Qt5).
- Uses `to_sqlite_ro_uri(...)` (`file:///C:/.../out.gpkg?mode=ro` RFC 8089 URI on Windows & UNCs).
- Writes GeoPackages through `core/safe_export.py`, which replaces only the requested table.
- Uses `sanitize_windows_filename(...)` on generated table/file names.
"""

from __future__ import annotations

import logging

import datetime
import json
import math
import os
import re
import sqlite3
from typing import Any

from qgis.PyQt.QtGui import QColor

from ..core.brand import PRODUCT, LOG_NAME
from ..core.compat import (
    add_layer_cartographic,
    build_no_geom_request,
    clean_attr_value,
    fast_feature_count,
    is_run_cancelled,
    is_vector_layer,
    make_coord_transform,
    qgs_field,
    run_processing_safe,
    sanitize_windows_filename,
    sort_layer_tree_cartographic,
    to_sqlite_ro_uri,
)
from ..core.connected_folders import resolve_in_connected_folders
from ..core.output_guard import get_step_budget, get_task_batch_limit
from ..core.safe_export import (
    ExportError,
    export_tables,
    export_tool,
    file_extension,
    layer_refs,
    output_crs,
    settle_gpkg,
    unique_names,
    vector_layers,
)
from ..core.settings import SettingsStore
from ..core.spatial_harness import (
    EpisodicSpatialMemory,
    classify_field_aggregation,
    detect_swapped_lat_lon,
    inspect_cartographic_state,
    layer_wgs84_bounds,
    recommend_projected_crs,
    resolve_qgis_layer,
)
from ..core.tool_registry import ToolRegistry, ToolSpec, arg_flag, overwrite_danger, tool_error

COLORBREWER_PALETTES: dict[str, list[str]] = {
    "YlGnBu": ["#ffffd9", "#c7e9b4", "#7fcdbb", "#41b6c4", "#1d91c0", "#225ea8", "#0c2c84"],
    "YlOrRd": ["#ffffb2", "#fed976", "#feb24c", "#fd8d3c", "#fc4e2a", "#e31a1c", "#b10026"],
    "Blues": ["#eff3ff", "#c6dbef", "#9ecae1", "#6baed6", "#4292c6", "#2171b5", "#084594"],
    "Greens": ["#edf8e9", "#c7e9c0", "#a1d99b", "#74c476", "#41ab5d", "#238b45", "#005a32"],
    "Viridis": ["#fde725", "#90d743", "#35b779", "#21918c", "#31688e", "#443983", "#440154"],
    "RdBu": ["#b2182b", "#ef8a62", "#fddbc7", "#f7f7f7", "#d1e5f0", "#67a9cf", "#2166ac"],
    "BrBG": ["#8c510a", "#d8b365", "#f6e8c3", "#f5f5f5", "#c7eae5", "#5ab4ac", "#01665e"],
    "RdYlGn": ["#d73027", "#fc8d59", "#fee08b", "#ffffbf", "#d9ef8b", "#91cf60", "#1a9850"],
    "Set2": ["#66c2a5", "#fc8d62", "#8da0cb", "#e78ac3", "#a6d854", "#ffd92f", "#e5c494", "#b3b3b3"],
    "Paired": ["#a6cee3", "#1f78b4", "#b2df8a", "#33a02c", "#fb9a99", "#e31a1c", "#fdbf6f", "#ff7f00"],
    "Dark2": ["#1b9e77", "#d95f02", "#7570b3", "#e7298a", "#66a61e", "#e6ab02", "#a6761d", "#666666"],
}


DIVERGING_PALETTES = frozenset({"RdBu", "BrBG", "RdYlGn"})
MAX_CATEGORIES = 24
_NO_DATA_COLOR, _OTHER_COLOR = "#bdbdbd", "#e8e8e8"


def _side_breaks(values: list[float], lo: float, hi: float, classes: int) -> list[float]:
    """Quantile class limits from lo to hi for the values on one side of zero."""
    inner = sorted({values[int(len(values) * i / classes)] for i in range(1, classes)} - {lo, hi}) if values else []
    return [lo] + [b for b in inner if lo < b < hi] + [hi]


def _diverging_ranges(field: str, vals: list[float], base_hex: list[str], classes: int, base_sym: Any) -> list[Any]:
    """Classes below and above zero, with zero as a class limit: the light middle colours meet at 0."""
    from qgis.core import QgsRendererRange

    half = len(base_hex) // 2
    n_neg = max(1, classes // 2)
    n_pos = max(1, classes - n_neg)
    neg = _side_breaks([v for v in vals if v < 0], vals[0], 0.0, n_neg)
    pos = _side_breaks([v for v in vals if v > 0], 0.0, vals[-1], n_pos)
    colors = _interp_colors(base_hex[:half], len(neg) - 1) + _interp_colors(base_hex[half + 1:], len(pos) - 1)
    out = []
    for i, (lower, upper) in enumerate(list(zip(neg, neg[1:])) + list(zip(pos, pos[1:]))):
        sym = base_sym.clone()
        sym.setColor(QColor(colors[i]))
        out.append(QgsRendererRange(lower, upper, sym, f"{lower:,.2f} – {upper:,.2f}"))
    return out


def _with_no_data(renderer: Any, field: str, base_sym: Any, other_label: str = "") -> Any:
    """The renderer as rules, plus "No data" for empty values and, if given, a rule for all other values."""
    from qgis.core import QgsExpression, QgsRuleBasedRenderer

    rules = QgsRuleBasedRenderer.convertFromRenderer(renderer)
    root = rules.rootRule()
    empty = base_sym.clone()
    empty.setColor(QColor(_NO_DATA_COLOR))
    root.appendChild(QgsRuleBasedRenderer.Rule(empty, 0, 0, f"{QgsExpression.quotedColumnRef(field)} IS NULL", "No data"))
    if other_label:
        other = base_sym.clone()
        other.setColor(QColor(_OTHER_COLOR))
        root.appendChild(QgsRuleBasedRenderer.Rule(other, 0, 0, "ELSE", other_label))
    return rules


def _interp_colors(hex_colors: list[str], n: int) -> list[str]:
    if n <= 1:
        return [hex_colors[-1]]
    if n == len(hex_colors):
        return list(hex_colors)
    out: list[str] = []
    m = len(hex_colors) - 1
    for i in range(n):
        pos = (i / float(n - 1)) * m
        lo = int(math.floor(pos))
        hi = min(m, lo + 1)
        frac = pos - lo
        c1, c2 = QColor(hex_colors[lo]), QColor(hex_colors[hi])
        r = int(round(c1.red() + frac * (c2.red() - c1.red())))
        g = int(round(c1.green() + frac * (c2.green() - c1.green())))
        b = int(round(c1.blue() + frac * (c2.blue() - c1.blue())))
        out.append(f"#{r:02x}{g:02x}{b:02x}")
    return out


def enforce_cartographic_z_order() -> list[str]:
    """C++-safe stable cartographic ordering: Point -> Line -> Polygon -> Raster -> Basemap."""
    try:
        return sort_layer_tree_cartographic(recursive=True)
    except Exception:
        return []


def _plan_spatial_workflow(args: dict[str, Any], settings: SettingsStore | None = None) -> dict[str, Any]:
    goal = str(args.get("goal") or "").strip()
    in_refs = [str(x).strip() for x in (args.get("input_layers") or []) if str(x).strip()]
    req_fields = args.get("required_fields") or {}
    purpose = str(args.get("analysis_type") or "general").strip().lower()
    steps = [str(s).strip() for s in (args.get("steps") or []) if str(s).strip()]

    audits: list[dict[str, Any]] = []
    blockers: list[str] = []
    bboxes: list[tuple[str, tuple[float, float, float, float]]] = []
    semantics: dict[str, dict[str, str]] = {}

    for ref in in_refs:
        lyr = resolve_qgis_layer(ref)
        if lyr is None:
            blockers.append(f"Input layer '{ref}' not found in QGIS project.")
            continue
        b = layer_wgs84_bounds(lyr)
        row: dict[str, Any] = {
            "name": lyr.name(),
            "id": lyr.id(),
            "crs": lyr.crs().authid() if lyr.crs().isValid() else "UNKNOWN",
            "is_geographic_degrees": bool(lyr.crs().isValid() and lyr.crs().isGeographic()),
        }
        if hasattr(lyr, "featureCount"):
            fc = fast_feature_count(lyr)
            row["features"] = fc if fc is not None else "remote_stream"
            if fc == 0:
                blockers.append(f"Layer '{lyr.name()}' has 0 features.")
            fnames = [f.name() for f in lyr.fields()]
            row["fields"] = fnames[:40]
            semantics[lyr.name()] = {fn: classify_field_aggregation(fn) for fn in fnames[:40]}
            exp_cols = req_fields.get(ref) or req_fields.get(lyr.name()) or []
            miss_c = [c for c in exp_cols if c not in fnames]
            if miss_c:
                blockers.append(f"Layer '{lyr.name()}' lacks required field(s) {miss_c}.")
        if b is not None:
            row["bbox_wgs84"] = [round(v, 5) for v in b]
            bboxes.append((lyr.name(), b))
            sw = detect_swapped_lat_lon(*b)
            if sw:
                blockers.append(f"{lyr.name()}: {sw}")
        audits.append(row)

    overlaps: list[str] = []
    if len(bboxes) >= 2:
        ux0 = min(b[0] for _, b in bboxes)
        uy0 = min(b[1] for _, b in bboxes)
        ux1 = max(b[2] for _, b in bboxes)
        uy1 = max(b[3] for _, b in bboxes)
        for i in range(len(bboxes)):
            for j in range(i + 1, len(bboxes)):
                n1, b1 = bboxes[i]
                n2, b2 = bboxes[j]
                if (b1[2] < b2[0]) or (b2[2] < b1[0]) or (b1[3] < b2[1]) or (b2[3] < b1[1]):
                    blockers.append(f"DISJOINT_EXTENTS: '{n1}' and '{n2}' have zero spatial overlap in WGS 84.")
                else:
                    overlaps.append(f"'{n1}' <-> '{n2}': extents overlap.")
        crs_rec = recommend_projected_crs(ux0, uy0, ux1, uy1, purpose=purpose)
    elif len(bboxes) == 1:
        crs_rec = recommend_projected_crs(*bboxes[0][1], purpose=purpose)
    else:
        crs_rec = {"recommended_epsg": None, "rationale": "No valid layer extent available yet: use the UTM zone of the data."}

    eff = str((settings.effort_level if settings is not None else "") or "medium").strip().lower()
    max_tasks = get_task_batch_limit(eff)
    max_steps = get_step_budget(eff)
    over_budget = len(steps) > max_tasks

    out_plan: dict[str, Any] = {
        "feasible": len(blockers) == 0,
        "goal": goal,
        "blockers": blockers,
        "recommended_crs": crs_rec,
        "layers_audited": audits,
        "overlap_checks": overlaps,
        "field_aggregation_semantics": semantics,
        "validated_steps": steps,
        "effort_budget": {
            "effort": eff,
            "max_tasks_per_run": max_tasks,
            "max_steps_per_run": max_steps,
        },
        "task_limit_exceeded": over_budget,
        "batch_1_execute_now": steps[:max_tasks] if over_budget else steps,
        "deferred_next_batch": steps[max_tasks:] if over_budget else [],
    }
    if over_budget:
        out_plan["task_limit_notice"] = (
            f"This workflow has {len(steps)} tasks (recommended limit for Effort {eff.capitalize()}: "
            f"{max_tasks} tasks / {max_steps} steps per run). Run Batch 1 (the first {max_tasks} tasks) first, "
            f"then put the remaining {len(steps) - max_tasks} tasks in an Action Chip button."
        )
    if len(steps) >= 6:
        out_plan["processing_model_tip"] = (
            "For routine use, a chained workflow of 6 or more tasks saves time and tokens when stored as a QGIS Processing Model (.model3)."
        )
    return out_plan


def _prepare_clean_layer(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import QgsCoordinateReferenceSystem, QgsDistanceArea, QgsProject, QgsWkbTypes

    lyr = resolve_qgis_layer(str(args.get("layer") or ""))
    if lyr is None or not is_vector_layer(lyr):
        return tool_error("Source vector layer not found.", code="LAYER_NOT_FOUND")

    proj = QgsProject.instance()
    fc_fast = fast_feature_count(lyr)
    in_count = fc_fast if fc_fast is not None else -1
    inv_cnt, null_cnt = 0, 0
    # Cap Python GEOS pre-scan to <= 12,000 features; larger datasets go straight to compiled C++ fixgeometries!
    run_cpp_direct = in_count < 0 or in_count > 12000
    if not run_cpp_direct:
        for idx_f, feat in enumerate(lyr.getFeatures()):
            if (idx_f & 255) == 0 and is_run_cancelled():
                return tool_error("Layer preparation cancelled by user.", code="CANCELLED")
            g = feat.geometry()
            if g is None or g.isNull() or g.isEmpty():
                null_cnt += 1
            elif not g.isGeosValid():
                inv_cnt += 1

    work = lyr
    steps_done: list[str] = []
    if bool(args.get("fix_geometries", True)) and (run_cpp_direct or inv_cnt > 0):
        work = run_processing_safe("native:fixgeometries", {"INPUT": work, "METHOD": 1, "OUTPUT": "memory:"}, project=proj)["OUTPUT"]
        steps_done.append("Repaired invalid GEOS geometries via C++ engine." if run_cpp_direct else f"Repaired {inv_cnt} invalid GEOS geometries.")
    if bool(args.get("drop_null_geometries", True)) and (run_cpp_direct or null_cnt > 0):
        work = run_processing_safe("native:removenullgeometries", {"INPUT": work, "REMOVE_EMPTY": True, "OUTPUT": "memory:"}, project=proj)["OUTPUT"]
        steps_done.append("Removed null/empty geometries." if run_cpp_direct else f"Removed {null_cnt} null/empty geometries.")

    raw_crs = str(args.get("target_crs") or "auto").strip()
    crs_rec: dict[str, Any] = {}
    if raw_crs.lower() == "auto":
        b = layer_wgs84_bounds(lyr)
        if b is not None:
            crs_rec = recommend_projected_crs(*b, purpose=str(args.get("purpose") or "general"))
            target_auth = crs_rec["recommended_epsg"]
        else:
            target_auth = lyr.crs().authid()
    elif raw_crs.lower() in ("keep", "none", ""):
        target_auth = lyr.crs().authid()
    else:
        target_auth = f"EPSG:{raw_crs}" if raw_crs.isdigit() else raw_crs

    tcrs = QgsCoordinateReferenceSystem(target_auth)
    if not tcrs.isValid():
        return tool_error(f"Invalid target CRS '{target_auth}'.")

    if work.crs() != tcrs or work is lyr:
        work = run_processing_safe("native:reprojectlayer", {"INPUT": work, "TARGET_CRS": tcrs, "OUTPUT": "memory:"}, project=proj)["OUTPUT"]
        if lyr.crs() != tcrs:
            steps_done.append(f"Reprojected from {lyr.crs().authid()} to {tcrs.authid()}.")

    gtype = QgsWkbTypes.geometryDisplayString(work.geometryType())
    added_flds: list[str] = []
    if bool(args.get("add_geodesic_metrics", True)) and gtype in ("Polygon", "Line"):
        da = QgsDistanceArea()
        da.setSourceCrs(work.crs(), proj.transformContext())
        # the ellipsoid of the data, not of the project: a project set to NONE would give planar areas, in degrees here
        da.setEllipsoid(work.crs().ellipsoidAcronym() or "EPSG:7030")
        pr = work.dataProvider()
        ex_names = {f.name().lower() for f in work.fields()}
        to_add = []
        if gtype == "Polygon" and "area_ha" not in ex_names:
            to_add.append(qgs_field("area_ha", "double", 18, 4))
            added_flds.append("area_ha")
        l_col = "perim_m" if gtype == "Polygon" else "length_m"
        if l_col not in ex_names:
            to_add.append(qgs_field(l_col, "double", 18, 2))
            added_flds.append(l_col)
        if to_add:
            pr.addAttributes(to_add)
            work.updateFields()
            # only the fields added here: an area_ha of the user's own is kept as it is
            ia = work.fields().indexFromName("area_ha") if "area_ha" in added_flds else -1
            il = work.fields().indexFromName(l_col) if l_col in added_flds else -1
            upd: dict[int, dict[int, float]] = {}
            for feat in work.getFeatures():
                g = feat.geometry()
                if g is None or g.isEmpty():
                    continue
                m: dict[int, float] = {}
                if ia >= 0:
                    m[ia] = round(float(da.measureArea(g)) / 10000.0, 4)
                if il >= 0:
                    m[il] = round(float(da.measurePerimeter(g) if gtype == "Polygon" else da.measureLength(g)), 2)
                if m:
                    upd[feat.id()] = m
            if upd:
                pr.changeAttributeValues(upd)
            steps_done.append(f"Added ellipsoidal {added_flds} via QgsDistanceArea.")

    try:
        run_processing_safe("native:createspatialindex", {"INPUT": work}, project=proj)
    except Exception:
        logging.getLogger(LOG_NAME).debug("Handled non-fatal fallback in %s:%d", __name__, 285)

    work.setName(str(args.get("output_name") or f"{lyr.name()}_clean").strip())
    add_layer_cartographic(proj, work)
    out_fc = int(work.featureCount())
    warnings = [crs_rec["warning"]] if crs_rec.get("warning") else []
    return {
        "status": "ok",
        **({"warnings": warnings} if warnings else {}),
        "output_layer": work.name(),
        "output_layer_id": work.id(),
        "crs": work.crs().authid(),
        "crs_recommendation": crs_rec,
        "input_features": in_count if in_count >= 0 else out_fc,
        "output_features": out_fc,
        "invalid_geometries_repaired": inv_cnt,
        "added_geodesic_fields": added_flds,
        "steps_executed": steps_done,
    }


# Numbers that name something rather than count it: IDs, codes, years
_IDENTIFIER_RE = re.compile(
    r"(?i)^(?:id|fid|gid|uid|oid|objectid|ogc_fid|no|nomor\w*|no_\w+|nr|kode\w*|kd_\w*|code\w*|\w*_(?:id|kode|kd|code)|"
    r"tahun\w*|thn\w*|year\w*|\w*_(?:tahun|thn|year)|kodepos|zip\w*|postal\w*|nib|nik|nop)$")


def _spatial_aggregate_smart(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import QgsGeometry, QgsProject, QgsSpatialIndex, QgsWkbTypes

    mode = str(args.get("mode") or "spatial_join").strip().lower()
    target_lyr = resolve_qgis_layer(str(args.get("target_layer") or ""))
    if target_lyr is None:
        return tool_error("Target layer not found.", code="LAYER_NOT_FOUND")

    proj = QgsProject.instance()
    predicate = str(args.get("predicate") or "intersects").strip().lower()

    if mode == "dissolve":
        g_fields = [f for f in (args.get("group_fields") or []) if target_lyr.fields().indexFromName(str(f)) >= 0]
        zone_lyr = run_processing_safe("native:dissolve", {"INPUT": target_lyr, "FIELD": g_fields, "OUTPUT": "memory:"}, project=proj)["OUTPUT"]
        join_lyr = target_lyr
    else:
        join_lyr = resolve_qgis_layer(str(args.get("join_layer") or ""))
        if join_lyr is None:
            return tool_error("Join layer not found for spatial_join mode.", code="LAYER_NOT_FOUND")
        zone_lyr = run_processing_safe("native:reprojectlayer", {"INPUT": target_lyr, "TARGET_CRS": target_lyr.crs(), "OUTPUT": "memory:"}, project=proj)["OUTPUT"]

    req_f = [str(x).strip() for x in (args.get("fields") or []) if str(x).strip()]
    exp_sum = {str(x).strip() for x in (args.get("sum_fields") or [])}
    exp_wm = {str(x).strip() for x in (args.get("weighted_mean_fields") or [])}
    candidates = [
        f.name() for f in join_lyr.fields()
        if f.isNumeric() and (not req_f or f.name() in req_f) and not (mode == "dissolve" and f.name() in (args.get("group_fields") or []))
    ]
    # codes, IDs and years are numbers, but a sum of them means nothing
    not_aggregated = [n for n in candidates if _IDENTIFIER_RE.match(n) and n not in exp_sum and n not in exp_wm]
    num_f = [n for n in candidates if n not in not_aggregated]

    if exp_sum and not bool(args.get("force_raw_sum", False)):
        bad = [f for f in exp_sum if classify_field_aggregation(f) == "intensive"]
        if bad:
            return tool_error(
                f"Anti-MAUP Guard: Refusing to `SUM` intensive rate/density field(s) {bad}. Use `weighted_mean_fields` or automatic classification.",
                code="MAUP_AGGREGATION_GUARD",
            )

    ext_cols, int_cols = [], []
    for fn in num_f:
        if fn in exp_wm or (fn not in exp_sum and classify_field_aggregation(fn) == "intensive"):
            int_cols.append(fn)
        else:
            ext_cols.append(fn)

    xf = make_coord_transform(join_lyr.crs(), zone_lyr.crs(), proj) if join_lyr.crs() != zone_lyr.crs() else None
    j_recs: list[tuple[Any, dict[str, float]]] = []
    for jf in join_lyr.getFeatures():
        jg = QgsGeometry(jf.geometry())
        if jg is None or jg.isEmpty():
            continue
        if xf is not None:
            jg.transform(xf)
        vals: dict[str, float] = {}
        for col in ext_cols + int_cols:
            rv = clean_attr_value(jf[col])
            if rv is not None:
                try:
                    vals[col] = float(rv)
                except (TypeError, ValueError):
                    logging.getLogger(LOG_NAME).debug("Value of %s is not a number: %r", col, rv)
        j_recs.append((jg, vals))

    pr = zone_lyr.dataProvider()
    ex_z = {f.name() for f in zone_lyr.fields()}
    specs: list[tuple[str, str, str]] = [("join_count", "count", "join_count")]
    for c in ext_cols:
        oc = f"{c}_sum" if f"{c}_sum" not in ex_z else f"{c}_tot"
        specs.append((c, "sum", oc))
    for c in int_cols:
        oc = f"{c}_wmean" if f"{c}_wmean" not in ex_z else f"{c}_avg"
        specs.append((c, "wmean", oc))

    new_qgs = [
        qgs_field(oc, "int" if k == "count" else "double", 18, 0 if k == "count" else 4)
        for (_, k, oc) in specs
        if oc not in ex_z
    ]
    if new_qgs:
        pr.addAttributes(new_qgs)
        zone_lyr.updateFields()

    join_kind = QgsWkbTypes.geometryDisplayString(join_lyr.geometryType())
    zones_are_areas = QgsWkbTypes.geometryDisplayString(zone_lyr.geometryType()) == "Polygon"
    poly_both = join_kind == "Polygon" and zones_are_areas
    apportion = arg_flag(args, "apportion_extensive_by_area", True)
    zone_geoms: dict[int, Any] = {}
    zone_index = QgsSpatialIndex()
    for zf in zone_lyr.getFeatures():
        zg = zf.geometry()
        if zg is not None and not zg.isEmpty():
            zone_geoms[zf.id()] = QgsGeometry(zg)
            zone_index.addFeature(zf)

    # Every join object is shared out over the zones it falls in: by area or length, a point to one zone only
    hits: dict[int, list[tuple[float, float, dict[str, float]]]] = {zid: [] for zid in zone_geoms}
    outside = 0
    for jg, vals in j_recs:
        parts: list[tuple[int, float, float]] = []  # (zone, share of the object, weight for means)
        for zid in sorted(zone_index.intersects(jg.boundingBox())):
            zg = zone_geoms[zid]
            if predicate == "within":
                if jg.within(zg):
                    parts.append((zid, 1.0, max(1e-9, jg.area()) if poly_both else 1.0))
            elif predicate == "contains":
                if zg.within(jg):
                    parts.append((zid, (zg.area() / jg.area()) if (poly_both and jg.area() > 0) else 1.0,
                                  max(1e-9, zg.area()) if poly_both else 1.0))
            elif zg.intersects(jg):
                if zones_are_areas and join_kind in ("Polygon", "Line"):
                    inter = zg.intersection(jg)
                    measure = 0.0 if inter is None or inter.isEmpty() else (inter.area() if join_kind == "Polygon" else inter.length())
                    whole = jg.area() if join_kind == "Polygon" else jg.length()
                    if measure <= 1e-9:
                        continue  # only touches the border
                    parts.append((zid, min(1.0, measure / whole) if whole > 0 else 1.0, measure))
                else:
                    parts.append((zid, 1.0, 1.0))
        if parts and join_kind == "Point" and predicate != "contains":
            parts = parts[:1]  # a point on the border between two zones belongs to one of them
        if parts and predicate == "largest_overlap":
            best = max(parts, key=lambda part: part[2])
            parts = [(best[0], 1.0, best[2])]
        if not parts:
            outside += 1
        for zid, share, weight in parts:
            hits[zid].append((weight, share if apportion else 1.0, vals))

    upd: dict[int, dict[int, Any]] = {}
    matched = 0
    out_totals = {c: 0.0 for c in ext_cols}
    for zid, zone_hits in hits.items():
        if zone_hits:
            matched += 1
        row_u: dict[int, Any] = {}
        for (sc, k, oc) in specs:
            fi = zone_lyr.fields().indexFromName(oc)
            if fi < 0:
                continue
            if k == "count":
                row_u[fi] = len(zone_hits)
            elif k == "sum":
                total = sum(v[sc] * r for (_, r, v) in zone_hits if sc in v)
                out_totals[sc] += total
                row_u[fi] = round(total, 4)
            elif k == "wmean":
                num = sum(v[sc] * w for (w, _, v) in zone_hits if sc in v)
                den = sum(w for (w, _, v) in zone_hits if sc in v)
                row_u[fi] = round(num / den, 4) if den > 0 else None
        upd[zid] = row_u
    totals_check = {}
    for c in ext_cols:
        given = sum(v[c] for (_, v) in j_recs if c in v)
        totals_check[c] = {"input": round(given, 4), "output": round(out_totals[c], 4), "difference": round(out_totals[c] - given, 4)}

    if upd:
        pr.changeAttributeValues(upd)

    zone_lyr.setName(str(args.get("output_name") or f"{target_lyr.name()}_{mode}_smart").strip())
    add_layer_cartographic(proj, zone_lyr)
    return {
        "status": "ok",
        "output_layer": zone_lyr.name(),
        "output_layer_id": zone_lyr.id(),
        "zones_total": int(zone_lyr.featureCount()),
        "zones_matched": matched,
        "boundary_touches_excluded": zones_are_areas and join_kind in ("Polygon", "Line"),
        "shared_by": ("area" if join_kind == "Polygon" else "length" if join_kind == "Line" else "one zone per point") if apportion else "none",
        "extensive_sum_fields": [oc for (_, k, oc) in specs if k == "sum"],
        "intensive_area_weighted_mean_fields": [oc for (_, k, oc) in specs if k == "wmean"],
        "fields_not_aggregated": not_aggregated,
        "totals_check": totals_check,
        "join_features_outside_all_zones": outside,
        "note": "totals_check compares each summed field before and after; a difference comes from objects outside every zone.",
    }


def _apply_cartographic_theme(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import (
        QgsCategorizedSymbolRenderer,
        QgsClassificationEqualInterval,
        QgsClassificationJenks,
        QgsClassificationQuantile,
        QgsGraduatedSymbolRenderer,
        QgsPalLayerSettings,
        QgsRendererCategory,
        QgsSymbol,
        QgsTextBufferSettings,
        QgsTextFormat,
        QgsVectorLayerSimpleLabeling,
    )

    lyr = resolve_qgis_layer(str(args.get("layer") or ""))
    field = str(args.get("field") or "").strip()
    if lyr is None or not hasattr(lyr, "fields"):
        return tool_error("Vector layer not found.", code="LAYER_NOT_FOUND")
    from qgis.core import QgsField
    flds = lyr.fields()
    idx_f = flds.indexFromName(field)
    if idx_f < 0:
        return tool_error(f"Field '{field}' not found on '{lyr.name()}'.")

    base_sym = QgsSymbol.defaultSymbol(lyr.geometryType())
    if base_sym is None:
        return tool_error(f"Layer '{lyr.name()}' is an attribute-only table without renderable geometry.")

    fld = QgsField(flds.field(idx_f))
    req_attr = build_no_geom_request([idx_f])
    scheme = str(args.get("scheme") or "auto").strip().lower()
    n_cls = max(3, min(9, int(args.get("classes") or 5)))
    pal_req = str(args.get("palette") or "auto").strip()

    notes: list[str] = []
    nulls = 0
    if fld.isNumeric() and scheme != "categorized":
        vals = []
        for r_i, feat in enumerate(lyr.getFeatures(req_attr)):
            if (r_i & 1023) == 0 and is_run_cancelled():
                return tool_error("Symbology classification cancelled by user.", code="CANCELLED")
            v = clean_attr_value(feat[idx_f])
            if v is None:
                nulls += 1
                continue
            try:
                fv = float(v)
            except (TypeError, ValueError):
                nulls += 1
                continue
            if math.isfinite(fv):
                vals.append(fv)
            else:
                nulls += 1
        if not vals:
            return tool_error(f"Numeric field '{field}' has no finite values.")
        vals.sort()
        mean = sum(vals) / len(vals)
        std = math.sqrt(sum((x - mean) ** 2 for x in vals) / max(1, len(vals)))
        skew = (sum(((x - mean) / std) ** 3 for x in vals) / len(vals)) if std > 1e-12 else 0.0
        pal = ("RdBu" if (vals[0] < 0.0 < vals[-1]) else "YlGnBu") if (pal_req == "auto" or pal_req not in COLORBREWER_PALETTES) else pal_req
        base_hex = list(reversed(COLORBREWER_PALETTES[pal])) if bool(args.get("invert_palette", False)) else COLORBREWER_PALETTES[pal]
        method = ("jenks" if abs(skew) >= 0.75 else "quantile") if scheme in ("auto", "") else scheme
        eff_n = min(n_cls, max(2, len(set(vals))))
        colors = _interp_colors(base_hex, eff_n)

        if pal in DIVERGING_PALETTES and vals[0] < 0.0 < vals[-1]:
            method = "diverging_at_zero"
            rend = QgsGraduatedSymbolRenderer(field, _diverging_ranges(field, vals, base_hex, eff_n, base_sym))
            notes.append("Classes meet at 0, so the light middle colours of the diverging palette are at zero.")
        else:
            rend = QgsGraduatedSymbolRenderer(field)
            rend.setClassificationMethod(
                QgsClassificationQuantile() if method == "quantile"
                else (QgsClassificationEqualInterval() if method == "equal_interval" else QgsClassificationJenks())
            )
            rend.setSourceSymbol(base_sym.clone())
            rend.updateClasses(lyr, eff_n)
            for i, rng in enumerate(rend.ranges()):
                if i < len(colors):
                    s = rng.symbol().clone()
                    s.setColor(QColor(colors[i]))
                    rend.updateRangeSymbol(i, s)
                rend.updateRangeLabel(i, f"{rng.lowerValue():,.2f} – {rng.upperValue():,.2f}")
        lyr.setRenderer(_with_no_data(rend, field, base_sym) if nulls else rend)
        if nulls:
            notes.append(f"{nulls} feature(s) without a value are drawn grey as 'No data'.")
    else:
        method = "categorized"
        pal = pal_req if pal_req in COLORBREWER_PALETTES else "Set2"
        base_hex = COLORBREWER_PALETTES[pal]
        uniq, seen = [], set()
        for r_i, feat in enumerate(lyr.getFeatures(req_attr)):
            if (r_i & 1023) == 0 and is_run_cancelled():
                return tool_error("Symbology classification cancelled by user.", code="CANCELLED")
            v = clean_attr_value(feat[idx_f])
            if v is None:
                nulls += 1
            elif str(v) not in seen:
                seen.add(str(v))
                uniq.append(v)
        cats = []
        for i, v in enumerate(uniq[:MAX_CATEGORIES]):
            s = base_sym.clone()
            s.setColor(QColor(base_hex[i % len(base_hex)]))
            cats.append(QgsRendererCategory(v, s, str(v)))
        rest = len(uniq) - len(cats)
        other = "Other values" if rest > 0 else ""
        rend = QgsCategorizedSymbolRenderer(field, cats)
        lyr.setRenderer(_with_no_data(rend, field, base_sym, other) if (nulls or rest) else rend)
        if rest:
            notes.append(f"{len(uniq)} different values: the first {len(cats)} have their own colour, the other {rest} are drawn as 'Other values'.")
        if nulls:
            notes.append(f"{nulls} feature(s) without a value are drawn grey as 'No data'.")

    lbl_f = str(args.get("label_field") or "").strip()
    if lbl_f and lyr.fields().indexFromName(lbl_f) >= 0:
        ps = QgsPalLayerSettings()
        ps.fieldName = lbl_f
        ps.enabled = True
        tf = QgsTextFormat()
        tf.setSize(9.0)
        tf.setColor(QColor("#1f2937"))
        tb = QgsTextBufferSettings()
        tb.setEnabled(True)
        tb.setSize(1.0)
        tb.setColor(QColor("#ffffff"))
        tf.setBuffer(tb)
        ps.setFormat(tf)
        lyr.setLabeling(QgsVectorLayerSimpleLabeling(ps))
        lyr.setLabelsEnabled(True)

    lyr.triggerRepaint()
    # the user's own layer order is kept unless the agent was asked to put points over lines over polygons
    z_notes = enforce_cartographic_z_order() if arg_flag(args, "reorder_layers") else []
    out = {
        "status": "ok",
        "layer": lyr.name(),
        "field": field,
        "classification_method": method,
        "colorbrewer_palette": pal,
        "z_order_adjustments": z_notes,
        "symbolic_cartographic_audit": inspect_cartographic_state(),
    }
    if notes:
        out["notes"] = notes
    return out


def _geometry_sample(layer: Any) -> dict[str, int]:
    """Counts empty and invalid geometries in the first 10,000 features."""
    sampled = empty = invalid = 0
    for feat in layer.getFeatures():
        if (sampled & 255) == 0 and is_run_cancelled():
            raise ExportError("GeoPackage export cancelled by the user.", "CANCELLED")
        geom = feat.geometry()
        if geom is None or geom.isEmpty():
            empty += 1
        elif not geom.isGeosValid():
            invalid += 1
        sampled += 1
        if sampled >= 10000:
            break
    return {"sampled": sampled, "empty": empty, "valid": sampled - empty - invalid}


def _embed_style_and_metadata(layer: Any, gpkg_path: str, table: str, quality: dict[str, int], lineage: str) -> dict[str, Any]:
    """Saves the layer style and an ISO 19157-1 quality note inside the GeoPackage."""
    from qgis.core import QgsLayerMetadata, QgsVectorLayer

    done = {"embedded_qml_and_ogc_sld": False, "embedded_iso19157_metadata": False}
    stored = QgsVectorLayer(f"{gpkg_path}|layername={table}", layer.name(), "ogr")
    if not stored.isValid():
        return done
    n, empty = quality["sampled"], quality["empty"]
    try:
        if layer.renderer() is not None:
            stored.setRenderer(layer.renderer().clone())
        style_name = f"Default {PRODUCT} Style (QML + OGC SLD)"
        if hasattr(stored, "saveStyleToDatabaseV2"):  # saveStyleToDatabase is deprecated in QGIS 4
            _results, style_error = stored.saveStyleToDatabaseV2(table, style_name, True, "")
        else:
            style_error = stored.saveStyleToDatabase(table, style_name, True, "")
        done["embedded_qml_and_ogc_sld"] = not style_error
        metadata = QgsLayerMetadata()
        metadata.setTitle(layer.name())
        metadata.setAbstract(
            f"ISO 19157-1 Quality (sampled {n}/{stored.featureCount()}) — Completeness: {n - empty}/{n}; "
            f"Topological Validity (OGC SFA): {quality['valid']}/{max(1, n - empty)}; CRS: {stored.crs().authid()}."
        )
        metadata.setHistory([f"[{datetime.datetime.now(datetime.timezone.utc).isoformat()}] {lineage}"])
        stored.setMetadata(metadata)
        stored.saveDefaultMetadata()
        done["embedded_iso19157_metadata"] = True
    except Exception as exc:
        logging.getLogger(LOG_NAME).debug("Style or metadata not saved in the GeoPackage: %s", exc)
    return done


@export_tool
def _export_ogc_geopackage_bundle(args: dict[str, Any], settings: SettingsStore) -> dict[str, Any]:
    raw_out = str(args.get("output_path") or "").strip()
    if not raw_out:
        raise ExportError("Provide `output_path` (a .gpkg file).", "MISSING_PATH")
    ext = file_extension(raw_out)
    if ext not in ("", ".gpkg"):
        raise ExportError(f"This tool writes .gpkg files, not '{ext}'.", "UNSUPPORTED_FORMAT", "Use `export_layer` for other file types.")
    resolved_path, matched_cf, err = resolve_in_connected_folders(raw_out if ext else raw_out + ".gpkg", require_write=True, settings=settings)
    if err:
        raise ExportError(err, "FOLDER_PERMISSION_DENIED")
    refs = layer_refs(args.get("layers"))
    if not refs:
        raise ExportError("Provide at least one vector layer name/ID in `layers`.", "LAYER_NOT_FOUND")
    layers = vector_layers(refs)
    crs = output_crs(args.get("target_crs"), layers, ".gpkg")
    lineage = str(args.get("lineage_notes") or f"Validated and bundled by {PRODUCT} Spatial Harness.").strip()

    items, quality = [], {}
    for idx, lyr in enumerate(layers, 1):
        safe_stem = sanitize_windows_filename(lyr.name(), fallback=f"layer_{idx}")
        table = "".join(c if (c.isalnum() or c == "_") else "_" for c in safe_stem).strip("_").lower() or f"layer_{idx}"
        items.append((lyr, table))
        quality[lyr.id()] = _geometry_sample(lyr)

    rows = export_tables(
        items, resolved_path, overwrite=arg_flag(args, "overwrite"), crs=crs,
        finish=lambda lyr, path, table: _embed_style_and_metadata(lyr, path, table, quality[lyr.id()], lineage))
    exported = [
        {
            "table": row["table"],
            "source_layer": row["layer"],
            "crs": row["crs"],
            "features": row["features"],
            "iso19157_sampled": quality[lyr.id()]["sampled"],
            "iso19157_valid_in_sample": quality[lyr.id()]["valid"],
            "embedded_qml_and_ogc_sld": row["embedded_qml_and_ogc_sld"],
            "embedded_iso19157_metadata": row["embedded_iso19157_metadata"],
        }
        for lyr, row in zip(layers, rows)
    ]

    # OGC GeoPackage 1.4 Core + R-Tree + SLD Style Table Compliance Verification (`?mode=ro`)
    ogc_audit: dict[str, Any] = {
        "gpkg_spatial_ref_sys": False,
        "gpkg_contents": False,
        "gpkg_geometry_columns": False,
        "layer_styles_table": False,
        "rtree_indexes": [],
    }
    settle_gpkg(resolved_path)
    try:
        conn = sqlite3.connect(to_sqlite_ro_uri(resolved_path), uri=True)
        try:
            tbls = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            ogc_audit["gpkg_spatial_ref_sys"] = "gpkg_spatial_ref_sys" in tbls
            ogc_audit["gpkg_contents"] = "gpkg_contents" in tbls
            ogc_audit["gpkg_geometry_columns"] = "gpkg_geometry_columns" in tbls
            ogc_audit["layer_styles_table"] = "layer_styles" in tbls
            ogc_audit["rtree_indexes"] = [t for t in tbls if t.startswith("rtree_")]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logging.getLogger(LOG_NAME).debug("GeoPackage check skipped: %s", exc)

    sidecar = ""
    if arg_flag(args, "write_lineage_sidecar"):
        folder, name = os.path.split(resolved_path)
        present = {n.lower()[:-5] for n in os.listdir(folder) if n.lower().endswith(".json")}
        sidecar = os.path.join(folder, unique_names([f"{name}.lineage"], blocked=present, avoid=present)[0] + ".json")
        with open(sidecar, "w", encoding="utf-8") as fh:
            json.dump({"standard": "ISO 19157-1:2023 & OGC GeoPackage 1.4", "tables": exported, "ogc_compliance": ogc_audit}, fh, indent=2)

    return {
        "status": "ok",
        "output_path": resolved_path,
        "connected_folder": matched_cf.label if matched_cf else "",
        "tables_exported": exported,
        "ogc_geopackage_compliance": ogc_audit,
        "lineage_sidecar": sidecar or "embedded_in_gpkg_only",
    }


def _audit_cartography_and_quality(args: dict[str, Any], settings: SettingsStore) -> dict[str, Any]:
    carto = inspect_cartographic_state()
    checks: list[dict[str, Any]] = []
    try:
        from qgis.core import QgsProject
        refs = [str(x).strip() for x in (args.get("layers") or []) if str(x).strip()]
        lyrs = [resolve_qgis_layer(r) for r in refs if resolve_qgis_layer(r)] if refs else list(QgsProject.instance().mapLayers().values())
        for lyr in lyrs[:12]:
            if not is_vector_layer(lyr):
                continue
            sampled, inv, emp = 0, 0, 0
            for feat in lyr.getFeatures():
                g = feat.geometry()
                if g is None or g.isEmpty():
                    emp += 1
                elif not g.isGeosValid():
                    inv += 1
                sampled += 1
                if sampled >= 1000:
                    break
            wb = layer_wgs84_bounds(lyr)
            checks.append({
                "layer": lyr.name(),
                "crs": lyr.crs().authid(),
                "features": int(lyr.featureCount()),
                "invalid_in_sample": inv,
                "empty_in_sample": emp,
                "axis_warning": detect_swapped_lat_lon(*wb) if wb else None,
            })
    except Exception:
        logging.getLogger(LOG_NAME).debug("Handled non-fatal fallback in %s:%d", __name__, 752)

    lesson = str(args.get("record_project_lesson") or "").strip()
    if lesson:
        EpisodicSpatialMemory(settings).record_lesson(lesson)
    return {"cartographic_audit": carto, "iso19157_layer_quality": checks, "lesson_recorded": bool(lesson)}


def register_spatial_macro_tools(registry: ToolRegistry, settings: SettingsStore) -> None:
    registry.register(ToolSpec(
        name="plan_spatial_workflow",
        category="spatial_harness",
        danger="read",
        description="Validate a multi-step geospatial workflow DAG before executing tools: checks layer existence, pairwise WGS84 bbox overlap (GeoBenchX unsolvability gate), Anti-MAUP field semantics, and calculates exact local UTM or Equal-Area EPSG.",
        parameters={
            "type": "object",
            "properties": {
                "goal": {"type": "string", "description": "Analytical goal."},
                "input_layers": {"type": "array", "items": {"type": "string"}, "description": "Input layer names or IDs."},
                "analysis_type": {"type": "string", "enum": ["general", "distance", "area", "density", "statistics"], "description": "Measurement focus."},
                "required_fields": {"type": "object", "description": "Optional {layer_name: [fields]} requirement map."},
                "steps": {"type": "array", "items": {"type": "string"}, "description": "Planned geoprocessing steps."},
            },
            "required": ["goal", "input_layers"],
        },
        handler=lambda a: _plan_spatial_workflow(a, settings),
    ))
    registry.register(ToolSpec(
        name="prepare_clean_layer",
        category="spatial_harness",
        danger="write",
        description="Non-destructive 4-in-1 vector preparation macro-tool: repairs invalid GEOS geometries, drops null geometries, reprojects to `target_crs` ('auto' computes local UTM or multi-zone Equal-Area EPSG), builds spatial index, and computes ellipsoidal `area_ha` / `length_m`.",
        parameters={
            "type": "object",
            "properties": {
                "layer": {"type": "string", "description": "Source vector layer name or ID."},
                "target_crs": {"type": "string", "description": "Target EPSG or 'auto' (default)."},
                "purpose": {"type": "string", "enum": ["general", "distance", "area"], "description": "CRS optimization goal."},
                "fix_geometries": {"type": "boolean", "description": "Repair invalid GEOS rings (default true)."},
                "drop_null_geometries": {"type": "boolean", "description": "Drop null/empty geometries (default true)."},
                "add_geodesic_metrics": {"type": "boolean", "description": "Add ellipsoidal `area_ha` and `length_m`/`perim_m` (default true)."},
                "output_name": {"type": "string", "description": "Optional output layer name."},
            },
            "required": ["layer"],
        },
        handler=_prepare_clean_layer,
    ))
    registry.register(ToolSpec(
        name="spatial_aggregate_smart",
        category="spatial_harness",
        danger="write",
        description=("Anti-MAUP Spatial Join or Dissolve macro-tool: shares each object out over the zones it falls in (polygons by area, "
                     "lines by length, a point to one zone; boundary touches excluded), sums extensive counts and gives area-weighted means "
                     "of intensive rates/densities. IDs, codes and years are not summed. `totals_check` compares each total before and after."),
        parameters={
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["spatial_join", "dissolve"], "description": "Aggregation mode."},
                "target_layer": {"type": "string", "description": "Target zone layer (or layer to dissolve)."},
                "join_layer": {"type": "string", "description": "Join source layer when mode='spatial_join'."},
                "group_fields": {"type": "array", "items": {"type": "string"}, "description": "Group columns when mode='dissolve'."},
                "predicate": {"type": "string", "enum": ["intersects", "within", "contains", "largest_overlap"],
                              "description": "Spatial predicate; largest_overlap gives each object whole to the zone it overlaps most."},
                "fields": {"type": "array", "items": {"type": "string"}, "description": "Optional subset of numeric fields."},
                "sum_fields": {"type": "array", "items": {"type": "string"}, "description": "Explicit extensive fields to SUM."},
                "weighted_mean_fields": {"type": "array", "items": {"type": "string"}, "description": "Explicit intensive fields for area-weighted mean."},
                "apportion_extensive_by_area": {"type": "boolean", "description": "Share extensive values by the part of each object in a zone (default true); false counts the whole value in every zone it touches."},
                "force_raw_sum": {"type": "boolean", "description": "SUM the `sum_fields` even when a name looks like a rate or density. Only after checking with the user that it is a count."},
                "output_name": {"type": "string", "description": "Optional output layer name."},
            },
            "required": ["target_layer"],
        },
        handler=_spatial_aggregate_smart,
    ))
    registry.register(ToolSpec(
        name="apply_cartographic_theme",
        category="spatial_harness",
        danger="write",
        description=("Perceptual Cartography Compiler: applies skewness-aware Jenks, Quantile, or Categorized classification with ColorBrewer 2.0 "
                     "colorblind-safe palettes (diverging palettes centred on 0), 'No data' and 'Other values' classes so every feature is drawn, "
                     "optional halo labels, optional Point->Line->Polygon->Raster z-order, and Symbolic Cartographic Audit."),
        parameters={
            "type": "object",
            "properties": {
                "layer": {"type": "string", "description": "Vector layer name or ID."},
                "field": {"type": "string", "description": "Attribute column to map."},
                "scheme": {"type": "string", "enum": ["auto", "jenks", "quantile", "equal_interval", "categorized"], "description": "Classification scheme."},
                "palette": {"type": "string", "enum": ["auto", "YlGnBu", "YlOrRd", "Blues", "Greens", "Viridis", "RdBu", "BrBG", "RdYlGn", "Set2", "Paired", "Dark2"], "description": "ColorBrewer 2.0 palette."},
                "classes": {"type": "integer", "minimum": 3, "maximum": 9, "description": "Number of classes (default 5)."},
                "invert_palette": {"type": "boolean", "description": "Invert ramp direction."},
                "reorder_layers": {"type": "boolean", "description": "Also move layers to Points over Lines over Polygons over Rasters (default false: the user's order is kept)."},
                "label_field": {"type": "string", "description": "Optional label attribute with halo buffer."},
            },
            "required": ["layer", "field"],
        },
        handler=_apply_cartographic_theme,
    ))
    registry.register(ToolSpec(
        name="export_ogc_geopackage_bundle",
        category="spatial_harness",
        danger="write",
        dynamic_danger=overwrite_danger,
        description="Export vector layers to an OGC-compliant GeoPackage (.gpkg) inside a Read & Write Connected Folder with verified R-tree indexes, embedded QML + OGC SLD styles, and embedded ISO 19157-1 lineage metadata. Other tables of an existing GeoPackage stay as they are.",
        parameters={
            "type": "object",
            "properties": {
                "output_path": {"type": "string", "description": "Destination .gpkg path inside a Read & Write Connected Folder."},
                "layers": {"type": "array", "items": {"type": "string"}, "description": "Vector layer names or IDs to bundle."},
                "target_crs": {"type": "string", "description": "Optional target EPSG code."},
                "lineage_notes": {"type": "string", "description": "ISO 19157-1 processing lineage note embedded into GeoPackage metadata."},
                "overwrite": {"type": "boolean", "description": "Replace existing tables of the same name (default false). Only when the user asked for it."},
                "write_lineage_sidecar": {"type": "boolean", "description": "Also write `.lineage.json` sidecar (default false)."},
            },
            "required": ["output_path", "layers"],
        },
        handler=lambda a: _export_ogc_geopackage_bundle(a, settings),
    ))
    registry.register(ToolSpec(
        name="audit_cartography_and_quality",
        category="spatial_harness",
        danger="read",
        description="Run a ~80-token Symbolic Cartographic & ISO 19157-1 Spatial Quality Audit across visible layers and layouts (works even on text-only non-Vision models): detects occlusion, class imbalance, missing label halos, invalid geometries, and records optional project lessons.",
        parameters={
            "type": "object",
            "properties": {
                "layers": {"type": "array", "items": {"type": "string"}, "description": "Optional layer names/IDs to audit."},
                "record_project_lesson": {"type": "string", "description": "Optional concise project convention (<140 chars) to save in Episodic Spatial Memory."},
            },
        },
        handler=lambda a: _audit_cartography_and_quality(a, settings),
    ))
