# Europe Fire Hotspots — MCP server

An MCP (Model Context Protocol) **app server** that powers the *Europe Fire
Hotspots* Microsoft 365 Copilot declarative agent. It exposes EFFIS/GWIS MODIS
active-fire hotspots (produced by `../data/extract_fires_europe.py`) as three tools,
one of which renders an interactive **map widget** (MCP Apps / SEP-1865) inside
Copilot.

## Tools

| Tool | Description | UI |
|------|-------------|----|
| `get_fire_summary` | Totals, breakdown by satellite/date, bbox, time range | — |
| `list_fire_hotspots` | Individual hotspots, filterable by satellite / date / bbox | — |
| `show_fire_map` | Interactive, pan/zoomable map; zoom to a country/region via `area` | ✅ `ui://fires/fire-map.html` |

The map widget is **fully self-contained** (inline SVG base map + hotspots, no
CDN, no external tiles) because Copilot renders widgets in a sandboxed iframe
with `connect-src 'none'` and only same-origin/`data:` images. Hotspot data is
delivered to the widget via the `ui/notifications/tool-result` postMessage
bridge; the European base-map outline is inlined into the HTML at serve time.

## Layout

```
fire-mcp-server/
  server.py             # low-level MCP server + streamable HTTP (Starlette/uvicorn)
  fire_data.py          # loads the latest fires_europe_*.geojson, query helpers
  build_outline.py      # regenerates assets/europe_outline.json from ne_countries.geojson
  build_standalone.py   # builds assets/standalone.html (widget + real data, no host)
  build_preview.py      # builds assets/preview.html (host-bridge harness)
  test_client.py        # MCP smoke test (local or via tunnel)
  shot.py / shot_bridge.py  # headless render checks (Playwright)
  run.ps1               # start server + dev tunnel
  widget-src/           # widget SOURCE (built into assets/widget.html)
    main.js             # View logic: official @modelcontextprotocol/ext-apps client + SVG map
    shell.html          # HTML shell (styles + structure)
    build-widget.mjs    # esbuild bundle -> single-file assets/widget.html
  assets/
    widget.html         # BUILT widget (do not edit by hand — rebuild from widget-src/)
    europe_outline.json # simplified Europe base map (generated)
    standalone.html / preview.html  # generated test files
```

## Building the widget

The widget uses the official **`@modelcontextprotocol/ext-apps`** client for the
MCP Apps host handshake (Copilot only reveals the widget once this handshake
completes) and `autoResize` for sizing. Edit `widget-src/main.js` /
`widget-src/shell.html`, then rebuild the single-file `assets/widget.html`:

```powershell
cd widget-src
npm install          # first time only
node build-widget.mjs
cd ..
# restart the server so it serves the rebuilt widget
```

The build inlines the JS as an ES module (`<script type="module">`) so that
minified library code containing `<!--` isn't mis-parsed, and uses a function
replacer so `$`-sequences in the JS aren't treated as replacement patterns.


## Run

```powershell
pip install -r requirements.txt
pwsh -File run.ps1
```

This starts the server on `http://localhost:8000` and hosts the persistent dev
tunnel `fires-mcp`, whose public MCP endpoint is:

```
https://vc1lcmhl-8000.uks1.devtunnels.ms/mcp/
```

That URL is referenced by `../agent/appPackage/fires-plugin.json`
(`runtimes[0].spec.url`) and listed in the agent's `manifest.json` `validDomains`.
**The server and tunnel must both be running for the agent's tools to work.**

### Preview the widget locally

Three ways to test the widget **outside** the Copilot agent:

```powershell
# 1. Standalone — real data baked in, renders on load (no server, no bridge).
#    Best for checking the map rendering itself.
python build_standalone.py            # all hotspots  (optional: Terra / Aqua, date)
start assets\standalone.html

# 2. Bridge harness — embeds the widget in a sandboxed iframe and replays the
#    MCP Apps host handshake (ui/initialize -> initialized -> tool-result).
#    Best for checking the postMessage data bridge.
python build_preview.py
start assets\preview.html

# 3. Headless render check (requires: pip install playwright; playwright install chromium)
python shot.py                        # writes assets\standalone.png / preview.png
```


### Smoke-test the MCP endpoint

```powershell
# local
python test_client.py
# through the tunnel
$env:MCP_URL="https://vc1lcmhl-8000.uks1.devtunnels.ms/mcp/"; python test_client.py
```

## Refreshing the data

The agent serves a static snapshot. To update it:

1. Re-run `../data/extract_fires_europe.py` to produce a new `fires_europe_*.geojson`
   (written into `../data/`).
2. Restart the server (it auto-loads the most recent `fires_europe_*.geojson`).

Override the data file with `FIRE_DATA_PATH` or the search dir with
`FIRE_DATA_DIR`.

## Notes / caveats

- The dev tunnel `fires-mcp` expires ~30 days after creation. Recreate with
  `devtunnel create fires-mcp --allow-anonymous` +
  `devtunnel port create fires-mcp -p 8000 --protocol http`, then update the URL
  in `fires-plugin.json` and `manifest.json` and re-provision.
- The tunnel port protocol **must be `http`** (the tunnel terminates TLS; the
  local server speaks plain HTTP). `https` causes 502s.
- The agent URL uses a **trailing slash** (`/mcp/`) to avoid a 307 redirect.
- For production, host the server on a stable HTTPS endpoint (e.g. Azure
  Container Apps) instead of a dev tunnel.
