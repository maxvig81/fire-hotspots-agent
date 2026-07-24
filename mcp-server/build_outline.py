"""Generate a compact, self-contained European landmass outline for the widget.

Reads Natural Earth country polygons (``ne_countries.geojson``) and emits
``assets/europe_outline.json`` — a small array of simplified rings (exterior
only) for every country whose ``CONTINENT == "Europe"``. The widget inlines
this as its base map, so it must stay small (no runtime network access is
allowed inside Copilot's sandboxed iframe).

Simplification strategy (dependency-free):
  * clip to the fetch window bbox used by the extractor;
  * drop tiny rings (islands) below an area threshold;
  * min-distance decimation of vertices;
  * round coordinates to 2 decimals (~1 km).
"""
import json
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "data" / "ne_countries.geojson"
OUT = Path(__file__).resolve().parent / "assets" / "europe_outline.json"

# Same window as extract_fires_europe.py (European landmass).
MINLON, MAXLON = -11.0, 40.0
MINLAT, MAXLAT = 34.0, 72.0

MIN_DIST = 0.12       # degrees; drop vertices closer than this to the last kept
MIN_RING_PTS = 8      # skip rings that simplify to fewer points than this
MIN_RING_SPAN = 0.6   # skip rings whose bbox diagonal span is below this (deg)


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
        if feat["properties"].get("CONTINENT") != "Europe":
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
