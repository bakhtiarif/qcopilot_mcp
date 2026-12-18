# SPDX-License-Identifier: GPL-2.0-or-later
"""
Human-readable process labels for tool calls (`humanize_tool_call`, `scrub_process_label`), shown in the
Q-Copilot MCP panel log and approval dialogs, and the effort step budgets used by the spatial macro tools.
"""

from __future__ import annotations

import os
import re
from typing import Any


EFFORT_STEP_LIMITS: dict[str, int] = {
    "low": 6,
    "medium": 14,
    "high": 28,
    "max": 45,
}

EFFORT_TASK_BATCH_LIMITS: dict[str, int] = {
    "low": 2,
    "medium": 5,
    "high": 8,
    "max": 12,
}


def get_step_budget(effort: str) -> int:
    """Returns maximum substantive tool-execution steps allowed for a single turn under `effort`."""
    return EFFORT_STEP_LIMITS.get(str(effort or "medium").strip().lower(), 14)


def get_task_batch_limit(effort: str) -> int:
    """Returns recommended maximum distinct GIS tasks per turn under `effort`."""
    return EFFORT_TASK_BATCH_LIMITS.get(str(effort or "medium").strip().lower(), 5)


# Decorative emojis in narrative prose (keeps clean technical symbols)
_DECORATIVE_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001F6FF"
    "\U0001F700-\U0001F77F"
    "\U0001F780-\U0001F7FF"
    "\U0001F800-\U0001F8FF"
    "\U0001F900-\U0001F9FF"
    "\U0001FA00-\U0001FAFF"
    "\u2728\u2B50\U0001F680\U0001F4CA\U0001F4CC\U0001F4A1\U0001F389"
    "]+",
    flags=re.UNICODE,
)

# Awkward literal Indonesian GIS/IT translationese -> natural QGIS practitioner terms (`bahasa-gis-it`)
_TRANSLATIONESE_FIXES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bberkas\s+bentuk\b", re.IGNORECASE), "Shapefile"),
    (re.compile(r"\bberkas\b", re.IGNORECASE), "file"),
    (re.compile(r"\blapisan\s+tumpang\s+susun\b", re.IGNORECASE), "layer overlay"),
    (re.compile(r"\blapisan\s+vektor\b", re.IGNORECASE), "vector layer"),
    (re.compile(r"\blapisan\s+raster\b", re.IGNORECASE), "raster layer"),
    (re.compile(r"\blapisan\b", re.IGNORECASE), "layer"),
    (re.compile(r"(\b\d[\d.,]*\s+)fitur\b", re.IGNORECASE), r"\1feature"),
    (re.compile(r"\bfitur\s+(spasial|vektor|poligon|polygon|titik|point|garis|line|terpilih|valid|invalid|kosong|geometri)\b", re.IGNORECASE), r"feature \1"),
    (re.compile(r"\b(jumlah|memilih|menyeleksi|seleksi|daftar)\s+fitur\b", re.IGNORECASE), r"\1 feature"),
    (re.compile(r"\b(?:zona|area)\s+penyangga\b", re.IGNORECASE), "buffer"),
    (re.compile(r"\bpenyangga\s+(?:teks|label|halo)\b", re.IGNORECASE), "halo buffer"),
    (re.compile(r"\bpenyangga\s+spasial\b", re.IGNORECASE), "buffer"),
    (re.compile(r"\bkanvas\s+peta\b", re.IGNORECASE), "map canvas"),
    (re.compile(r"\bkanvas\s+qgis\b", re.IGNORECASE), "map canvas QGIS"),
    (re.compile(r"\bsegarkan\s+(?:kanvas|peta|tampilan)\b", re.IGNORECASE), "refresh map canvas"),
    (re.compile(r"\bmenyegarkan\b", re.IGNORECASE), "me-refresh"),
    (re.compile(r"\btata\s+letak\s+cetak\b", re.IGNORECASE), "Print Layout"),
    (re.compile(r"\btata\s+letak\s+peta\b", re.IGNORECASE), "layout peta"),
    (re.compile(r"\bbilah\s+skala\b", re.IGNORECASE), "scale bar"),
    (re.compile(r"\bkotak\s+pembatas\b", re.IGNORECASE), "bounding box"),
    (re.compile(r"\bjangkauan\s+(?:spasial|layer|peta|kanvas|map\s+canvas)\b", re.IGNORECASE), "extent"),
    (re.compile(r"\btabel\s+atribut\b", re.IGNORECASE), "attribute table"),
    (re.compile(r"\b(?:ruas|bidang)\s+(?:atribut|data)\b", re.IGNORECASE), "field"),
    (re.compile(r"\bberdasarkan\s+bidang\b", re.IGNORECASE), "berdasarkan field"),
    (re.compile(r"\bpeta\s+dasar\b", re.IGNORECASE), "basemap"),
    (re.compile(r"\bbasis\s+data\b", re.IGNORECASE), "database"),
    (re.compile(r"\bsambungan\s+(?:data|database|basis\s+data|postgis|postgres|qgis|wfs|wms|ows)\b", re.IGNORECASE), "koneksi data"),
    (re.compile(r"\bpada\s+sambungan\b", re.IGNORECASE), "pada koneksi"),
    (re.compile(r"\bkueri\b", re.IGNORECASE), "query"),
    (re.compile(r"\btembolok\b", re.IGNORECASE), "cache"),
    (re.compile(r"\btumpang\s+susun\b", re.IGNORECASE), "overlay"),
    (re.compile(r"\bpenggabungan\s+spasial\b", re.IGNORECASE), "spatial join"),
    (re.compile(r"\bpelabelan\b", re.IGNORECASE), "label"),
    (re.compile(r"\bmemotong\s+(?:layer|vector\s+layer)\b", re.IGNORECASE), "Clip layer"),
    (re.compile(r"\bmelarutkan\s+(?:poligon|polygon|feature|layer)\b", re.IGNORECASE), "Dissolve layer"),
    (re.compile(r"\bpelarutan\b", re.IGNORECASE), "dissolve"),
    (re.compile(r"\bmemproyeksikan\s+ulang\b", re.IGNORECASE), "Reproject"),
    (re.compile(r"\bdiproyeksikan\s+ulang\b", re.IGNORECASE), "di-reproject"),
    (re.compile(r"\bproyeksi\s+ulang\b", re.IGNORECASE), "reproject"),
    (re.compile(r"\bsistem\s+referensi\s+koordinat\b", re.IGNORECASE), "CRS"),
)

_ROBOTIC_STEP_PREFIX_RE = re.compile(
    r"^(?:"
    r"(?:mengeksekusi|menjalankan)\s+(?:kode|skrip|script)\s+(?:pyqgis|python)\s+(?:untuk|guna)\s+|"
    r"(?:mengeksekusi|menjalankan)\s+algoritma\s+(?:processing\s+)?(?:qgis\s+)?(?:untuk|guna)\s+|"
    r"(?:executing|running)\s+(?:pyqgis|python)\s+(?:code|script)\s+to\s+|"
    r"(?:executing|running)\s+(?:qgis\s+)?processing\s+algorithm\s+to\s+|"
    r"(?:ejecutando|exécutant|ausführen)[^:,-]{0,35}\s+(?:para|pour|um)\s+"
    r")",
    re.IGNORECASE,
)


def scrub_process_label(label: str) -> str:
    """
    Cleans any LLM-supplied or comment-extracted process label so non-English phrases
    never read like robotic code logs or stiff literal GIS translations.
    """
    txt = " ".join(str(label or "").strip().strip("\"'`").split())
    if not txt:
        return ""
    txt = _DECORATIVE_EMOJI_RE.sub("", txt).strip()
    txt = _ROBOTIC_STEP_PREFIX_RE.sub("", txt).strip()
    for rx_tr, repl in _TRANSLATIONESE_FIXES:
        txt = rx_tr.sub(repl, txt)
    txt = txt.rstrip(".;:")
    if txt:
        txt = txt[0].upper() + txt[1:]
    if len(txt) > 92:
        txt = txt[:91].rstrip() + "…"
    return txt


# A path, not a web address or a name with a slash in it such as "RTRW 2020/2040"
_FILE_PATH_RE = re.compile(r"(?!(?:https?|postgresql)://)(?:(?:[A-Z]:|\.{0,2}[\\/]|~).*|.*[\\/].*\.\w{2,8}(?:\|.*)?)", re.DOTALL | re.IGNORECASE)


def _short_name(val: Any, max_len: int = 34) -> str:
    s = str(val or "").strip()
    if not s:
        return ""
    if ("/" in s or "\\" in s) and _FILE_PATH_RE.fullmatch(s):
        base = os.path.basename(s.rstrip("/\\"))
        if base:
            s = base
    if "|layername=" in s:
        s = s.split("|layername=", 1)[-1].split("|", 1)[0]
    return (s[: max_len - 1] + "…") if len(s) > max_len else s


def _humanize_processing_alg(alg_id: str, params: dict[str, Any], out_name: str) -> str:
    aid = str(alg_id or "").strip().lower()
    short_alg = aid.split(":", 1)[-1] if ":" in aid else aid
    inp = _short_name(params.get("INPUT") or (params.get("LAYERS")[0] if isinstance(params.get("LAYERS"), list) and params.get("LAYERS") else ""))
    ovl = _short_name(params.get("OVERLAY") or params.get("CLIP") or params.get("JOIN") or params.get("INTERSECT") or params.get("MASK"))
    tcrs = _short_name(params.get("TARGET_CRS"), 18)

    if short_alg in ("clip", "cliprasterbymasklayer"):
        if inp and ovl:
            return f"Clipping {inp} with {ovl}"
        return f"Clipping layer {inp or out_name}".strip()
    if "buffer" in short_alg:
        dist = params.get("DISTANCE")
        d_str = f" ({dist} m)" if isinstance(dist, (int, float)) else ""
        return f"Buffering layer {inp}{d_str}".strip()
    if "dissolve" in short_alg:
        fld = params.get("FIELD")
        f_str = ", ".join(str(x) for x in fld[:3]) if isinstance(fld, list) and fld else str(fld or "")
        if f_str:
            return f"Dissolving {inp} by {f_str}"
        return f"Dissolving polygons on {inp}".strip()
    if short_alg in ("intersection", "union", "difference", "symmetricaldifference"):
        op_lbl = short_alg.replace("symmetricaldifference", "symmetrical difference")
        if inp and ovl:
            return f"Running {op_lbl} between {inp} and {ovl}"
        return f"Running {op_lbl} on {inp}".strip()
    if short_alg in ("reprojectlayer", "warpreproject"):
        if inp and tcrs:
            return f"Reprojecting {inp} to {tcrs}"
        return f"Reprojecting layer {inp}".strip()
    if "fixgeometries" in short_alg:
        return f"Repairing invalid geometries on {inp}".strip()
    if "joinattributesbylocation" in short_alg:
        if inp and ovl:
            return f"Spatial-joining attributes from {ovl} to {inp}"
        return f"Running spatial join on {inp}".strip()
    if "mergevectorlayers" in short_alg:
        lyrs = params.get("LAYERS")
        n_l = len(lyrs) if isinstance(lyrs, list) else 0
        cnt = f" {n_l}" if n_l else ""
        return f"Merging{cnt} vector layers"
    if "refactorfields" in short_alg or "renamefield" in short_alg:
        return f"Harmonizing field schema on {inp}".strip()
    if "zonalstatistics" in short_alg:
        return f"Computing zonal statistics on {inp}".strip()
    if short_alg in ("slope", "hillshade", "aspect", "contour"):
        return f"Computing terrain {short_alg} from {inp}".strip()

    clean_name = short_alg.replace("_", " ").strip() or alg_id
    if inp:
        return f"Running {clean_name} on {inp}"
    return f"Running {clean_name}"


def humanize_tool_call(tool_name: str, args: dict[str, Any] | None = None) -> str:
    """
    Converts any technical tool call (`tool_name` + `args`) into a natural, non-stiff
    GIS practitioner sentence. Prioritizes an LLM-provided `step_label` (scrubbed of
    stiff literal translationese) and falls back to deterministic 47-tool mapping.
    """
    a = args if isinstance(args, dict) else {}
    tname = str(tool_name or "tool").strip()

    raw_step_lbl = str(a.get("step_label") or "").strip()
    if raw_step_lbl and raw_step_lbl.lower().replace(" ", "_") != tname.lower():
        cleaned = scrub_process_label(raw_step_lbl)
        if len(cleaned) >= 4:
            return cleaned

    lyr = _short_name(a.get("layer") or a.get("target_layer") or a.get("source_layer"))
    fld = _short_name(a.get("field") or a.get("field_or_expression"), 26)
    conn = _short_name(a.get("connection"), 28)
    fpath = _short_name(a.get("output_path") or a.get("file_path") or a.get("source_path") or a.get("folder_path") or a.get("path") or a.get("uri"))

    if tname == "run_processing":
        params = a.get("parameters") if isinstance(a.get("parameters"), dict) else {}
        return _humanize_processing_alg(str(a.get("algorithm") or ""), params, str(a.get("output_name") or ""))

    if tname == "call_plugin_tool":
        tool = _short_name(a.get("tool"), 60)
        return f"Call plugin tool {tool}"
    if tname == "trigger_plugin_action":
        path = str(a.get("id") or "").partition(":")[2].strip()[:80]
        return f"Open plugin menu {path}"

    if tname == "open_data_catalog":
        return "Reading the open data catalog"
    if tname == "load_open_dataset":
        src = _short_name(a.get("source"), 30)
        return f"Loading open dataset {src}"
    if tname == "identify_at_point":
        return "Identify Features at a point"
    if tname == "measure":
        return "Measure Area" if str(a.get("mode")) == "area" else "Measure Line"
    if tname == "set_raster_style":
        return f"Raster Symbology: {lyr or 'active layer'}"
    if tname == "manage_layer_style":
        act = str(a.get("action") or "").lower()
        return f"Layer Style ({act}) on {lyr or 'active layer'}"
    if tname == "run_pyqgis":
        purpose = _short_name(a.get("purpose"), 80)
        return f"Python Console: {purpose}" if purpose else "Opening PyQGIS code in the Python Console"
    if tname == "get_user_context":
        return "Reading active layer, selection and map view"
    if tname == "set_map_view":
        zm = str(a.get("zoom") or "").lower()
        if zm:
            return f"Map Canvas: Zoom {zm.title()}"
        sc = a.get("scale")
        return f"Map Canvas: scale 1:{sc}" if sc else "Navigating the Map Canvas"
    if tname == "edit_features":
        act = str(a.get("action") or "edit").lower()
        verb_en = {"add": "Adding", "update": "Updating", "delete": "Deleting"}.get(act, "Editing")
        return f"{verb_en} features on {lyr or 'active layer'}"
    if tname == "manage_layer_editing":
        act = str(a.get("action") or "status").lower()
        en = {"start": "Toggle Editing", "save": "Save Layer Edits", "rollback": "Rollback Edits", "status": "Checking pending edits"}.get(act, act)
        return f"{en} ({lyr or 'active layer'})"
    if tname == "calculate_field":
        return f"Field Calculator: {fld or 'field'} on {lyr or 'active layer'}"
    if tname == "manage_fields":
        act = str(a.get("action") or "").lower()
        return f"Fields: {act} on {lyr or 'active layer'}"
    if tname == "set_layer_properties":
        return f"Layer Properties: {lyr or 'active layer'}"
    if tname == "save_project":
        return f"Save Project As {fpath}" if fpath else "Save Project"
    if tname == "open_project":
        return f"Open Project {fpath}"
    if tname == "new_project":
        return "New Project"
    if tname == "set_project_crs":
        crs = _short_name(a.get("crs"), 20)
        return f"Project CRS: {crs}"
    if tname == "get_project_context":
        return "Reading active QGIS project context"
    if tname == "list_layers":
        return "Listing layers in project"
    if tname == "get_layer_info":
        return f"Inspecting schema & CRS of {lyr}" if lyr else "Inspecting layer metadata"
    if tname == "get_features":
        return f"Reading attribute rows from {lyr}" if lyr else "Reading attribute table rows"
    if tname == "get_field_statistics":
        if lyr and fld:
            return f"Computing statistics for {fld} on {lyr}"
        return f"Computing field statistics {fld or lyr}".strip()
    if tname == "evaluate_expression":
        return f"Evaluating expression on {lyr}" if lyr else "Evaluating QGIS expression"
    if tname == "select_features":
        if a.get("clear"):
            return f"Clearing selection on {lyr}" if lyr else "Clearing feature selection"
        return f"Selecting features on {lyr}" if lyr else "Selecting matching features"
    if tname == "zoom_to_layer":
        return f"Zooming map canvas to {lyr}" if lyr else "Zooming map canvas"
    if tname == "set_layer_visibility":
        vis = bool(a.get("visible", True))
        return f"{'Showing' if vis else 'Hiding'} layer {lyr}".strip()
    if tname == "manage_layer_tree":
        return f"Removing layer {lyr} from the project" if a.get("action") == "remove_layer" else "Organizing layers & groups in Layer Panel"
    if tname == "manage_bookmarks_and_themes":
        return "Managing spatial bookmarks & map themes"
    if tname == "add_data":
        nm = _short_name(a.get("name")) or fpath or "data"
        return f"Loading layer {nm} into project"
    if tname == "add_basemap_xyz":
        bm = _short_name(a.get("name") or a.get("preset") or "XYZ")
        return f"Adding {bm} basemap"
    if tname == "export_layer":
        return f"Exporting layer {lyr} to {fpath}".strip()
    if tname == "plan_spatial_workflow":
        return "Validating spatial overlap, CRS & workflow plan"
    if tname == "prepare_clean_layer":
        tcrs = _short_name(a.get("target_crs"), 16)
        crs_s = f" → {tcrs}" if (tcrs and tcrs.lower() != "auto") else ""
        return f"Cleaning geometry & reprojecting {lyr}{crs_s}".strip()
    if tname == "spatial_aggregate_smart":
        mode = str(a.get("mode") or "spatial_join").lower()
        jlyr = _short_name(a.get("join_layer"))
        if mode == "dissolve":
            return f"Dissolving & aggregating {lyr}".strip()
        if lyr and jlyr:
            return f"Spatial-joining {jlyr} into {lyr}"
        return f"Running smart spatial join on {lyr}".strip()
    if tname == "apply_cartographic_theme":
        sch = str(a.get("scheme") or "thematic")
        if lyr and fld:
            return f"Applying {sch} symbology on {lyr} ({fld})"
        return f"Applying cartographic theme to {lyr}".strip()
    if tname == "export_ogc_geopackage_bundle":
        return f"Exporting OGC GeoPackage bundle {fpath}".strip()
    if tname == "audit_cartography_and_quality":
        return "Auditing map legibility, z-order & geometry quality"
    if tname == "geoqc_audit_layer":
        pr_s = _short_name(a.get("preset"), 24)
        pr_tag = f" (preset {pr_s})" if (pr_s and pr_s.lower() != "auto") else ""
        if lyr:
            return f"Running GeoQC audit on {lyr}{pr_tag}"
        return f"Running GeoQC layer audit{pr_tag}"
    if tname == "geoqc_repair_safely":
        rm = str(a.get("mode") or "safe").lower()
        if rm == "roads":
            return f"Repairing road network connectivity on {lyr}".strip()
        return f"Safely repairing geometry on {lyr}".strip()
    if tname == "geoqc_audit_folder":
        return f"Scanning folder GeoQC quality & CRS consistency {fpath}".strip()
    if tname == "set_layer_style":
        return f"Styling layer {lyr}".strip()
    if tname == "set_layer_labels":
        if lyr and fld:
            return f"Configuring {fld} labels on {lyr}"
        return f"Configuring labels on {lyr}".strip()
    if tname == "render_map":
        lnm = _short_name(a.get("layout_name"))
        if lnm:
            return f"Rendering Print Layout {lnm}"
        return "Rendering current map canvas preview"
    if tname == "list_layouts":
        return "Checking project Print Layouts"
    if tname == "create_print_layout":
        ttl = _short_name(a.get("title") or a.get("name") or "Map")
        return f"Creating Print Layout '{ttl}'"
    if tname == "export_layout":
        lnm = _short_name(a.get("layout_name"))
        return f"Exporting Print Layout {lnm} to {fpath}".strip()
    if tname == "configure_3d_tiles":
        nm = _short_name(a.get("name") or "3D Tiles")
        return f"Configuring 3D Tiles scene {nm}"
    if tname == "list_algorithms":
        q = _short_name(a.get("query"), 24)
        return f"Searching QGIS algorithms for '{q}'" if q else "Searching QGIS Processing algorithms"
    if tname == "get_algorithm_help":
        alg = _short_name(a.get("algorithm"), 30)
        return f"Reading parameters for {alg}".strip()
    if tname == "workspace_list_folder":
        return f"Listing workspace folder {fpath}".strip()
    if tname == "workspace_read_file":
        return f"Reading workspace file {fpath}".strip()
    if tname == "workspace_search_text":
        q = _short_name(a.get("query"), 26)
        return f"Searching workspace files for '{q}'"
    if tname == "workspace_write_file":
        return f"Writing workspace file {fpath}".strip()
    if tname == "workspace_manage_files":
        act = str(a.get("action") or "file").lower()
        return f"Managing workspace file ({act})"
    if tname == "workspace_load_to_canvas":
        return f"Loading {fpath} onto map canvas".strip()
    if tname == "workspace_export_to_folder":
        return f"Exporting layers to workspace ({fpath})".strip()
    if tname == "connection_list_sources":
        return "Checking active QGIS Browser connections"
    if tname == "connection_inspect_catalog":
        return f"Inspecting catalog on connection {conn}".strip()
    if tname == "connection_load_to_canvas":
        tbl = _short_name(a.get("output_name") or a.get("layer_or_table"))
        if tbl and conn:
            return f"Loading {tbl} from {conn}"
        return f"Loading layer from {conn or tbl}".strip()
    if tname == "connection_query_or_write":
        act = str(a.get("action") or "query").lower()
        if act in ("import_layer", "write_layer") or a.get("target_table"):
            tt = _short_name(a.get("target_table"))
            return f"Importing layer to table {tt} on {conn}".strip()
        return f"Running SQL query on {conn or 'database'}"
    if tname == "fetch_osm_overpass":
        tv = _short_name(a.get("tag_value") or a.get("tag_key") or "OSM", 22)
        return f"Fetching OpenStreetMap features ({tv})"
    if tname == "search_stac_catalog":
        col = _short_name(a.get("collection") or "STAC", 24)
        return f"Searching STAC satellite catalog ({col})"
    if tname == "geocode":
        q = _short_name(a.get("query"), 28)
        return f"Geocoding '{q}'"
    if tname == "reverse_geocode":
        return "Reverse-geocoding coordinates"

    pretty = tname.replace("_", " ").strip()
    return f"Running {pretty}"
