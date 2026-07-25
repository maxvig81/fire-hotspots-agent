"""Weather radar overlay (RainViewer) reprojected to the widget's equirectangular map.

The Copilot map widget renders a bespoke SVG in an *equirectangular* (plate-carrée)
projection, whereas RainViewer serves standard Web-Mercator XYZ tiles. This module:

1. reads RainViewer's public ``weather-maps.json`` (no API key required),
2. downloads the Mercator radar tiles covering a requested lon/lat bbox,
3. reprojects the stitched mosaic to a plate-carrée PNG matching the widget's
   projection, and
4. returns an animated manifest (past ~2 h + short nowcast) whose frames are
   inlined as ``data:`` URIs so the sandboxed widget needs no network access.

Data © RainViewer (https://www.rainviewer.com/) — attribution is mandatory and
surfaced to the widget in the manifest.
"""
from __future__ import annotations

import base64
import hashlib
import io
import math
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import httpx
import numpy as np
from PIL import Image

RAINVIEWER_MAPS = "https://api.rainviewer.com/public/weather-maps.json"
TILE_SIZE = 256
# RainViewer tile styling: color scheme (0-8), smoothing, snow. Scheme 4 reads
# well over the dark base map; overridable via env.
COLOR_SCHEME = int(os.environ.get("RADAR_COLOR", "4"))
SMOOTH = int(os.environ.get("RADAR_SMOOTH", "1"))
SNOW = int(os.environ.get("RADAR_SNOW", "1"))
FRAME_CAP = int(os.environ.get("RADAR_FRAMES", "10"))  # max past frames to keep
OUT_MAX_W = int(os.environ.get("RADAR_OUT_W", "640"))   # reprojected frame width
ATTRIBUTION = "Weather radar © RainViewer"

# Whole-world default view (matches assets/basemap_outline.json bbox).
WORLD_BBOX = [-180.0, -60.0, 180.0, 84.0]
_MERC_LIMIT = 85.05112878

CACHE_DIR = Path(os.environ.get("RADAR_CACHE_DIR",
                                Path(__file__).resolve().parent / ".cache" / "radar"))
CACHE_DIR.mkdir(parents=True, exist_ok=True)

_maps_cache: dict = {"t": 0.0, "data": None}
_MAPS_TTL = 120.0
_lock = threading.Lock()


# --------------------------------------------------------------------------- #
# RainViewer manifest
# --------------------------------------------------------------------------- #
def _get_maps() -> dict:
    now = time.time()
    with _lock:
        if _maps_cache["data"] and now - _maps_cache["t"] < _MAPS_TTL:
            return _maps_cache["data"]
    resp = httpx.get(RAINVIEWER_MAPS, timeout=10.0)
    resp.raise_for_status()
    data = resp.json()
    with _lock:
        _maps_cache.update(t=now, data=data)
    return data


def list_radar_frames() -> tuple[str, list[dict]]:
    """Return ``(host, frames)`` with the last ``FRAME_CAP`` past frames + nowcast,
    each ``{"time", "path", "kind"}`` ordered oldest -> newest."""
    data = _get_maps()
    host = data["host"]
    radar = data.get("radar") or {}
    past = [{"time": f["time"], "path": f["path"], "kind": "past"}
            for f in (radar.get("past") or [])]
    nowcast = [{"time": f["time"], "path": f["path"], "kind": "nowcast"}
               for f in (radar.get("nowcast") or [])]
    past.sort(key=lambda x: x["time"])
    nowcast.sort(key=lambda x: x["time"])
    return host, past[-FRAME_CAP:] + nowcast


# --------------------------------------------------------------------------- #
# Web-Mercator helpers
# --------------------------------------------------------------------------- #
def _norm_x(lon: float) -> float:
    return (lon + 180.0) / 360.0


def _norm_y(lat: float) -> float:
    lat = max(min(lat, _MERC_LIMIT), -_MERC_LIMIT)
    s = math.sin(math.radians(lat))
    return 0.5 - math.log((1.0 + s) / (1.0 - s)) / (4.0 * math.pi)


def _pick_zoom(minlon: float, maxlon: float) -> int:
    span = max(maxlon - minlon, 1e-6)
    # world pixel width at zoom z is TILE_SIZE * 2**z; size a mosaic so the bbox
    # spans roughly OUT_MAX_W px, then clamp to a sane tile-count range.
    z = round(math.log2(OUT_MAX_W / (TILE_SIZE * (span / 360.0))))
    return max(1, min(6, int(z)))


# --------------------------------------------------------------------------- #
# Tile mosaic + reprojection
# --------------------------------------------------------------------------- #
def _fetch_tile(client: httpx.Client, url: str) -> Image.Image | None:
    try:
        r = client.get(url)
        if r.status_code == 200 and r.content:
            return Image.open(io.BytesIO(r.content)).convert("RGBA")
    except Exception:
        pass
    return None


def _build_mosaic(host: str, path: str, z: int, bbox: list[float]):
    minlon, minlat, maxlon, maxlat = bbox
    n_tiles = 2 ** z
    N = TILE_SIZE * n_tiles
    gx0, gx1 = _norm_x(minlon) * N, _norm_x(maxlon) * N
    gy0, gy1 = _norm_y(maxlat) * N, _norm_y(minlat) * N  # top, bottom
    tx0, tx1 = int(gx0 // TILE_SIZE), int((gx1 - 1) // TILE_SIZE)
    ty0, ty1 = int(gy0 // TILE_SIZE), int((gy1 - 1) // TILE_SIZE)

    cols = list(range(tx0, tx1 + 1))
    rows = list(range(ty0, ty1 + 1))
    mosaic = Image.new("RGBA", (len(cols) * TILE_SIZE, len(rows) * TILE_SIZE), (0, 0, 0, 0))

    jobs = []
    for ci, tx in enumerate(cols):
        txw = tx % n_tiles  # wrap longitude
        for ri, ty in enumerate(rows):
            if ty < 0 or ty >= n_tiles:
                continue
            url = f"{host}{path}/{TILE_SIZE}/{z}/{txw}/{ty}/{COLOR_SCHEME}/{SMOOTH}_{SNOW}.png"
            jobs.append((ci, ri, url))

    with httpx.Client(timeout=15.0) as client:
        with ThreadPoolExecutor(max_workers=min(8, max(1, len(jobs)))) as pool:
            imgs = list(pool.map(lambda j: (j[0], j[1], _fetch_tile(client, j[2])), jobs))
    for ci, ri, tile in imgs:
        if tile is not None:
            mosaic.paste(tile, (ci * TILE_SIZE, ri * TILE_SIZE))

    return mosaic, (tx0 * TILE_SIZE, ty0 * TILE_SIZE), N


def _reproject(mosaic: Image.Image, origin_px, N: int, bbox: list[float],
               out_w: int, out_h: int) -> Image.Image:
    minlon, minlat, maxlon, maxlat = bbox
    arr = np.asarray(mosaic)  # (H, W, 4)
    ox, oy = origin_px
    h, w = arr.shape[0], arr.shape[1]

    # Columns: longitude is linear in both projections -> linear x sampling.
    lons = minlon + (np.arange(out_w) + 0.5) / out_w * (maxlon - minlon)
    gx = _norm_x_vec(lons) * N - ox
    xi = np.clip(gx.astype(np.int32), 0, w - 1)

    # Rows: latitude is linear in the target (plate-carrée) -> Mercator remap.
    lats = maxlat - (np.arange(out_h) + 0.5) / out_h * (maxlat - minlat)
    gy = _norm_y_vec(lats) * N - oy
    yi = np.clip(gy.astype(np.int32), 0, h - 1)

    out = arr[yi[:, None], xi[None, :]]
    return Image.fromarray(out, "RGBA")


def _norm_x_vec(lon: np.ndarray) -> np.ndarray:
    return (lon + 180.0) / 360.0


def _norm_y_vec(lat: np.ndarray) -> np.ndarray:
    lat = np.clip(lat, -_MERC_LIMIT, _MERC_LIMIT)
    s = np.sin(np.radians(lat))
    return 0.5 - np.log((1.0 + s) / (1.0 - s)) / (4.0 * np.pi)


# --------------------------------------------------------------------------- #
# Frame rendering (with a small on-disk cache; RainViewer paths are immutable)
# --------------------------------------------------------------------------- #
def _cache_key(path: str, z: int, bbox: list[float], out_w: int, out_h: int) -> Path:
    tag = f"{path}|{z}|{bbox}|{out_w}x{out_h}|{COLOR_SCHEME}_{SMOOTH}_{SNOW}"
    return CACHE_DIR / (hashlib.sha1(tag.encode()).hexdigest() + ".png")


def _frame_png(host: str, path: str, z: int, bbox: list[float],
               out_w: int, out_h: int) -> bytes:
    cache = _cache_key(path, z, bbox, out_w, out_h)
    if cache.exists():
        return cache.read_bytes()
    mosaic, origin, N = _build_mosaic(host, path, z, bbox)
    img = _reproject(mosaic, origin, N, bbox, out_w, out_h)
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    data = buf.getvalue()
    try:
        cache.write_bytes(data)
    except OSError:
        pass
    return data


def _out_size(bbox: list[float]) -> tuple[int, int]:
    minlon, minlat, maxlon, maxlat = bbox
    out_w = OUT_MAX_W
    ratio = (maxlat - minlat) / max(maxlon - minlon, 1e-6)
    out_h = max(64, min(OUT_MAX_W, int(round(out_w * ratio))))
    return out_w, out_h


def build_radar_manifest(bbox: list[float] | None = None) -> dict:
    """Build an animated radar manifest for ``bbox`` (defaults to the world view).

    Returns ``{layer, bbox, attribution, frames:[{time, iso, kind, image}], count}``
    where each ``image`` is a self-contained ``data:image/png;base64,...`` URI.
    """
    box = [float(v) for v in (bbox or WORLD_BBOX)]
    minlon, minlat, maxlon, maxlat = box
    z = _pick_zoom(minlon, maxlon)
    out_w, out_h = _out_size(box)
    host, frames = list_radar_frames()

    def render(f: dict) -> dict:
        png = _frame_png(host, f["path"], z, box, out_w, out_h)
        uri = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
        return {
            "time": f["time"],
            "iso": datetime.fromtimestamp(f["time"], tz=timezone.utc).isoformat(),
            "kind": f["kind"],
            "image": uri,
        }

    with ThreadPoolExecutor(max_workers=min(6, max(1, len(frames)))) as pool:
        items = list(pool.map(render, frames))

    return {
        "layer": "radar",
        "bbox": box,
        "attribution": ATTRIBUTION,
        "attribution_url": "https://www.rainviewer.com/",
        "frames": items,
        "count": len(items),
    }


if __name__ == "__main__":
    m = build_radar_manifest()
    print(f"frames={m['count']} bbox={m['bbox']}")
    for fr in m["frames"]:
        print(fr["iso"], fr["kind"], len(fr["image"]), "chars")
