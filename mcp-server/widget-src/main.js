// Fire Hotspots Agent — MCP Apps View (official @modelcontextprotocol/ext-apps client).
//
// Renders an inline, pan/zoomable SVG world map of active fire hotspots: a density
// grid for the overview and individual points when zoomed to a region. The base map
// outline is bundled at build time; hotspot data arrives from the host via the MCP
// Apps `ui/notifications/tool-result` handshake (App.ontoolresult). When the tool
// supplies a `view` bbox (a country/region zoom), the map zooms to it.
import { App } from "@modelcontextprotocol/ext-apps";
import OUTLINE from "../assets/basemap_outline.json";
import BORDERS from "../assets/borders_outline.json";
import { createWindLayer } from "./wind.js";

const COLORS = ["#ff4d2e", "#ffb020", "#8fa3b3"]; // Terra, Aqua, Other
const SAT_LABELS = ["Terra", "Aqua", "Other"];

const svg = document.getElementById("map");
const subtitle = document.getElementById("subtitle");
const legendEl = document.getElementById("legend");
const emptyEl = document.getElementById("empty");

let proj = null; // global projection (from OUTLINE.bbox)
let full = null; // full viewBox {x,y,w,h}
let vb = null; // current viewBox {x,y,w,h}
let serverView = null; // last view provided by the tool (for reset)
let curPoints = []; // last rendered points (for radius rescale)
let app = null; // MCP Apps client (set on connect); null in standalone test mode
let windLayer = null; // animated wind particle layer (created in wireWind)

// ---- Fire-extent (EFFIS burnt-area perimeters) state ---------------------
const perim = { on: false, loading: false, bbox: null };

// ---- Radar overlay state -------------------------------------------------
const radar = {
  on: false,
  frames: [], // [{image, iso, kind}]
  idx: 0,
  timer: null,
  bbox: null, // lon/lat bbox the frames cover
  opacity: 0.6,
  loading: false,
};

// ---- Projection (equirectangular with latitude aspect correction) --------
function buildProjection(bbox) {
  const [minlon, minlat, maxlon, maxlat] = bbox;
  const midlat = (minlat + maxlat) / 2;
  const kx = Math.cos((midlat * Math.PI) / 180);
  return {
    W: (maxlon - minlon) * kx,
    H: maxlat - minlat,
    x: (lon) => (lon - minlon) * kx,
    y: (lat) => maxlat - lat,
  };
}

function clampView(v) {
  // Keep the view within the full map, preserving requested size where possible.
  const w = Math.min(v.w, full.w);
  const h = Math.min(v.h, full.h);
  const x = Math.max(0, Math.min(v.x, full.w - w));
  const y = Math.max(0, Math.min(v.y, full.h - h));
  return { x, y, w, h };
}

function applyViewBox() {
  svg.setAttribute(
    "viewBox",
    `${vb.x.toFixed(3)} ${vb.y.toFixed(3)} ${vb.w.toFixed(3)} ${vb.h.toFixed(3)}`,
  );
  rescaleRadii();
}

function setView(v) {
  vb = clampView(v);
  applyViewBox();
  if (windLayer && windLayer.isOn()) windLayer.onViewChanged();
}

// Project a lon/lat bbox into a padded viewBox rect.
function viewBoxFromLonLat(bbox, padFrac) {
  const [minlon, minlat, maxlon, maxlat] = bbox;
  const x0 = proj.x(minlon), x1 = proj.x(maxlon);
  const y0 = proj.y(maxlat), y1 = proj.y(minlat); // y flips
  let x = Math.min(x0, x1), y = Math.min(y0, y1);
  let w = Math.abs(x1 - x0), h = Math.abs(y1 - y0);
  const pad = padFrac == null ? 0.12 : padFrac;
  x -= w * pad; y -= h * pad; w *= 1 + 2 * pad; h *= 1 + 2 * pad;
  // Allow tight zoom to small regions/départements (e.g. Gironde ~2°); only a
  // very small floor to avoid a degenerate zero-size view.
  const minW = full.w * 0.004, minH = full.h * 0.004;
  if (w < minW) { x -= (minW - w) / 2; w = minW; }
  if (h < minH) { y -= (minH - h) / 2; h = minH; }
  return { x, y, w, h };
}

// Radius in current viewBox units so dots keep a stable on-screen size.
function currentRadius() {
  return Math.max(0.03, vb.w * 0.006);
}

function rescaleRadii() {
  const r = currentRadius().toFixed(3);
  const circles = svg.querySelectorAll("circle.hotspot");
  for (const c of circles) c.setAttribute("r", r);
  rescalePerimLabels();
}

function drawBaseMap() {
  if (!OUTLINE || !OUTLINE.rings) return;
  proj = buildProjection(OUTLINE.bbox);
  full = { x: 0, y: 0, w: proj.W, h: proj.H };
  vb = { ...full };
  applyViewBox();
  let paths = "";
  for (const flat of OUTLINE.rings) {
    let d = "";
    for (let i = 0; i < flat.length; i += 2) {
      d += (i === 0 ? "M" : "L") + proj.x(flat[i]).toFixed(3) + " " + proj.y(flat[i + 1]).toFixed(3);
    }
    paths += `<path class="land" d="${d}Z"/>`;
  }
  svg.insertAdjacentHTML("beforeend", paths);
  if (BORDERS && BORDERS.lines) {
    let bp = "";
    for (const flat of BORDERS.lines) {
      let d = "";
      for (let i = 0; i < flat.length; i += 2) {
        d += (i === 0 ? "M" : "L") + proj.x(flat[i]).toFixed(3) + " " + proj.y(flat[i + 1]).toFixed(3);
      }
      bp += `<path class="border" d="${d}"/>`;
    }
    svg.insertAdjacentHTML("beforeend", bp);
  }
  // Overlay groups (created once, below the hotspot/city layers which are
  // appended after them): radar raster image, then EFFIS fire-extent polygons.
  svg.insertAdjacentHTML("beforeend", '<g id="radar-layer"></g><g id="perimeters-layer"></g>');
}

// ---- Rendering: density grid (overview) or individual points (zoom) -------
const HEAT = ["#ffe08a", "#ffb020", "#ff7a1a", "#ff4d2e", "#e01e00", "#a10000"];

function heatColor(t) {
  const i = Math.max(0, Math.min(HEAT.length - 1, Math.floor(t * (HEAT.length - 1) + 1e-9)));
  return HEAT[i];
}

function clearLayers() {
  const p = svg.querySelector("#pts");
  if (p) p.remove();
  const g = svg.querySelector("#grid");
  if (g) g.remove();
  const c = svg.querySelector("#cities");
  if (c) c.remove();
}

function escapeXml(s) {
  return String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
}

function renderCities(cities) {
  if (!cities || !cities.length) return;
  const r = Math.max(0.05, vb.w * 0.005);
  const fs = Math.max(0.1, vb.w * 0.02);
  let frag = '<g id="cities">';
  for (const c of cities) {
    const cx = proj.x(c[0]), cy = proj.y(c[1]);
    const isCap = c[3] === 1;
    const rad = (isCap ? r * 1.5 : r).toFixed(3);
    frag += `<circle class="city${isCap ? " cap" : ""}" cx="${cx.toFixed(3)}" cy="${cy.toFixed(3)}" r="${rad}"/>`;
    frag += `<text class="city-label" x="${(cx + r * 1.8).toFixed(3)}" y="${(cy + fs * 0.32).toFixed(
      3,
    )}" font-size="${fs.toFixed(3)}">${escapeXml(c[2])}</text>`;
  }
  frag += "</g>";
  svg.insertAdjacentHTML("beforeend", frag);
}

function renderPoints(points, payload) {
  const counts = [0, 0, 0];
  const r = currentRadius().toFixed(3);
  let frag = '<g id="pts">';
  for (const p of points) {
    const idx = p[2] >= 0 && p[2] <= 2 ? p[2] : 2;
    counts[idx]++;
    frag += `<circle class="hotspot" cx="${proj.x(p[0]).toFixed(3)}" cy="${proj
      .y(p[1])
      .toFixed(3)}" r="${r}" fill="${COLORS[idx]}" fill-opacity="0.85"/>`;
  }
  frag += "</g>";
  svg.insertAdjacentHTML("beforeend", frag);

  const labels = payload.legend || SAT_LABELS;
  let html = "";
  for (let j = 0; j < labels.length; j++) {
    if (!counts[j] && j === 2) continue;
    html += `<span class="item"><span class="dot" style="background:${COLORS[j]};color:${COLORS[j]}"></span>${labels[j]} <b>${counts[j]}</b></span>`;
  }
  legendEl.innerHTML = html;
}

function renderGrid(grid, cell, maxCount) {
  const half = cell / 2;
  const lm = Math.log(maxCount + 1) || 1;
  let frag = '<g id="grid">';
  for (const c of grid) {
    const lon = c[0], lat = c[1], n = c[2];
    const x0 = proj.x(lon - half), x1 = proj.x(lon + half);
    const y0 = proj.y(lat + half), y1 = proj.y(lat - half);
    const x = Math.min(x0, x1), y = Math.min(y0, y1);
    const w = Math.abs(x1 - x0), h = Math.abs(y1 - y0);
    const t = Math.log(n + 1) / lm;
    frag += `<rect class="cell" x="${x.toFixed(3)}" y="${y.toFixed(3)}" width="${w.toFixed(
      3,
    )}" height="${h.toFixed(3)}" fill="${heatColor(t)}" fill-opacity="${(0.4 + 0.55 * t).toFixed(3)}"/>`;
  }
  frag += "</g>";
  svg.insertAdjacentHTML("beforeend", frag);

  let html = '<span class="item">fewer</span>';
  for (const col of HEAT) html += `<span class="dot" style="background:${col};color:${col}"></span>`;
  html += `<span class="item">more · max <b>${maxCount}</b>/cell</span>`;
  legendEl.innerHTML = html;
}

function renderHotspots(payload) {
  // Zoom: to the tool-provided view, or back to the full world.
  serverView = payload && payload.view ? payload.view : null;
  setView(serverView ? viewBoxFromLonLat(serverView, 0.12) : { ...full });

  clearLayers();
  if (!proj) return;

  const isGrid = payload && Array.isArray(payload.grid);
  curPoints = !isGrid && payload && payload.points ? payload.points : [];
  const has = isGrid ? payload.grid.length : curPoints.length;

  if (isGrid) renderGrid(payload.grid, payload.cell || 2, payload.maxCount || 1);
  else renderPoints(curPoints, payload);
  renderCities(payload && payload.cities);

  emptyEl.style.display = has ? "none" : "flex";

  const total =
    payload.total != null ? payload.total : payload.count != null ? payload.count : has;
  const parts = [`<span class="count">${total}</span> active hotspots`];
  if (payload.region_label) parts.push(payload.region_label);
  if (payload.acquired_from && payload.acquired_to) {
    let range = payload.acquired_from.slice(0, 10);
    if (payload.acquired_to.slice(0, 10) !== payload.acquired_from.slice(0, 10)) {
      range += "→" + payload.acquired_to.slice(0, 10);
    }
    parts.push(range);
  }
  subtitle.innerHTML = parts.join(" · ");

  // Radar layer availability + refresh for the new region when already active.
  const hasRadar = payload && Array.isArray(payload.weather_layers)
    && payload.weather_layers.includes("radar");
  const toggle = document.getElementById("radartoggle");
  if (toggle) toggle.style.display = hasRadar ? "" : "none";
  if (radar.on) {
    if (hasRadar) enableRadar(); // re-fetch aligned to the new view bbox
    else disableRadar();
  }

  const hasWind = payload && Array.isArray(payload.weather_layers)
    && payload.weather_layers.includes("wind");
  const wt = document.getElementById("windtoggle");
  if (wt) wt.style.display = hasWind ? "" : "none";
  if (windLayer && windLayer.isOn()) {
    if (hasWind) windLayer.refresh(); // re-fetch aligned to the new view bbox
    else windLayer.disable();
  }

  const hasPerim = payload && Array.isArray(payload.weather_layers)
    && payload.weather_layers.includes("perimeters");
  const pt = document.getElementById("perimtoggle");
  if (pt) pt.style.display = hasPerim ? "" : "none";
  if (perim.on) {
    if (hasPerim) enablePerimeters(); // re-fetch aligned to the new view bbox
    else disablePerimeters();
  }
}

// ---- Radar overlay: fetch (lazy), reproject-aligned image, animation ------
function radarBbox() {
  // Cover the tool-provided zoom region if any, else the whole world map.
  return serverView || (OUTLINE && OUTLINE.bbox) || [-180, -60, 180, 84];
}

function positionRadarImage(img, bbox) {
  const [minlon, minlat, maxlon, maxlat] = bbox;
  const x = proj.x(minlon), y = proj.y(maxlat);
  const w = proj.x(maxlon) - x, h = proj.y(minlat) - y;
  img.setAttribute("x", x.toFixed(3));
  img.setAttribute("y", y.toFixed(3));
  img.setAttribute("width", Math.max(0, w).toFixed(3));
  img.setAttribute("height", Math.max(0, h).toFixed(3));
}

function ensureRadarImage() {
  const layer = svg.querySelector("#radar-layer");
  let img = layer && layer.querySelector("image");
  if (!img && layer) {
    img = document.createElementNS("http://www.w3.org/2000/svg", "image");
    img.setAttribute("class", "radar-img");
    img.setAttribute("preserveAspectRatio", "none");
    layer.appendChild(img);
  }
  return img;
}

function showRadarFrame(i) {
  if (!radar.frames.length) return;
  radar.idx = ((i % radar.frames.length) + radar.frames.length) % radar.frames.length;
  const f = radar.frames[radar.idx];
  const img = ensureRadarImage();
  if (!img) return;
  positionRadarImage(img, radar.bbox);
  img.setAttribute("href", f.image);
  img.setAttributeNS("http://www.w3.org/1999/xlink", "xlink:href", f.image);
  img.setAttribute("opacity", radar.opacity.toFixed(2));
  const t = document.getElementById("radartime");
  if (t) {
    const hhmm = f.iso.slice(11, 16);
    const tag = f.kind === "nowcast" ? ' <span class="kind">+nowcast</span>' : "";
    t.innerHTML = `${hhmm} UTC${tag}`;
  }
}

function startRadarAnim() {
  stopRadarAnim();
  const btn = document.getElementById("radarplay");
  if (btn) btn.textContent = "⏸";
  radar.timer = setInterval(() => showRadarFrame(radar.idx + 1), 600);
}

function stopRadarAnim() {
  if (radar.timer) { clearInterval(radar.timer); radar.timer = null; }
  const btn = document.getElementById("radarplay");
  if (btn) btn.textContent = "▶";
}

function clearRadar() {
  stopRadarAnim();
  const layer = svg.querySelector("#radar-layer");
  if (layer) layer.innerHTML = "";
  radar.frames = [];
}

function extractManifest(result) {
  if (!result) return null;
  if (result.structuredContent) return result.structuredContent;
  const content = result.content;
  if (content && content.length) {
    for (const c of content) {
      if (c.type === "text") {
        try { return JSON.parse(c.text); } catch (e) { /* ignore */ }
      }
    }
  }
  return null;
}

// Reject a pending fetch after `ms` so a stalled overlay request (e.g. a
// throttled upstream service) never leaves a toggle stuck on its loading state.
function withTimeout(promise, ms) {
  let t;
  const timer = new Promise((_, reject) => {
    t = setTimeout(() => reject(new Error("overlay request timed out")), ms);
  });
  return Promise.race([promise, timer]).finally(() => clearTimeout(t));
}

async function fetchRadar(bbox) {
  // Prefer the MCP host round-trip (works inside Copilot's sandbox); fall back
  // to the server's /radar endpoint when opened standalone for local testing.
  const call = (app && typeof app.callServerTool === "function")
    ? app.callServerTool({ name: "get_weather_radar", arguments: { bbox } }).then(extractManifest)
    : fetch(`/radar${bbox ? `?bbox=${bbox.join(",")}` : ""}`).then((r) => r.json());
  return withTimeout(call, 45000);
}

async function enableRadar() {
  if (radar.loading) return;
  radar.loading = true;
  if (windLayer && windLayer.isOn()) windLayer.disable(); // layers are mutually exclusive
  const toggle = document.getElementById("radartoggle");
  if (toggle) toggle.textContent = "⏳";
  try {
    const bbox = radarBbox();
    const manifest = await fetchRadar(bbox);
    if (!manifest || !manifest.frames || !manifest.frames.length) {
      radar.on = false;
      if (toggle) { toggle.textContent = "🌧"; toggle.classList.remove("active"); }
      const t = document.getElementById("radartime");
      if (t) t.textContent = "no radar";
      document.getElementById("radarbar").classList.add("on");
      return;
    }
    radar.frames = manifest.frames;
    radar.bbox = manifest.bbox || bbox;
    radar.idx = radar.frames.length - 1; // start at the most recent frame
    radar.on = true;
    document.getElementById("radarbar").classList.add("on");
    const hint = document.getElementById("hint");
    if (hint) hint.style.display = "none";
    if (toggle) { toggle.textContent = "🌧"; toggle.classList.add("active"); }
    showRadarFrame(radar.idx);
    startRadarAnim();
  } catch (err) {
    console.error("[fire-widget] radar fetch failed:", err);
    radar.on = false;
    if (toggle) { toggle.textContent = "🌧"; toggle.classList.remove("active"); }
  } finally {
    radar.loading = false;
  }
}

function disableRadar() {
  radar.on = false;
  clearRadar();
  const toggle = document.getElementById("radartoggle");
  if (toggle) toggle.classList.remove("active");
  document.getElementById("radarbar").classList.remove("on");
  const hint = document.getElementById("hint");
  if (hint) hint.style.display = "";
}

function wireRadar(available) {
  const toggle = document.getElementById("radartoggle");
  if (!toggle) return;
  toggle.style.display = available ? "" : "none";
  toggle.addEventListener("click", () => {
    if (radar.on || radar.loading) disableRadar();
    else enableRadar();
  });
  const play = document.getElementById("radarplay");
  if (play) play.addEventListener("click", () => {
    if (radar.timer) stopRadarAnim();
    else startRadarAnim();
  });
  const op = document.getElementById("radaropacity");
  if (op) op.addEventListener("input", () => {
    radar.opacity = Math.max(0.1, Math.min(1, op.value / 100));
    const img = svg.querySelector("#radar-layer image");
    if (img) img.setAttribute("opacity", radar.opacity.toFixed(2));
  });
}

// ---- Wind overlay: lazy fetch + particle animation (see wind.js) ----------
async function fetchWind(bbox) {
  const call = (app && typeof app.callServerTool === "function")
    ? app.callServerTool({ name: "get_wind_field", arguments: { bbox } }).then(extractManifest)
    : fetch(`/wind${bbox ? `?bbox=${bbox.join(",")}` : ""}`).then((r) => r.json());
  return withTimeout(call, 30000);
}

function wireWind(available) {
  const toggle = document.getElementById("windtoggle");
  if (!toggle) return;
  toggle.style.display = available ? "" : "none";
  windLayer = createWindLayer({
    mapbox: document.getElementById("mapbox"),
    getProj: () => proj,
    getVb: () => vb,
    getFull: () => full,
    getServerView: () => serverView,
    worldBbox: (OUTLINE && OUTLINE.bbox) || [-180, -60, 180, 84],
    fetchWind,
    ui: {
      toggle,
      bar: document.getElementById("windbar"),
      time: document.getElementById("windtime"),
      attr: document.getElementById("windattr"),
    },
  });
  toggle.addEventListener("click", () => {
    // Radar and wind are mutually exclusive (their time windows differ), so
    // turning wind on first switches the radar layer off.
    if (!windLayer.isOn() && !windLayer.isBusy()) disableRadar();
    windLayer.toggle();
  });
  const play = document.getElementById("windplay");
  if (play) play.addEventListener("click", () => {
    const running = windLayer.togglePlay();
    play.textContent = running ? "⏸" : "▶";
  });
  const op = document.getElementById("windopacity");
  if (op) op.addEventListener("input", () => windLayer.setOpacity(op.value / 100));
}

// ---- Fire-extent layer: EFFIS burnt-area perimeters (native SVG paths) -----
async function fetchPerimeters(bbox) {
  const call = (app && typeof app.callServerTool === "function")
    ? app.callServerTool({ name: "get_fire_perimeters", arguments: { bbox } }).then(extractManifest)
    : fetch(`/perimeters${bbox ? `?bbox=${bbox.join(",")}` : ""}`).then((r) => r.json());
  return withTimeout(call, 25000);
}

function ringCentroid(ring) {
  // Area-weighted polygon centroid (ring is a flat [lon,lat,...] list).
  let a = 0, cx = 0, cy = 0;
  const n = ring.length / 2;
  for (let i = 0; i < n; i++) {
    const x1 = ring[2 * i], y1 = ring[2 * i + 1];
    const j = (i + 1) % n;
    const x2 = ring[2 * j], y2 = ring[2 * j + 1];
    const cr = x1 * y2 - x2 * y1;
    a += cr; cx += (x1 + x2) * cr; cy += (y1 + y2) * cr;
  }
  if (Math.abs(a) < 1e-12) { // degenerate: fall back to mean
    let mx = 0, my = 0;
    for (let i = 0; i < n; i++) { mx += ring[2 * i]; my += ring[2 * i + 1]; }
    return [mx / n, my / n];
  }
  a *= 0.5;
  return [cx / (6 * a), cy / (6 * a)];
}

function fmtHa(v) {
  if (v == null) return "";
  if (v >= 10000) return `${Math.round(v / 100) / 10}k ha`;
  if (v >= 1000) return `${Math.round(v)} ha`;
  return `${Math.round(v * 10) / 10} ha`;
}

function perimLabelFont() {
  return Math.max(0.12, vb.w * 0.022);
}

function renderPerimeters(manifest) {
  const layer = svg.querySelector("#perimeters-layer");
  if (!layer || !proj) return;
  const feats = (manifest && manifest.features) || [];
  const fs = perimLabelFont();
  let frag = "";
  let labels = "";
  for (const f of feats) {
    let d = "";
    let biggest = null;
    for (const ring of f.rings) {
      for (let i = 0; i < ring.length; i += 2) {
        d += (i === 0 ? "M" : "L") + proj.x(ring[i]).toFixed(3) + " " + proj.y(ring[i + 1]).toFixed(3);
      }
      d += "Z";
      if (!biggest || ring.length > biggest.length) biggest = ring;
    }
    if (!d) continue;
    const tip = [f.area_ha != null ? `≈${f.area_ha} ha` : null,
      f.count ? `${f.count} detections` : null,
      f.firedate ? String(f.firedate).slice(0, 10) : null].filter(Boolean).join(" · ");
    frag += `<path class="perimeter" fill-rule="evenodd" d="${d}"><title>${escapeXml(tip || "Fire area")}</title></path>`;
    if (biggest && f.area_ha != null) {
      const [clon, clat] = ringCentroid(biggest);
      const lx = proj.x(clon).toFixed(3), ly = proj.y(clat).toFixed(3);
      labels += `<text class="perim-label" x="${lx}" y="${ly}" font-size="${fs.toFixed(3)}" `
        + `text-anchor="middle" dominant-baseline="central">${escapeXml(fmtHa(f.area_ha))}</text>`;
    }
  }
  layer.innerHTML = frag + labels;
}

function rescalePerimLabels() {
  const fs = perimLabelFont().toFixed(3);
  for (const t of svg.querySelectorAll("#perimeters-layer text.perim-label")) {
    t.setAttribute("font-size", fs);
  }
}

async function enablePerimeters() {
  if (perim.loading) return;
  perim.loading = true;
  const toggle = document.getElementById("perimtoggle");
  if (toggle) toggle.textContent = "⏳";
  try {
    const bbox = serverView || (OUTLINE && OUTLINE.bbox) || [-180, -60, 180, 84];
    const manifest = await fetchPerimeters(bbox);
    perim.on = true;
    perim.bbox = (manifest && manifest.bbox) || bbox;
    renderPerimeters(manifest);
    svg.classList.add("perim-active"); // hide hotspots/grid/cities to emphasize the fire area
    document.getElementById("perimbar").classList.add("on");
    const label = document.getElementById("perimtime");
    if (label) {
      if (manifest && manifest.available === false) label.textContent = "unavailable";
      else if (manifest && manifest.count) label.textContent = `${manifest.count} zone(s) · ≈${manifest.total_area_ha} ha`;
      else label.textContent = "no fires here";
    }
    if (toggle) { toggle.textContent = "🟧"; toggle.classList.add("active"); }
  } catch (err) {
    console.error("[fire-widget] perimeters fetch failed:", err);
    perim.on = false;
    const label = document.getElementById("perimtime");
    if (label) label.textContent = "unavailable";
    document.getElementById("perimbar").classList.add("on");
    if (toggle) { toggle.textContent = "🟧"; toggle.classList.remove("active"); }
  } finally {
    perim.loading = false;
  }
}

function disablePerimeters() {
  perim.on = false;
  svg.classList.remove("perim-active"); // restore the hotspots
  const layer = svg.querySelector("#perimeters-layer");
  if (layer) layer.innerHTML = "";
  const toggle = document.getElementById("perimtoggle");
  if (toggle) toggle.classList.remove("active");
  document.getElementById("perimbar").classList.remove("on");
}

function wirePerimeters(available) {
  const toggle = document.getElementById("perimtoggle");
  if (!toggle) return;
  toggle.style.display = available ? "" : "none";
  toggle.addEventListener("click", () => {
    if (perim.on || perim.loading) disablePerimeters();
    else enablePerimeters();
  });
}

// ---- Interaction: wheel zoom, drag pan, buttons ---------------------------
function clientToView(evt) {
  const rect = svg.getBoundingClientRect();
  // account for preserveAspectRatio "meet" letterboxing
  const scale = Math.min(rect.width / vb.w, rect.height / vb.h);
  const drawnW = vb.w * scale, drawnH = vb.h * scale;
  const offX = (rect.width - drawnW) / 2, offY = (rect.height - drawnH) / 2;
  const px = evt.clientX - rect.left - offX;
  const py = evt.clientY - rect.top - offY;
  return { x: vb.x + px / scale, y: vb.y + py / scale };
}

function zoomAt(factor, cx, cy) {
  let w = vb.w * factor, h = vb.h * factor;
  // Deep max zoom (~0.7° across) so the +/- buttons and wheel can zoom in close.
  w = Math.max(full.w * 0.002, Math.min(w, full.w));
  h = Math.max(full.h * 0.002, Math.min(h, full.h));
  const x = cx - ((cx - vb.x) * w) / vb.w;
  const y = cy - ((cy - vb.y) * h) / vb.h;
  setView({ x, y, w, h });
}

function wireInteraction() {
  svg.addEventListener(
    "wheel",
    (e) => {
      e.preventDefault();
      const p = clientToView(e);
      zoomAt(e.deltaY > 0 ? 1.15 : 1 / 1.15, p.x, p.y);
    },
    { passive: false },
  );

  let dragging = false;
  let last = null;
  svg.addEventListener("pointerdown", (e) => {
    dragging = true;
    last = clientToView(e);
    svg.classList.add("grabbing");
    try { svg.setPointerCapture(e.pointerId); } catch (err) { /* ignore */ }
  });
  svg.addEventListener("pointermove", (e) => {
    if (!dragging) return;
    const p = clientToView(e);
    setView({ x: vb.x - (p.x - last.x), y: vb.y - (p.y - last.y), w: vb.w, h: vb.h });
    last = clientToView(e);
  });
  const endDrag = (e) => {
    dragging = false;
    svg.classList.remove("grabbing");
    try {
      if (e && e.pointerId != null && svg.hasPointerCapture && svg.hasPointerCapture(e.pointerId)) {
        svg.releasePointerCapture(e.pointerId);
      }
    } catch (err) { /* ignore */ }
  };
  svg.addEventListener("pointerup", endDrag);
  svg.addEventListener("pointercancel", endDrag);

  const center = () => ({ x: vb.x + vb.w / 2, y: vb.y + vb.h / 2 });
  document.getElementById("zoomin").addEventListener("click", () => {
    const c = center();
    zoomAt(1 / 1.4, c.x, c.y);
  });
  document.getElementById("zoomout").addEventListener("click", () => {
    const c = center();
    zoomAt(1.4, c.x, c.y);
  });
  document.getElementById("reset").addEventListener("click", () => {
    setView(serverView ? viewBoxFromLonLat(serverView, 0.12) : { ...full });
  });
}

function applyTheme(ctx) {
  if (!ctx) return;
  const vars = ctx.styles && ctx.styles.variables;
  if (vars) {
    for (const k in vars) {
      if (vars[k] != null) document.documentElement.style.setProperty(k, vars[k]);
    }
  }
  if (ctx.theme === "light") {
    const root = document.documentElement.style;
    root.setProperty("--sea", "#dbe7f1");
    root.setProperty("--land", "#eef3f7");
    root.setProperty("--land-stroke", "#b6c6d4");
    if (!(ctx.styles && ctx.styles.variables)) {
      root.setProperty("--color-text-primary", "#16202b");
      root.setProperty("--color-text-secondary", "#5a6b7b");
      root.setProperty("--color-background-primary", "#ffffff");
    }
  }
}

function extractPayload(params) {
  if (!params) return null;
  if (params.structuredContent) return params.structuredContent;
  const content = params.content;
  if (content && content.length) {
    for (const c of content) {
      if (c.type === "text") {
        try {
          return JSON.parse(c.text);
        } catch (e) {
          /* ignore */
        }
      }
    }
  }
  return null;
}

// ---- boot ----------------------------------------------------------------
(async function () {
  drawBaseMap();
  wireInteraction();
  wireRadar(true);
  wireWind(true);
  wirePerimeters(true);

  // Standalone test mode (opened directly, not embedded in a host).
  if (window.parent === window) {
    if (window.__FIRE_DATA__) renderHotspots(window.__FIRE_DATA__);
    return;
  }

  app = new App(
    { name: "europe-fire-hotspots-view", version: "1.0.0" },
    {},
    { autoResize: true },
  );
  app.ontoolresult = (params) => {
    const payload = extractPayload(params);
    if (payload) renderHotspots(payload);
  };
  app.onhostcontextchanged = (ctx) => applyTheme(ctx);

  try {
    await app.connect();
    applyTheme(app.getHostContext());
  } catch (err) {
    console.error("[fire-widget] connect failed:", err);
    if (window.__FIRE_DATA__) renderHotspots(window.__FIRE_DATA__);
  }
})();
