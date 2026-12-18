# SPDX-License-Identifier: GPL-2.0-or-later
"""
Finds local files a tool call would open or write outside the Connected Folders, so the user is
asked every time, in every permission mode.

Only sources that are clearly online, project layers, or files inside an active Connected Folder
pass; anything that cannot be recognised is reported (fails towards asking).
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import unquote, urlsplit
from urllib.request import url2pathname

from .compat import expand_clean_path, is_subpath
from .connected_folders import resolve_in_connected_folders
from .settings import SettingsStore

# Tools that take a source directly: argument name and the argument that names the provider
_SOURCE_ARGS: dict[str, tuple[str, str]] = {
    "add_data": ("uri", "provider"),
    "configure_3d_tiles": ("url", ""),
    "add_basemap_xyz": ("custom_xyz_url", ""),
}
# Processing parameter types whose text value is opened as a layer, file or folder
SOURCE_PARAM_TYPES = frozenset({
    "source", "vector", "raster", "layer", "multilayer", "mesh", "pointcloud", "vectortile", "tiledscene",
    "annotation", "file", "folder", "alignrasterlayers", "dxflayers", "vectortilewriterlayers",
})
_FILE_PROVIDERS = frozenset({"", "auto", "ogr", "gdal", "delimitedtext"})
_SERVICE_PROVIDERS = frozenset({
    "wms", "wfs", "oapif", "wcs", "vectortile", "arcgisfeatureserver", "arcgismapserver", "cesiumtiles", "tiledscene",
})

_DRIVE = r"(?<![A-Za-z])[A-Za-z]:[\\/]"
_ARCHIVE_PREFIX_RE = re.compile(r"^(?:/vsi(?:zip|gzip|tar|7z|rar)/)+", re.IGNORECASE)
_ONLINE_RE = re.compile(
    r"^(?:(?:(?:/vsi(?:zip|gzip|tar|7z|rar)/)*/vsicurl/)?https?://|/vsi(?:s3|gs|az|adls|oss|swift)(?:_streaming)?/)"
)
_NOT_ONLINE_RE = re.compile(_DRIVE + r"|\\|file:|dbname=|ogr:|<|/vsi(?!curl/|zip/|gzip/|tar/|7z/|rar/|s3|gs|az|adls|oss|swift)")
_URL_VALUE_RE = re.compile(r"url=['\"]?([^&\s'\"]*)")
_PLAIN_NAME_RE = re.compile(r"[\w .()\-&+@#,\\/]+")
_ONLINE_IN_TEXT_RE = re.compile(r"(?:/vsicurl/)?https?://[^\s'\"|;)]+", re.IGNORECASE)
_PATH_IN_TEXT_RE = re.compile(
    r"(?P<path>" + _DRIVE + r"[^\s'\"|<>;,)]*"
    r"|[\\/]{2}[\w.$-]+[\\/]\w[^\s'\"|<>;,)]*"
    r"|file:[\\/][^\s'\"|<>;,)]*"
    r"|/vsi(?!mem/)\w+[/?][^\s'\"|<>;,)]*)"
    r"|(?:^|[\s'\"=(,:;])(?P<root>/[^\s'\"()|<>;,]+|~[\\/][^\s'\"()|<>;,]*)"
    r"|(?:^|[\s'\"=(,:;\\/])(?P<parent>\.\.[\\/][^\s'\"()|<>;,]*)",
    re.IGNORECASE,
)


def is_online_source(text: str, provider: str = "") -> bool:
    """True only for sources that are clearly read over the network."""
    prov = str(provider or "").strip().lower()
    low = unquote(unquote(str(text or "").strip())).lower()
    if _NOT_ONLINE_RE.search(low):
        return False
    if _ONLINE_RE.match(low):
        return prov in _FILE_PROVIDERS or prov in _SERVICE_PROVIDERS
    if re.match(r"[\w:-]+=", low) and (prov in _SERVICE_PROVIDERS or (prov in _FILE_PROVIDERS and "type=xyz" in low)):
        urls = _URL_VALUE_RE.findall(low)
        return bool(urls) and all(u.startswith(("http://", "https://")) for u in urls)
    return False


class _Checker:
    def __init__(self, settings: SettingsStore | None, temp_dir: str, is_layer: Callable[[str], bool]) -> None:
        self._settings = settings
        self._temp_dir = temp_dir
        self._is_layer = is_layer
        self.outside: list[str] = []

    def _report(self, text: str) -> None:
        if text not in self.outside:
            self.outside.append(text)

    def _inside(self, path: str, write: bool) -> bool:
        if not path or path.lower().startswith("/vsi") or re.search(r"[\x00\r\n?*<>\"]", path):
            return False
        if ":" in os.path.splitdrive(path)[1] or expand_clean_path(path) != os.path.normpath(path):
            return False
        if not os.path.isabs(path):
            if not _PLAIN_NAME_RE.fullmatch(path):
                return False
            if not write and not os.path.exists(path):
                return True  # just a name: no such file to open
            path = os.path.abspath(path)
        if self._temp_dir and is_subpath(path, self._temp_dir):
            return True  # this QGIS session's own Processing results
        return resolve_in_connected_folders(path, require_write=write, settings=self._settings)[2] is None

    def source(self, text: str, provider: str = "") -> None:
        s = text.strip()
        if not s or provider == "memory" or s.lower().startswith("/vsimem/") or is_online_source(s, provider):
            return
        path, _, options = s.partition("|")
        before = len(self.outside)
        self.text(options)
        if len(self.outside) > before:
            return
        if path.lower().startswith("file://"):
            url = urlsplit(path)
            path = "" if url.netloc else url2pathname(url.path)
        if not self._inside(_ARCHIVE_PREFIX_RE.sub("", path), write=False):
            self._report(s)

    def destination(self, text: str) -> None:
        s = text.strip()
        if s and s.upper() != "TEMPORARY_OUTPUT" and not s.lower().startswith("memory:") and not self._inside(s, write=True):
            self._report(s)

    def text(self, text: str) -> None:
        """Paths written inside other text, such as extra GDAL options or an SQL query."""
        s = text.strip()
        if not s or (not re.search(r"\s", s) and is_online_source(s)):
            return
        if os.path.exists(s):
            if not self._inside(s, write=False):
                self._report(s)
            return
        rest = _ONLINE_IN_TEXT_RE.sub(" ", s)
        for m in _PATH_IN_TEXT_RE.finditer(rest):
            token = m.group("path") or m.group("root") or m.group("parent")
            if m.group("root") and token.startswith("/"):
                first = token.lstrip("/").split("/", 1)[0]
                if not first or not os.path.exists("/" + first):
                    continue  # a division or a slash in an expression
            # a path with spaces is cut short here, so its parent folder must be inside as well
            if ".." in token or not (self._inside(token, False) and self._inside(os.path.dirname(token), False)):
                self._report(token)
        for token in re.split(r"[\s'\"=(),;|]+", rest):
            if re.search(r"[.\\/]", token) and os.path.isfile(token) and not self._inside(token, False):
                self._report(token)

    def parameter(self, value: Any, kind: str, is_destination: bool) -> None:
        if isinstance(value, dict):
            for v in value.values():
                self.parameter(v, kind, is_destination)
        elif isinstance(value, (list, tuple)):
            for v in value:
                self.parameter(v, kind, is_destination)
        elif isinstance(value, str):
            if is_destination:
                self.destination(value)
            elif self._is_layer(value):
                return
            elif kind in SOURCE_PARAM_TYPES:
                for part in value.split(";") if kind == "multilayer" else [value]:
                    if not self._is_layer(part):
                        self.source(part)
            else:
                self.text(value)


def algorithm_parameters(algorithm_id: str) -> dict[str, tuple[str, bool]]:
    from qgis.core import QgsApplication

    alg = QgsApplication.processingRegistry().algorithmById(algorithm_id)
    if alg is None:
        return {}
    return {p.name().lower(): (p.type().lower(), bool(p.isDestination())) for p in alg.parameterDefinitions()}


def _processing_temp_dir() -> str:
    from qgis.core import QgsProcessingUtils

    return str(QgsProcessingUtils.tempFolder() or "")


def _is_project_layer(ref: str) -> bool:
    from .spatial_harness import resolve_qgis_layer
    from .tool_registry import AmbiguousLayerError

    try:
        return resolve_qgis_layer(ref) is not None
    except AmbiguousLayerError:
        return True  # a layer, not a path; the tool itself refuses the name


def paths_outside_folders(tool_name: str, args: dict[str, Any], settings: SettingsStore | None = None) -> list[str]:
    """Local paths in this call that are not inside an active Connected Folder. Main thread only."""
    if tool_name not in _SOURCE_ARGS and tool_name not in ("run_processing", "connection_load_to_canvas"):
        return []
    try:
        check = _Checker(settings, _processing_temp_dir(), _is_project_layer)
        if tool_name in _SOURCE_ARGS:
            arg, provider_arg = _SOURCE_ARGS[tool_name]
            check.source(str(args.get(arg) or ""), str(args.get(provider_arg) or "").strip().lower() if provider_arg else "")
        elif tool_name == "connection_load_to_canvas":
            check.text(str(args.get("layer_or_table") or ""))
        else:
            kinds = algorithm_parameters(str(args.get("algorithm") or "").strip())
            for key, value in dict(args.get("parameters") or {}).items():
                kind, is_destination = kinds.get(str(key).lower(), ("", False))
                check.parameter(value, kind, is_destination)
        return check.outside
    except Exception as exc:
        return [f"(could not check the file paths: {type(exc).__name__})"]
