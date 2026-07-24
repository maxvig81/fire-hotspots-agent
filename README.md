# Europe Fire Hotspots

A Microsoft 365 Copilot **declarative agent** that visualizes active wildfire
hotspots across the European landmass, with an interactive, pan/zoomable map
widget. Data comes from the EFFIS / GWIS MODIS active-fire product (satellites
Terra and Aqua) and is served to Copilot through an MCP (Model Context Protocol)
**app server**.

Ask the agent things like:

- *"Show me the interactive map zoomed to southwest France"*
- *"How many active fire hotspots are there, by satellite and date?"*
- *"Zoom the map to Sicily"* / *"…to the Iberian peninsula"*
- *"List the hotspots detected on 2026-07-23 with their coordinates"*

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
    ├── extract_fires_europe.py
    ├── ne_countries.geojson
    └── fires_europe_*.geojson / .csv
```

## How it fits together

```
data/extract_fires_europe.py ──► fires_europe_*.geojson
                                        │
                                        ▼
mcp-server (streamable HTTP)  ──► tools: get_fire_summary, list_fire_hotspots, show_fire_map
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

- The dataset here is a static snapshot. Re-run `data/extract_fires_europe.py`
  to refresh it, then restart the server.
- Hotspots are satellite thermal-anomaly detections, not confirmed wildfires,
  and coverage depends on satellite overpasses.
