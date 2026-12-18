# SPDX-License-Identifier: GPL-2.0-or-later
"""
Cross-Platform (Windows 10/11, macOS, Linux), Qt5/Qt6 & Main-Thread C++ SIP Safety Layer (`core/compat.py`).

Solves:
1. Main-Thread Qt/SIP C++ Affinity Guard (`is_main_qt_thread`, `capture_qgis_net_config`): prevents background
   Python worker threads from ever calling non-thread-safe `QgsSettings`, `QgsApplication`, or `QgsProviderMetadata` C++ APIs.
2. PyQt5 (QGIS 3.28-3.44) vs PyQt6 (QGIS 4.0+) enum scoping, `QMetaType`/`QVariant` field types, and `exec()`.
3. Windows NTFS mandatory file locking (`[WinError 32]`): open layers let go of a file before it is replaced or moved.
4. Windows RFC 8089 SQLite read-only URIs (`file:///C:/.../file.gpkg?mode=ro` & UNC shares).
5. Windows GDAL VSI forward-slash normalization (`/vsizip/C:/...`).
6. Cross-drive `os.path.relpath` protection (`C:\\` vs `D:\\` and UNC `\\\\server\\share`).
7. Win32 / NTFS filename sanitization (`CON`, `PRN`, `AUX`, `NUL`, `COM1..9`, `LPT1..9`, `<>:"/\\|?*`).
8. Windows Root CA Certificate Store (`ssl.enum_certificates("ROOT")`) + QGIS AuthManager CAs + QGIS Proxy support.
"""

from __future__ import annotations

from .brand import LOG_NAME, PRODUCT, UA_NAME

import logging

import gc
import ipaddress
import os
import pathlib
import re
import ssl
import sys
import threading
import urllib.parse
import urllib.request
from typing import Any

IS_WINDOWS = sys.platform.startswith("win") or os.name == "nt"
IS_MACOS = sys.platform == "darwin"
IS_LINUX = not IS_WINDOWS and not IS_MACOS

_WIN_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})
_WIN_ILLEGAL_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_HTTP_PROTO = "http://"
_HTTPS_PROTO = "https://"

_REMOTE_SLOW_PROVIDERS = frozenset({
    "wfs", "oapif", "wms", "wcs", "arcgisfeatureserver", "arcgismapserver",
    "sensorthings", "vectortile", "xyz", "cesiumtiles", "tiledscene",
})
_CANCEL_LOCK = threading.Lock()
_ACTIVE_CANCEL_EVENT: threading.Event | None = None


def set_active_cancel_event(ev: threading.Event | None) -> None:
    """Binds or clears the cooperative cancel event for the currently executing Main-Thread tool."""
    global _ACTIVE_CANCEL_EVENT
    with _CANCEL_LOCK:
        _ACTIVE_CANCEL_EVENT = ev


def is_run_cancelled() -> bool:
    """Returns True when the user clicked Stop on the active run."""
    with _CANCEL_LOCK:
        ev = _ACTIVE_CANCEL_EVENT
    return bool(ev is not None and ev.is_set())


def stop_and_wait_canvas_rendering() -> None:
    """
    Safely stops and awaits any in-flight background `QgsMapCanvas` render job on the Main Qt Thread.
    CRITICAL: Prevents OGR/GDAL/SQLite C++ handle race conditions and `SIGSEGV` crashes before
    removing layers, reading `.qgz` checkpoints, or starting an offscreen map render job.
    """
    if not is_main_qt_thread():
        return
    try:
        import qgis.utils
        iface = getattr(qgis.utils, "iface", None)
        mc = iface.mapCanvas() if (iface is not None and hasattr(iface, "mapCanvas")) else None
        if mc is not None:
            if hasattr(mc, "stopRendering"):
                mc.stopRendering()
            if hasattr(mc, "waitWhileRendering"):
                mc.waitWhileRendering()
    except Exception:
        logging.getLogger(LOG_NAME).debug("Canvas quiescence check skipped in %s", __name__)


def is_remote_or_slow_layer(layer: Any) -> bool:
    """True when `layer` is backed by a remote OGC/REST/Tile stream where uncached `featureCount()` blocks UI."""
    if layer is None:
        return False
    prov = str(getattr(layer, "providerType", lambda: "")() or "").strip().lower()
    if prov in _REMOTE_SLOW_PROVIDERS:
        return True
    if prov in ("postgres", "mssql", "oracle"):
        src = str(getattr(layer, "source", lambda: "")() or "").lower()
        if "estimatedmetadata=true" not in src and "select " in src:
            return True
    return False


def fast_feature_count(layer: Any) -> int | None:
    """
    Returns feature count immediately for local/indexed layers, or `None` for remote OGC (`OAPIF`, `WFS`,
    `SensorThings`, `ArcGIS REST`) and unindexed DB views so background telemetry never freezes QGIS.
    """
    if layer is None or not hasattr(layer, "featureCount"):
        return None
    if is_remote_or_slow_layer(layer):
        return None
    try:
        cnt = int(layer.featureCount())
        return cnt if cnt >= 0 else None
    except Exception:
        return None


def build_no_geom_request(
    field_indices: list[int] | None = None,
    expression: str = "",
    limit: int = 0,
) -> Any:
    """
    Builds an attribute-only `QgsFeatureRequest` (`NoGeometry` + column subsetting) so statistics and
    classification never deserialize multi-thousand-vertex geometries on the Main GUI Thread.
    """
    from qgis.core import QgsFeatureRequest

    req = QgsFeatureRequest()
    no_g = qgis_no_geometry_flag()
    if no_g is not None and hasattr(req, "setFlags"):
        req.setFlags(no_g)
    if field_indices is not None and hasattr(req, "setSubsetOfAttributes"):
        req.setSubsetOfAttributes([int(i) for i in field_indices if int(i) >= 0])
    if expression and hasattr(req, "setFilterExpression"):
        req.setFilterExpression(str(expression))
    if limit > 0 and hasattr(req, "setLimit"):
        req.setLimit(int(limit))
    return req


def run_processing_safe(alg_id: str, params: dict[str, Any], project: Any = None) -> dict[str, Any]:
    """
    Executes `processing.run` with an isolated `QgsProcessingContext` + cancellable `QgsProcessingFeedback`,
    and explicitly detaches output `QgsMapLayer` pointers from `context.temporaryLayerStore()` BEFORE
    `context` is destroyed by C++ (eliminating PyQGIS SIP Use-After-Free `SIGSEGV` crashes).
    """
    import processing
    import qgis.core as _qcore

    ctx_cls = getattr(_qcore, "QgsProcessingContext", None)
    fb_cls = getattr(_qcore, "QgsProcessingFeedback", None)
    map_lyr_cls = getattr(_qcore, "QgsMapLayer", None)
    proj_cls = getattr(_qcore, "QgsProject", None)

    if ctx_cls is None or fb_cls is None:
        return processing.run(alg_id, params)

    ctx = ctx_cls()
    proj = project if project is not None else (proj_cls.instance() if proj_cls is not None else None)
    if proj is not None and hasattr(ctx, "setProject"):
        ctx.setProject(proj)

    fb = fb_cls()
    if hasattr(fb, "progressChanged"):
        def _check_cancel(_prog: float = 0.0) -> None:
            if is_run_cancelled() and hasattr(fb, "cancel"):
                fb.cancel()
        try:
            fb.progressChanged.connect(_check_cancel)
        except Exception:
            logging.getLogger(LOG_NAME).debug("Feedback signal hook skipped in %s", __name__)

    alg = _threadable_algorithm(alg_id)
    if alg is not None:
        res = _run_as_task(alg, params, ctx, fb)
    else:
        res = processing.run(alg_id, params, context=ctx, feedback=fb)
    if is_run_cancelled():
        raise RuntimeError(f"Processing `{alg_id}` cancelled by user.")

    if isinstance(res, dict) and hasattr(ctx, "temporaryLayerStore"):
        tstore = ctx.temporaryLayerStore()
        if tstore is not None and hasattr(tstore, "takeMapLayer"):
            for val in res.values():
                if map_lyr_cls is not None and isinstance(val, map_lyr_cls):
                    try:
                        tstore.takeMapLayer(val)
                    except Exception:
                        logging.getLogger(LOG_NAME).debug("takeMapLayer skipped in %s", __name__)
    return res


def _threadable_algorithm(alg_id: str) -> Any:
    """The algorithm when it can run as a QGIS task (as the Processing dialog runs it), else None."""
    if not is_main_qt_thread():
        return None
    try:
        import qgis.core as qcore
        from qgis.core import QgsApplication, QgsProcessingAlgorithm
    except ImportError:
        return None
    if not hasattr(qcore, "QgsProcessingAlgRunnerTask"):
        return None
    alg = QgsApplication.processingRegistry().createAlgorithmById(alg_id)
    if alg is None:
        return None
    flag_enum = getattr(QgsProcessingAlgorithm, "Flag", QgsProcessingAlgorithm)
    no_threading = getattr(flag_enum, "FlagNoThreading", None)
    try:
        if no_threading is not None and alg.flags() & no_threading:
            return None
    except TypeError:
        return None
    return alg


def _run_as_task(alg: Any, params: dict[str, Any], ctx: Any, fb: Any) -> dict[str, Any]:
    """Runs `alg` in a QGIS task while QGIS keeps handling events, so the window stays usable and Stop works.

    Behaves like `processing.run`: the parameters are checked first, a failure raises QgsProcessingException
    with the messages of the algorithm, and output layers come back as layers owned by the caller."""
    from qgis.core import (QgsApplication, QgsMapLayer, QgsProcessingAlgRunnerTask, QgsProcessingException,
                           QgsProcessingOutputMapLayer, QgsProcessingOutputMultipleLayers,
                           QgsProcessingOutputRasterLayer, QgsProcessingOutputVectorLayer)
    from qgis.PyQt.QtCore import QEventLoop, QTimer

    ok, msg = alg.checkParameterValues(params, ctx)
    if not ok:
        raise QgsProcessingException(f"Unable to execute algorithm\n{msg}")
    errors: list[str] = []
    if hasattr(fb, "reportError"):
        original_report = fb.reportError

        def report(error: str, fatal: bool = False) -> None:
            errors.append(str(error))
            original_report(error, fatal)

        fb.reportError = report
    box: dict[str, Any] = {}
    loop = QEventLoop()

    def executed(successful: bool, results: dict[str, Any]) -> None:
        box["ok"], box["results"] = bool(successful), dict(results or {})
        loop.quit()

    def watch() -> None:
        if is_run_cancelled() and not fb.isCanceled():
            fb.cancel()

    task = QgsProcessingAlgRunnerTask(alg, params, ctx, fb)
    task.executed.connect(executed)
    poll = QTimer()
    poll.setInterval(100)
    poll.timeout.connect(watch)
    poll.start()
    QgsApplication.taskManager().addTask(task)
    if "ok" not in box:
        exec_dialog(loop)
    poll.stop()
    if not box.get("ok"):
        if is_run_cancelled() or fb.isCanceled():
            raise RuntimeError(f"Processing `{alg.id()}` cancelled by user.")
        detail = "\n".join(errors[-5:]) or "There were errors executing the algorithm."
        raise QgsProcessingException(detail)
    results = box["results"]
    for out in alg.outputDefinitions():
        value = results.get(out.name())
        if value is None:
            continue
        if isinstance(out, (QgsProcessingOutputVectorLayer, QgsProcessingOutputRasterLayer, QgsProcessingOutputMapLayer)):
            if not isinstance(value, QgsMapLayer) and (layer := ctx.takeResultLayer(value)) is not None:
                results[out.name()] = layer
        elif isinstance(out, QgsProcessingOutputMultipleLayers) and isinstance(value, list):
            results[out.name()] = [(ctx.takeResultLayer(v) or v) if not isinstance(v, QgsMapLayer) else v for v in value]
    return results


def is_main_qt_thread() -> bool:
    """Returns True ONLY when executing on the main Python / Qt GUI thread."""
    if threading.current_thread() is not threading.main_thread():
        return False
    try:
        from qgis.PyQt.QtCore import QCoreApplication, QThread
        app = QCoreApplication.instance()
        if app is not None and hasattr(app, "thread") and hasattr(QThread, "currentThread"):
            return QThread.currentThread() == app.thread()
    except Exception:
        logging.getLogger(LOG_NAME).debug("Handled non-fatal fallback in %s:%d", __name__, 54)
    return True


def qt_enum(owner: Any, scoped_path: str, fallback_attr: str = "") -> Any:
    """Resolves scoped PyQt6 enums (e.g. 'AlignmentFlag.AlignVCenter') with PyQt5 fallback."""
    cur = owner
    for part in scoped_path.split("."):
        cur = getattr(cur, part, None)
        if cur is None:
            break
    if cur is not None:
        return cur
    fb = fallback_attr or scoped_path.split(".")[-1]
    return getattr(owner, fb, None)


def exec_dialog(dialog: Any) -> int:
    """Executes a QDialog/QMenu across Qt6 (`exec`) and Qt5 (`exec_`)."""
    fn = getattr(dialog, "exec", None) or getattr(dialog, "exec_", None)
    return int(fn()) if callable(fn) else 0


def qgs_field(name: str, kind: str = "string", length: int = 0, prec: int = 0):
    """
    Constructs a `QgsField` cleanly across both Qt6 (`QMetaType.Type`) and Qt5 (`QVariant`).
    `kind`: 'double' | 'int' | 'long' | 'bool' | 'string' | 'date' | 'datetime'
    """
    from qgis.core import QgsField
    from qgis.PyQt import QtCore

    k = kind.strip().lower()
    qmetatype = getattr(QtCore, "QMetaType", None)
    mt_enum = getattr(qmetatype, "Type", None) if qmetatype is not None else None
    type_name = {
        "double": "double", "float": "double", "int": "integer", "integer": "integer", "long": "integer64",
        "bool": "boolean", "date": "date", "datetime": "datetime",
    }.get(k, "text")

    if mt_enum is not None:
        type_map = {
            "double": getattr(mt_enum, "Double", None),
            "float": getattr(mt_enum, "Double", None),
            "int": getattr(mt_enum, "Int", None),
            "integer": getattr(mt_enum, "Int", None),
            "long": getattr(mt_enum, "LongLong", None),
            "bool": getattr(mt_enum, "Bool", None),
            "string": getattr(mt_enum, "QString", None),
            "date": getattr(mt_enum, "QDate", None),
            "datetime": getattr(mt_enum, "QDateTime", None),
        }
        mt_val = type_map.get(k) or getattr(mt_enum, "QString", None)
        if mt_val is not None:
            try:
                return QgsField(name, mt_val, type_name, length, prec)
            except TypeError:
                logging.getLogger(LOG_NAME).debug("Handled non-fatal fallback in %s:%d", __name__, 105)

    from qgis.PyQt.QtCore import QVariant
    v_owner = getattr(QVariant, "Type", QVariant)
    v_map = {
        "double": getattr(v_owner, "Double"),
        "float": getattr(v_owner, "Double"),
        "int": getattr(v_owner, "Int"),
        "integer": getattr(v_owner, "Int"),
        "long": getattr(v_owner, "LongLong"),
        "bool": getattr(v_owner, "Bool"),
        "string": getattr(v_owner, "String"),
        "date": getattr(v_owner, "Date"),
        "datetime": getattr(v_owner, "DateTime"),
    }
    v_val = v_map.get(k, getattr(v_owner, "String"))
    return QgsField(name, v_val, type_name, length, prec)


def is_vector_layer(layer: Any) -> bool:
    """True when `layer` is a Vector layer across QGIS 4.x (`Qgis.LayerType.Vector`) and QGIS 3.28+."""
    if layer is None or not hasattr(layer, "type"):
        return False
    ltype = layer.type()
    try:
        from qgis.core import Qgis
        lt_enum = getattr(Qgis, "LayerType", None)
        if lt_enum is not None and hasattr(lt_enum, "Vector"):
            if ltype == lt_enum.Vector:
                return True
            if hasattr(lt_enum, "Raster") and ltype == lt_enum.Raster:
                return False
    except Exception:
        logging.getLogger(LOG_NAME).debug("Handled non-fatal fallback in %s:%d", __name__, 136)
    try:
        from qgis.core import QgsMapLayer
        vec_t = qt_enum(QgsMapLayer, "LayerType.VectorLayer", "VectorLayer")
        if vec_t is not None and ltype == vec_t:
            return True
    except Exception:
        logging.getLogger(LOG_NAME).debug("Handled non-fatal fallback in %s:%d", __name__, 143)
    return int(ltype) == 0 if isinstance(ltype, int) else False


def is_raster_layer(layer: Any) -> bool:
    """True when `layer` is a Raster layer across QGIS 4.x (`Qgis.LayerType.Raster`) and QGIS 3.28+."""
    if layer is None or not hasattr(layer, "type"):
        return False
    ltype = layer.type()
    try:
        from qgis.core import Qgis
        lt_enum = getattr(Qgis, "LayerType", None)
        if lt_enum is not None and hasattr(lt_enum, "Raster"):
            if ltype == lt_enum.Raster:
                return True
            if hasattr(lt_enum, "Vector") and ltype == lt_enum.Vector:
                return False
    except Exception:
        logging.getLogger(LOG_NAME).debug("Handled non-fatal fallback in %s:%d", __name__, 161)
    try:
        from qgis.core import QgsMapLayer
        ras_t = qt_enum(QgsMapLayer, "LayerType.RasterLayer", "RasterLayer")
        if ras_t is not None and ltype == ras_t:
            return True
    except Exception:
        logging.getLogger(LOG_NAME).debug("Handled non-fatal fallback in %s:%d", __name__, 168)
    return int(ltype) == 1 if isinstance(ltype, int) else False


def clean_attr_value(val: Any) -> Any:
    """Normalizes PyQGIS 4 (`qgis.core.NULL`) and PyQGIS 3 (`QVariant` NULL) feature values to Python `None`."""
    if val is None:
        return None
    try:
        from qgis.core import NULL as _QGIS_NULL
        if val == _QGIS_NULL:
            return None
    except Exception:
        logging.getLogger(LOG_NAME).debug("Handled non-fatal fallback in %s:%d", __name__, 181)
    if hasattr(val, "isNull") and callable(getattr(val, "isNull", None)):
        try:
            if val.isNull():
                return None
        except Exception:
            logging.getLogger(LOG_NAME).debug("Handled non-fatal fallback in %s:%d", __name__, 187)
    if str(type(val)).endswith("QVariant'>") and not val:
        return None
    if type(val).__name__ in ("QDate", "QDateTime", "QTime"):  # ISO text instead of "PyQt5.QtCore.QDate(2024, 1, 2)"
        from qgis.PyQt.QtCore import Qt

        return val.toString(qt_enum(Qt, "DateFormat.ISODate", "ISODate"))
    return val


def expression_problem(expression: str, layer: Any = None) -> str | None:
    """Why a QGIS expression cannot be trusted on this layer, or None. A typo in a field name otherwise
    gives NULL or no features at all, which reads like "there is no such data"."""
    from qgis.core import QgsExpression, QgsExpressionContext, QgsExpressionContextUtils, QgsFeatureRequest

    exp = QgsExpression(str(expression or ""))
    if exp.hasParserError():
        return f"Expression syntax error: {exp.parserErrorString()}"
    if layer is None or not hasattr(layer, "fields"):
        return None
    names = [f.name() for f in layer.fields()]
    unknown = sorted(c for c in exp.referencedColumns() if c not in names and c != QgsFeatureRequest.ALL_ATTRIBUTES)
    if unknown:
        return f"Unknown field {', '.join(repr(c) for c in unknown)} on layer '{layer.name()}'. Its fields are: {', '.join(names[:60])}"
    ctx = QgsExpressionContext(QgsExpressionContextUtils.globalProjectLayerScopes(layer))
    exp.prepare(ctx)
    for feature in layer.getFeatures(QgsFeatureRequest().setLimit(1)):
        ctx.setFeature(feature)
        exp.evaluate(ctx)
        if exp.hasEvalError():
            return f"Expression error on layer '{layer.name()}': {exp.evalErrorString()}"
    return None


def qgis_layout_mm_unit() -> Any:
    """Resolves layout millimeter unit across QGIS 4.x (`Qgis.LayoutUnit.Millimeters`) and QGIS 3.x."""
    try:
        from qgis.core import Qgis
        lu = getattr(Qgis, "LayoutUnit", None)
        if lu is not None and hasattr(lu, "Millimeters"):
            return lu.Millimeters
    except Exception:
        logging.getLogger(LOG_NAME).debug("Handled non-fatal fallback in %s:%d", __name__, 201)
    from qgis.core import QgsUnitTypes
    return qt_enum(QgsUnitTypes, "LayoutUnit.LayoutMillimeters", "LayoutMillimeters")


def render_unit(name: str) -> Any:
    """Unit of symbol and text sizes, "Millimeters" or "Points" (`Qgis.RenderUnit`, or `QgsUnitTypes` before QGIS 3.30)."""
    from qgis.core import Qgis, QgsUnitTypes

    units = getattr(Qgis, "RenderUnit", None)
    return getattr(units, name) if units is not None else getattr(QgsUnitTypes, f"Render{name}")


def qgis_no_geometry_flag() -> Any:
    """Resolves `NoGeometry` feature-request flag across QGIS 4.x (`Qgis.FeatureRequestFlag`) and QGIS 3.x."""
    try:
        from qgis.core import Qgis
        fr = getattr(Qgis, "FeatureRequestFlag", None)
        if fr is not None and hasattr(fr, "NoGeometry"):
            return fr.NoGeometry
    except Exception:
        logging.getLogger(LOG_NAME).debug("Handled non-fatal fallback in %s:%d", __name__, 214)
    from qgis.core import QgsFeatureRequest
    return qt_enum(QgsFeatureRequest, "Flag.NoGeometry", "NoGeometry")


def is_vector_export_success(err_code: Any) -> bool:
    """Checks `QgsVectorLayerExporter.exportLayer` result across QGIS 4.x (`Qgis.VectorExportResult`) and QGIS 3.x."""
    try:
        from qgis.core import Qgis
        ver = getattr(Qgis, "VectorExportResult", None)
        if ver is not None and hasattr(ver, "Success"):
            return err_code == ver.Success
    except Exception:
        logging.getLogger(LOG_NAME).debug("Handled non-fatal fallback in %s:%d", __name__, 227)
    try:
        from qgis.core import QgsVectorLayerExporter
        ok_c = qt_enum(QgsVectorLayerExporter, "ExportError.NoError", "NoError")
        if ok_c is not None:
            return err_code == ok_c
    except Exception:
        logging.getLogger(LOG_NAME).debug("Handled non-fatal fallback in %s:%d", __name__, 234)
    return err_code == 0


def make_coord_transform(src_crs: Any, dst_crs: Any, project: Any = None) -> Any:
    """Constructs `QgsCoordinateTransform` using `QgsCoordinateTransformContext` (non-deprecated in QGIS 4.x)."""
    from qgis.core import QgsCoordinateTransform, QgsProject
    proj = project if project is not None else QgsProject.instance()
    ctx = proj.transformContext() if (proj is not None and hasattr(proj, "transformContext")) else proj
    return QgsCoordinateTransform(src_crs, dst_crs, ctx)


def expand_clean_path(raw_path: str) -> str:
    """Expands user home and environment variables (`%APPDATA%`, `$HOME`) into a normalized OS path."""
    text = str(raw_path or "").strip()
    if not text:
        return ""
    return os.path.normpath(os.path.expanduser(os.path.expandvars(text)))


def norm_path_key(raw_path: str) -> str:
    """Case-folded, symlink-resolved key safe for Windows NTFS (`C:\\` == `c:\\`) and POSIX."""
    exp = expand_clean_path(raw_path)
    if not exp:
        return ""
    try:
        real = os.path.realpath(exp)
    except OSError:
        real = exp
    return os.path.normcase(os.path.normpath(real))


def is_subpath(child_path: str, parent_dir: str) -> bool:
    """True when `child_path` is equal to or strictly inside `parent_dir` (safe across Windows drives & UNCs)."""
    c_key = norm_path_key(child_path)
    p_key = norm_path_key(parent_dir)
    if not c_key or not p_key:
        return False
    try:
        return os.path.commonpath([c_key, p_key]) == p_key
    except ValueError:
        return False


def safe_relpath(target_path: str, base_dir: str) -> str:
    """Cross-drive safe `relpath` returning forward-slash display paths (never raises ValueError on Windows)."""
    if not target_path:
        return ""
    if not base_dir:
        return str(target_path).replace("\\", "/")
    try:
        rel = os.path.relpath(target_path, base_dir)
        return rel.replace("\\", "/")
    except ValueError:
        return os.path.normpath(target_path).replace("\\", "/")


def to_gdal_vsi_path(vsi_prefix: str, file_path: str, inner_subpath: str = "") -> str:
    """Formats a local Windows or POSIX file path for GDAL VSI (`/vsizip/`, `/vsigzip/`, `/vsitar/`)."""
    pref = "/" + str(vsi_prefix or "vsizip").strip("/")
    raw_s = str(file_path or "").strip()
    if (len(raw_s) >= 2 and raw_s[1] == ":") or raw_s.startswith("\\\\"):
        clean_p = raw_s.replace("\\", "/")
    else:
        clean_p = expand_clean_path(raw_s).replace("\\", "/")
    vsi_base = f"{pref}{clean_p}" if clean_p.startswith("/") else f"{pref}/{clean_p}"
    if inner_subpath:
        inner_clean = str(inner_subpath).replace("\\", "/").lstrip("/")
        vsi_base = f"{vsi_base}/{inner_clean}"
    return vsi_base


def to_sqlite_ro_uri(file_path: str, *, force_windows_style: bool = False) -> str:
    """Converts any local Windows, UNC, or POSIX path into an RFC 8089 SQLite read-only URI."""
    raw = str(file_path or "").strip()
    if force_windows_style or (len(raw) >= 2 and raw[1] == ":") or raw.startswith("\\\\"):
        p_win = pathlib.PureWindowsPath(raw)
        uri = p_win.as_uri()
    else:
        p = pathlib.Path(expand_clean_path(raw)).resolve()
        uri = p.as_uri()
    sep = "&" if "?" in uri else "?"
    return f"{uri}{sep}mode=ro"


def sanitize_windows_filename(name: str, fallback: str = "output") -> str:
    """Sanitizes arbitrary layer/table titles into safe NTFS/POSIX filenames (blocking CON/AUX/illegal chars)."""
    cleaned = _WIN_ILLEGAL_CHARS_RE.sub("_", str(name or "").strip())
    cleaned = cleaned.strip(" .")
    if not cleaned:
        cleaned = fallback
    stem, ext = os.path.splitext(cleaned)
    if stem.upper() in _WIN_RESERVED_NAMES:
        stem = f"_{stem}"
    safe = f"{stem[:120]}{ext[:16]}".strip(" .")
    return safe or fallback


def release_qgis_handle(*_objs: Any) -> None:
    """Forces immediate Python garbage collection so Windows NTFS releases `.gpkg`/`.shp`/`.tif` file handles."""
    gc.collect()


def layer_file(layer: Any) -> tuple[str, str]:
    """(local file, table name) a layer reads from; ("", "") for memory, server and online layers."""
    try:
        from qgis.core import QgsProviderRegistry

        provider, source = str(layer.providerType() or ""), str(layer.source() or "")
        parts = QgsProviderRegistry.instance().decodeUri(provider, source) or {}
        path = str(clean_attr_value(parts.get("path")) or "")
        if not path and provider in ("ogr", "gdal", "delimitedtext", "spatialite"):
            path = source.split("|", 1)[0].strip()
        return (path, str(clean_attr_value(parts.get("layerName")) or "")) if path else ("", "")
    except Exception as exc:
        logging.getLogger(LOG_NAME).debug("Could not read the source of a layer: %s", exc)
        return "", ""


def layers_on_paths(paths: list[str]) -> list[Any]:
    """Project layers that read from these files, or from a file inside one of these folders."""
    from qgis.core import QgsProject

    keys = [norm_path_key(p) for p in paths if p]
    found = []
    for layer in QgsProject.instance().mapLayers().values():
        path = layer_file(layer)[0]
        key = norm_path_key(path) if path else ""
        if key and any(key == k or key.startswith(k.rstrip("\\/") + os.sep) for k in keys):
            found.append(layer)
    return found


def unsaved_edits(layers: list[Any]) -> list[str]:
    """Names of the layers whose edits have not been saved yet."""
    return [lyr.name() for lyr in layers if is_vector_layer(lyr) and lyr.isEditable() and lyr.isModified()]


def close_connections(layer: Any) -> None:
    """
    Closes the file connections QGIS keeps for a layer it has read or drawn. Without this the file stays locked
    on Windows until the running tool has finished, even after the layer is gone.
    """
    provider = layer.dataProvider()
    if provider is not None and layer.providerType() == "ogr":
        provider.reloadData()


def detach_layers(layers: list[Any]) -> list[dict[str, Any]]:
    """
    Makes layers let go of their files, so Windows allows replacing or moving them. The layers stay in the
    project with their ID, style, joins and place; `reattach_canvas_layers` links them again.
    Unsaved edits are lost, so check `unsaved_edits` first.
    """
    if not layers or not is_main_qt_thread():
        return []
    stop_and_wait_canvas_rendering()
    records: list[dict[str, Any]] = []
    for layer in layers:
        vector, path = is_vector_layer(layer), layer_file(layer)[0]
        record = {
            "layer": layer,
            "name": layer.name(),
            "provider": layer.providerType(),
            "source": layer.source(),
            "path": path,
            "real_path": os.path.realpath(path),
            "crs": layer.crs(),
            "selection": list(layer.selectedFeatureIds()) if vector else [],
            "editing": bool(vector and layer.isEditable()),
        }
        if record["editing"]:
            layer.rollBack()
        blocked = layer.blockSignals(True)  # an open attribute table would open the file again, and then stay empty
        try:
            close_connections(layer)
            layer.setDataSource("", record["name"], record["provider"])
        finally:
            layer.blockSignals(blocked)
        records.append(record)
    gc.collect()
    return records


def detach_locked_canvas_layers(target_paths: list[str]) -> list[dict[str, Any]]:
    """Releases every project layer that reads from `target_paths` (see `detach_layers`)."""
    return detach_layers(layers_on_paths(target_paths)) if is_main_qt_thread() else []


def _relocated_source(record: dict[str, Any], new_path: str) -> str:
    """The layer source with its file path exchanged; table name, filter and options stay."""
    from qgis.core import QgsDataSourceUri, QgsProviderRegistry

    source, provider = record["source"], record["provider"]
    if source.lower().startswith("file:"):
        from qgis.PyQt.QtCore import QUrl

        url = bytes(QUrl.fromLocalFile(new_path).toEncoded()).decode("ascii")
        return url + "".join(source.partition("?")[1:])
    if provider == "spatialite":
        uri = QgsDataSourceUri(source)
        uri.setDatabase(new_path)
        return uri.uri(False)
    for slash in ("/", "\\"):
        old_text = record["path"].replace("\\", "/").replace("/", slash)
        hit = re.search(re.escape(old_text), source, re.IGNORECASE if IS_WINDOWS else 0)
        if hit:
            return source[:hit.start()] + new_path.replace("\\", "/").replace("/", slash) + source[hit.end():]
    registry = QgsProviderRegistry.instance()
    return registry.encodeUri(provider, {**registry.decodeUri(provider, source), "path": new_path})


def reattach_canvas_layers(
    records: list[dict[str, Any]],
    moved: dict[str, str] | None = None,
    same_content: bool = True,
) -> list[str]:
    """
    Links released layers to their file again and returns the names of those that can be read. `moved` maps old
    files or folders (full paths) to new ones. With `same_content=False` (the file was replaced) the CRS comes from
    the new file.
    """
    names: list[str] = []
    for record in records:
        layer = record["layer"]
        if not _is_qobj_alive(layer):
            continue
        source, real = record["source"], record["real_path"]
        for old, new in (moved or {}).items():
            if is_subpath(real, old):
                tail = real[len(old.rstrip("\\/")):].lstrip("\\/")
                source = _relocated_source(record, os.path.join(new, tail) if tail else new)
        layer.setDataSource(source, record["name"], record["provider"])
        if layer.isValid():
            if same_content:
                if layer.crs() != record["crs"]:
                    layer.setCrs(record["crs"])
                if record["selection"]:
                    layer.selectByIds(record["selection"])
            if record["editing"]:
                layer.startEditing()
            names.append(record["name"])
        else:
            layer.isValidChanged.emit()  # the release was silent, so the layer panel still shows the layer as available
        layer.triggerRepaint()
    return names


def move_to_trash(path: str) -> bool:
    """Moves a file or folder to the Recycle Bin (Trash). False when that is not possible; never deletes for good."""
    from qgis.PyQt.QtCore import QFile

    if not hasattr(QFile, "moveToTrash"):
        return False  # Qt older than 5.15
    result = QFile.moveToTrash(str(path))
    return bool(result[0] if isinstance(result, tuple) else result)


_BASEMAP_KEYWORDS: tuple[str, ...] = (
    "openstreetmap",
    "osm standard",
    "cartodb",
    "positron",
    "dark matter",
    "esri world imagery",
    "world_imagery",
    "opentopomap",
    "google satellite",
    "google maps",
    "google hybrid",
    "bing aerial",
    "basemap",
)

CARTOGRAPHIC_TIER_NAMES: dict[int, str] = {
    0: "point",
    1: "line",
    2: "polygon",
    3: "raster",
    4: "basemap",
    5: "table",
}


def is_basemap_layer(layer: Any) -> bool:
    """True when `layer` is an XYZ or Vector-Tile reference basemap (always stacked below analytical rasters)."""
    if layer is None:
        return False
    prov = str(getattr(layer, "providerType", lambda: "")() or "").lower()
    src = str(getattr(layer, "source", lambda: "")() or "").lower()
    name = str(getattr(layer, "name", lambda: "")() or "").lower()
    cls_name = type(layer).__name__.lower()
    if "vectortile" in prov or "vectortile" in cls_name:
        return True
    if "type=xyz" in src or "{z}/{x}/{y}" in src or "{z}/{y}/{x}" in src or "%7bz%7d" in src:
        return True
    if prov in ("wms", "xyz") and any(kw in name or kw in src for kw in _BASEMAP_KEYWORDS):
        return True
    return False


def layer_cartographic_rank(layer: Any) -> int:
    """
    Returns top-to-bottom QGIS Layer Panel rank (which renders bottom-to-top on Map Canvas):
      0 = Point / MultiPoint (top)
      1 = Line / MultiLineString
      2 = Polygon / MultiPolygon (Polygon)
      3 = Analytical Raster / 3D Tiled Scene (Raster — DEM, Orthophoto, NDVI, thematic WMS)
      4 = Reference Basemap (XYZ Tiles / Vector Tiles — always below analytical rasters)
      5 = Attribute-only / NoGeometry table (bottom of Layer Panel)
    """
    if layer is None:
        return 3
    if is_basemap_layer(layer):
        return 4
    if is_vector_layer(layer):
        gt = ""
        try:
            from qgis.core import QgsWkbTypes
            if hasattr(QgsWkbTypes, "geometryDisplayString"):
                gt = str(QgsWkbTypes.geometryDisplayString(layer.geometryType()) or "").strip().lower()
        except Exception:
            gt = ""
        if not gt:
            raw_gt = getattr(layer, "geometryType", lambda: 2)()
            if isinstance(raw_gt, int):
                gt = {0: "point", 1: "line", 2: "polygon", 3: "unknown", 4: "null"}.get(raw_gt, "polygon")
            else:
                gt = str(raw_gt).lower()
        if "point" in gt:
            return 0
        if "line" in gt:
            return 1
        if "polygon" in gt:
            return 2
        if any(k in gt for k in ("null", "nogeometry", "no geometry", "unknown")):
            return 5
        return 2
    if is_raster_layer(layer):
        return 3
    return 3


def _tree_node_effective_rank(node: Any) -> int | None:
    """Computes effective cartographic rank of a `QgsLayerTreeLayer` or non-empty `QgsLayerTreeGroup`."""
    if node is None:
        return None
    if hasattr(node, "layer") and callable(node.layer):
        lyr = node.layer()
        return layer_cartographic_rank(lyr) if lyr is not None else None
    if hasattr(node, "findLayers") and callable(node.findLayers):
        sub_ranks = [
            layer_cartographic_rank(sn.layer())
            for sn in (node.findLayers() or [])
            if hasattr(sn, "layer") and sn.layer() is not None
        ]
        if sub_ranks:
            return min(sub_ranks)
    return None


def add_layer_cartographic(project: Any, layer: Any, target_group: Any = None) -> Any:
    """
    Adds (or repositions) `layer` in `project` / `target_group` obeying cartographic z-order:
    - Bottom-to-top on Map Canvas (top-to-bottom in Layer Panel):
      Point (0) -> Line (1) -> Polygon (2) -> Analytical Raster (3) -> Basemap (4) -> Table (5)
    - Newly loaded layer of the same geometry tier is placed ABOVE older layers of that same tier
      (`ch_rank >= new_rank` inserts right before the first same-tier or lower-tier node).
    - C++ Bridge Safe: inserts/clones the destination node BEFORE removing any existing tree node so
      `QgsLayerTreeRegistryBridge` NEVER deletes the `QgsMapLayer` from `QgsProject` during repositioning.
    - Non-destructive: never scrambles or unpacks existing `Layer Groups` or existing manual layer arrangements.
    """
    if project is None or layer is None:
        return None

    lid = layer.id() if hasattr(layer, "id") else None
    already_registered = (
        lid is not None
        and hasattr(project, "mapLayer")
        and project.mapLayer(lid) is not None
    )
    if not already_registered:
        try:
            project.addMapLayer(layer, False)
        except TypeError:
            project.addMapLayer(layer)
            already_registered = True
        from .unsaved_work import remember_own_result

        remember_own_result(layer)

    root = project.layerTreeRoot() if hasattr(project, "layerTreeRoot") else None
    grp = target_group if target_group is not None else root
    if grp is None or not hasattr(grp, "children"):
        return None

    existing_node = None
    existing_parent = None
    was_visible = True
    if root is not None and hasattr(root, "findLayer") and lid is not None:
        existing_node = root.findLayer(lid)
        if existing_node is not None:
            if hasattr(existing_node, "isVisible"):
                was_visible = bool(existing_node.isVisible())
            existing_parent = existing_node.parent() if hasattr(existing_node, "parent") else grp

    new_rank = layer_cartographic_rank(layer)
    children = list(grp.children() or [])

    filtered_children = [ch for ch in children if ch is not existing_node]
    target_pos_filtered = len(filtered_children)
    for idx, ch in enumerate(filtered_children):
        ch_rank = _tree_node_effective_rank(ch)
        if ch_rank is not None and ch_rank >= new_rank:
            target_pos_filtered = idx
            break

    if existing_node is not None and existing_parent is grp:
        try:
            cur_idx = children.index(existing_node)
        except ValueError:
            cur_idx = -1
        if cur_idx == target_pos_filtered:
            return existing_node
        insert_idx = target_pos_filtered + (1 if (cur_idx >= 0 and cur_idx < target_pos_filtered) else 0)
    else:
        insert_idx = target_pos_filtered

    # CRITICAL: Insert new/cloned node FIRST before removing `existing_node` so QGIS's
    # `QgsLayerTreeRegistryBridge` never sees zero tree references and deletes the layer.
    node = None
    if existing_node is not None and hasattr(existing_node, "clone") and hasattr(grp, "insertChildNode"):
        stop_and_wait_canvas_rendering()
        clone = existing_node.clone()
        grp.insertChildNode(insert_idx, clone)
        node = clone
    elif hasattr(grp, "insertLayer"):
        node = grp.insertLayer(insert_idx, layer)
    elif hasattr(grp, "addLayer"):
        node = grp.addLayer(layer)

    if existing_node is not None and existing_parent is not None and hasattr(existing_parent, "removeChildNode"):
        if node is not None and node is not existing_node and _is_qobj_alive(existing_parent) and _is_qobj_alive(existing_node):
            cur_parent_children = list(existing_parent.children() or []) if hasattr(existing_parent, "children") else []
            if existing_node in cur_parent_children:
                existing_parent.removeChildNode(existing_node)

    if not was_visible and node is not None and hasattr(node, "setItemVisibilityChecked"):
        node.setItemVisibilityChecked(False)
    return node


def sync_canvas_after_layer_load(
    layer: Any,
    *,
    zoom_if_needed: bool = True,
    force_zoom: bool = False,
) -> dict[str, Any]:
    """
    Safely refreshes QGIS `mapCanvas` on the Main Qt Thread after loading a layer and zooms to
    the layer's CRS-transformed extent when requested or when the canvas extent is empty/disjoint.
    """
    if not is_main_qt_thread() or layer is None:
        return {"refreshed": False, "zoomed": False}
    try:
        import qgis.utils
        from qgis.core import QgsProject

        iface = getattr(qgis.utils, "iface", None)
        mc = iface.mapCanvas() if (iface is not None and hasattr(iface, "mapCanvas")) else None
        if mc is None:
            return {"refreshed": False, "zoomed": False}

        zoomed = False
        ext = layer.extent() if hasattr(layer, "extent") else None
        if ext is not None and not ext.isNull() and not ext.isEmpty():
            dst_crs = mc.mapSettings().destinationCrs() if hasattr(mc, "mapSettings") else None
            lyr_crs = layer.crs() if hasattr(layer, "crs") else None
            target_ext = ext
            if lyr_crs is not None and dst_crs is not None and lyr_crs.isValid() and dst_crs.isValid() and lyr_crs != dst_crs:
                xf = make_coord_transform(lyr_crs, dst_crs, QgsProject.instance())
                target_ext = xf.transformBoundingBox(ext)

            cur_ext = mc.extent() if hasattr(mc, "extent") else None
            cur_empty = cur_ext is None or cur_ext.isNull() or cur_ext.isEmpty()
            cur_disjoint = (
                not cur_empty
                and hasattr(cur_ext, "intersects")
                and not cur_ext.intersects(target_ext)
            )
            if force_zoom or (zoom_if_needed and (cur_empty or cur_disjoint)):
                if hasattr(target_ext, "scale"):
                    target_ext.scale(1.06)
                mc.setExtent(target_ext)
                zoomed = True

        if hasattr(mc, "refreshAllLayers"):
            mc.refreshAllLayers()
        elif hasattr(mc, "refresh"):
            mc.refresh()
        return {"refreshed": True, "zoomed": zoomed}
    except Exception:
        logging.getLogger(LOG_NAME).debug("Canvas sync skipped in %s", __name__)
        return {"refreshed": False, "zoomed": False}


def _is_qobj_alive(obj: Any) -> bool:
    """Returns False if a PyQt/SIP-wrapped C++ QObject has already been deleted."""
    if obj is None:
        return False
    try:
        from qgis.PyQt import sip as _sip
        return not _sip.isdeleted(obj)
    except Exception:
        return True


def sort_layer_tree_cartographic(group: Any = None, *, recursive: bool = True) -> list[str]:
    """
    C++-safe stable cartographic sort of an existing `QgsLayerTreeGroup` (or `QgsProject.instance().layerTreeRoot()`):
    - Orders top-to-bottom: Point -> Line -> Polygon -> Analytical Raster -> Basemap -> Table.
    - Python's stable sort preserves relative top-to-bottom recency order within each geometry tier.
    - Clones all nodes BEFORE calling `removeChildNode` so zero deleted C++ pointers are ever dereferenced.
    """
    notes: list[str] = []
    grp = group
    if grp is None:
        try:
            from qgis.core import QgsProject
            proj = QgsProject.instance()
            grp = proj.layerTreeRoot() if proj is not None else None
        except Exception:
            grp = None
    if grp is None or not hasattr(grp, "children"):
        return notes

    orig_children = list(grp.children() or [])
    if recursive:
        for ch in orig_children:
            if hasattr(ch, "children") and not (hasattr(ch, "layer") and callable(ch.layer)):
                notes.extend(sort_layer_tree_cartographic(ch, recursive=True))

    if len(orig_children) < 2:
        return notes

    def _sort_key(node: Any) -> int:
        r = _tree_node_effective_rank(node)
        return r if r is not None else 2

    cur_ranks = [_sort_key(c) for c in orig_children]
    sorted_children = sorted(orig_children, key=_sort_key)
    if cur_ranks != [_sort_key(c) for c in sorted_children]:
        if hasattr(orig_children[0], "clone") and hasattr(grp, "insertChildNode") and hasattr(grp, "removeChildNode"):
            stop_and_wait_canvas_rendering()
            clones = [c.clone() for c in sorted_children if _is_qobj_alive(c)]
            for idx, cl in enumerate(clones):
                grp.insertChildNode(idx, cl)
            for old_node in orig_children:
                if _is_qobj_alive(grp) and _is_qobj_alive(old_node):
                    cur_ch = list(grp.children() or [])
                    if old_node in cur_ch:
                        grp.removeChildNode(old_node)
            gname = grp.name() if (hasattr(grp, "name") and grp.name()) else "root"
            notes.append(f"Ordered Layer Panel ({gname}): Point -> Line -> Polygon -> Raster -> Basemap.")
    return notes


def capture_qgis_net_config() -> dict[str, Any]:
    """
    Captures QGIS proxy settings and `QgsAuthManager` trusted CA PEM strings into a pure-Python dict.
    MUST be called on the Main Qt Thread so background SSE threads never touch C++ `QgsSettings`/`QgsApplication`.
    """
    cfg: dict[str, Any] = {"proxy_url": "", "ca_pems": [], "no_proxy_urls": []}
    if not is_main_qt_thread():
        return cfg

    try:
        from qgis.core import QgsSettings
        qs = QgsSettings()
        if str(qs.value("proxy/proxyEnabled", "false")).lower() in ("true", "1", "yes"):
            p_host = str(qs.value("proxy/proxyHost", "") or "").strip()
            p_port = str(qs.value("proxy/proxyPort", "") or "").strip()
            p_user = str(qs.value("proxy/proxyUser", "") or "").strip()
            p_pass = str(qs.value("proxy/proxyPassword", "") or "").strip()
            if p_host and p_port:
                cred = f"{urllib.parse.quote(p_user)}:{urllib.parse.quote(p_pass)}@" if p_user else ""
                cfg["proxy_url"] = f"{_HTTP_PROTO}{cred}{p_host}:{p_port}"
            excluded = qs.value("proxy/noProxyUrls", []) or []  # Settings > Network: "Exclude URLs (starting with)"
            if isinstance(excluded, str):
                excluded = [excluded]
            cfg["no_proxy_urls"] = [str(u).strip() for u in excluded if str(u).strip()]
    except Exception:
        logging.getLogger(LOG_NAME).debug("Handled non-fatal fallback in %s:%d", __name__, 645)

    try:
        from qgis.core import QgsApplication
        auth_mgr = QgsApplication.authManager()
        if auth_mgr is not None and hasattr(auth_mgr, "trustedCaCerts"):
            pems: list[str] = []
            for cert in list(auth_mgr.trustedCaCerts() or []):
                pem_ba = cert.toPem()
                raw_b = bytes(pem_ba) if not isinstance(pem_ba, (bytes, bytearray)) else pem_ba
                pems.append(raw_b.decode("ascii", errors="ignore"))
            cfg["ca_pems"] = [p for p in pems if "BEGIN CERTIFICATE" in p]
    except Exception:
        logging.getLogger(LOG_NAME).debug("Handled non-fatal fallback in %s:%d", __name__, 658)

    return cfg


def build_qgis_ssl_context(extra_ca_pems: list[str] | None = None) -> ssl.SSLContext:
    """
    Builds an `ssl.SSLContext` trusting Python/certifi CAs, Windows Root & CA Certificate Stores
    (`ssl.enum_certificates` on Windows PCs), and pre-captured QGIS `QgsAuthManager` trusted CAs.
    Thread-safe: only queries `QgsApplication.authManager()` directly when running on the Main Qt Thread.
    """
    ctx = ssl.create_default_context()
    if hasattr(ssl, "TLSVersion") and hasattr(ctx, "minimum_version"):
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        import certifi  # type: ignore
        cafile = certifi.where()
        if cafile and os.path.isfile(cafile):
            ctx.load_verify_locations(cafile=cafile)
    except Exception:
        logging.getLogger(LOG_NAME).debug("Handled non-fatal fallback in %s:%d", __name__, 678)

    if IS_WINDOWS and hasattr(ssl, "enum_certificates"):
        for store_name in ("ROOT", "CA"):
            try:
                pem_chunks: list[str] = []
                for cert_bytes, encoding_type, _trust in ssl.enum_certificates(store_name):
                    if encoding_type == "x509_asn":
                        pem_chunks.append(ssl.DER_cert_to_PEM_cert(cert_bytes))
                if pem_chunks:
                    ctx.load_verify_locations(cadata="\n".join(pem_chunks))
            except Exception:
                logging.getLogger(LOG_NAME).debug("Handled non-fatal fallback in %s:%d", __name__, 690)

    pems = list(extra_ca_pems or [])
    if not pems and is_main_qt_thread():
        pems = capture_qgis_net_config().get("ca_pems") or []
    if pems:
        try:
            ctx.load_verify_locations(cadata="\n".join(pems))
        except Exception:
            logging.getLogger(LOG_NAME).debug("Handled non-fatal fallback in %s:%d", __name__, 699)
    return ctx


_LOCAL_NAME_SUFFIXES = (".local", ".lan", ".internal", ".home.arpa", ".localhost")


def is_local_host(host: str | None) -> bool:
    """True for this computer and the local network: loopback, private and link-local addresses, `localhost`,
    names without a dot (`gpu-box`) and local name suffixes such as `.local`."""
    name = str(host or "").strip().strip("[]").lower().rstrip(".")
    if not name:
        return False
    if name == "localhost" or name.endswith(_LOCAL_NAME_SUFFIXES):
        return True
    try:
        ip = ipaddress.ip_address(name)
    except ValueError:
        return "." not in name and ":" not in name
    return ip.is_loopback or ip.is_private or ip.is_link_local


def proxy_for_url(url: str, net_config: dict[str, Any] | None) -> str | None:
    """The QGIS proxy for `url`, or None: no proxy is set, the address is local, or it is on the QGIS exclude list."""
    proxy = str((net_config or {}).get("proxy_url") or "").strip()
    if not proxy or is_local_host(urllib.parse.urlsplit(str(url)).hostname):
        return None
    low = str(url).lower()
    if any(low.startswith(str(prefix).strip().lower()) for prefix in (net_config or {}).get("no_proxy_urls") or [] if str(prefix).strip()):
        return None
    return proxy


def open_url_with_qgis_net(
    req: urllib.request.Request,
    timeout: float = 120.0,
    net_config: dict[str, Any] | None = None,
):
    """Opens an HTTP/HTTPS `urllib.request.Request` safely from ANY thread using pre-captured `net_config`.

    Local addresses never go through a proxy, neither the QGIS one nor the one of Windows or the environment:
    a chat with a model on this computer must not leave it."""
    url_low = req.full_url.lower()
    if not url_low.startswith((_HTTP_PROTO, _HTTPS_PROTO)):
        raise ValueError(f"Blocked non-HTTP(S) URL scheme in request: {url_low[:24]}")
    handlers: list[Any] = []
    cfg = net_config if net_config is not None else (capture_qgis_net_config() if is_main_qt_thread() else {})

    proxy_url = proxy_for_url(req.full_url, cfg)
    if proxy_url:
        handlers.append(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
    elif is_local_host(urllib.parse.urlsplit(req.full_url).hostname) or str(cfg.get("proxy_url") or "").strip():
        handlers.append(urllib.request.ProxyHandler({}))  # direct: local, or excluded from the QGIS proxy

    if url_low.startswith(_HTTPS_PROTO):
        handlers.append(urllib.request.HTTPSHandler(context=build_qgis_ssl_context(cfg.get("ca_pems"))))

    opener = urllib.request.build_opener(*handlers)
    return opener.open(req, timeout=timeout)


_PLUGIN_META_CACHE: dict[str, str] | None = None


def get_plugin_metadata(force_reload: bool = False) -> dict[str, str]:
    """Reads `[general]` entries from the plugin's `metadata.txt` (single source of truth for version & links)."""
    global _PLUGIN_META_CACHE
    if _PLUGIN_META_CACHE is not None and not force_reload:
        return dict(_PLUGIN_META_CACHE)

    import configparser

    meta: dict[str, str] = {
        "name": PRODUCT,
        "version": "",
        "author": "Bakhtiar Arif",
        "license": "GPL-2.0-or-later",
        "qgisMinimumVersion": "3.28",
        "qgisMaximumVersion": "4.99",
    }
    meta_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "metadata.txt")
    if os.path.isfile(meta_path):
        try:
            cp = configparser.ConfigParser()
            cp.optionxform = str
            cp.read(meta_path, encoding="utf-8")
            if cp.has_section("general"):
                for k, v in cp.items("general"):
                    meta[k] = v.strip()
        except Exception as exc:
            logging.getLogger(LOG_NAME).debug("Failed reading metadata.txt: %s", exc)
    _PLUGIN_META_CACHE = dict(meta)
    return dict(meta)


def user_agent() -> str:
    """The User-Agent sent to web services: this plugin's name and version, as their usage policies ask."""
    return f"{UA_NAME}/{get_plugin_metadata().get('version') or '0'} (+https://plugins.qgis.org)"
