"""Build a compact admin-1 (states/provinces) file for region tagging/stats.

Reduces the full Natural Earth 10m admin-1 GeoJSON (~39 MB) to a small JSON with
only the fields we need (name, country, iso) and simplified, rounded geometry,
plus a per-feature bbox for fast point-in-polygon pre-filtering.

Usage: python build_admin1.py  (reads ne_10m_admin_1.geojson, writes admin1_regions.json)
"""
import json
import math
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE / "ne_10m_admin_1.geojson"
OUT = HERE / "admin1_regions.json"
TOL = 0.02      # simplification tolerance in degrees
DEC = 3         # coordinate decimals


def _dp(pts, tol):
    if len(pts) < 3:
        return pts
    ax, ay = pts[0]; bx, by = pts[-1]
    dmax, idx = 0.0, 0
    for i in range(1, len(pts) - 1):
        px, py = pts[i]
        dx, dy = bx - ax, by - ay
        if dx == 0 and dy == 0:
            d = math.hypot(px - ax, py - ay)
        else:
            t = max(0, min(1, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
            d = math.hypot(px - (ax + t * dx), py - (ay + t * dy))
        if d > dmax:
            dmax, idx = d, i
    if dmax > tol:
        return _dp(pts[:idx + 1], tol)[:-1] + _dp(pts[idx:], tol)
    return [pts[0], pts[-1]]


def simplify_ring(ring):
    pts = [(round(x, DEC), round(y, DEC)) for x, y in ring]
    if len(pts) > 4:
        pts = _dp(pts, TOL)
    flat = []
    for x, y in pts:
        flat.append(x); flat.append(y)
    return flat


def main():
    data = json.loads(SRC.read_text(encoding="utf-8"))
    out = []
    for feat in data["features"]:
        p = feat.get("properties") or {}
        geom = feat.get("geometry")
        if not geom:
            continue
        name = p.get("name") or p.get("name_local") or p.get("woe_name")
        admin = p.get("admin")
        iso = p.get("iso_a2")
        if not name or not admin:
            continue
        polys = geom["coordinates"] if geom["type"] == "MultiPolygon" else [geom["coordinates"]]
        rings_out = []
        minlon = minlat = 1e9; maxlon = maxlat = -1e9
        for poly in polys:
            outer = poly[0]  # exterior only (holes rare for admin-1 tagging)
            flat = simplify_ring(outer)
            if len(flat) < 8:
                continue
            rings_out.append(flat)
            for i in range(0, len(flat), 2):
                minlon = min(minlon, flat[i]); maxlon = max(maxlon, flat[i])
                minlat = min(minlat, flat[i + 1]); maxlat = max(maxlat, flat[i + 1])
        if not rings_out:
            continue
        out.append({
            "name": name, "admin": admin, "iso": iso,
            "bbox": [round(minlon, DEC), round(minlat, DEC), round(maxlon, DEC), round(maxlat, DEC)],
            "polys": rings_out,
        })
    OUT.write_text(json.dumps(out, separators=(",", ":")), encoding="utf-8")
    mb = OUT.stat().st_size / 1024 / 1024
    print(f"wrote {OUT.name}: {len(out)} regions, {mb:.1f} MB")


if __name__ == "__main__":
    main()
