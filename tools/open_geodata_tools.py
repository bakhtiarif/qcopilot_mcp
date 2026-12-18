# SPDX-License-Identifier: GPL-2.0-or-later
"""
Open Geodata Connectors (Nominatim Geocoding, BBox-Guarded OpenStreetMap Overpass,
STAC API COG Search, and Standard XYZ Basemaps).
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
import urllib.parse
import urllib.request
from typing import Any

from ..core.approval import Notice
from ..core.compat import add_layer_cartographic, open_url_with_qgis_net
from ..core.tool_registry import ToolRegistry, ToolSpec, tool_error

_HTTPS = "https://"

BASEMAP_PRESETS: dict[str, tuple[str, str]] = {
    "osm_standard": ("OpenStreetMap Standard", f"{_HTTPS}tile.openstreetmap.org/{{z}}/{{x}}/{{y}}.png"),
    "carto_light": ("CartoDB Positron Light", f"{_HTTPS}basemaps.cartocdn.com/light_all/{{z}}/{{x}}/{{y}}.png"),
    "carto_dark": ("CartoDB Dark Matter", f"{_HTTPS}basemaps.cartocdn.com/dark_all/{{z}}/{{x}}/{{y}}.png"),
    "esri_imagery": ("Esri World Imagery", f"{_HTTPS}server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{{z}}/{{y}}/{{x}}"),
    "opentopomap": ("OpenTopoMap", f"{_HTTPS}tile.opentopomap.org/{{z}}/{{x}}/{{y}}.png"),
    "osm_humanitarian": ("OpenStreetMap Humanitarian (HOT)", f"{_HTTPS}a.tile.openstreetmap.fr/hot/{{z}}/{{x}}/{{y}}.png"),
    "cyclosm": ("CyclOSM", f"{_HTTPS}a.tile-cyclosm.openstreetmap.fr/cyclosm/{{z}}/{{x}}/{{y}}.png"),
}

# Tile license / attribution shown to agents and stored in the layer metadata.
BASEMAP_LICENSES: dict[str, str] = {
    "osm_standard": "Open data: © OpenStreetMap contributors (ODbL); tile usage policy of the OSM Foundation applies",
    "carto_light": "© OpenStreetMap contributors (ODbL), © CARTO; free for limited use under CARTO's terms",
    "carto_dark": "© OpenStreetMap contributors (ODbL), © CARTO; free for limited use under CARTO's terms",
    "esri_imagery": "NOT open data: proprietary Esri imagery, use is governed by the Esri terms of use",
    "opentopomap": "Open data: © OpenStreetMap contributors, SRTM; map style © OpenTopoMap (CC-BY-SA)",
    "osm_humanitarian": "Open data: © OpenStreetMap contributors (ODbL); tiles by Humanitarian OSM Team hosted by OSM France",
    "cyclosm": "Open data: © OpenStreetMap contributors (ODbL); CyclOSM style, tiles hosted by OSM France",
}


def _geocode_http(args: dict[str, Any], net_config: dict[str, Any] | None = None) -> dict[str, Any]:
    q = str(args.get("query") or "").strip()
    if not q:
        return tool_error("Query cannot be empty.")
    limit = max(1, min(10, int(args.get("limit") or 5)))
    params = urllib.parse.urlencode({"q": q, "format": "jsonv2", "limit": limit})
    url = f"{_HTTPS}nominatim.openstreetmap.org/search?{params}"
    req = urllib.request.Request(url, headers={"User-Agent": "QCopilot-QGIS-Plugin/1.0"})
    with open_url_with_qgis_net(req, timeout=15.0, net_config=net_config) as resp:
        rows = json.loads(resp.read().decode("utf-8", errors="replace"))
    results = [
        {
            "display_name": r.get("display_name"),
            "lat": float(r["lat"]),
            "lon": float(r["lon"]),
            "bbox_wgs84": [float(r["boundingbox"][2]), float(r["boundingbox"][0]), float(r["boundingbox"][3]), float(r["boundingbox"][1])]
            if isinstance(r.get("boundingbox"), list) and len(r["boundingbox"]) == 4
            else None,
            "type": r.get("type"),
        }
        for r in (rows or [])
        if isinstance(r, dict) and "lat" in r and "lon" in r
    ]
    return {"query": q, "count": len(results), "results": results}


def _geocode(args: dict[str, Any]) -> dict[str, Any]:
    if isinstance(args.get("_prefetched"), dict):
        return args["_prefetched"]
    return _geocode_http(args)


def _reverse_geocode_http(args: dict[str, Any], net_config: dict[str, Any] | None = None) -> dict[str, Any]:
    lat, lon = float(args["lat"]), float(args["lon"])
    params = urllib.parse.urlencode({"lat": lat, "lon": lon, "format": "jsonv2"})
    url = f"{_HTTPS}nominatim.openstreetmap.org/reverse?{params}"
    req = urllib.request.Request(url, headers={"User-Agent": "QCopilot-QGIS-Plugin/1.0"})
    with open_url_with_qgis_net(req, timeout=15.0, net_config=net_config) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    return {"lat": lat, "lon": lon, "display_name": data.get("display_name"), "address": data.get("address")}


def _reverse_geocode(args: dict[str, Any]) -> dict[str, Any]:
    if isinstance(args.get("_prefetched"), dict):
        return args["_prefetched"]
    return _reverse_geocode_http(args)


OSM_LICENSE = "Open Data Commons Open Database License (ODbL) 1.0"
OSM_ATTRIBUTION = "© OpenStreetMap contributors"
_OVERPASS_TIMEOUT = 50  # seconds the Overpass server may work; a query that needs longer ends with a `remark`

# Closed ways that are areas, after the OSM wiki "Area" page and the area keys of the iD editor.
_AREA_KEYS = frozenset({
    "building", "building:part", "landuse", "amenity", "shop", "tourism", "historic", "office", "craft", "leisure",
    "natural", "place", "boundary", "military", "water", "wetland", "aeroway", "man_made", "power", "public_transport",
    "healthcare", "emergency", "golf", "area:highway", "indoor", "ruins", "landcover", "parking",
})
_LINE_VALUES = {
    "natural": {"coastline", "cliff", "ridge", "arete", "tree_row", "valley", "earth_bank", "gully"},
    "man_made": {"cutline", "embankment", "pipeline", "dyke", "groyne", "breakwater"},
    "leisure": {"track", "slipway"},
    "aeroway": {"taxiway", "runway", "parking_position"},
    "power": {"line", "minor_line", "cable"},
}
_AREA_VALUES = {
    "waterway": {"riverbank", "dock", "boatyard", "dam"},
    "highway": {"rest_area", "services", "platform"},
    "railway": {"platform", "station", "turntable"},
}


def _is_area(tags: dict[str, Any]) -> bool:
    area = str(tags.get("area") or "")
    if area in ("yes", "no"):
        return area == "yes"
    for key, value in tags.items():
        if value in _AREA_VALUES.get(key, ()):
            return True
        if key in _AREA_KEYS and value != "no" and value not in _LINE_VALUES.get(key, ()):
            return True
    return False


def _coords(points: Any) -> list[list[float]]:
    return [[pt["lon"], pt["lat"]] for pt in (points or []) if isinstance(pt, dict) and "lon" in pt and "lat" in pt]


def _rings(parts: list[list[list[float]]]) -> list[list[list[float]]]:
    """Joins way pieces end to end into closed rings; a piece that cannot be closed is left out."""
    todo = [list(part) for part in parts if len(part) >= 2]
    rings = []
    while todo:
        ring = todo.pop(0)
        while ring[0] != ring[-1]:
            for i, part in enumerate(todo):
                if part[0] == ring[-1]:
                    ring = ring + part[1:]
                elif part[-1] == ring[-1]:
                    ring = ring + part[-2::-1]
                elif part[-1] == ring[0]:
                    ring = part[:-1] + ring
                elif part[0] == ring[0]:
                    ring = part[:0:-1] + ring
                else:
                    continue
                todo.pop(i)
                break
            else:
                break
        if ring[0] == ring[-1] and len(ring) >= 4:
            rings.append(ring)
    return rings


def _inside(point: list[float], ring: list[list[float]]) -> bool:
    x, y = point
    inside = False
    for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside


def _relation_geometry(element: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
    """A multipolygon or boundary relation as a MultiPolygon with its holes; other relations (routes) as lines."""
    ways = [(str(m.get("role") or ""), _coords(m.get("geometry")))
            for m in element.get("members") or [] if m.get("type") == "way"]
    if (element.get("tags") or {}).get("type") in ("multipolygon", "boundary"):
        outers = _rings([c for role, c in ways if role != "inner"])
        if outers:
            polygons = [[outer] for outer in outers]
            for hole in _rings([c for role, c in ways if role == "inner"]):
                owner = next((poly for poly in polygons if _inside(hole[0], poly[0])), None)
                if owner is not None:
                    owner.append(hole)
            return "polygons", {"type": "MultiPolygon", "coordinates": polygons}
    lines = [c for _role, c in ways if len(c) >= 2]
    return "lines", ({"type": "MultiLineString", "coordinates": lines} if lines else None)


def osm_features(elements: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Overpass `out geom` elements as GeoJSON features, by geometry: points, lines and polygons."""
    kinds: dict[str, list[dict[str, Any]]] = {"points": [], "lines": [], "polygons": []}
    for el in elements:
        etype = el.get("type")
        props = dict(el.get("tags") or {})
        props["osm_id"] = el.get("id")
        props["osm_type"] = etype
        kind, geom = "", None
        if etype == "node" and "lon" in el and "lat" in el:
            kind, geom = "points", {"type": "Point", "coordinates": [el["lon"], el["lat"]]}
        elif etype == "way":
            coords = _coords(el.get("geometry"))
            if len(coords) >= 4 and coords[0] == coords[-1] and _is_area(props):
                kind, geom = "polygons", {"type": "MultiPolygon", "coordinates": [[coords]]}
            elif len(coords) >= 2:
                kind, geom = "lines", {"type": "MultiLineString", "coordinates": [coords]}
        elif etype == "relation":
            kind, geom = _relation_geometry(el)
        if geom:
            kinds[kind].append({"type": "Feature", "properties": props, "geometry": geom})
    return kinds


def _ql_text(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _overpass_json(query: str, net_config: dict[str, Any] | None = None) -> dict[str, Any]:
    req = urllib.request.Request(
        f"{_HTTPS}overpass-api.de/api/interpreter",
        data=urllib.parse.urlencode({"data": query}).encode("utf-8"),
        headers={"User-Agent": "QCopilot-QGIS-Plugin/1.0"},
        method="POST",
    )
    with open_url_with_qgis_net(req, timeout=_OVERPASS_TIMEOUT + 15.0, net_config=net_config) as resp:
        return json.loads(resp.read(25 * 1024 * 1024).decode("utf-8", errors="replace"))


def _file_part(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", text).strip("_")[:40]


def _prefetch_osm_overpass_to_file(args: dict[str, Any], net_config: dict[str, Any] | None = None) -> dict[str, Any]:
    from .open_datasets import _out_dir, _tag, _write_geojson

    if args.get("_area_error"):  # output_folder that is not a Read & Write Connected Folder
        return args["_area_error"]
    bbox = args.get("bbox_wgs84") or []
    if not isinstance(bbox, list) or len(bbox) != 4:
        return tool_error("Provide `bbox_wgs84` as `[xmin_lon, ymin_lat, xmax_lon, ymax_lat]`.")
    xmin, ymin, xmax, ymax = [float(x) for x in bbox]
    area_deg2 = abs(xmax - xmin) * abs(ymax - ymin)
    if area_deg2 > 1.5 and not bool(args.get("confirm_large_bbox", False)):
        return tool_error(
            f"Requested Overpass bbox covers {area_deg2:.2f} sq.deg (> 1.5 sq.deg safety cap). Zoom to a smaller area or set `confirm_large_bbox=True`."
        )

    tag_key = str(args.get("tag_key") or "building").strip()
    tag_val = str(args.get("tag_value") or "").strip()
    tag_expr = f'["{_ql_text(tag_key)}"="{_ql_text(tag_val)}"]' if tag_val else f'["{_ql_text(tag_key)}"]'
    ov_bbox = f"({ymin},{xmin},{ymax},{xmax})"
    ql = (f"[out:json][timeout:{_OVERPASS_TIMEOUT}];"
          f"(node{tag_expr}{ov_bbox};way{tag_expr}{ov_bbox};relation{tag_expr}{ov_bbox};);out geom;")
    ov_data = _overpass_json(ql, net_config)

    remark = str(ov_data.get("remark") or "").strip()
    if "error" in remark.lower():  # the server stopped early (time or memory): what came back is not all there is
        return tool_error(f"Overpass stopped before it finished, so the result would be incomplete: {remark}",
                          code="OVERPASS_INCOMPLETE",
                          suggestion="Use a smaller bbox or a more specific tag_value, then retry.")
    kinds = osm_features(ov_data.get("elements") or [])
    total = sum(len(feats) for feats in kinds.values())
    if not total:
        return {"status": "empty", "features_fetched": 0, "note": "No OpenStreetMap elements matched in this bbox."}

    folder = _out_dir(args)
    base = "_".join(part for part in ("OSM", _file_part(tag_key), _file_part(tag_val), _tag(bbox, tag_key, tag_val),
                                      _dt.datetime.now().strftime("%Y%m%d_%H%M%S")) if part)
    files = []
    for kind, feats in kinds.items():
        if feats:
            path = os.path.join(folder, f"{base}_{kind}.geojson")
            _write_geojson(path, feats)
            files.append({"kind": kind, "path": path})
    return {"_files": files, "_count": total, "_tag_key": tag_key, "_tag_val": tag_val, "_in_temp": not args.get("_out_dir")}


def _fetch_osm_overpass(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import QgsProject, QgsVectorLayer

    prep = args.get("_prefetched")
    if not isinstance(prep, dict):  # direct call: resolve output_folder and download here
        from .open_datasets import resolve_open_dataset_on_main

        resolve_open_dataset_on_main(args)
        prep = _prefetch_osm_overpass_to_file(args)
    if prep.get("_error") or prep.get("status") == "empty":
        return prep
    tag_key = str(prep.get("_tag_key") or "building")
    tag_val = str(prep.get("_tag_val") or "")
    lname = str(args.get("layer_name") or f"OSM_{tag_key}" + (f"_{tag_val}" if tag_val else "")).strip()
    files = prep["_files"]
    proj = QgsProject.instance()
    layers = []
    for item in files:
        name = lname if len(files) == 1 else f"{lname} ({item['kind']})"
        lyr = QgsVectorLayer(item["path"], name, "ogr")
        if not lyr.isValid():
            return tool_error(f"QGIS could not open the OpenStreetMap file '{item['path']}'.", code="LOAD_FAILED")
        md = lyr.metadata()
        md.setTitle(name)
        md.setLicenses([OSM_LICENSE])
        md.setRights([OSM_ATTRIBUTION])
        md.setAbstract(f"OpenStreetMap features tagged {tag_key}{'=' + tag_val if tag_val else ''}, loaded by Q-Copilot MCP "
                       f"from the Overpass API. {OSM_ATTRIBUTION}. License: {OSM_LICENSE}.")
        lyr.setMetadata(md)
        add_layer_cartographic(proj, lyr)
        layers.append({"name": lyr.name(), "id": lyr.id(), "geometry": item["kind"], "features": lyr.featureCount(), "source": item["path"]})
    out: dict[str, Any] = {"status": "ok", "layer_name": layers[0]["name"], "layer_id": layers[0]["id"], "layers": layers,
                           "features_fetched": int(prep["_count"]), "license": OSM_LICENSE, "attribution": OSM_ATTRIBUTION}
    if prep.get("_in_temp"):
        out["storage_note"] = ("Saved in the system temp folder, which the system may empty: pass output_folder "
                               "(a Read & Write Connected Folder) to keep the files with the project.")
    return out


def _search_stac_http(args: dict[str, Any], net_config: dict[str, Any] | None = None) -> dict[str, Any]:
    stac_url = str(args.get("stac_api_url") or f"{_HTTPS}earth-search.aws.element84.com/v1").rstrip("/")
    collection = str(args.get("collection") or "sentinel-2-l2a").strip()
    bbox = args.get("bbox_wgs84")
    dt = str(args.get("datetime") or "").strip()
    limit = max(1, min(20, int(args.get("limit") or 5)))

    payload: dict[str, Any] = {"collections": [collection], "limit": limit}
    if isinstance(bbox, list) and len(bbox) == 4:
        payload["bbox"] = [float(x) for x in bbox]
    if dt:
        payload["datetime"] = dt

    req = urllib.request.Request(
        f"{stac_url}/search",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "QCopilot-QGIS-Plugin/1.0"},
        method="POST",
    )
    with open_url_with_qgis_net(req, timeout=25.0, net_config=net_config) as resp:
        data = json.loads(resp.read(6 * 1024 * 1024).decode("utf-8", errors="replace"))

    items_out: list[dict[str, Any]] = []
    for feat in (data.get("features") or [])[:limit]:
        props = feat.get("properties") or {}
        assets = {
            ak: {"href": av.get("href"), "type": av.get("type")}
            for ak, av in (feat.get("assets") or {}).items()
            if isinstance(av, dict) and (
                "geotiff" in str(av.get("type") or "").lower()
                or urllib.parse.urlsplit(str(av.get("href") or "")).path.lower().endswith((".tif", ".tiff"))
            )
        }
        items_out.append({
            "id": feat.get("id"),
            "datetime": props.get("datetime"),
            "cloud_cover": props.get("eo:cloud_cover"),
            "bbox": feat.get("bbox"),
            "cog_assets": dict(list(assets.items())[:12]),
        })
    return {
        "stac_api": stac_url,
        "collection": collection,
        "returned": len(items_out),
        "items": items_out,
        "load_hint": "Pass `/vsicurl/<asset_href>` to `add_data` to stream any COG band directly into QGIS without downloading the full scene.",
    }


# Public STAC APIs that are asked without a question; any other address receives the search only after the user agreed
KNOWN_STAC_HOSTS = frozenset({
    "earth-search.aws.element84.com", "planetarycomputer.microsoft.com", "landsatlook.usgs.gov", "cmr.earthdata.nasa.gov",
    "stac.dataspace.copernicus.eu", "catalogue.dataspace.copernicus.eu", "explorer.digitalearth.africa", "explorer.dea.ga.gov.au",
})


def _stac_notices(args: dict[str, Any]) -> list[Notice]:
    url = str(args.get("stac_api_url") or "").strip()
    if not url:
        return []
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if host in KNOWN_STAC_HOSTS:
        return []
    return [Notice(f"The search (area, dates and collection) is sent to {url}, which is not one of the known public STAC catalogs.")]


def _search_stac_catalog(args: dict[str, Any]) -> dict[str, Any]:
    if isinstance(args.get("_prefetched"), dict):
        return args["_prefetched"]
    return _search_stac_http(args)


def prefetch_open_geodata(
    tool_name: str,
    args: dict[str, Any],
    net_config: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Pure-Python background worker HTTP pre-fetcher (ZERO `qgis.core` / `PyQt` C++ calls!)."""
    try:
        if tool_name == "geocode":
            return _geocode_http(args, net_config=net_config)
        if tool_name == "reverse_geocode":
            return _reverse_geocode_http(args, net_config=net_config)
        if tool_name == "fetch_osm_overpass":
            return _prefetch_osm_overpass_to_file(args, net_config=net_config)
        if tool_name == "search_stac_catalog":
            return _search_stac_http(args, net_config=net_config)
    except Exception as exc:
        return tool_error(f"{tool_name} network request failed: {exc}", code="NETWORK_ERROR")
    return None


def _add_basemap_xyz(args: dict[str, Any]) -> dict[str, Any]:
    from qgis.core import QgsDataSourceUri, QgsProject, QgsRasterLayer

    preset = str(args.get("preset") or "carto_light").strip().lower()
    custom_url = str(args.get("custom_xyz_url") or "").strip()
    if custom_url:
        title = str(args.get("name") or "Custom XYZ Basemap")
        url = custom_url
    else:
        title, url = BASEMAP_PRESETS.get(preset, BASEMAP_PRESETS["carto_light"])

    ds = QgsDataSourceUri()
    ds.setParam("type", "xyz")
    ds.setParam("url", url)
    ds.setParam("zmin", "0")
    ds.setParam("zmax", "19")
    lyr = QgsRasterLayer(bytes(ds.encodedUri()).decode("utf-8"), title, "wms")
    if not lyr.isValid():
        return tool_error(f"Failed loading XYZ basemap '{title}'.")

    lic = "" if custom_url else BASEMAP_LICENSES.get(preset, "")
    if lic:
        md = lyr.metadata()
        md.setLicenses([lic])
        md.setRights([lic])
        lyr.setMetadata(md)
    proj = QgsProject.instance()
    add_layer_cartographic(proj, lyr)
    out = {"status": "ok", "basemap": title, "layer_id": lyr.id(), "placed_at_bottom": True}
    if lic:
        out["license"] = lic
    return out


def register_open_geodata_tools(registry: ToolRegistry) -> None:
    registry.register(ToolSpec(
        name="geocode",
        category="open_data",
        danger="read",
        description="Geocode a place name or address to WGS84 coordinates and bounding box via OpenStreetMap Nominatim.",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Place name or address."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 10, "description": "Max matches (default 5)."},
            },
            "required": ["query"],
        },
        handler=_geocode,
    ))
    registry.register(ToolSpec(
        name="reverse_geocode",
        category="open_data",
        danger="read",
        description="Reverse-geocode WGS84 latitude and longitude into a structured address via OpenStreetMap Nominatim.",
        parameters={
            "type": "object",
            "properties": {"lat": {"type": "number"}, "lon": {"type": "number"}},
            "required": ["lat", "lon"],
        },
        handler=_reverse_geocode,
    ))
    registry.register(ToolSpec(
        name="fetch_osm_overpass",
        category="open_data",
        danger="write",
        description=("Fetch OpenStreetMap vector features (buildings, roads, waterways, landuse, POIs, boundary relations) inside a WGS84 "
                     "bounding box via Overpass API and load them onto the QGIS canvas: one layer per geometry type (points, lines, "
                     "polygons), with the ODbL license in the layer metadata."),
        parameters={
            "type": "object",
            "properties": {
                "bbox_wgs84": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4, "description": "[xmin_lon, ymin_lat, xmax_lon, ymax_lat]."},
                "tag_key": {"type": "string", "description": "OSM tag key (e.g. 'building', 'highway', 'waterway', 'landuse', 'amenity')."},
                "tag_value": {"type": "string", "description": "Optional OSM tag value (e.g. 'residential', 'primary'); omit for all values."},
                "layer_name": {"type": "string", "description": "Optional output layer name."},
                "confirm_large_bbox": {"type": "boolean", "description": "Confirm query larger than 1.5 sq.deg."},
                "output_folder": {"type": "string", "description": "Read & Write Connected Folder for the GeoJSON files (default: temp folder)."},
            },
            "required": ["bbox_wgs84", "tag_key"],
        },
        handler=_fetch_osm_overpass,
    ))
    registry.register(ToolSpec(
        name="search_stac_catalog",
        category="open_data",
        danger="read",
        description="Search a SpatioTemporal Asset Catalog (STAC API, defaulting to Element84 Earth Search Sentinel-2 L2A) by WGS84 bbox and datetime to retrieve Cloud-Optimized GeoTIFF (COG) asset URLs.",
        parameters={
            "type": "object",
            "properties": {
                "stac_api_url": {"type": "string", "description": "STAC API root URL."},
                "collection": {"type": "string", "description": "Collection ID (default 'sentinel-2-l2a')."},
                "bbox_wgs84": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4, "description": "[xmin, ymin, xmax, ymax]."},
                "datetime": {"type": "string", "description": "RFC 3339 interval (e.g. '2026-01-01/2026-12-01')."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20, "description": "Max items (default 5)."},
            },
        },
        notices=_stac_notices,
        handler=_search_stac_catalog,
    ))
    registry.register(ToolSpec(
        name="add_basemap_xyz",
        category="open_data",
        danger="write",
        description="Add a reference XYZ basemap (open: `osm_standard`, `osm_humanitarian`, `cyclosm`, `opentopomap`, `carto_light`, `carto_dark`; proprietary: `esri_imagery`; or a custom URL) placed at the bottom of the Layers panel, with its license in the layer metadata.",
        parameters={
            "type": "object",
            "properties": {
                "preset": {"type": "string", "enum": ["osm_standard", "osm_humanitarian", "cyclosm", "opentopomap", "carto_light", "carto_dark", "esri_imagery"], "description": "Basemap preset (esri_imagery is not open data)."},
                "custom_xyz_url": {"type": "string", "description": "Optional custom `{z}/{x}/{y}` tile URL."},
                "name": {"type": "string", "description": "Optional display name."},
            },
        },
        handler=_add_basemap_xyz,
    ))
