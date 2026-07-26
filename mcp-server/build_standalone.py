"""Build a fully standalone single-file test of the map widget.

Emits ``assets/standalone.html`` — the real widget with the Europe base map
AND real hotspot data inlined, rendered directly (no MCP host, no postMessage
bridge). Open it in any browser to verify the widget's *rendering* in isolation
from the Copilot bridge. Add ``?sat=Terra`` etc. is not supported here; use the
optional CLI args below to filter what gets baked in.

Usage:
    python build_standalone.py                # all hotspots
    python build_standalone.py Terra          # only Terra
    python build_standalone.py Aqua 2026-07-23  # Aqua on a date
"""
import json
import sys
from pathlib import Path

from server import widget_html
from fire_data import get_data

HERE = Path(__file__).resolve().parent


def main() -> None:
    satellite = sys.argv[1] if len(sys.argv) > 1 else None
    date = sys.argv[2] if len(sys.argv) > 2 else None
    area = sys.argv[3] if len(sys.argv) > 3 else None

    view = None
    region_label = None
    if area:
        from geo import resolve_area
        from server import NE_PATH
        resolved = resolve_area(area, NE_PATH)
        if resolved:
            view, region_label = resolved

    data = get_data()
    feats = data.query(satellite=satellite, date=date, bbox=view)
    summary = data.summary(feats)
    payload = data.points_payload(feats)
    payload["acquired_from"] = summary["acquired_from"]
    payload["acquired_to"] = summary["acquired_to"]
    payload["by_satellite"] = summary["by_satellite"]
    payload["bbox"] = summary["bbox"]
    payload["view"] = view
    payload["region_label"] = region_label
    payload["weather_layers"] = ["radar", "wind", "perimeters"]

    inject = ("<script>window.__FIRE_DATA__ = "
              + json.dumps(payload, separators=(",", ":")) + ";</script>\n</head>")
    html = widget_html().replace("</head>", inject, 1)

    out = HERE / "assets" / "standalone.html"
    out.write_text(html, encoding="utf-8")
    print(f"Wrote {out} ({out.stat().st_size/1024:.1f} KB) with "
          f"{payload['count']} hotspots"
          + (f" (satellite={satellite})" if satellite else "")
          + (f" (date={date})" if date else "")
          + (f" (area={region_label})" if region_label else "")
          + ". Open it in a browser.")


if __name__ == "__main__":
    main()
