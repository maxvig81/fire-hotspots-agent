"""Deduplicated long-term archive of FIRMS fire detections (for statistics).

The rolling snapshots (fires_europe_*.geojson) re-store the last ~72 h on every
refresh, so each detection appears in ~24 files — far too redundant to keep long
term. This module instead maintains a compact SQLite archive where each unique
detection (by FIRMS id) is stored exactly once, pre-tagged with its country
(admin-0) and region/state (admin-1) so statistics queries are simple, fast
GROUP BYs.

CLI:
    python archive_fires.py ingest <snapshot.geojson>
    python archive_fires.py backfill ["fires_europe_*.geojson"]
    python archive_fires.py stats [--country France] [--year 2026]

Note: FIRMS detections are thermal-anomaly counts, not burned hectares; any area
figure derived here is an approximation.
"""
from __future__ import annotations

import json
import math
import sqlite3
import sys
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent
DB_PATH = Path(__import__("os").environ.get("FIRE_ARCHIVE_DB", DATA_DIR / "fires_archive.db"))
NE_COUNTRIES = DATA_DIR / "ne_countries.geojson"
ADMIN1 = DATA_DIR / "admin1_regions.json"

# Approx area represented by one MODIS detection (1 km nominal pixel). Used only
# for a rough "approximate area" statistic; clearly not an official burned area.
HA_PER_DETECTION = 100.0


# --------------------------------------------------------------------------- #
# Spatial index for point-in-polygon tagging
# --------------------------------------------------------------------------- #
def _point_in_ring(lon: float, lat: float, ring: list[float]) -> bool:
    inside = False
    n = len(ring) // 2
    j = n - 1
    for i in range(n):
        xi, yi = ring[2 * i], ring[2 * i + 1]
        xj, yj = ring[2 * j], ring[2 * j + 1]
        if ((yi > lat) != (yj > lat)) and \
                (lon < (xj - xi) * (lat - yi) / ((yj - yi) or 1e-15) + xi):
            inside = not inside
        j = i
    return inside


class _Regions:
    """Bbox-indexed polygons for fast admin tagging (pure Python, no shapely)."""

    def __init__(self, entries: list[dict]):
        self.entries = entries  # each: {name, admin, bbox:[mnlon,mnlat,mxlon,mxlat], polys:[flat_ring,...]}
        # coarse 5° grid -> candidate entry indices
        self.grid: dict[tuple[int, int], list[int]] = {}
        for idx, e in enumerate(entries):
            mnlon, mnlat, mxlon, mxlat = e["bbox"]
            for gx in range(int(math.floor(mnlon / 5)), int(math.floor(mxlon / 5)) + 1):
                for gy in range(int(math.floor(mnlat / 5)), int(math.floor(mxlat / 5)) + 1):
                    self.grid.setdefault((gx, gy), []).append(idx)

    def find(self, lon: float, lat: float) -> dict | None:
        cands = self.grid.get((int(math.floor(lon / 5)), int(math.floor(lat / 5))))
        if not cands:
            return None
        for idx in cands:
            e = self.entries[idx]
            mnlon, mnlat, mxlon, mxlat = e["bbox"]
            if not (mnlon <= lon <= mxlon and mnlat <= lat <= mxlat):
                continue
            for ring in e["polys"]:
                if _point_in_ring(lon, lat, ring):
                    return e
        return None


def _load_countries() -> _Regions:
    data = json.loads(NE_COUNTRIES.read_text(encoding="utf-8"))
    entries = []
    for feat in data.get("features", []):
        p = feat.get("properties") or {}
        geom = feat.get("geometry")
        if not geom:
            continue
        name = p.get("ADMIN") or p.get("NAME") or p.get("SOVEREIGNT")
        if not name:
            continue
        polys = geom["coordinates"] if geom["type"] == "MultiPolygon" else [geom["coordinates"]]
        rings = []
        mnlon = mnlat = 1e9; mxlon = mxlat = -1e9
        for poly in polys:
            outer = poly[0]
            flat = []
            for pt in outer:
                flat.append(pt[0]); flat.append(pt[1])
                mnlon = min(mnlon, pt[0]); mxlon = max(mxlon, pt[0])
                mnlat = min(mnlat, pt[1]); mxlat = max(mxlat, pt[1])
            rings.append(flat)
        entries.append({"name": name, "admin": name,
                        "bbox": [mnlon, mnlat, mxlon, mxlat], "polys": rings})
    return _Regions(entries)


def _load_admin1() -> _Regions:
    entries = json.loads(ADMIN1.read_text(encoding="utf-8")) if ADMIN1.exists() else []
    return _Regions(entries)


_countries: _Regions | None = None
_admin1: _Regions | None = None


def _tag(lon: float, lat: float) -> tuple[str | None, str | None]:
    global _countries, _admin1
    if _countries is None:
        _countries = _load_countries()
        _admin1 = _load_admin1()
    c = _countries.find(lon, lat)
    r = _admin1.find(lon, lat)
    return (c["name"] if c else None, r["name"] if r else None)


# --------------------------------------------------------------------------- #
# SQLite archive
# --------------------------------------------------------------------------- #
def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS detections (
            id TEXT PRIMARY KEY,
            lon REAL, lat REAL,
            acq_at TEXT, day TEXT,
            satellite TEXT,
            country TEXT, region TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS ix_day ON detections(day)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_country ON detections(country, day)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_region ON detections(country, region, day)")
    return conn


def ingest(snapshot: Path, conn: sqlite3.Connection | None = None) -> tuple[int, int]:
    """Ingest one snapshot; returns (seen, added). Only NEW ids are geo-tagged."""
    own = conn is None
    conn = conn or connect()
    existing = {row[0] for row in conn.execute("SELECT id FROM detections")}
    raw = json.loads(Path(snapshot).read_text(encoding="utf-8"))
    rows = []
    seen = 0
    for feat in raw.get("features", []):
        props = feat.get("properties") or {}
        fid = str(props.get("id", ""))
        if not fid:
            continue
        seen += 1
        if fid in existing:
            continue
        coords = (feat.get("geometry") or {}).get("coordinates") or [None, None]
        lon, lat = coords[0], coords[1]
        if lon is None or lat is None:
            continue
        acq = props.get("acq_at", "")
        country, region = _tag(float(lon), float(lat))
        rows.append((fid, round(float(lon), 4), round(float(lat), 4), acq, acq[:10],
                     props.get("satellite", ""), country, region))
        existing.add(fid)
    if rows:
        conn.executemany(
            "INSERT OR IGNORE INTO detections VALUES (?,?,?,?,?,?,?,?)", rows)
        conn.commit()
    if own:
        conn.close()
    return seen, len(rows)


def backfill(pattern: str = "fires_europe_*.geojson") -> None:
    conn = connect()
    files = sorted(DATA_DIR.glob(pattern))
    total_added = 0
    for f in files:
        try:
            seen, added = ingest(f, conn)
            total_added += added
            print(f"  {f.name}: seen={seen} added={added}")
        except Exception as e:  # noqa: BLE001
            print(f"  {f.name}: ERROR {e}")
    n = conn.execute("SELECT COUNT(*) FROM detections").fetchone()[0]
    conn.close()
    print(f"backfill done: +{total_added} new; archive now holds {n} unique detections")


def stats(country: str | None = None, region: str | None = None,
          year: str | None = None, group_by: str = "country",
          top: int = 20) -> dict:
    """Aggregate detections. group_by in {country, region, month, day}."""
    conn = connect()
    where, params = [], []
    if country:
        where.append("country = ?"); params.append(country)
    if region:
        where.append("region = ?"); params.append(region)
    if year:
        where.append("day LIKE ?"); params.append(f"{year}-%")
    wc = (" WHERE " + " AND ".join(where)) if where else ""

    col = {"country": "country", "region": "region",
           "month": "substr(day,1,7)", "day": "day"}.get(group_by, "country")
    q = (f"SELECT {col} AS k, COUNT(*) AS n, COUNT(DISTINCT day) AS days "
         f"FROM detections{wc} GROUP BY k ORDER BY n DESC LIMIT ?")
    rows = conn.execute(q, params + [top]).fetchall()
    total = conn.execute(f"SELECT COUNT(*) FROM detections{wc}", params).fetchone()[0]
    conn.close()
    return {
        "group_by": group_by,
        "filters": {"country": country, "region": region, "year": year},
        "total_detections": total,
        "approx_area_ha": round(total * HA_PER_DETECTION, 1),
        "groups": [{"key": k, "detections": n, "active_days": days,
                    "approx_area_ha": round(n * HA_PER_DETECTION, 1)} for k, n, days in rows],
    }


if __name__ == "__main__":
    args = sys.argv[1:]
    if not args:
        print(__doc__); sys.exit(0)
    cmd = args[0]
    if cmd == "ingest" and len(args) > 1:
        s, a = ingest(Path(args[1]))
        print(f"seen={s} added={a}")
    elif cmd == "backfill":
        backfill(args[1] if len(args) > 1 else "fires_europe_*.geojson")
    elif cmd == "stats":
        kw = {}
        for i in range(1, len(args) - 1):
            if args[i] == "--country": kw["country"] = args[i + 1]
            if args[i] == "--region": kw["region"] = args[i + 1]
            if args[i] == "--year": kw["year"] = args[i + 1]
            if args[i] == "--group": kw["group_by"] = args[i + 1]
        print(json.dumps(stats(**kw), indent=2, ensure_ascii=False))
    else:
        print("unknown command", args)
