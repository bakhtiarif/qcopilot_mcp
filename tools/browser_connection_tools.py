# SPDX-License-Identifier: GPL-2.0-or-later
"""
4 Universal Polymorphic QGIS Browser Connection Tools for Q-Copilot MCP.

Covers all 13 QGIS Browser families + Databases:
- Databases (`postgres`, `mssql`, `oracle`, `spatialite`, `ogr`) with:
  * 2.5-second non-blocking TCP Pre-Flight Reachability Probe (prevents 60s libpq/ODBC UI freezes on Windows/macOS)
  * Cross-Dialect Read-Only SQL Guard (PostgreSQL/PostGIS, MS SQL T-SQL, Oracle PL/SQL, SpatiaLite)
- OGC Web Services (`wms`, `wcs`, `wfs`, `oapif` with `bbox` & `CQL2` pushdown)
- Tiles & Scenes (`xyz`, `vectortile` with MapLibre `styleUrl`, `tiledscene` 3D Tiles/I3S)
- Catalogs, Cloud & IoT (`stac`, `arcgisfeatureserver`, `arcgismapserver`, `cloud` `/vsis3|/vsigs|/vsiaz`, `sensorthings`)

Delegates authentication 100% to QGIS `QgsAuthManager` (`authcfg`) / Windows Integrated Auth without exposing secrets.
"""

from __future__ import annotations

import json
import logging
import re
import socket
import urllib.parse
import urllib.request
from typing import Any

_LOG = logging.getLogger("q_copilot_mcp")

from ..core.compat import add_layer_cartographic, is_vector_export_success, make_coord_transform, norm_path_key, open_url_with_qgis_net, sync_canvas_after_layer_load
from ..core.connected_sources import (
    DATABASE_PROVIDERS,
    BrowserConnectionEntry,
    ConnectedSourceStore,
    redact_connection_uri,
)
from ..core.safe_export import ExportError, export_tables, export_tool, refuse_unsaved, vector_layers
from ..core.settings import SettingsStore
from ..core.tool_registry import ToolRegistry, ToolSpec, arg_flag, tool_error

_HTTP_P = "http://"
_HTTPS_P = "https://"
_DEFAULT_DB_PORTS = {"postgres": 5432, "mssql": 1433, "oracle": 1521}

SQL_MUTATING_KEYWORDS_RE = re.compile(
    r"(?i)\b("
    r"INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|CREATE|GRANT|REVOKE|MERGE|REPLACE|UPSERT|"
    r"EXEC|EXECUTE|CALL|VACUUM|ATTACH|DETACH|COPY|ANALYZE|REINDEX|CLUSTER|LOCK|"
    r"OPENROWSET|OPENQUERY|OPENDATASOURCE|BULK|"
    r"UTL_HTTP|UTL_FILE|UTL_TCP|DBMS_SCHEDULER|DBMS_SQL"
    r")\b"
)
# A word that is also a statement, but fine as a function: replace('a', 'b'). Checked as a statement only.
_FUNCTION_TOO = frozenset({"REPLACE"})
# Functions that write, read files of the server, stop sessions or run a second query given as text
_DANGEROUS_FUNCTION_RE = re.compile(
    r"(?i)\b("
    r"load_extension|writefile|readfile|edit|fts3_tokenizer|"  # SQLite
    r"Drop(?:Geo)?Table|Rename(?:Table|Column)|AddGeometryColumn|RecoverGeometryColumn|DiscardGeometryColumn|"
    r"CreateSpatialIndex|DisableSpatialIndex|CreateMbrCache|InitSpatialMetadata\w*|UpdateLayerStatistics|"
    r"(?:Import|Export)\w+|BlobToFile|gpkg(?:Add|Create|Insert)\w*|ElementaryGeometries|DropVirtualGeometry|"  # SpatiaLite / GeoPackage
    r"pg_read_file|pg_read_binary_file|pg_ls_\w+|pg_stat_file|pg_terminate_backend|pg_cancel_backend|pg_reload_conf|"
    r"pg_rotate_logfile|pg_sleep\w*|pg_advisory\w*|pg_switch_wal|pg_promote|pg_create\w*|pg_drop\w*|pg_logical\w*|"
    r"lo_\w+|dblink\w*|setval|nextval|set_config|query_to_xml\w*|query_to_xmlschema|cursor_to_xml\w*|"  # PostgreSQL
    r"xp_\w+|sp_\w+|"  # SQL Server
    r"DBMS_\w+|UTL_\w+|SYS\.\w+"  # Oracle
    r")\s*\("
)
_STATEMENT_START_RE = re.compile(r"(?i)^(SELECT|WITH|EXPLAIN|SHOW|PRAGMA\s+table_info)\b")
_SELECT_INTO_RE = re.compile(r"(?is)\bSELECT\b[\s\S]+?\bINTO\b\s+[A-Za-z0-9_\[\]\"\.#]+")
_DOLLAR_TAG_RE = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")


def mask_sql(sql: str) -> tuple[str, str]:
    """(the SQL with comments removed and every literal or quoted name replaced, problem). Read left to right as
    the database does, so that '--' or '/*' inside a text cannot hide the rest of the statement."""
    text = str(sql or "")
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if text.startswith("--", i):
            end = text.find("\n", i)
            i = n if end < 0 else end
            out.append(" ")
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            if end < 0:
                return "", "The SQL has a comment that is never closed."
            i = end + 2
            out.append(" ")
        elif c == "'":
            backslash = i > 0 and text[i - 1] in "eE" and (i < 2 or not (text[i - 2].isalnum() or text[i - 2] == "_"))
            j = i + 1
            while True:
                if j >= n:
                    return "", "The SQL has a text in quotes that is never closed."
                if backslash and text[j] == "\\":
                    j += 2
                elif text[j] == "'":
                    if text.startswith("''", j):
                        j += 2
                    else:
                        break
                else:
                    j += 1
            out.append("''")
            i = j + 1
        elif c in '"`[':
            close = {'"': '"', "`": "`", "[": "]"}[c]
            j = i + 1
            while True:
                end = text.find(close, j)
                if end < 0:
                    return "", "The SQL has a quoted name that is never closed."
                if close == '"' and text.startswith('""', end):
                    j = end + 2
                    continue
                break
            out.append(' "q" ')
            i = end + 1
        elif c == "$" and (m := _DOLLAR_TAG_RE.match(text, i)) and not (i and (text[i - 1].isalnum() or text[i - 1] == "_")):
            end = text.find(m.group(0), m.end())
            if end < 0:
                return "", "The SQL has a $$ text that is never closed."
            out.append("''")
            i = end + len(m.group(0))
        else:
            out.append(c)
            i += 1
    return "".join(out), ""


def _danger_in(masked: str) -> str:
    for hit in SQL_MUTATING_KEYWORDS_RE.finditer(masked):
        word = hit.group(1).upper()
        if word in _FUNCTION_TOO and re.match(r"\s*\(", masked[hit.end():]):
            continue
        return f"Mutating or external-access SQL keyword `{word}` is strictly blocked on Read-Only connections."
    hit = _DANGEROUS_FUNCTION_RE.search(masked)
    if hit:
        return f"The function `{hit.group(1)}` can change data or reach files on the server, so it is blocked in read-only SQL."
    if _SELECT_INTO_RE.search(masked):
        return "`SELECT ... INTO <table>` creates a new table in T-SQL/PostgreSQL and is blocked on Read-Only connections."
    return ""


def is_readonly_sql_safe(sql: str) -> tuple[bool, str]:
    """
    Cross-dialect static Read-Only SQL validator for PostgreSQL, MS SQL Server (T-SQL),
    Oracle (PL/SQL), and SpatiaLite/GeoPackage. Only a second line of defence: queries that pass it run
    on a read-only opened file or, in PostgreSQL, as a subquery (see `readonly_sql_for`).
    """
    masked, problem = mask_sql(sql)
    if problem:
        return (False, problem)
    statements = [s.strip() for s in masked.split(";") if s.strip()]
    if not statements:
        return (False, "SQL query cannot be empty.")
    if len(statements) > 1:
        return (False, "Multi-statement SQL (`;`) is blocked in Read-Only queries; send a single SELECT/WITH/EXPLAIN query.")
    stmt = statements[0]
    if not _STATEMENT_START_RE.match(stmt):
        return (False, "Only read-only `SELECT`, `WITH ... SELECT`, or `EXPLAIN` queries are permitted on Read-Only connections.")
    danger = _danger_in(stmt)
    return (False, danger) if danger else (True, "")


def readonly_sql_for(provider: str, sql: str) -> str:
    """The query as it is sent for reading. PostgreSQL refuses INSERT, UPDATE and DELETE inside a subquery, also in a
    WITH, so a statement the filter missed fails there instead of changing data."""
    text = str(sql or "").strip()
    masked, _problem = mask_sql(text)
    if provider == "postgres" and re.match(r"(?i)^\s*(SELECT|WITH)\b", masked):
        body = text.rstrip().rstrip(";") if masked.rstrip().endswith(";") else text
        return "\n".join(("SELECT * FROM (", body, ") AS q_copilot_read"))  # the query text itself is unchanged
    return text


def is_where_filter_safe(where_clause: str) -> tuple[bool, str]:
    """Static read-only validator for SQL WHERE pushdown predicates without dynamic SELECT construction."""
    masked, problem = mask_sql(where_clause)
    if problem:
        return (False, problem)
    cleaned = masked.strip()
    if not cleaned:
        return (True, "")
    if ";" in cleaned:
        return (False, "Semicolons (`;`) are blocked in WHERE filters.")
    danger = _danger_in(cleaned)
    return (False, f"Blocked in Read-Only WHERE filters: {danger}") if danger else (True, "")


def check_tcp_host_reachable(host: str, port: int, timeout_sec: float = 2.5) -> tuple[bool, str]:
    """Fast non-blocking TCP reachability check so offline DBs/VPNs never freeze QGIS's main Qt thread."""
    h = str(host or "").strip()
    if not h or h.startswith("/"):
        return (True, "")  # Unix domain socket or local file
    # Strip MS SQL named instance suffix (`SERVER\SQLEXPRESS` -> `SERVER`)
    if "\\" in h:
        h = h.split("\\", 1)[0].strip()
    if not h:
        return (True, "")
    try:
        with socket.create_connection((h, int(port)), timeout=timeout_sec):
            return (True, "")
    except OSError as exc:
        return (False, f"Database host `{h}:{port}` is unreachable within {timeout_sec:.1f}s ({exc}). Ensure the database service or VPN is running.")


def _preflight_db_connection(entry: BrowserConnectionEntry, conn: Any) -> str | None:
    """Verifies network reachability before invoking C++ `QgsAbstractDatabaseProviderConnection` methods."""
    if entry.provider not in _DEFAULT_DB_PORTS:
        return None
    raw_uri = ""
    try:
        raw_uri = str(conn.uri() or "")
    except Exception:
        return None
    host = ""
    port = _DEFAULT_DB_PORTS[entry.provider]
    try:
        from qgis.core import QgsDataSourceUri
        ds = QgsDataSourceUri(raw_uri)
        host = str(ds.host() or "").strip()
        if ds.port() and str(ds.port()).isdigit():
            port = int(ds.port())
    except Exception:
        m_h = re.search(r"\bhost=([^\s']+)", raw_uri)
        m_p = re.search(r"\bport=(\d+)", raw_uri)
        host = m_h.group(1).strip("'\"") if m_h else ""
        if m_p:
            port = int(m_p.group(1))

    if not host:
        host = "127.0.0.1" if entry.provider == "postgres" and "service=" not in raw_uri else ""
    if host:
        ok, err_msg = check_tcp_host_reachable(host, port, timeout_sec=2.5)
        if not ok:
            return err_msg
    return None


def _open_db_connection(entry: BrowserConnectionEntry):
    from qgis.core import QgsProviderRegistry
    md = QgsProviderRegistry.instance().providerMetadata(entry.provider)
    if md is None:
        raise RuntimeError(f"QGIS provider '{entry.provider}' is not installed.")
    conns = md.connections(True) or {}
    conn = conns.get(entry.name)
    if conn is None and hasattr(md, "findConnection"):
        conn = md.findConnection(entry.name)
    if conn is None:
        raise RuntimeError(f"Saved {entry.provider} connection '{entry.name}' not found in QGIS registry.")
    reach_err = _preflight_db_connection(entry, conn)
    if reach_err:
        raise RuntimeError(reach_err)
    return conn


def _list_sources(args: dict[str, Any], settings: SettingsStore) -> dict[str, Any]:
    store = ConnectedSourceStore(settings)
    prov_filter = str(args.get("provider") or "").strip().lower()
    active = store.active_connections()
    if prov_filter:
        active = [c for c in active if c.provider == prov_filter]
    total_saved = len(store.list_merged_connections())
    return {
        "active_count": len(active),
        "total_discovered_in_qgis_browser": total_saved,
        "connections": [c.to_public_dict() for c in active],
        "note": (
            "If a needed QGIS Browser connection is not listed above, ask the user to open the Q-Copilot MCP panel in QGIS, click the Data Connections button, and check 'Active' next to that connection."
            if total_saved > len(active)
            else ""
        ),
    }


_OWS_BLOCK_RE = re.compile(
    r"<(?:[A-Za-z0-9_]+:)?(Layer|FeatureType|CoverageSummary)\b[^>]*>([\s\S]*?)</(?:[A-Za-z0-9_]+:)?\1>",
    re.IGNORECASE,
)
_OWS_NAME_RE = re.compile(
    r"<(?:[A-Za-z0-9_]+:)?(?:Name|Identifier|CoverageId)\b[^>]*>([^<]+)</",
    re.IGNORECASE,
)
_OWS_TITLE_RE = re.compile(r"<(?:[A-Za-z0-9_]+:)?Title\b[^>]*>([^<]*)</", re.IGNORECASE)


def is_cog_or_geotiff_href(href: str) -> bool:
    """Detects GeoTIFF / Cloud-Optimized GeoTIFF (COG) URLs reliably even when signed with query parameters."""
    raw = str(href or "").strip()
    if not raw:
        return False
    clean_path = urllib.parse.urlsplit(raw).path.lower()
    return clean_path.endswith((".tif", ".tiff", ".vrt"))


def build_ogc_wfs_oapif_uri(
    *,
    provider: str,
    raw_url: str,
    typename: str,
    authcfg: str = "",
    where_filter: str = "",
    clip_bbox: bool = False,
    raw_params: dict[str, Any] | None = None,
    page_size: int = 1000,
    max_features: int = 0,
) -> str:
    """
    Constructs an OGC-compliant `QgsDataSourceUri` for `OGC API - Features` (`OAPIF`, default `OGC:CRS84` lon/lat
    with `links[rel='next']` pagination) and `OGC WFS` (`1.0`/`1.1`/`2.0` axis-aware) without raw quote injection.
    """
    from qgis.core import QgsDataSourceUri

    rp = raw_params or {}
    ds = QgsDataSourceUri()
    ds.setParam("url", str(raw_url).strip())
    ds.setParam("typename", str(typename).strip())
    ds.setParam("pagingEnabled", str(rp.get("pagingEnabled") or "true"))
    eff_page = int(rp.get("pageSize")) if str(rp.get("pageSize") or "").isdigit() else max(50, int(page_size or 1000))
    ds.setParam("pageSize", str(eff_page))
    if max_features and int(max_features) > 0:
        ds.setParam("maxNumFeatures", str(int(max_features)))
    if clip_bbox:
        ds.setParam("restrictToRequestBBOX", "1")
    if provider == "wfs" and rp.get("version"):
        ds.setParam("version", str(rp["version"]))
    for axis_k in ("InvertAxisOrientation", "IgnoreAxisOrientation", "preferCoordinatesForWfsT11"):
        if rp.get(axis_k):
            ds.setParam(axis_k, str(rp[axis_k]))
    if authcfg:
        ds.setAuthConfigId(authcfg)
    if where_filter:
        ds.setSql(str(where_filter))
    return ds.uri(False)


def _fetch_ows_capabilities_xml(url: str, service: str, net_config: dict[str, Any] | None = None) -> str:
    sep = "&" if "?" in url else "?"
    cap_url = url if "getcapabilities" in url.lower() else f"{url}{sep}SERVICE={service.upper()}&REQUEST=GetCapabilities"
    req = urllib.request.Request(cap_url, headers={"User-Agent": "QCopilot-QGIS/1.0"})
    with open_url_with_qgis_net(req, timeout=15.0, net_config=net_config) as resp:
        return resp.read(6 * 1024 * 1024).decode("utf-8", errors="replace")


def _parse_ows_capabilities_regex(xml_text: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for m_blk in _OWS_BLOCK_RE.finditer(xml_text):
        inner = m_blk.group(2)
        m_nm = _OWS_NAME_RE.search(inner)
        if m_nm and m_nm.group(1).strip():
            m_ttl = _OWS_TITLE_RE.search(inner)
            items.append({
                "name": m_nm.group(1).strip(),
                "title": m_ttl.group(1).strip() if m_ttl else "",
            })
            if len(items) >= 80:
                break
    return items


def _inspect_ows_capabilities(url: str, service: str, prefetched_xml: str = "") -> list[dict[str, Any]]:
    """Parses OWS GetCapabilities XML safely via Qt C++ QDomDocument (zero stdlib xml XXE risk) with regex fallback."""
    from qgis.PyQt.QtXml import QDomDocument

    xml_text = prefetched_xml or _fetch_ows_capabilities_xml(url, service)

    items: list[dict[str, Any]] = []
    doc = QDomDocument()
    if hasattr(doc, "setContent") and doc.setContent(xml_text):
        for tag_name in ("Layer", "FeatureType", "CoverageSummary"):
            nodes = doc.elementsByTagName(tag_name)
            for idx in range(nodes.count()):
                el = nodes.at(idx).toElement()
                nm = ""
                ttl = ""
                child = el.firstChildElement()
                while not child.isNull():
                    ctag = child.tagName().split(":")[-1]
                    if ctag in ("Name", "Identifier", "CoverageId") and not nm:
                        nm = (child.text() or "").strip()
                    elif ctag == "Title" and not ttl:
                        ttl = (child.text() or "").strip()
                    child = child.nextSiblingElement()
                if nm:
                    items.append({"name": nm, "title": ttl})
                    if len(items) >= 80:
                        return items
        return items

    return _parse_ows_capabilities_regex(xml_text)


def _inspect_json_endpoint(url: str, net_config: dict[str, Any] | None = None) -> Any:
    req = urllib.request.Request(url, headers={"Accept": "application/json, application/geo+json", "User-Agent": "QCopilot-QGIS/1.0"})
    with open_url_with_qgis_net(req, timeout=15.0, net_config=net_config) as resp:
        return json.loads(resp.read(4 * 1024 * 1024).decode("utf-8", errors="replace"))


def prefetch_connection_catalog(
    args: dict[str, Any],
    settings: SettingsStore,
    net_config: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """
    Pure-Python background worker pre-fetcher (ZERO `qgis.core` / `PyQt` C++ calls!):
    Fetches HTTP OGC API `/collections`, STAC, ArcGIS REST `?f=json`, or OWS `GetCapabilities` XML
    off the Main Qt Thread so slow remote servers never freeze QGIS UI.
    """
    store = ConnectedSourceStore(settings)
    entry, err = store.resolve_active(str(args.get("connection") or ""), str(args.get("provider") or ""), require_write=False)
    if err or entry is None or entry.provider in DATABASE_PROVIDERS:
        return None
    raw_url = str((entry.raw_params or {}).get("url") or "").strip()
    if not raw_url:
        return None
    prov = entry.provider
    try:
        if prov in ("oapif", "stac"):
            return {"kind": "json", "data": _inspect_json_endpoint(raw_url.rstrip("/") + "/collections", net_config=net_config)}
        if prov in ("arcgisfeatureserver", "arcgismapserver"):
            sep = "&" if "?" in raw_url else "?"
            return {"kind": "json", "data": _inspect_json_endpoint(f"{raw_url}{sep}f=json", net_config=net_config)}
        if prov in ("wms", "wfs", "wcs"):
            return {"kind": "xml", "xml": _fetch_ows_capabilities_xml(raw_url, prov, net_config=net_config)}
    except Exception as exc:
        return {"kind": "error", "error": str(exc)}
    return None


def _inspect_catalog(args: dict[str, Any], settings: SettingsStore) -> dict[str, Any]:
    store = ConnectedSourceStore(settings)
    entry, err = store.resolve_active(str(args.get("connection") or ""), str(args.get("provider") or ""), require_write=False)
    if err or entry is None:
        return tool_error(err or "Connection not found.", code="CONNECTION_DENIED")

    prov = entry.provider
    schema_filter = str(args.get("schema") or "").strip()

    if prov in DATABASE_PROVIDERS:
        try:
            conn = _open_db_connection(entry)
            schemas = []
            try:
                schemas = list(conn.schemas() or [])
            except Exception:
                schemas = [""]
            target_schemas = [schema_filter] if schema_filter else (schemas[:12] if schemas else [""])
            tables_out: list[dict[str, Any]] = []
            for sch in target_schemas:
                try:
                    tbls = conn.tables(sch) if sch else conn.tables()
                except Exception:
                    logging.getLogger("q_copilot_mcp").debug("Skipped item on fallback in %s:%d", __name__, 272)
                    continue
                for t in tbls:
                    crs_list = []
                    try:
                        crs_list = [c.authid() for c in (t.crsList() or []) if c.authid()]
                    except Exception:
                        logging.getLogger("q_copilot_mcp").debug("Handled non-fatal fallback in %s:%d", __name__, 278)
                    tables_out.append({
                        "schema": t.schema() or None,
                        "table": t.tableName(),
                        "geometry_column": t.geometryColumn() or None,
                        "primary_key": list(t.primaryKeyColumns() or []),
                        "crs": crs_list,
                        "comment": t.comment() or "",
                    })
                    if len(tables_out) >= 120:
                        break
            return {
                "connection": entry.to_public_dict(),
                "schemas": schemas[:30],
                "table_count": len(tables_out),
                "tables": tables_out,
            }
        except Exception as exc:
            return tool_error(
                f"Database catalog inspection failed on '{entry.name}': {redact_connection_uri(str(exc))}",
                code="DATABASE_UNREACHABLE_OR_AUTH",
            )

    raw_url = str((entry.raw_params or {}).get("url") or "").strip()
    pre = args.get("_prefetched") if isinstance(args.get("_prefetched"), dict) else None
    if pre and pre.get("kind") == "error":
        return tool_error(f"Remote catalog query failed on '{entry.name}': {pre.get('error')}")

    if prov in ("oapif", "stac") and raw_url:
        try:
            data = pre["data"] if (pre and pre.get("kind") == "json") else _inspect_json_endpoint(raw_url.rstrip("/") + "/collections")
            cols = [
                {"id": c.get("id"), "title": c.get("title") or c.get("id"), "description": str(c.get("description") or "")[:160]}
                for c in (data.get("collections") or [])[:60]
                if isinstance(c, dict)
            ]
            return {"connection": entry.to_public_dict(), "collections_count": len(cols), "collections": cols}
        except Exception as exc:
            return tool_error(f"Failed inspecting {prov.upper()} collections: {exc}")

    if prov == "sensorthings":
        entities = ["Thing", "Location", "HistoricalLocation", "Datastream", "Sensor", "ObservedProperty", "Observation", "FeatureOfInterest", "MultiDatastream"]
        return {
            "connection": entry.to_public_dict(),
            "supported_entities": entities,
            "usage_hint": "Pass `layer_or_table='Location'` or `'Thing'` or `'Datastream'` with `filter` (OData $filter) and `limit_to_canvas_bbox=True` in `connection_load_to_canvas`.",
        }

    if prov in ("arcgisfeatureserver", "arcgismapserver") and raw_url:
        try:
            sep = "&" if "?" in raw_url else "?"
            data = pre["data"] if (pre and pre.get("kind") == "json") else _inspect_json_endpoint(f"{raw_url}{sep}f=json")
            layers = [{"id": lyr.get("id"), "name": lyr.get("name"), "geometryType": lyr.get("geometryType")} for lyr in (data.get("layers") or [])[:80]]
            services = data.get("services") or []
            return {"connection": entry.to_public_dict(), "layers": layers, "services": services[:50]}
        except Exception as exc:
            return tool_error(f"ArcGIS REST catalog query failed: {exc}")

    if prov in ("wms", "wfs", "wcs") and raw_url:
        try:
            pre_xml = str(pre.get("xml") or "") if (pre and pre.get("kind") == "xml") else ""
            items = _inspect_ows_capabilities(raw_url, prov, prefetched_xml=pre_xml)
            return {"connection": entry.to_public_dict(), "layers_count": len(items), "layers": items}
        except Exception as exc:
            return tool_error(f"{prov.upper()} GetCapabilities failed: {exc}")

    return {
        "connection": entry.to_public_dict(),
        "ready_to_load": True,
        "parameters": {k: redact_connection_uri(str(v)) for k, v in (entry.raw_params or {}).items() if v},
    }


def _canvas_wgs84_bbox() -> tuple[float, float, float, float] | None:
    try:
        import qgis.utils
        from qgis.core import QgsCoordinateReferenceSystem, QgsProject
        iface = getattr(qgis.utils, "iface", None)
        if iface is None or iface.mapCanvas() is None:
            return None
        mc = iface.mapCanvas()
        ext = mc.extent()
        if ext.isNull() or ext.isEmpty():
            return None
        ms = mc.mapSettings()
        crs = ms.destinationCrs()
        wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
        if crs.isValid() and crs != wgs84:
            xf = make_coord_transform(crs, wgs84, QgsProject.instance())
            ext = xf.transformBoundingBox(ext)
        return (float(ext.xMinimum()), float(ext.yMinimum()), float(ext.xMaximum()), float(ext.yMaximum()))
    except Exception:
        return None


def _unknown_columns(layer: Any, where_filter: str) -> list[str]:
    """Columns a filter names that the layer lacks. A filter in the database's own SQL dialect, which QGIS cannot parse,
    is left to the database."""
    from qgis.core import QgsExpression, QgsFeatureRequest

    expr = QgsExpression(where_filter)
    if expr.hasParserError():
        return []
    names = {name.lower() for name in layer.fields().names()}
    return sorted(col for col in expr.referencedColumns()
                  if col and col != QgsFeatureRequest.ALL_ATTRIBUTES and col.lower() not in names)


def _load_connection_layer(args: dict[str, Any], settings: SettingsStore) -> dict[str, Any]:
    from qgis.core import QgsDataSourceUri, QgsProject, QgsRasterLayer, QgsVectorLayer

    store = ConnectedSourceStore(settings)
    entry, err = store.resolve_active(str(args.get("connection") or ""), str(args.get("provider") or ""), require_write=False)
    if err or entry is None:
        return tool_error(err or "Connection not found.", code="CONNECTION_DENIED")

    prov = entry.provider
    target_item = str(args.get("layer_or_table") or "").strip()
    schema = str(args.get("schema") or "").strip()
    where_filter = str(args.get("filter") or "").strip()
    display_name = str(args.get("output_name") or target_item or entry.name).strip()
    clip_bbox = bool(args.get("limit_to_canvas_bbox", False))
    raw_p = entry.raw_params or {}
    raw_url = str(raw_p.get("url") or "").strip()
    authcfg = entry.authcfg

    proj = QgsProject.instance()
    lyr = None

    if prov in DATABASE_PROVIDERS:
        if not target_item:
            return tool_error("Specify `layer_or_table` (call `connection_inspect_catalog` first to see available tables).")
        try:
            if where_filter:
                ok_sql, sql_err = is_where_filter_safe(where_filter)
                if not ok_sql:
                    return tool_error(f"Unsafe WHERE filter blocked: {sql_err}")
            conn = _open_db_connection(entry)
            lyr = QgsVectorLayer(conn.tableUri(schema, target_item), display_name, prov)
        except Exception as exc:
            return tool_error(f"Failed loading database table '{target_item}': {redact_connection_uri(str(exc))}")
        # the filter is set on the loaded layer: GeoPackage and SpatiaLite URIs (path|layername=...) have no SQL part.
        # OGR accepts a filter on a column that does not exist and simply returns nothing, so the columns are checked first.
        unknown = _unknown_columns(lyr, where_filter) if where_filter and lyr.isValid() else []
        if unknown:
            return tool_error(f"The filter names column(s) that '{target_item}' does not have: {', '.join(unknown)}.", code="BAD_FILTER",
                              suggestion=f"Columns: {', '.join(lyr.fields().names()[:40])}.")
        if where_filter and lyr.isValid() and not lyr.setSubsetString(where_filter):
            return tool_error(f"The filter could not be applied to '{target_item}': {where_filter}", code="BAD_FILTER",
                              suggestion="Check the column names with connection_inspect_catalog; quote names with double quotes.")

    elif prov == "xyz":
        ds = QgsDataSourceUri()
        ds.setParam("type", "xyz")
        ds.setParam("url", raw_url)
        if authcfg:
            ds.setAuthConfigId(authcfg)
        lyr = QgsRasterLayer(bytes(ds.encodedUri()).decode("utf-8"), display_name, "wms")

    elif prov == "vectortile":
        try:
            from qgis.core import QgsVectorTileLayer
            ds = QgsDataSourceUri()
            ds.setParam("type", "xyz")
            ds.setParam("url", raw_url)
            if raw_p.get("style_url"):
                ds.setParam("styleUrl", str(raw_p["style_url"]))
            if authcfg:
                ds.setAuthConfigId(authcfg)
            lyr = QgsVectorTileLayer(bytes(ds.encodedUri()).decode("utf-8"), display_name)
            if hasattr(lyr, "loadDefaultStyle"):
                try:
                    lyr.loadDefaultStyle()
                except Exception:
                    logging.getLogger("q_copilot_mcp").debug("Handled non-fatal fallback in %s:%d", __name__, 431)
        except ImportError:
            return tool_error("QgsVectorTileLayer is unavailable in this QGIS build.")

    elif prov == "tiledscene":
        try:
            from qgis.core import QgsTiledSceneLayer
            ds = QgsDataSourceUri()
            ds.setParam("url", raw_url)
            if authcfg:
                ds.setAuthConfigId(authcfg)
            lyr = QgsTiledSceneLayer(bytes(ds.encodedUri()).decode("utf-8"), display_name, "cesiumtiles")
            if not lyr.isValid():
                lyr = QgsTiledSceneLayer(raw_url, display_name, "tiledscene")
        except ImportError:
            return tool_error("QgsTiledSceneLayer requires QGIS 3.34 or newer.")

    elif prov == "sensorthings":
        entity = target_item or "Location"
        ds = QgsDataSourceUri()
        ds.setParam("url", raw_url)
        ds.setParam("entity", entity)
        ds.setParam("pageSize", str(int(args.get("page_size") or 500)))
        ds.setParam("featureLimit", str(int(args.get("max_features") or 2500)))
        if authcfg:
            ds.setAuthConfigId(authcfg)
        if where_filter:
            ds.setParam("filter", where_filter)
        if clip_bbox:
            cb = _canvas_wgs84_bbox()
            if cb:
                # OGC SensorThings API uses OGC:CRS84 (WGS84 lon/lat) extent order
                ds.setParam("extent", f"{cb[0]},{cb[1]},{cb[2]},{cb[3]}")
        lyr = QgsVectorLayer(ds.uri(False), display_name, "sensorthings")

    elif prov in ("wfs", "oapif"):
        if not target_item:
            return tool_error("Specify `layer_or_table` (collection ID or feature type name).")
        ogc_uri = build_ogc_wfs_oapif_uri(
            provider=prov,
            raw_url=raw_url,
            typename=target_item,
            authcfg=authcfg,
            where_filter=where_filter,
            clip_bbox=clip_bbox,
            raw_params=raw_p,
            page_size=int(args.get("page_size") or 1000),
            max_features=int(args.get("max_features") or 0),
        )
        q_prov = "OAPIF" if prov == "oapif" else "WFS"
        lyr = QgsVectorLayer(ogc_uri, display_name, q_prov)

    elif prov in ("wms", "wcs"):
        if not target_item:
            return tool_error(f"Specify `layer_or_table` from `connection_inspect_catalog` for {prov.upper()}.")
        ds = QgsDataSourceUri()
        ds.setParam("url", raw_url)
        if prov == "wms":
            ds.setParam("layers", target_item)
            ds.setParam("styles", str(raw_p.get("styles") or ""))
            ds.setParam("format", str(raw_p.get("format") or "image/png"))
            if raw_p.get("tileMatrixSet"):
                ds.setParam("tileMatrixSet", str(raw_p["tileMatrixSet"]))
            ds.setParam("crs", str(raw_p.get("crs") or proj.crs().authid() or "EPSG:4326"))
            for wms_k in (
                "dpiMode", "contextualWMSLegend", "IgnoreGetMapUrl", "IgnoreGetFeatureInfoUrl",
                "SmoothPixmapTransform", "InvertAxisOrientation", "IgnoreAxisOrientation",
            ):
                if raw_p.get(wms_k):
                    ds.setParam(wms_k, str(raw_p[wms_k]))
        else:
            ds.setParam("identifier", target_item)
            if raw_p.get("format"):
                ds.setParam("format", str(raw_p["format"]))
        if authcfg:
            ds.setAuthConfigId(authcfg)
        lyr = QgsRasterLayer(bytes(ds.encodedUri()).decode("utf-8"), display_name, prov)

    elif prov in ("arcgisfeatureserver", "arcgismapserver"):
        sub_url = f"{raw_url.rstrip('/')}/{target_item}" if (target_item and not raw_url.rstrip("/").endswith(f"/{target_item}")) else raw_url
        ds = QgsDataSourceUri()
        ds.setParam("url", sub_url)
        if authcfg:
            ds.setAuthConfigId(authcfg)
        if prov == "arcgisfeatureserver":
            if clip_bbox:
                ds.setParam("bbox", "1")
            lyr = QgsVectorLayer(ds.uri(False), display_name, "arcgisfeatureserver")
        else:
            lyr = QgsRasterLayer(ds.uri(False), display_name, "arcgismapserver")

    elif prov == "cloud":
        drv = str(raw_p.get("driver") or "s3").lower()
        vsi_map = {"s3": "/vsis3", "vsis3": "/vsis3", "gcs": "/vsigs", "gs": "/vsigs", "vsigs": "/vsigs", "azure": "/vsiaz", "az": "/vsiaz", "vsiaz": "/vsiaz"}
        pref = vsi_map.get(drv, "/vsicurl")
        host_bkt = str(raw_p.get("host") or raw_url).strip("/")
        vsi_uri = f"{pref}/{host_bkt}/{target_item.lstrip('/')}".rstrip("/")
        if is_cog_or_geotiff_href(vsi_uri) or urllib.parse.urlsplit(vsi_uri).path.lower().endswith(".jp2"):
            lyr = QgsRasterLayer(vsi_uri, display_name, "gdal")
        else:
            lyr = QgsVectorLayer(vsi_uri, display_name, "ogr")

    elif prov == "stac":
        if not target_item:
            return tool_error("Pass the STAC asset href/COG URL in `layer_or_table` (use `search_stac_catalog` to find item assets).")
        is_cog = is_cog_or_geotiff_href(target_item)
        vsi_u = (
            f"/vsicurl/{target_item}"
            if (target_item.lower().startswith((_HTTP_P, _HTTPS_P)) and is_cog and not target_item.startswith("/vsi"))
            else target_item
        )
        lyr = QgsRasterLayer(vsi_u, display_name, "gdal") if (is_cog or is_cog_or_geotiff_href(vsi_u)) else QgsVectorLayer(vsi_u, display_name, "ogr")

    if lyr is None or not lyr.isValid():
        return tool_error(f"QGIS failed to load '{target_item or entry.name}' from {entry.provider_label}.")

    add_layer_cartographic(proj, lyr)
    canvas_sync = sync_canvas_after_layer_load(lyr, zoom_if_needed=True)
    return {
        "status": "ok",
        "connection": entry.name,
        "provider": entry.provider,
        "layer_name": lyr.name(),
        "layer_id": lyr.id(),
        "crs": lyr.crs().authid() if lyr.crs().isValid() else "UNKNOWN",
        "canvas_sync": canvas_sync,
    }


def build_export_uri(base_uri: str, provider: str, schema: str, table: str, has_geometry: bool = True) -> str:
    """Address of a table that does not exist yet (`tableUri` of a connection only knows existing tables)."""
    from qgis.core import QgsDataSourceUri

    uri = QgsDataSourceUri(base_uri)
    schema = schema or {"postgres": "public", "mssql": "dbo"}.get(provider, "")
    uri.setDataSource(schema, table, "geom" if has_geometry else "")
    return uri.uri(False)


def _table_address(provider: str, source: str) -> tuple[str, ...]:
    """What identifies a database table, to recognise the table a layer is stored in."""
    from qgis.core import QgsDataSourceUri

    uri = QgsDataSourceUri(source)
    database = norm_path_key(uri.database()) if provider == "spatialite" else uri.database()
    schema = uri.schema() or {"postgres": "public", "mssql": "dbo"}.get(provider, "")
    return (provider, uri.service(), uri.host().lower(), database, schema.lower(), uri.table().lower())


@export_tool
def _export_to_connection(args: dict[str, Any], entry: BrowserConnectionEntry) -> dict[str, Any]:
    from qgis.core import QgsProject, QgsVectorLayerExporter

    ref = str(args.get("source_layer") or "").strip()
    if not ref:
        raise ExportError("Provide `source_layer` (layer name or ID).", "LAYER_NOT_FOUND")
    layer = vector_layers([ref])[0]
    schema = str(args.get("target_schema") or "").strip()
    table = str(args.get("target_table") or "").strip() or layer.name().lower().replace(" ", "_")
    overwrite = arg_flag(args, "overwrite")
    try:
        conn = _open_db_connection(entry)
        base_uri = str(conn.uri())
        if entry.provider == "ogr":
            row = export_tables([(layer, table)], base_uri.split("|", 1)[0], overwrite=overwrite)[0]
            return {"status": "ok", "connection": entry.name, "table": row["table"], "features": row["features"]}

        uri = build_export_uri(base_uri, entry.provider, schema, table, has_geometry=layer.isSpatial())
        address = _table_address(entry.provider, uri)
        schema = address[4] if not schema else schema
        if conn.tableExists(schema, table):
            if not overwrite:
                raise ExportError(f"The table '{table}' already exists in '{entry.name}'. Nothing was changed.", "FILE_EXISTS",
                                  "Ask the user, then use another table name or pass overwrite=true to replace this table.")
            readers = [lyr for lyr in QgsProject.instance().mapLayers().values()
                       if lyr.providerType() == entry.provider and _table_address(entry.provider, lyr.source()) == address]
            if layer in readers:
                raise ExportError(f"Layer '{layer.name()}' is stored in the table '{table}', so it cannot replace itself.",
                                  "SOURCE_IS_TARGET", "Use another table name.")
            refuse_unsaved(readers)
        code, message = QgsVectorLayerExporter.exportLayer(layer, uri, entry.provider, layer.crs(), False, {"overwrite": overwrite})[:2]
        if not is_vector_export_success(code):
            raise ExportError(f"Database export failed: {redact_connection_uri(str(message))}")
        return {"status": "ok", "connection": entry.name, "schema": schema, "table": table, "features": int(layer.featureCount())}
    except ExportError:
        raise
    except Exception as exc:
        raise ExportError(f"Database export failed: {redact_connection_uri(str(exc))}") from exc


def database_file(entry: BrowserConnectionEntry, conn: Any) -> str:
    """The GeoPackage or SpatiaLite file of a connection, or '' for a database server."""
    if entry.provider not in ("ogr", "spatialite"):
        return ""
    from qgis.core import QgsDataSourceUri, QgsProviderRegistry

    uri = str(conn.uri() or "")
    path = str((QgsProviderRegistry.instance().decodeUri(entry.provider, uri) or {}).get("path") or "")
    if not path:
        path = QgsDataSourceUri(uri).database() or uri.split("|", 1)[0]
    return path.strip()


def query_read_only_file(path: str, sql: str, limit: int) -> tuple[list[str], list[list[Any]]]:
    """(columns, rows) of a query on a GeoPackage or SpatiaLite file that GDAL opened read-only. The spatial
    SQL functions of GDAL and SpatiaLite stay available; anything that writes fails with an error."""
    from osgeo import gdal

    with _GdalErrors() as errors:
        data = gdal.OpenEx(path, gdal.OF_VECTOR | gdal.OF_READONLY)
        if data is None:
            raise RuntimeError(f"Could not open {path} read-only: {errors() or 'unknown GDAL error'}")
        result = data.ExecuteSQL(sql)
        problem = errors()
        try:
            if problem:
                raise RuntimeError(problem)
            if result is None:
                return [], []
            definition = result.GetLayerDefn()
            cols = [definition.GetFieldDefn(i).GetName() for i in range(definition.GetFieldCount())]
            has_geometry = definition.GetGeomFieldCount() > 0
            if has_geometry:
                cols.append(definition.GetGeomFieldDefn(0).GetName() or "geometry")
            rows: list[list[Any]] = []
            for feature in result:
                row = [feature.GetField(i) for i in range(len(cols) - has_geometry)]
                if has_geometry:
                    geometry = feature.GetGeometryRef()
                    row.append(geometry.ExportToWkt()[:500] if geometry is not None else None)
                rows.append(row)
                if len(rows) >= limit:
                    break
            return cols, rows
        finally:
            if result is not None:
                data.ReleaseResultSet(result)
            data = None


class _GdalErrors:
    """Collects GDAL error messages instead of printing them, without switching GDAL to exceptions for all of QGIS."""

    def __enter__(self):
        from osgeo import gdal

        self._messages: list[str] = []
        gdal.PushErrorHandler(lambda level, _no, msg: self._messages.append(msg) if level >= gdal.CE_Failure else None)
        return lambda: "; ".join(self._messages)

    def __exit__(self, *_exc: Any) -> None:
        from osgeo import gdal

        gdal.PopErrorHandler()


def _query_or_write_connection(args: dict[str, Any], settings: SettingsStore) -> dict[str, Any]:
    action = str(args.get("action") or "sql_query").strip().lower()
    need_write = action == "export_layer"

    store = ConnectedSourceStore(settings)
    entry, err = store.resolve_active(
        str(args.get("connection") or ""),
        str(args.get("provider") or ""),
        require_write=need_write,
    )
    if err or entry is None:
        return tool_error(err or "Connection not found.", code="CONNECTION_PERMISSION_DENIED")

    if entry.provider not in DATABASE_PROVIDERS:
        return tool_error(f"`connection_query_or_write` applies to database connections ({sorted(DATABASE_PROVIDERS)}), not '{entry.provider}'.")

    if action == "sql_query":
        sql = str(args.get("sql") or "").strip()
        is_ro_conn = not (entry.writable and entry.supports_write)
        ok_ro, ro_reason = is_readonly_sql_safe(sql)
        if is_ro_conn and not ok_ro:
            return tool_error(
                f"Read-Only SQL Sandbox Blocked Query on '{entry.name}': {ro_reason}",
                code="READONLY_SQL_BLOCKED",
            )
        if not ok_ro and not arg_flag(args, "allow_mutation"):
            return tool_error(
                f"Mutating SQL detected ({ro_reason}). Pass `allow_mutation=True` only when intentionally modifying a Read & Write database.",
                code="MUTATION_FLAG_REQUIRED",
            )

        limit = max(1, min(500, int(args.get("limit") or 100)))
        mutating = arg_flag(args, "allow_mutation")
        try:
            conn = _open_db_connection(entry)
            if not mutating:
                path = database_file(entry, conn)
                if path:  # the file itself is opened read-only: a write the filter missed fails in SQLite
                    cols, rows = query_read_only_file(path, sql, limit)
                    return {"status": "ok", "connection": entry.name, "columns": cols, "returned_rows": len(rows), "rows": rows}
                sql = readonly_sql_for(entry.provider, sql)
            res = conn.execSql(sql) if hasattr(conn, "execSql") else None
            if res is not None:
                cols = list(res.columns() or [])
                rows = [list(r) for r in (res.rows() or [])[:limit]]
            else:
                cols = []
                rows = [list(r) for r in (conn.executeSql(sql) or [])[:limit]]
            return {"status": "ok", "connection": entry.name, "columns": cols, "returned_rows": len(rows), "rows": rows}
        except Exception as exc:
            return tool_error(f"SQL execution failed on '{entry.name}': {redact_connection_uri(str(exc))}")

    if action == "export_layer":
        return _export_to_connection(args, entry)

    return tool_error(f"Unsupported action '{action}'.")


def register_browser_connection_tools(registry: ToolRegistry, settings: SettingsStore) -> None:
    registry.register(ToolSpec(
        name="connection_list_sources",
        category="connections",
        danger="read",
        description="List all active QGIS Browser connections enabled by the user (PostgreSQL/PostGIS, MS SQL Server, Oracle, SpatiaLite, WMS/WMTS, WFS/OGC API-Features, WCS, STAC, XYZ, Vector Tiles, ArcGIS REST, Cloud VSI, 3D Scenes, and SensorThings) without exposing credentials.",
        parameters={
            "type": "object",
            "properties": {
                "provider": {"type": "string", "description": "Optional provider key filter (e.g. 'postgres', 'mssql', 'wfs', 'oapif', 'stac', 'sensorthings')."},
            },
        },
        handler=lambda a: _list_sources(a, settings),
    ))
    registry.register(ToolSpec(
        name="connection_inspect_catalog",
        category="connections",
        danger="read",
        description="Inspect available schemas/tables, OGC GetCapabilities layers, OAPIF/STAC collections, ArcGIS REST services, or SensorThings entities inside an active QGIS Browser connection.",
        parameters={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "description": "Connection name or `provider::name` key."},
                "provider": {"type": "string", "description": "Optional provider key to disambiguate."},
                "schema": {"type": "string", "description": "Optional database schema filter (e.g. 'public')."},
            },
            "required": ["connection"],
        },
        handler=lambda a: _inspect_catalog(a, settings),
    ))
    registry.register(ToolSpec(
        name="connection_load_to_canvas",
        category="connections",
        danger="write",
        description="Load a database table, OGC WFS/OAPIF/WMS/WCS layer, STAC/Cloud VSI asset, Vector Tile (with MapLibre style), 3D Tiled Scene, SensorThings entity, or ArcGIS REST layer onto the QGIS canvas using native QGIS AuthManager credentials.",
        parameters={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "description": "Connection name or `provider::name` key."},
                "provider": {"type": "string", "description": "Optional provider key."},
                "layer_or_table": {"type": "string", "description": "Table name, OGC layer/collection ID, ArcGIS sublayer ID, Cloud key, or SensorThings entity."},
                "schema": {"type": "string", "description": "Database schema name when loading from Postgres/MSSQL/Oracle."},
                "filter": {"type": "string", "description": "Optional server-side pushdown filter (SQL WHERE, OGC CQL2, or OData $filter)."},
                "limit_to_canvas_bbox": {"type": "boolean", "description": "Restrict fetched features to the current map canvas extent (recommended for huge remote tables)."},
                "output_name": {"type": "string", "description": "Optional layer name in QGIS."},
                "max_features": {"type": "integer", "minimum": 1, "description": "Load at most this many features (WFS, OGC API - Features, SensorThings)."},
                "page_size": {"type": "integer", "minimum": 1, "maximum": 10000, "description": "Features per request (WFS, OGC API - Features, SensorThings)."},
            },
            "required": ["connection"],
        },
        handler=lambda a: _load_connection_layer(a, settings),
    ))
    registry.register(ToolSpec(
        name="connection_query_or_write",
        category="connections",
        danger="read",
        dynamic_danger=lambda a: (
            "destructive"
            if (str(a.get("action") or "").strip().lower() == "export_layer" or arg_flag(a, "allow_mutation"))
            else "read"
        ),
        description="Run a Read-Only spatial SQL query across PostgreSQL/PostGIS, MS SQL Server, Oracle, or SpatiaLite/GeoPackage, or export a canvas layer into a Read & Write database connection.",
        parameters={
            "type": "object",
            "properties": {
                "connection": {"type": "string", "description": "Active database connection name or key."},
                "provider": {"type": "string", "description": "Optional database provider ('postgres', 'mssql', 'oracle', 'spatialite', 'ogr')."},
                "action": {"type": "string", "enum": ["sql_query", "export_layer"], "description": "'sql_query' (default) or 'export_layer'."},
                "sql": {"type": "string", "description": "SQL query when action='sql_query' (strictly guarded to SELECT/WITH/EXPLAIN on Read-Only connections)."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 500, "description": "Max rows returned (default 100)."},
                "allow_mutation": {"type": "boolean", "description": "Must be true ONLY when executing DDL/DML on a Read & Write database."},
                "source_layer": {"type": "string", "description": "Canvas layer name/ID when action='export_layer'."},
                "target_schema": {"type": "string", "description": "Target database schema when action='export_layer' (default 'public' in PostgreSQL, 'dbo' in SQL Server)."},
                "target_table": {"type": "string", "description": "Target table name when action='export_layer'."},
                "overwrite": {"type": "boolean", "description": "Replace an existing target table (default false). Only when the user asked for it."},
            },
            "required": ["connection"],
        },
        handler=lambda a: _query_or_write_connection(a, settings),
    ))
