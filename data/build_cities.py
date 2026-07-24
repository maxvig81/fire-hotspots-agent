"""Build a compact major-cities list for the widget (capital + big cities).

Reads Natural Earth populated places
(``ne_50m_populated_places_simple.geojson``) and emits ``data/cities.json``:
a list of ``{"n": name, "lo": lon, "la": lat, "c": country, "cap": 0|1,
"p": pop_max}``. The MCP server loads this and, only when the map is zoomed to a
region, adds the capital + the largest cities inside the view to the widget
payload.
"""
import json
from pathlib import Path

DATA = Path(__file__).resolve().parent.parent / "data"
SRC = DATA / "ne_50m_populated_places_simple.geojson"
OUT = DATA / "cities.json"


def main():
    data = json.loads(SRC.read_text(encoding="utf-8"))
    out = []
    for f in data["features"]:
        p = f.get("properties") or {}
        g = f.get("geometry") or {}
        coords = g.get("coordinates") or []
        if len(coords) < 2:
            continue
        lon, lat = float(coords[0]), float(coords[1])
        featurecla = str(p.get("featurecla") or "")
        cap = 1 if (p.get("adm0cap") == 1 or featurecla.startswith("Admin-0 capital")) else 0
        name = p.get("name") or p.get("nameascii")
        if not name:
            continue
        out.append({
            "n": name,
            "lo": round(lon, 3),
            "la": round(lat, 3),
            "c": p.get("adm0name"),
            "cap": cap,
            "p": int(p.get("pop_max") or 0),
        })
    OUT.write_text(json.dumps(out, separators=(",", ":")), encoding="utf-8")
    print(f"Wrote {OUT} : {len(out)} cities, {OUT.stat().st_size / 1024:.1f} KB, "
          f"capitals={sum(c['cap'] for c in out)}")


if __name__ == "__main__":
    main()
