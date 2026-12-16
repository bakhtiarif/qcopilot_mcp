# SPDX-License-Identifier: GPL-2.0-or-later
"""
QGIS Processing Framework Bridge (`native:`, `qgis:`, `gdal:`, `grass:`, `saga:`).
"""

from __future__ import annotations

import logging

from typing import Any

from ..core.compat import add_layer_cartographic, fast_feature_count, run_processing_safe
from ..core.spatial_harness import resolve_qgis_layer
from ..core.tool_registry import ToolRegistry, ToolSpec, tool_error


def _list_algorithms(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import QgsApplication

    q = str(args.get("query") or "").strip().lower()
    prov_filter = str(args.get("provider") or "").strip().lower()
    limit = max(1, min(60, int(args.get("limit") or 25)))

    reg = QgsApplication.processingRegistry()
    matches: list[dict[str, Any]] = []
    for alg in reg.algorithms():
        aid = alg.id()
        if prov_filter and alg.provider().id().lower() != prov_filter:
            continue
        hay = f"{aid} {alg.displayName()} {alg.group()} {alg.shortDescription()}".lower()
        if not q or all(w in hay for w in q.split()):
            matches.append({
                "id": aid,
                "name": alg.displayName(),
                "group": alg.group(),
                "provider": alg.provider().id(),
                "summary": alg.shortDescription() or "",
            })
            if len(matches) >= limit:
                break
    return {"count": len(matches), "algorithms": matches}


def _get_algorithm_help(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import QgsApplication

    aid = str(args.get("algorithm") or args.get("algorithm_id") or "").strip()
    alg = QgsApplication.processingRegistry().algorithmById(aid)
    if alg is None:
        return tool_error(f"Algorithm '{aid}' not found. Call `list_algorithms` to search valid IDs.")

    params_out: list[dict[str, Any]] = []
    for p in alg.parameterDefinitions():
        row: dict[str, Any] = {
            "name": p.name(),
            "description": p.description(),
            "type": p.type(),
            "default": p.defaultValue(),
            "optional": bool(p.flags() & _flag_optional(p)),
        }
        if hasattr(p, "options"):
            try:
                opts = list(p.options() or [])
                if opts:
                    row["enum_options"] = [{"index": i, "label": str(o)} for i, o in enumerate(opts)]
            except Exception:
                logging.getLogger("q_copilot_mcp").debug("Handled non-fatal fallback in %s:%d", __name__, 65)
        params_out.append(row)

    outputs_out = [{"name": o.name(), "description": o.description(), "type": o.type()} for o in alg.outputDefinitions()]
    return {
        "id": alg.id(),
        "display_name": alg.displayName(),
        "group": alg.group(),
        "short_description": alg.shortDescription() or alg.shortHelpString()[:1200],
        "parameters": params_out,
        "outputs": outputs_out,
    }


_NON_LAYER_SUFFIXES = (".html", ".htm", ".txt", ".csv", ".pdf", ".svg", ".png", ".jpg", ".json", ".log", ".xml", ".qml")


def _flag_optional(param: Any) -> Any:
    """`FlagOptional` across QGIS 3 (QgsProcessingParameterDefinition.FlagOptional) and QGIS 4 (Qgis.ProcessingParameterFlag.Optional)."""
    flag_enum = getattr(param, "Flag", None)
    if flag_enum is not None and hasattr(flag_enum, "FlagOptional"):
        return flag_enum.FlagOptional
    from qgis.core import Qgis
    return Qgis.ProcessingParameterFlag.Optional


def _looks_like_layer_file(value: str) -> bool:
    """True for output paths that can be opened as a map layer (skips reports, folders and plain files)."""
    import os
    low = value.lower()
    return os.path.isfile(value) and not low.endswith(_NON_LAYER_SUFFIXES)


def _run_processing(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import QgsMapLayer, QgsProject, QgsRasterLayer, QgsVectorLayer

    aid = str(args.get("algorithm") or args.get("algorithm_id") or "").strip()
    raw_params = dict(args.get("parameters") or {})
    add_to_project = bool(args.get("add_to_project", True))
    output_name = str(args.get("output_name") or "").strip()
    proj = QgsProject.instance()

    # Resolve layer name references in parameters cleanly
    resolved_params: dict[str, Any] = {}
    for k, v in raw_params.items():
        if isinstance(v, str) and k.upper() in ("INPUT", "OVERLAY", "JOIN", "INTERSECT", "CLIP", "MASK", "LAYERS", "TARGET"):
            lyr = resolve_qgis_layer(v)
            resolved_params[k] = lyr if lyr is not None else v
        elif isinstance(v, list) and k.upper() == "LAYERS":
            resolved_params[k] = [resolve_qgis_layer(x) or x for x in v]
        else:
            resolved_params[k] = v

    from qgis.core import QgsApplication

    alg = QgsApplication.processingRegistry().algorithmById(aid)
    if alg is None:
        return tool_error(f"Algorithm '{aid}' not found. Call `list_algorithms` to search valid IDs.", code="PROCESSING_FAILED")
    given = {k.lower() for k in resolved_params}
    for dest in alg.destinationParameterDefinitions():
        # Every required output gets a temporary destination, whatever its name (`OUTPUT`, GRASS `output`, `OUTPUT_HTML_FILE`, ...)
        optional = bool(dest.flags() & _flag_optional(dest))
        primary = dest.name().lower() == "output"  # the main result is produced even when the algorithm marks it optional
        if dest.name().lower() not in given and (primary or not optional):
            resolved_params[dest.name()] = "TEMPORARY_OUTPUT"
    dest_names = {d.name() for d in alg.destinationParameterDefinitions()}

    try:
        res = run_processing_safe(aid, resolved_params, project=proj)
    except Exception as exc:
        return tool_error(
            f"Processing `{aid}` failed: {exc}",
            code="PROCESSING_FAILED",
            suggestion=f"Call `get_algorithm_help(algorithm='{aid}')` to verify parameter names, CRS, and enum indices.",
        )

    added_layers: list[dict[str, Any]] = []
    clean_outputs: dict[str, Any] = {}

    for out_k, out_v in (res or {}).items():
        if isinstance(out_v, QgsMapLayer):
            if output_name and out_k == "OUTPUT":
                out_v.setName(output_name)
            if add_to_project:
                add_layer_cartographic(proj, out_v)
            added_layers.append({
                "name": out_v.name(),
                "id": out_v.id(),
                "crs": out_v.crs().authid(),
                "features": fast_feature_count(out_v),
            })
            clean_outputs[out_k] = out_v.name()
        elif isinstance(out_v, str) and add_to_project and out_k in dest_names and _looks_like_layer_file(out_v):
            base = output_name if (output_name and out_k.upper() == "OUTPUT") else f"{aid.split(':')[-1]}_{out_k.lower()}"
            lyr_loaded = QgsVectorLayer(out_v, base, "ogr")
            if not lyr_loaded.isValid():
                lyr_loaded = QgsRasterLayer(out_v, base, "gdal")
            if lyr_loaded.isValid():
                add_layer_cartographic(proj, lyr_loaded)
                added_layers.append({
                    "name": lyr_loaded.name(),
                    "id": lyr_loaded.id(),
                    "crs": lyr_loaded.crs().authid(),
                    "features": fast_feature_count(lyr_loaded),
                })
            clean_outputs[out_k] = out_v
        else:
            clean_outputs[out_k] = out_v

    out_payload: dict[str, Any] = {"status": "ok", "algorithm": aid, "outputs": clean_outputs, "added_layers": added_layers}
    if added_layers:
        out_payload["output_layer_id"] = added_layers[0]["id"]
        out_payload["output_layer"] = added_layers[0]["name"]
    return out_payload


def register_processing_tools(registry: ToolRegistry) -> None:
    registry.register(ToolSpec(
        name="list_algorithms",
        category="processing",
        danger="read",
        description="Search 1,000+ QGIS Processing geoprocessing algorithms (`native:`, `qgis:`, `gdal:`, `grass:`, `saga:`) by keyword.",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search keywords (e.g. 'buffer', 'clip', 'slope', 'voronoi', 'watershed')."},
                "provider": {"type": "string", "description": "Optional provider filter ('native', 'qgis', 'gdal', 'grass7', 'saga')."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 60, "description": "Max results (default 25)."},
            },
        },
        handler=_list_algorithms,
    ))
    registry.register(ToolSpec(
        name="get_algorithm_help",
        category="processing",
        danger="read",
        description="Read exact input/output parameter definitions, types, defaults, and integer enum options for a QGIS Processing algorithm before calling `run_processing`.",
        parameters={
            "type": "object",
            "properties": {"algorithm": {"type": "string", "description": "Exact algorithm ID (e.g. 'native:buffer', 'gdal:slope')."}},
            "required": ["algorithm"],
        },
        handler=_get_algorithm_help,
    ))
    registry.register(ToolSpec(
        name="run_processing",
        category="processing",
        danger="write",
        description="Execute a QGIS Processing algorithm on project layers (guarded automatically by Q-Copilot MCP's Geodesic CRS, Disjoint BBox, and Anti-MAUP Pre-Flight Harness).",
        parameters={
            "type": "object",
            "properties": {
                "algorithm": {"type": "string", "description": "Algorithm ID (e.g. 'native:clip', 'native:buffer')."},
                "parameters": {"type": "object", "description": "Dictionary of Processing parameters (use 'TEMPORARY_OUTPUT' or 'memory:' for temporary outputs)."},
                "output_name": {"type": "string", "description": "Optional clean layer name for the resulting layer in QGIS."},
                "add_to_project": {"type": "boolean", "description": "Add output layer to the QGIS canvas (default true)."},
            },
            "required": ["algorithm", "parameters"],
        },
        handler=_run_processing,
    ))
