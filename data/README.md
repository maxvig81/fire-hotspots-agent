# data

Input data for the Europe Fire Hotspots agent.

| File | Description |
|------|-------------|
| `extract_fires_europe.py` | Fetches EFFIS/GWIS MODIS active-fire hotspots for the European landmass and writes `fires_europe_<start>_<end>.geojson` / `.csv` into this folder. |
| `ne_countries.geojson` | Natural Earth country polygons. Used by the extractor (point-in-Europe clipping) and by the MCP server (`geo.py` country bounding boxes, `build_outline.py` base map). |
| `fires_europe_*.geojson` / `.csv` | The extracted hotspot dataset the MCP server serves. The server loads the most recent `fires_europe_*.geojson`. |

## Refresh the dataset

```powershell
python extract_fires_europe.py
```

Adjust the `START` / `END` window and the European bounding box near the top of
`extract_fires_europe.py` as needed. After refreshing, restart the MCP server so
it picks up the new file (it auto-loads the most recent `fires_europe_*.geojson`).

The MCP server finds this folder via `../data` by default; override with the
`FIRE_DATA_DIR` (directory) or `FIRE_DATA_PATH` (exact file) environment
variables.
