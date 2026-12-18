# SPDX-License-Identifier: GPL-2.0-or-later
"""
Open data catalog: keyless, openly licensed datasets loaded into QGIS for an area of interest.

`open_data_catalog` lists the sources with coverage, resolution, license and attribution.
`load_open_dataset` loads one of them for a bbox / layer extent / map view:

* geoBoundaries administrative boundaries (ADM0-ADM5, per-country license from the API)
* Copernicus DEM GLO-30 elevation (COG tiles on AWS Open Data, clipped with GDAL /vsicurl/)
* ESA WorldCover 10 m land cover 2020 / 2021 (COG tiles, official class colours)
* GHSL population grid (JRC, 100 m or 1 km, 1975-2030; tiles cached locally after the first download)
* USGS earthquake catalog and BMKG earthquake feeds (Indonesia)
* Open-Meteo daily weather (historical archive and forecast) for points or a grid
* Ina-Geoportal BIG (Badan Informasi Geospasial) ArcGIS MapServer services

Network work runs on a worker thread (`prefetch_open_dataset`, pure Python + GDAL, no QGIS
objects); layers are created on the QGIS main thread (`_load_open_dataset`). Downloads use the QGIS
proxy settings, or the system proxy, for urllib and for GDAL's curl.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import hashlib
import json
import math
import os
import shutil
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Iterator

from ..core.brand import PRODUCT, FILE_SLUG
from ..core.compat import add_layer_cartographic, open_url_with_qgis_net, user_agent
from ..core.settings import SettingsStore
from ..core.tool_registry import ToolRegistry, ToolSpec, tool_error

_UA = user_agent()
_MAX_DOWNLOAD = 400 * 1024 * 1024

SOURCES: dict[str, dict[str, Any]] = {
    "geoboundaries": {
        "title": "geoBoundaries administrative boundaries",
        "kind": "vector",
        "coverage": "Global, per country (ISO3), ADM0 country to ADM5 (Indonesia: ADM0-ADM2)",
        "license": "Per dataset, returned by the API (CC BY 4.0, CC BY 3.0 IGO or ODbL)",
        "attribution": "geoBoundaries (www.geoboundaries.org), William & Mary geoLab",
        "options": "country_iso3 (default IDN), admin_level ADM0..ADM5 (default ADM1), simplified (default true); bbox optional (keeps intersecting units)",
    },
    "copernicus_dem": {
        "title": "Copernicus DEM GLO-30 elevation",
        "kind": "raster",
        "coverage": "Global land, 30 m (1 arc-second), meters above EGM2008",
        "license": "Copernicus DEM licence: free use with attribution",
        "attribution": "Copernicus DEM GLO-30 © DLR e.V. 2010-2014 and © Airbus Defence and Space GmbH 2014-2018, provided under COPERNICUS by the European Union and ESA",
        "options": "bbox required (max 4 sq. degrees, up to 25 with confirm_large_area)",
    },
    "esa_worldcover": {
        "title": "ESA WorldCover land cover",
        "kind": "raster",
        "coverage": "Global, 10 m, 11 classes, year 2020 or 2021",
        "license": "CC BY 4.0",
        "attribution": "© ESA WorldCover project / contains modified Copernicus Sentinel data processed by ESA WorldCover consortium",
        "options": "bbox required (max 1 sq. degree, up to 4 with confirm_large_area), year 2021 (default) or 2020",
    },
    "ghsl_population": {
        "title": "GHSL population grid (GHS-POP R2023A)",
        "kind": "raster",
        "coverage": "Global, residential population per cell, epochs 1975-2030 every 5 years",
        "license": "CC BY 4.0",
        "attribution": "Schiavina M., Freire S., Carioli A., MacManus K. (2023): GHS-POP R2023A, European Commission, Joint Research Centre (JRC)",
        "options": "bbox required (max 4 sq. degrees), year (default 2020), resolution 100m (default) or 1km. "
                   "The first request downloads 10-degree tiles (up to ~50 MB each) into a local cache.",
    },
    "usgs_earthquakes": {
        "title": "USGS earthquake catalog",
        "kind": "vector",
        "coverage": "Global, historical and near-real-time",
        "license": "Public domain (U.S. Government)",
        "attribution": "U.S. Geological Survey, Earthquake Hazards Program",
        "options": "bbox required, start_date / end_date (default last 30 days), min_magnitude (default 2.5)",
    },
    "bmkg_earthquakes": {
        "title": "BMKG earthquake feeds (Indonesia)",
        "kind": "vector",
        "coverage": "Indonesia: latest 15 M5.0+ events, latest 15 felt events, or the latest event",
        "license": "Open data from BMKG (attribution required)",
        "attribution": "Source: BMKG (Badan Meteorologi, Klimatologi, dan Geofisika)",
        "options": "feed: latest_m5 (default), felt, latest; bbox optional",
    },
    "open_meteo": {
        "title": "Open-Meteo daily weather",
        "kind": "vector",
        "coverage": "Global; historical reanalysis from 1940 and 16-day forecast",
        "license": "CC BY 4.0",
        "attribution": "Weather data by Open-Meteo.com",
        "options": "points [[lon, lat], ...] or a bbox grid (grid_spacing_deg, default 0.25) or a layer's features (max 100 locations); "
                   "start_date / end_date (default last 7 days); daily variables (default precipitation_sum, temperature_2m_max, temperature_2m_min)",
    },
    "big_rbi": {
        "title": "Ina-Geoportal BIG (Rupabumi Indonesia) map services",
        "kind": "service",
        "coverage": "Indonesia: RBI basemap and administrative boundaries from Badan Informasi Geospasial",
        "license": "Indonesian government geospatial data, free to use with attribution",
        "attribution": "Sumber: Badan Informasi Geospasial (Ina-Geoportal)",
        "options": "service: rbi_basemap (default), batas_wilayah, batas_kabkota, batas_kecamatan, batas_desa, or service_path 'FOLDER/Name'; "
                   "as_vector with layer_index for features; list_folder to browse the BIG catalog",
    },
}

BIG_ROOT = "https://geoservices.big.go.id/rbi/rest/services"
BIG_SERVICES = {
    "rbi_basemap": "BASEMAP/Rupabumi_Indonesia",
    "batas_wilayah": "BATASWILAYAH/BATAS_WILAYAH",
    "batas_kabkota": "BATASWILAYAH/BATAS_KABKOTA_AR",
    "batas_kecamatan": "BATASWILAYAH/BATAS_KECAMATAN_AR",
    "batas_desa": "BATASWILAYAH/BATAS_DESAKEL_AR",
}

WORLDCOVER_CLASSES = (
    (10, "#006400", "Tree cover"), (20, "#ffbb22", "Shrubland"), (30, "#ffff4c", "Grassland"),
    (40, "#f096ff", "Cropland"), (50, "#fa0000", "Built-up"), (60, "#b4b4b4", "Bare / sparse vegetation"),
    (70, "#f0f0f0", "Snow and ice"), (80, "#0064c8", "Permanent water bodies"), (90, "#0096a0", "Herbaceous wetland"),
    (95, "#00cf75", "Mangroves"), (100, "#fae6a0", "Moss and lichen"),
)

DEFAULT_METEO_DAILY = ("precipitation_sum", "temperature_2m_max", "temperature_2m_min")


# --------------------------------------------------------------------------------------------- network helpers (worker)

def _proxy_url(net_config: dict[str, Any] | None) -> str:
    url = str((net_config or {}).get("proxy_url") or "").strip()
    if url:
        return url
    sys_proxies = urllib.request.getproxies()
    return str(sys_proxies.get("https") or sys_proxies.get("http") or "")


def _open(url: str, net_config: dict[str, Any] | None, timeout: float = 60.0):
    return open_url_with_qgis_net(urllib.request.Request(url, headers={"User-Agent": _UA}), timeout=timeout, net_config=net_config)


def _http_json(url: str, net_config: dict[str, Any] | None, timeout: float = 60.0) -> Any:
    with _open(url, net_config, timeout) as resp:
        return json.loads(resp.read(64 * 1024 * 1024).decode("utf-8", errors="replace"))


def _download(url: str, dst: str, net_config: dict[str, Any] | None, timeout: float = 120.0) -> int:
    tmp = dst + ".part"
    size = 0
    with _open(url, net_config, timeout) as resp, open(tmp, "wb") as fh:
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            size += len(chunk)
            if size > _MAX_DOWNLOAD:
                raise RuntimeError(f"download larger than {_MAX_DOWNLOAD // (1024 * 1024)} MB refused")
            fh.write(chunk)
    os.replace(tmp, dst)
    return size


@contextlib.contextmanager
def _gdal_network(net_config: dict[str, Any] | None) -> Iterator[Any]:
    """GDAL /vsicurl/ settings for this worker thread only (proxy, timeouts, no directory listing)."""
    from osgeo import gdal

    opts = {
        "GDAL_HTTP_USERAGENT": _UA,
        "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
        "GDAL_HTTP_TIMEOUT": "60",
        "GDAL_HTTP_MAX_RETRY": "2",
        "GDAL_HTTP_RETRY_DELAY": "1",
        "CPL_VSIL_CURL_ALLOWED_EXTENSIONS": ".tif,.tiff,.vrt,.zip",
    }
    proxy = _proxy_url(net_config)
    if proxy:
        opts["GDAL_HTTP_PROXY"] = proxy
    old = {k: gdal.GetThreadLocalConfigOption(k, None) for k in opts}
    for k, v in opts.items():
        gdal.SetThreadLocalConfigOption(k, v)
    use_exc = gdal.GetUseExceptions()
    gdal.UseExceptions()
    try:
        yield gdal
    finally:
        for k, v in old.items():
            gdal.SetThreadLocalConfigOption(k, v)
        if not use_exc:
            gdal.DontUseExceptions()


def _bbox(args: dict[str, Any]) -> list[float] | None:
    b = args.get("bbox_wgs84")
    if not isinstance(b, (list, tuple)) or len(b) != 4:
        return None
    xmin, ymin, xmax, ymax = (float(v) for v in b)
    return [min(xmin, xmax), min(ymin, ymax), max(xmin, xmax), max(ymin, ymax)]


def _area_guard(bbox: list[float], max_deg2: float, hard_deg2: float, args: dict[str, Any]) -> dict[str, Any] | None:
    area = (bbox[2] - bbox[0]) * (bbox[3] - bbox[1])
    if area <= 0:
        return tool_error("bbox_wgs84 has no area.", code="BAD_ARGUMENT")
    limit = hard_deg2 if args.get("confirm_large_area") else max_deg2
    if area > limit:
        return tool_error(
            f"Area is {area:.2f} sq. degrees; the limit for this source is {limit:g}"
            + ("" if args.get("confirm_large_area") else f" ({hard_deg2:g} with confirm_large_area=true)") + ".",
            code="AREA_TOO_LARGE", suggestion="Use a smaller bbox or a layer extent.",
        )
    return None


def _tag(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, default=str).encode()).hexdigest()[:8]


def _cache_dir() -> str:
    path = os.path.join(tempfile.gettempdir(), f"{FILE_SLUG}_cache")
    os.makedirs(path, exist_ok=True)
    return path


def _out_dir(args: dict[str, Any]) -> str:
    path = str(args.get("_out_dir") or os.path.join(tempfile.gettempdir(), f"{FILE_SLUG}_open_data"))
    os.makedirs(path, exist_ok=True)
    return path


def _write_geojson(path: str, features: list[dict[str, Any]]) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"type": "FeatureCollection", "features": features}, fh, ensure_ascii=False)


def _coords_bbox(geom: dict[str, Any]) -> list[float] | None:
    xs: list[float] = []
    ys: list[float] = []

    def walk(c: Any) -> None:
        if isinstance(c, (list, tuple)) and c and isinstance(c[0], (int, float)):
            xs.append(float(c[0])); ys.append(float(c[1]))
        elif isinstance(c, (list, tuple)):
            for item in c:
                walk(item)

    walk((geom or {}).get("coordinates"))
    return [min(xs), min(ys), max(xs), max(ys)] if xs else None


def _intersects(a: list[float], b: list[float]) -> bool:
    return not (a[2] < b[0] or a[0] > b[2] or a[3] < b[1] or a[1] > b[3])


def _result(files: list[dict[str, Any]], source: str, license_text: str = "", attribution: str = "", **extra: Any) -> dict[str, Any]:
    meta = SOURCES[source]
    return {"_files": files, "_source": source, "_license": license_text or meta["license"],
            "_attribution": attribution or meta["attribution"], **extra}


# --------------------------------------------------------------------------------------------- sources (worker)

def _geoboundaries(args: dict[str, Any], net: dict[str, Any] | None) -> dict[str, Any]:
    iso3 = str(args.get("country_iso3") or "IDN").strip().upper()
    level = str(args.get("admin_level") or "ADM1").strip().upper()
    if level not in {f"ADM{i}" for i in range(6)}:
        return tool_error("admin_level must be ADM0..ADM5.", code="BAD_ARGUMENT")
    try:
        meta = _http_json(f"https://www.geoboundaries.org/api/current/gbOpen/{iso3}/{level}/", net)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return tool_error(f"geoBoundaries has no {level} for {iso3}.", code="NOT_AVAILABLE",
                              suggestion="Try a lower admin_level (e.g. ADM2 for Indonesian regencies), or big_rbi for Indonesian kecamatan/desa.")
        raise
    simplified = bool(args.get("simplified", True))
    url = meta.get("simplifiedGeometryGeoJSON" if simplified else "gjDownloadURL")
    file_name = f"geoBoundaries_{iso3}_{level}{'_simplified' if simplified else ''}.geojson"
    # one download per country and level, kept in the cache: a file a layer already has open is never written again
    cached = os.path.join(_cache_dir(), file_name)
    if not os.path.isfile(cached):
        _download(url, cached, net, timeout=300)
    box = _bbox(args)
    path = os.path.join(_out_dir(args), file_name.replace(".geojson", f"_{_tag(box)}.geojson") if box else file_name)
    if not os.path.isfile(path):
        if box:
            with open(cached, encoding="utf-8") as fh:
                data = json.load(fh)
            keep = [f for f in data.get("features", []) if (fb := _coords_bbox(f.get("geometry"))) and _intersects(fb, box)]
            _write_geojson(path, keep)
        else:
            shutil.copyfile(cached, path)
    name = f"geoBoundaries {iso3} {level}"
    return _result([{"path": path, "kind": "vector", "name": name}], "geoboundaries",
                   license_text=str(meta.get("boundaryLicense") or ""),
                   attribution=f"geoBoundaries ({meta.get('boundarySource') or 'various'}), {meta.get('boundaryYearRepresented') or ''}".strip(", "),
                   units_in_country=meta.get("admUnitCount"))


def _tiles(bbox: list[float], step: int) -> list[tuple[int, int]]:
    """Lower-left corners (lat, lon) of `step`-degree tiles covering bbox."""
    out = []
    lat = math.floor(bbox[1] / step) * step
    while lat < bbox[3]:
        lon = math.floor(bbox[0] / step) * step
        while lon < bbox[2]:
            out.append((lat, lon))
            lon += step
        lat += step
    return out


def _tile_missing(message: str) -> bool:
    """A tile the server does not have (HTTP 404: open sea, outside the dataset), as opposed to a failed download."""
    text = str(message)
    return "response code: 404" in text or "HTTP error code: 404" in text or "No such file or directory" in text or "does not exist in the file system" in text


def _snapped(bbox: list[float], gt: tuple[float, ...]) -> list[float]:
    """bbox widened to whole cells of the source grid, so every cell is copied as it is (no cell cut or counted twice)."""
    x0, dx, y0, dy = gt[0], gt[1], gt[3], abs(gt[5])
    eps = 1e-9
    return [x0 + math.floor((bbox[0] - x0) / dx + eps) * dx, y0 - math.ceil((y0 - bbox[1]) / dy - eps) * dy,
            x0 + math.ceil((bbox[2] - x0) / dx - eps) * dx, y0 - math.floor((y0 - bbox[3]) / dy + eps) * dy]


def _warp_tiles(gdal: Any, sources: list[str], bbox: list[float], dst: str, *, resample: str = "nearest",
                nodata: float | None = None) -> tuple[int, list[str]]:
    """Mosaic of the tiles cut to bbox on the source grid. Tiles the server does not have stay no-data;
    any other failure stops the download, so a broken connection never reads as sea or elevation 0."""
    opened, missing, failed = [], [], []
    for src in sources:
        tile = src.replace("\\", "/").rsplit("/", 1)[-1]
        try:
            ds = gdal.Open(src)
        except RuntimeError as exc:
            if _tile_missing(str(exc)):
                missing.append(tile)
            else:
                failed.append(f"{tile}: {exc}")
            continue
        if ds is None:
            failed.append(f"{tile}: could not be opened")
            continue
        opened.append(src)
        ds = None
    if failed:
        raise RuntimeError(f"{len(failed)} tile(s) could not be downloaded or read: {'; '.join(failed[:3])}")
    if not opened:
        return 0, missing
    vrt_path = f"/vsimem/{_tag(dst)}.vrt"
    vrt = gdal.BuildVRT(vrt_path, opened, VRTNodata=nodata) if nodata is not None else gdal.BuildVRT(vrt_path, opened)
    gt = vrt.GetGeoTransform()
    options = {"outputBounds": _snapped(bbox, gt), "xRes": gt[1], "yRes": abs(gt[5]), "resampleAlg": resample,
               "creationOptions": ["COMPRESS=DEFLATE", "TILED=YES", "BIGTIFF=IF_SAFER"]}
    if nodata is not None:
        options["dstNodata"] = nodata
    try:
        gdal.Warp(dst, vrt, **options)
    finally:
        vrt = None
        gdal.Unlink(vrt_path)
    return len(opened), missing


def _copernicus_dem(args: dict[str, Any], net: dict[str, Any] | None) -> dict[str, Any]:
    box = _bbox(args)
    if box is None:
        return tool_error("copernicus_dem needs bbox_wgs84 (or layer / use_map_extent).", code="BAD_ARGUMENT")
    err = _area_guard(box, 4, 25, args)
    if err:
        return err
    srcs = []
    for lat, lon in _tiles(box, 1):
        ns, ew = ("N" if lat >= 0 else "S"), ("E" if lon >= 0 else "W")
        name = f"Copernicus_DSM_COG_10_{ns}{abs(lat):02d}_00_{ew}{abs(lon):03d}_00_DEM"
        srcs.append(f"/vsicurl/https://copernicus-dem-30m.s3.amazonaws.com/{name}/{name}.tif")
    dst = os.path.join(_out_dir(args), f"copernicus_dem_{_tag(box)}.tif")
    with _gdal_network(net) as gdal:
        used, missing = _warp_tiles(gdal, srcs, box, dst, resample="bilinear", nodata=-9999.0)
    if not used:
        return tool_error("The Copernicus DEM has no tiles for this area (open sea or outside the dataset).", code="NO_DATA",
                          tiles_missing=missing)
    extra = {"note": "Cells without a DEM tile (open sea) are no-data (-9999), not elevation 0."} if missing else {}
    return _result([{"path": dst, "kind": "raster", "name": "Copernicus DEM GLO-30"}], "copernicus_dem",
                   tiles_used=used, tiles_missing=missing, **extra)


def _esa_worldcover(args: dict[str, Any], net: dict[str, Any] | None) -> dict[str, Any]:
    box = _bbox(args)
    if box is None:
        return tool_error("esa_worldcover needs bbox_wgs84 (or layer / use_map_extent).", code="BAD_ARGUMENT")
    err = _area_guard(box, 1, 4, args)
    if err:
        return err
    year = int(args.get("year") or 2021)
    if year not in (2020, 2021):
        return tool_error("ESA WorldCover exists for 2020 and 2021.", code="BAD_ARGUMENT")
    ver = "v200" if year == 2021 else "v100"
    srcs = []
    for lat, lon in _tiles(box, 3):
        tile = f"{'N' if lat >= 0 else 'S'}{abs(lat):02d}{'E' if lon >= 0 else 'W'}{abs(lon):03d}"
        srcs.append(f"/vsicurl/https://esa-worldcover.s3.eu-central-1.amazonaws.com/{ver}/{year}/map/ESA_WorldCover_10m_{year}_{ver}_{tile}_Map.tif")
    dst = os.path.join(_out_dir(args), f"esa_worldcover_{year}_{_tag(box)}.tif")
    with _gdal_network(net) as gdal:
        used, missing = _warp_tiles(gdal, srcs, box, dst, nodata=0)
    if not used:
        return tool_error("No WorldCover tiles cover this area.", code="NO_DATA", tiles_missing=missing)
    return _result([{"path": dst, "kind": "raster", "name": f"ESA WorldCover {year}", "style": "worldcover"}], "esa_worldcover",
                   tiles_used=used, tiles_missing=missing)


_GHSL_BASE = "https://jeodpp.jrc.ec.europa.eu/ftp/jrc-opendata/GHSL/GHS_POP_GLOBE_R2023A"
_GHSL_ORIGIN = (-180.0079170, 89.0995835)  # upper-left corner of tile R1_C1 (10-degree tiles, EPSG:4326)


def _ghsl_population(args: dict[str, Any], net: dict[str, Any] | None) -> dict[str, Any]:
    box = _bbox(args)
    if box is None:
        return tool_error("ghsl_population needs bbox_wgs84 (or layer / use_map_extent).", code="BAD_ARGUMENT")
    err = _area_guard(box, 4, 25, args)
    if err:
        return err
    year = int(args.get("year") or 2020)
    if year < 1975 or year > 2030 or year % 5:
        return tool_error("GHS-POP epochs are 1975, 1980, ... 2030.", code="BAD_ARGUMENT")
    res = "3ss" if str(args.get("resolution") or "100m").lower() in ("100m", "3ss") else "30ss"
    product = f"GHS_POP_E{year}_GLOBE_R2023A_4326_{res}"
    cols = range(int((box[0] - _GHSL_ORIGIN[0]) // 10) + 1, int((box[2] - _GHSL_ORIGIN[0]) // 10) + 2)
    rows = range(int((_GHSL_ORIGIN[1] - box[3]) // 10) + 1, int((_GHSL_ORIGIN[1] - box[1]) // 10) + 2)
    srcs, missing, downloaded = [], [], 0
    for r in rows:
        for c in cols:
            name = f"{product}_V1_0_R{r}_C{c}"
            local = os.path.join(_cache_dir(), name + ".zip")
            if not os.path.isfile(local):
                try:
                    downloaded += _download(f"{_GHSL_BASE}/{product}/V1-0/tiles/{name}.zip", local, net, timeout=600)
                except urllib.error.HTTPError as exc:
                    if exc.code == 404:
                        missing.append(name)
                        continue
                    raise
            srcs.append(f"/vsizip/{local.replace(os.sep, '/')}/{name}.tif")
    if not srcs:
        return tool_error("No GHSL population tiles cover this area.", code="NO_DATA")
    dst = os.path.join(_out_dir(args), f"ghsl_pop_{year}_{res}_{_tag(box)}.tif")
    with _gdal_network(net) as gdal:
        used, bad = _warp_tiles(gdal, srcs, box, dst)
    if not used:
        return tool_error("GHSL tiles could not be read.", code="NO_DATA", tiles=bad)
    return _result([{"path": dst, "kind": "raster", "name": f"GHSL population {year} ({'100 m' if res == '3ss' else '1 km'})"}],
                   "ghsl_population", tiles_used=used, downloaded_mb=round(downloaded / 1e6, 1),
                   note="Values are residential population per cell; tiles are cached for later requests.")


def _dates(args: dict[str, Any], default_days: int) -> tuple[str, str]:
    end = str(args.get("end_date") or _dt.date.today().isoformat())
    start = str(args.get("start_date") or (_dt.date.fromisoformat(end) - _dt.timedelta(days=default_days)).isoformat())
    _dt.date.fromisoformat(start)
    return start, end


_USGS_LIMIT = 5000


def _usgs_earthquakes(args: dict[str, Any], net: dict[str, Any] | None) -> dict[str, Any]:
    box = _bbox(args)
    if box is None:
        return tool_error("usgs_earthquakes needs bbox_wgs84 (or layer / use_map_extent).", code="BAD_ARGUMENT")
    start, end = _dates(args, 30)
    # USGS reads a date as 00:00 UTC: the day after end_date makes end_date itself count
    until = (_dt.date.fromisoformat(end) + _dt.timedelta(days=1)).isoformat()
    q = urllib.parse.urlencode({
        "format": "geojson", "starttime": start, "endtime": until, "orderby": "time", "limit": _USGS_LIMIT,
        "minmagnitude": float(args.get("min_magnitude") if args.get("min_magnitude") is not None else 2.5),
        "minlongitude": box[0], "minlatitude": box[1], "maxlongitude": box[2], "maxlatitude": box[3],
    })
    data = _http_json(f"https://earthquake.usgs.gov/fdsnws/event/1/query?{q}", net, timeout=120)
    feats = []
    for f in data.get("features", []):
        p = f.get("properties") or {}
        t = p.get("time")
        feats.append({"type": "Feature", "geometry": f.get("geometry"), "properties": {
            "id": f.get("id"), "mag": p.get("mag"), "mag_type": p.get("magType"), "place": p.get("place"),
            "time_utc": _dt.datetime.fromtimestamp(t / 1000, _dt.timezone.utc).isoformat() if t else None,
            "depth_km": (f.get("geometry") or {}).get("coordinates", [None, None, None])[2],
            "tsunami": p.get("tsunami"), "felt": p.get("felt"), "alert": p.get("alert"), "url": p.get("url"),
        }})
    if not feats:
        return {"status": "empty", "note": f"No earthquakes >= M{args.get('min_magnitude', 2.5)} in this area between {start} and {end}."}
    path = os.path.join(_out_dir(args), f"usgs_earthquakes_{start}_{end}_{_tag(box, args.get('min_magnitude'))}.geojson")
    _write_geojson(path, feats)
    extra: dict[str, Any] = {}
    if len(feats) >= _USGS_LIMIT:
        extra = {"limit_reached": True,
                 "note": f"USGS returns at most {_USGS_LIMIT} events: these are the {_USGS_LIMIT} most recent. "
                         "Use a shorter period, a smaller area or a higher min_magnitude to get them all."}
    return _result([{"path": path, "kind": "vector", "name": f"USGS earthquakes {start} to {end} (UTC)"}], "usgs_earthquakes",
                   events=len(feats), **extra)


_BMKG_FEEDS = {"latest_m5": "gempaterkini", "felt": "gempadirasakan", "latest": "autogempa"}


def _bmkg_earthquakes(args: dict[str, Any], net: dict[str, Any] | None) -> dict[str, Any]:
    feed = str(args.get("feed") or "latest_m5").lower()
    if feed not in _BMKG_FEEDS:
        return tool_error("feed must be latest_m5, felt or latest.", code="BAD_ARGUMENT")
    data = _http_json(f"https://data.bmkg.go.id/DataMKG/TEWS/{_BMKG_FEEDS[feed]}.json", net)
    events = (data.get("Infogempa") or {}).get("gempa") or []
    if isinstance(events, dict):
        events = [events]
    box = _bbox(args)
    feats = []
    for e in events:
        try:
            lat, lon = (float(v) for v in str(e.get("Coordinates")).split(","))
        except (TypeError, ValueError):
            continue
        if box and not _intersects([lon, lat, lon, lat], box):
            continue
        props = {k.lower(): v for k, v in e.items() if k not in ("Coordinates", "Shakemap")}
        try:
            props["magnitude"] = float(props.get("magnitude"))
            props["kedalaman_km"] = float(str(e.get("Kedalaman", "")).split()[0])
        except (TypeError, ValueError, IndexError):
            pass
        if e.get("Shakemap"):
            props["shakemap_url"] = f"https://data.bmkg.go.id/DataMKG/TEWS/{e['Shakemap']}"
        feats.append({"type": "Feature", "geometry": {"type": "Point", "coordinates": [lon, lat]}, "properties": props})
    if not feats:
        return {"status": "empty", "note": "The BMKG feed has no events in this area."}
    path = os.path.join(_out_dir(args), f"bmkg_{_BMKG_FEEDS[feed]}_{_dt.datetime.now():%Y%m%d_%H%M}.geojson")
    _write_geojson(path, feats)
    return _result([{"path": path, "kind": "vector", "name": f"BMKG gempa ({feed})"}], "bmkg_earthquakes", events=len(feats))


def _meteo_points(args: dict[str, Any]) -> list[tuple[float, float, str]] | dict[str, Any]:
    pts = args.get("points")
    out: list[tuple[float, float, str]] = []
    if pts:
        for i, p in enumerate(pts):
            try:
                out.append((float(p[0]), float(p[1]), str(p[2]) if len(p) > 2 else f"P{i + 1}"))
            except (TypeError, ValueError, IndexError):
                return tool_error("points must be [[lon, lat], ...] or [[lon, lat, label], ...].", code="BAD_ARGUMENT")
    else:
        box = _bbox(args)
        if box is None:
            return tool_error("open_meteo needs points, a bbox or a layer.", code="BAD_ARGUMENT")
        step = max(0.01, float(args.get("grid_spacing_deg") or 0.25))
        y = box[1] + step / 2
        while y < box[3]:
            x = box[0] + step / 2
            while x < box[2]:
                out.append((round(x, 5), round(y, 5), f"G{len(out) + 1}"))
                x += step
            y += step
        if not out:
            out.append((round((box[0] + box[2]) / 2, 5), round((box[1] + box[3]) / 2, 5), "center"))
    if len(out) > 100:
        return tool_error(f"{len(out)} locations requested; the limit is 100.", code="AREA_TOO_LARGE",
                          suggestion="Increase grid_spacing_deg or use fewer points.")
    return out


def _open_meteo(args: dict[str, Any], net: dict[str, Any] | None) -> dict[str, Any]:
    pts = _meteo_points(args)
    if isinstance(pts, dict):
        return pts
    start, end = _dates(args, 7)
    daily = [str(v) for v in (args.get("daily") or DEFAULT_METEO_DAILY)]
    recent = _dt.date.fromisoformat(end) > _dt.date.today() - _dt.timedelta(days=6)
    base = "https://api.open-meteo.com/v1/forecast" if recent else "https://archive-api.open-meteo.com/v1/archive"
    feats = []
    for i in range(0, len(pts), 50):
        chunk = pts[i:i + 50]
        q = urllib.parse.urlencode({
            "latitude": ",".join(str(p[1]) for p in chunk), "longitude": ",".join(str(p[0]) for p in chunk),
            "start_date": start, "end_date": end, "daily": ",".join(daily), "timezone": "auto",
        })
        try:
            data = _http_json(f"{base}?{q}", net, timeout=120)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:300]
            return tool_error(f"Open-Meteo refused the request: {body}", code="BAD_ARGUMENT")
        rows = data if isinstance(data, list) else [data]
        for (lon, lat, label), row in zip(chunk, rows):
            d = row.get("daily") or {}
            units = row.get("daily_units") or {}
            for j, day in enumerate(d.get("time") or []):
                props = {"location": label, "date": day, "lon": lon, "lat": lat}
                for var in daily:
                    vals = d.get(var) or []
                    props[var] = vals[j] if j < len(vals) else None
                feats.append({"type": "Feature", "geometry": {"type": "Point", "coordinates": [lon, lat]}, "properties": props})
    path = os.path.join(_out_dir(args), f"open_meteo_{start}_{end}_{_tag(pts, daily)}.geojson")
    _write_geojson(path, feats)
    return _result([{"path": path, "kind": "vector", "name": f"Open-Meteo daily {start} to {end}"}], "open_meteo",
                   locations=len(pts), days=len(feats) // max(1, len(pts)), endpoint="forecast" if recent else "archive",
                   units=units if pts else {})


def _big_rbi(args: dict[str, Any], net: dict[str, Any] | None) -> dict[str, Any]:
    folder = str(args.get("list_folder") or "").strip()
    if folder:
        q = "" if folder.lower() in ("root", "/") else f"/{urllib.parse.quote(folder)}"
        data = _http_json(f"{BIG_ROOT}{q}?f=json", net)
        return {"status": "ok", "folder": folder, "folders": data.get("folders", []),
                "services": [s.get("name") for s in data.get("services", [])][:300],
                "note": "Load one with service_path='FOLDER/Name'."}
    path = str(args.get("service_path") or BIG_SERVICES.get(str(args.get("service") or "rbi_basemap").lower(), "")).strip("/")
    if not path:
        return tool_error(f"Unknown service; use one of {', '.join(BIG_SERVICES)} or service_path.", code="BAD_ARGUMENT")
    info = _http_json(f"{BIG_ROOT}/{urllib.parse.quote(path)}/MapServer?f=json", net)
    if info.get("error"):
        return tool_error(f"BIG service '{path}' is not available: {info['error'].get('message')}", code="NOT_AVAILABLE")
    layers = [{"index": item.get("id"), "name": item.get("name")} for item in info.get("layers", [])][:200]
    return _result([{"service": f"{BIG_ROOT}/{path}/MapServer", "kind": "service", "name": f"BIG {path.split('/')[-1]}",
                     "as_vector": bool(args.get("as_vector")), "layer_index": args.get("layer_index")}], "big_rbi",
                   service_layers=layers)


_HANDLERS = {
    "geoboundaries": _geoboundaries,
    "copernicus_dem": _copernicus_dem,
    "esa_worldcover": _esa_worldcover,
    "ghsl_population": _ghsl_population,
    "usgs_earthquakes": _usgs_earthquakes,
    "bmkg_earthquakes": _bmkg_earthquakes,
    "open_meteo": _open_meteo,
    "big_rbi": _big_rbi,
}


def prefetch_open_dataset(args: dict[str, Any], net_config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Worker-thread download step (pure Python + GDAL; never touches QGIS objects)."""
    source = str(args.get("source") or "").strip().lower()
    handler = _HANDLERS.get(source)
    if handler is None:
        return tool_error(f"Unknown source '{source}'. Call open_data_catalog.", code="BAD_ARGUMENT", sources=list(SOURCES))
    if args.get("_area_error"):
        return args["_area_error"]
    try:
        return handler(args, net_config)
    except Exception as exc:  # network, HTTP, GDAL
        return tool_error(f"{SOURCES[source]['title']}: {type(exc).__name__}: {exc}", code="NETWORK_ERROR",
                          suggestion="Check the internet connection / proxy in QGIS Settings > Options > Network, then retry.")


# --------------------------------------------------------------------------------------------- main thread

def resolve_open_dataset_on_main(args: dict[str, Any], settings: SettingsStore | None = None) -> None:
    """Fills bbox_wgs84 from `layer` / `use_map_extent`, layer features for Open-Meteo, and `_out_dir`, on the QGIS thread."""
    from qgis.core import QgsCoordinateReferenceSystem, QgsProject

    from ..core.compat import make_coord_transform
    from ..core.spatial_harness import resolve_qgis_layer

    proj = QgsProject.instance()
    wgs = QgsCoordinateReferenceSystem("EPSG:4326")
    if args.get("output_folder"):
        from ..core.connected_folders import resolve_in_connected_folders
        target, _cf, err = resolve_in_connected_folders(str(args["output_folder"]), require_write=True, settings=settings)
        if err:
            args["_area_error"] = tool_error(err, code="PATH_NOT_ALLOWED")
            return
        args["_out_dir"] = target
    if _bbox(args) is not None:
        return
    rect, crs = None, None
    if args.get("layer"):
        lyr = resolve_qgis_layer(str(args["layer"]))
        if lyr is None:
            args["_area_error"] = tool_error(f"Layer '{args['layer']}' not found.", code="LAYER_NOT_FOUND")
            return
        rect, crs = lyr.extent(), lyr.crs()
        if str(args.get("source")) == "open_meteo" and not args.get("points") and hasattr(lyr, "getFeatures"):
            xf = make_coord_transform(crs, wgs, proj) if crs != wgs else None
            pts = []
            for f in lyr.getFeatures():
                g = f.geometry()
                if g is None or g.isNull():
                    continue
                c = g.pointOnSurface().asPoint()
                c = xf.transform(c) if xf else c
                label = next((str(f[n]) for n in ("name", "nama", "NAME", "shapeName", "label") if n in f.fields().names()), f"F{f.id()}")
                pts.append([round(c.x(), 5), round(c.y(), 5), label])
                if len(pts) > 100:
                    break
            args["points"] = pts
    elif args.get("use_map_extent"):
        import qgis.utils
        iface = getattr(qgis.utils, "iface", None)
        if iface is not None and iface.mapCanvas() is not None:
            rect, crs = iface.mapCanvas().extent(), iface.mapCanvas().mapSettings().destinationCrs()
    if rect is not None and crs is not None and crs.isValid():
        if crs != wgs:
            rect = make_coord_transform(crs, wgs, proj).transformBoundingBox(rect)
        args["bbox_wgs84"] = [round(rect.xMinimum(), 6), round(rect.yMinimum(), 6), round(rect.xMaximum(), 6), round(rect.yMaximum(), 6)]


def _set_metadata(layer: Any, license_text: str, attribution: str, source: str) -> None:
    md = layer.metadata()
    md.setTitle(layer.name())
    md.setLicenses([license_text])
    md.setRights([attribution])
    md.setAbstract(f"Loaded by {PRODUCT} from {SOURCES[source]['title']}. {attribution}. License: {license_text}.")
    layer.setMetadata(md)
    try:
        layer.serverProperties().setAttribution(attribution)
    except AttributeError:
        pass


def _style_worldcover(layer: Any) -> None:
    from qgis.core import QgsPalettedRasterRenderer
    from qgis.PyQt.QtGui import QColor

    classes = [QgsPalettedRasterRenderer.Class(v, QColor(c), label) for v, c, label in WORLDCOVER_CLASSES]
    layer.setRenderer(QgsPalettedRasterRenderer(layer.dataProvider(), 1, classes))


def _load_open_dataset(args: dict[str, Any], settings: SettingsStore | None = None) -> dict[str, Any]:
    from qgis.core import QgsProject, QgsRasterLayer, QgsVectorLayer

    pre = args.get("_prefetched")
    if not isinstance(pre, dict):  # direct call (tests, chat): resolve and download inline
        resolve_open_dataset_on_main(args, settings)
        pre = prefetch_open_dataset(args, None)
    if pre.get("_error") or "_files" not in pre:
        return pre
    proj = QgsProject.instance()
    source = pre["_source"]
    loaded = []
    for item in pre["_files"]:
        name = str(args.get("layer_name") or item["name"])
        if item["kind"] == "vector":
            lyr = QgsVectorLayer(item["path"], name, "ogr")
        elif item["kind"] == "raster":
            lyr = QgsRasterLayer(item["path"], name)
        else:
            url = item["service"]
            if item.get("as_vector"):
                idx = item.get("layer_index")
                svc_layers = pre.get("service_layers") or []
                if idx is None and len(svc_layers) == 1:
                    idx = svc_layers[0]["index"]
                if idx is None:
                    return tool_error("as_vector needs layer_index (see service_layers).", code="BAD_ARGUMENT",
                                      service_layers=pre.get("service_layers"))
                lyr = QgsVectorLayer(f"crs='EPSG:4326' url='{url}/{int(idx)}'", name, "arcgisfeatureserver")
            else:
                lyr = QgsRasterLayer(f"crs='EPSG:3857' format='PNG32' layer='' url='{url}'", name, "arcgismapserver")
        if not lyr.isValid():
            return tool_error(f"QGIS could not open '{name}'.", code="LOAD_FAILED", path=item.get("path") or item.get("service"))
        if item.get("style") == "worldcover":
            _style_worldcover(lyr)
        _set_metadata(lyr, pre["_license"], pre["_attribution"], source)
        add_layer_cartographic(proj, lyr)
        row = {"name": lyr.name(), "id": lyr.id(), "source": item.get("path") or item.get("service")}
        if item["kind"] == "vector" or item.get("as_vector"):
            row["features"] = lyr.featureCount()
        elif item["kind"] == "raster":
            row["size_px"] = [lyr.width(), lyr.height()]
        loaded.append(row)
    out: dict[str, Any] = {"status": "ok", "source": source, "layers": loaded,
                           "license": pre["_license"], "attribution": pre["_attribution"]}
    out.update({k: v for k, v in pre.items() if not k.startswith("_")})
    if not args.get("_out_dir") and any(item.get("path") for item in pre["_files"]):
        out["storage_note"] = ("Saved in the system temp folder; pass output_folder (a Read & Write Connected Folder) "
                               "to keep the files with the project.")
    return out


def _catalog(_args: dict[str, Any]) -> dict[str, Any]:
    from .open_geodata_tools import BASEMAP_PRESETS, BASEMAP_LICENSES

    return {
        "datasets": [{"source": k, **v} for k, v in SOURCES.items()],
        "basemaps": [{"preset": k, "title": t, "license": BASEMAP_LICENSES.get(k, "")} for k, (t, _u) in BASEMAP_PRESETS.items()],
        "also": "OpenStreetMap features: fetch_osm_overpass. Sentinel-2 / Landsat scenes: search_stac_catalog. Place names: geocode.",
        "usage": "load_open_dataset(source=..., bbox_wgs84=[xmin, ymin, xmax, ymax] | layer=... | use_map_extent=true, ...)",
    }


def register_open_dataset_tools(registry: ToolRegistry, settings: SettingsStore) -> None:
    registry.register(ToolSpec(
        name="open_data_catalog",
        category="open_data",
        danger="read",
        description=("List the open datasets agents can load into QGIS (administrative boundaries, elevation, land cover, "
                     "population, earthquakes, weather, Indonesian BIG services, open basemaps) with coverage, license and "
                     "attribution."),
        parameters={"type": "object", "properties": {}},
        handler=_catalog,
    ))
    registry.register(ToolSpec(
        name="load_open_dataset",
        category="open_data",
        danger="write",
        description=("Download an open dataset for an area and add it to the project, with license and attribution in the "
                     "layer metadata: geoboundaries, copernicus_dem, esa_worldcover, ghsl_population, usgs_earthquakes, "
                     "bmkg_earthquakes, open_meteo, big_rbi. Area: bbox_wgs84, a layer's extent, or the current map view. "
                     "Call open_data_catalog for each source's options."),
        parameters={"type": "object", "properties": {
            "source": {"type": "string", "enum": list(SOURCES)},
            "bbox_wgs84": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4,
                           "description": "[xmin_lon, ymin_lat, xmax_lon, ymax_lat]."},
            "layer": {"type": "string", "description": "Use this layer's extent as the area (Open-Meteo: its features as locations)."},
            "use_map_extent": {"type": "boolean", "description": "Use the current Map Canvas extent as the area."},
            "confirm_large_area": {"type": "boolean", "description": "Allow larger areas for raster sources."},
            "output_folder": {"type": "string", "description": "Read & Write Connected Folder for the files (default: temp folder)."},
            "layer_name": {"type": "string", "description": "Name of the new layer."},
            "country_iso3": {"type": "string", "description": "geoboundaries: ISO3 code (default IDN)."},
            "admin_level": {"type": "string", "description": "geoboundaries: ADM0..ADM5 (default ADM1)."},
            "simplified": {"type": "boolean", "description": "geoboundaries: simplified geometry (default true)."},
            "year": {"type": "integer", "description": "esa_worldcover: 2020/2021; ghsl_population: 1975-2030 step 5."},
            "resolution": {"type": "string", "enum": ["100m", "1km"], "description": "ghsl_population cell size."},
            "start_date": {"type": "string", "description": "YYYY-MM-DD (usgs_earthquakes, open_meteo)."},
            "end_date": {"type": "string", "description": "YYYY-MM-DD (usgs_earthquakes, open_meteo)."},
            "min_magnitude": {"type": "number", "description": "usgs_earthquakes minimum magnitude (default 2.5)."},
            "feed": {"type": "string", "enum": ["latest_m5", "felt", "latest"], "description": "bmkg_earthquakes feed."},
            "points": {"type": "array", "items": {"type": "array"}, "description": "open_meteo: [[lon, lat, label?], ...]."},
            "grid_spacing_deg": {"type": "number", "description": "open_meteo grid spacing over a bbox (default 0.25)."},
            "daily": {"type": "array", "items": {"type": "string"},
                      "description": "open_meteo daily variables, e.g. precipitation_sum, temperature_2m_mean, wind_speed_10m_max, et0_fao_evapotranspiration."},
            "service": {"type": "string", "enum": list(BIG_SERVICES), "description": "big_rbi preset service."},
            "service_path": {"type": "string", "description": "big_rbi: any 'FOLDER/Name' MapServer under geoservices.big.go.id/rbi."},
            "list_folder": {"type": "string", "description": "big_rbi: list services of a folder ('root' for all folders)."},
            "as_vector": {"type": "boolean", "description": "big_rbi: load layer_index as vector features."},
            "layer_index": {"type": "integer", "description": "big_rbi: MapServer layer index for as_vector."},
        }, "required": ["source"]},
        handler=lambda a: _load_open_dataset(a, settings),
    ))
