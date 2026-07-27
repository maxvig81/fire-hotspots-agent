"""Approximate fire footprints derived from the local FIRMS hotspot data.

There is no free, reliable, *global* wildfire-perimeter API (EFFIS/GWIS throttle;
NIFC is US-only), so instead of depending on a flaky external service we build an
approximate burned-extent polygon per fire directly from the NASA FIRMS hotspots
we already serve: nearby detections are clustered (grid + union-find, O(n)) and
each cluster becomes a convex-hull footprint with an estimated area in hectares.

This is an APPROXIMATE thermal-detection footprint (satellite overpass driven),
not an official burned-area assessment, and the area is a rough estimate — the
manifest/attribution make that explicit. It is instant, needs no network, and
works anywhere the hotspot data covers.
"""
from __future__ import annotations

import math
import os
from collections import defaultdict

from fire_data import get_data

WORLD_BBOX = [-180.0, -60.0, 180.0, 84.0]
ATTRIBUTION = "Approx. footprint from NASA FIRMS detections"
MIN_CLUSTER_PTS = int(os.environ.get("FOOTPRINT_MIN_PTS", "2"))
MAX_FOOTPRINTS = int(os.environ.get("FOOTPRINT_MAX", "300"))
BUFFER_DEG = float(os.environ.get("FOOTPRINT_BUFFER_DEG", "0.012"))  # ~1.3 km outward
COORD_DECIMALS = 4


# --------------------------------------------------------------------------- #
def _eps_for(bbox: list[float]) -> float:
    """Grid/cluster distance (deg): fires whose detections are within ~eps merge."""
    span = max(bbox[2] - bbox[0], bbox[3] - bbox[1], 1e-6)
    return min(0.5, max(0.04, span / 160.0))


def _convex_hull(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    pts = sorted(set(points))
    if len(pts) <= 2:
        return pts

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower: list = []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    upper: list = []
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def _ring_from_cluster(pts: list[tuple[float, float]], eps: float) -> list[float]:
    """Build a closed [lon,lat,...] ring: buffered convex hull, or a small square
    for 1-2 point clusters."""
    cx = sum(p[0] for p in pts) / len(pts)
    cy = sum(p[1] for p in pts) / len(pts)
    hull = _convex_hull(pts)
    if len(hull) < 3:
        hs = max(eps * 0.5, 0.02)
        ring = [(cx - hs, cy - hs), (cx + hs, cy - hs),
                (cx + hs, cy + hs), (cx - hs, cy + hs)]
    else:
        ring = []
        for x, y in hull:
            dx, dy = x - cx, y - cy
            d = math.hypot(dx, dy)
            if d > 1e-9:
                scale = (d + BUFFER_DEG) / d
                ring.append((cx + dx * scale, cy + dy * scale))
            else:
                ring.append((x, y))
    flat: list[float] = []
    for x, y in ring:
        flat.append(round(x, COORD_DECIMALS))
        flat.append(round(y, COORD_DECIMALS))
    # close the ring
    flat.append(flat[0])
    flat.append(flat[1])
    return flat


def _area_ha(flat: list[float]) -> float:
    n = len(flat) // 2
    if n < 3:
        return 0.0
    s = 0.0
    lat_sum = 0.0
    for i in range(n):
        x1, y1 = flat[2 * i], flat[2 * i + 1]
        j = (i + 1) % n
        x2, y2 = flat[2 * j], flat[2 * j + 1]
        s += x1 * y2 - x2 * y1
        lat_sum += y1
    area_deg2 = abs(s) / 2.0
    midlat = lat_sum / n
    km2 = area_deg2 * (111.32 ** 2) * max(0.05, math.cos(math.radians(midlat)))
    return km2 * 100.0


# --------------------------------------------------------------------------- #
def _cluster(indices: list[int], feats, eps: float) -> list[list[int]]:
    """Grid + union-find clustering of point indices (8-connected occupied cells)."""
    cells: dict[tuple[int, int], list[int]] = defaultdict(list)
    for idx in indices:
        f = feats[idx]
        key = (math.floor(f["lon"] / eps), math.floor(f["lat"] / eps))
        cells[key].append(idx)

    parent: dict = {k: k for k in cells}

    def find(k):
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    for (i, j) in list(cells):
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                nb = (i + di, j + dj)
                if nb in cells:
                    union((i, j), nb)

    groups: dict = defaultdict(list)
    for key in cells:
        groups[find(key)].extend(cells[key])
    return list(groups.values())


def build_footprint_manifest(bbox: list[float] | None = None,
                             days: int | None = None) -> dict:
    """Cluster FIRMS hotspots into approximate fire footprints for ``bbox``.

    Returns the same shape as the EFFIS perimeters manifest so the widget layer
    renders it unchanged: ``{layer:"perimeters", bbox, attribution, features:
    [{area_ha, place, firedate, count, rings:[[lon,lat,...]]}], count,
    total_area_ha, available}``.
    """
    box = [float(v) for v in (bbox or WORLD_BBOX)]
    minlon, minlat, maxlon, maxlat = box
    data = get_data()

    cutoff = None
    if days is not None:
        from datetime import datetime, timedelta, timezone
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")

    feats = data.features
    indices = []
    for idx, f in enumerate(feats):
        if not (minlon <= f["lon"] <= maxlon and minlat <= f["lat"] <= maxlat):
            continue
        if cutoff and (f.get("acq_at") or "")[:10] < cutoff:
            continue
        indices.append(idx)

    eps = _eps_for(box)
    clusters = _cluster(indices, feats, eps) if indices else []

    out = []
    total = 0.0
    for members in clusters:
        if len(members) < MIN_CLUSTER_PTS:
            continue
        pts = [(feats[m]["lon"], feats[m]["lat"]) for m in members]
        ring = _ring_from_cluster(pts, eps)
        area = round(_area_ha(ring), 1)
        firedate = max((feats[m].get("acq_at") or "") for m in members) or None
        total += area
        out.append({
            "area_ha": area,
            "place": None,
            "firedate": firedate,
            "count": len(members),
            "rings": [ring],
        })

    out.sort(key=lambda f: f["area_ha"], reverse=True)
    out = out[:MAX_FOOTPRINTS]

    return {
        "layer": "perimeters",
        "bbox": box,
        "attribution": ATTRIBUTION,
        "attribution_url": "https://firms.modaps.eosdis.nasa.gov/",
        "features": out,
        "count": len(out),
        "total_area_ha": round(total, 1),
        "available": True,
        "approximate": True,
    }


if __name__ == "__main__":
    import json
    m = build_footprint_manifest([-2.0, 43.0, 2.0, 46.0], days=7)
    print(f"footprints={m['count']} total_area_ha={m['total_area_ha']}")
    for f in m["features"][:5]:
        print(f"  ~{f['area_ha']} ha, {f['count']} detections, firedate={f['firedate']}, "
              f"ring_pts={len(f['rings'][0]) // 2}")
