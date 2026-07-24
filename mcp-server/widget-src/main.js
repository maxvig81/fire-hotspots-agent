// Europe Fire Hotspots — MCP Apps View (official @modelcontextprotocol/ext-apps client).
//
// Renders an inline, pan/zoomable SVG map of European fire hotspots. The base map
// outline is bundled at build time; hotspot data arrives from the host via the MCP
// Apps `ui/notifications/tool-result` handshake (App.ontoolresult). When the tool
// supplies a `view` bbox (a country/region zoom), the map zooms to it.
import { App } from "@modelcontextprotocol/ext-apps";
import OUTLINE from "../assets/europe_outline.json";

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
}

function renderHotspots(payload) {
  curPoints = (payload && payload.points) || [];

  // Zoom: to the tool-provided view, or back to full Europe.
  serverView = payload && payload.view ? payload.view : null;
  setView(serverView ? viewBoxFromLonLat(serverView, 0.12) : { ...full });

  const old = svg.querySelector("#pts");
  if (old) old.remove();
  if (!proj) return;

  const counts = [0, 0, 0];
  const r = currentRadius().toFixed(3);
  let frag = '<g id="pts">';
  for (const p of curPoints) {
    const idx = p[2] >= 0 && p[2] <= 2 ? p[2] : 2;
    counts[idx]++;
    frag += `<circle class="hotspot" cx="${proj.x(p[0]).toFixed(3)}" cy="${proj
      .y(p[1])
      .toFixed(3)}" r="${r}" fill="${COLORS[idx]}" fill-opacity="0.85"/>`;
  }
  frag += "</g>";
  svg.insertAdjacentHTML("beforeend", frag);
  emptyEl.style.display = curPoints.length ? "none" : "flex";

  const total = payload.count != null ? payload.count : curPoints.length;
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

  const labels = payload.legend || SAT_LABELS;
  let html = "";
  for (let j = 0; j < labels.length; j++) {
    if (!counts[j] && j === 2) continue;
    html += `<span class="item"><span class="dot" style="background:${COLORS[j]};color:${COLORS[j]}"></span>${labels[j]} <b>${counts[j]}</b></span>`;
  }
  legendEl.innerHTML = html;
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
