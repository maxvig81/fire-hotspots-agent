"""EFFIS burnt-area perimeters (fire extent) for the map's perimeters layer.

The Copernicus EMS / EFFIS WFS serves MODIS current-year burnt-area polygons
(fire extent, with an ``area_ha`` estimate) on the same gateway the hotspot
extractor already uses. This module fetches the polygons intersecting a bbox and
returns a compact, SVG-ready manifest (rings in lon/lat) that the widget renders
as a native <path> layer — no reprojection needed (the map is equirectangular).

Burnt areas © EFFIS / Copernicus Emergency Management Service.

Robustness: the WFS gateway is known to throttle (500/503/429), so requests use
a browser User-Agent, a single-line OGC BBOX filter, exponential backoff, and a
short cache; on persistent failure an empty manifest is returned so the widget
degrades gracefully. The GML parser is schema-tolerant (attribute names for the
area / place / date vary across deployments), so it keeps working if EFFIS
renames fields.
"""
from __future__ import annotations

import math
import os
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

ENDPOINT = os.environ.get("EFFIS_ENDPOINT", "https://maps.effis.emergency.copernicus.eu/gwis")
BA_LAYER = os.environ.get("EFFIS_BA_LAYER", "modis.ba")  # MODIS burnt areas (polygons)
ATTRIBUTION = "Burnt areas © EFFIS / Copernicus EMS"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/125 Safari/537.36")

WORLD_BBOX = [-180.0, -60.0, 180.0, 84.0]
MAXFEATURES = int(os.environ.get("EFFIS_MAXFEATURES", "500"))
REQUEST_TIMEOUT = int(os.environ.get("EFFIS_TIMEOUT", "8"))
RETRIES = int(os.environ.get("EFFIS_RETRIES", "1"))
BACKOFF = (2.0, 4.0)
SIMPLIFY_TOL = float(os.environ.get("EFFIS_SIMPLIFY_TOL", "0.01"))  # degrees
COORD_DECIMALS = 4

GML = "http://www.opengis.net/gml"
_lock = threading.Lock()
_cache: dict = {}
_CACHE_TTL = 3600.0        # cache successful burnt-area results (~daily updates)
_CACHE_TTL_FAIL = 120.0    # re-check soon when the WFS is unavailable

# Candidate attribute names (lowercased) for the fields we surface.
_AREA_KEYS = ("area_ha", "areaha", "area", "ha", "gha", "surface")
_PLACE_KEYS = ("place", "commune", "name", "lau_name", "municipali", "province", "nuts_name")
_PROVINCE_KEYS = ("province", "nuts_name", "region", "admlvl2")
_COUNTRY_KEYS = ("country", "countryful", "nuts0", "adm0")
_DATE_KEYS = ("firedate", "fire_date", "initialdat", "initialdate", "lastupdate", "lastupdat", "date")


# --------------------------------------------------------------------------- #
# WFS request
# --------------------------------------------------------------------------- #
def _bbox_filter(bbox: list[float]) -> str:
    # msGeometry BBOX; EFFIS returns EPSG:4326 in lat/lon axis order, so the
    # envelope corners are "lat lon" (mirrors the hotspot extractor).
    minlon, minlat, maxlon, maxlat = bbox
    return (
        '<Filter xmlns:gml="http://www.opengis.net/gml">'
        '<BBOX><PropertyName>msGeometry</PropertyName>'
        f'<gml:Envelope srsName="EPSG:4326">'
        f'<gml:lowerCorner>{minlat} {minlon}</gml:lowerCorner>'
        f'<gml:upperCorner>{maxlat} {maxlon}</gml:upperCorner>'
        '</gml:Envelope></BBOX></Filter>'
    )


def _wfs_get(bbox: list[float]) -> bytes | None:
    params = {
        "SERVICE": "WFS", "VERSION": "1.1.0", "REQUEST": "GetFeature",
        "TYPENAME": BA_LAYER, "SRSNAME": "EPSG:4326",
        "MAXFEATURES": str(MAXFEATURES),
        "FILTER": _bbox_filter(bbox),
    }
    url = ENDPOINT + "?" + urlencode(params)
    for attempt in range(RETRIES + 1):
        try:
            req = Request(url, headers={"User-Agent": UA})
            with urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                data = resp.read()
            if data and b"FeatureCollection" in data:
                return data
        except HTTPError as ex:
            if ex.code not in (500, 502, 503, 504, 429):
                break
        except (URLError, TimeoutError, OSError):
            pass
        if attempt < RETRIES:
            time.sleep(BACKOFF[min(attempt, len(BACKOFF) - 1)])
    return None


# --------------------------------------------------------------------------- #
# GML parsing (schema-tolerant)
# --------------------------------------------------------------------------- #
def _localname(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _rings_from_feature(feat: ET.Element) -> list[list[float]]:
    """Return each ring as a flat [lon, lat, lon, lat, ...] list (lat/lon axis
    order in the source is swapped to lon/lat here)."""
    rings: list[list[float]] = []
    for pl in feat.iter(f"{{{GML}}}posList"):
        if not pl.text:
            continue
        nums = pl.text.split()
        flat: list[float] = []
        for k in range(0, len(nums) - 1, 2):
            try:
                lat = float(nums[k]); lon = float(nums[k + 1])
            except ValueError:
                continue
            flat.append(lon); flat.append(lat)
        if len(flat) >= 6:
            rings.append(flat)
    # Fallback: older gml:coordinates ("lat,lon lat,lon")
    if not rings:
        for co in feat.iter(f"{{{GML}}}coordinates"):
            if not co.text:
                continue
            flat = []
            for pair in co.text.split():
                try:
                    lat_s, lon_s = pair.split(",")[:2]
                    flat.append(float(lon_s)); flat.append(float(lat_s))
                except (ValueError, IndexError):
                    continue
            if len(flat) >= 6:
                rings.append(flat)
    return rings


def _attrs_from_feature(feat: ET.Element) -> dict:
    attrs: dict = {}
    for child in feat:
        ln = _localname(child.tag).lower()
        if ln in ("msgeometry", "geometry") or child.find(f".//{{{GML}}}posList") is not None:
            continue
        if child.text and child.text.strip():
            attrs[ln] = child.text.strip()
    return attrs


def _first(attrs: dict, keys: tuple[str, ...]):
    for k in keys:
        if k in attrs and attrs[k] not in ("", None):
            return attrs[k]
    return None


def _parse(data: bytes) -> list[dict]:
    root = ET.fromstring(data)
    feats: list[dict] = []
    target = "}" + BA_LAYER  # feature element localname == the typename
    for el in root.iter():
        if not el.tag.endswith(target):
            continue
        rings = _rings_from_feature(el)
        if not rings:
            continue
        attrs = _attrs_from_feature(el)
        area_raw = _first(attrs, _AREA_KEYS)
        try:
            area_ha = round(float(area_raw), 1) if area_raw is not None else None
        except ValueError:
            area_ha = None
        feats.append({
            "area_ha": area_ha,
            "place": _first(attrs, _PLACE_KEYS),
            "province": _first(attrs, _PROVINCE_KEYS),
            "country": _first(attrs, _COUNTRY_KEYS),
            "firedate": _first(attrs, _DATE_KEYS),
            "rings": rings,
        })
    return feats


# --------------------------------------------------------------------------- #
# Geometry simplification
# --------------------------------------------------------------------------- #
def _simplify_flat(flat: list[float], tol: float) -> list[float]:
    pts = [(flat[i], flat[i + 1]) for i in range(0, len(flat), 2)]
    if len(pts) <= 4:
        return [round(c, COORD_DECIMALS) for c in flat]
    keep = _dp(pts, tol)
    out: list[float] = []
    for x, y in keep:
        out.append(round(x, COORD_DECIMALS)); out.append(round(y, COORD_DECIMALS))
    return out


def _dp(pts, tol):
    if len(pts) < 3:
        return pts
    ax, ay = pts[0]; bx, by = pts[-1]
    dmax, idx = 0.0, 0
    for i in range(1, len(pts) - 1):
        d = _perp(pts[i], (ax, ay), (bx, by))
        if d > dmax:
            dmax, idx = d, i
    if dmax > tol:
        left = _dp(pts[:idx + 1], tol)
        right = _dp(pts[idx:], tol)
        return left[:-1] + right
    return [pts[0], pts[-1]]


def _perp(p, a, b):
    px, py = p; ax, ay = a; bx, by = b
    dx, dy = bx - ax, by - ay
    if dx == 0 and dy == 0:
        return math.hypot(px - ax, py - ay)
    t = ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)
    t = max(0.0, min(1.0, t))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #
def _within_days(firedate: str | None, days: int) -> bool:
    if not firedate:
        return True  # keep when unknown
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d", "%Y-%m-%dT%H:%M:%S"):
        try:
            dt = datetime.strptime(firedate[:19], fmt).replace(tzinfo=timezone.utc)
            return dt >= datetime.now(timezone.utc) - timedelta(days=days)
        except ValueError:
            continue
    return True


def build_perimeters_manifest(bbox: list[float] | None = None,
                              days: int | None = None) -> dict:
    """Fetch EFFIS burnt-area perimeters intersecting ``bbox``.

    ``days`` (optional) keeps only polygons whose fire date is within the last
    ``days`` days (client-side; features without a parsable date are kept).
    Returns ``{layer:"perimeters", bbox, attribution, features:[{area_ha, place,
    province, country, firedate, rings:[[lon,lat,...]]}], count, total_area_ha}``.
    """
    box = [float(v) for v in (bbox or WORLD_BBOX)]
    day_key = datetime.now(timezone.utc).strftime("%Y%m%d")
    ck = (round(box[0], 2), round(box[1], 2), round(box[2], 2), round(box[3], 2), days, day_key)
    now = time.time()
    with _lock:
        hit = _cache.get(ck)
        if hit:
            ttl = _CACHE_TTL if hit[1].get("available") else _CACHE_TTL_FAIL
            if now - hit[0] < ttl:
                return hit[1]

    data = _wfs_get(box)
    feats = _parse(data) if data else []
    if days is not None:
        feats = [f for f in feats if _within_days(f["firedate"], days)]

    out_feats = []
    total_area = 0.0
    for f in feats:
        rings = [_simplify_flat(r, SIMPLIFY_TOL) for r in f["rings"]]
        rings = [r for r in rings if len(r) >= 6]
        if not rings:
            continue
        if f["area_ha"]:
            total_area += f["area_ha"]
        out_feats.append({
            "area_ha": f["area_ha"], "place": f["place"], "province": f["province"],
            "country": f["country"], "firedate": f["firedate"], "rings": rings,
        })
    # Largest fires first (nice for labelling / z-order).
    out_feats.sort(key=lambda f: f["area_ha"] or 0.0, reverse=True)

    manifest = {
        "layer": "perimeters",
        "bbox": box,
        "attribution": ATTRIBUTION,
        "attribution_url": "https://effis.jrc.ec.europa.eu/",
        "features": out_feats,
        "count": len(out_feats),
        "total_area_ha": round(total_area, 1),
        "available": data is not None,
    }
    with _lock:
        _cache[ck] = (now, manifest)
    return manifest


if __name__ == "__main__":
    import json, sys

    # Offline parser self-test (the live WFS is often throttled).
    SAMPLE = f"""<?xml version="1.0"?>
    <wfs:FeatureCollection xmlns:wfs="http://www.opengis.net/wfs"
      xmlns:gml="{GML}" xmlns:ms="http://mapserver.gis.umn.edu/mapserver">
      <gml:featureMember><ms:{BA_LAYER}>
        <ms:area_ha>1234.5</ms:area_ha>
        <ms:place>Gironde</ms:place>
        <ms:country>France</ms:country>
        <ms:firedate>2026-07-25 10:00:00</ms:firedate>
        <ms:msGeometry><gml:MultiSurface><gml:surfaceMember><gml:Polygon>
          <gml:exterior><gml:LinearRing>
            <gml:posList>44.7 -0.7 44.8 -0.7 44.8 -0.5 44.7 -0.5 44.7 -0.7</gml:posList>
          </gml:LinearRing></gml:exterior>
        </gml:Polygon></gml:surfaceMember></gml:MultiSurface></ms:msGeometry>
      </ms:{BA_LAYER}></gml:featureMember>
    </wfs:FeatureCollection>"""
    parsed = _parse(SAMPLE.encode())
    print("self-test parsed:", json.dumps(parsed, indent=2))
    assert parsed and parsed[0]["area_ha"] == 1234.5 and parsed[0]["place"] == "Gironde"
    assert parsed[0]["rings"][0][:2] == [-0.7, 44.7]  # lon,lat swap
    print("PARSER OK")

    if len(sys.argv) > 1 and sys.argv[1] == "live":
        m = build_perimeters_manifest([-2.0, 43.0, 2.0, 46.0], days=30)
        print(f"live: available={m['available']} count={m['count']} "
              f"total_area_ha={m['total_area_ha']}")
