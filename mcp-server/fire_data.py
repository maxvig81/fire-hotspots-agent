"""Load and query EFFIS/GWIS fire-hotspot data produced by the extractor.

The extractor (``extract_fires_europe.py``) writes
``fires_europe_<date>.geojson`` into ``D:\\DAs``. This module discovers the
most recent such file (overridable with ``FIRE_DATA_PATH``) and exposes small,
pure query helpers used by the MCP tools.
"""
from __future__ import annotations

import json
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
    global _instance
    if _instance is None:
        _instance = FireData(_latest_data_file())
    return _instance


if __name__ == "__main__":
    d = get_data()
    print(json.dumps(d.summary(), indent=2))
