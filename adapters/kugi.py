# SPDX-License-Identifier: GPL-2.0-or-later
"""
Built-in adapter for the KUGI plugin (standardizes Indonesian geospatial data to the KUGI catalog).

Imports nothing from QGIS or KUGI at module level so it can be tested without QGIS. KUGI modules
are imported in `register` with `importlib.import_module`, and every attribute used is checked
before any tool is registered.
"""
from __future__ import annotations

import importlib
import os
import re
from typing import Any, Callable

from ..core.tool_registry import tool_error

PLUGIN_ID = "kugi"
TESTED_VERSIONS = ("1.1.1",)

NETWORK_NOTE = ("First use of a feature code downloads it from the KUGI service; "
                "QGIS may pause for a few seconds.")

_SHP_EXTS = (".shp", ".shx", ".dbf", ".prj", ".cpg")
_DEFINITION_MAX = 200
_DOMAIN_MAX = 30
_SAMPLE_IDS_MAX = 20
_ISSUES_PER_LEVEL_MAX = 50
_LIST_MAX = 50
_MODES = ("source", "constant", "empty")
_CODE_RE = re.compile(r"[A-Z0-9]{2,32}")
_WINDOWS_INVALID = frozenset('<>:"|?*')

_REQUIRED = {
    "kugi_api": ("KugiApiError", "index_features", "fetch_categories",
                 "fetch_feature_types", "fetch_schema"),
    "mapping": ("MappingState", "AUTO_FIELDS"),
    "builder": ("build_memory_layer", "write_outputs", "build_empty_layer"),
    "validator": ("validate", "summarize"),
}
_STATE_METHODS = ("compute_fill_counts", "auto_match", "assign", "set_constant", "clear",
                  "add_extra", "validate", "is_locked", "source_field_names",
                  "unmapped_sources")

_settings: Any = None


def set_settings(settings: Any) -> None:
    """Settings store used by `export` to resolve Connected Folders."""
    global _settings
    _settings = settings


# ------------------------------------------------------------------ pure helpers
def planned_output_files(folder: str, basename: str, formats: list, write_qml: bool) -> list:
    """Every file KUGI `write_outputs` may create for these arguments, in write order."""
    paths = []
    if "shp" in formats:
        paths.extend(os.path.join(folder, basename + ext) for ext in _SHP_EXTS)
    if write_qml and ("shp" in formats or "gpkg" in formats):
        paths.append(os.path.join(folder, basename + ".qml"))
    if "gpkg" in formats:
        paths.append(os.path.join(folder, basename + ".gpkg"))
    return paths


def existing_outputs(paths: list, exists: Callable[[str], bool] = os.path.exists) -> list:
    return [p for p in paths if exists(p)]


def export_danger(args: dict) -> str:
    return "destructive" if args.get("overwrite") is True else "write"


def standardize_danger(args: dict) -> str:
    """dry_run=true only proposes a mapping: nothing is added to the project."""
    return "read" if args.get("dry_run") is True else "write"


def normalize_code(code: Any) -> str:
    """KUGI feature code in canonical form, or "" when it is not a plausible code.

    KUGI puts the code unescaped into a URL and a cache key, so only [A-Z0-9]{2,32} passes
    (real codes look like BA02020040).
    """
    text = str(code if code is not None else "").strip().upper()
    return text if _CODE_RE.fullmatch(text) else ""


def basename_problem(basename: str) -> str:
    """Why `basename` is not a safe plain file name ("" when it is)."""
    if (not basename or basename in (".", "..") or "/" in basename or "\\" in basename
            or os.path.basename(basename) != basename):
        return "basename must be a plain file name without folders or extension."
    bad = sorted({ch for ch in basename if ch in _WINDOWS_INVALID or ord(ch) < 32})
    if bad:
        return ("basename must not contain " + " ".join(repr(ch) for ch in bad)
                + " (not allowed in Windows file names).")
    return ""


def field_action(field: str, spec: dict, locked: set, auto: set) -> tuple:
    """Decide what to do with one requested KUGI field mapping.

    Returns (action, issue): action is the mode to apply ("source", "constant", "empty") or
    "ignore"; issue is a message for mapping_issues ("" when nothing to report). Ignored fields
    keep KUGI's default.
    """
    mode = spec.get("mode")
    if field in locked:
        return "ignore", (f"{field} is locked by KUGI and filled automatically; "
                          f"the '{mode}' mapping was ignored.")
    if mode == "empty" and field in auto:
        return "ignore", f"{field} is auto-filled by KUGI; request ignored."
    return mode, ""


def _clip(text: Any, limit: int) -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[:limit - 3] + "..."


# ------------------------------------------------------------------ registration
def _load(package_name: str) -> dict:
    mods = {}
    for mod_name, attrs in _REQUIRED.items():
        module = importlib.import_module(f"{package_name}.{mod_name}")
        for attr in attrs:
            if getattr(module, attr, None) is None:
                raise ImportError(f"KUGI adapter: missing {mod_name}.{attr}")
        mods[mod_name] = module
    state_cls = mods["mapping"].MappingState
    for method in _STATE_METHODS:
        if not callable(getattr(state_cls, method, None)):
            raise ImportError(f"KUGI adapter: missing mapping.MappingState.{method}")
    return mods


def register(api: Any, package_name: str) -> None:
    mods = _load(package_name)
    tools = _KugiTools(mods)
    layer_prop = {"type": "string", "description": "Layer name or ID in the QGIS project."}
    code_prop = {"type": "string", "description": "KUGI feature code, e.g. from search_catalog."}
    shp_prop = {"type": "boolean", "default": True,
                "description": "Apply Shapefile limits (10-character field names). Default true."}

    api.register_tool(
        name="search_catalog",
        description=("Search the KUGI feature catalog by keyword or code (matches code, type name, "
                     "aliases and category). Returns feature codes to use with get_schema. "
                     + NETWORK_NOTE),
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keyword or code, e.g. 'jalan'."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
            },
            "required": ["query"],
        },
        handler=tools.search_catalog,
    )
    api.register_tool(
        name="get_schema",
        description=("KUGI schema of one feature code: geometry, scale and attributes with type, "
                     "definition and domain values (first 30). " + NETWORK_NOTE),
        parameters={"type": "object", "properties": {"code": code_prop}, "required": ["code"]},
        handler=tools.get_schema,
    )
    api.register_tool(
        name="validate_layer",
        description=("Check a layer against a KUGI schema (missing fields, geometry, domains, "
                     "OBJECTID, FCODE). Issues are grouped by level with up to 20 sample feature "
                     "IDs each. " + NETWORK_NOTE),
        parameters={
            "type": "object",
            "properties": {"layer": layer_prop, "code": code_prop, "shapefile_target": shp_prop},
            "required": ["layer", "code"],
        },
        handler=tools.validate_layer,
    )
    api.register_tool(
        name="standardize_layer",
        description=("Map a layer onto a KUGI schema and add the result as a new memory layer. "
                     "Fields are auto-matched by name; 'mapping' overrides them per KUGI field. "
                     "Call with dry_run=true first and show the proposed mapping to the user. "
                     + NETWORK_NOTE),
        parameters={
            "type": "object",
            "properties": {
                "layer": layer_prop,
                "code": code_prop,
                "mapping": {
                    "type": "object",
                    "description": ("{KUGI_FIELD: {mode: source|constant|empty, source: "
                                    "<layer field>, constant: <value>}}"),
                },
                "extras": {"type": "array", "items": {"type": "string"},
                           "description": "Source fields kept as extra columns."},
                "shapefile_target": shp_prop,
                "dry_run": {"type": "boolean", "default": False,
                            "description": "Only return the proposed mapping and its issues."},
            },
            "required": ["layer", "code"],
        },
        handler=tools.standardize_layer,
        danger="write",
        dynamic_danger=standardize_danger,
    )
    api.register_tool(
        name="export",
        description=("Write a layer to Shapefile and/or GeoPackage with a KUGI .qml style, inside a "
                     "Read & Write Connected Folder. Refuses to replace existing files unless "
                     "overwrite=true."),
        parameters={
            "type": "object",
            "properties": {
                "layer": layer_prop,
                "folder": {"type": "string",
                           "description": "Connected Folder path or label (Read & Write)."},
                "basename": {"type": "string", "description": "File name without extension."},
                "formats": {"type": "array", "items": {"type": "string", "enum": ["shp", "gpkg"]},
                            "default": ["gpkg"]},
                "write_qml": {"type": "boolean", "default": True},
                "overwrite": {"type": "boolean", "default": False},
            },
            "required": ["layer", "folder", "basename"],
        },
        handler=tools.export,
        danger="write",
        dynamic_danger=export_danger,
    )
    api.register_tool(
        name="create_template",
        description=("Create an empty memory layer with the KUGI structure, domain dropdowns and "
                     "FCODE default for one feature code. Save it with export. " + NETWORK_NOTE),
        parameters={
            "type": "object",
            "properties": {
                "code": code_prop,
                "crs": {"type": "string", "description": "e.g. EPSG:4326. Default: project CRS."},
            },
            "required": ["code"],
        },
        handler=tools.create_template,
        danger="write",
    )


# ------------------------------------------------------------------ handlers
def _layer_ref(layer: Any) -> dict:
    return {"name": layer.name(), "id": layer.id()}


class _KugiTools:
    def __init__(self, mods: dict) -> None:
        self.api = mods["kugi_api"]
        self.mapping = mods["mapping"]
        self.builder = mods["builder"]
        self.validator = mods["validator"]

    # helpers -----------------------------------------------------------------
    def _api_error(self, exc: Exception) -> dict:
        return tool_error(str(exc), code="KUGI_API_ERROR",
                          suggestion="Check the feature code with search_catalog, or the network.")

    def _layer(self, ref: Any):
        from ..core.spatial_harness import resolve_qgis_layer
        layer = resolve_qgis_layer(ref)
        if layer is None:
            return None, tool_error(f"Layer '{ref}' not found. Call `list_layers` for valid names.",
                                    code="LAYER_NOT_FOUND")
        if not hasattr(layer, "fields") or not hasattr(layer, "getFeatures"):
            return None, tool_error(f"Layer '{ref}' is not a vector layer.", code="BAD_ARGUMENT")
        return layer, None

    def _schema(self, code: Any):
        clean = normalize_code(code)
        if not clean:
            return None, tool_error(
                "code must be a KUGI feature code: 2-32 letters A-Z or digits, e.g. BA02020040.",
                code="BAD_ARGUMENT", suggestion="Find valid codes with search_catalog.")
        try:
            return self.api.fetch_schema(clean), None
        except self.api.KugiApiError as exc:
            return None, self._api_error(exc)

    # tools -------------------------------------------------------------------
    def search_catalog(self, args: dict) -> dict:
        needle = str(args["query"]).strip().casefold()
        limit = args.get("limit", 20)
        try:
            refs = self.api.index_features()
            source = "index"
            if not refs:
                source = "categories"
                refs = []
                for cat in self.api.fetch_categories():
                    if needle in (cat.name or "").casefold():
                        for ref in self.api.fetch_feature_types(cat.id):
                            ref.category = ref.category or cat.name
                            refs.append(ref)
        except self.api.KugiApiError as exc:
            return self._api_error(exc)

        ranked = []
        for ref in refs:
            fields = (ref.type_name, ref.code, ref.aliases, ref.category)
            for rank, text in enumerate(fields):
                if needle in (text or "").casefold():
                    ranked.append((rank, ref))
                    break
        ranked.sort(key=lambda item: item[0])
        out = {
            "query": args["query"],
            "total": len(ranked),
            "results": [{"code": r.code, "type_name": r.type_name, "category": r.category,
                         "definition": _clip(r.definition, _DEFINITION_MAX)}
                        for _, r in ranked[:limit]],
        }
        if source == "categories":
            out["note"] = ("KUGI catalog index is not built, so only category names were searched. "
                           "Build the index in the KUGI plugin settings for a full search.")
        return out

    def get_schema(self, args: dict) -> dict:
        schema, err = self._schema(args["code"])
        if err:
            return err
        return {
            "code": schema.code,
            "type_name": schema.type_name,
            "geometry": schema.geometry_token,
            "scale": schema.scale_label,
            "attributes": [
                {"name": a.name, "value_type": a.value_type, "definition": a.definition,
                 "domain": [list(pair) for pair in a.domain[:_DOMAIN_MAX]],
                 "domain_total": len(a.domain)}
                for a in schema.attributes
            ],
        }

    def validate_layer(self, args: dict) -> dict:
        layer, err = self._layer(args["layer"])
        if err:
            return err
        schema, err = self._schema(args["code"])
        if err:
            return err
        issues = self.validator.validate(layer, schema, args.get("shapefile_target", True))
        out = {"layer": _layer_ref(layer), "code": schema.code,
               "summary": self.validator.summarize(issues)}
        out.update(self._group_issues(issues))
        return out

    def _group_issues(self, issues: list) -> dict:
        grouped: dict = {}
        for issue in issues:
            bucket = grouped.setdefault(issue.level, [])
            if len(bucket) < _ISSUES_PER_LEVEL_MAX:
                bucket.append({"level": issue.level, "field": issue.field,
                               "message": issue.message, "affected": len(issue.feature_ids),
                               "sample_ids": list(issue.feature_ids[:_SAMPLE_IDS_MAX])})
        return {"issues": grouped}

    def standardize_layer(self, args: dict) -> dict:
        layer, err = self._layer(args["layer"])
        if err:
            return err
        schema, err = self._schema(args["code"])
        if err:
            return err

        state = self.mapping.MappingState(schema, layer.fields())
        state.shapefile_target = args.get("shapefile_target", True)
        available = state.source_field_names()
        mapping_arg = args.get("mapping") or {}
        extras = args.get("extras") or []

        unknown = sorted(f for f in mapping_arg if f not in state.mapping)
        if unknown:
            return tool_error(f"Unknown KUGI fields in mapping: {', '.join(unknown)}",
                              code="BAD_ARGUMENT", suggestion="Use field names from get_schema.")
        for field, spec in mapping_arg.items():
            spec = spec if isinstance(spec, dict) else {}
            mode = spec.get("mode")
            if mode not in _MODES:
                return tool_error(f"mapping.{field}.mode must be one of {', '.join(_MODES)}",
                                  code="BAD_ARGUMENT")
            if mode == "source" and spec.get("source") not in available:
                return tool_error(
                    f"mapping.{field}.source: '{spec.get('source')}' is not a field of layer "
                    f"'{layer.name()}'", code="BAD_ARGUMENT",
                    available=available[:_LIST_MAX])
            if mode == "constant" and not isinstance(spec.get("constant"), str):
                return tool_error(f"mapping.{field}.constant: required string for mode 'constant'",
                                  code="BAD_ARGUMENT")
        bad_extras = [e for e in extras if e not in available]
        if bad_extras:
            return tool_error(f"extras: not fields of layer '{layer.name()}': "
                              f"{', '.join(str(e) for e in bad_extras)}",
                              code="BAD_ARGUMENT", available=available[:_LIST_MAX])

        state.compute_fill_counts(layer)
        state.auto_match()
        locked = {f for f in state.mapping if state.is_locked(f)}
        auto = set(self.mapping.AUTO_FIELDS)
        ignored = []
        for field, spec in mapping_arg.items():
            action, issue = field_action(field, spec, locked, auto)
            if action == "ignore":
                ignored.append({"level": "warning", "target": field, "message": issue})
            elif action == "source":
                state.assign(field, spec["source"])
            elif action == "constant":
                state.set_constant(field, spec["constant"])
            else:
                state.clear(field)
        for extra in extras:
            state.add_extra(extra)

        mapping_issues = [{"level": i.level, "target": i.target, "message": i.message}
                          for i in state.validate()]
        mapping_issues.extend(ignored)

        if args.get("dry_run") is True:
            return {
                "dry_run": True,
                "layer": _layer_ref(layer),
                "code": schema.code,
                "type_name": schema.type_name,
                "mapping": {name: self._describe(state, name, spec)
                            for name, spec in state.mapping.items()},
                "extras": [{"source": e.source, "output": e.output} for e in state.extras],
                "unmapped_sources": state.unmapped_sources()[:_LIST_MAX],
                "mapping_issues": mapping_issues,
            }

        result = self.builder.build_memory_layer(state, layer)
        if not result.ok or result.layer is None:
            return tool_error("KUGI could not build the standardized layer.",
                              code="KUGI_BUILD_FAILED", messages=result.messages[:_LIST_MAX])
        from qgis.core import QgsProject
        QgsProject.instance().addMapLayer(result.layer)
        qc = self.validator.validate(result.layer, schema, state.shapefile_target)
        return {
            "output_layer": _layer_ref(result.layer),
            "messages": result.messages[:_LIST_MAX],
            "mapping_issues": mapping_issues,
            "qc_summary": self.validator.summarize(qc),
        }

    @staticmethod
    def _describe(state: Any, name: str, spec: Any) -> dict:
        item = {"mode": spec.mode}
        if spec.mode == "source":
            item["source"] = spec.source
        elif spec.mode == "constant":
            item["constant"] = spec.constant
        item["auto_matched"] = name in state.auto_matched
        return item

    def export(self, args: dict) -> dict:
        layer, err = self._layer(args["layer"])
        if err:
            return err
        basename = str(args["basename"]).strip()
        problem = basename_problem(basename)
        if problem:
            return tool_error(problem, code="BAD_ARGUMENT")
        from ..core.connected_folders import resolve_in_connected_folders
        folder, _cf, path_err = resolve_in_connected_folders(
            args["folder"], require_write=True, settings=_settings)
        if path_err:
            return tool_error(path_err, code="PATH_NOT_ALLOWED")

        formats = []
        for fmt in args.get("formats") or ["gpkg"]:
            if fmt not in formats:
                formats.append(fmt)
        write_qml = args.get("write_qml", True)
        overwrite = args.get("overwrite") is True

        existing = existing_outputs(planned_output_files(folder, basename, formats, write_qml))
        if existing and not overwrite:
            return tool_error(
                f"{len(existing)} output file(s) already exist in {folder}.", code="FILE_EXISTS",
                suggestion="Ask the user, then call again with overwrite=true, or choose another basename",
                files=existing)

        result = self.builder.write_outputs(layer, folder, basename, formats, write_qml)
        if not result.ok:
            return tool_error("KUGI could not write the output files.", code="EXPORT_FAILED",
                              messages=result.messages[:_LIST_MAX])
        out = {"layer": _layer_ref(layer), "written": list(result.written),
               "messages": result.messages[:_LIST_MAX]}
        if existing:
            out["overwritten"] = existing
        return out

    def create_template(self, args: dict) -> dict:
        from qgis.core import QgsCoordinateReferenceSystem, QgsFields, QgsProject
        crs_text = str(args.get("crs") or "").strip()
        if crs_text:
            crs = QgsCoordinateReferenceSystem(crs_text)
            if not crs.isValid():
                return tool_error(f"crs '{crs_text}' is not a valid CRS.", code="BAD_ARGUMENT",
                                  suggestion="Use an authority ID such as EPSG:4326.")
        else:
            crs = QgsProject.instance().crs()
        schema, err = self._schema(args["code"])
        if err:
            return err
        state = self.mapping.MappingState(schema, QgsFields())
        result = self.builder.build_empty_layer(state, crs)
        if not result.ok or result.layer is None:
            return tool_error("KUGI could not build the template layer.",
                              code="KUGI_BUILD_FAILED", messages=result.messages[:_LIST_MAX])
        QgsProject.instance().addMapLayer(result.layer)
        return {
            "output_layer": _layer_ref(result.layer),
            "code": schema.code,
            "geometry": schema.geometry_token,
            "crs": result.layer.crs().authid(),
            "field_count": len(result.layer.fields()),
        }
