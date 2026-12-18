# SPDX-License-Identifier: GPL-2.0-or-later
"""
QGIS Processing Framework Bridge (`native:`, `qgis:`, `gdal:`, `grass:`, `saga:`).
"""

from __future__ import annotations

import logging
import os
import re
import string
from collections.abc import Iterator
from typing import Any

from ..core.brand import PRODUCT, LOG_NAME, AI_USER
from ..core.approval import Notice
from ..core.compat import add_layer_cartographic, fast_feature_count, is_subpath, layer_file, layers_on_paths, norm_path_key, run_processing_safe
from ..core.connected_folders import ConnectedFolderStore
from ..core.connected_sources import ConnectedSourceStore
from ..core.path_guard import SOURCE_PARAM_TYPES, algorithm_parameters
from ..core.safe_export import ExportError, export_tool, gpkg_tables, quoted
from ..core.spatial_harness import resolve_qgis_layer
from ..core.tool_registry import ToolRegistry, ToolSpec, arg_flag, overwrite_danger, tool_error
from .browser_connection_tools import SQL_MUTATING_KEYWORDS_RE, is_readonly_sql_safe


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

    aid = str(args.get("algorithm") or "").strip()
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
                logging.getLogger(LOG_NAME).debug("Handled non-fatal fallback in %s:%d", __name__, 65)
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
    low = value.lower()
    return os.path.isfile(value) and not low.endswith(_NON_LAYER_SUFFIXES)


_DATABASE_TARGET_RE = re.compile(r"""^ogr:\s*dbname\s*=\s*(['"])(?P<path>.+?)\1\s*(?:table\s*=\s*"(?P<table>(?:[^"]|"")+)")?""", re.IGNORECASE)
_NEW_OUTPUT = ("Use a new file name, or TEMPORARY_OUTPUT and then `export_layer`, which can add a table to an existing GeoPackage. "
               "Pass overwrite=true only when the user wants this output replaced.")


def _check_destination(target: str, inputs: list[str], overwrite: bool) -> None:
    """Processing replaces an existing output without asking, and a whole GeoPackage for a single table."""
    database = _DATABASE_TARGET_RE.match(target)
    path = os.path.abspath(database.group("path") if database else target.split("|", 1)[0])
    table = ((database.group("table") or "").replace('""', '"') if database else "").lower()
    if not database and not os.path.exists(path) and not os.path.splitext(path)[1]:
        path += ".gpkg"  # the file type Processing uses when none is given
    if not os.path.isfile(path):
        return
    name = os.path.basename(path)
    tables = gpkg_tables(path)[0] if path.lower().endswith(".gpkg") else {}
    if database and table not in tables:
        return
    what = f"The table '{tables[table]}' in {name}" if database else name
    if not overwrite:
        raise ExportError(f"{what} already exists and would be replaced. Nothing was run.", "FILE_EXISTS", _NEW_OUTPUT)
    if not database and len(tables) > 1:
        raise ExportError(f"Replacing {name} would delete all its tables: {quoted(list(tables.values()))}. Nothing was run.", "FILE_EXISTS", _NEW_OUTPUT)
    users = [lyr.name() for lyr in layers_on_paths([path]) if not database or layer_file(lyr)[1].lower() in ("", table)]
    if users or any(norm_path_key(i) == norm_path_key(path) for i in inputs):
        used_by = f"the layer {quoted(users)}" if users else "this algorithm as input"
        raise ExportError(f"{what} is used by {used_by}, so it cannot be replaced. Nothing was run.", "FILE_IN_USE", _NEW_OUTPUT)


def _check_destinations(alg: Any, params: dict[str, Any], overwrite: bool) -> None:
    names = {d.name().lower(): d.type() for d in alg.destinationParameterDefinitions()}
    inputs = [v.split("|", 1)[0] for k, v in params.items() if isinstance(v, str) and k.lower() not in names]
    for key, value in params.items():
        target = value.get("sink") if isinstance(value, dict) else value
        if not isinstance(target, str) or names.get(key.lower(), "folderDestination") == "folderDestination":
            continue
        target = target.strip()
        if target and target.upper() != "TEMPORARY_OUTPUT" and not target.lower().startswith("memory:"):
            _check_destination(target, inputs, overwrite)


# These change existing data, run SQL in a database, start code or send files away: none has an output that could be checked
_DESTRUCTIVE = frozenset({
    "native:truncatetable", "native:definecurrentprojection", "native:zonalstatistics",
    "native:postgisexecutesql", "native:postgisexecuteandloadsql", "native:spatialiteexecutesql", "native:spatialiteexecutesqlregistered",
    "native:importintopostgis", "native:importintospatialite", "native:importintospatialiteregistered",
    "gdal:importvectorintopostgisdatabaseavailableconnections", "gdal:importvectorintopostgisdatabasenewconnection",
    "gdal:assignprojection", "gdal:rasterize_over", "gdal:rasterize_over_fixed_value",
    "native:advancedpythonfieldcalculator", "native:openurl", "native:fileuploader",
})


def _algorithm_id(args: dict[str, Any]) -> str:
    """Lower-case ID; QGIS itself also finds native algorithms under their old `qgis:` name."""
    return re.sub(r"^qgis:", "native:", str(args.get("algorithm") or "").strip().lower())


def _parameters(args: dict[str, Any]) -> dict[str, list[Any]]:
    """{upper-case name: every value given under that name}; QGIS uses only one spelling, so all of them are checked."""
    params: dict[str, list[Any]] = {}
    for name, value in dict(args.get("parameters") or {}).items():
        params.setdefault(str(name).upper(), []).append(value)
    return params


def _texts(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, (dict, list, tuple)):
        for item in value.values() if isinstance(value, dict) else value:
            yield from _texts(item)


def _processing_danger(args: dict[str, Any]) -> str:
    algorithm = _algorithm_id(args)
    if algorithm.startswith("gdal:"):  # `-sql` with such a statement changes the input, also in a tool that only shows information
        params = _parameters(args)
        if any(SQL_MUTATING_KEYWORDS_RE.search(text) for name in ("SQL", "EXTRA", "OPTIONS") for text in _texts(params.get(name))):
            return "destructive"
    return "destructive" if algorithm in _DESTRUCTIVE else overwrite_danger(args)


# Write into the database of a QGIS connection, named in DATABASE; the second only loads when its SQL only reads
_INTO_CONNECTION = {
    "native:postgisexecutesql": "postgres", "native:postgisexecuteandloadsql": "postgres", "native:importintopostgis": "postgres",
    "gdal:importvectorintopostgisdatabaseavailableconnections": "postgres",
    "native:spatialiteexecutesqlregistered": "spatialite", "native:importintospatialiteregistered": "spatialite",
}
_LOADS_WHEN_READING = frozenset({"native:postgisexecuteandloadsql"})
# Write into a file, given in this parameter as a path or a layer
_INTO_FILE = {"native:spatialiteexecutesql": "DATABASE", "native:importintospatialite": "DATABASE", "native:truncatetable": "INPUT"}
_DBNAME_RE = re.compile(r"""dbname\s*=\s*(['"])(?P<path>.+?)\1""", re.IGNORECASE)


def _read_only_target(args: dict[str, Any]) -> dict[str, Any] | None:
    """Refuses, before anybody is asked, SQL or an import into a connection or Connected Folder the user set to Read-Only."""
    algorithm = _algorithm_id(args)
    params = _parameters(args)
    if algorithm in _LOADS_WHEN_READING and is_readonly_sql_safe("\n".join(_texts(params.get("SQL"))))[0]:
        return None
    if algorithm in _INTO_CONNECTION:
        for name in _texts(params.get("DATABASE")):
            problem = _connection_problem(name.strip(), _INTO_CONNECTION[algorithm])
            if problem:
                return _read_only_error(problem)
        return None
    key = _INTO_FILE.get(algorithm)
    if key is None and algorithm.startswith("gdal:") and any(
            SQL_MUTATING_KEYWORDS_RE.search(text) for name in ("SQL", "EXTRA", "OPTIONS") for text in _texts(params.get(name))):
        key = "INPUT"  # `-sql "DELETE ..."` changes the input file
    for value in _texts(params.get(key)) if key else ():
        problem = _file_problem(_file_of(value))
        if problem:
            return _read_only_error(problem)
    return None


def _read_only_error(problem: str) -> dict[str, Any]:
    return tool_error(f"{problem} Nothing was run.", code="READ_ONLY_TARGET",
                      suggestion="Write the result to a new file or table instead, or ask the user to make the target Read & Write "
                                 f"with Data Connections or Connected Folders in the {PRODUCT} panel.")


def _connection_problem(name: str, provider: str) -> str:
    entries = [e for e in ConnectedSourceStore().list_merged_connections() if e.provider == provider and e.name == name]
    if any(e.enabled and e.writable and e.supports_write for e in entries):
        return ""
    state = "Read-Only" if any(e.enabled for e in entries) else "not Active"
    return f"The {provider} connection '{name}' is {state} for {AI_USER} in {PRODUCT}."


def _file_of(value: str) -> str:
    layer = resolve_qgis_layer(value)
    if layer is not None:
        return layer_file(layer)[0]
    match = _DBNAME_RE.search(value)
    return (match.group("path") if match else value.split("|", 1)[0]).strip()


def _file_problem(path: str) -> str:
    if not path:
        return ""
    folders = [f for f in ConnectedFolderStore().active_folders() if is_subpath(path, f.path)]
    folder = max(folders, key=lambda f: len(norm_path_key(f.path)), default=None)
    if folder is not None and not folder.writable:
        return f"{os.path.basename(path)} is in the Connected Folder '{folder.label}', which is Read-Only."
    for entry in ConnectedSourceStore().list_merged_connections():
        match = _DBNAME_RE.search(entry.endpoint_summary)
        entry_path = (match.group("path") if match else entry.endpoint_summary.split("|", 1)[0]).strip()
        if (entry.provider in ("ogr", "spatialite") and entry.enabled and not entry.writable and entry_path
                and norm_path_key(entry_path) == norm_path_key(path)):
            return f"{os.path.basename(path)} belongs to the connection '{entry.name}', which is Read-Only."
    return ""


# Algorithms of these providers work inside QGIS. All others start a program, often through a batch file or shell script
_INSIDE_QGIS = ("native", "qgis", "3d", "pdal", "model", "project", "script")
# These GDAL programs get each text as it is. The others are batch files on Windows
_STARTED_DIRECTLY = frozenset("""
    gdal gdal_contour gdal_grid gdal_rasterize gdal_translate gdal_viewshed gdaladdo gdalbuildvrt gdaldem gdalinfo gdaltindex gdalwarp
    nearblack ogr2ogr ogrinfo
""".split())
_NEXT_COMMAND_RE = re.compile(r"[&|;<>`\r\n]|\$\(")  # in a batch file or script these start another command or write to a file
_IN_QUOTES_TOO_RE = re.compile(r"[`\r\n]|\$\(|%.+%")  # quotes do not help against these
# GDAL options with a second formula, with a file that holds more options, or with the place of code to load
_CODE_OPTION_RE = re.compile(r"(?:^|[\s|])(?:--ca|@)|--optfile|--config[\s=]+\S*(?:python|path|file|extension)", re.IGNORECASE)
# gdal_calc runs its formula as Python; with these names and no quotes it can only calculate
_FORMULA_RE = re.compile(r"[\w \t.,()+\-*/%<>=!~]*")
_FORMULA_NAMES = frozenset(string.ascii_letters) | frozenset("""
    numpy np where abs absolute fabs sqrt square exp log log2 log10 power mod sign round around rint floor ceil trunc clip
    sin cos tan arcsin arccos arctan arctan2 degrees radians pi maximum minimum fmax fmin isnan isinf isfinite nan inf nan_to_num
    logical_and logical_or logical_not logical_xor greater greater_equal less less_equal equal not_equal add subtract multiply divide
    astype float int bool uint8 int8 uint16 int16 uint32 int32 float32 float64 and or not
""".split())


def _is_started_directly(algorithm: str) -> bool:
    from qgis.core import QgsApplication

    try:
        program = str(QgsApplication.processingRegistry().algorithmById(algorithm).commandName())
    except Exception as exc:
        logging.getLogger(LOG_NAME).debug("Could not find the program of %s: %s", algorithm, exc)
        return False
    return not program or program.split()[0] in _STARTED_DIRECTLY


def _can_hold_command(text: str, in_quotes: bool) -> bool:
    if not _NEXT_COMMAND_RE.search(text):
        return False
    outside = " ".join(text.split('"')[1::2])  # each " in a quoted text ends the quotes or starts them again
    return not in_quotes or bool(_NEXT_COMMAND_RE.search(outside) or _IN_QUOTES_TOO_RE.search(text))


def _other_commands(algorithm: str, params: dict[str, list[Any]]) -> list[str]:
    """Texts that could run code or start another program, because QGIS puts them into a command line or script as they are."""
    provider = algorithm.partition(":")[0].lower()
    if provider in _INSIDE_QGIS:
        return []
    is_gdal = provider == "gdal"
    is_one_argument = is_gdal and _is_started_directly(algorithm)
    kinds = algorithm_parameters(algorithm)
    found = []
    for name, value in params.items():
        kind, is_destination = kinds.get(name.lower(), ("", False))
        is_source = kind in SOURCE_PARAM_TYPES
        for text in _texts(value):
            layer = resolve_qgis_layer(text) if is_source else None
            if layer is not None:
                text = layer.source() if layer_file(layer)[0] else ""  # other layers are saved to a temporary file first
            if provider.startswith("grass"):
                in_quotes = is_source or kind == "string" or (is_destination and kind != "folderdestination")
            else:
                in_quotes = (is_source or is_destination) and " " in text and not text.startswith("-")
            # "a.gpkg|layername=b" and "A=1|B=2" are split by QGIS
            checked = text.replace("|", "") if is_source or name in ("OPTIONS", "CREATION_OPTIONS") else text
            if (is_gdal and _CODE_OPTION_RE.search(text.replace('"', ""))) or (not is_one_argument and _can_hold_command(checked, in_quotes)):
                found.append(text)
    return found


def _is_plain_formula(formula: str) -> bool:
    return bool(_FORMULA_RE.fullmatch(formula)) and set(re.findall(r"(?<!\w)[^\W\d]\w*", formula)) <= _FORMULA_NAMES


def _shown(text: str) -> str:
    """The text for a question to the user: it has to fit on the screen, and the user must see when it was shortened."""
    plain = re.sub(r"\s*\n\s*\n", "\n", text.strip())
    start = "\n".join(plain[:1500].split("\n")[:25])
    return plain if start == plain else f"{start} ... and {len(plain) - len(start)} more characters"


def _processing_notices(args: dict[str, Any]) -> list[Notice]:
    """Code of the AI runs, and files are opened or sent away, only after the user has seen it, in every mode."""
    algorithm = _algorithm_id(args)
    params = _parameters(args)

    def given(*names: str) -> str:
        return "\n".join(text for name in names for text in _texts(params.get(name)))

    if algorithm == "native:advancedpythonfieldcalculator":
        return [Notice(f"This runs Python code written by the AI:\n{_shown(given('GLOBAL', 'FORMULA'))}")]
    if algorithm == "native:openurl":
        return [Notice(f"This opens a file or address with the program set for it on this computer: {_shown(given('URL'))}")]
    if algorithm == "native:fileuploader":
        return [Notice(f"This sends the file {_shown(given('FILE'))} to {_shown(given('URL'))}")]
    notices = []
    if algorithm == "gdal:rastercalculator":
        formula = given("FORMULA")
        params.pop("FORMULA", None)
        if not _is_plain_formula(formula):
            notices.append(Notice(f"GDAL runs this formula as Python code:\n{_shown(formula)}"))
    commands = "\n".join(_other_commands(str(args.get("algorithm")).strip(), params))
    if commands:
        notices.append(Notice(f"This text can run code, start another program or write to a file on this computer:\n{_shown(commands)}"))
    return notices


@export_tool
def _run_processing(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import QgsMapLayer, QgsProject, QgsRasterLayer, QgsVectorLayer

    aid = str(args.get("algorithm") or "").strip()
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
    _check_destinations(alg, resolved_params, arg_flag(args, "overwrite"))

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
        dynamic_danger=_processing_danger,
        notices=_processing_notices,
        precheck=_read_only_target,
        description=f"Execute a QGIS Processing algorithm on project layers (guarded automatically by {PRODUCT}'s Geodesic CRS, Disjoint BBox, and Anti-MAUP Pre-Flight Harness).",
        parameters={
            "type": "object",
            "properties": {
                "algorithm": {"type": "string", "description": "Algorithm ID (e.g. 'native:clip', 'native:buffer')."},
                "parameters": {"type": "object", "description": "Dictionary of Processing parameters (use 'TEMPORARY_OUTPUT' or 'memory:' for temporary outputs)."},
                "output_name": {"type": "string", "description": "Optional clean layer name for the resulting layer in QGIS."},
                "add_to_project": {"type": "boolean", "description": "Add output layer to the QGIS canvas (default true)."},
                "overwrite": {"type": "boolean", "description": "Replace an existing output file or table (default false). Only when the user asked for it; a GeoPackage with several tables is never replaced."},
            },
            "required": ["algorithm", "parameters"],
        },
        handler=_run_processing,
    ))
