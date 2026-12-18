# SPDX-License-Identifier: GPL-2.0-or-later
"""
GeoQC Spatial Quality Control, Indonesian Domain Presets, Safe Non-Destructive
Topology/Road Repair, Batch Folder CRS/Datum Scanner & HTML Audit Report Suite
for the Q-Copilot plugins (`tools/geoqc_tools.py`).

Adapted from and compatible with `GeoQC` v0.2.0 (`https://github.com/nandaisnanda/GeoQC`,
PyPI `geoqc`, Copyright (c) 2026 Ananda Gunawan, MIT License — see `NOTICE.md`).

Dual-Engine Execution (Zero Mandatory External `pip`):
1. If the external `geoqc` library is installed in QGIS's Python environment, uses its
   domain validators/repairers directly where applicable.
2. Always provides a 100% self-contained in-process Shapely 2.x + PyQGIS GEOS + pure-Python
   WKT fallback engine implementing GeoQC's exact issue codes, size-normalized scoring
   policy, 5 built-in Indonesian presets (`batas-administrasi`, `bidang-tanah`,
   `kawasan-hutan`, `jalan`, `konsesi-kawasan-hutan`), non-destructive geometry & road
   repair, pinpointing `QC_Issues_<layer>` vector layer creation, and standalone HTML reports.
"""

from __future__ import annotations


import datetime
import hashlib
import html
import math
import os
import re
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from typing import Any

from ..core.brand import PRODUCT
from ..core.compat import (
    add_layer_cartographic,
    close_connections,
    is_run_cancelled,
    is_vector_layer,
    layer_file,
    layers_on_paths,
    qgs_field,
    release_qgis_handle,
    sanitize_windows_filename,
    to_sqlite_ro_uri,
)
from ..core.connected_folders import ConnectedFolderStore, resolve_in_connected_folders
from ..core.qc_geometry import (
    NODE_SIZE,
    NOISE_WIDTH,
    MetreScale,
    RoadNetwork,
    holes_in,
    neighbour_pairs,
    polygons_in,
    solid_area,
    with_gap,
)
from ..core.safe_export import ExportError, export_tables, export_tool, file_extension, plan_tables
from ..core.settings import SettingsStore
from ..core.spatial_harness import (
    detect_swapped_lat_lon,
    layer_wgs84_bounds,
    recommend_projected_crs,
    resolve_qgis_layer,
)
from ..core.tool_registry import ToolRegistry, ToolSpec, arg_flag, overwrite_danger, tool_error

HAS_SHAPELY = False  # Strictly disabled: prevents dual-libgeos C++ ABI collision crashes inside QGIS!

_AUDIT_FEATURES = 50000  # default of geoqc_audit_layer
_FOLDER_FEATURES = 20000  # default of geoqc_audit_folder, for each dataset
_MAX_AUDIT_FEATURES = 100000
_MAX_REPAIR_FEATURES = 200000
_MAX_GAP_VERTICES = 5_000_000  # finding gaps merges all polygons in one step that cannot be interrupted: some 15 s
_MAX_ISSUES = 20000  # more problems than anybody works through; the audit stops there
_MIN_OVERLAP_M2 = 1e-6
_AT_ROAD_END = 0.001  # metres; a crossing this close to a road end has its node
_SEVERITY_ORDER = {"critical": 0, "error": 1, "warning": 2, "info": 3}
_REPORT_ROWS = 500  # rows for each dataset in the HTML report
_FOLDER_REPORT_ROWS = 200  # the same for a folder, which has many datasets
_REPORT_MARK = "GeoQC Spatial Quality Audit"  # every report has it; only such files are written over


def _has_native_qgs_geos() -> bool:
    """True when running inside live QGIS with native C++ `QgsGeometry` GEOS & `QgsSpatialIndex`."""
    try:
        from qgis.core import QgsGeometry, QgsSpatialIndex
        return callable(getattr(QgsGeometry, "fromWkt", None)) and callable(getattr(QgsSpatialIndex, "__init__", None))
    except Exception:
        return False


def _qgs_geom_type_name(g: Any) -> str:
    from qgis.core import QgsWkbTypes
    if g is None or g.isNull() or g.isEmpty():
        return "Empty"
    disp = str(QgsWkbTypes.displayString(g.wkbType()) or "").strip()
    low = disp.lower()
    if "multipolygon" in low or "multisurface" in low:
        return "MultiPolygon"
    if "polygon" in low or "surface" in low:
        return "Polygon"
    if "multilinestring" in low or "multicurve" in low:
        return "MultiLineString"
    if "linestring" in low or "line" in low or "curve" in low:
        return "LineString"
    if "multipoint" in low:
        return "MultiPoint"
    if "point" in low:
        return "Point"
    return disp or "Geometry"


def _qgs_rep_xy(g: Any) -> tuple[float, float] | None:
    """A point on the geometry to pin a finding to, or None when there is no such point."""
    point = g.pointOnSurface()
    if point.isNull() or point.isEmpty():
        point = g.centroid()
    if point.isNull() or point.isEmpty():
        return None
    xy = point.asPoint()
    return (float(xy.x()), float(xy.y()))


def _qgs_extract_rings_and_lines(g: Any) -> tuple[list[tuple[list[tuple[float, float]], bool]], bool, bool]:
    """Returns `(sequences_with_closed_flag, is_polygon_family, is_line_family)` using safe PyQGIS value copies."""
    gtype = _qgs_geom_type_name(g)
    seqs: list[tuple[list[tuple[float, float]], bool]] = []
    if gtype == "Polygon":
        for ring in (g.asPolygon() or []):
            pts = [(float(p.x()), float(p.y())) for p in ring]
            if pts:
                seqs.append((pts, True))
        return seqs, True, False
    if gtype == "MultiPolygon":
        for poly in (g.asMultiPolygon() or []):
            for ring in poly:
                pts = [(float(p.x()), float(p.y())) for p in ring]
                if pts:
                    seqs.append((pts, True))
        return seqs, True, False
    if gtype == "LineString":
        pts = [(float(p.x()), float(p.y())) for p in (g.asPolyline() or [])]
        if pts:
            seqs.append((pts, len(pts) >= 4 and pts[0] == pts[-1]))
        return seqs, False, True
    if gtype == "MultiLineString":
        for ln in (g.asMultiPolyline() or []):
            pts = [(float(p.x()), float(p.y())) for p in ln]
            if pts:
                seqs.append((pts, len(pts) >= 4 and pts[0] == pts[-1]))
        return seqs, False, True
    if gtype == "MultiPoint":
        pts = [(float(p.x()), float(p.y())) for p in (g.asMultiPoint() or [])]
        if pts:
            seqs.append((pts, False))
    return seqs, False, False


def _qgs_vertex_count(g: Any) -> int:
    if g is None or g.isEmpty():
        return 0
    if hasattr(g, "vertices"):
        return sum(1 for _ in g.vertices())
    seqs, _, _ = _qgs_extract_rings_and_lines(g)
    return sum(len(s) for s, _ in seqs)


try:
    import geoqc as _external_geoqc  # type: ignore

    HAS_EXTERNAL_GEOQC = True
    EXTERNAL_GEOQC_VERSION = getattr(_external_geoqc, "__version__", "0.2.0")
except Exception:
    _external_geoqc = None  # type: ignore
    HAS_EXTERNAL_GEOQC = False
    EXTERNAL_GEOQC_VERSION = ""


# ---------------------------------------------------------------------------
# Authentic GeoQC v0.2.0 Scoring Policy & 5 Built-in Indonesian Presets
# ---------------------------------------------------------------------------

GEOQC_CATEGORY_WEIGHTS: dict[str, float] = {
    "geometry": 0.35,
    "topology": 0.35,
    "network": 0.20,
    "attribute": 0.05,
    "metadata": 0.05,
}

GEOQC_SEVERITY_PENALTIES: dict[str, float] = {
    "info": 1.0,
    "warning": 5.0,
    "error": 10.0,
    "critical": 25.0,
}

GEOQC_CATEGORY_CAP = 80.0
GEOQC_REPEATED_FEATURE_CAP = 30.0

GEOQC_INDONESIAN_PRESETS: dict[str, dict[str, Any]] = {
    "batas-administrasi": {
        "name": "batas-administrasi",
        "label": "Administrative Boundaries (Province/Regency/City/District/Village)",
        "expected_geometry_types": ("Polygon", "MultiPolygon"),
        "require_projected": True,
        "minimum_score": 80.0,
        "fail_on": "error",
        "check_overlap": True,
        "overlap_tolerance": 0.01,
        "check_gap": True,
        "gap_tolerance": 0.01,
        "check_spikes": True,
        "spike_min_angle_deg": 1.0,
        "spike_severity": "warning",
        "minimum_area_m2": 100.0,
        "minimum_area_severity": "warning",
        "minimum_vertex_distance_m": 0.0,
        "check_spatial_duplicates": True,
    },
    "bidang-tanah": {
        "name": "bidang-tanah",
        "label": "Land Parcels (No Gap Check for Unregistered Land)",
        "expected_geometry_types": ("Polygon", "MultiPolygon"),
        "require_projected": True,
        "minimum_score": 90.0,
        "fail_on": "error",
        "check_overlap": True,
        "overlap_tolerance": 0.001,
        "check_gap": False,
        "gap_tolerance": 0.0,
        "check_spikes": True,
        "spike_min_angle_deg": 2.0,
        "spike_severity": "warning",
        "minimum_area_m2": 1.0,
        "minimum_area_severity": "warning",
        "minimum_vertex_distance_m": 0.01,
        "minimum_vertex_distance_severity": "warning",
        "check_spatial_duplicates": True,
    },
    "kawasan-hutan": {
        "name": "kawasan-hutan",
        "label": "Forest Areas (Forest Functions Must Not Overlap)",
        "expected_geometry_types": ("Polygon", "MultiPolygon"),
        "require_projected": True,
        "minimum_score": 80.0,
        "fail_on": "error",
        "check_overlap": True,
        "overlap_tolerance": 0.1,
        "check_gap": False,
        "gap_tolerance": 0.0,
        "check_spikes": True,
        "spike_min_angle_deg": 1.0,
        "spike_severity": "warning",
        "minimum_area_m2": 1000.0,
        "minimum_area_severity": "warning",
        "minimum_vertex_distance_m": 0.0,
        "check_spatial_duplicates": True,
    },
    "jalan": {
        "name": "jalan",
        "label": "Road Network (Singlepart, Dangles, Overshoot/Undershoot, Short Segments)",
        "expected_geometry_types": ("LineString", "MultiLineString"),
        "require_projected": True,
        "minimum_score": 80.0,
        "fail_on": "error",
        "singlepart_only": True,
        "singlepart_severity": "warning",
        "dangle_tolerance_m": 0.5,
        "dangle_severity": "warning",
        "overshoot_undershoot_tolerance_m": 2.0,
        "overshoot_undershoot_severity": "error",
        "minimum_segment_length_m": 0.1,
        "minimum_segment_severity": "warning",
        "check_unnoded_intersections": True,
        "check_spatial_duplicates": True,
    },
    "konsesi-kawasan-hutan": {
        "name": "konsesi-kawasan-hutan",
        "label": "Concessions vs Forest Areas (Cross-Layer Must Not Intersect & Touch Review)",
        "expected_geometry_types": ("Polygon", "MultiPolygon"),
        "require_projected": True,
        "requires_reference_layer": True,
        "minimum_score": 80.0,
        "fail_on": "error",
        "check_overlap": True,
        "overlap_tolerance": 0.1,
        "check_must_not_intersect_ref": True,
        "check_spikes": True,
        "spike_min_angle_deg": 1.0,
        "spike_severity": "warning",
        "minimum_area_m2": 0.0,
        "minimum_vertex_distance_m": 0.0,
        "check_spatial_duplicates": True,
    },
}

_LEGACY_INDONESIAN_DATUM_MARKERS = (
    "dgn95",
    "datum geodesi nasional 1995",
    "id74",
    "indonesian 1974",
    "batavia",
    "bessel",
    "kalianpur",
    "timbalai",
)

_RING_ERROR_MARKERS = (
    "ring self-intersection",
    "too few points in geometry component",
    "hole lies outside shell",
    "holes are nested",
    "nested shells",
    "disconnected interior",
)


def normalize_preset_name(raw_preset: str) -> str:
    p = str(raw_preset or "auto").strip().lower().replace("_", "-")
    aliases = {
        "": "auto",
        "default": "auto",
        "admin": "batas-administrasi",
        "admin-boundary": "batas-administrasi",
        "batas": "batas-administrasi",
        "parcel": "bidang-tanah",
        "persil": "bidang-tanah",
        "forest": "kawasan-hutan",
        "hutan": "kawasan-hutan",
        "road": "jalan",
        "roads": "jalan",
        "jaringan-jalan": "jalan",
        "konsesi": "konsesi-kawasan-hutan",
        "concession": "konsesi-kawasan-hutan",
    }
    return aliases.get(p, p)


def score_geoqc_issues(issues: list[dict[str, Any]], feature_count: int) -> dict[str, Any]:
    """
    Implements GeoQC v0.2.0's exact size-normalized scoring policy (`scoring_service.py`):
    - Category weights: geometry 0.35, topology 0.35, network 0.20, attribute 0.05, metadata 0.05
    - Severity penalties: info 1, warning 5, error 10, critical 25
    - Bounded by repeated-feature cap (30.0) and category cap (80.0)
    - Capped at 99.9 whenever any error/critical issue exists.
    """
    denom = max(1, int(feature_count))
    cat_scores: dict[str, dict[str, Any]] = {}
    deductions: list[dict[str, Any]] = []

    for cat, weight in GEOQC_CATEGORY_WEIGHTS.items():
        cat_items = [it for it in issues if str(it.get("category") or "geometry") == cat]
        pts = 0.0
        entity_pts: dict[tuple[Any, Any], float] = {}
        for it in cat_items:
            sev = str(it.get("severity") or "warning").lower()
            base_pen = GEOQC_SEVERITY_PENALTIES.get(sev, 5.0)
            f_idx = it.get("feature_id")
            r_idx = it.get("related_feature_id")
            involved = {x for x in (f_idx, r_idx) if x is not None}
            affected_prop = (len(involved) / float(denom)) if involved else 1.0
            raw = base_pen * min(1.0, affected_prop)
            ent_key = (f_idx, r_idx)
            ent_rem = max(0.0, GEOQC_REPEATED_FEATURE_CAP - entity_pts.get(ent_key, 0.0))
            cat_rem = max(0.0, GEOQC_CATEGORY_CAP - pts)
            ded = min(raw, ent_rem, cat_rem)
            entity_pts[ent_key] = entity_pts.get(ent_key, 0.0) + ded
            pts += ded
            if ded > 0:
                deductions.append({
                    "code": it.get("code"),
                    "category": cat,
                    "severity": sev,
                    "points": round(ded, 4),
                })
        cat_scores[cat] = {
            "score": round(max(0.0, 100.0 - pts), 2),
            "weight": weight,
            "issues": len(cat_items),
        }

    w_tot = sum(GEOQC_CATEGORY_WEIGHTS.values())
    overall = round(
        sum(cat_scores[c]["score"] * w for c, w in GEOQC_CATEGORY_WEIGHTS.items()) / w_tot,
        1,
    )
    if overall >= 100.0 and any(str(it.get("severity") or "").lower() in ("error", "critical") for it in issues):
        overall = 99.9
    return {
        "overall_score": overall,
        "category_scores": cat_scores,
        "deductions_count": len(deductions),
    }


def _make_issue(
    *,
    code: str,
    title: str,
    message: str,
    severity: str,
    category: str,
    recommendation: str,
    repair_risk: str,
    pin_wkt: str,
    layer_name: str = "",
    feature_id: Any = None,
    related_feature_id: Any = None,
    metric_value: float | None = None,
) -> dict[str, Any]:
    ident = f"{code}|{layer_name}|{feature_id}|{related_feature_id}|{pin_wkt[:80]}"
    fp = hashlib.sha256(ident.encode("utf-8")).hexdigest()[:16]
    rec: dict[str, Any] = {
        "fingerprint": fp,
        "code": code,
        "title": title,
        "message": message,
        "severity": severity,
        "category": category,
        "recommendation": recommendation,
        "repair_risk": repair_risk,
        "pin_wkt": pin_wkt,
        "layer": layer_name,
        "feature_id": feature_id,
        "related_feature_id": related_feature_id,
    }
    if metric_value is not None:
        rec["metric_value"] = round(float(metric_value), 6)
    return rec


# ---------------------------------------------------------------------------
# Pure-Python + Shapely 2.x Geometry Extraction & Topological Predicates
# ---------------------------------------------------------------------------

_NUM_PAIR_RE = re.compile(r"([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)\s+([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)")


def _parse_wkt_rings_fallback(wkt: str) -> tuple[str, list[list[tuple[float, float]]]]:
    """Lightweight WKT coordinate ring/line extractor for headless Python fallback without Shapely."""
    s = str(wkt or "").strip()
    if not s or "EMPTY" in s.upper():
        g_head = s.split()[0].upper() if s else "EMPTY"
        return g_head, []
    m_type = re.match(r"^\s*([A-Za-z]+)", s)
    gtype = m_type.group(1).upper() if m_type else "UNKNOWN"
    type_map = {
        "POINT": "Point",
        "MULTIPOINT": "MultiPoint",
        "LINESTRING": "LineString",
        "MULTILINESTRING": "MultiLineString",
        "POLYGON": "Polygon",
        "MULTIPOLYGON": "MultiPolygon",
    }
    norm_type = type_map.get(gtype, gtype.title())
    parts_raw = re.findall(r"\(([^()]+)\)", s)
    seqs: list[list[tuple[float, float]]] = []
    for pr in parts_raw:
        pts = [(float(a), float(b)) for a, b in _NUM_PAIR_RE.findall(pr)]
        if pts:
            seqs.append(pts)
    return norm_type, seqs


def _ring_signed_area(coords: list[tuple[float, float]]) -> float:
    if len(coords) < 3:
        return 0.0
    acc = 0.0
    for i in range(len(coords) - 1):
        x1, y1 = coords[i]
        x2, y2 = coords[i + 1]
        acc += (x1 * y2) - (x2 * y1)
    if coords[0] != coords[-1]:
        x1, y1 = coords[-1]
        x2, y2 = coords[0]
        acc += (x1 * y2) - (x2 * y1)
    return 0.5 * acc


def _line_length(coords: list[tuple[float, float]]) -> float:
    if len(coords) < 2:
        return 0.0
    return sum(math.hypot(coords[i + 1][0] - coords[i][0], coords[i + 1][1] - coords[i][1]) for i in range(len(coords) - 1))


def _segments_properly_intersect(
    a1: tuple[float, float],
    a2: tuple[float, float],
    b1: tuple[float, float],
    b2: tuple[float, float],
) -> tuple[float, float] | None:
    def _ccw(p1: tuple[float, float], p2: tuple[float, float], p3: tuple[float, float]) -> float:
        return (p2[0] - p1[0]) * (p3[1] - p1[1]) - (p2[1] - p1[1]) * (p3[0] - p1[0])

    if a1 in (b1, b2) or a2 in (b1, b2):
        return None
    d1 = _ccw(a1, a2, b1)
    d2 = _ccw(a1, a2, b2)
    d3 = _ccw(b1, b2, a1)
    d4 = _ccw(b1, b2, a2)
    if ((d1 > 1e-11 and d2 < -1e-11) or (d1 < -1e-11 and d2 > 1e-11)) and (
        (d3 > 1e-11 and d4 < -1e-11) or (d3 < -1e-11 and d4 > 1e-11)
    ):
        return ((a1[0] + a2[0] + b1[0] + b2[0]) * 0.25, (a1[1] + a2[1] + b1[1] + b2[1]) * 0.25)
    return None


def _interior_angle_deg(p_prev: tuple[float, float], p_cur: tuple[float, float], p_next: tuple[float, float]) -> float | None:
    vx1, vy1 = p_prev[0] - p_cur[0], p_prev[1] - p_cur[1]
    vx2, vy2 = p_next[0] - p_cur[0], p_next[1] - p_cur[1]
    n1 = math.hypot(vx1, vy1)
    n2 = math.hypot(vx2, vy2)
    if n1 <= 1e-12 or n2 <= 1e-12:
        return None
    cos_v = max(-1.0, min(1.0, (vx1 * vx2 + vy1 * vy2) / (n1 * n2)))
    return math.degrees(math.acos(cos_v))


def _find_spikes_in_ring(
    coords: list[tuple[float, float]],
    min_angle_deg: float,
    closed: bool = True,
) -> list[tuple[float, tuple[float, float]]]:
    pts = list(coords)
    if closed and len(pts) >= 2 and pts[0] == pts[-1]:
        pts = pts[:-1]
    n = len(pts)
    if (closed and n < 3) or (not closed and n < 3):
        return []
    found: list[tuple[float, tuple[float, float]]] = []
    rng = range(n) if closed else range(1, n - 1)
    for idx in rng:
        p_prev = pts[(idx - 1) % n]
        p_cur = pts[idx]
        p_next = pts[(idx + 1) % n]
        ang = _interior_angle_deg(p_prev, p_cur, p_next)
        if ang is not None and 0.0 < ang < min_angle_deg:
            found.append((ang, p_cur))
    return found


def _find_duplicate_or_close_vertices(
    coords: list[tuple[float, float]],
    *,
    min_distance: float = 0.0,
    anywhere: bool = False,
) -> tuple[list[tuple[float, float]], list[tuple[float, tuple[float, float]]]]:
    """
    Repeated vertices, and vertices less than `min_distance` apart. Only direct repeats count, because a line may
    return to a point it has passed before. In a multipoint (`anywhere`) every repeat counts.
    """
    if anywhere:
        seen: set[tuple[float, float]] = set()
        return [pt for pt in coords if pt in seen or seen.add(pt)], []
    exact_dups: list[tuple[float, float]] = []
    near_dups: list[tuple[float, tuple[float, float]]] = []
    for pt, nxt in zip(coords, coords[1:]):
        d = math.hypot(nxt[0] - pt[0], nxt[1] - pt[1])
        if d == 0.0:
            exact_dups.append(pt)
        elif d < min_distance:
            near_dups.append((d, nxt))
    return exact_dups, near_dups


def _pt_wkt(pt: tuple[float, float] | None) -> str:
    """Pin position as WKT in the CRS of the layer; empty when a finding has no position."""
    return f"POINT ({pt[0]:.12g} {pt[1]:.12g})" if pt is not None else ""


def _enough(step: int, issues: list[Any]) -> bool:
    """True when a check must stop: the user cancelled, or the list of problems is long enough."""
    return len(issues) >= _MAX_ISSUES or (not step % 128 and is_run_cancelled())


# ---------------------------------------------------------------------------
# Core Dataset / WKT GeoQC Audit Engine
# ---------------------------------------------------------------------------

def _valid_polygons(shapes: Iterable[tuple[Any, Any]], partial: list[str]) -> list[tuple[Any, Any]]:
    """(feature ID, polygon) pairs that can be compared. Invalid ones are made valid for the comparison only."""
    usable, broken = [], 0
    for fid, shape in shapes:
        if not shape.isGeosValid():
            shape = polygons_in(shape.makeValid())
        if shape.isNull() or shape.isEmpty():
            broken += 1
        else:
            usable.append((fid, shape))
    if broken:
        partial.append(f"{broken} invalid polygons could not be compared with their neighbours.")
    return usable


def _check_overlaps(
    polygons: list[tuple[Any, Any]],
    cfg: dict[str, Any],
    metres: MetreScale,
    layer_name: str,
    issues: list[dict[str, Any]],
    partial: list[str],
) -> None:
    min_area = max(_MIN_OVERLAP_M2, float(cfg.get("overlap_tolerance") or 0.01) ** 2)
    failed = 0
    for step, (i, j) in enumerate(neighbour_pairs([shape for _, shape in polygons])):
        if _enough(step, issues):
            break
        (fid, shape), (other_fid, other) = polygons[i], polygons[j]
        if not shape.intersects(other):
            continue
        shared = shape.intersection(other)
        if shared.isNull():
            failed += 1
            continue
        area = solid_area(shared, metres.of(shared))
        if area > min_area:
            issues.append(_make_issue(
                code="TOP-NO_OVERLAP",
                title="Polygon overlap",
                message=f"Feature ID {fid} and ID {other_fid} overlap by {area:.3f} m².",
                severity="error",
                category="topology",
                recommendation="Review the disputed boundary or clean the coverage with geoqc_repair_safely (mode='coverage').",
                repair_risk="review",
                pin_wkt=_pt_wkt(_qgs_rep_xy(shared)),
                layer_name=layer_name,
                feature_id=fid,
                related_feature_id=other_fid,
                metric_value=area,
            ))
    if failed:
        partial.append(f"The overlap check failed for {failed} pairs of polygons.")


def _check_gaps(
    polygons: list[tuple[Any, Any]],
    cfg: dict[str, Any],
    metres: MetreScale,
    layer_name: str,
    issues: list[dict[str, Any]],
    partial: list[str],
) -> None:
    from qgis.core import QgsGeometry

    if len(polygons) < 2 or _enough(0, issues):
        return
    vertices = sum(shape.constGet().nCoordinates() for _, shape in polygons)
    if vertices > _MAX_GAP_VERTICES:
        partial.append(f"Gaps were not checked: that is only done up to {_MAX_GAP_VERTICES:,} vertices, and the polygons have {vertices:,}.")
        return
    merged = QgsGeometry.unaryUnion([shape for _, shape in polygons])
    if merged.isNull():
        partial.append(f"The gap check failed: {merged.lastError() or 'the polygons could not be merged'}.")
        return
    min_area = max(_MIN_OVERLAP_M2, float(cfg.get("gap_tolerance") or 0.01) ** 2)
    for step, hole in enumerate(holes_in(merged)):
        if _enough(step, issues):
            return
        area = solid_area(hole, metres.of(hole))
        if area > min_area:
            issues.append(_make_issue(
                code="TOP-ENCLOSED_GAP",
                title="Enclosed gap between polygons",
                message=f"There is an enclosed gap of {area:.3f} m² between polygon boundaries.",
                severity="error",
                category="topology",
                recommendation=(
                    "A large gap may be an area that was not loaded (outside the selected area or filtered out); "
                    "check this before closing it. Do not fill it automatically; fix the neighbouring boundaries by hand."
                    if area > 10000.0 else
                    "Close the boundary gap with Snapping or geoqc_repair_safely (mode='coverage')."
                ),
                repair_risk="review",
                pin_wkt=_pt_wkt(_qgs_rep_xy(hole)),
                layer_name=layer_name,
                metric_value=area,
            ))


def _check_reference(
    polygons: list[tuple[Any, Any]],
    records: list[dict[str, Any]],
    ref_name: str,
    converted: bool,
    cfg: dict[str, Any],
    metres: MetreScale,
    layer_name: str,
    issues: list[dict[str, Any]],
    partial: list[str],
) -> None:
    """Polygons that enter or touch a layer they must stay clear of."""
    from qgis.core import QgsGeometry, QgsSpatialIndex

    min_area = max(_MIN_OVERLAP_M2, float(cfg.get("overlap_tolerance") or 0.01) ** 2)
    min_width = 0.001 if converted else NOISE_WIDTH  # a shared boundary differs slightly after a CRS conversion
    references, index, failed = [], QgsSpatialIndex(), 0
    for n, rec in enumerate(records):
        shape = rec.get("qgeom")
        if shape is None:
            shape = QgsGeometry.fromWkt(str(rec.get("wkt") or ""))
        if shape.isNull() or shape.isEmpty():
            continue
        if not shape.isGeosValid():
            shape = shape.makeValid()
        if shape.isNull():
            failed += 1
            continue
        index.addFeature(len(references), shape.boundingBox())
        references.append((rec.get("id", n + 1), shape))
    step = 0
    for fid, shape in polygons:
        for slot in sorted(index.intersects(shape.boundingBox())):
            step += 1
            if _enough(step, issues):
                return
            ref_fid, ref_shape = references[slot]
            if not shape.intersects(ref_shape):
                continue
            shared = shape.intersection(ref_shape)
            if shared.isNull():
                failed += 1
                continue
            scale = metres.of(shared)
            area = solid_area(shared, scale, min_width)
            conflict = area > min_area
            length = 0.0 if conflict else metres.copy(shared, scale).length()
            issues.append(_make_issue(
                code="TOP-MUST_NOT_INTERSECT",
                title=f"Spatial conflict with {ref_name}",
                message=(
                    f"Feature '{layer_name}' ID {fid} enters/overlaps '{ref_name}' ID {ref_fid} by {area:.3f} m²." if conflict else
                    f"Feature '{layer_name}' ID {fid} touches (shared boundary {length:.2f} m) '{ref_name}' ID {ref_fid} — the boundary needs verification."
                ),
                severity="error" if conflict else "warning",
                category="topology",
                recommendation=f"Revise the boundary of '{layer_name}' or cut out an enclave so it is clear of '{ref_name}'.",
                repair_risk="dangerous",
                pin_wkt=_pt_wkt(_qgs_rep_xy(shared)),
                layer_name=layer_name,
                feature_id=fid,
                related_feature_id=ref_fid,
                metric_value=area if conflict else length,
            ))
    if failed:
        partial.append(f"The comparison with '{ref_name}' failed for {failed} features.")


def _check_network(
    items: list[dict[str, Any]],
    cfg: dict[str, Any],
    metres: MetreScale,
    layer_name: str,
    issues: list[dict[str, Any]],
    partial: list[str],
) -> None:
    """Road ends that stop just short of another road, dead ends, and crossings without a node."""
    from qgis.core import QgsGeometry, QgsSpatialIndex

    dangle = float(cfg.get("dangle_tolerance_m") or 0.0)
    short_of = float(cfg.get("overshoot_undershoot_tolerance_m") or 0.0)
    joined = max(0.01, min(dangle, 0.05))
    lines, index = [], QgsSpatialIndex()  # (feature ID, line, both ends)
    for it in items:
        if "Line" not in it["gtype"]:
            continue
        for pl in it["qgeom"].asMultiPolyline() if it["qgeom"].isMultipart() else [it["qgeom"].asPolyline()]:
            if len(pl) >= 2:
                line = QgsGeometry.fromPolylineXY(pl)
                index.addFeature(len(lines), line.boundingBox())
                lines.append((it["fid"], line, ((pl[0].x(), pl[0].y()), (pl[-1].x(), pl[-1].y()))))

    for own, (fid, _, (first, last)) in enumerate(lines):
        if _enough(own, issues):
            return
        for xy in (first, last) if first != last else ():  # a closed line, such as a roundabout, has no loose ends
            near = [(metres.nearest(lines[o][1], xy)[0], o)
                    for o in index.intersects(metres.box(xy, max(dangle, short_of, joined))) if o != own]
            distance, other = min(near, default=(math.inf, -1))
            if distance <= joined:
                continue
            if distance <= short_of:
                issues.append(_make_issue(
                    code="ROAD-UNDERSHOOT_OVERSHOOT",
                    title="Road end not properly connected (undershoot/overshoot)",
                    message=f"The end of segment ID {fid} is {distance:.3f} m from segment ID {lines[other][0]} (<= {short_of} m), which breaks routing connectivity.",
                    severity=str(cfg.get("overshoot_undershoot_severity") or "error"),
                    category="network",
                    recommendation="Snap and node the road network with geoqc_repair_safely (mode='roads').",
                    repair_risk="safe",
                    pin_wkt=_pt_wkt(xy),
                    layer_name=layer_name,
                    feature_id=fid,
                    related_feature_id=lines[other][0],
                    metric_value=distance,
                ))
            elif dangle > 0.0:
                issues.append(_make_issue(
                    code="ROAD-DEAD_END",
                    title="Dead-end/dangling road end (dangle)",
                    message=f"The end of road segment ID {fid} is not connected to another segment at ({xy[0]:.10g}, {xy[1]:.10g}).",
                    severity=str(cfg.get("dangle_severity") or "warning"),
                    category="network",
                    recommendation="Check whether this is a real dead end (cul-de-sac) or a digitizing break.",
                    repair_risk="review",
                    pin_wkt=_pt_wkt(xy),
                    layer_name=layer_name,
                    feature_id=fid,
                ))

    if not cfg.get("check_unnoded_intersections"):
        return
    failed = 0
    for step, (i, j) in enumerate(neighbour_pairs([line for _, line, _ in lines])):
        if _enough(step, issues):
            return
        (fid, line, ends), (other_fid, other_line, other_ends) = lines[i], lines[j]
        if not line.intersects(other_line):
            continue
        shared = line.intersection(other_line)
        failed += shared.isNull()
        crossings = [xy for xy in ((p.x(), p.y()) for p in shared.constParts() if p.dimension() == 0)
                     if all(metres.distance(xy, end) > _AT_ROAD_END for end in (*ends, *other_ends))]
        if crossings:
            places = f" ({len(crossings)} places)" if len(crossings) > 1 else ""
            issues.append(_make_issue(
                code="ROAD-UNNODED_INTERSECTION",
                title="Road crossing without a node (unnoded crossing)",
                message=f"Segments ID {fid} and ID {other_fid} cross without a connecting node{places}.",
                severity="warning",
                category="network",
                recommendation="Node the crossing with geoqc_repair_safely (mode='roads') unless it is a flyover/underpass.",
                repair_risk="review",
                pin_wkt=_pt_wkt(crossings[0]),
                layer_name=layer_name,
                feature_id=fid,
                related_feature_id=other_fid,
            ))
    if failed:
        partial.append(f"The crossing check failed for {failed} pairs of roads.")


def audit_wkt_records(
    records: list[dict[str, Any]],
    *,
    layer_name: str = "layer",
    crs_authid: str = "",
    is_geographic_degrees: bool = False,
    crs_wkt_or_desc: str = "",
    wgs84_bounds: tuple[float, float, float, float] | None = None,
    preset: str = "auto",
    reference_records: list[dict[str, Any]] | None = None,
    reference_layer_name: str = "",
    reference_converted: bool = False,
    metres: MetreScale | None = None,
    features_total: int | None = None,
    partial_reasons: list[str] | None = None,
) -> dict[str, Any]:
    """
    Runs GeoQC v0.2.0 geometry, CRS/datum, topology, and road-network checks using
    QGIS's native C++ `QgsGeometry` GEOS + `QgsSpatialIndex` engine (zero external `shapely`
    dual-libgeos ABI risk and zero WKT-string precision drift), with a pure-Python WKT
    fallback for headless testing.

    All geometries must be in the CRS of the layer; `metres` converts its units. `partial_reasons` says what the
    caller could not read. Whatever is not checked is added there, and then the verdict is never PASS.
    """
    use_qgs = _has_native_qgs_geos()
    engine_lbl = (
        f"geoqc-{EXTERNAL_GEOQC_VERSION}+qgis-geos"
        if (HAS_EXTERNAL_GEOQC and use_qgs)
        else ("qgis-native-geos" if use_qgs else "pure-wkt")
    )
    preset_key = normalize_preset_name(preset)
    p_cfg = dict(GEOQC_INDONESIAN_PRESETS.get(preset_key, {}))
    issues: list[dict[str, Any]] = []
    partial = list(partial_reasons or [])
    metres = metres or MetreScale(degrees=is_geographic_degrees)
    n_features = len(records)

    crs_clean = str(crs_authid or "").strip()
    if not crs_clean or crs_clean.upper() == "UNKNOWN":
        issues.append(_make_issue(
            code="CRS-MISSING",
            title="CRS is not defined",
            message=(
                f"Layer '{layer_name}' has no valid CRS definition. Its coordinates were read as "
                f"{'degrees' if metres.degrees else 'metres'} for the checks that need metres."
            ),
            severity="error",
            category="metadata",
            recommendation="Assign the correct CRS (e.g. the local UTM zone, or SRGI 2013 for Indonesian data) before spatial analysis.",
            repair_risk="review",
            pin_wkt="",
            layer_name=layer_name,
        ))
    elif is_geographic_degrees and p_cfg.get("require_projected", False):
        rec_utm = recommend_projected_crs(*wgs84_bounds)["recommended_epsg"] if wgs84_bounds else "the local UTM zone"
        issues.append(_make_issue(
            code="CRS-GEOGRAPHIC_METRIC_GUARD",
            title="Geographic CRS (degrees) with a metric preset",
            message=(
                f"Layer '{layer_name}' uses a CRS in degrees ({crs_clean}), but preset '{preset_key}' "
                "uses metric thresholds (metres/m²). Distances and areas were converted to metres for the checks."
            ),
            severity="warning",
            category="metadata",
            recommendation=f"Reproject layer '{layer_name}' to {rec_utm} or another suitable projected CRS (e.g. TM-3 in Indonesia) before production use.",
            repair_risk="safe",
            pin_wkt="",
            layer_name=layer_name,
        ))

    if wgs84_bounds is not None:
        swap_warn = detect_swapped_lat_lon(*wgs84_bounds)
        if swap_warn:
            issues.append(_make_issue(
                code="CRS-AXIS_ORDER_SUSPECT",
                title="Coordinate axes appear to be swapped (lat/lon)",
                message=swap_warn,
                severity="error",
                category="metadata",
                recommendation="Check the X/Y column order or the axis order definition in the source data.",
                repair_risk="review",
                pin_wkt="",
                layer_name=layer_name,
            ))

    desc_low = f"{crs_clean} {crs_wkt_or_desc}".lower()
    if any(m in desc_low for m in _LEGACY_INDONESIAN_DATUM_MARKERS):
        issues.append(_make_issue(
            code="CRS-DATUM_SHIFT_CHECK",
            title="Legacy Indonesian datum detected (check the datum shift to SRGI 2013)",
            message=(
                f"CRS definition '{crs_clean}' refers to a legacy datum ({crs_wkt_or_desc[:60] or crs_clean}). "
                "Make sure the PROJ grid transformation to SRGI 2013 (BIG) does not use a ballpark offset."
            ),
            severity="warning",
            category="metadata",
            recommendation="Verify the datum transformation to SRGI 2013 (geographic EPSG:9470, UTM north EPSG:9476–9482, UTM south EPSG:9487–9494) and avoid manual offset shifts.",
            repair_risk="review",
            pin_wkt="",
            layer_name=layer_name,
        ))

    if use_qgs:
        from qgis.core import QgsGeometry

    parsed_items: list[dict[str, Any]] = []
    geom_families: set[str] = set()

    for idx, rec in enumerate(records):
        if (idx & 255) == 0 and is_run_cancelled():
            break
        fid = rec.get("id", idx + 1)
        if use_qgs:
            qg = rec.get("qgeom")
            if qg is None:
                wkt = str(rec.get("wkt") or "").strip()
                qg = QgsGeometry.fromWkt(wkt) if wkt else QgsGeometry()
            gtype = _qgs_geom_type_name(qg)
            parsed_items.append({"idx": idx, "fid": fid, "qgeom": qg, "gtype": gtype})
        else:
            wkt = str(rec.get("wkt") or "").strip()
            gtype, seqs = _parse_wkt_rings_fallback(wkt)
            if not seqs:
                gtype = "Empty"
            parsed_items.append({"idx": idx, "fid": fid, "wkt": wkt, "seqs": seqs, "gtype": gtype})

        if "Polygon" in gtype:
            geom_families.add("Polygon")
        elif "Line" in gtype:
            geom_families.add("Line")
        elif "Point" in gtype:
            geom_families.add("Point")

    if not p_cfg:
        is_poly = "Polygon" in geom_families
        is_line = "Line" in geom_families and not is_poly
        p_cfg = {
            "name": "auto",
            "minimum_score": 80.0,
            "fail_on": "error",
            "check_overlap": is_poly,
            "overlap_tolerance": 0.05,
            "check_gap": False,
            "check_spikes": is_poly,
            "spike_min_angle_deg": 1.5,
            "spike_severity": "warning",
            "minimum_area_m2": 1.0 if is_poly else 0.0,
            "minimum_area_severity": "warning",
            "minimum_vertex_distance_m": 0.0,
            "check_spatial_duplicates": True,
            "singlepart_only": False,
            "dangle_tolerance_m": 0.5 if is_line else 0.0,
            "dangle_severity": "warning",
            "overshoot_undershoot_tolerance_m": 2.0 if is_line else 0.0,
            "overshoot_undershoot_severity": "warning",
            "minimum_segment_length_m": 0.1 if is_line else 0.0,
            "minimum_segment_severity": "warning",
            "check_unnoded_intersections": is_line,
        }

    allowed_gtypes = tuple(p_cfg.get("expected_geometry_types") or ())
    min_vtx_dist = float(p_cfg.get("minimum_vertex_distance_m") or 0.0)
    spike_ang = float(p_cfg.get("spike_min_angle_deg") or 0.0) if p_cfg.get("check_spikes") else 0.0
    min_area = float(p_cfg.get("minimum_area_m2") or 0.0)
    min_seg_len = float(p_cfg.get("minimum_segment_length_m") or 0.0)

    norm_seen: dict[Any, Any] = {}

    for item in parsed_items:
        if _enough(item["idx"], issues):
            break
        fid = item["fid"]
        gtype = item["gtype"]

        if gtype in ("Empty", "InvalidWKT"):
            issues.append(_make_issue(
                code="GEO-EMPTY_GEOMETRY",
                title="Empty or null geometry",
                message=f"Feature ID {fid} has an empty/null geometry.",
                severity="error",
                category="geometry",
                recommendation="Delete the empty feature or digitize its geometry.",
                repair_risk="review",
                pin_wkt="",
                layer_name=layer_name,
                feature_id=fid,
            ))
            continue

        if allowed_gtypes and gtype not in allowed_gtypes:
            issues.append(_make_issue(
                code="TOP-DISALLOWED_GEOMETRY_TYPE",
                title="Geometry type does not match the preset",
                message=f"Feature ID {fid} is {gtype}, but preset '{preset_key}' expects {list(allowed_gtypes)}.",
                severity="error",
                category="topology",
                recommendation="Filter or convert the geometry types so they are consistent.",
                repair_risk="review",
                pin_wkt=_pt_wkt(_qgs_rep_xy(item["qgeom"])) if use_qgs else "",
                layer_name=layer_name,
                feature_id=fid,
            ))

        # every line from a Shapefile has a multipart type, also when it has only one part
        parts = item["qgeom"].constGet().partCount() if use_qgs else len(item.get("seqs") or [])
        if p_cfg.get("singlepart_only") and gtype.startswith("Multi") and parts > 1:
            pin = _pt_wkt(_qgs_rep_xy(item["qgeom"]) if use_qgs else item["seqs"][0][0])
            issues.append(_make_issue(
                code="TOP-MULTIPART_GEOMETRY",
                title="Multipart geometry in a singlepart network",
                message=f"Feature ID {fid} is {gtype}; a road network should be singlepart, one feature per segment.",
                severity=str(p_cfg.get("singlepart_severity") or "warning"),
                category="network" if "Line" in gtype else "topology",
                recommendation="Run Multipart to Singleparts so the road topology connects cleanly.",
                repair_risk="safe",
                pin_wkt=pin,
                layer_name=layer_name,
                feature_id=fid,
            ))

        if use_qgs:
            qg = item["qgeom"]
            scale = metres.of(qg)
            flat = metres.copy(qg, scale)  # the same shape, measured in metres
            default_pin = _pt_wkt(_qgs_rep_xy(qg))
            rings_to_scan, is_poly_f, is_line_f = _qgs_extract_rings_and_lines(flat)

            if p_cfg.get("check_spatial_duplicates", True):
                bb = qg.boundingBox()
                same_box = norm_seen.setdefault((gtype, bb.xMinimum(), bb.yMinimum(), bb.xMaximum(), bb.yMaximum()), [])
                prev_fid = next((f for f, other in same_box if other.asWkb() == qg.asWkb()), None)
                if prev_fid is not None:
                    issues.append(_make_issue(
                        code="TOP-SPATIAL_DUPLICATE",
                        title="Identical duplicate geometry",
                        message=f"Feature ID {fid} has the same geometry as feature ID {prev_fid}.",
                        severity="warning",
                        category="topology",
                        recommendation="Review the attributes of both features and delete the duplicate.",
                        repair_risk="review",
                        pin_wkt=default_pin,
                        layer_name=layer_name,
                        feature_id=fid,
                        related_feature_id=prev_fid,
                    ))
                else:
                    same_box.append((fid, qg))

            if not qg.isGeosValid():
                errs = list(qg.validateGeometry() or []) if hasattr(qg, "validateGeometry") else []
                reason = str(errs[0].what()) if (errs and hasattr(errs[0], "what")) else "GEOS topological invalidity"
                err_pin = default_pin
                if errs and hasattr(errs[0], "hasWhere") and errs[0].hasWhere():
                    wp = errs[0].where()
                    err_pin = _pt_wkt((float(wp.x()), float(wp.y())))
                low_r = reason.lower()
                if any(mk in low_r for mk in _RING_ERROR_MARKERS):
                    issues.append(_make_issue(
                        code="GEO-RING_ERROR",
                        title="Polygon ring error",
                        message=f"Feature ID {fid}: {reason}.",
                        severity="error",
                        category="geometry",
                        recommendation="Repair the ring structure with geoqc_repair_safely (mode='intrinsic').",
                        repair_risk="review",
                        pin_wkt=err_pin,
                        layer_name=layer_name,
                        feature_id=fid,
                    ))
                if "self-intersection" in low_r or "intersect" in low_r or not any(mk in low_r for mk in _RING_ERROR_MARKERS):
                    issues.append(_make_issue(
                        code="GEO-SELF_INTERSECTION",
                        title="Self-intersecting geometry",
                        message=f"Feature ID {fid}: {reason}.",
                        severity="error",
                        category="geometry",
                        recommendation="Repair the self-intersection non-destructively with geoqc_repair_safely.",
                        repair_risk="review",
                        pin_wkt=err_pin,
                        layer_name=layer_name,
                        feature_id=fid,
                    ))
            elif is_line_f and hasattr(qg, "isSimple") and not qg.isSimple():
                issues.append(_make_issue(
                    code="GEO-SELF_INTERSECTION",
                    title="Self-crossing line (non-simple linework)",
                    message=f"Feature ID {fid} has a line that crosses itself.",
                    severity="error",
                    category="geometry",
                    recommendation="Split the line at the crossing (node it) with geoqc_repair_safely (mode='roads').",
                    repair_risk="review",
                    pin_wkt=default_pin,
                    layer_name=layer_name,
                    feature_id=fid,
                ))

            dup_pt_first: tuple[float, float] | None = None
            near_pt_first: tuple[float, tuple[float, float]] | None = None
            spike_first: tuple[float, tuple[float, float]] | None = None
            for coords, is_closed in rings_to_scan:
                ex_d, nr_d = _find_duplicate_or_close_vertices(coords, min_distance=min_vtx_dist, anywhere=gtype == "MultiPoint")
                if ex_d and dup_pt_first is None:
                    dup_pt_first = ex_d[0]
                if nr_d and near_pt_first is None:
                    near_pt_first = nr_d[0]
                if spike_ang > 0.0:
                    spks = _find_spikes_in_ring(coords, spike_ang, closed=is_closed)
                    if spks and spike_first is None:
                        spike_first = spks[0]

            if (dup_pt_first is not None and gtype != "MultiPoint" and qg.constGet().is3D()
                    and not QgsGeometry(qg).removeDuplicateNodes(useZValues=True)):
                dup_pt_first = None  # a vertical edge: same position, other height

            def pin_at(pt: tuple[float, float], scale: tuple[float, float] = scale) -> tuple[float, float]:
                return pt[0] / scale[0], pt[1] / scale[1]

            if dup_pt_first is not None:
                issues.append(_make_issue(
                    code="GEO-DUPLICATE_VERTEX",
                    title="Duplicate vertex",
                    message="Feature ID {} has coincident/duplicate vertices at ({:.10g}, {:.10g}).".format(fid, *pin_at(dup_pt_first)),
                    severity="warning",
                    category="geometry",
                    recommendation=(
                        "Delete the repeated points of this multipoint feature." if gtype == "MultiPoint" else
                        "Clean up safely without changing the shape with geoqc_repair_safely (mode='safe')."
                    ),
                    repair_risk="safe",
                    pin_wkt=_pt_wkt(pin_at(dup_pt_first)),
                    layer_name=layer_name,
                    feature_id=fid,
                ))
            if near_pt_first is not None:
                issues.append(_make_issue(
                    code="TOP-NEAR_DUPLICATE_VERTEX",
                    title="Vertices too close together",
                    message=f"Feature ID {fid} has vertices {near_pt_first[0]:.4f} m apart (< {min_vtx_dist} m).",
                    severity=str(p_cfg.get("minimum_vertex_distance_severity") or "warning"),
                    category="topology",
                    recommendation="Clean up the close vertices with geoqc_repair_safely.",
                    repair_risk="safe",
                    pin_wkt=_pt_wkt(pin_at(near_pt_first[1])),
                    layer_name=layer_name,
                    feature_id=fid,
                    metric_value=near_pt_first[0],
                ))
            if spike_first is not None:
                issues.append(_make_issue(
                    code="TOP-SPIKE",
                    title="Extremely sharp angle (spike vertex)",
                    message=f"Feature ID {fid} has a very sharp vertex angle ({spike_first[0]:.2f}° < {spike_ang}°).",
                    severity=str(p_cfg.get("spike_severity") or "warning"),
                    category="topology",
                    recommendation="Review the digitized spike near the reported point.",
                    repair_risk="review",
                    pin_wkt=_pt_wkt(pin_at(spike_first[1])),
                    layer_name=layer_name,
                    feature_id=fid,
                    metric_value=spike_first[0],
                ))

            if is_poly_f:
                tot_area = float(flat.area())
                tot_perim = float(flat.length())
                thinness = ((4.0 * math.pi * tot_area) / (tot_perim * tot_perim)) if tot_perim > 1e-12 else 0.0
                if min_area > 0.0 and tot_area < min_area:
                    issues.append(_make_issue(
                        code="TOP-MINIMUM_AREA",
                        title="Polygon area below the minimum threshold (tiny/sliver polygon)",
                        message=f"Feature ID {fid} has an area of {tot_area:.3f} m² (< {min_area:.2f} m²).",
                        severity=str(p_cfg.get("minimum_area_severity") or "warning"),
                        category="topology",
                        recommendation="Check whether the small polygon is a sliver left by an overlay.",
                        repair_risk="review",
                        pin_wkt=default_pin,
                        layer_name=layer_name,
                        feature_id=fid,
                        metric_value=tot_area,
                    ))
                elif tot_area > 0.0 and thinness < 0.005:
                    issues.append(_make_issue(
                        code="TOP-SLIVER",
                        title="Very thin sliver polygon",
                        message=f"Feature ID {fid} is very thin (Polsby-Popper ratio {thinness:.5f}, area {tot_area:.2f} m²).",
                        severity="warning",
                        category="topology",
                        recommendation="Check the boundary of the thin polygon; it may come from an imprecise clip/union.",
                        repair_risk="review",
                        pin_wkt=default_pin,
                        layer_name=layer_name,
                        feature_id=fid,
                        metric_value=thinness,
                    ))
            if min_seg_len > 0.0 and is_line_f:
                tot_len = float(flat.length())
                if tot_len < min_seg_len:
                    issues.append(_make_issue(
                        code="ROAD-SHORT_SEGMENT",
                        title="Very short line segment",
                        message=f"Feature ID {fid} has a length of {tot_len:.4f} m (< {min_seg_len} m).",
                        severity=str(p_cfg.get("minimum_segment_severity") or "warning"),
                        category="network",
                        recommendation="Review the micro-segment; it can disrupt road routing analysis.",
                        repair_risk="review",
                        pin_wkt=default_pin,
                        layer_name=layer_name,
                        feature_id=fid,
                        metric_value=tot_len,
                    ))
        else:
            seqs = item.get("seqs") or []
            first_pt = seqs[0][0] if (seqs and seqs[0]) else (0.0, 0.0)
            default_pin = _pt_wkt(first_pt)
            is_poly_f = "Polygon" in gtype
            norm_key = "|".join(",".join(f"{x:.3f}:{y:.3f}" for x, y in sorted(sq)) for sq in seqs)
            if p_cfg.get("check_spatial_duplicates", True):
                if norm_key in norm_seen:
                    issues.append(_make_issue(
                        code="TOP-SPATIAL_DUPLICATE",
                        title="Identical duplicate geometry",
                        message=f"Feature ID {fid} is identical to feature ID {norm_seen[norm_key]}.",
                        severity="warning",
                        category="topology",
                        recommendation="Delete one of the duplicate features.",
                        repair_risk="review",
                        pin_wkt=default_pin,
                        layer_name=layer_name,
                        feature_id=fid,
                        related_feature_id=norm_seen[norm_key],
                    ))
                else:
                    norm_seen[norm_key] = fid

            for sq in seqs:
                ex_d, nr_d = _find_duplicate_or_close_vertices(sq, min_distance=min_vtx_dist)
                if ex_d:
                    issues.append(_make_issue(
                        code="GEO-DUPLICATE_VERTEX",
                        title="Duplicate vertex",
                        message=f"Feature ID {fid} has duplicate vertices.",
                        severity="warning",
                        category="geometry",
                        recommendation="Clean up with geoqc_repair_safely (mode='safe').",
                        repair_risk="safe",
                        pin_wkt=_pt_wkt(ex_d[0]),
                        layer_name=layer_name,
                        feature_id=fid,
                    ))
                if nr_d:
                    issues.append(_make_issue(
                        code="TOP-NEAR_DUPLICATE_VERTEX",
                        title="Vertices too close together",
                        message=f"Feature ID {fid} has vertices very close together ({nr_d[0][0]:.4f} m).",
                        severity="warning",
                        category="topology",
                        recommendation="Clean up the close vertices with geoqc_repair_safely.",
                        repair_risk="safe",
                        pin_wkt=_pt_wkt(nr_d[0][1]),
                        layer_name=layer_name,
                        feature_id=fid,
                    ))
                if spike_ang > 0.0:
                    spks = _find_spikes_in_ring(sq, spike_ang, closed=is_poly_f)
                    if spks:
                        issues.append(_make_issue(
                            code="TOP-SPIKE",
                            title="Extremely sharp angle (spike vertex)",
                            message=f"Feature ID {fid} has a spike of {spks[0][0]:.2f}°.",
                            severity="warning",
                            category="topology",
                            recommendation="Check the spike vertex.",
                            repair_risk="review",
                            pin_wkt=_pt_wkt(spks[0][1]),
                            layer_name=layer_name,
                            feature_id=fid,
                        ))
                for i in range(len(sq) - 1):
                    for j in range(i + 2, len(sq) - 1):
                        hit = _segments_properly_intersect(sq[i], sq[i + 1], sq[j], sq[j + 1])
                        if hit is not None:
                            issues.append(_make_issue(
                                code="GEO-SELF_INTERSECTION",
                                title="Self-intersecting geometry",
                                message=f"Feature ID {fid} has a self-intersection.",
                                severity="error",
                                category="geometry",
                                recommendation="Repair it with geoqc_repair_safely.",
                                repair_risk="review",
                                pin_wkt=_pt_wkt(hit),
                                layer_name=layer_name,
                                feature_id=fid,
                            ))
                            break
            if is_poly_f and seqs:
                area_v = abs(_ring_signed_area(seqs[0])) - sum(abs(_ring_signed_area(h)) for h in seqs[1:])
                if min_area > 0.0 and area_v < min_area:
                    issues.append(_make_issue(
                        code="TOP-MINIMUM_AREA",
                        title="Polygon area below the minimum threshold",
                        message=f"Feature ID {fid} has an area of {area_v:.3f} m² (< {min_area:.2f} m²).",
                        severity="warning",
                        category="topology",
                        recommendation="Review the small/sliver polygon.",
                        repair_risk="review",
                        pin_wkt=default_pin,
                        layer_name=layer_name,
                        feature_id=fid,
                        metric_value=area_v,
                    ))
            if not is_poly_f and min_seg_len > 0.0 and seqs:
                ln_v = sum(_line_length(sq) for sq in seqs)
                if ln_v < min_seg_len:
                    issues.append(_make_issue(
                        code="ROAD-SHORT_SEGMENT",
                        title="Very short line segment",
                        message=f"Feature ID {fid} has a length of {ln_v:.4f} m (< {min_seg_len} m).",
                        severity="warning",
                        category="network",
                        recommendation="Review the short segment.",
                        repair_risk="review",
                        pin_wkt=default_pin,
                        layer_name=layer_name,
                        feature_id=fid,
                        metric_value=ln_v,
                    ))

    if use_qgs:
        polygons = _valid_polygons(((it["fid"], it["qgeom"]) for it in parsed_items if "Polygon" in it["gtype"]), partial)
        if p_cfg.get("check_overlap"):
            _check_overlaps(polygons, p_cfg, metres, layer_name, issues, partial)
        if p_cfg.get("check_gap"):
            _check_gaps(polygons, p_cfg, metres, layer_name, issues, partial)
        if p_cfg.get("check_must_not_intersect_ref") and reference_records is not None:
            _check_reference(polygons, reference_records, reference_layer_name or "kawasan_hutan", reference_converted,
                             p_cfg, metres, layer_name, issues, partial)
    else:
        if p_cfg.get("check_overlap"):
            poly_fb = [it for it in parsed_items if "Polygon" in it["gtype"] and it.get("seqs")]
            boxes = []
            for it in poly_fb:
                xs = [p[0] for p in it["seqs"][0]]
                ys = [p[1] for p in it["seqs"][0]]
                boxes.append((it["fid"], min(xs), min(ys), max(xs), max(ys)))
            for i in range(len(boxes)):
                for j in range(i + 1, len(boxes)):
                    f1, x0, y0, x1, y1 = boxes[i]
                    f2, u0, v0, u1, v1 = boxes[j]
                    ox = min(x1, u1) - max(x0, u0)
                    oy = min(y1, v1) - max(y0, v0)
                    if ox > 0.01 and oy > 0.01:
                        issues.append(_make_issue(
                            code="TOP-NO_OVERLAP",
                            title="Polygon overlap",
                            message=f"Feature ID {f1} and ID {f2} overlap.",
                            severity="error",
                            category="topology",
                            recommendation="Clean up the overlapping boundary.",
                            repair_risk="review",
                            pin_wkt=_pt_wkt(((max(x0, u0) + min(x1, u1)) * 0.5, (max(y0, v0) + min(y1, v1)) * 0.5)),
                            layer_name=layer_name,
                            feature_id=f1,
                            related_feature_id=f2,
                            metric_value=ox * oy,
                        ))

    dng_tol = float(p_cfg.get("dangle_tolerance_m") or 0.0)
    ou_tol = float(p_cfg.get("overshoot_undershoot_tolerance_m") or 0.0)
    if (dng_tol > 0.0 or ou_tol > 0.0) and not is_run_cancelled():
        if use_qgs:
            _check_network(parsed_items, p_cfg, metres, layer_name, issues, partial)
        else:
            line_fb = [it for it in parsed_items if "Line" in it["gtype"] and it.get("seqs")]
            eps_fb: list[tuple[Any, tuple[float, float], int]] = []
            for p_idx, it in enumerate(line_fb):
                for sq in it["seqs"]:
                    if len(sq) >= 2:
                        eps_fb.append((it["fid"], sq[0], p_idx))
                        eps_fb.append((it["fid"], sq[-1], p_idx))
            for _idx_a, (fid_a, pt_a, p_a) in enumerate(eps_fb):
                min_d = float("inf")
                near_f = None
                for _idx_b, (fid_b, pt_b, p_b) in enumerate(eps_fb):
                    if p_a == p_b:
                        continue
                    d = math.hypot(pt_a[0] - pt_b[0], pt_a[1] - pt_b[1])
                    if d < min_d:
                        min_d = d
                        near_f = fid_b
                if min_d > 0.01:
                    if ou_tol > 0.0 and min_d <= ou_tol:
                        issues.append(_make_issue(
                            code="ROAD-UNDERSHOOT_OVERSHOOT",
                            title="Road end undershoot/overshoot",
                            message=f"The end of segment ID {fid_a} is {min_d:.3f} m from ID {near_f}.",
                            severity="error",
                            category="network",
                            recommendation="Snap the road end.",
                            repair_risk="safe",
                            pin_wkt=_pt_wkt(pt_a),
                            layer_name=layer_name,
                            feature_id=fid_a,
                            related_feature_id=near_f,
                            metric_value=min_d,
                        ))
                    elif dng_tol > 0.0:
                        issues.append(_make_issue(
                            code="ROAD-DEAD_END",
                            title="Dead-end road (dangle)",
                            message=f"The end of segment ID {fid_a} is dangling.",
                            severity="warning",
                            category="network",
                            recommendation="Review the dead end.",
                            repair_risk="review",
                            pin_wkt=_pt_wkt(pt_a),
                            layer_name=layer_name,
                            feature_id=fid_a,
                        ))

    if len(issues) >= _MAX_ISSUES:
        partial.append(f"The audit stopped after {_MAX_ISSUES:,} problems.")
    issues.sort(key=lambda it: _SEVERITY_ORDER.get(it["severity"], 2))  # the worst ones first

    counts_by_code: dict[str, int] = {}
    counts_by_sev: dict[str, int] = {"critical": 0, "error": 0, "warning": 0, "info": 0}
    for it in issues:
        c = it["code"]
        counts_by_code[c] = counts_by_code.get(c, 0) + 1
        sv = it["severity"]
        counts_by_sev[sv] = counts_by_sev.get(sv, 0) + 1

    sc = score_geoqc_issues(issues, n_features)
    min_score = float(p_cfg.get("minimum_score", 80.0))
    fail_on = str(p_cfg.get("fail_on", "error")).lower()
    failed_sev = (
        (counts_by_sev["critical"] + counts_by_sev["error"]) > 0
        if fail_on == "error"
        else (counts_by_sev["critical"] > 0)
    )
    # an error is an error, also when the rest was not checked; PASS needs a complete check
    verdict = "FAIL" if (failed_sev or sc["overall_score"] < min_score) else "PARTIAL" if partial else "PASS"

    result = {
        "layer": layer_name,
        "preset": preset_key,
        "preset_label": p_cfg.get("label", "Auto Geometry & Topology QC"),
        "engine": engine_lbl,
        "crs": crs_clean or "UNKNOWN",
        "feature_count": n_features,
        "quality_score": sc["overall_score"],
        "minimum_score": min_score,
        "verdict": verdict,
        "severity_counts": counts_by_sev,
        "issue_counts_by_code": counts_by_code,
        "category_scores": sc["category_scores"],
        "total_issues": len(issues),
        "issues": issues,
    }
    if partial:
        result["partial_reasons"] = partial
    if features_total is not None:
        result["features_total"] = features_total
    return result


class _Repair:
    """The state of one repair: the current geometry and status of every feature, and what a person must look at."""

    def __init__(self, records: list[dict[str, Any]], metres: MetreScale, max_shape_shift: float, max_area_change: float) -> None:
        self.records = records
        self.metres = metres
        self.max_shape_shift = max_shape_shift
        self.max_area_change = max_area_change
        self.originals: list[Any] = []  # None for a feature without geometry
        self.shapes: list[Any] = []
        self.statuses: list[str] = []
        self.shifts: dict[int, float] = {}
        self.pieces: dict[int, list[Any]] = {}  # roads that were split
        self.crossings: list[tuple[tuple[float, float], list[int]]] = []
        self.review: list[dict[str, Any]] = []
        self.warnings: list[str] = []

    def fid(self, i: int) -> Any:
        return self.records[i].get("id", i + 1)

    def flag(self, i: int, reason: str, at: tuple[float, float] | None = None) -> None:
        """Leaves the feature as it is for a person to decide."""
        if at is None and self.originals[i] is not None:
            at = _qgs_rep_xy(self.originals[i])
        self.review.append({"feature_id": self.fid(i), "reason": reason, "pin_wkt": _pt_wkt(at)})
        if self.statuses[i] == "unchanged":
            self.statuses[i] = "flagged"

    def take(self, i: int, shape: Any) -> str:
        """Takes over a changed geometry, or says why it differs too much from the original."""
        reason = self._too_different(i, shape)
        if not reason:
            self.shapes[i] = shape
            self.statuses[i] = "repaired"
        return reason

    def accept(self, i: int, shape: Any, step: str) -> None:
        reason = self.take(i, shape)
        if reason:
            self.flag(i, f"{step} rolled back for human review: {reason}")

    def _too_different(self, i: int, shape: Any) -> str:
        from qgis.core import QgsWkbTypes

        old = self.originals[i]
        if shape.isNull() or shape.isEmpty() or not shape.isGeosValid():
            return "Candidate repair produced invalid/empty geometry."
        if QgsWkbTypes.geometryType(old.wkbType()) != QgsWkbTypes.geometryType(shape.wkbType()):
            return "Candidate repair changed the geometry type."
        scale = self.metres.of(old)
        shift = float(self.metres.copy(old, scale).hausdorffDistance(self.metres.copy(shape, scale)))
        if shift > self.max_shape_shift + NOISE_WIDTH:
            return f"Hausdorff shift {shift:.3f} m exceeds max_shape_shift ({self.max_shape_shift} m)."
        area = float(old.area())
        change = abs(float(shape.area()) - area) / area if area * scale[0] * scale[1] > 1e-9 else 0.0
        if change > self.max_area_change + 1e-9:
            return f"Relative area delta {change * 100:.2f}% exceeds limit ({self.max_area_change * 100:.1f}%)."
        self.shifts[i] = shift
        return ""

    def polygons(self) -> list[int]:
        return [i for i, s in enumerate(self.shapes) if s is not None and "Polygon" in _qgs_geom_type_name(s) and s.isGeosValid()]


def _clean_feature(run: _Repair, i: int, rmode: str, vertex_tolerance: float, sliver_area: float) -> None:
    """Duplicate vertices, invalid shapes and sliver parts of one feature."""
    from qgis.core import QgsGeometry

    original = shape = run.shapes[i]
    scale = run.metres.of(shape)
    cleaned = QgsGeometry(shape)
    # vertices at another height are not duplicates: they form a vertical edge
    if cleaned.removeDuplicateNodes(max(1e-9, vertex_tolerance) / max(scale), cleaned.constGet().is3D()) and not cleaned.isEmpty():
        shape = cleaned
    if rmode == "safe" and not shape.isGeosValid():
        run.flag(i, "Ambiguous invalid geometry kept unchanged in safe mode.")
        return
    if rmode in ("intrinsic", "coverage"):
        if not shape.isGeosValid():
            shape = shape.makeValid()
            if "Polygon" in _qgs_geom_type_name(original):
                shape = polygons_in(shape)
        if sliver_area > 0.0 and _qgs_geom_type_name(shape) == "MultiPolygon":
            without_slivers = polygons_in(shape, scale, sliver_area)
            if not without_slivers.isNull():
                shape = without_slivers
    if shape is not original:
        run.accept(i, shape, "Geometry cleanup")


def _remove_overlaps(run: _Repair) -> None:
    """Cuts every polygon back to the edge of the polygons that come before it in the layer."""
    from qgis.core import QgsSpatialIndex

    polygons, index, failed = run.polygons(), QgsSpatialIndex(), 0
    for i in polygons:
        index.addFeature(i, run.shapes[i].boundingBox())
    for step, i in enumerate(polygons):
        if not step % 128 and is_run_cancelled():
            return
        shape = run.shapes[i]
        scale = run.metres.of(shape)
        for j in sorted(index.intersects(shape.boundingBox())):
            if j >= i or not shape.intersects(run.shapes[j]):
                continue
            shared = shape.intersection(run.shapes[j])
            failed += shared.isNull()
            if solid_area(shared, scale) <= _MIN_OVERLAP_M2:
                continue
            rest = polygons_in(shape.difference(run.shapes[j]), scale, _MIN_OVERLAP_M2)
            if rest.isNull():
                run.flag(i, f"Completely covered by feature ID {run.fid(j)}: decide which of the two to keep.")
                shape = run.shapes[i]
                break
            shape = rest
        if shape is not run.shapes[i]:
            run.accept(i, shape, "Overlap removal")
    if failed:
        run.warnings.append(f"Overlaps of {failed} pairs of polygons could not be checked.")


def _add_gaps(run: _Repair, i: int, gaps: list[Any]) -> bool:
    """Adds gaps to one polygon: all together, or one by one when together they change it too much."""
    shape = run.shapes[i]
    for gap in gaps:
        shape = with_gap(shape, gap, run.metres.of(gap)) if shape is not None else None
    reason = "It does not merge with the polygon next to it." if shape is None else run.take(i, shape)
    if reason and len(gaps) > 1:
        return all([_add_gaps(run, i, [gap]) for gap in gaps])
    if reason:
        area = solid_area(gaps[0], run.metres.of(gaps[0]))
        run.flag(i, f"The gap of {area:.3f} m² was not filled, for human review: {reason}", _qgs_rep_xy(gaps[0]))
    return not reason


def _fill_gaps(run: _Repair, max_area: float) -> None:
    """Adds every small enclosed gap to the neighbour with the longest shared boundary."""
    from qgis.core import QgsGeometry, QgsSpatialIndex

    polygons = run.polygons()
    if max_area <= 0.0 or len(polygons) < 2:
        return
    if sum(run.shapes[i].constGet().nCoordinates() for i in polygons) > _MAX_GAP_VERTICES:
        run.warnings.append(f"Gaps were not filled: that is only done up to {_MAX_GAP_VERTICES:,} vertices.")
        return
    for _ in range(2):  # filling one gap can enclose another one
        merged = QgsGeometry.unaryUnion([run.shapes[i] for i in polygons])
        if merged.isNull():
            run.warnings.append("Gaps were not filled: the polygons could not be merged.")
            return
        index = QgsSpatialIndex()
        for i in polygons:
            index.addFeature(i, run.shapes[i].boundingBox())
        gaps: dict[int, list[Any]] = {}
        for step, hole in enumerate(holes_in(merged)):
            if not step % 128 and is_run_cancelled():
                return
            scale = run.metres.of(hole)
            if _MIN_OVERLAP_M2 < solid_area(hole, scale) <= max_area:
                edge = hole.buffer(NODE_SIZE / max(scale), 1)  # wide enough for corners that are a rounding error off
                _, neighbour = max((run.shapes[i].intersection(edge).area(), -i) for i in index.intersects(edge.boundingBox()))
                gaps.setdefault(-neighbour, []).append(hole)
        everything = True
        for step, (i, holes) in enumerate(gaps.items()):
            if not step % 128 and is_run_cancelled():
                return
            everything &= _add_gaps(run, i, holes)
        if not gaps or not everything:  # what was refused once would be reported again
            return


def _connect_roads(run: _Repair, tolerance: float) -> None:
    """Joins loose road ends and splits roads at their junctions."""
    from qgis.core import QgsGeometry

    network = RoadNetwork(run.metres)
    curved = 0
    for i, shape in enumerate(run.shapes):
        if shape is None or "Line" not in _qgs_geom_type_name(shape):
            continue
        if shape.constGet().hasCurvedSegments():
            curved += 1
            run.flag(i, "This road has curved segments, so it was not connected or split.")
        else:
            network.add(i, shape)
    for i, xy, distance in network.connect(tolerance, run.max_shape_shift):
        run.flag(i, f"This road end is {distance:.2f} m from another road, further than max_shape_shift ({run.max_shape_shift} m) allows to move it.", xy)
    for i, (lines, pieces) in network.result().items():
        run.shifts[i] = max(network.changed[i], run.shifts.get(i, 0.0))
        if len(pieces) > lines:
            run.pieces[i] = pieces
            run.statuses[i] = "split"
        else:
            run.shapes[i] = pieces[0] if lines == 1 else QgsGeometry.collectGeometry(pieces)
            run.statuses[i] = "repaired"
    run.crossings = network.crossings()
    if run.crossings:
        run.warnings.append(
            f"{len(run.crossings)} crossings are now connected junctions. A road that passes over or under another one "
            "(flyover, underpass) must not be connected there: check them in the review layer."
        )
    if curved:
        run.warnings.append(f"{curved} roads with curved segments were left unchanged; convert them to straight segments first.")
    if network.failed:
        run.warnings.append(f"The crossings of {network.failed} pairs of roads could not be computed.")


def repair_wkt_records_safely(
    records: list[dict[str, Any]],
    *,
    mode: str = "safe",
    duplicate_vertex_tolerance: float = 0.0,
    sliver_area_threshold: float = 1.0,
    gap_area_threshold: float = 10.0,
    max_shape_shift: float = 5.0,
    max_relative_area_change: float = 0.05,
    road_snap_tolerance: float = 1.0,
    metres: MetreScale | None = None,
) -> dict[str, Any]:
    """
    Non-destructively repairs feature records using QGIS's native C++ `QgsGeometry` GEOS engine
    (100% OGC Simple Feature Access `ISO 19125-1` fidelity, zero external `shapely` ABI collision),
    with a pure-Python WKT fallback for headless verification.

    Geometries stay in the CRS of the layer; `metres` converts its units for the limits. A split road gives several
    output records; `piece` numbers them from 0.
    """
    rmode = str(mode or "safe").strip().lower()
    use_qgs = _has_native_qgs_geos()
    out_records: list[dict[str, Any]] = []
    review_flags: list[dict[str, Any]] = []
    repaired_cnt = 0
    unchanged_cnt = 0
    v_before_tot = 0
    v_after_tot = 0

    if not use_qgs:
        for idx, rec in enumerate(records):
            fid = rec.get("id", idx + 1)
            wkt = str(rec.get("wkt") or "").strip()
            gtype, seqs = _parse_wkt_rings_fallback(wkt)
            if not seqs:
                unchanged_cnt += 1
                out_records.append({**rec, "repair_status": "flagged"})
                review_flags.append({"feature_id": fid, "reason": "Empty geometry requires human review.", "pin_wkt": ""})
                continue
            vb = sum(len(s) for s in seqs)
            v_before_tot += vb
            has_self_int = False
            self_int_pt = seqs[0][0]
            for sq in seqs:
                for i in range(len(sq) - 1):
                    for j in range(i + 2, len(sq) - 1):
                        hit = _segments_properly_intersect(sq[i], sq[i + 1], sq[j], sq[j + 1])
                        if hit is not None:
                            has_self_int = True
                            self_int_pt = hit
                            break
                    if has_self_int:
                        break
            if has_self_int and rmode == "safe":
                v_after_tot += vb
                out_records.append({**rec, "repair_status": "flagged"})
                review_flags.append({
                    "feature_id": fid,
                    "reason": "Ambiguous self-intersecting geometry kept unchanged in safe mode.",
                    "pin_wkt": _pt_wkt(self_int_pt),
                })
                continue

            new_seqs: list[list[tuple[float, float]]] = []
            changed = False
            for sq in seqs:
                cleaned_sq = [sq[0]]
                for pt in sq[1:]:
                    if math.hypot(pt[0] - cleaned_sq[-1][0], pt[1] - cleaned_sq[-1][1]) > max(0.0, duplicate_vertex_tolerance):
                        cleaned_sq.append(pt)
                    else:
                        changed = True
                if len(cleaned_sq) < len(sq) and len(cleaned_sq) >= (4 if "Polygon" in gtype else 2):
                    new_seqs.append(cleaned_sq)
                else:
                    new_seqs.append(sq)
                    changed = False
            va = sum(len(s) for s in new_seqs)
            v_after_tot += va
            if changed and gtype == "Polygon" and len(new_seqs) == 1:
                ring_txt = ", ".join(f"{x} {y}" for x, y in new_seqs[0])
                new_wkt = f"POLYGON (({ring_txt}))"
                repaired_cnt += 1
                out_records.append({**rec, "wkt": new_wkt, "repair_status": "repaired"})
            elif changed and gtype == "LineString" and len(new_seqs) == 1:
                ln_txt = ", ".join(f"{x} {y}" for x, y in new_seqs[0])
                new_wkt = f"LINESTRING ({ln_txt})"
                repaired_cnt += 1
                out_records.append({**rec, "wkt": new_wkt, "repair_status": "repaired"})
            else:
                unchanged_cnt += 1
                out_records.append({**rec, "repair_status": "unchanged"})
        return {
            "mode": rmode,
            "output_records": out_records,
            "repaired_features": repaired_cnt,
            "unchanged_features": unchanged_cnt,
            "flagged_for_human_review": len(review_flags),
            "review_items": review_flags,
            "metrics": {
                "vertices_before": v_before_tot,
                "vertices_after": v_after_tot,
                "vertex_delta": v_after_tot - v_before_tot,
                "area_before_m2": 0.0,
                "area_after_m2": 0.0,
                "area_delta_m2": 0.0,
                "length_before_m": 0.0,
                "length_after_m": 0.0,
                "max_hausdorff_shift_m": 0.0,
            },
        }

    from qgis.core import QgsGeometry

    run = _Repair(records, metres or MetreScale(), max_shape_shift, max_relative_area_change)
    for i, rec in enumerate(records):
        if not i % 256 and is_run_cancelled():
            break
        shape = rec.get("qgeom")
        if shape is None:
            shape = QgsGeometry.fromWkt(str(rec.get("wkt") or ""))
        empty = shape.isNull() or shape.isEmpty()
        run.originals.append(None if empty else shape)
        run.shapes.append(None if empty else shape)
        run.statuses.append("unchanged")
        if empty:
            run.flag(i, "Empty/null geometry skipped for human review.")
        else:
            _clean_feature(run, i, rmode, duplicate_vertex_tolerance, sliver_area_threshold)
    if rmode == "coverage" and not is_run_cancelled():
        _remove_overlaps(run)
        _fill_gaps(run, gap_area_threshold)
    elif rmode == "roads" and not is_run_cancelled():
        _connect_roads(run, road_snap_tolerance)

    before, after = [0, 0.0, 0.0], [0, 0.0, 0.0]  # vertices, area, length
    for i, rec in enumerate(records[: len(run.shapes)]):
        results = run.pieces.get(i, [run.shapes[i]])
        for sums, shapes in ((before, [run.originals[i]]), (after, results)):
            for shape in shapes:
                if shape is not None:
                    flat = run.metres.copy(shape, run.metres.of(shape))
                    sums[0] += _qgs_vertex_count(shape)
                    sums[1] += float(flat.area())
                    sums[2] += float(flat.length())
        for piece, shape in enumerate(results):
            entry = {**rec, "repair_status": run.statuses[i], "piece": piece}
            if shape is not None:
                entry["qgeom"] = shape
                if rec.get("wkt"):
                    entry["wkt"] = shape.asWkt()
            out_records.append(entry)

    return {
        "mode": rmode,
        "output_records": out_records,
        "repaired_features": sum(st in ("repaired", "split") for st in run.statuses),
        "unchanged_features": run.statuses.count("unchanged"),
        "flagged_for_human_review": len(run.review),
        "review_items": run.review,
        "crossings": [(xy, [run.fid(i) for i in features]) for xy, features in run.crossings],
        "warnings": run.warnings,
        "metrics": {
            "vertices_before": before[0],
            "vertices_after": after[0],
            "vertex_delta": after[0] - before[0],
            "area_before_m2": round(before[1], 4),
            "area_after_m2": round(after[1], 4),
            "area_delta_m2": round(after[1] - before[1], 4),
            "length_before_m": round(before[2], 3),
            "length_after_m": round(after[2], 3),
            "max_hausdorff_shift_m": round(max(run.shifts.values(), default=0.0), 5),
        },
    }


# ---------------------------------------------------------------------------
# Standalone HTML GeoQC Audit Report Renderer
# ---------------------------------------------------------------------------

def render_geoqc_html_report(title: str, audit_results: list[dict[str, Any]], crs_summary: dict[str, Any] | None = None) -> str:
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cards_html: list[str] = []

    for res in audit_results:
        verdict = str(res.get("verdict") or "PASS")
        badge_bg, badge_fg = {"PASS": ("#dcfce7", "#166534"), "PARTIAL": ("#fef3c7", "#92400e")}.get(verdict, ("#fee2e2", "#991b1b"))
        rows_html: list[str] = []
        shown = (res.get("issues") or [])[:_REPORT_ROWS]
        for it in shown:
            rows_html.append(
                "<tr>"
                f"<td><code>{html.escape(str(it.get('code') or ''))}</code></td>"
                f"<td>{html.escape(str(it.get('severity') or '').upper())}</td>"
                f"<td>{html.escape(str(it.get('feature_id') if it.get('feature_id') is not None else '-'))}</td>"
                f"<td>{html.escape(str(it.get('message') or ''))}</td>"
                f"<td>{html.escape(str(it.get('recommendation') or ''))}</td>"
                "</tr>"
            )
        issue_table = (
            "<table><thead><tr><th>Code</th><th>Severity</th><th>Feature ID</th><th>Finding</th><th>Recommendation</th></tr></thead>"
            f"<tbody>{''.join(rows_html)}</tbody></table>"
            if rows_html
            else "<p class='meta'>No issues in the part that was checked.</p>" if verdict == "PARTIAL"
            else "<p class='clean'>No geometry or topology issues found.</p>"
        )
        total = int(res.get("total_issues") or 0)
        if total > len(shown) > 0:
            issue_table += f"<p class='meta'>This table shows {len(shown)} of {total} issues, the most serious ones first.</p>"
        if res.get("partial_reasons"):
            skipped = "".join(f"<li>{html.escape(str(r))}</li>" for r in res["partial_reasons"])
            issue_table = f"<div class='partial'><b>Not everything was checked:</b><ul>{skipped}</ul></div>{issue_table}"
        cards_html.append(
            "<section class='card'>"
            "<div class='hdr'>"
            f"<h2>{html.escape(str(res.get('layer') or 'Dataset'))}</h2>"
            f"<span class='badge' style='background:{badge_bg};color:{badge_fg};'>{html.escape(verdict)} · Score {res.get('quality_score', 100.0)}/100</span>"
            "</div>"
            f"<p class='meta'>Preset: <b>{html.escape(str(res.get('preset') or 'auto'))}</b> · CRS: <code>{html.escape(str(res.get('crs') or 'UNKNOWN'))}</code> · "
            f"Features checked: <b>{res.get('feature_count', 0)}</b> · Total Issues: <b>{res.get('total_issues', 0)}</b></p>"
            f"{issue_table}"
            "</section>"
        )

    crs_block = ""
    if crs_summary:
        crs_block = (
            "<section class='card'>"
            "<h2>Folder CRS & Datum Consistency Summary</h2>"
            f"<p class='meta'>Datasets scanned: <b>{crs_summary.get('datasets_scanned', 0)}</b> · "
            f"Distinct CRS: <code>{html.escape(', '.join(crs_summary.get('distinct_crs') or ['(none)']))}</code> · "
            f"Consistent: <b>{'Yes' if crs_summary.get('crs_consistent') else 'No (Mixed CRS)'}</b></p>"
            + (f"<div class='partial'>{crs_summary['datasets_not_scanned']} more datasets in this folder were not scanned.</div>"
               if crs_summary.get("datasets_not_scanned") else "")
            + (f"<div class='partial'>Files that could not be read: {html.escape(', '.join(crs_summary['unreadable_files']))}</div>"
               if crs_summary.get("unreadable_files") else "")
            + "</section>"
        )

    return (
        "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'/>"
        f"<title>{html.escape(title)}</title>"
        "<style>"
        "body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;background:#f8fafc;color:#0f172a;margin:24px;line-height:1.5;}"
        "h1{font-size:22px;margin:0 0 4px 0;} h2{font-size:16px;margin:0;}"
        ".sub{color:#475569;font-size:13px;margin-bottom:18px;}"
        ".card{background:#fff;border:1px solid #e2e8f0;border-radius:10px;padding:16px 18px;margin-bottom:16px;box-shadow:0 1px 2px rgba(15,23,42,.04);}"
        ".hdr{display:flex;justify-content:space-between;align-items:center;gap:12px;margin-bottom:6px;}"
        ".badge{padding:3px 10px;border-radius:999px;font-weight:600;font-size:12px;}"
        ".meta{color:#475569;font-size:13px;margin:4px 0 12px 0;}"
        "table{width:100%;border-collapse:collapse;font-size:12.5px;}"
        "th,td{text-align:left;padding:7px 8px;border-bottom:1px solid #e2e8f0;vertical-align:top;}"
        "th{background:#f1f5f9;font-weight:600;}"
        "code{background:#f1f5f9;padding:1px 5px;border-radius:4px;font-size:12px;}"
        ".clean{color:#15803d;font-weight:500;font-size:13px;margin:4px 0;}"
        ".partial{background:#fffbeb;border-left:3px solid #f59e0b;padding:6px 12px;font-size:13px;margin:6px 0 12px 0;}"
        ".partial ul{margin:4px 0;padding-left:18px;}"
        "</style></head><body>"
        f"<h1>{html.escape(title)}</h1>"
        f"<div class='sub'>{html.escape(PRODUCT)} × {_REPORT_MARK} · Generated {html.escape(ts)}</div>"
        f"{crs_block}{''.join(cards_html)}"
        "</body></html>"
    )


# ---------------------------------------------------------------------------
# PyQGIS Layer Extractors, Pinpointing Issue Layer Builder & Tool Handlers
# ---------------------------------------------------------------------------

def _stop_if_cancelled() -> None:
    if is_run_cancelled():
        raise ExportError("Stopped by the user. Nothing was changed.", "CANCELLED")


def _vector_layer(ref: Any, what: str) -> Any:
    layer = resolve_qgis_layer(str(ref or ""))
    if layer is None or not is_vector_layer(layer):
        raise ExportError(f"{what} '{ref or ''}' not found in the active QGIS project.", "LAYER_NOT_FOUND")
    if not layer.isSpatial():
        raise ExportError(f"Layer '{layer.name()}' is a table without geometry.", "NO_GEOMETRY")
    return layer


def _read_features(
    layer: Any,
    limit: int,
    *,
    attributes: bool = False,
    crs: Any = None,
    extent: Any = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Up to `limit` features as records, and whether the layer has more. `extent` is in `crs`."""
    from qgis.core import QgsFeatureRequest, QgsGeometry, QgsProject

    request = QgsFeatureRequest()
    request.setLimit(limit + 1)
    if not attributes:
        request.setSubsetOfAttributes([])
    if crs is not None:
        request.setDestinationCrs(crs, QgsProject.instance().transformContext())
    if extent is not None:
        request.setFilterRect(extent)
    records: list[dict[str, Any]] = []
    for feature in layer.getFeatures(request):
        if len(records) == limit:
            return records, True
        if not len(records) % 256:
            _stop_if_cancelled()
        records.append({
            "id": feature.id(),
            "qgeom": QgsGeometry(feature.geometry()),
            "attrs": list(feature.attributes()) if attributes else [],
        })
    return records, False


def _crs_label(crs: Any) -> str:
    """Code of a CRS; a custom CRS has none, but is not unknown."""
    return (crs.authid() or crs.description() or "custom CRS") if crs.isValid() else "UNKNOWN"


def _audit_qgis_layer(layer: Any, limit: int, preset: str, name: str, reference: Any = None) -> dict[str, Any]:
    """Audits up to `limit` features of a layer, and says what was left out."""
    records, more = _read_features(layer, limit)
    partial, total = [], None
    if more:
        total = int(layer.featureCount())
        total = total if total > len(records) else None
        partial.append(f"Only the first {len(records)} of {total if total is not None else 'more'} features were checked (`max_features`).")
    crs = layer.crs()
    ref_records, converted = None, False
    if reference is not None:
        if crs.isValid() != reference.crs().isValid():
            missing = reference if crs.isValid() else layer
            raise ExportError(f"Layer '{missing.name()}' has no CRS, so the two layers cannot be compared.", "INVALID_CRS",
                              "Set the CRS of the layer first.")
        converted = crs != reference.crs()
        ref_records, more = _read_features(reference, limit, crs=crs if converted else None, extent=layer.extent())
        if more:
            partial.append(f"Only the first {len(ref_records)} features of '{reference.name()}' in this area were compared (`max_features`).")
        lost = sum(not r["qgeom"].isNull() and not r["qgeom"].boundingBox().isFinite() for r in ref_records)
        if lost:
            partial.append(f"{lost} features of '{reference.name()}' could not be converted to the CRS of the layer.")
            ref_records = [r for r in ref_records if r["qgeom"].isNull() or r["qgeom"].boundingBox().isFinite()]
    audit = audit_wkt_records(
        records,
        layer_name=name,
        crs_authid=_crs_label(crs),
        is_geographic_degrees=bool(crs.isValid() and crs.isGeographic()),
        crs_wkt_or_desc=crs.description() if crs.isValid() else "",
        wgs84_bounds=layer_wgs84_bounds(layer),
        preset=preset,
        reference_records=ref_records,
        reference_layer_name=reference.name() if reference is not None else "",
        reference_converted=converted,
        metres=MetreScale.of_layer(layer),
        features_total=total,
        partial_reasons=partial,
    )
    _stop_if_cancelled()
    return audit


def _report_file(args: dict[str, Any], settings: SettingsStore) -> str:
    """Full path of the HTML report, or "". Checked first, because an audit can take minutes."""
    raw = str(args.get("report_html_path") or "").strip()
    if not raw:
        return ""
    path, _, err = resolve_in_connected_folders(
        raw if raw.lower().endswith(".html") else raw + ".html", require_write=True, settings=settings)
    if err:
        raise ExportError(err, "FOLDER_PERMISSION_DENIED")
    if os.path.lexists(path):
        own = False
        if os.path.isfile(path):
            with open(path, encoding="utf-8", errors="replace") as fh:
                own = _REPORT_MARK in fh.read(20000)
        if not own:
            raise ExportError(f"{os.path.basename(path)} already exists and is not a GeoQC report. It was left unchanged.",
                              "FILE_EXISTS", "Use another file name for the report.")
    return path


def _save_report(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def _create_qc_issues_pin_layer(layer_title: str, issues: list[dict[str, Any]], layer_crs: Any) -> dict[str, Any] | None:
    """Creates a styled Point vector layer `QC_Issues_<layer>` pinpointing every GeoQC defect at the top of the Layer Panel."""
    from qgis.core import (
        QgsCategorizedSymbolRenderer,
        QgsFeature,
        QgsFields,
        QgsGeometry,
        QgsMarkerSymbol,
        QgsMemoryProviderUtils,
        QgsPoint,
        QgsProject,
        QgsRendererCategory,
    )

    flds = QgsFields()
    for name, length in (("code", 40), ("severity", 16), ("category", 20), ("repair_risk", 18),
                         ("feature_id", 32), ("related_id", 32), ("message", 254), ("recommend", 254)):
        flds.append(qgs_field(name, "string", length))
    feats: list[Any] = []
    for it in issues:
        g = QgsGeometry.fromWkt(str(it.get("pin_wkt") or ""))
        if g.isNull() or g.isEmpty():
            continue
        f = QgsFeature(flds)
        f.setGeometry(g)
        f.setAttributes([
            str(it.get("code") or ""),
            str(it.get("severity") or "warning"),
            str(it.get("category") or ""),
            str(it.get("repair_risk") or ""),
            str(it.get("feature_id") if it.get("feature_id") is not None else ""),
            str(it.get("related_feature_id") if it.get("related_feature_id") is not None else ""),
            str(it.get("message") or "")[:250],
            str(it.get("recommendation") or "")[:250],
        ])
        feats.append(f)
    if not feats:
        return None
    vl = QgsMemoryProviderUtils.createMemoryLayer(layer_title, flds, QgsPoint(0, 0).wkbType(), layer_crs)
    vl.setCrs(layer_crs)  # also when it is invalid: QGIS would fill in a default
    vl.dataProvider().addFeatures(feats)
    vl.updateExtents()

    cats = []
    for sev_val, hex_col, sz in (
        ("critical", "#991b1b", "3.6"),
        ("error", "#dc2626", "3.2"),
        ("warning", "#d97706", "2.8"),
        ("info", "#0284c7", "2.4"),
    ):
        sym = QgsMarkerSymbol.createSimple({
            "name": "circle",
            "color": hex_col,
            "outline_color": "#ffffff",
            "outline_width": "0.5",
            "size": sz,
        })
        cats.append(QgsRendererCategory(sev_val, sym, sev_val.upper()))
    vl.setRenderer(QgsCategorizedSymbolRenderer("severity", cats))

    add_layer_cartographic(QgsProject.instance(), vl)
    return {"issue_layer": vl.name(), "issue_layer_id": vl.id(), "pinned_features": int(vl.featureCount())}


@export_tool
def _handle_geoqc_audit_layer(args: dict[str, Any], settings: SettingsStore) -> dict[str, Any]:
    lyr = _vector_layer(args.get("layer"), "Vector layer")
    preset_key = normalize_preset_name(str(args.get("preset") or "auto"))
    if preset_key != "auto" and preset_key not in GEOQC_INDONESIAN_PRESETS:
        return tool_error(
            f"Unknown GeoQC preset '{preset_key}'. Valid presets: ['auto', {', '.join(GEOQC_INDONESIAN_PRESETS)}].",
            code="INVALID_PRESET",
        )
    ref_name = str(args.get("reference_layer") or "").strip()
    if preset_key == "konsesi-kawasan-hutan" and not ref_name:
        return tool_error(
            "Preset 'konsesi-kawasan-hutan' (concessions vs forest areas) requires the `reference_layer` parameter (the forest area layer).",
            code="MISSING_REFERENCE_LAYER",
        )
    ref_lyr = _vector_layer(ref_name, "Reference vector layer") if ref_name else None
    limit = args.get("max_features", _AUDIT_FEATURES)
    in_reply = args.get("max_issues_returned", 120)
    report = _report_file(args, settings)

    audit = _audit_qgis_layer(lyr, limit, preset_key, lyr.name(), ref_lyr)
    issues = audit["issues"]
    if arg_flag(args, "create_issue_layer"):
        pin_title = str(args.get("issue_layer_name") or f"QC_Issues_{lyr.name()}").strip()
        audit.update(_create_qc_issues_pin_layer(pin_title, issues, lyr.crs()) or {})
    if report:
        _save_report(report, render_geoqc_html_report(f"GeoQC Report — {lyr.name()}", [audit]))
        audit["report_html_path"] = report
    audit["issues_truncated"] = len(issues) > in_reply
    audit["issues"] = issues[:in_reply]
    return audit


_REPAIR_LIMITS = {
    "duplicate_vertex_tolerance": 0.0,
    "sliver_area_threshold": 1.0,
    "gap_area_threshold": 10.0,
    "max_shape_shift": 5.0,
    "max_relative_area_change": 0.05,
    "road_snap_tolerance": 1.0,
}


def _result_layer(name: str, source: Any, records: list[dict[str, Any]]) -> Any:
    """Scratch layer with the repaired features: fields and CRS of the source, plus `geoqc_status`."""
    from qgis.core import QgsFeature, QgsFields, QgsMemoryProviderUtils, QgsWkbTypes

    fields, text = QgsFields(source.fields()), qgs_field("geoqc_status", "string", 20)
    status = fields.lookupField(text.name())  # a repaired layer that is repaired again already has it
    if status < 0 or fields.at(status).type() != text.type():
        if status >= 0:
            text.setName(text.name() + "_2")
        status = fields.count()
        fields.append(text)
    shapes = [r["qgeom"] for r in records if not r["qgeom"].isNull() and not r["qgeom"].isEmpty()]
    wkb = source.wkbType()
    if any(QgsWkbTypes.isMultiType(s.wkbType()) for s in shapes):
        wkb = QgsWkbTypes.multiType(wkb)
    layer = QgsMemoryProviderUtils.createMemoryLayer(name, fields, wkb, source.crs())
    layer.setCrs(source.crs())  # also when it is invalid: QGIS would fill in a default
    if not layer.isValid() or layer.fields().count() != fields.count():
        raise ExportError(f"QGIS could not create a result layer for '{source.name()}' ({QgsWkbTypes.displayString(wkb)}).")

    fid = fields.lookupField("fid")  # a GeoPackage needs a different number for every piece of a split road
    numbers = [r["attrs"][fid] for r in records] if fid >= 0 else []
    highest = int(max((n for n in numbers if isinstance(n, (int, float))), default=0))
    features = []
    for r in records:
        attrs = list(r["attrs"])
        attrs[status:status + 1] = [str(r["repair_status"])]
        if r["piece"] and fid >= 0 and fields.at(fid).isNumeric():
            highest += 1
            attrs[fid] = highest
        feature = QgsFeature(layer.fields())
        feature.setAttributes(attrs)
        shape = r["qgeom"]
        if not shape.isNull() and not shape.isEmpty():
            same_type = shape.coerceToType(wkb) if shape.wkbType() != wkb else []
            feature.setGeometry(same_type[0] if len(same_type) == 1 else shape)
        features.append(feature)
    added, _ = layer.dataProvider().addFeatures(features)
    if not added or layer.featureCount() != len(records):
        raise ExportError(f"The repaired features could not be stored: {layer.dataProvider().lastError() or 'unknown error'}.")
    layer.updateExtents()
    return layer


@export_tool
def _handle_geoqc_repair_safely(args: dict[str, Any], settings: SettingsStore) -> dict[str, Any]:
    from qgis.core import QgsProject, QgsVectorLayer, QgsWkbTypes

    # everything that can be refused is checked before the work starts
    lyr = _vector_layer(args.get("layer"), "Source vector layer")
    mode = args.get("mode", "safe")
    needed = {"coverage": "Polygon", "roads": "Line"}.get(mode)
    if needed and QgsWkbTypes.geometryDisplayString(lyr.geometryType()) != needed:
        raise ExportError(f"Mode '{mode}' needs a {needed.lower()} layer; '{lyr.name()}' is not one.", "INVALID_MODE")
    limits = {name: float(args.get(name, default)) for name, default in _REPAIR_LIMITS.items()}
    out_name = str(args.get("output_name") or f"{lyr.name()}_geoqc_clean").strip()
    path, table, overwrite = "", "", arg_flag(args, "overwrite")
    raw_path = str(args.get("output_path") or "").strip()
    if raw_path:
        ext = file_extension(raw_path)
        if ext not in ("", ".gpkg"):
            raise ExportError(f"The result can only be saved as a GeoPackage (.gpkg), not as '{ext}'.", "UNSUPPORTED_FORMAT",
                              "Use export_layer afterwards for other file types.")
        path, _, err = resolve_in_connected_folders(raw_path if ext else raw_path + ".gpkg", require_write=True, settings=settings)
        if err:
            raise ExportError(err, "FOLDER_PERMISSION_DENIED")
        table = sanitize_windows_filename(out_name, fallback="geoqc_clean").replace(" ", "_").lower()
        plan_tables([(lyr, table)], path, overwrite)
    records, more = _read_features(lyr, _MAX_REPAIR_FEATURES, attributes=True)
    if more:
        raise ExportError(f"Layer '{lyr.name()}' has more than {_MAX_REPAIR_FEATURES:,} features. Nothing was repaired.", "TOO_MANY_FEATURES",
                          "Filter the layer, for example by district, and repair it in parts.")

    metres = MetreScale.of_layer(lyr)
    rep = repair_wkt_records_safely(records, mode=mode, metres=metres, **limits)
    _stop_if_cancelled()
    warnings = list(rep["warnings"])
    if not lyr.crs().isValid():
        warnings.insert(0, f"Layer '{lyr.name()}' has no CRS; its coordinates were read as {'degrees' if metres.degrees else 'metres'}.")

    proj = QgsProject.instance()
    result = _result_layer(out_name, lyr, rep["output_records"])
    if path:
        table = export_tables([(result, table)], path, overwrite=overwrite)[0]["table"]
        loaded = [x for x in layers_on_paths([path]) if layer_file(x)[1].lower() == table.lower() and not x.subsetString()]
        result = loaded[0] if loaded else QgsVectorLayer(f"{path}|layername={table}", out_name, "ogr")
        if not result.isValid():
            raise ExportError(f"The result was saved as table '{table}' in {path}, but QGIS cannot open it.")
    if proj.mapLayer(result.id()) is None:
        add_layer_cartographic(proj, result)

    review_layer = None
    if arg_flag(args, "create_review_layer", True):
        pins = [
            {
                "code": "QC-HUMAN_REVIEW",
                "severity": "warning",
                "category": "geometry",
                "repair_risk": "review",
                "feature_id": rv["feature_id"],
                "message": rv["reason"],
                "recommendation": "Review manually on the map canvas — intentionally left unchanged to keep the shape safe.",
                "pin_wkt": rv["pin_wkt"],
            }
            for rv in rep["review_items"]
        ] + [
            {
                "code": "ROAD-CROSSING_SPLIT",
                "severity": "info",
                "category": "network",
                "repair_risk": "review",
                "feature_id": ", ".join(str(f) for f in fids),
                "message": f"The roads with feature ID {', '.join(str(f) for f in fids)} are now connected here.",
                "recommendation": "If one road passes over the other (flyover, underpass), merge its pieces again.",
                "pin_wkt": _pt_wkt(xy),
            }
            for xy, fids in rep["crossings"]
        ]
        review_layer = _create_qc_issues_pin_layer(f"QC_Review_{lyr.name()}", pins, lyr.crs())

    out_payload: dict[str, Any] = {
        "status": "ok",
        "source_layer_untouched": lyr.name(),
        "output_layer": result.name(),
        "output_layer_id": result.id(),
        "crs": _crs_label(result.crs()),
        "mode": mode,
        "output_features": int(result.featureCount()),
        "repaired_features": rep["repaired_features"],
        "unchanged_features": rep["unchanged_features"],
        "flagged_for_human_review": rep["flagged_for_human_review"],
        "metrics": rep["metrics"],
    }
    if mode == "roads":
        out_payload["crossings_split"] = len(rep["crossings"])
    if rep["review_items"]:
        out_payload["review_items"] = [
            {"feature_id": rv["feature_id"], "reason": rv["reason"]} for rv in rep["review_items"][:20]
        ]
    if path:
        out_payload.update(output_path=path, output_table=table)
    if review_layer:
        out_payload["review_layer"] = review_layer["issue_layer"]
    if warnings:
        out_payload["warnings"] = warnings
    return out_payload


def _folder_datasets(folder: str, recursive: bool) -> tuple[list[tuple[str, str]], list[str]]:
    """Every vector dataset below a folder as (source, label), and the GeoPackages that cannot be read."""
    files: list[str] = []
    for base, dirs, names in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if recursive and not d.startswith(".") and d != "__pycache__")
        files += [os.path.join(base, n) for n in sorted(names)
                  if n.lower().endswith((".gpkg", ".shp", ".geojson", ".json", ".fgb")) and not n.startswith(".")]
    datasets, unreadable = [], []
    for path in files:
        label = os.path.relpath(path, folder)
        if not path.lower().endswith(".gpkg"):
            datasets.append((path, label))
            continue
        try:
            with closing(sqlite3.connect(to_sqlite_ro_uri(path), uri=True)) as con:
                tables = [r[0] for r in con.execute("SELECT table_name FROM gpkg_contents WHERE data_type='features' ORDER BY table_name")]
            datasets += [(f"{path}|layername={t}", f"{label}::{t}") for t in tables]
        except sqlite3.Error:
            unreadable.append(label)
    return datasets, unreadable


@export_tool
def _handle_geoqc_audit_folder(args: dict[str, Any], settings: SettingsStore) -> dict[str, Any]:
    from qgis.core import QgsVectorLayer

    raw_folder = str(args.get("folder_path") or "").strip()
    if raw_folder:
        folder_abs, matched_cf, err = resolve_in_connected_folders(raw_folder, require_write=False, settings=settings)
        if err:
            return tool_error(err, code="FOLDER_PERMISSION_DENIED")
    else:
        act = ConnectedFolderStore(settings).active_folders()
        if not act:
            return tool_error(
                "No Connected Folder is active. Enable a GIS folder in the Folders dialog first.",
                code="NO_ACTIVE_FOLDER",
            )
        matched_cf = act[0]
        folder_abs = matched_cf.path

    if not os.path.isdir(folder_abs):
        return tool_error(f"Folder '{folder_abs}' not found.", code="FOLDER_NOT_FOUND")

    max_datasets = args.get("max_datasets", 25)
    limit = args.get("max_features", _FOLDER_FEATURES)
    preset_key = normalize_preset_name(str(args.get("preset") or "auto"))
    report = _report_file(args, settings)
    _stop_if_cancelled()

    datasets, unreadable = _folder_datasets(folder_abs, arg_flag(args, "recursive", True))
    dataset_audits: list[dict[str, Any]] = []
    distinct_crs: list[str] = []
    opened = 0
    for uri, lbl in datasets:
        if len(dataset_audits) >= max_datasets:
            break
        opened += 1
        vl = QgsVectorLayer(uri, lbl, "ogr")
        try:
            if not vl.isValid():
                if not uri.lower().endswith(".json"):  # most .json files are no maps
                    unreadable.append(lbl)
            elif vl.isSpatial():
                aud = _audit_qgis_layer(vl, limit, preset_key, lbl)
                aud["issues"] = aud["issues"][:_FOLDER_REPORT_ROWS]
                dataset_audits.append(aud)
                if aud["crs"] not in distinct_crs:
                    distinct_crs.append(aud["crs"])
        finally:
            close_connections(vl)
            del vl
            release_qgis_handle()

    verdicts = [a["verdict"] for a in dataset_audits]
    crs_summary = {
        "folder": folder_abs,
        "connected_folder": matched_cf.label if matched_cf else "",
        "datasets_scanned": len(dataset_audits),
        "datasets_not_scanned": len(datasets) - opened,
        "distinct_crs": distinct_crs,
        "crs_consistent": len(distinct_crs) <= 1 and ("UNKNOWN" not in distinct_crs),
        "passed_datasets": verdicts.count("PASS"),
        "failed_datasets": verdicts.count("FAIL"),
        "partial_datasets": verdicts.count("PARTIAL"),
    }
    out: dict[str, Any] = {
        "status": "ok",
        "crs_and_gate_summary": crs_summary,
        "datasets": [
            {
                "dataset": a["layer"],
                "crs": a["crs"],
                "features": a["feature_count"],
                "quality_score": a["quality_score"],
                "verdict": a["verdict"],
                "total_issues": a["total_issues"],
                "issue_counts_by_code": a["issue_counts_by_code"],
                **({"partial_reasons": a["partial_reasons"]} if a.get("partial_reasons") else {}),
            }
            for a in dataset_audits
        ],
    }
    if unreadable:
        out["unreadable_files"] = unreadable[:50]
    if report:
        _save_report(report, render_geoqc_html_report(
            f"GeoQC Batch Report — {os.path.basename(folder_abs)}", dataset_audits, {**crs_summary, "unreadable_files": unreadable[:50]}))
        out["report_html_path"] = report
    return out


def register_geoqc_tools(registry: ToolRegistry, settings: SettingsStore) -> None:
    registry.register(ToolSpec(
        name="geoqc_audit_layer",
        category="geoqc",
        danger="read",
        dynamic_danger=lambda a: "write" if (arg_flag(a, "create_issue_layer") or a.get("report_html_path")) else "read",
        description=(
            "Run a comprehensive GeoQC Spatial Quality & Topology Audit on an active QGIS vector layer "
            "(or cross-layer pair) with size-normalized quality scoring (0-100), PASS/FAIL/PARTIAL gate, CRS/axis/datum "
            "checks, built-in Indonesian presets (`batas-administrasi`, `bidang-tanah`, `kawasan-hutan`, `jalan`, "
            "`konsesi-kawasan-hutan`), optional pinpointing `QC_Issues_<layer>` layer, and optional HTML report. "
            "Decide by `verdict`, not by `quality_score` alone. PARTIAL means that no error was found but not everything was "
            "checked: `partial_reasons` says what was left out, so never report it as passed. Sizes are in metres for "
            "every CRS. The issue layer has every issue, the reply only the first ones (the most serious). Preset "
            "thresholds are GeoQC defaults, not an official BIG/SNI compliance check."
        ),
        parameters={
            "type": "object",
            "properties": {
                "layer": {"type": "string", "description": "Target vector layer name or ID in QGIS project."},
                "preset": {
                    "type": "string",
                    "enum": ["auto", "batas-administrasi", "bidang-tanah", "kawasan-hutan", "jalan", "konsesi-kawasan-hutan"],
                    "description": "GeoQC rule preset ('auto' or one of the 5 Indonesian domain presets).",
                },
                "reference_layer": {
                    "type": "string",
                    "description": "Reference vector layer (required for `konsesi-kawasan-hutan`, e.g. forest estate layer).",
                },
                "create_issue_layer": {
                    "type": "boolean",
                    "description": "Add a styled `QC_Issues_<layer>` point layer pinpointing exact defect coordinates (default false).",
                },
                "issue_layer_name": {"type": "string", "description": "Optional custom name for the issue pin layer."},
                "report_html_path": {
                    "type": "string",
                    "description": "Optional output `.html` path inside a Read & Write Connected Folder. Only an older GeoQC report is written over.",
                },
                "max_features": {"type": "integer", "minimum": 100, "maximum": _MAX_AUDIT_FEATURES, "description": f"Max features to scan (default {_AUDIT_FEATURES}). When the layer has more, the verdict is at best PARTIAL."},
                "max_issues_returned": {"type": "integer", "minimum": 10, "maximum": 500, "description": "Issues listed in the reply (default 120); the counts always cover all of them."},
            },
            "required": ["layer"],
        },
        handler=lambda a: _handle_geoqc_audit_layer(a, settings),
    ))

    registry.register(ToolSpec(
        name="geoqc_repair_safely",
        category="geoqc",
        danger="write",
        dynamic_danger=overwrite_danger,
        description=(
            "Non-destructive GeoQC geometry, polygon-coverage, or road-network repair: NEVER mutates the source layer, "
            "creates `<layer>_geoqc_clean` with all features (and optional `.gpkg`), enforces Hausdorff `max_shape_shift` & area-delta "
            "safety rollback in every mode (also after overlap removal, gap filling and road snapping), flags ambiguous or rolled-back "
            "geometries in `QC_Review_<layer>` for human review, and returns before/after metrics. The column `geoqc_status` says "
            "what happened to each feature (unchanged, repaired, split, flagged). Tell the user about every entry in `warnings`."
        ),
        parameters={
            "type": "object",
            "properties": {
                "layer": {"type": "string", "description": "Source vector layer name or ID (never modified in place)."},
                "mode": {
                    "type": "string",
                    "enum": ["safe", "intrinsic", "coverage", "roads"],
                    "description": (
                        "'safe' (default: duplicate-vertex cleanup only, zero shape shift), "
                        "'intrinsic' (+ make_valid & sliver part drop with Hausdorff safety rollback), "
                        "'coverage' (+ deterministic polygon overlap erase & small enclosed gap fill), "
                        "'roads' (connect road ends that stop short of another road, and split roads at crossings and junctions; "
                        "every piece is a feature of its own, and flyovers are split too: check the review layer)."
                    ),
                },
                "duplicate_vertex_tolerance": {"type": "number", "minimum": 0.0, "description": "Vertex deduplication distance in metres (default 0.0 exact)."},
                "sliver_area_threshold": {"type": "number", "minimum": 0.0, "description": "Sub-part sliver area threshold in m² for intrinsic/coverage modes (default 1.0, 0 = keep all parts)."},
                "gap_area_threshold": {"type": "number", "minimum": 0.0, "description": "Maximum enclosed gap area in m² to fill in coverage mode (default 10.0, 0 = fill nothing)."},
                "max_shape_shift": {"type": "number", "minimum": 0.0, "description": "Maximum allowed Hausdorff shift in metres before reverting feature for human review (default 5.0, 0 = no shift allowed)."},
                "max_relative_area_change": {"type": "number", "minimum": 0.0, "maximum": 1.0, "description": "Max relative area delta ratio (default 0.05 = 5%, 0 = no change allowed)."},
                "road_snap_tolerance": {"type": "number", "minimum": 0.0, "description": "Endpoint snap tolerance in metres when mode='roads' (default 1.0, 0 = move nothing)."},
                "output_name": {"type": "string", "description": "Optional name for the repaired output layer; with `output_path` also the table name."},
                "output_path": {"type": "string", "description": "Optional `.gpkg` output path inside a Read & Write Connected Folder. Other tables in that file are kept."},
                "overwrite": {"type": "boolean", "description": "Replace a table of the same name in `output_path`. Only when the user asked for it (default false). The source table is never replaced."},
                "create_review_layer": {"type": "boolean", "description": "Create `QC_Review_<layer>` pin layer for features kept unchanged for human review (default true)."},
            },
            "required": ["layer"],
        },
        handler=lambda a: _handle_geoqc_repair_safely(a, settings),
    ))

    registry.register(ToolSpec(
        name="geoqc_audit_folder",
        category="geoqc",
        danger="read",
        dynamic_danger=lambda a: "write" if a.get("report_html_path") else "read",
        description=(
            "Batch GeoQC folder scanner across `.gpkg`, `.shp`, `.geojson`, and `.fgb` inside a Connected Folder: "
            "audits multi-dataset CRS/datum consistency, runs GeoQC quality scoring per layer, and optionally exports "
            "a standalone multi-layer HTML GeoQC Report. The verdict PARTIAL means that no error was found but not everything "
            "was checked. Also report `datasets_not_scanned` and `unreadable_files` to the user."
        ),
        parameters={
            "type": "object",
            "properties": {
                "folder_path": {"type": "string", "description": "Connected Folder label or path (defaults to first active Connected Folder)."},
                "preset": {
                    "type": "string",
                    "enum": ["auto", "batas-administrasi", "bidang-tanah", "kawasan-hutan", "jalan"],
                    "description": "GeoQC preset to evaluate across discovered datasets (default 'auto').",
                },
                "recursive": {"type": "boolean", "description": "Scan subfolders recursively (default true)."},
                "max_datasets": {"type": "integer", "minimum": 1, "maximum": 60, "description": "Maximum vector layers/tables to scan (default 25)."},
                "max_features": {"type": "integer", "minimum": 100, "maximum": _MAX_AUDIT_FEATURES, "description": f"Max features to scan in each dataset (default {_FOLDER_FEATURES})."},
                "report_html_path": {"type": "string", "description": "Optional `.html` report path inside a Read & Write Connected Folder. Only an older GeoQC report is written over."},
            },
        },
        handler=lambda a: _handle_geoqc_audit_folder(a, settings),
    ))
