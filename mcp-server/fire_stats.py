"""Read-only statistics over the deduplicated FIRMS detection archive.

The archive (``data/fires_archive.db``, built by ``data/archive_fires.py``)
stores each unique detection once, pre-tagged with country and region, so the
statistics tool can answer questions like "how many fires in France in 2026",
"which US states had the most fires", or "which Spanish region is most spared"
with simple, fast aggregations.

FIRMS detections are thermal-anomaly counts (not official burned area); the
``approx_area_ha`` figure is a rough estimate only.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from fire_data import DATA_DIR

DB_PATH = DATA_DIR / "fires_archive.db"
HA_PER_DETECTION = 100.0
_GROUP_COLS = {"country": "country", "region": "region",
               "month": "substr(day,1,7)", "day": "day"}


def available() -> bool:
    return DB_PATH.exists()


def _connect() -> sqlite3.Connection:
    # read-only; fails cleanly if the archive hasn't been built yet
    return sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)


def fire_statistics(country: str | None = None, region: str | None = None,
                    year: str | None = None, group_by: str = "country",
                    order: str = "desc", top: int = 20) -> dict:
    if not available():
        return {"available": False,
                "message": "The fire statistics archive has not been built yet."}
    group_by = group_by if group_by in _GROUP_COLS else "country"
    col = _GROUP_COLS[group_by]
    where, params = [], []
    if country:
        where.append("country = ?"); params.append(country)
    if region:
        where.append("region = ?"); params.append(region)
    if year:
        where.append("day LIKE ?"); params.append(f"{year}-%")
    # ignore untagged rows when grouping by a geography
    if group_by in ("country", "region"):
        where.append(f"{col} IS NOT NULL")
    wc = (" WHERE " + " AND ".join(where)) if where else ""
    direction = "ASC" if str(order).lower() == "asc" else "DESC"

    conn = _connect()
    try:
        q = (f"SELECT {col} AS k, COUNT(*) AS n, COUNT(DISTINCT day) AS days "
             f"FROM detections{wc} GROUP BY k ORDER BY n {direction} LIMIT ?")
        rows = conn.execute(q, params + [int(top)]).fetchall()
        total = conn.execute(f"SELECT COUNT(*) FROM detections{wc}", params).fetchone()[0]
        span = conn.execute(
            f"SELECT MIN(day), MAX(day) FROM detections{wc}", params).fetchone()
    finally:
        conn.close()

    return {
        "available": True,
        "group_by": group_by,
        "order": direction.lower(),
        "filters": {"country": country, "region": region, "year": year},
        "date_range": {"from": span[0], "to": span[1]},
        "total_detections": total,
        "approx_area_ha": round(total * HA_PER_DETECTION, 1),
        "note": ("Counts are NASA FIRMS thermal-anomaly detections, not confirmed "
                 "fires or official burned area; approx_area_ha is a rough estimate."),
        "groups": [
            {"key": k, "detections": n, "active_days": days,
             "approx_area_ha": round(n * HA_PER_DETECTION, 1)}
            for k, n, days in rows
        ],
    }
