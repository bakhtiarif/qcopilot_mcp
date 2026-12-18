# SPDX-License-Identifier: GPL-2.0-or-later
"""
GIS-Smart Connected Folder Workspace Tools (Clean-Room, Windows NTFS & Cross-Drive Hardened).
"""

from __future__ import annotations

import fnmatch
import logging
import os
import re
import shutil
import sqlite3
import zipfile
from typing import Any

from ..core.brand import LOG_NAME

_LOG = logging.getLogger(LOG_NAME)

from ..core.compat import (
    add_layer_cartographic,
    detach_layers,
    is_subpath,
    layers_on_paths,
    move_to_trash,
    norm_path_key,
    reattach_canvas_layers,
    release_qgis_handle,
    safe_relpath,
    sanitize_windows_filename,
    sync_canvas_after_layer_load,
    to_gdal_vsi_path,
    to_sqlite_ro_uri,
    unsaved_edits,
)
from ..core.connected_folders import ConnectedFolderStore, is_sensitive_path, resolve_in_connected_folders
from ..core.safe_export import (
    ExportError,
    check_file_type,
    export_files,
    export_tables,
    export_tool,
    file_extension,
    file_notes,
    layer_refs,
    output_crs,
    quoted,
    save_style,
    unique_names,
    vector_layers,
)
from ..core.safe_files import (
    RASTER_PARTS,
    SHP_PARTS,
    SQLITE_EXTS,
    HalfDoneError,
    copy_dataset,
    dataset_files,
    in_geodatabase,
    is_in_use,
    renamed_files,
    swap_files,
    work_folder,
)
from ..core.settings import SettingsStore
from ..core.tool_registry import ToolRegistry, ToolSpec, arg_flag, overwrite_danger, tool_error

_VECTOR_EXTS = frozenset({".shp", ".gpkg", ".geojson", ".json", ".fgb", ".kml", ".gml", ".tab", ".mif", ".dxf", ".csv"})
_RASTER_EXTS = frozenset({".tif", ".tiff", ".img", ".asc", ".jp2", ".ecw", ".sid", ".vrt", ".nc"})
_TEXT_EXTS = frozenset({".py", ".sql", ".qml", ".sld", ".qpt", ".md", ".txt", ".json", ".geojson", ".csv", ".yaml", ".yml", ".xml", ".html", ".ini", ".prj", ".cpg"})
_WRITABLE_EXTS = _TEXT_EXTS | {".tsv", ".csvt", ".toml", ".cfg", ".conf", ".rst", ".log", ".js", ".css", ".htm", ".svg", ".kml", ".gml", ".gpx", ".vrt", ".qmd"}
# Renaming converts nothing, so a file keeps the extension that says what data it holds
_DATA_EXTS = _VECTOR_EXTS | _RASTER_EXTS | SQLITE_EXTS | {".kmz", ".gpx", ".las", ".laz", ".zip", ".xlsx", ".gdb"}
_SAME_TYPE = {".tiff": ".tif", ".jpeg": ".jpg"}
_MAX_TEXT_BYTES = 2 * 1024 * 1024  # 2 MB cap


def _peek_gpkg_sublayers(gpkg_path: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        conn = sqlite3.connect(to_sqlite_ro_uri(gpkg_path), uri=True)
        try:
            rows = conn.execute(
                "SELECT table_name, data_type, srs_id FROM gpkg_contents ORDER BY table_name LIMIT 40"
            ).fetchall()
            for tbl, dtype, srs_id in rows:
                out.append({"table": tbl, "type": dtype, "srs_id": srs_id})
        finally:
            conn.close()
    except Exception:
        logging.getLogger(LOG_NAME).debug("Handled non-fatal fallback in %s:%d", __name__, 72)
    return out


def _peek_zip_gis_members(zip_path: str) -> list[str]:
    members: list[str] = []
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for name in zf.namelist():
                ext = os.path.splitext(name)[1].lower()
                if ext in (".shp", ".gpkg", ".geojson", ".fgb", ".kml", ".tif", ".tiff"):
                    members.append(name)
    except Exception:
        logging.getLogger(LOG_NAME).debug("Handled non-fatal fallback in %s:%d", __name__, 85)
    return members[:30]


def _list_folder(args: dict[str, Any], settings: SettingsStore) -> dict[str, Any]:
    raw_p = str(args.get("folder_path") or "").strip()
    target, cf, err = resolve_in_connected_folders(raw_p, require_write=False, settings=settings)
    if err:
        return tool_error(err, code="FOLDER_ACCESS_DENIED")
    if not os.path.isdir(target):
        return tool_error(f"Not a directory: {target}")

    recursive = bool(args.get("recursive", False))
    pattern = str(args.get("pattern") or "").strip().lower()
    max_items = max(1, min(300, int(args.get("max_items") or 120)))

    entries: list[dict[str, Any]] = []

    def _scan_one_dir(dpath: str) -> None:
        try:
            names = sorted(os.listdir(dpath))
        except OSError:
            return
        stems_with_shp = {os.path.splitext(n)[0].lower() for n in names if n.lower().endswith(".shp")}
        stems_with_tif = {os.path.splitext(n)[0].lower() for n in names if n.lower().endswith((".tif", ".tiff"))}

        for fn in names:
            if len(entries) >= max_items:
                return
            if fn.startswith(".") or fn in ("__pycache__", "node_modules"):
                continue
            full = os.path.join(dpath, fn)
            if is_sensitive_path(full):
                continue

            rel = safe_relpath(full, cf.path if cf else dpath)
            if os.path.isdir(full):
                if fn.lower().endswith(".gdb"):
                    if not pattern or fnmatch.fnmatch(fn.lower(), f"*{pattern}*"):
                        entries.append({"name": fn, "relative_path": rel, "kind": "file_geodatabase"})
                else:
                    if not pattern or fnmatch.fnmatch(fn.lower(), f"*{pattern}*"):
                        entries.append({"name": fn, "relative_path": rel, "kind": "folder"})
                    if recursive:
                        _scan_one_dir(full)
                continue

            stem, ext = os.path.splitext(fn)
            ext_low = ext.lower()
            if ext_low in SHP_PARTS and stem.lower() in stems_with_shp:
                continue
            if (ext_low in RASTER_PARTS or fn.lower().endswith(".aux.xml")) and any(
                fn.lower().startswith(ts + ".") for ts in stems_with_tif
            ):
                continue
            if pattern and not fnmatch.fnmatch(fn.lower(), f"*{pattern}*"):
                continue

            try:
                sz = os.path.getsize(full)
            except OSError:
                sz = 0

            kind = (
                "vector_dataset" if ext_low in _VECTOR_EXTS
                else ("raster_dataset" if ext_low in _RASTER_EXTS
                      else ("style" if ext_low in (".qml", ".sld")
                            else ("archive" if ext_low == ".zip" else "file")))
            )
            item: dict[str, Any] = {"name": fn, "relative_path": rel, "kind": kind, "size_bytes": sz}
            if ext_low == ".shp":
                sidecars = [os.path.basename(p) for p in dataset_files(full) if p != full]
                item["sidecars_bundled"] = sidecars
                item["has_prj"] = any(s.lower().endswith(".prj") for s in sidecars)
            elif ext_low == ".gpkg":
                item["sublayers"] = _peek_gpkg_sublayers(full)
            elif ext_low == ".zip":
                item["gis_members"] = _peek_zip_gis_members(full)
            entries.append(item)

    _scan_one_dir(target)
    return {
        "connected_folder": cf.label if cf else "",
        "access": cf.mode_label if cf else "Read-Only",
        "folder_path": target,
        "count": len(entries),
        "items": entries,
    }


def _read_file(args: dict[str, Any], settings: SettingsStore) -> dict[str, Any]:
    raw_p = str(args.get("file_path") or "").strip()
    if not raw_p:
        return tool_error("Provide `file_path` inside an active Connected Folder.")
    target, cf, err = resolve_in_connected_folders(raw_p, require_write=False, settings=settings)
    if err:
        return tool_error(err, code="FOLDER_ACCESS_DENIED")
    if not os.path.isfile(target):
        return tool_error(f"File not found: {target}")

    ext = os.path.splitext(target)[1].lower()
    if ext == ".gpkg":
        return {"file_path": target, "kind": "geopackage", "sublayers": _peek_gpkg_sublayers(target)}
    if ext == ".zip":
        return {
            "file_path": target,
            "kind": "zip_archive",
            "gis_members": _peek_zip_gis_members(target),
            "vsi_example": to_gdal_vsi_path("vsizip", target),
        }

    sz = os.path.getsize(target)
    if sz > _MAX_TEXT_BYTES:
        return tool_error(f"File '{os.path.basename(target)}' is {sz:,} bytes (> 2 MB text read cap). Load it as a GIS layer or use `workspace_search_text`.")

    start_line = max(1, int(args.get("start_line") or 1))
    end_line = max(start_line, min(start_line + 499, int(args.get("end_line") or (start_line + 199))))

    with open(target, "r", encoding="utf-8", errors="replace") as fh:
        all_lines = fh.readlines()
    sliced = all_lines[start_line - 1 : end_line]
    numbered = "".join(f"{idx}: {line}" for idx, line in enumerate(sliced, start=start_line))
    return {
        "file_path": target,
        "connected_folder": cf.label if cf else "",
        "total_lines": len(all_lines),
        "start_line": start_line,
        "end_line": min(end_line, len(all_lines)),
        "content": numbered,
    }


def _search_text(args: dict[str, Any], settings: SettingsStore) -> dict[str, Any]:
    raw_p = str(args.get("folder_path") or "").strip()
    target, cf, err = resolve_in_connected_folders(raw_p, require_write=False, settings=settings)
    if err:
        return tool_error(err, code="FOLDER_ACCESS_DENIED")
    query = str(args.get("query") or "").strip()
    if not query:
        return tool_error("Search `query` cannot be empty.")

    is_regex = bool(args.get("is_regex", False))
    rx = re.compile(query, re.IGNORECASE) if is_regex else re.compile(re.escape(query), re.IGNORECASE)
    hits: list[dict[str, Any]] = []

    for dp, dns, fns in os.walk(target):
        dns[:] = [d for d in dns if not d.startswith(".") and d not in ("__pycache__", "node_modules")]
        for fn in sorted(fns):
            if len(hits) >= 60:
                break
            full = os.path.join(dp, fn)
            if is_sensitive_path(full):
                continue
            if os.path.splitext(fn)[1].lower() not in _TEXT_EXTS:
                continue
            try:
                if os.path.getsize(full) > _MAX_TEXT_BYTES:
                    continue
                with open(full, "r", encoding="utf-8", errors="replace") as fh:
                    for lno, line in enumerate(fh, 1):
                        if rx.search(line):
                            hits.append({
                                "file": safe_relpath(full, cf.path if cf else target),
                                "line": lno,
                                "snippet": line.strip()[:220],
                            })
                            if len(hits) >= 60:
                                break
            except OSError:
                logging.getLogger(LOG_NAME).debug("Skipped item on fallback in %s:%d", __name__, 277)
                continue
    return {"query": query, "matches_count": len(hits), "matches": hits}


def _write_file(args: dict[str, Any], settings: SettingsStore) -> dict[str, Any]:
    raw_p = str(args.get("file_path") or "").strip()
    if not raw_p:
        return tool_error("Provide `file_path` inside a Read & Write Connected Folder.", code="MISSING_PATH")
    target, cf, err = resolve_in_connected_folders(raw_p, require_write=True, settings=settings)
    if err:
        return tool_error(err, code="FOLDER_PERMISSION_DENIED")
    if os.path.isdir(target):
        return tool_error(f"Target '{target}' is a directory, not a file path.")
    name = os.path.basename(target)
    ext = os.path.splitext(name)[1].lower()
    if ext and ext not in _WRITABLE_EXTS:
        return tool_error(f"'{name}' is not a text file; this tool writes text only. Nothing was changed.", code="NOT_A_TEXT_FILE",
                          suggestion=f"Allowed file types: {', '.join(sorted(_WRITABLE_EXTS))}. Use `export_layer` for GIS data.")
    mode = args.get("mode", "write")
    replacing = mode == "replace_text"
    given = args.get("new_text" if replacing else "content")
    if given is None or (replacing and not args.get("old_text")):
        needed = "`old_text` (the exact text to replace) and `new_text`" if replacing else "`content`"
        return tool_error(f"Mode '{mode}' needs {needed}. Nothing was changed.", code="MISSING_CONTENT")
    text = str(given)

    if mode == "write" and os.path.exists(target) and not arg_flag(args, "overwrite"):
        return tool_error(f"'{name}' already exists. Nothing was changed.", code="FILE_EXISTS",
                          suggestion="Use another name, change a part of the file with mode='append' or 'replace_text', "
                                     "or ask the user and pass overwrite=true.")

    current = ""
    if mode != "write" and os.path.exists(target):
        with open(target, "rb") as fh:
            raw = fh.read()
        try:
            current = raw.decode("utf-8")
        except UnicodeDecodeError:
            current = "\x00"
        if "\x00" in current:
            return tool_error(f"'{name}' is not UTF-8 text, so changing a part of it could damage the rest. Nothing was changed.", code="NOT_A_TEXT_FILE")
    elif replacing:
        return tool_error(f"Cannot replace text: file does not exist: {target}", code="FILE_NOT_FOUND")

    newline = "\r\n" if current.count("\r\n") * 2 > current.count("\n") else "\n"

    def in_file_style(value: str) -> str:
        """Added text gets the line endings that the file already uses."""
        return value.replace("\r\n", "\n").replace("\n", newline) if "\n" in current else value

    extra: dict[str, Any] = {}
    if replacing:
        old_text = str(args["old_text"])
        old_text = old_text if old_text in current else in_file_style(old_text)
        found = current.count(old_text)
        if not found:
            return tool_error("`old_text` not found in target file; read the file first with `workspace_read_file`.", code="TEXT_NOT_FOUND")
        text = current.replace(old_text, in_file_style(text), 1)
        extra["matches_found"] = found
        if found > 1:
            extra["note"] = f"Only the first of {found} matches was replaced."
    elif mode == "append":
        text = current + in_file_style(text)

    data = text.encode("utf-8", errors="replace")
    try:
        with work_folder(os.path.dirname(target)) as folder:
            new_file = os.path.join(folder, name)
            with open(new_file, "wb") as fh:
                fh.write(data)
            if os.path.exists(target):
                shutil.copymode(target, new_file)
            os.replace(new_file, target)
    except OSError as exc:
        in_use = [lyr.name() for lyr in layers_on_paths([target])]
        return tool_error(f"Could not write '{name}': {exc}. Nothing was changed.", code="FILE_IN_USE",
                          suggestion=f"The file is used by the layer {quoted(in_use)}." if in_use else "Another program may be using the file.")
    return {
        "status": "ok",
        "mode": mode,
        "file_path": target,
        "connected_folder": cf.label if cf else "",
        "bytes_written": len(data),
        **extra,
    }


def _same_file(a: str, b: str) -> bool:
    return norm_path_key(a) == norm_path_key(b) or (os.path.exists(a) and os.path.exists(b) and os.path.samefile(a, b))


def _unsaved_error(layer_names: list[str]) -> dict[str, Any]:
    return tool_error(f"Layer {quoted(layer_names)} has unsaved edits in this file. Nothing was changed.", code="UNSAVED_EDITS",
                      suggestion="Ask the user to save or discard these edits first.")


def _target_name(source_name: str, wanted: str) -> str | None:
    """File name for a copy or move. A missing extension is added; None when it would claim another data type."""
    old, new = (_SAME_TYPE.get(e, e) for e in (file_extension(source_name), file_extension(wanted)))
    if new == old or (old in _TEXT_EXTS and new in _TEXT_EXTS):
        return wanted
    if new in _DATA_EXTS or (old in _DATA_EXTS and new in _TEXT_EXTS):
        return None
    return wanted + os.path.splitext(source_name)[1] if not new or old in _DATA_EXTS else wanted


def _delete_files(src: str) -> dict[str, Any]:
    from qgis.core import QgsProject

    layers = layers_on_paths(dataset_files(src))
    unsaved = unsaved_edits(layers)
    if unsaved:
        return _unsaved_error(unsaved)
    released = detach_layers(layers)
    release_qgis_handle()
    files = dataset_files(src)  # listed again: a -wal file is gone once its GeoPackage is closed
    deleted: list[str] = []
    if not any(is_in_use(p) for p in files):
        for path in files:
            if not move_to_trash(path):
                break
            deleted.append(os.path.basename(path))
    if len(deleted) < len(files):
        reattach_canvas_layers(released)
        state = f"Already in the Recycle Bin: {quoted(deleted)}; restore them there to undo this." if deleted else "Nothing was deleted."
        return tool_error(f"Could not move '{os.path.basename(src)}' to the Recycle Bin. {state}", code="DELETE_FAILED",
                          suggestion="Another program may be using it, or this drive has no Recycle Bin. The user can delete it in the file manager.")
    QgsProject.instance().removeMapLayers([r["layer"].id() for r in released])
    return {
        "status": "ok",
        "action": "delete",
        "deleted_files": deleted,
        "in_recycle_bin": True,
        "removed_layers": [r["name"] for r in released],
    }


def _copy_or_move(action: str, src: str, dst_raw: str, overwrite: bool, settings: SettingsStore) -> dict[str, Any]:
    name, is_folder = os.path.basename(src), os.path.isdir(src)
    # A new name without a folder stays in the folder of the file
    wanted = os.path.join(os.path.dirname(src), dst_raw) if action == "rename" and not re.search(r"[\\/]", dst_raw) else dst_raw
    dst, _, err = resolve_in_connected_folders(wanted, require_write=True, settings=settings)
    if err:
        return tool_error(err, code="FOLDER_PERMISSION_DENIED")
    asked = os.path.basename(os.path.normpath(wanted))
    if os.path.normcase(asked) == os.path.normcase(os.path.basename(dst)):
        dst = os.path.join(os.path.dirname(dst), asked)  # an existing file is resolved with its old upper and lower case
    into_folder = (os.path.isdir(dst) or dst_raw.endswith(("/", "\\"))) and not in_geodatabase(dst)
    if action != "rename" and into_folder and not _same_file(src, dst):
        dst = os.path.join(dst, name)
    if in_geodatabase(os.path.dirname(dst)):
        return tool_error("Files cannot be put into an Esri File Geodatabase (.gdb). Nothing was changed.", code="UNSUPPORTED_TARGET")
    if not is_folder or file_extension(name) == ".gdb":
        new_name = _target_name(name, os.path.basename(dst))
        if new_name is None:
            return tool_error(f"Renaming does not convert data: '{name}' cannot become '{os.path.basename(dst)}'.", code="NOT_A_CONVERSION",
                              suggestion="Use `export_layer` to write the data as another file type.")
        dst = os.path.join(os.path.dirname(dst), new_name)
    if _same_file(src, dst) and (action == "copy" or os.path.basename(dst) == name):
        return tool_error("Source and destination are the same.", code="SOURCE_IS_TARGET")
    if is_folder and is_subpath(dst, src) and not _same_file(src, dst):
        return tool_error("A folder cannot be put into itself.", code="SOURCE_IS_TARGET")

    files = dataset_files(src)
    old = [p for p in dataset_files(dst) if os.path.lexists(p) and not any(_same_file(p, f) for f in files)]
    if old and (not overwrite or any(os.path.isdir(p) for p in old)):
        folders = " Folders are never merged or replaced." if any(os.path.isdir(p) for p in old) else ""
        return tool_error(f"{quoted([os.path.basename(p) for p in old])} already exists in {os.path.dirname(dst)}. Nothing was changed.{folders}",
                          code="FILE_EXISTS", suggestion="Ask the user, then use another name" + ("." if folders else " or pass overwrite=true."))
    source_layers, old_layers = layers_on_paths(files), layers_on_paths(old)
    unsaved = unsaved_edits(old_layers if action == "copy" else [*source_layers, *old_layers])
    if unsaved:
        return _unsaved_error(unsaved)

    moving = [] if action == "copy" else detach_layers(source_layers)
    replaced = detach_layers(old_layers)
    release_qgis_handle()
    files, old = dataset_files(src), [p for p in old if os.path.lexists(p)]  # closing a GeoPackage removes its -wal file
    targets = renamed_files(files, dst)
    problem, code, left = "", "", []
    try:
        with work_folder(os.path.dirname(dst)) as folder:
            if action == "copy":
                copies = renamed_files(files, os.path.join(folder, os.path.basename(dst)))
                copy_dataset(files, copies)
                swap_files([(c, t) for c, t in zip(copies, targets) if os.path.lexists(c)], old)
            else:
                left = swap_files(list(zip(files, targets)), old)
    except HalfDoneError as exc:
        problem, code = str(exc), "FILE_OPERATION_FAILED"
    except OSError as exc:
        problem, code = f"{exc}. Nothing was changed.", "FILE_IN_USE" if isinstance(exc, PermissionError) else "FILE_OPERATION_FAILED"
    if problem:
        reattach_canvas_layers(moving + replaced)
        return tool_error(f"Could not {action} '{name}': {problem}", code=code,
                          suggestion="Another program may be using the file; close it there and try again." if code == "FILE_IN_USE" else "")
    relinked = reattach_canvas_layers(moving, moved=dict(zip(files, targets))) + reattach_canvas_layers(replaced, same_content=False)
    result = {
        "status": "ok",
        "action": action,
        "path": dst,
        "affected_files": [os.path.basename(t) for t in targets if os.path.lexists(t)],
        "relinked_layers": relinked,
    }
    notes = []
    not_copied = unsaved_edits(source_layers) if action == "copy" else []
    if not_copied:
        notes.append(f"The copy holds the saved data only; unsaved edits of the layer {quoted(not_copied)} are not included.")
    if left:
        notes.append(f"Everything is in the new place, but the original could not be removed and was left as {quoted(left)}.")
    lost = [lyr.name() for lyr in old_layers if not lyr.isValid()]
    if lost:
        notes.append(f"The layer {quoted(lost)} finds no data in the new file.")
    return {**result, "note": " ".join(notes)} if notes else result


def _manage_files(args: dict[str, Any], settings: SettingsStore) -> dict[str, Any]:
    action = args["action"]
    src_raw = str(args.get("source_path") or "").strip()
    dst_raw = str(args.get("destination_path") or "").strip()
    if not src_raw or (not dst_raw and action in ("copy", "move", "rename")):
        return tool_error(f"Provide `{'destination_path' if src_raw else 'source_path'}` for '{action}'.", code="MISSING_PATH")
    src, _, err = resolve_in_connected_folders(src_raw, require_write=True, settings=settings)
    if err:
        return tool_error(err, code="FOLDER_PERMISSION_DENIED")

    if action == "mkdir":
        try:
            os.makedirs(src, exist_ok=True)
        except OSError as exc:
            return tool_error(f"Could not create the folder: {exc}", code="FILE_OPERATION_FAILED")
        return {"status": "ok", "action": "mkdir", "path": src}

    if not os.path.lexists(src):
        return tool_error(f"Source path does not exist: {src}", code="FILE_NOT_FOUND")
    if action != "copy":
        for cf in ConnectedFolderStore(settings).list_folders():
            if is_subpath(cf.path, src):
                return tool_error(f"'{src}' is or contains the Connected Folder '{cf.label}', so it is never deleted, moved or renamed.",
                                  code="PROTECTED_FOLDER", suggestion="Name the file or subfolder inside it.")
    if action == "delete":
        return _delete_files(src)
    return _copy_or_move(action, src, dst_raw, arg_flag(args, "overwrite"), settings)


def _load_to_canvas(args: dict[str, Any], settings: SettingsStore) -> dict[str, Any]:
    from qgis.core import QgsProject, QgsRasterLayer, QgsVectorLayer

    src_raw = str(args.get("source_path") or "").strip()
    src_path, cf, err = resolve_in_connected_folders(src_raw, require_write=False, settings=settings)
    if err:
        return tool_error(err, code="FOLDER_ACCESS_DENIED")
    if not os.path.exists(src_path):
        return tool_error(f"Path not found: {src_path}")

    proj = QgsProject.instance()
    root = proj.layerTreeRoot()
    recursive = bool(args.get("recursive", True))
    pattern = str(args.get("pattern") or "").strip().lower()
    auto_qml = bool(args.get("auto_apply_qml", True))
    max_layers = max(1, min(100, int(args.get("max_layers") or 40)))

    candidates: list[tuple[str, str, list[str], bool]] = []
    not_loaded: list[str] = []
    total_raster_bytes = 0

    def _ensure_group(parts: list[str]):
        cur = root
        for p in parts:
            if not p:
                continue
            nxt = cur.findGroup(p)
            cur = nxt if nxt is not None else cur.addGroup(p)
        return cur

    def _enqueue_geodatabase(gdb_path: str, grp_parts: list[str]) -> None:
        """An Esri File Geodatabase is a folder: each of its feature classes becomes a layer."""
        from osgeo import ogr

        if pattern and not fnmatch.fnmatch(os.path.basename(gdb_path).lower(), f"*{pattern}*"):
            return
        data = ogr.Open(gdb_path)
        if data is None:
            not_loaded.append(os.path.basename(gdb_path))
            return
        wanted = {s.lower() for s in (args.get("sublayers") or [])}
        for i in range(data.GetLayerCount()):
            name = data.GetLayer(i).GetName()
            if len(candidates) < max_layers and (not wanted or name.lower() in wanted):
                candidates.append((f"{gdb_path}|layername={name}", name, grp_parts, False))
        data = None

    def _enqueue_file(fpath: str, grp_parts: list[str]) -> None:
        nonlocal total_raster_bytes
        if len(candidates) >= max_layers:
            return
        fn = os.path.basename(fpath)
        stem, ext = os.path.splitext(fn)
        ext_low = ext.lower()
        if pattern and not fnmatch.fnmatch(fn.lower(), f"*{pattern}*"):
            return
        if ext_low == ".gpkg":
            subs = _peek_gpkg_sublayers(fpath)
            req_subs = {s.lower() for s in (args.get("sublayers") or [])}
            for sub in subs:
                tbl = sub["table"]
                if req_subs and tbl.lower() not in req_subs:
                    continue
                is_r = str(sub.get("type") or "").lower() in ("tiles", "2d-gridded-coverage")
                candidates.append((f"{fpath}|layername={tbl}", tbl, grp_parts, is_r))
        elif ext_low == ".zip":
            for mem in _peek_zip_gis_members(fpath):
                vsi_uri = to_gdal_vsi_path("vsizip", fpath, mem)
                is_r = os.path.splitext(mem)[1].lower() in _RASTER_EXTS
                candidates.append((vsi_uri, os.path.splitext(os.path.basename(mem))[0], grp_parts, is_r))
        elif ext_low in _VECTOR_EXTS:
            candidates.append((fpath, stem, grp_parts, False))
        elif ext_low in _RASTER_EXTS:
            try:
                total_raster_bytes += os.path.getsize(fpath)
            except OSError:
                logging.getLogger(LOG_NAME).debug("Handled non-fatal fallback in %s:%d", __name__, 449)
            candidates.append((fpath, stem, grp_parts, True))

    top_grp = str(args.get("root_group_name") or "").strip()
    if os.path.isfile(src_path):
        _enqueue_file(src_path, [top_grp] if top_grp else [])
    elif src_path.rstrip("/\\").lower().endswith(".gdb"):
        _enqueue_geodatabase(src_path.rstrip("/\\"), [top_grp] if top_grp else [])
    else:
        root_lbl = top_grp or os.path.basename(src_path.rstrip("/\\")) or (cf.label if cf else "Workspace")
        for dp, dns, fns in os.walk(src_path):
            dns[:] = sorted(d for d in dns if not d.startswith(".") and d not in ("__pycache__", "node_modules"))
            rel_d = safe_relpath(dp, src_path)
            rel_parts = [] if rel_d in (".", "") else [p for p in rel_d.split("/") if p]
            g_parts = [root_lbl, *rel_parts]
            for gdb in [d for d in dns if d.lower().endswith(".gdb")]:
                dns.remove(gdb)  # its files are not datasets of their own
                _enqueue_geodatabase(os.path.join(dp, gdb), g_parts)
            for fn in sorted(fns):
                _enqueue_file(os.path.join(dp, fn), g_parts)
            if not recursive:
                break

    pause_vis = (len(candidates) > 20 or total_raster_bytes > 1024 * 1024 * 1024) and not bool(args.get("force_visible", False))
    loaded: list[dict[str, Any]] = []

    for uri, dname, g_parts, is_r in candidates[:max_layers]:
        lyr = QgsRasterLayer(uri, dname, "gdal") if is_r else QgsVectorLayer(uri, dname, "ogr")
        if not lyr.isValid():
            not_loaded.append(uri)
            continue
        base_f = uri.split("|", 1)[0]
        if auto_qml and not base_f.startswith("/vsi"):
            stem_p = os.path.splitext(base_f)[0]
            if os.path.isfile(stem_p + ".qml"):
                lyr.loadNamedStyle(stem_p + ".qml")
            elif os.path.isfile(stem_p + ".sld"):
                lyr.loadSldStyle(stem_p + ".sld")

        grp = _ensure_group(g_parts)
        node = add_layer_cartographic(proj, lyr, target_group=grp)
        if pause_vis and node is not None:
            node.setItemVisibilityChecked(False)
        loaded.append({"name": lyr.name(), "id": lyr.id(), "crs": lyr.crs().authid(), "group": "/".join(g_parts)})

    canvas_sync = {"refreshed": False, "zoomed": False}
    if loaded:
        first_lyr = proj.mapLayer(loaded[0]["id"])
        if first_lyr is not None:
            canvas_sync = sync_canvas_after_layer_load(
                first_lyr,
                zoom_if_needed=True,
                force_zoom=bool(args.get("zoom_to_loaded", True)),
            )

    if not loaded:
        return tool_error("No layer was loaded: nothing there is a dataset QGIS can open." if not not_loaded
                          else f"No layer was loaded: QGIS could not open {len(not_loaded)} dataset(s).",
                          code="NOTHING_LOADED", not_loaded=not_loaded[:20])
    out = {
        "status": "ok",
        "loaded_count": len(loaded),
        "visibility_paused_for_performance": pause_vis,
        "layers": loaded,
        "canvas_sync": canvas_sync,
    }
    if not_loaded:
        out["not_loaded"] = not_loaded[:20]
    return out


@export_tool
def _export_to_folder(args: dict[str, Any], settings: SettingsStore) -> dict[str, Any]:
    def writable(path: str) -> tuple[str, str]:
        resolved, folder, err = resolve_in_connected_folders(path, require_write=True, settings=settings)
        if err:
            raise ExportError(err, "FOLDER_PERMISSION_DENIED")
        return resolved, folder.label if folder else ""

    out_path, label = writable(str(args.get("output_path") or "").strip())
    wanted = str(args.get("format") or "").strip().lower().lstrip(".")
    wanted = f".{wanted}" if wanted else ""
    as_folder = os.path.isdir(out_path) or not file_extension(out_path)
    ext = (wanted or ".gpkg") if as_folder else file_extension(out_path)
    check_file_type(ext, wanted)
    overwrite, selected_only = arg_flag(args, "overwrite"), arg_flag(args, "selected_only")
    layers = vector_layers(layer_refs(args.get("layers")), selected_only)
    options = {"overwrite": overwrite, "selected_only": selected_only, "crs": output_crs(args.get("target_crs"), layers, ext)}
    names = [sanitize_windows_filename(lyr.name(), fallback=f"layer_{i}") for i, lyr in enumerate(layers, 1)]

    if ext == ".gpkg":
        if as_folder:
            out_path, _ = writable(os.path.join(out_path, ("exported_layers" if len(layers) > 1 else names[0]) + ext))
        rows = export_tables([(lyr, n.lower()) for lyr, n in zip(layers, names)], out_path, **options)
        files = [out_path]
        styled = list(zip(layers, files)) if as_folder and len(layers) == 1 else []
    else:
        if as_folder:
            present = {os.path.splitext(n)[0].lower() for n in os.listdir(out_path)} if os.path.isdir(out_path) else set()
            files = [writable(os.path.join(out_path, n + ext))[0] for n in unique_names(names, avoid=present)]
        elif len(layers) > 1:
            raise ExportError(f"A {ext} file holds one layer, but {len(layers)} layers were given. Nothing was exported.",
                              "UNSUPPORTED_FORMAT", "Give a folder as `output_path`, or a .gpkg file.")
        else:
            files = [out_path]
        rows = export_files(list(zip(layers, files)), **options)
        styled = list(zip(layers, files))

    notes = file_notes(ext)
    if arg_flag(args, "save_qml_style", True):
        for layer, path in styled:
            notes += save_style(layer, path, overwrite)
    return {"status": "ok", "connected_folder": label, "files_written": files, "exported": rows, "notes": notes}


def register_workspace_folder_tools(registry: ToolRegistry, settings: SettingsStore) -> None:
    registry.register(ToolSpec(
        name="workspace_list_folder",
        category="workspace",
        danger="read",
        description="Browse files, subfolders, atomic GIS datasets (auto-grouping Shapefile/raster sidecars), and .gpkg/.gdb/.zip sub-layers inside active Connected Folders.",
        parameters={
            "type": "object",
            "properties": {
                "folder_path": {"type": "string", "description": "Folder path or Connected Folder label (omit if only 1 folder is active)."},
                "recursive": {"type": "boolean", "description": "Include nested subfolders (default false)."},
                "pattern": {"type": "string", "description": "Optional filename filter (e.g. 'blok', '*.shp')."},
                "max_items": {"type": "integer", "minimum": 1, "maximum": 300, "description": "Max entries (default 120)."},
            },
        },
        handler=lambda a: _list_folder(a, settings),
    ))
    registry.register(ToolSpec(
        name="workspace_read_file",
        category="workspace",
        danger="read",
        description="Read line-numbered text, scripts, SQL, QML/SLD styles, Markdown, JSON, or CSV headers (<= 2 MB) or peek GeoPackage/ZIP GIS contents inside an active Connected Folder.",
        parameters={
            "type": "object",
            "properties": {
                "file_path": {"type": "string", "description": "File path inside an active Connected Folder."},
                "start_line": {"type": "integer", "minimum": 1, "description": "1-indexed start line (default 1)."},
                "end_line": {"type": "integer", "minimum": 1, "description": "1-indexed end line (default 200)."},
            },
            "required": ["file_path"],
        },
        handler=lambda a: _read_file(a, settings),
    ))
    registry.register(ToolSpec(
        name="workspace_search_text",
        category="workspace",
        danger="read",
        description="Search literal strings or regular expressions across scripts, SQL, QML/SLD styles, Markdown, JSON, and CSV files inside active Connected Folders.",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search text or regex pattern."},
                "folder_path": {"type": "string", "description": "Optional target Connected Folder label or path."},
                "is_regex": {"type": "boolean", "description": "Treat query as regular expression (default false)."},
            },
            "required": ["query"],
        },
        handler=lambda a: _search_text(a, settings),
    ))
    registry.register(ToolSpec(
        name="workspace_write_file",
        category="workspace",
        danger="write",
        dynamic_danger=overwrite_danger,
        description="Create a script, SQL, QML/SLD style, Markdown, JSON, or CSV file inside a Read & Write Connected Folder, append to it, or surgically replace text in it. Text files only; use an export tool for GIS data.",
        parameters={
            "type": "object",
            "properties": {
                "file_path": {"type": "string", "description": "Target file path inside a Read & Write Connected Folder."},
                "mode": {"type": "string", "enum": ["write", "append", "replace_text"], "description": "Write mode (default 'write')."},
                "overwrite": {"type": "boolean", "description": "For 'write': replace an existing file (default false). Only when the user asked for it."},
                "content": {"type": "string", "accepts_json": True, "description": "Full text for 'write' or 'append'."},
                "old_text": {"type": "string", "accepts_json": True, "description": "Exact text to replace when mode='replace_text' (the first match is replaced)."},
                "new_text": {"type": "string", "accepts_json": True, "description": "New text when mode='replace_text'; an empty text deletes the old one."},
            },
            "required": ["file_path"],
        },
        handler=lambda a: _write_file(a, settings),
    ))
    registry.register(ToolSpec(
        name="workspace_manage_files",
        category="workspace",
        danger="write",
        dynamic_danger=lambda a: "destructive" if str(a.get("action") or "").strip().lower() == "delete" else overwrite_danger(a),
        description="Create directories or copy, move, rename, or delete files/GIS datasets inside Read & Write Connected Folders. Shapefile/raster side files follow automatically, loaded layers stay linked, and deleted files go to the Recycle Bin.",
        parameters={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["mkdir", "copy", "move", "rename", "delete"], "description": "File management operation."},
                "source_path": {"type": "string", "description": "Source path (or directory to create for 'mkdir')."},
                "destination_path": {"type": "string", "description": "Destination path for copy/move/rename. An existing folder receives the file; for 'rename' a plain name stays in the same folder."},
                "overwrite": {"type": "boolean", "description": "Replace an existing destination file (default false). Only when the user asked for it."},
            },
            "required": ["action", "source_path"],
        },
        handler=lambda a: _manage_files(a, settings),
    ))
    registry.register(ToolSpec(
        name="workspace_load_to_canvas",
        category="workspace",
        danger="write",
        description="Load a GIS dataset, .gpkg/.gdb/.zip archive, or an entire subfolder tree from an active Connected Folder onto the QGIS canvas, mirroring subfolder groups, applying .qml/.sld styles, and pausing visibility on huge batches.",
        parameters={
            "type": "object",
            "properties": {
                "source_path": {"type": "string", "description": "Dataset or folder path inside an active Connected Folder."},
                "recursive": {"type": "boolean", "description": "Recurse subfolders as Layer Groups (default true)."},
                "pattern": {"type": "string", "description": "Optional filename filter."},
                "sublayers": {"type": "array", "items": {"type": "string"}, "description": "Optional specific table names for .gpkg."},
                "root_group_name": {"type": "string", "description": "Optional top-level Layer Group name."},
                "auto_apply_qml": {"type": "boolean", "description": "Auto-apply matching .qml/.sld style files (default true)."},
                "zoom_to_loaded": {"type": "boolean", "description": "Zoom canvas to loaded layers (default true)."},
                "force_visible": {"type": "boolean", "description": "Force initial visibility even above 20 layers / 1 GB."},
                "max_layers": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Max layers to load (default 40)."},
            },
            "required": ["source_path"],
        },
        handler=lambda a: _load_to_canvas(a, settings),
    ))
    registry.register(ToolSpec(
        name="workspace_export_to_folder",
        category="workspace",
        danger="write",
        dynamic_danger=overwrite_danger,
        description="Export one or more QGIS vector layers to a Read & Write Connected Folder (.gpkg, .geojson, .shp, .fgb, .csv, .kml, .xlsx) with optional CRS reprojection and .qml style files. In an existing GeoPackage only the tables of these layers are added; other tables stay as they are.",
        parameters={
            "type": "object",
            "properties": {
                "output_path": {"type": "string", "description": "Destination file or folder path inside a Read & Write Connected Folder. The extension of a file decides its type; several layers need a folder or a .gpkg file."},
                "layers": {"type": "array", "items": {"type": "string"}, "description": "Optional list of layer names/IDs (defaults to all vector layers)."},
                "format": {"type": "string", "enum": ["gpkg", "geojson", "shp", "fgb", "csv", "kml", "xlsx"], "description": "File type when `output_path` is a folder (default 'gpkg')."},
                "target_crs": {"type": "string", "description": "Optional target EPSG code."},
                "selected_only": {"type": "boolean", "description": "Export selected features only (default false)."},
                "save_qml_style": {"type": "boolean", "description": "Save companion .qml style on standalone exports (default true)."},
                "overwrite": {"type": "boolean", "description": "Replace existing tables (GeoPackage) or files of the same name (default false). Only when the user asked for it."},
            },
            "required": ["output_path"],
        },
        handler=lambda a: _export_to_folder(a, settings),
    ))
