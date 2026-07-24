"""Fetch EFFIS/GWIS MODIS active-fire hotspots for the EUROPEAN LANDMASS.

Approach
--------
* The full-Europe bbox is too large for the server (query exceeds its gateway
  timeout -> 500/502), so the area is TILED into smaller boxes. Any tile that
  fails or looks truncated is recursively subdivided, then results are merged
  and de-duplicated by feature id.
* "European landmass" is defined precisely using Natural Earth country
  polygons where CONTINENT == "Europe" (this excludes North Africa, Turkey /
  Middle East, the Caucasus and open ocean). Two uses:
    - tile pruning: a tile is only fetched if it intersects some European
      country's bounding box (skips Sahara / Atlantic / Anatolia tiles);
    - point clipping: every returned hotspot is kept only if it falls inside a
      European country polygon (point-in-polygon).

Service quirks (maps.effis.emergency.copernicus.eu):
  * WMS modis.hs only returns a PNG; use WFS for coordinates.
  * The WFS TIME parameter is ignored -> filter on the acq_at attribute.
  * The proxy/WAF strips POST bodies and rejects multi-line FILTER values, so
    the OGC Filter must be a single-line GET parameter.
  * With SRSNAME=EPSG:4326 the returned gml:pos uses lat/lon axis order.

Outputs (this script's own directory, i.e. the repo's data/ folder):
  fires_europe_<start>_<end>.geojson
  fires_europe_<start>_<end>.csv
"""
import csv
import json
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen
from urllib.error import HTTPError, URLError

ENDPOINT = "https://maps.effis.emergency.copernicus.eu/gwis"
OUT_DIR = Path(__file__).resolve().parent
NE_PATH = OUT_DIR / "ne_countries.geojson"
START = "2026-07-22 00:00:00"
END = "2026-07-23 23:59:59"

# Fetch window for the European landmass (Atlantic islands / Iceland excluded).
EU_MINLAT, EU_MAXLAT = 34.0, 72.0
EU_MINLON, EU_MAXLON = -11.0, 40.0

INIT_STEP_LAT = 9.5
INIT_STEP_LON = 12.75

REQUEST_TIMEOUT = 300
SAFETY_CAP = 8000
MIN_TILE_DEG = 0.75
RETRIES = 1
PAUSE = 2.0

NS = {
    "ms": "http://mapserver.gis.umn.edu/mapserver",
    "gml": "http://www.opengis.net/gml",
}
SAT = {"A": "Aqua", "T": "Terra"}


# --------------------------------------------------------------------------- #
# European geometry (Natural Earth, CONTINENT == "Europe")
# --------------------------------------------------------------------------- #
def load_europe():
    data = json.loads(NE_PATH.read_text(encoding="utf-8"))
    countries = []  # list of (bbox, polygons) ; polygons = list of rings-lists
    for feat in data["features"]:
        if feat["properties"].get("CONTINENT") != "Europe":
            continue
        geom = feat["geometry"]
        if geom is None:
            continue
        if geom["type"] == "Polygon":
            multi = [geom["coordinates"]]
        elif geom["type"] == "MultiPolygon":
            multi = geom["coordinates"]
        else:
            continue
        polys = []
        minlon = minlat = 1e9
        maxlon = maxlat = -1e9
        for poly in multi:  # poly = [exterior, hole, ...]; ring = [[lon,lat],...]
            rings = []
            for ring in poly:
                pts = [(pt[0], pt[1]) for pt in ring]
                rings.append(pts)
                for lon, lat in pts:
                    minlon = min(minlon, lon); maxlon = max(maxlon, lon)
                    minlat = min(minlat, lat); maxlat = max(maxlat, lat)
            polys.append(rings)
        # clamp bbox to the fetch window for effective tile pruning
        bb = (max(minlat, EU_MINLAT - 1), max(minlon, EU_MINLON - 1),
              min(maxlat, EU_MAXLAT + 1), min(maxlon, EU_MAXLON + 1))
        countries.append((bb, polys))
    return countries


def bbox_intersects(a, b):
    # a,b = (minlat, minlon, maxlat, maxlon)
    return not (a[2] < b[0] or a[0] > b[2] or a[3] < b[1] or a[1] > b[3])


def tile_touches_europe(europe, minlat, minlon, maxlat, maxlon):
    tile = (minlat, minlon, maxlat, maxlon)
    for bb, _ in europe:
        if bbox_intersects(tile, bb):
            return True
    return False


def _point_in_ring(lon, lat, ring):
    inside = False
    n = len(ring)
    j = n - 1
    for i in range(n):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if ((yi > lat) != (yj > lat)) and \
                (lon < (xj - xi) * (lat - yi) / ((yj - yi) or 1e-15) + xi):
            inside = not inside
        j = i
    return inside


def point_in_europe(europe, lon, lat):
    for bb, polys in europe:
        if not (bb[0] <= lat <= bb[2] and bb[1] <= lon <= bb[3]):
            continue
        for rings in polys:
            if not rings:
                continue
            if _point_in_ring(lon, lat, rings[0]):
                if not any(_point_in_ring(lon, lat, h) for h in rings[1:]):
                    return True
    return False


# --------------------------------------------------------------------------- #
# WFS fetching
# --------------------------------------------------------------------------- #
def sat_from_class(cls):
    if cls and "_" in cls:
        return SAT.get(cls.rsplit("_", 1)[1], cls)
    return cls


def build_filter(minlat, minlon, maxlat, maxlon):
    return (
        '<Filter xmlns:gml="http://www.opengis.net/gml"><And>'
        '<BBOX><PropertyName>msGeometry</PropertyName>'
        f'<gml:Envelope srsName="EPSG:4326"><gml:lowerCorner>{minlat} {minlon}</gml:lowerCorner>'
        f'<gml:upperCorner>{maxlat} {maxlon}</gml:upperCorner></gml:Envelope></BBOX>'
        '<PropertyIsGreaterThanOrEqualTo><PropertyName>acq_at</PropertyName>'
        f'<Literal>{START}</Literal></PropertyIsGreaterThanOrEqualTo>'
        '<PropertyIsLessThanOrEqualTo><PropertyName>acq_at</PropertyName>'
        f'<Literal>{END}</Literal></PropertyIsLessThanOrEqualTo>'
        '</And></Filter>'
    )


def request_tile(minlat, minlon, maxlat, maxlon):
    params = {
        "SERVICE": "WFS", "VERSION": "1.1.0", "REQUEST": "GetFeature",
        "TYPENAME": "modis.hs", "SRSNAME": "EPSG:4326",
        "MAXFEATURES": str(SAFETY_CAP),
        "FILTER": build_filter(minlat, minlon, maxlat, maxlon),
    }
    url = ENDPOINT + "?" + urlencode(params)
    try:
        with urlopen(url, timeout=REQUEST_TIMEOUT) as resp:
            data = resp.read()
    except (HTTPError, URLError, TimeoutError, OSError):
        return False, None
    if not data or b"FeatureCollection" not in data:
        return False, None
    return True, data


def parse(data):
    root = ET.fromstring(data)
    out = []
    for rec in root.iter("{http://mapserver.gis.umn.edu/mapserver}modis.hs"):
        pos = rec.find(".//gml:Point/gml:pos", NS)
        if pos is None or not pos.text:
            continue
        lat_s, lon_s = pos.text.split()
        cls = rec.findtext("ms:CLASS", default="", namespaces=NS)
        out.append({
            "id": rec.findtext("ms:id", default="", namespaces=NS),
            "lat": float(lat_s),
            "lon": float(lon_s),
            "acq_at": rec.findtext("ms:acq_at", default="", namespaces=NS),
            "satellite": sat_from_class(cls),
        })
    return out


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def process_tile(europe, minlat, minlon, maxlat, maxlon, store, depth=0):
    indent = "  " * depth
    if not tile_touches_europe(europe, minlat, minlon, maxlat, maxlon):
        return
    ok, data = False, None
    for attempt in range(RETRIES + 1):
        ok, data = request_tile(minlat, minlon, maxlat, maxlon)
        if ok:
            break
        if attempt < RETRIES:
            time.sleep(5)
    time.sleep(PAUSE)

    too_small = (maxlat - minlat) <= MIN_TILE_DEG or (maxlon - minlon) <= MIN_TILE_DEG

    if not ok:
        if too_small:
            log(f"{indent}FAILED (giving up) [{minlat:.2f},{minlon:.2f} - {maxlat:.2f},{maxlon:.2f}]")
            return
        log(f"{indent}fail -> subdivide [{minlat:.2f},{minlon:.2f} - {maxlat:.2f},{maxlon:.2f}]")
        subdivide(europe, minlat, minlon, maxlat, maxlon, store, depth)
        return

    feats = parse(data)
    if len(feats) >= SAFETY_CAP and not too_small:
        log(f"{indent}{len(feats)} (CAPPED) -> subdivide [{minlat:.2f},{minlon:.2f} - {maxlat:.2f},{maxlon:.2f}]")
        subdivide(europe, minlat, minlon, maxlat, maxlon, store, depth)
        return

    kept = added = 0
    for f in feats:
        if not point_in_europe(europe, f["lon"], f["lat"]):
            continue
        kept += 1
        if f["id"] not in store:
            store[f["id"]] = f
            added += 1
    log(f"{indent}{len(feats)} feats, {kept} in-Europe (+{added} new, total={len(store)}) "
        f"[{minlat:.2f},{minlon:.2f} - {maxlat:.2f},{maxlon:.2f}]")


def subdivide(europe, minlat, minlon, maxlat, maxlon, store, depth):
    midlat = (minlat + maxlat) / 2
    midlon = (minlon + maxlon) / 2
    for a, b, c, d in (
        (minlat, minlon, midlat, midlon),
        (minlat, midlon, midlat, maxlon),
        (midlat, minlon, maxlat, midlon),
        (midlat, midlon, maxlat, maxlon),
    ):
        process_tile(europe, a, b, c, d, store, depth + 1)


def write_outputs(store):
    features = sorted(store.values(), key=lambda f: (f["acq_at"], f["id"]))
    geojson = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [f["lon"], f["lat"]]},
                "properties": {k: f[k] for k in ("id", "acq_at", "satellite")},
            }
            for f in features
        ],
    }
    (OUT_DIR / "fires_europe_2026-07-22_23.geojson").write_text(
        json.dumps(geojson, indent=2), encoding="utf-8")
    with (OUT_DIR / "fires_europe_2026-07-22_23.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=["id", "lat", "lon", "acq_at", "satellite"])
        w.writeheader()
        w.writerows(features)
    return features


def main():
    europe = load_europe()
    log(f"Loaded {len(europe)} European country geometries")
    store = {}
    lat = EU_MINLAT
    row = 0
    while lat < EU_MAXLAT - 1e-9:
        top = min(lat + INIT_STEP_LAT, EU_MAXLAT)
        lon = EU_MINLON
        col = 0
        while lon < EU_MAXLON - 1e-9:
            right = min(lon + INIT_STEP_LON, EU_MAXLON)
            if tile_touches_europe(europe, lat, lon, top, right):
                log(f"=== tile r{row}c{col} [{lat:.2f},{lon:.2f} - {top:.2f},{right:.2f}] ===")
                process_tile(europe, lat, lon, top, right, store)
                write_outputs(store)  # incremental save
            lon = right
            col += 1
        lat = top
        row += 1

    features = write_outputs(store)
    from collections import Counter
    log(f"DONE. {len(features)} unique hotspots on the European landmass, 2026-07-22..23")
    log(f"  by date: {dict(Counter(f['acq_at'][:10] for f in features))}")
    log(f"  by sat:  {dict(Counter(f['satellite'] for f in features))}")


if __name__ == "__main__":
    main()
