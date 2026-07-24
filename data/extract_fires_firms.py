"""Fetch active-fire hotspots for the European landmass from NASA FIRMS.

Why FIRMS instead of the EFFIS/GWIS WFS
---------------------------------------
The EFFIS/GWIS WFS has to be *tiled* (its gateway times out on a full-Europe
bbox) and it rate-limits (HTTP 503) an aggressive crawl, which made hourly
refreshes unreliable. NASA FIRMS' Area API returns the **whole Europe bounding
box in a single CSV request** -- no tiling, no recursive subdivision, no
throttling explosion -- from the *same* underlying MODIS Terra/Aqua detections
(and optionally the higher-resolution VIIRS sensors).

Requirements
------------
A free FIRMS MAP_KEY (register with your email, takes a minute):
    https://firms.modaps.eosdis.nasa.gov/api/map_key/
Provide it via the ``FIRMS_MAP_KEY`` environment variable.

Output
------
Identical schema to ``extract_fires_europe.py`` (properties: id, acq_at,
satellite) written atomically as ``fires_europe_<YYYY-MM-DD_HHMM>.geojson`` /
``.csv`` in ``data/``, so the MCP server, its hot-reload, and ``refresh.ps1``
all keep working unchanged.

Configuration (env, all optional except FIRMS_MAP_KEY)
------------------------------------------------------
    FIRMS_MAP_KEY                        (required) free API key
    FIRMS_SOURCE  (default MODIS_NRT)    MODIS_NRT | VIIRS_SNPP_NRT |
                                         VIIRS_NOAA20_NRT | VIIRS_NOAA21_NRT ...
    FIRE_WINDOW_HOURS (default 72)       rolling window; drives the day range
    FIRE_MINLON/FIRE_MINLAT/FIRE_MAXLON/FIRE_MAXLAT  Europe bbox
    FIRE_OUT_STEM                        override output filename stem
    FIRE_REQUEST_TIMEOUT (default 120)
"""
import csv
import io
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.request import urlopen
from urllib.error import HTTPError, URLError

# Reuse the European-landmass geometry + point-in-polygon clip and the data dir.
from extract_fires_europe import load_europe, point_in_europe, OUT_DIR

FIRMS_BASE = "https://firms.modaps.eosdis.nasa.gov/api/area/csv"
SOURCE = os.environ.get("FIRMS_SOURCE", "MODIS_NRT")

# Default scope is worldwide; override the bbox via env for a sub-region.
WEST = float(os.environ.get("FIRE_MINLON", "-180.0"))
SOUTH = float(os.environ.get("FIRE_MINLAT", "-60.0"))
EAST = float(os.environ.get("FIRE_MAXLON", "180.0"))
NORTH = float(os.environ.get("FIRE_MAXLAT", "85.0"))
REQUEST_TIMEOUT = int(os.environ.get("FIRE_REQUEST_TIMEOUT", "180"))
# Clip detections to the European landmass (legacy Europe-only mode). Off by
# default now that the agent covers the whole world.
CLIP_EUROPE = os.environ.get("FIRE_CLIP_EUROPE", "0") == "1"

# FIRMS satellite codes -> the Terra/Aqua labels the widget legend expects.
SAT_NORM = {
    "T": "Terra", "Terra": "Terra",
    "A": "Aqua", "Aqua": "Aqua",
    "N": "S-NPP", "1": "NOAA-20", "2": "NOAA-21",
}


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def window():
    """Rolling window ending now; returns (start_dt, end_dt, day_range)."""
    hours = float(os.environ.get("FIRE_WINDOW_HOURS", "72"))
    end = datetime.now(timezone.utc)
    start = end - timedelta(hours=hours)
    day_range = max(1, min(10, (end.date() - start.date()).days + 1))
    return start, end, day_range


def fetch_csv(map_key, day_range, start_date):
    area = f"{WEST},{SOUTH},{EAST},{NORTH}"
    url = f"{FIRMS_BASE}/{map_key}/{SOURCE}/{area}/{day_range}/{start_date:%Y-%m-%d}"
    with urlopen(url, timeout=REQUEST_TIMEOUT) as resp:
        return resp.read().decode("utf-8", "replace")


def rows_to_store(text, start_dt, end_dt, europe=None):
    """Parse the FIRMS CSV, clip to the exact window (+ optional Europe), dedup."""
    first = text.lstrip()[:200].lower()
    if "latitude" not in first:
        # FIRMS returns a plain-text error (e.g. invalid/again-later) not CSV.
        raise RuntimeError(f"FIRMS did not return CSV: {text.strip()[:200]}")

    store = {}
    for r in csv.DictReader(io.StringIO(text)):
        try:
            lat = float(r["latitude"])
            lon = float(r["longitude"])
        except (KeyError, ValueError):
            continue
        acq_date = (r.get("acq_date") or "").strip()
        acq_time = (r.get("acq_time") or "").strip().zfill(4)
        acq_at = f"{acq_date} {acq_time[:2]}:{acq_time[2:]}:00" if acq_date else ""
        try:
            dt = datetime.strptime(acq_at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            if dt < start_dt or dt > end_dt:
                continue
        except ValueError:
            pass  # keep rows with an unparseable time rather than drop silently
        if europe is not None and not point_in_europe(europe, lon, lat):
            continue
        raw_sat = (r.get("satellite") or "").strip()
        sat = SAT_NORM.get(raw_sat, raw_sat or "Other")
        fid = f"{sat}_{acq_date}_{acq_time}_{lat:.5f}_{lon:.5f}"
        store[fid] = {"id": fid, "lat": lat, "lon": lon,
                      "acq_at": acq_at, "satellite": sat}
    return store


def write_outputs(store, out_stem):
    """Atomic GeoJSON + CSV write (hidden .partial_* then rename), matching
    extract_fires_europe.py so the server never reads a half-written file."""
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
    part_geo = OUT_DIR / (".partial_" + out_stem + ".geojson")
    part_csv = OUT_DIR / (".partial_" + out_stem + ".csv")
    part_geo.write_text(json.dumps(geojson, indent=2), encoding="utf-8")
    with part_csv.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=["id", "lat", "lon", "acq_at", "satellite"])
        w.writeheader()
        w.writerows(features)
    part_geo.replace(OUT_DIR / (out_stem + ".geojson"))
    part_csv.replace(OUT_DIR / (out_stem + ".csv"))
    return features


def main():
    map_key = os.environ.get("FIRMS_MAP_KEY")
    if not map_key:
        log("ERROR: FIRMS_MAP_KEY is not set. Get a free key at "
            "https://firms.modaps.eosdis.nasa.gov/api/map_key/ and set it, e.g. "
            "$env:FIRMS_MAP_KEY='...'.")
        sys.exit(2)

    start_dt, end_dt, day_range = window()
    out_stem = os.environ.get("FIRE_OUT_STEM") or f"fires_europe_{end_dt:%Y-%m-%d_%H%M}"
    europe = load_europe() if CLIP_EUROPE else None
    if europe is not None:
        log(f"Loaded {len(europe)} European country geometries (Europe clip ON)")
    log(f"FIRMS {SOURCE} area [{WEST},{SOUTH},{EAST},{NORTH}] "
        f"day_range={day_range} start={start_dt:%Y-%m-%d} -> {out_stem}.geojson")

    try:
        text = fetch_csv(map_key, day_range, start_dt)
    except HTTPError as ex:
        body = ""
        try:
            body = ex.read().decode("utf-8", "replace")[:200]
        except Exception:
            pass
        log(f"FIRMS HTTP {ex.code}: {body}")
        sys.exit(1)
    except (URLError, TimeoutError, OSError) as ex:
        log(f"FIRMS request failed: {ex}")
        sys.exit(1)

    store = rows_to_store(text, start_dt, end_dt, europe)
    features = write_outputs(store, out_stem)

    from collections import Counter
    log(f"DONE. {len(features)} unique hotspots "
        f"({start_dt:%Y-%m-%d}..{end_dt:%Y-%m-%d})")
    log(f"  by date: {dict(Counter(f['acq_at'][:10] for f in features if f['acq_at']))}")
    log(f"  by sat:  {dict(Counter(f['satellite'] for f in features))}")


if __name__ == "__main__":
    main()
