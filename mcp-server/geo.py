"""Resolve a place name (country or curated European region) to a bounding box.

Country boxes are derived from ``ne_countries.geojson`` (the same file the
extractor uses); a small curated gazetteer covers common sub-national regions
so prompts like "southwest France" or "Gironde coast" zoom correctly.
"""
from __future__ import annotations

import json
from pathlib import Path

# Curated sub-national / multi-country regions: name -> [minlon, minlat, maxlon, maxlat]
REGIONS: dict[str, list[float]] = {
    "southwest france": [-1.8, 42.6, 2.6, 45.9],
    "sud-ouest": [-1.8, 42.6, 2.6, 45.9],
    "gironde": [-1.6, 44.2, 0.4, 45.7],
    "gironde coast": [-1.6, 44.2, 0.2, 45.7],
    "bordeaux": [-1.2, 44.5, 0.2, 45.3],
    "brittany": [-5.2, 47.2, -1.0, 48.9],
    "provence": [4.2, 43.0, 7.9, 44.4],
    "french riviera": [6.0, 43.3, 7.6, 44.0],
    "cote d'azur": [6.0, 43.3, 7.6, 44.0],
    "corsica": [8.4, 41.3, 9.7, 43.1],
    "catalonia": [0.1, 40.5, 3.4, 42.9],
    "andalusia": [-7.6, 36.0, -1.6, 38.8],
    "andalucia": [-7.6, 36.0, -1.6, 38.8],
    "galicia": [-9.4, 41.8, -6.7, 43.8],
    "iberia": [-9.7, 36.0, 3.4, 43.9],
    "iberian peninsula": [-9.7, 36.0, 3.4, 43.9],
    "balearics": [1.1, 38.6, 4.4, 40.2],
    "balearic islands": [1.1, 38.6, 4.4, 40.2],
    "sicily": [12.3, 36.6, 15.7, 38.4],
    "sardinia": [8.1, 38.8, 9.9, 41.3],
    "tuscany": [9.6, 42.2, 12.4, 44.5],
    "calabria": [15.6, 37.9, 17.2, 40.2],
    "sardegna": [8.1, 38.8, 9.9, 41.3],
    "alps": [5.9, 43.8, 15.0, 47.9],
    "balkans": [13.4, 39.5, 24.4, 46.7],
    "scandinavia": [4.0, 55.0, 31.6, 71.2],
    "british isles": [-10.7, 49.8, 2.1, 59.2],
    "peloponnese": [21.0, 36.3, 23.4, 38.4],
    "crete": [23.4, 34.7, 26.4, 35.8],
    "dalmatia": [15.0, 42.3, 18.7, 45.0],
    "algarve": [-9.0, 36.9, -7.3, 37.6],
}


def _load_country_bboxes(ne_path: Path) -> dict[str, list[float]]:
    # Only consider vertices within the European window so overseas territories
    # (e.g. French Guiana, Réunion, the Azores) don't blow up a country's bbox.
    WMINLON, WMAXLON, WMINLAT, WMAXLAT = -12.0, 41.0, 33.0, 73.0
    data = json.loads(ne_path.read_text(encoding="utf-8"))
    out: dict[str, list[float]] = {}
    for feat in data.get("features", []):
        props = feat.get("properties") or {}
        if props.get("CONTINENT") != "Europe":
            continue
        geom = feat.get("geometry")
        if not geom:
            continue
        polys = geom["coordinates"] if geom["type"] == "MultiPolygon" else [geom["coordinates"]]
        minlon = minlat = 1e9
        maxlon = maxlat = -1e9
        for poly in polys:
            for ring in poly:
                for lon, lat in ring:
                    if not (WMINLON <= lon <= WMAXLON and WMINLAT <= lat <= WMAXLAT):
                        continue
                    minlon = min(minlon, lon); maxlon = max(maxlon, lon)
                    minlat = min(minlat, lat); maxlat = max(maxlat, lat)
        if minlon > maxlon:  # no vertices inside the window
            continue
        bbox = [round(minlon, 3), round(minlat, 3), round(maxlon, 3), round(maxlat, 3)]
        for key in ("ADMIN", "NAME", "NAME_LONG", "GEOUNIT", "SOVEREIGNT"):
            name = props.get(key)
            if name:
                out.setdefault(str(name).strip().lower(), bbox)
    return out


_country_cache: dict[str, list[float]] | None = None


def _countries(ne_path: Path) -> dict[str, list[float]]:
    global _country_cache
    if _country_cache is None:
        _country_cache = _load_country_bboxes(ne_path)
    return _country_cache


def resolve_area(area: str, ne_path: Path) -> tuple[list[float], str] | None:
    """Resolve free text to (bbox, label). Tries regions then countries."""
    if not area:
        return None
    q = area.strip().lower()
    # exact region
    if q in REGIONS:
        return list(REGIONS[q]), area.strip().title()
    countries = _countries(ne_path)
    if q in countries:
        return list(countries[q]), area.strip().title()
    # substring match against regions then countries
    for table in (REGIONS, countries):
        for key, bbox in table.items():
            if q in key or key in q:
                return list(bbox), key.title()
    return None
