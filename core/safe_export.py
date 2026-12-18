# SPDX-License-Identifier: GPL-2.0-or-later
"""
Vector exports shared by all export tools.

Everything is checked before the first byte is written, the data goes to a temporary file next to the target first,
and only the requested table or file is replaced - and only when the caller passes overwrite=True. Other tables of a
GeoPackage are never touched.
"""

from __future__ import annotations

import functools
import logging
import os
import re
import sqlite3
import uuid
from collections.abc import Callable, Collection
from contextlib import closing
from typing import Any

from .brand import LOG_NAME
from .compat import (
    close_connections,
    detach_layers,
    is_run_cancelled,
    is_vector_layer,
    layer_file,
    layers_on_paths,
    norm_path_key,
    reattach_canvas_layers,
    release_qgis_handle,
    to_sqlite_ro_uri,
    unsaved_edits,
)
from .safe_files import HalfDoneError, dataset_files, in_geodatabase, swap_files, work_folder
from .spatial_harness import resolve_qgis_layer
from .tool_registry import tool_error

_LOG = logging.getLogger(LOG_NAME)

FILE_DRIVERS = {
    ".gpkg": "GPKG",
    ".geojson": "GeoJSON",
    ".json": "GeoJSON",
    ".shp": "ESRI Shapefile",
    ".fgb": "FlatGeobuf",
    ".csv": "CSV",
    ".kml": "KML",
    ".xlsx": "XLSX",
}
_ASK_FIRST = "Ask the user, then use another name or pass overwrite=true to replace only what is named here."


class ExportError(Exception):
    """An export that was refused or failed, with the error code for the tool's answer."""

    def __init__(self, message: str, code: str = "EXPORT_FAILED", suggestion: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.suggestion = suggestion


def export_tool(handler: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """Turns the errors of an export into the answer of the tool."""

    @functools.wraps(handler)
    def run(*args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            return handler(*args, **kwargs)
        except ExportError as exc:
            return tool_error(str(exc), code=exc.code, suggestion=exc.suggestion)
        except OSError as exc:
            return tool_error(f"Export failed: {exc}", code="EXPORT_FAILED")

    return run


def quoted(names: Collection[str], limit: int = 10) -> str:
    """'a', 'b' and 3 more"""
    listed = ", ".join(f"'{n}'" for n in list(names)[:limit])
    return f"{listed} and {len(names) - limit} more" if len(names) > limit else listed


def refuse_unsaved(layers: list[Any]) -> None:
    names = unsaved_edits(layers)
    if names:
        raise ExportError(
            f"Layer {quoted(names)} has unsaved edits in the data that would be replaced. Nothing was changed.",
            "UNSAVED_EDITS", "Ask the user to save or discard these edits first.")


# ---------------------------------------------------------------- what to export, and as what


def layer_refs(value: Any) -> list[str]:
    values = [value] if isinstance(value, str) else (value or [])
    return [str(v).strip() for v in values if str(v).strip()]


def vector_layers(refs: list[str], selected_only: bool = False) -> list[Any]:
    """The layers with these names or IDs, or all vector layers. One wrong name stops the whole export."""
    from qgis.core import QgsProject

    if not refs:
        layers = [lyr for lyr in QgsProject.instance().mapLayers().values() if is_vector_layer(lyr) and lyr.isValid()]
        if not layers:
            raise ExportError("The project has no vector layer to export.", "LAYER_NOT_FOUND")
        if selected_only:
            layers = [lyr for lyr in layers if lyr.selectedFeatureCount()]
            if not layers:
                raise ExportError("No layer has selected features.", "EMPTY_SELECTION")
        return layers
    layers, wrong = [], []
    for ref in refs:
        layer = resolve_qgis_layer(ref)
        if layer is None or not is_vector_layer(layer) or not layer.isValid():
            wrong.append(ref)
        elif layer not in layers:
            layers.append(layer)
    if wrong:
        raise ExportError(f"No readable vector layer named {quoted(wrong)}. Nothing was exported.", "LAYER_NOT_FOUND",
                          "Use `get_project_context` for the exact layer names.")
    empty = [lyr.name() for lyr in layers if not lyr.selectedFeatureCount()] if selected_only else []
    if empty:
        raise ExportError(f"No features are selected in {quoted(empty)}.", "EMPTY_SELECTION")
    return layers


def file_extension(path: str) -> str:
    """'.gpkg' for 'a.gpkg', but '' for a name such as 'parcels v1.2'."""
    ext = os.path.splitext(path)[1].lower()
    return ext if re.fullmatch(r"\.[a-z][a-z0-9]{1,7}", ext) else ""


def check_file_type(ext: str, wanted: str = "") -> None:
    """Refuses file types that cannot be written, and a `format` that contradicts the file name."""
    for e in (ext, wanted):
        if e and e not in FILE_DRIVERS:
            raise ExportError(f"Unsupported file type '{e}'. Use one of: {', '.join(FILE_DRIVERS)}.", "UNSUPPORTED_FORMAT")
    if ext and wanted and FILE_DRIVERS[ext] != FILE_DRIVERS[wanted]:
        raise ExportError(f"The file name ends in '{ext}' but the format is '{wanted}'.", "UNSUPPORTED_FORMAT",
                          "Leave out `format`: the file name decides.")


def _refuse_geodatabase(path: str) -> None:
    if in_geodatabase(path):
        raise ExportError("An Esri File Geodatabase (.gdb) cannot be written. Nothing was exported.", "UNSUPPORTED_FORMAT",
                          "Export to a .gpkg file instead.")


def output_crs(text: Any, layers: list[Any], ext: str) -> Any:
    """The CRS to convert to, or None to keep the CRS of each layer."""
    from qgis.core import QgsCoordinateReferenceSystem

    wanted = str(text or "").strip()
    crs = QgsCoordinateReferenceSystem(f"EPSG:{wanted}" if wanted.isdigit() else wanted) if wanted else None
    if crs is not None and not crs.isValid():
        raise ExportError(f"Unknown target CRS '{wanted}'. Use a code such as 'EPSG:32748'.", "INVALID_CRS")
    if ext == ".kml":
        wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
        if crs is not None and crs != wgs84:
            raise ExportError("KML files always use EPSG:4326. Leave out `target_crs`.", "INVALID_CRS")
        crs = wgs84
    no_crs = [lyr.name() for lyr in layers if lyr.isSpatial() and not lyr.crs().isValid()] if crs is not None else []
    if no_crs:
        raise ExportError(f"Layer {quoted(no_crs)} has no CRS, so it cannot be converted to {crs.authid()}.", "INVALID_CRS",
                          "Set the CRS of the layer first.")
    return crs


def unique_names(names: list[str], blocked: Collection[str] = (), avoid: Collection[str] = ()) -> list[str]:
    """
    Numbers repeated names ('zone', 'zone_2'), ignoring upper and lower case. `blocked` names are never used,
    `avoid` names not for a numbered copy (both in lower case).
    """
    used: set[str] = set()
    out = []
    for name in names:
        new, n = name, 1
        while new.lower() in used or new.lower() in blocked or (n > 1 and new.lower() in avoid):
            n += 1
            new = f"{name}_{n}"
        used.add(new.lower())
        out.append(new)
    return out


def file_notes(ext: str) -> list[str]:
    return ["This file type holds attributes only; the geometry is not included."] if ext in (".csv", ".xlsx") else []


# ---------------------------------------------------------------- writing


def gpkg_tables(path: str) -> tuple[dict[str, str], set[str]]:
    """({lower-case name: name} of the data tables, lower-case names of everything else) in a GeoPackage."""
    try:
        with closing(sqlite3.connect(to_sqlite_ro_uri(path), uri=True)) as con:
            data = {str(r[0]).lower(): str(r[0]) for r in con.execute("SELECT table_name FROM gpkg_contents")}
            others = {str(r[0]).lower() for r in con.execute("SELECT name FROM sqlite_master")}
    except sqlite3.Error as exc:
        raise ExportError(
            f"{os.path.basename(path)} exists but cannot be read as a GeoPackage ({exc}). It was left unchanged.",
            suggestion="Use another file name.") from exc
    return data, others - set(data)


def settle_gpkg(path: str) -> None:
    """Removes the -wal and -shm files that QGIS leaves next to a GeoPackage after saving a style or metadata in it."""
    release_qgis_handle()
    try:
        with closing(sqlite3.connect(path, timeout=1)) as con:
            con.execute("PRAGMA journal_mode=DELETE")
    except sqlite3.Error as exc:
        _LOG.debug("The GeoPackage is still in use: %s", exc)


def _stop_if_cancelled() -> None:
    if is_run_cancelled():
        raise ExportError("Export cancelled by the user. Nothing was changed.", "CANCELLED")


def _write(layer: Any, path: str, table: str = "", crs: Any = None, selected_only: bool = False) -> str:
    """Writes one layer with QGIS; returns the error text, or '' when it worked."""
    from qgis.core import QgsCoordinateTransform, QgsProject, QgsVectorFileWriter

    context = QgsProject.instance().transformContext()
    actions = QgsVectorFileWriter.ActionOnExistingFile
    driver = FILE_DRIVERS[os.path.splitext(path)[1].lower()]
    if driver == "KML" and any(d.driverName == "LIBKML" for d in QgsVectorFileWriter.ogrDriverList()):
        driver = "LIBKML"
    opts = QgsVectorFileWriter.SaveVectorOptions()
    opts.driverName = driver
    opts.fileEncoding = "UTF-8"
    opts.onlySelectedFeatures = selected_only
    if table:
        opts.layerName = table
    opts.actionOnExistingFile = actions.CreateOrOverwriteLayer if os.path.exists(path) else actions.CreateOrOverwriteFile
    if crs is not None and layer.isSpatial() and crs != layer.crs():
        opts.ct = QgsCoordinateTransform(layer.crs(), crs, context)
    code, message = QgsVectorFileWriter.writeAsVectorFormatV3(layer, path, context, opts)[:2]
    if code != QgsVectorFileWriter.WriterError.NoError:
        return str(message or "").strip() or f"QGIS error {code}"
    return "" if os.path.isfile(path) else "a layer without geometry cannot be saved as this file type"


def _count(path: str, table: str) -> int:
    """Number of features in a table, -1 when it does not exist."""
    from qgis.core import QgsVectorLayer

    layer = QgsVectorLayer(f"{path}|layername={table}", table, "ogr")
    return int(layer.featureCount()) if layer.isValid() else -1


def _failed(layer_name: str, target: str, error: str) -> ExportError:
    hint = ""
    if re.search(r"\bfid\b", error):
        hint = "A GeoPackage needs unique whole numbers in the field 'fid'. Rename or remove that field in the layer first."
    return ExportError(f"Could not export '{layer_name}' to {target}: {error}. Nothing was changed.", suggestion=hint)


def _copy_tables(new_file: str, path: str, tables: list[str], in_use: list[Any]) -> None:
    """Copies finished tables into an existing GeoPackage; only layers on replaced tables are released meanwhile."""
    from qgis.core import QgsVectorLayer

    name = os.path.basename(path)
    before = [_count(path, t) for t in tables]
    records = detach_layers(in_use)
    error = ""
    try:
        for table in tables:
            finished = QgsVectorLayer(f"{new_file}|layername={table}", table, "ogr")
            error = _write(finished, path, table)
            close_connections(finished)
            del finished
            if error:
                break
    finally:
        release_qgis_handle()
        reattach_canvas_layers(records, same_content=bool(error))
    if not error:
        return
    if [_count(path, t) for t in tables] == before:
        raise ExportError(f"Could not write to {name}: {error}. Nothing was changed.",
                          suggestion="Another program may be using the file; close it there and try again.")
    rescue = f"{os.path.splitext(path)[0]}_export_{uuid.uuid4().hex[:6]}.gpkg"
    release_qgis_handle()
    os.replace(new_file, rescue)
    raise ExportError(f"Writing to {name} stopped halfway: {error}. Check its tables {quoted(tables)}. "
                      f"The complete export was saved as {rescue}.")


def _put_in_place(pairs: list[tuple[str, str]], old: list[str]) -> str:
    """Replaces the old files with the finished ones; returns what went wrong, or ''."""
    try:
        swap_files(pairs, old)
    except HalfDoneError as exc:
        return str(exc)
    except OSError as exc:
        return f"{exc}. Nothing was changed."
    return ""


def _not_replaced(problem: str) -> ExportError:
    return ExportError(f"Could not replace the existing file: {problem}", "FILE_IN_USE",
                       "Another program may be using it; close it there and try again.")


def write_new_files(path: str, write: Callable[[str], str], overwrite: bool = False) -> list[str]:
    """
    For files that QGIS writes itself, such as a layout or a style. `write(temporary path)` creates the file, and maybe
    more files next to it, and returns an error text or ''. Existing files are replaced only with overwrite=True, and
    only after writing has worked. Returns the paths of the new files.
    """
    parent, name = os.path.split(path)

    def existing(files: list[str]) -> list[str]:
        old = [f for f in files if os.path.lexists(f)]
        if old and (not overwrite or any(os.path.isdir(f) for f in old)):
            raise ExportError(f"{quoted([os.path.basename(f) for f in old])} already exists. Nothing was changed.", "FILE_EXISTS", _ASK_FIRST)
        return old

    old = existing(dataset_files(path))
    with work_folder(parent) as folder:
        error = write(os.path.join(folder, name))
        names = sorted(os.listdir(folder))
        if error or name not in names:
            raise ExportError(f"Could not write {name}: {error or 'QGIS wrote no file'}. Nothing was changed.")
        written = [os.path.join(parent, n) for n in names]
        known = {norm_path_key(f) for f in old}
        old += [f for f in existing(written) if norm_path_key(f) not in known]
        problem = _put_in_place([(os.path.join(folder, n), f) for n, f in zip(names, written)], old)
        if problem:
            raise _not_replaced(problem)
    return written


def plan_tables(items: list[tuple[Any, str]], path: str, overwrite: bool = False) -> tuple[list[str], list[Any]]:
    """
    Checks before anything is written whether (layer, table name) pairs can go into a GeoPackage. Returns the final
    table names and the project layers that read from a table that will be replaced.
    """
    _refuse_geodatabase(path)
    name = os.path.basename(path)
    data, others = gpkg_tables(path) if os.path.lexists(path) else ({}, set())
    names = unique_names([t or "layer" for _, t in items], {*others, "layer_styles"}, data)
    tables = [data.get(n.lower(), n) for n in names]
    replaced = {t.lower() for t in tables if t.lower() in data}
    for (layer, _), table in zip(items, tables):
        source, source_table = layer_file(layer)
        if table.lower() in replaced and norm_path_key(source) == norm_path_key(path) and source_table.lower() in ("", table.lower()):
            raise ExportError(f"Layer '{layer.name()}' is stored in the table '{table}' of {name}, so it cannot replace itself.",
                              "SOURCE_IS_TARGET", "Use another table or file name.")
    if replaced and not overwrite:
        raise ExportError(f"{name} already has the table {quoted([data[t] for t in sorted(replaced)])}. Nothing was changed.",
                          "FILE_EXISTS", _ASK_FIRST)
    in_use = [lyr for lyr in layers_on_paths([path]) if layer_file(lyr)[1].lower() in {"", *replaced}] if replaced else []
    refuse_unsaved(in_use)
    return tables, in_use


def export_tables(
    items: list[tuple[Any, str]],
    path: str,
    *,
    overwrite: bool = False,
    crs: Any = None,
    selected_only: bool = False,
    finish: Callable[[Any, str, str], dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """
    Writes (layer, table name) pairs into one GeoPackage and returns a row for each table. `finish(layer, file,
    table)` adds styles or metadata to a written table; what it returns is added to the row.
    """
    name, exists = os.path.basename(path), os.path.lexists(path)
    tables, in_use = plan_tables(items, path, overwrite)
    layers = [layer for layer, _ in items]
    rows: list[dict[str, Any]] = []
    with work_folder(os.path.dirname(path)) as folder:
        new_file = os.path.join(folder, name)
        for layer, table in zip(layers, tables):
            _stop_if_cancelled()
            error = _write(layer, new_file, table, crs, selected_only)
            count = -1 if error else _count(new_file, table)
            if count < 0:
                raise _failed(layer.name(), name, error.replace(folder, os.path.dirname(path)) or "the written table cannot be opened")
            out_crs = crs if crs is not None else layer.crs()
            rows.append({"layer": layer.name(), "table": table, "features": count, "crs": out_crs.authid() or "UNKNOWN"})
            if finish is not None and not exists:
                rows[-1].update(finish(layer, new_file, table))
        _stop_if_cancelled()
        release_qgis_handle()
        if exists:
            _copy_tables(new_file, path, tables, in_use)
        else:
            swap_files([(new_file, path)], [])
    if finish is not None and exists:
        for layer, table, row in zip(layers, tables, rows):
            row.update(finish(layer, path, table))
    return rows


def export_files(
    items: list[tuple[Any, str]],
    *,
    overwrite: bool = False,
    crs: Any = None,
    selected_only: bool = False,
) -> list[dict[str, Any]]:
    """Writes (layer, file) pairs, one file for each layer and all in one folder; for every type except GeoPackage."""
    _refuse_geodatabase(items[0][1])
    old = [f for _, path in items for f in dataset_files(path) if os.path.lexists(f)]
    if old and (not overwrite or any(os.path.isdir(f) for f in old)):
        raise ExportError(f"{quoted([os.path.basename(f) for f in old])} already exists. Nothing was changed.", "FILE_EXISTS", _ASK_FIRST)
    for layer, path in items:
        source = norm_path_key(layer_file(layer)[0])
        if source and source in {norm_path_key(f) for f in dataset_files(path)}:
            raise ExportError(f"Layer '{layer.name()}' is stored in {os.path.basename(source)}, so it cannot replace itself.",
                              "SOURCE_IS_TARGET", "Use another file name.")
    in_use = layers_on_paths(old)
    refuse_unsaved(in_use)

    rows: list[dict[str, Any]] = []
    parent = os.path.dirname(items[0][1])
    with work_folder(parent) as folder:
        for layer, path in items:
            _stop_if_cancelled()
            name = os.path.basename(path)
            error = _write(layer, os.path.join(folder, name), crs=crs, selected_only=selected_only)
            if error:
                raise _failed(layer.name(), name, error.replace(folder, parent))
            out_crs = crs if crs is not None else layer.crs()
            count = layer.selectedFeatureCount() if selected_only else layer.featureCount()
            rows.append({"layer": layer.name(), "file": path, "features": int(count), "crs": out_crs.authid() or "UNKNOWN"})
        _stop_if_cancelled()
        release_qgis_handle()
        pairs = [(os.path.join(folder, n), os.path.join(parent, n)) for n in sorted(os.listdir(folder))]
        records = detach_layers(in_use)
        problem = _put_in_place(pairs, old)
        reattach_canvas_layers(records, same_content=bool(problem))
        if problem:
            raise _not_replaced(problem)
    return rows


def save_style(layer: Any, data_file: str, overwrite: bool) -> list[str]:
    """Saves the layer style as .qml next to its file; returns a note when that was not done."""
    style = os.path.splitext(data_file)[0] + ".qml"
    if os.path.lexists(style) and not overwrite:
        return [f"{os.path.basename(style)} already exists and was kept."]
    message, saved = layer.saveNamedStyle(style)
    return [] if saved else [f"The style could not be saved: {message}"]
