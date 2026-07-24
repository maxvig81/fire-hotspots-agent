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

Reliability (added after the WFS gateway 503-throttled a long crawl):
  * On 503/429 the crawler backs off exponentially and never subdivides a
    throttled tile (subdividing failures is what amplified the load); after
    MAX_THROTTLE_EVENTS it aborts and saves what it has.
  * A wall-clock budget (FIRE_MAX_MINUTES) bounds every run.
  * The default north edge is 62N (fires here peak ~53N; higher latitudes are
    empty Arctic that only triggered throttling).

Configuration (env vars, all optional):
  FIRE_WINDOW_HOURS (default 72) or FIRE_START/FIRE_END ("YYYY-MM-DD HH:MM:SS")
  FIRE_MINLAT/FIRE_MAXLAT/FIRE_MINLON/FIRE_MAXLON, FIRE_OUT_STEM
  FIRE_MAX_MINUTES (25), FIRE_MAX_THROTTLE (6), FIRE_REQUEST_TIMEOUT (120),
  FIRE_RETRIES (2), FIRE_PAUSE (2.0)

Outputs (this script's own directory, i.e. the repo's data/ folder):
  fires_europe_<YYYY-MM-DD_HHMM>.geojson   (timestamped; server serves the newest)
  fires_europe_<YYYY-MM-DD_HHMM>.csv
"""
import csv
import json
import os
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen
from urllib.error import HTTPError, URLError

ENDPOINT = "https://maps.effis.emergency.copernicus.eu/gwis"
OUT_DIR = Path(__file__).resolve().parent
NE_PATH = OUT_DIR / "ne_countries.geojson"
# Acquisition-time window and output filename stem. These module-level values
# are the defaults used on import; main() overrides them from the environment
# (FIRE_START/FIRE_END or a rolling FIRE_WINDOW_HOURS window) so the hourly
# refresh job always fetches fresh data into a new timestamped file.
START = "2026-07-22 00:00:00"
END = "2026-07-23 23:59:59"
OUT_STEM = "fires_europe_2026-07-22_23"


def resolve_window():
    """Return (start_dt, end_dt) UTC for the fetch, from env or a rolling window.

    * FIRE_START + FIRE_END ("YYYY-MM-DD HH:MM:SS", UTC) pin an explicit window.
    * Otherwise the window is the last FIRE_WINDOW_HOURS hours (default 72),
      ending now, so each hourly run picks up the freshest detections.
    """
    start_env = os.environ.get("FIRE_START")
    end_env = os.environ.get("FIRE_END")
    if start_env and end_env:
        start_dt = datetime.strptime(start_env, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        end_dt = datetime.strptime(end_env, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    else:
        hours = float(os.environ.get("FIRE_WINDOW_HOURS", "72"))
        end_dt = datetime.now(timezone.utc)
        start_dt = end_dt - timedelta(hours=hours)
    return start_dt, end_dt

# Fetch window for the European landmass (Atlantic islands / Iceland excluded).
EU_MINLAT = float(os.environ.get("FIRE_MINLAT", "34.0"))
# Fires in this product peak around 53N; everything above ~62N is empty Arctic
# that only wastes requests and triggers gateway throttling. Override with env.
EU_MAXLAT = float(os.environ.get("FIRE_MAXLAT", "62.0"))
EU_MINLON = float(os.environ.get("FIRE_MINLON", "-11.0"))
EU_MAXLON = float(os.environ.get("FIRE_MAXLON", "40.0"))

INIT_STEP_LAT = 9.5
INIT_STEP_LON = 12.75

REQUEST_TIMEOUT = int(os.environ.get("FIRE_REQUEST_TIMEOUT", "120"))
SAFETY_CAP = 8000
MIN_TILE_DEG = 0.75            # density-driven (CAPPED) subdivision floor
MIN_FAIL_TILE_DEG = float(os.environ.get("FIRE_MIN_FAIL_TILE_DEG", "3.0"))  # error subdivision floor
RETRIES = int(os.environ.get("FIRE_RETRIES", "2"))
PAUSE = float(os.environ.get("FIRE_PAUSE", "2.0"))

# Reliability guards. The WFS gateway was observed to 503-throttle a long
# full-Europe crawl, and the old failure path recursively subdivided empty
# Arctic tiles, amplifying the load into a runaway. These bound the damage:
#   * MAX_MINUTES     — hard wall-clock budget; the crawl saves and exits.
#   * THROTTLE_BACKOFF— exponential backoff on 503/429 (never subdivide those).
#   * MAX_THROTTLE_EVENTS — abort (save partial) once throttling is persistent.
MAX_MINUTES = float(os.environ.get("FIRE_MAX_MINUTES", "25"))
THROTTLE_BACKOFF = (15.0, 30.0, 60.0)
MAX_THROTTLE_EVENTS = int(os.environ.get("FIRE_MAX_THROTTLE", "6"))

# Runtime state for the guards (reset in main()).
_start_monotonic = 0.0
_throttle_events = 0
_abort = False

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
    """Fetch one tile. Returns (status, data) where status is one of:

    * "ok"        — a FeatureCollection was returned;
    * "toobig"    — 500/502/504: query likely too large -> caller subdivides;
    * "throttled" — 503/429: gateway rate-limiting -> caller backs off;
    * "error"     — network/other error or non-XML body -> caller skips.
    """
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
    except HTTPError as ex:
        if ex.code in (503, 429):
            return "throttled", None
        if ex.code in (500, 502, 504):
            return "toobig", None
        return "error", None
    except (URLError, TimeoutError, OSError):
        return "error", None
    if not data or b"FeatureCollection" not in data:
        return "error", None
    return "ok", data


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


def _elapsed_min():
    return (time.monotonic() - _start_monotonic) / 60.0


def fetch_with_guards(minlat, minlon, maxlat, maxlon, depth):
    """Request a tile, honoring the wall-clock budget and 503 backoff.

    Returns (status, data); status adds "abort" (budget exhausted or the
    gateway is persistently throttling) to those of request_tile().
    """
    global _throttle_events, _abort
    indent = "  " * depth
    for attempt in range(RETRIES + 1):
        if _abort or _elapsed_min() > MAX_MINUTES:
            _abort = True
            return "abort", None
        status, data = request_tile(minlat, minlon, maxlat, maxlon)
        if status in ("ok", "toobig"):
            return status, data
        if status == "throttled":
            _throttle_events += 1
            if _throttle_events >= MAX_THROTTLE_EVENTS:
                log(f"{indent}ABORT: gateway throttling (503) x{_throttle_events}; saving partial")
                _abort = True
                return "abort", None
            wait = THROTTLE_BACKOFF[min(attempt, len(THROTTLE_BACKOFF) - 1)]
            log(f"{indent}throttled (503) -> backoff {wait:.0f}s")
            time.sleep(wait)
            continue
        # generic error: brief pause then retry
        if attempt < RETRIES:
            time.sleep(5)
    return "error", None


def process_tile(europe, minlat, minlon, maxlat, maxlon, store, depth=0):
    indent = "  " * depth
    if _abort or _elapsed_min() > MAX_MINUTES:
        return
    if not tile_touches_europe(europe, minlat, minlon, maxlat, maxlon):
        return

    status, data = fetch_with_guards(minlat, minlon, maxlat, maxlon, depth)
    time.sleep(PAUSE)
    box = f"[{minlat:.2f},{minlon:.2f} - {maxlat:.2f},{maxlon:.2f}]"

    if status == "abort":
        return

    if status == "toobig":
        # A genuinely oversized query (500/502/504): split, but stop well above
        # the density floor so a persistently-failing region can't explode.
        too_small_fail = (maxlat - minlat) <= MIN_FAIL_TILE_DEG or (maxlon - minlon) <= MIN_FAIL_TILE_DEG
        if too_small_fail:
            log(f"{indent}FAILED (giving up) {box}")
            return
        log(f"{indent}toobig -> subdivide {box}")
        subdivide(europe, minlat, minlon, maxlat, maxlon, store, depth)
        return

    if status == "error":
        # Transient/other error: do NOT subdivide (subdividing errors is what
        # amplified load into the 503 throttle); just skip this tile.
        log(f"{indent}error (skipped) {box}")
        return

    feats = parse(data)
    too_small = (maxlat - minlat) <= MIN_TILE_DEG or (maxlon - minlon) <= MIN_TILE_DEG
    if len(feats) >= SAFETY_CAP and not too_small:
        log(f"{indent}{len(feats)} (CAPPED) -> subdivide {box}")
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
    log(f"{indent}{len(feats)} feats, {kept} in-Europe (+{added} new, total={len(store)}) {box}")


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


def write_outputs(store, final=False):
    """Serialize the store to GeoJSON + CSV.

    Incremental saves during the crawl go to hidden ``.partial_*`` files (which
    the server's ``fires_europe_*.geojson`` glob ignores); only the final call
    atomically renames them into place, so the MCP server never reads a
    half-written snapshot.
    """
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
    part_geo = OUT_DIR / (".partial_" + OUT_STEM + ".geojson")
    part_csv = OUT_DIR / (".partial_" + OUT_STEM + ".csv")
    part_geo.write_text(json.dumps(geojson, indent=2), encoding="utf-8")
    with part_csv.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=["id", "lat", "lon", "acq_at", "satellite"])
        w.writeheader()
        w.writerows(features)
    if final:
        part_geo.replace(OUT_DIR / (OUT_STEM + ".geojson"))
        part_csv.replace(OUT_DIR / (OUT_STEM + ".csv"))
    return features


def main():
    global START, END, OUT_STEM, _start_monotonic, _throttle_events, _abort
    start_dt, end_dt = resolve_window()
    START = start_dt.strftime("%Y-%m-%d %H:%M:%S")
    END = end_dt.strftime("%Y-%m-%d %H:%M:%S")
    OUT_STEM = os.environ.get("FIRE_OUT_STEM") or f"fires_europe_{end_dt:%Y-%m-%d_%H%M}"
    _start_monotonic = time.monotonic()
    _throttle_events = 0
    _abort = False
    europe = load_europe()
    log(f"Loaded {len(europe)} European country geometries")
    log(f"Window {START} .. {END} UTC -> {OUT_STEM}.geojson")
    log(f"Fetch bbox lat[{EU_MINLAT},{EU_MAXLAT}] lon[{EU_MINLON},{EU_MAXLON}], budget {MAX_MINUTES:.0f} min")
    store = {}
    lat = EU_MINLAT
    row = 0
    while lat < EU_MAXLAT - 1e-9 and not _abort:
        top = min(lat + INIT_STEP_LAT, EU_MAXLAT)
        lon = EU_MINLON
        col = 0
        while lon < EU_MAXLON - 1e-9 and not _abort:
            right = min(lon + INIT_STEP_LON, EU_MAXLON)
            if tile_touches_europe(europe, lat, lon, top, right):
                log(f"=== tile r{row}c{col} [{lat:.2f},{lon:.2f} - {top:.2f},{right:.2f}] ===")
                process_tile(europe, lat, lon, top, right, store)
                write_outputs(store)  # incremental save
            lon = right
            col += 1
        lat = top
        row += 1

    from collections import Counter
    # Don't clobber a good previous snapshot if we bailed out with almost nothing.
    if _abort and len(store) < 10:
        write_outputs(store, final=False)
        log(f"ABORTED early with only {len(store)} hotspots; kept previous snapshot")
        return
    features = write_outputs(store, final=True)
    status = "PARTIAL (aborted)" if _abort else "DONE"
    log(f"{status}. {len(features)} unique hotspots on the European landmass ({START[:10]}..{END[:10]})")
    log(f"  by date: {dict(Counter(f['acq_at'][:10] for f in features))}")
    log(f"  by sat:  {dict(Counter(f['satellite'] for f in features))}")


if __name__ == "__main__":
    main()
