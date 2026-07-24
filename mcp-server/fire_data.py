"""Load and query EFFIS/GWIS fire-hotspot data produced by the extractor.

The extractor (``extract_fires_europe.py``) writes
``fires_europe_<date>.geojson`` into ``D:\\DAs``. This module discovers the
most recent such file (overridable with ``FIRE_DATA_PATH``) and exposes small,
pure query helpers used by the MCP tools.
"""
from __future__ import annotations

import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

DATA_DIR = Path(os.environ.get("FIRE_DATA_DIR", Path(__file__).resolve().parent.parent / "data"))

SAT_INDEX = {"Terra": 0, "Aqua": 1}


class FireData:
    def __init__(self, path: Path):
        self.path = path
        self.features: list[dict[str, Any]] = []
        self.loaded_at: datetime | None = None
        self.source_mtime: float | None = None
        self.load()

    # ------------------------------------------------------------------ #
    def load(self) -> None:
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        feats: list[dict[str, Any]] = []
        for f in raw.get("features", []):
            geom = f.get("geometry") or {}
            coords = geom.get("coordinates") or [None, None]
            props = f.get("properties") or {}
            lon, lat = coords[0], coords[1]
            if lon is None or lat is None:
                continue
            feats.append(
                {
                    "id": str(props.get("id", "")),
                    "lon": float(lon),
                    "lat": float(lat),
                    "acq_at": props.get("acq_at", ""),
                    "satellite": props.get("satellite", ""),
                }
            )
        self.features = feats
        self.loaded_at = datetime.now(timezone.utc)
        try:
            self.source_mtime = self.path.stat().st_mtime
        except OSError:
            self.source_mtime = None

    # ------------------------------------------------------------------ #
    def query(
        self,
        satellite: str | None = None,
        date: str | None = None,
        bbox: Iterable[float] | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        sat = satellite.strip().lower() if satellite else None
        day = date.strip()[:10] if date else None
        box = list(bbox) if bbox else None
        out = []
        for f in self.features:
            if sat and f["satellite"].lower() != sat:
                continue
            if day and f["acq_at"][:10] != day:
                continue
            if box:
                minlon, minlat, maxlon, maxlat = box
                if not (minlon <= f["lon"] <= maxlon and minlat <= f["lat"] <= maxlat):
                    continue
            out.append(f)
        out.sort(key=lambda f: (f["acq_at"], f["id"]))
        if limit is not None:
            out = out[:limit]
        return out

    # ------------------------------------------------------------------ #
    def summary(self, features: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        feats = self.features if features is None else features
        by_sat: dict[str, int] = {}
        by_date: dict[str, int] = {}
        minlon = minlat = 1e9
        maxlon = maxlat = -1e9
        acq_times = []
        for f in feats:
            by_sat[f["satellite"]] = by_sat.get(f["satellite"], 0) + 1
            d = f["acq_at"][:10]
            if d:
                by_date[d] = by_date.get(d, 0) + 1
            minlon = min(minlon, f["lon"]); maxlon = max(maxlon, f["lon"])
            minlat = min(minlat, f["lat"]); maxlat = max(maxlat, f["lat"])
            if f["acq_at"]:
                acq_times.append(f["acq_at"])
        acq_times.sort()
        return {
            "total": len(feats),
            "by_satellite": dict(sorted(by_sat.items())),
            "by_date": dict(sorted(by_date.items())),
            "bbox": [round(minlon, 3), round(minlat, 3), round(maxlon, 3), round(maxlat, 3)]
            if feats
            else None,
            "acquired_from": acq_times[0] if acq_times else None,
            "acquired_to": acq_times[-1] if acq_times else None,
            "source_file": self.path.name,
        }

    # ------------------------------------------------------------------ #
    def points_payload(self, features: list[dict[str, Any]]) -> dict[str, Any]:
        """Compact hotspot payload for the map widget (kept well under 64 KiB).

        Each point is ``[lon, lat, satIndex]`` with coordinates rounded to 3
        decimals. ``satIndex`` maps to ``legend`` (0=Terra, 1=Aqua, 2=other).
        """
        pts = []
        for f in features:
            idx = SAT_INDEX.get(f["satellite"], 2)
            pts.append([round(f["lon"], 3), round(f["lat"], 3), idx])
        return {
            "points": pts,
            "legend": ["Terra", "Aqua", "Other"],
            "count": len(pts),
        }

    # ------------------------------------------------------------------ #
    def grid_payload(
        self,
        features: list[dict[str, Any]],
        view: Iterable[float] | None = None,
        target_cells: int = 1500,
    ) -> dict[str, Any]:
        """Aggregate features into a coarse density grid for the overview map.

        Bins hotspots into square lon/lat cells sized so the extent has ~120
        cells per axis, coarsening further if too many cells are populated, so
        the payload stays well under the widget's ~64 KiB budget even for the
        worldwide view (tens of thousands of points -> a few hundred cells).
        """
        legend = ["Terra", "Aqua", "Other"]
        if not features:
            return {"mode": "grid", "grid": [], "cell": 1.0,
                    "maxCount": 0, "count": 0, "legend": legend}

        box = list(view) if view else None
        if box and len(box) == 4:
            minlon, minlat, maxlon, maxlat = box
        else:
            lons = [f["lon"] for f in features]
            lats = [f["lat"] for f in features]
            minlon, maxlon = min(lons), max(lons)
            minlat, maxlat = min(lats), max(lats)
        span = max(maxlon - minlon, maxlat - minlat, 1e-6)

        nice = [0.1, 0.25, 0.5, 1.0, 1.5, 2.0, 3.0, 4.0, 5.0]
        cell = next((n for n in nice if n >= span / 120.0), nice[-1])

        def binned(c: float) -> dict[tuple[int, int], int]:
            g: dict[tuple[int, int], int] = {}
            for f in features:
                k = (math.floor(f["lon"] / c), math.floor(f["lat"] / c))
                g[k] = g.get(k, 0) + 1
            return g

        g = binned(cell)
        i = nice.index(cell)
        while len(g) > target_cells and i < len(nice) - 1:
            i += 1
            cell = nice[i]
            g = binned(cell)

        max_count = max(g.values())
        grid = [
            [round((cx + 0.5) * cell, 3), round((cy + 0.5) * cell, 3), n]
            for (cx, cy), n in g.items()
        ]
        return {"mode": "grid", "grid": grid, "cell": cell,
                "maxCount": max_count, "count": len(features), "legend": legend}


# --------------------------------------------------------------------------- #
def _latest_data_file() -> Path:
    override = os.environ.get("FIRE_DATA_PATH")
    if override:
        p = Path(override)
        if not p.exists():
            raise FileNotFoundError(f"FIRE_DATA_PATH does not exist: {p}")
        return p
    candidates = sorted(DATA_DIR.glob("fires_europe_*.geojson"))
    if not candidates:
        raise FileNotFoundError(
            f"No fires_europe_*.geojson found in {DATA_DIR}. Run the extractor first."
        )
    return candidates[-1]


_instance: FireData | None = None


def get_data() -> FireData:
    """Return the loaded dataset, hot-reloading when a newer snapshot appears.

    The hourly refresh job writes a new ``fires_europe_<timestamp>.geojson`` and
    atomically renames it into place. On each call we re-check which file is the
    latest (and its mtime) so the server serves fresh data without a restart.
    A fixed ``FIRE_DATA_PATH`` override disables auto-reload (load once).
    """
    global _instance
    if os.environ.get("FIRE_DATA_PATH"):
        if _instance is None:
            _instance = FireData(_latest_data_file())
        return _instance
    latest = _latest_data_file()
    try:
        mtime = latest.stat().st_mtime
    except OSError:
        mtime = None
    if (
        _instance is None
        or _instance.path != latest
        or _instance.source_mtime != mtime
    ):
        _instance = FireData(latest)
    return _instance


if __name__ == "__main__":
    d = get_data()
    print(json.dumps(d.summary(), indent=2))
