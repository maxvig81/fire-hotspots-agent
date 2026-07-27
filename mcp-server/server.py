"""MCP server exposing European fire-hotspot data with an interactive map widget.

Transport: streamable HTTP (stateless) so it can sit behind a dev tunnel and be
consumed by Microsoft 365 Copilot as a RemoteMCPServer plugin action.

Tools
-----
* ``get_fire_summary``   — aggregate stats (counts by satellite / date, bbox).
* ``list_fire_hotspots`` — filtered list of individual hotspots.
* ``show_fire_map``      — MCP Apps UI widget: an inline SVG map of the hotspots
                           (declares ``_meta.ui.resourceUri`` -> ui://fires/...).

The widget HTML resource (``ui://fires/fire-map.html``) is served with the MCP
Apps mime type and has the European base-map outline inlined at read time.
"""
from __future__ import annotations

import contextlib
import functools
import json
import os
from collections.abc import AsyncIterator
from pathlib import Path

import anyio
import mcp.types as types
import uvicorn
from mcp.server.lowlevel import Server
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Mount, Route

from fire_data import get_data, DATA_DIR
from geo import resolve_area
from places import cities_in_view
import weather
import wind
import fire_extent
import fire_stats

HERE = Path(__file__).resolve().parent
NE_PATH = DATA_DIR / "ne_countries.geojson"
WIDGET_URI = "ui://fires/fire-map.html"
WIDGET_MIME = "text/html;profile=mcp-app"

server = Server("europe-fire-hotspots")


# --------------------------------------------------------------------------- #
# Widget HTML (base map inlined once, then cached)
# --------------------------------------------------------------------------- #
def _render_widget_html() -> str:
    # The base-map outline is bundled into widget.html at build time
    # (build-widget.mjs), so no serve-time inlining is needed.
    return (HERE / "assets" / "widget.html").read_text(encoding="utf-8")


_WIDGET_HTML: str | None = None


def widget_html() -> str:
    global _WIDGET_HTML
    if _WIDGET_HTML is None:
        _WIDGET_HTML = _render_widget_html()
    return _WIDGET_HTML


# --------------------------------------------------------------------------- #
# Tools
# --------------------------------------------------------------------------- #
_SAT_ENUM = ["Terra", "Aqua"]

TOOLS: list[types.Tool] = [
    types.Tool(
        name="get_fire_summary",
        description=(
            "Get aggregate statistics about the current worldwide fire-hotspot "
            "dataset: total count, breakdown by satellite (Terra/Aqua) and by "
            "acquisition date, the bounding box, and the acquisition time range."
        ),
        inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        annotations=types.ToolAnnotations(readOnlyHint=True),
    ),
    types.Tool(
        name="list_fire_hotspots",
        description=(
            "List individual active fire hotspots, optionally filtered by "
            "satellite, acquisition date, or a geographic bounding box. Returns "
            "the matching hotspots (id, latitude, longitude, acquisition time, "
            "satellite) plus a summary of the filtered set."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "satellite": {"type": "string", "enum": _SAT_ENUM,
                              "description": "Filter to a single satellite."},
                "date": {"type": "string",
                         "description": "Filter to one acquisition date (YYYY-MM-DD)."},
                "bbox": {"type": "array", "items": {"type": "number"},
                         "minItems": 4, "maxItems": 4,
                         "description": "Bounding box [minLon, minLat, maxLon, maxLat]."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 500,
                          "description": "Max hotspots to return (default 25)."},
            },
            "additionalProperties": False,
        },
        annotations=types.ToolAnnotations(readOnlyHint=True),
    ),
    types.Tool.model_validate({
        "name": "show_fire_map",
        "description": (
            "Display an interactive world map of active fire hotspots. The "
            "default view is a global density heatmap; zoom to a country or "
            "region (via `area`, e.g. 'California', 'Australia', 'Angola', "
            "'France', 'Sicily') or an explicit `bbox` to see individual "
            "hotspots, and filter by satellite or acquisition date. Renders an "
            "inline, pan/zoomable map widget."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "area": {"type": "string",
                         "description": "Country or region name to zoom to, e.g. "
                                        "'California', 'Australia', 'Angola', "
                                        "'France', 'Sicily'. Prefer this for zooming."},
                "satellite": {"type": "string", "enum": _SAT_ENUM,
                              "description": "Filter to a single satellite."},
                "date": {"type": "string",
                         "description": "Filter to one acquisition date (YYYY-MM-DD)."},
                "bbox": {"type": "array", "items": {"type": "number"},
                         "minItems": 4, "maxItems": 4,
                         "description": "Explicit zoom/filter box [minLon, minLat, "
                                        "maxLon, maxLat]. Use for sub-regions `area` "
                                        "can't resolve."},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True},
        "_meta": {"ui": {"resourceUri": WIDGET_URI, "visibility": ["model", "app"]}},
    }),
    types.Tool(
        name="get_weather_radar",
        description=(
            "Fetch an animated precipitation-radar overlay (rain/storms) for the "
            "map: the last ~2 hours of RainViewer radar frames plus any short "
            "nowcast, reprojected to match the fire map. Optionally restrict to a "
            "bounding box (defaults to the whole-world view). Returns frames as "
            "inline images the map widget animates as a toggleable layer. Called "
            "by the widget when the user enables the radar layer."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "bbox": {"type": "array", "items": {"type": "number"},
                         "minItems": 4, "maxItems": 4,
                         "description": "Overlay area [minLon, minLat, maxLon, maxLat]. "
                                        "Defaults to the world view."},
            },
            "additionalProperties": False,
        },
        annotations=types.ToolAnnotations(readOnlyHint=True),
    ),
    types.Tool(
        name="get_wind_field",
        description=(
            "Fetch an animated 10 m wind field (direction + speed) for the map "
            "over a window around now (about −3 h to +6 h, hourly) from Open-Meteo "
            "(GFS). Optionally restrict to a bounding box (defaults to the "
            "whole-world view). Returns a grid of u/v components per hourly frame "
            "that the widget animates as speed-coloured flowing particles. Called "
            "by the widget when the user enables the wind layer."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "bbox": {"type": "array", "items": {"type": "number"},
                         "minItems": 4, "maxItems": 4,
                         "description": "Wind area [minLon, minLat, maxLon, maxLat]. "
                                        "Defaults to the world view."},
            },
            "additionalProperties": False,
        },
        annotations=types.ToolAnnotations(readOnlyHint=True),
    ),
    types.Tool(
        name="get_fire_perimeters",
        description=(
            "Get approximate fire footprints (burned extent) with an estimated "
            "area in hectares per fire, derived by clustering the NASA FIRMS "
            "hotspot detections for a bounding box (defaults to the whole-world "
            "view). Optionally keep only fires from the last `days` days. Returns "
            "polygons the map widget draws as a toggleable 'fire extent' layer. "
            "These are approximate thermal-detection footprints (not official "
            "burned-area figures), useful to show how far a fire has spread and a "
            "rough hectare estimate."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "bbox": {"type": "array", "items": {"type": "number"},
                         "minItems": 4, "maxItems": 4,
                         "description": "Area [minLon, minLat, maxLon, maxLat]. "
                                        "Defaults to the world view."},
                "days": {"type": "integer", "minimum": 1, "maximum": 365,
                         "description": "Keep only fires from the last N days."},
            },
            "additionalProperties": False,
        },
        annotations=types.ToolAnnotations(readOnlyHint=True),
    ),
    types.Tool(
        name="get_fire_statistics",
        description=(
            "Aggregate fire-detection statistics from the long-term archive of "
            "NASA FIRMS detections, to answer questions like 'how many fires in "
            "France in 2026', 'which US states had the most fires', or 'which "
            "Spanish region is most spared by fires'. Filter by `country`, "
            "`region` (state/province), and/or `year`, and group by `country`, "
            "`region`, `month`, or `day`. Use `order`='asc' to surface the least-"
            "affected areas. Returns detection counts, active days, and a rough "
            "approximate area (ha) per group. Note: these are satellite thermal "
            "detections, not official burned-area figures."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "country": {"type": "string",
                            "description": "Filter to a country (English name, e.g. "
                                           "'France', 'Spain', 'United States of America')."},
                "region": {"type": "string",
                           "description": "Filter to a state/province/region name "
                                          "(e.g. 'Oregon', 'Andalucía')."},
                "year": {"type": "string",
                         "description": "Filter to a year, e.g. '2026'."},
                "group_by": {"type": "string",
                             "enum": ["country", "region", "month", "day"],
                             "description": "Aggregation dimension (default country)."},
                "order": {"type": "string", "enum": ["desc", "asc"],
                          "description": "desc = most first (default); asc = least first."},
                "top": {"type": "integer", "minimum": 1, "maximum": 100,
                        "description": "Max groups to return (default 20)."},
            },
            "additionalProperties": False,
        },
        annotations=types.ToolAnnotations(readOnlyHint=True),
    ),
]


@server.list_tools()
async def list_tools() -> list[types.Tool]:
    print(">>> MCP list_tools", flush=True)
    return TOOLS


def _text(obj: object) -> list[types.ContentBlock]:
    return [types.TextContent(type="text", text=json.dumps(obj, indent=2, default=str))]


@server.call_tool()
async def call_tool(name: str, arguments: dict) -> tuple[list[types.ContentBlock], dict]:
    print(f">>> MCP call_tool name={name} args={arguments}", flush=True)
    data = get_data()
    args = arguments or {}

    if name == "get_fire_summary":
        summary = data.summary()
        return _text(summary), summary

    if name == "list_fire_hotspots":
        feats = data.query(
            satellite=args.get("satellite"),
            date=args.get("date"),
            bbox=args.get("bbox"),
            limit=args.get("limit", 25),
        )
        summary = data.summary(feats)
        result = {
            "hotspots": [
                {"id": f["id"], "lat": f["lat"], "lon": f["lon"],
                 "acq_at": f["acq_at"], "satellite": f["satellite"]}
                for f in feats
            ],
            "returned": len(feats),
            "summary": summary,
        }
        return _text(result), result

    if name == "show_fire_map":
        # Resolve a zoom view: explicit bbox wins, else a named area.
        view = None
        region_label = None
        if args.get("bbox"):
            view = list(args["bbox"])
            region_label = args.get("area")
        elif args.get("area"):
            resolved = resolve_area(args["area"], NE_PATH)
            if resolved:
                view, region_label = resolved

        feats = data.query(
            satellite=args.get("satellite"),
            date=args.get("date"),
            bbox=view,  # filter hotspots to the zoom region when one is set
        )
        summary = data.summary(feats)
        # Overview (no zoom) or large sets -> density grid to stay under the
        # widget payload budget (~22 B/point); a zoomed region -> individual points.
        POINT_CAP = 2500
        if view is None or len(feats) > POINT_CAP:
            payload = data.grid_payload(feats, view=view)
        else:
            payload = data.points_payload(feats)
            payload["mode"] = "points"
        payload["acquired_from"] = summary["acquired_from"]
        payload["acquired_to"] = summary["acquired_to"]
        payload["by_satellite"] = summary["by_satellite"]
        payload["bbox"] = summary["bbox"]
        payload["view"] = view              # zoom target (or None = whole world)
        payload["region_label"] = region_label
        payload["total"] = summary["total"]
        payload["weather_layers"] = ["radar", "wind", "perimeters"]   # widget overlay toggles
        if view is not None:  # major cities only when zoomed to a region
            payload["cities"] = cities_in_view(view, limit=10)
        where = f" in {region_label}" if region_label else " worldwide"
        text = (
            f"Showing {summary['total']} active fire hotspots{where}"
            + (f" ({summary['acquired_from'][:10]}"
               f"–{summary['acquired_to'][:10]})" if summary["acquired_from"] else "")
            + f". By satellite: {summary['by_satellite']}."
        )
        return [types.TextContent(type="text", text=text)], payload

    if name == "get_weather_radar":
        bbox = args.get("bbox")
        manifest = await anyio.to_thread.run_sync(weather.build_radar_manifest, bbox)
        n = manifest["count"]
        if n:
            text = (f"Loaded {n} radar frames "
                    f"({manifest['frames'][0]['iso'][11:16]}–"
                    f"{manifest['frames'][-1]['iso'][11:16]} UTC). {manifest['attribution']}.")
        else:
            text = "No radar frames are currently available from RainViewer."
        return [types.TextContent(type="text", text=text)], manifest

    if name == "get_wind_field":
        bbox = args.get("bbox")
        field = await anyio.to_thread.run_sync(wind.build_wind_field, bbox)
        n = field["count"]
        if n:
            text = (f"Loaded {n} wind frames ({field['times'][0][11:16]}–"
                    f"{field['times'][-1][11:16]} UTC) on a {field['nx']}×{field['ny']} "
                    f"grid. {field['attribution']}.")
        else:
            text = "No wind data is currently available from Open-Meteo."
        return [types.TextContent(type="text", text=text)], field

    if name == "get_fire_perimeters":
        bbox = args.get("bbox")
        days = args.get("days")
        manifest = await anyio.to_thread.run_sync(
            functools.partial(fire_extent.build_footprint_manifest, bbox, days)
        )
        n = manifest["count"]
        if n:
            text = (f"Approximated {n} fire footprint(s) totalling ~"
                    f"{manifest['total_area_ha']} ha (estimated from NASA FIRMS "
                    f"detections; not an official burned-area figure).")
        else:
            text = "No fire detections were found to outline in this area."
        return [types.TextContent(type="text", text=text)], manifest

    if name == "get_fire_statistics":
        result = await anyio.to_thread.run_sync(
            functools.partial(
                fire_stats.fire_statistics,
                args.get("country"), args.get("region"), args.get("year"),
                args.get("group_by", "country"), args.get("order", "desc"),
                args.get("top", 20),
            )
        )
        if not result.get("available"):
            text = "The fire statistics archive is not available yet."
        else:
            g = result["groups"]
            scope = result["filters"].get("country") or "worldwide"
            yr = result["filters"].get("year")
            top = ", ".join(f"{x['key']} ({x['detections']})" for x in g[:5]) or "no data"
            text = (f"Fire detections{f' in {scope}' if scope != 'worldwide' else ''}"
                    f"{f' in {yr}' if yr else ''}: {result['total_detections']} total, "
                    f"by {result['group_by']} ({result['order']}): {top}. "
                    f"(FIRMS detections, not official burned area.)")
        return [types.TextContent(type="text", text=text)], result

    raise ValueError(f"Unknown tool: {name}")


# --------------------------------------------------------------------------- #
# Resources (the UI widget)
# --------------------------------------------------------------------------- #
@server.list_resources()
async def list_resources() -> list[types.Resource]:
    print(">>> MCP list_resources", flush=True)
    return [
        types.Resource(
            uri=WIDGET_URI,
            name="Fire hotspots map",
            description="Interactive SVG map widget for show_fire_map.",
            mimeType=WIDGET_MIME,
        )
    ]


@server.read_resource()
async def read_resource(uri) -> list[ReadResourceContents]:
    print(f">>> MCP read_resource uri={uri}", flush=True)
    if str(uri).rstrip("/") == WIDGET_URI:
        return [ReadResourceContents(content=widget_html(), mime_type=WIDGET_MIME)]
    raise ValueError(f"Unknown resource: {uri}")


# --------------------------------------------------------------------------- #
# ASGI app (stateless streamable HTTP)
# --------------------------------------------------------------------------- #
session_manager = StreamableHTTPSessionManager(
    app=server,
    stateless=True,
    security_settings=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)


async def handle_mcp(scope, receive, send) -> None:
    await session_manager.handle_request(scope, receive, send)


async def health(_req: Request) -> JSONResponse:
    d = get_data()
    return JSONResponse({"status": "ok", "hotspots": len(d.features),
                         "source": d.path.name})


async def radar(req: Request) -> JSONResponse:
    """Standalone/browser test endpoint mirroring the get_weather_radar tool.

    Query: ?bbox=minLon,minLat,maxLon,maxLat (optional). Not used by Copilot
    (the widget uses callServerTool), but handy for local widget testing.
    """
    bbox = None
    raw = req.query_params.get("bbox")
    if raw:
        try:
            parts = [float(v) for v in raw.split(",")]
            if len(parts) == 4:
                bbox = parts
        except ValueError:
            bbox = None
    manifest = await anyio.to_thread.run_sync(weather.build_radar_manifest, bbox)
    return JSONResponse(manifest)


async def wind_route(req: Request) -> JSONResponse:
    """Standalone/browser test endpoint mirroring the get_wind_field tool."""
    bbox = None
    raw = req.query_params.get("bbox")
    if raw:
        try:
            parts = [float(v) for v in raw.split(",")]
            if len(parts) == 4:
                bbox = parts
        except ValueError:
            bbox = None
    field = await anyio.to_thread.run_sync(wind.build_wind_field, bbox)
    return JSONResponse(field)


async def perimeters_route(req: Request) -> JSONResponse:
    """Standalone/browser test endpoint mirroring the get_fire_perimeters tool."""
    bbox = None
    raw = req.query_params.get("bbox")
    if raw:
        try:
            parts = [float(v) for v in raw.split(",")]
            if len(parts) == 4:
                bbox = parts
        except ValueError:
            bbox = None
    days = None
    if req.query_params.get("days"):
        try:
            days = int(req.query_params["days"])
        except ValueError:
            days = None
    manifest = await anyio.to_thread.run_sync(
        functools.partial(fire_extent.build_footprint_manifest, bbox, days)
    )
    return JSONResponse(manifest)


async def stats_route(req: Request) -> JSONResponse:
    """Standalone/browser test endpoint mirroring the get_fire_statistics tool."""
    qp = req.query_params
    top = 20
    if qp.get("top"):
        try:
            top = int(qp["top"])
        except ValueError:
            top = 20
    result = await anyio.to_thread.run_sync(
        functools.partial(
            fire_stats.fire_statistics, qp.get("country"), qp.get("region"),
            qp.get("year"), qp.get("group_by", "country"), qp.get("order", "desc"), top,
        )
    )
    return JSONResponse(result)


async def index(_req: Request) -> PlainTextResponse:
    return PlainTextResponse(
        "Fire Hotspots Agent MCP server. MCP endpoint: /mcp  Health: /health\n"
    )


@contextlib.asynccontextmanager
async def lifespan(_app: Starlette) -> AsyncIterator[None]:
    get_data()  # warm the cache / fail fast if data is missing
    widget_html()
    async with session_manager.run():
        yield


app = Starlette(
    debug=False,
    lifespan=lifespan,
    routes=[
        Route("/", index),
        Route("/health", health),
        Route("/radar", radar),
        Route("/wind", wind_route),
        Route("/perimeters", perimeters_route),
        Route("/stats", stats_route),
        Mount("/mcp", app=handle_mcp),
    ],
)


def main() -> None:
    import asyncio
    import socket

    host = os.environ.get("HOST", "::")
    port = int(os.environ.get("PORT", "8000"))
    config = uvicorn.Config(app, log_level="info")
    srv = uvicorn.Server(config)

    # Dual-stack socket: accept both IPv4 (127.0.0.1) and IPv6 (::1) loopback so
    # tooling such as `devtunnel host` reaches the server regardless of whether
    # it resolves "localhost" to 127.0.0.1 or ::1.
    if host in ("::", "dual"):
        sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        except (AttributeError, OSError):
            pass
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("::", port))
        sock.listen()
        asyncio.run(srv.serve(sockets=[sock]))
    else:
        config.host = host
        config.port = port
        asyncio.run(srv.serve())


if __name__ == "__main__":
    main()
