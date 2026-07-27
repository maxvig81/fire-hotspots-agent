# Fire Hotspots Agent

A Microsoft 365 Copilot **declarative agent** that visualizes active wildfire
hotspots **worldwide**, with an interactive map widget: a global density heatmap
by default, zooming to individual hotspots for any country or region. Data comes
from the **NASA FIRMS** MODIS active-fire product (satellites Terra and Aqua; the
EFFIS/GWIS WFS is available as a Europe-only fallback) and is served to Copilot
through an MCP (Model Context Protocol) **app server**.

Ask the agent things like:

- *"Show me the world map of active fire hotspots"*
- *"How many active fire hotspots are there, by satellite and date?"*
- *"Zoom the map to Australia"* / *"…to California"*
- *"List the hotspots detected on 2026-07-23 with their coordinates"*

The map also has optional, user-toggleable overlay layers:

- 🌧 **Weather radar** — an animated precipitation/storm overlay from
  [RainViewer](https://www.rainviewer.com/) (last ~2 h of radar + short nowcast)
  reprojected onto the fire map. *Weather radar © RainViewer.*
- 🌬 **Wind** — an animated 10 m wind field (speed-coloured flowing particles)
  from [Open-Meteo](https://open-meteo.com/) (GFS), over a ~−3 h → +6 h window so
  you can see where the wind is heading. *Wind data by Open-Meteo.com.*
- 🟧 **Fire extent** — approximate fire footprints (with an estimated area in
  hectares per fire) built by clustering the NASA FIRMS hotspot detections, drawn
  as polygons so you can see how far fires have spread. Approximate satellite-
  detection footprints, not official burned areas.

## Demo

<!--
  To publish the recorded demo:
  1. Go to https://github.com/maxvig81/fire-hotspots-agent/issues/new (or edit
     this README on github.com and u



se the toolbar's attach button).
  2. Drag & drop your recording (.mp4 / .mov / .webm, max 10 MB — keep it ~30-60s)
     into the text area. GitHub uploads it and inserts a URL of the form:
        https://github.com/user-attachments/assets/xxxxxxxx-xxxx-...
  3. Copy that URL and paste it on the line below (on its own line, no Markdown
     link syntax needed — GitHub renders it as an inline video player).
  4. You can close the issue afterwards; the attachment URL stays valid.
-->

[<!-- DEMO_VIDEO_URL: replace this line with your https://github.com/user-attachments/assets/... URL -->](https://github.com/user-attachments/assets/59b3be53-18dd-4b46-9d0b-a618093fcc2d)

_A recorded walkthrough of the agent will appear here._

## Repository layout

```
.
├── agent/         # The M365 declarative agent (Agents Toolkit / wiqd project)
│   ├── appPackage/    #   manifest.json, declarativeAgent.json, fires-plugin.json, instruction.txt, icons
│   ├── env/           #   environment files (secrets are gitignored)
│   ├── evals/         #   evaluation prompts
│   └── m365agents.yml #   provisioning lifecycle
├── mcp-server/    # The MCP app server (Python) that powers the agent's tools + map widget
│   ├── server.py, fire_data.py, geo.py
│   ├── widget-src/    #   widget SOURCE (built into assets/widget.html)
│   └── assets/        #   built widget.html + generated base-map outline
└── data/          # Data extractor + the fire-hotspot dataset the server serves
    ├── extract_fires_firms.py   #   NASA FIRMS extractor (default; single request)
    ├── extract_fires_europe.py  #   EFFIS/GWIS WFS extractor (tiled; fallback)
    ├── refresh.ps1        #   3-hourly refresh scheduler (loop or Scheduled Task)
    ├── ne_countries.geojson
    └── fires_europe_*.geojson / .csv
```

## How it fits together

```
data/extract_fires_europe.py ──► fires_europe_*.geojson
                                        │
                                        ▼
mcp-server (streamable HTTP)  ──► tools: get_fire_summary, list_fire_hotspots, show_fire_map,
                                        │         get_weather_radar (RainViewer), get_wind_field (Open-Meteo),
                                        │         get_fire_perimeters (FIRMS-derived footprints),
                                        │         get_fire_statistics (deduplicated FIRMS archive)
                                        │  (show_fire_map returns an MCP Apps UI widget)
                                        ▼
        dev tunnel (public HTTPS URL)  ──► referenced by agent/appPackage/fires-plugin.json
                                        │
                                        ▼
                 Microsoft 365 Copilot renders the agent + interactive map
```

## Quick start

### 1. Run the MCP server (+ public tunnel)

```powershell
cd mcp-server
pip install -r requirements.txt
pwsh -File run.ps1        # starts the server on :8000 and hosts the dev tunnel
```

The server auto-loads the most recent `../data/fires_europe_*.geojson`. See
[`mcp-server/README.md`](mcp-server/README.md) for building the widget, testing
it in a browser, and refreshing the data.

> The agent's plugin (`agent/appPackage/fires-plugin.json`) points at a dev
> tunnel URL. If you recreate the tunnel (or host on your own HTTPS endpoint),
> update `runtimes[0].spec.url` there and the `validDomains` entry in
> `agent/appPackage/manifest.json`, then re-provision.

### 2. Provision the agent

```powershell
cd agent
wiqd agent validate
wiqd agent provision --env local
```

Then open the returned Copilot deep link and try one of the prompts above.

## Prerequisites

- Python 3.10+ (developed on 3.14), Node.js 18+ (for building the widget)
- [`devtunnel`](https://learn.microsoft.com/azure/developer/dev-tunnels/) (or another
  way to expose the server over HTTPS)
- The `wiqd` CLI (Microsoft 365 Agents Toolkit) to validate/provision the agent

## Notes

- The dataset is refreshed automatically. `data/refresh.ps1` re-runs the
  extractor on a rolling time window and writes a new timestamped
  `fires_europe_<YYYY-MM-DD_HHMM>.geojson`; the MCP server **hot-reloads** the
  newest snapshot on the next request (no restart needed).

  It fetches from **NASA FIRMS** (`extract_fires_firms.py` — one request for all
  of Europe, fast and not rate-limited) when a free MAP_KEY is available,
  otherwise it falls back to the tiled EFFIS/GWIS WFS extractor. Get a key at
  https://firms.modaps.eosdis.nasa.gov/api/map_key/ and either set
  `FIRMS_MAP_KEY` or put it in `data/.firms_key` (gitignored).

  ```powershell
  cd data
  "<your-map-key>" | Out-File -NoNewline .firms_key   # one-time
  pwsh -File refresh.ps1            # loop: refresh every 3h (keep this open)
  # or, as a background Windows Scheduled Task:
  pwsh -File refresh.ps1 -Install   # -Uninstall to remove
  ```

  Run `pwsh -File refresh.ps1 -Once` for a single pass. The default cadence is
  every 3 hours (`-IntervalMinutes 180`), matching the ~6×/day MODIS update rate.
  Tune with `-WindowHours` (default 72), `-Keep` (default 6 GeoJSON snapshots)
  and `-KeepCsv` (default 1). Overlapping runs are prevented by a lock file and
  `MultipleInstances IgnoreNew`.

  Each refresh also appends the snapshot's *new* detections to a deduplicated
  long-term archive (`data/fires_archive.db`, a SQLite DB built by
  `archive_fires.py`, gitignored) where every detection is stored once and
  pre-tagged with country and region. This keeps disk usage low — the redundant
  rolling snapshots (each re-stores the last 72 h) are pruned, while history for
  the `get_fire_statistics` tool lives compactly in the archive. Rebuild/backfill
  it from whatever snapshots you have with `python archive_fires.py backfill`.
- Hotspots are satellite thermal-anomaly detections, not confirmed wildfires,
  and coverage depends on satellite overpasses.
