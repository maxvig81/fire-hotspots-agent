"""Select major cities to overlay on the map when zoomed to a region.

Loads ``data/cities.json`` (built by ``data/build_cities.py``) and returns, for
a given view bbox, the capital(s) plus the largest cities inside it — capped so
the widget stays uncluttered. Only used when the map is zoomed (a view is set).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Iterable

CITIES_PATH = Path(os.environ.get("FIRE_CITIES_PATH",
                                  Path(__file__).resolve().parent.parent / "data" / "cities.json"))

_cache: list[dict[str, Any]] | None = None


def _load() -> list[dict[str, Any]]:
    global _cache
    if _cache is None:
        try:
            _cache = json.loads(CITIES_PATH.read_text(encoding="utf-8"))
        except OSError:
            _cache = []
    return _cache


def cities_in_view(view: Iterable[float] | None, limit: int = 10) -> list[list[Any]]:
    """Return ``[[lon, lat, name, isCapital], ...]`` for cities inside ``view``.

    Capitals come first, then the most populous; the result is capped at
    ``limit`` so the map isn't cluttered.
    """
    if not view:
        return []
    minlon, minlat, maxlon, maxlat = view
    sel = [
        c for c in _load()
        if minlon <= c["lo"] <= maxlon and minlat <= c["la"] <= maxlat
    ]
    sel.sort(key=lambda c: (0 if c.get("cap") else 1, -(c.get("p") or 0)))
    return [[c["lo"], c["la"], c["n"], 1 if c.get("cap") else 0] for c in sel[:limit]]
