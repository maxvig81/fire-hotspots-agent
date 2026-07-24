"""Generate a compact, self-contained WORLD land outline for the widget base map.

Prefers Natural Earth's **dissolved land** layer (``ne_50m_land.geojson``) so the
base map is one continuous coastline silhouette with NO internal country borders
— avoiding the sea-coloured slivers that appear when independently-simplified
per-country polygons don't tile. Falls back to ``ne_countries.geojson`` (per
country) only if the land layer is missing.

Emits ``assets/basemap_outline.json`` — a small array of simplified exterior
rings. The widget bundles this as its base map, so it must stay small (no
runtime network access is allowed inside Copilot's sandboxed iframe).

Tune density/size with FIRE_OUTLINE_MINDIST and FIRE_OUTLINE_MINSPAN.
"""
import json
import os
from pathlib import Path

DATA = Path(__file__).resolve().parent.parent / "data"
SRC_LAND = DATA / "ne_50m_land.geojson"          # dissolved land (preferred)
SRC_COUNTRIES = DATA / "ne_countries.geojson"    # per-country fallback
SRC = SRC_LAND if SRC_LAND.exists() else SRC_COUNTRIES
OUT = Path(__file__).resolve().parent / "assets" / "basemap_outline.json"

# Worldwide window (trim Antarctica and the empty far north).
MINLON, MAXLON = -180.0, 180.0
MINLAT, MAXLAT = -60.0, 84.0

SKIP_CONTINENTS = {"Antarctica", "Seven seas (open ocean)"}

MIN_DIST = float(os.environ.get("FIRE_OUTLINE_MINDIST", "0.35"))   # vertex decimation (deg)
MIN_RING_PTS = 6      # skip rings that simplify to fewer points than this
MIN_RING_SPAN = float(os.environ.get("FIRE_OUTLINE_MINSPAN", "1.6"))  # skip rings smaller than this (deg)


def ring_bbox_span(pts):
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return max(max(xs) - min(xs), max(ys) - min(ys))


def simplify(ring):
    out = []
    last = None
    for lon, lat in ring:
        if last is None or abs(lon - last[0]) + abs(lat - last[1]) >= MIN_DIST:
            out.append((round(lon, 2), round(lat, 2)))
            last = (lon, lat)
    # ensure closed
    if out and out[0] != out[-1]:
        out.append(out[0])
    return out


def clip_visible(ring):
    """Keep ring only if some vertex falls inside the window (rough cull)."""
    for lon, lat in ring:
        if MINLON - 2 <= lon <= MAXLON + 2 and MINLAT - 2 <= lat <= MAXLAT + 2:
            return True
    return False


def main():
    data = json.loads(SRC.read_text(encoding="utf-8"))
    rings_out = []
    for feat in data["features"]:
        if feat["properties"].get("CONTINENT") in SKIP_CONTINENTS:
            continue
        geom = feat.get("geometry")
        if not geom:
            continue
        if geom["type"] == "Polygon":
            polys = [geom["coordinates"]]
        elif geom["type"] == "MultiPolygon":
            polys = geom["coordinates"]
        else:
            continue
        for poly in polys:
            exterior = poly[0]  # exterior ring only for a clean silhouette
            if not clip_visible(exterior):
                continue
            simplified = simplify(exterior)
            if len(simplified) < MIN_RING_PTS:
                continue
            if ring_bbox_span(simplified) < MIN_RING_SPAN:
                continue
            # flatten to [lon,lat,lon,lat,...] to save bytes
            flat = [c for pt in simplified for c in pt]
            rings_out.append(flat)

    payload = {
        "bbox": [MINLON, MINLAT, MAXLON, MAXLAT],
        "rings": rings_out,
    }
    OUT.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    total_pts = sum(len(r) // 2 for r in rings_out)
    print(f"Wrote {OUT} : {len(rings_out)} rings, {total_pts} points, "
          f"{OUT.stat().st_size / 1024:.1f} KB")


if __name__ == "__main__":
    main()
