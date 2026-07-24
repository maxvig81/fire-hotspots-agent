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
  const minW = full.w * 0.05, minH = full.h * 0.05;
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
  w = Math.max(full.w * 0.02, Math.min(w, full.w));
  h = Math.max(full.h * 0.02, Math.min(h, full.h));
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

  // Standalone test mode (opened directly, not embedded in a host).
  if (window.parent === window) {
    if (window.__FIRE_DATA__) renderHotspots(window.__FIRE_DATA__);
    return;
  }

  const app = new App(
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
