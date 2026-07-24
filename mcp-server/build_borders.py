"""Generate a compact country-border overlay for the widget base map.

Reads Natural Earth's international land-boundary lines
(``ne_50m_admin_0_boundary_lines_land.geojson`` — border LINES only, not
coastlines) and emits ``assets/borders_outline.json``:
``{"bbox": [...], "lines": [[lon,lat,lon,lat,...], ...]}``. The widget draws
these as thin strokes over the dissolved-land silhouette so country borders are
visible without reintroducing sea-coloured gaps.
"""
import json
import os
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "data" / "ne_50m_admin_0_boundary_lines_land.geojson"
OUT = Path(__file__).resolve().parent / "assets" / "borders_outline.json"

MINLON, MAXLON = -180.0, 180.0
MINLAT, MAXLAT = -60.0, 84.0
MIN_DIST = float(os.environ.get("FIRE_BORDER_MINDIST", "0.3"))  # vertex decimation (deg)


def simplify(line):
    out = []
    last = None
    for lon, lat in line:
        if last is None or abs(lon - last[0]) + abs(lat - last[1]) >= MIN_DIST:
            out.append((round(lon, 2), round(lat, 2)))
            last = (lon, lat)
    end = (round(line[-1][0], 2), round(line[-1][1], 2))
    if len(out) >= 1 and out[-1] != end:
        out.append(end)
    return out


def visible(line):
    return any(MINLON - 2 <= lon <= MAXLON + 2 and MINLAT - 2 <= lat <= MAXLAT + 2
               for lon, lat in line)


def main():
    data = json.loads(SRC.read_text(encoding="utf-8"))
    lines_out = []
    for feat in data["features"]:
        g = feat.get("geometry")
        if not g:
            continue
        lines = g["coordinates"] if g["type"] == "MultiLineString" else [g["coordinates"]]
        for ln in lines:
            if len(ln) < 2 or not visible(ln):
                continue
            s = simplify(ln)
            if len(s) < 2:
                continue
            lines_out.append([c for pt in s for c in pt])
    payload = {"bbox": [MINLON, MINLAT, MAXLON, MAXLAT], "lines": lines_out}
    OUT.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    pts = sum(len(l) // 2 for l in lines_out)
    print(f"Wrote {OUT} : {len(lines_out)} lines, {pts} points, {OUT.stat().st_size / 1024:.1f} KB")


if __name__ == "__main__":
    main()
