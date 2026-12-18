# SPDX-License-Identifier: GPL-2.0-or-later
"""
File steps shared by the export and workspace tools: which files form one dataset, complete copies of SQLite
files, and replacing files in a way that puts everything back when one step fails.
"""

from __future__ import annotations

import errno
import logging
import os
import re
import shutil
import sqlite3
import time
import uuid
from collections.abc import Iterator
from contextlib import closing, contextmanager

from .brand import LOG_NAME
from .compat import release_qgis_handle, to_sqlite_ro_uri

_LOG = logging.getLogger(LOG_NAME)

SHP_PARTS = frozenset({
    ".shx", ".dbf", ".prj", ".cpg", ".qpj", ".sbn", ".sbx", ".qix", ".fix", ".idm", ".ind", ".ain", ".aih", ".cst",
})
RASTER_PARTS = frozenset({
    ".tfw", ".tifw", ".wld", ".jgw", ".jpgw", ".pgw", ".pngw", ".j2w", ".jp2w", ".eww", ".sdw", ".ovr", ".rrd", ".ige", ".imd", ".rpb",
})
SQLITE_EXTS = frozenset({".gpkg", ".sqlite", ".sqlite3", ".db", ".mbtiles"})
_SQLITE_LIVE_PARTS = ("-wal", "-shm", "-journal")
_RASTER_SUFFIXES = (".aux.xml", ".ovr", ".msk")

# extension: (other extensions on the same name, endings added to the full file name)
_PARTS: dict[str, tuple[frozenset[str], tuple[str, ...]]] = {
    ".shp": (SHP_PARTS, (".xml",)),
    ".tab": (frozenset({".dat", ".map", ".id", ".ind"}), ()),
    ".mif": (frozenset({".mid"}), ()),
    ".csv": (frozenset({".csvt"}), ()),
    ".asc": (RASTER_PARTS | {".prj"}, _RASTER_SUFFIXES),
    **{ext: (RASTER_PARTS, _RASTER_SUFFIXES) for ext in (".tif", ".tiff", ".img", ".jp2", ".ecw", ".sid", ".jpg", ".jpeg", ".png", ".vrt", ".nc")},
    **{ext: (frozenset(), (*_SQLITE_LIVE_PARTS, ".aux.xml")) for ext in SQLITE_EXTS},
}


def dataset_files(path: str) -> list[str]:
    """`path` first, then exactly the files that belong to it: never those of `roads.main.shp` for `roads.shp`."""
    files = [path]
    if os.path.isdir(path):
        return files
    folder, base = os.path.split(path)
    stem, ext = os.path.splitext(base)
    same_stem, endings = _PARTS.get(ext.lower(), (frozenset(), ()))
    wanted = {(stem + e).lower() for e in same_stem} | {(base + e).lower() for e in endings}
    if wanted and os.path.isdir(folder):
        files += [os.path.join(folder, n) for n in sorted(os.listdir(folder)) if n.lower() in wanted]
    return files


def in_geodatabase(path: str) -> bool:
    """True for an Esri .gdb folder and everything in it: such a folder is one dataset, so no file may be added."""
    return any(part.lower().endswith(".gdb") for part in re.split(r"[\\/]", path))


def renamed_files(files: list[str], new_path: str) -> list[str]:
    """The paths of a dataset's files when the dataset itself becomes `new_path`."""
    base, (folder, new_base) = os.path.basename(files[0]), os.path.split(new_path)
    stem, new_stem = os.path.splitext(base)[0], os.path.splitext(new_base)[0]
    out = [new_path]
    for part in files[1:]:
        name = os.path.basename(part)
        whole = name.lower().startswith(base.lower())  # dem.tif.aux.xml, data.gpkg-wal
        out.append(os.path.join(folder, new_base + name[len(base):] if whole else new_stem + name[len(stem):]))
    return out


def copy_file(source: str, target: str) -> None:
    """Copies one file; a database through SQLite itself, so that changes still in its -wal file are included."""
    if os.path.splitext(source)[1].lower() in SQLITE_EXTS:
        try:
            with closing(sqlite3.connect(to_sqlite_ro_uri(source), uri=True)) as old, closing(sqlite3.connect(target)) as new:
                old.backup(new)
            shutil.copystat(source, target)
            return
        except sqlite3.Error as exc:
            _LOG.debug("Plain copy of a file that SQLite could not read: %s", exc)
            _remove(target)
            for ending in ("-wal", "-journal"):
                if os.path.exists(source + ending):
                    shutil.copy2(source + ending, target + ending)
    shutil.copy2(source, target)


def _live_parts(_folder: str, names: list[str]) -> set[str]:
    """SQLite helper files next to their database: `copy_file` already includes what they hold."""
    databases = {n.lower() for n in names if os.path.splitext(n)[1].lower() in SQLITE_EXTS}
    return {n for n in names for e in _SQLITE_LIVE_PARTS if n.lower().endswith(e) and n.lower()[:-len(e)] in databases}


def copy_dataset(files: list[str], targets: list[str]) -> None:
    """Copies a folder, or a file with its parts."""
    for source, target in zip(files, targets):
        if os.path.isdir(source):
            shutil.copytree(source, target, copy_function=copy_file, ignore=_live_parts)
        elif source == files[0] or not source.lower().endswith(_SQLITE_LIVE_PARTS):
            copy_file(source, target)


@contextmanager
def work_folder(parent: str) -> Iterator[str]:
    """
    Temporary folder inside `parent`, so that finished files only need a rename. A `parent` that did not exist is
    created, and removed again when the work fails.
    """
    created = []
    probe = parent
    while probe and not os.path.isdir(probe):
        created.append(probe)
        probe = os.path.dirname(probe)
    folder = os.path.join(parent, f".qcopilot_{uuid.uuid4().hex[:12]}")
    done = False
    try:
        os.makedirs(parent, exist_ok=True)
        os.mkdir(folder)  # tempfile.mkdtemp would give the finished files owner-only rights on Windows
        yield folder
        done = True
    finally:
        release_qgis_handle()
        shutil.rmtree(folder, ignore_errors=True)
        if not done:
            for path in created:
                try:
                    os.rmdir(path)
                except OSError as exc:
                    _LOG.debug("Kept the folder %s: %s", path, exc)


class HalfDoneError(OSError):
    """A failed step could not be undone completely; the message says where the files are."""


def _remove(path: str) -> None:
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    elif os.path.lexists(path):
        os.unlink(path)


def _rename(source: str, target: str) -> None:
    for wait in (0.1, 0.3, 0.6, None):
        try:
            os.rename(source, target)
            return
        except PermissionError:  # a virus scanner may hold a new file for a moment
            if wait is None:
                raise
            time.sleep(wait)


def _move(source: str, target: str) -> str:
    """
    Moves a file or folder completely or not at all. (`shutil.move` would copy a folder that is in use and then
    delete only a part of the original.) Returns the path of an original that was copied to another drive but could
    not be removed afterwards, normally ''.
    """
    try:
        _rename(source, target)
        return ""
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    moving = f"{source}.qcopilot_{uuid.uuid4().hex[:8]}"
    _rename(source, moving)  # not possible while another program uses the files
    try:
        if os.path.isdir(moving):
            shutil.copytree(moving, target)
        else:
            shutil.copy2(moving, target)
    except OSError as exc:
        state = f"{source} is now {moving}"
        try:
            _rename(moving, source)
            state = f"{target} is an incomplete copy"
            _remove(target)
        except OSError:
            raise HalfDoneError(f"{exc}. Not everything could be put back: {state}") from exc
        raise
    try:
        _remove(moving)
    except OSError as exc:
        _LOG.warning("Moved to %s, but %s could not be removed: %s", target, moving, exc)
        return moving
    return ""


def swap_files(pairs: list[tuple[str, str]], old: list[str]) -> list[str]:
    """
    Moves every (source, target) pair into place after setting the `old` files at the target aside. When one step
    fails, everything is put back and the error is raised again. Returns originals on another drive that could not
    be removed (see `_move`).
    """
    aside = os.path.join(os.path.dirname(pairs[0][1]), f".qcopilot_old_{uuid.uuid4().hex[:8]}")
    os.mkdir(aside)
    steps = [(p, os.path.join(aside, os.path.basename(p))) for p in old] + pairs
    done: list[tuple[str, str]] = []
    left = []
    try:
        for source, target in steps:
            if os.path.lexists(target) and not os.path.samefile(source, target):
                raise FileExistsError(17, "File exists", target)
            left.append(_move(source, target))
            done.append((source, target))
    except OSError as exc:
        stuck = []
        for source, target in reversed(done):
            try:
                _move(target, source)
            except OSError:
                stuck.append(f"{source} is now {target}")
        if stuck:
            raise HalfDoneError(f"{exc}. These files could not be put back: {'; '.join(stuck)}") from exc
        os.rmdir(aside)
        raise
    shutil.rmtree(aside, ignore_errors=True)
    return [path for path in left if path]


def is_in_use(path: str) -> bool:
    """True when another program keeps the file, or a file inside the folder, open so that it cannot be moved."""
    try:
        os.rename(path, path)  # changes nothing, but Windows refuses it for an open file
    except OSError:
        return True
    return False
