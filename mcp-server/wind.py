"""Wind field (Open-Meteo GFS) sampled on a grid for the animated map layer.

Open-Meteo's forecast API is free, keyless, global (GFS 0.25°) and returns both
recent-past and forecast hourly wind. We query a regular lon/lat grid covering a
bbox in a single multi-location request, then emit a compact manifest of hourly
frames (u/v components, m/s) for a window around "now" (default −3 h … +6 h) that
the widget animates as flowing, speed-coloured particles.

Wind data by Open-Meteo.com (https://open-meteo.com/) — CC-BY 4.0, attribution
is surfaced to the widget in the manifest.
"""
from __future__ import annotations

import math
import os
import threading
import time
from datetime import datetime, timedelta, timezone

import httpx

OPEN_METEO = "https://api.open-meteo.com/v1/forecast"
ATTRIBUTION = "Wind data by Open-Meteo.com"

WORLD_BBOX = [-180.0, -60.0, 180.0, 84.0]
GRID_MAX = int(os.environ.get("WIND_GRID_MAX", "22"))     # max points on the long axis
POINTS_CAP = int(os.environ.get("WIND_POINTS_CAP", "300"))  # total grid points cap
PAST_HOURS = int(os.environ.get("WIND_PAST_HOURS", "3"))
FUTURE_HOURS = int(os.environ.get("WIND_FUTURE_HOURS", "6"))

_cache: dict = {}
_CACHE_TTL = 900.0  # 15 min (winds update hourly)
_lock = threading.Lock()


# --------------------------------------------------------------------------- #
def _grid_dims(bbox: list[float]) -> tuple[int, int]:
    minlon, minlat, maxlon, maxlat = bbox
    w = max(maxlon - minlon, 1e-6)
    h = max(maxlat - minlat, 1e-6)
    if w >= h:
        nx = GRID_MAX
        ny = max(6, min(GRID_MAX, round(nx * h / w)))
    else:
        ny = GRID_MAX
        nx = max(6, min(GRID_MAX, round(ny * w / h)))
    while nx * ny > POINTS_CAP:
        if nx >= ny:
            nx -= 1
        else:
            ny -= 1
    return int(nx), int(ny)


def _grid_coords(bbox: list[float], nx: int, ny: int):
    minlon, minlat, maxlon, maxlat = bbox
    dlon = (maxlon - minlon) / (nx - 1) if nx > 1 else 0.0
    dlat = (maxlat - minlat) / (ny - 1) if ny > 1 else 0.0
    lons, lats = [], []
    for j in range(ny):          # row 0 == minlat (south) -> north
        for i in range(nx):
            lons.append(round(minlon + i * dlon, 4))
            lats.append(round(minlat + j * dlat, 4))
    return lons, lats, dlon, dlat


def _select_time_indices(times: list[str]) -> list[int]:
    """Indices of the hourly steps within [now-PAST, now+FUTURE]."""
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    start = now - timedelta(hours=PAST_HOURS)
    end = now + timedelta(hours=FUTURE_HOURS)
    idx = []
    for k, t in enumerate(times):
        try:
            dt = datetime.fromisoformat(t).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if start <= dt <= end:
            idx.append(k)
    return idx


def build_wind_field(bbox: list[float] | None = None) -> dict:
    """Fetch and shape the wind field for ``bbox`` (defaults to the world view).

    Returns ``{layer, bbox, nx, ny, lon0, lat0, dlon, dlat, unit, times,
    frames:[{time, u[], v[]}], attribution, count}`` where ``u``/``v`` are
    row-major (index ``j*nx + i``, ``j`` from south to north), in m/s.
    """
    box = [float(v) for v in (bbox or WORLD_BBOX)]
    minlon, minlat, maxlon, maxlat = box
    nx, ny = _grid_dims(box)

    hour_key = datetime.now(timezone.utc).strftime("%Y%m%d%H")
    ck = (round(minlon, 2), round(minlat, 2), round(maxlon, 2), round(maxlat, 2),
          nx, ny, hour_key)
    now_ts = time.time()
    with _lock:
        hit = _cache.get(ck)
        if hit and now_ts - hit[0] < _CACHE_TTL:
            return hit[1]

    lons, lats, dlon, dlat = _grid_coords(box, nx, ny)
    params = {
        "latitude": ",".join(str(v) for v in lats),
        "longitude": ",".join(str(v) for v in lons),
        "hourly": "wind_speed_10m,wind_direction_10m",
        "wind_speed_unit": "ms",
        "past_days": 1,
        "forecast_days": 1,
        "timezone": "UTC",
    }
    resp = httpx.get(OPEN_METEO, params=params, timeout=30.0)
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, dict):  # single-point responses aren't wrapped in a list
        data = [data]

    times_all = data[0]["hourly"]["time"]
    sel = _select_time_indices(times_all)
    if not sel:
        sel = list(range(min(len(times_all), PAST_HOURS + FUTURE_HOURS + 1)))
    times = [times_all[k] for k in sel]

    npts = nx * ny
    # Pre-extract per-point speed/direction series (guard against short arrays).
    speeds = [data[p]["hourly"]["wind_speed_10m"] for p in range(npts)]
    dirs = [data[p]["hourly"]["wind_direction_10m"] for p in range(npts)]

    frames = []
    for k in sel:
        u_arr, v_arr = [], []
        for p in range(npts):
            s = speeds[p][k] if k < len(speeds[p]) else None
            d = dirs[p][k] if k < len(dirs[p]) else None
            if s is None or d is None:
                u_arr.append(0.0)
                v_arr.append(0.0)
                continue
            theta = math.radians(d)  # meteorological: direction wind blows FROM
            u_arr.append(round(-s * math.sin(theta), 1))   # eastward
            v_arr.append(round(-s * math.cos(theta), 1))   # northward
        frames.append({"time": times_all[k], "u": u_arr, "v": v_arr})

    manifest = {
        "layer": "wind",
        "bbox": box,
        "nx": nx,
        "ny": ny,
        "lon0": round(minlon, 4),
        "lat0": round(minlat, 4),
        "dlon": round(dlon, 4),
        "dlat": round(dlat, 4),
        "unit": "m/s",
        "times": times,
        "frames": frames,
        "attribution": ATTRIBUTION,
        "attribution_url": "https://open-meteo.com/",
        "count": len(frames),
    }
    with _lock:
        _cache[ck] = (now_ts, manifest)
    return manifest


if __name__ == "__main__":
    import json
    m = build_wind_field([-10, 40, 20, 55])
    print(f"grid {m['nx']}x{m['ny']} frames={m['count']} times={m['times'][0]}..{m['times'][-1]}")
    f = m["frames"][len(m["frames"]) // 2]
    print("sample u[0..4]:", f["u"][:5])
    print("payload bytes:", len(json.dumps(m)))
