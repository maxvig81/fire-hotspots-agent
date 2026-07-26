// Animated wind layer: speed-coloured flowing particles on a <canvas> overlaid
// on the SVG map. The wind field (u/v grid per hourly frame) is fetched lazily
// from the get_wind_field tool; particles are advected in lon/lat and projected
// to screen each frame using the map's live projection + viewBox, so the layer
// tracks pan/zoom automatically. Wind data by Open-Meteo.com.

const FRAME_MS = 1800; // time each hourly frame is shown (with tweening)
const LIFE = 110; // particle lifespan in animation ticks
const SPEED = 0.016; // advection factor (deg per m/s per ~60fps tick, at full zoom)
const FADE = 0.10; // trail fade per tick

// Speed (m/s) -> colour ramp.
const RAMP = [
  [0, [69, 117, 180]],
  [4, [116, 173, 209]],
  [8, [171, 217, 233]],
  [12, [224, 243, 168]],
  [16, [254, 224, 139]],
  [20, [253, 174, 97]],
  [26, [244, 109, 67]],
  [34, [213, 62, 79]],
];

function windColor(s) {
  let a = RAMP[0], b = RAMP[RAMP.length - 1];
  for (let i = 0; i < RAMP.length - 1; i++) {
    if (s >= RAMP[i][0] && s <= RAMP[i + 1][0]) { a = RAMP[i]; b = RAMP[i + 1]; break; }
    if (s > RAMP[RAMP.length - 1][0]) { a = b = RAMP[RAMP.length - 1]; break; }
  }
  const t = b[0] === a[0] ? 0 : (s - a[0]) / (b[0] - a[0]);
  const c = a[1].map((v, k) => Math.round(v + (b[1][k] - v) * t));
  return `rgb(${c[0]},${c[1]},${c[2]})`;
}

export function createWindLayer(opts) {
  const { mapbox, getProj, getVb, getFull, getServerView, worldBbox, fetchWind, ui } = opts;

  const canvas = document.createElement("canvas");
  canvas.id = "wind-canvas";
  canvas.style.cssText =
    "position:absolute;inset:0;width:100%;height:100%;pointer-events:none;display:none;";
  mapbox.insertBefore(canvas, mapbox.firstChild);
  const ctx = canvas.getContext("2d");

  let W = null; // manifest
  let particles = [];
  let running = false;
  let raf = 0;
  let tPos = 0; // float frame index
  let last = 0;
  let cssW = 0, cssH = 0, dpr = 1;
  let opacity = 0.9;
  let busy = false;

  function resize() {
    const r = mapbox.getBoundingClientRect();
    cssW = Math.max(1, Math.round(r.width));
    cssH = Math.max(1, Math.round(r.height));
    dpr = Math.min(2, window.devicePixelRatio || 1);
    canvas.width = cssW * dpr;
    canvas.height = cssH * dpr;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }

  function lonLatToXY(lon, lat) {
    const proj = getProj(), vb = getVb();
    const scale = Math.min(cssW / vb.w, cssH / vb.h);
    const offX = (cssW - vb.w * scale) / 2, offY = (cssH - vb.h * scale) / 2;
    return [offX + (proj.x(lon) - vb.x) * scale, offY + (proj.y(lat) - vb.y) * scale];
  }

  function sample(lon, lat, fi) {
    const { lon0, lat0, dlon, dlat, nx, ny, frames } = W;
    const gi = dlon ? (lon - lon0) / dlon : 0;
    const gj = dlat ? (lat - lat0) / dlat : 0;
    if (gi < 0 || gi > nx - 1 || gj < 0 || gj > ny - 1) return null;
    const i0 = Math.floor(gi), j0 = Math.floor(gj);
    const i1 = Math.min(i0 + 1, nx - 1), j1 = Math.min(j0 + 1, ny - 1);
    const fx = gi - i0, fy = gj - j0;
    const k0 = Math.floor(fi), k1 = Math.min(k0 + 1, frames.length - 1), ft = fi - k0;
    const f0 = frames[k0], f1 = frames[k1];
    const bil = (fr, comp) => {
      const a = fr[comp][j0 * nx + i0], b = fr[comp][j0 * nx + i1];
      const c = fr[comp][j1 * nx + i0], d = fr[comp][j1 * nx + i1];
      return (a * (1 - fx) + b * fx) * (1 - fy) + (c * (1 - fx) + d * fx) * fy;
    };
    const u = bil(f0, "u") * (1 - ft) + bil(f1, "u") * ft;
    const v = bil(f0, "v") * (1 - ft) + bil(f1, "v") * ft;
    return [u, v];
  }

  function seed(p) {
    const [minlon, minlat, maxlon, maxlat] = W.bbox;
    p.lon = minlon + Math.random() * (maxlon - minlon);
    p.lat = minlat + Math.random() * (maxlat - minlat);
    p.age = Math.floor(Math.random() * LIFE);
  }

  function initParticles() {
    const n = Math.max(400, Math.min(2600, Math.round((cssW * cssH) / 380)));
    particles = new Array(n);
    for (let i = 0; i < n; i++) { particles[i] = {}; seed(particles[i]); }
  }

  function tick(now) {
    if (!running) return;
    const dt = last ? Math.min(60, now - last) : 16.7;
    last = now;

    const nframes = W.frames.length;
    if (nframes > 1) {
      tPos += (dt / FRAME_MS);
      if (tPos >= nframes - 1) tPos -= (nframes - 1);
    } else tPos = 0;
    if (ui && ui.time) {
      const idx = Math.round(tPos);
      const t = (W.times[idx] || "").slice(11, 16);
      ui.time.textContent = `${t} UTC`;
    }

    // fade previous trails toward transparent
    ctx.globalCompositeOperation = "destination-out";
    ctx.fillStyle = `rgba(0,0,0,${FADE})`;
    ctx.fillRect(0, 0, cssW, cssH);
    ctx.globalCompositeOperation = "source-over";

    const vb = getVb(), full = getFull();
    const zoomK = vb.w / full.w;
    const step = (dt / 16.7);
    ctx.lineWidth = 1.25;
    ctx.globalAlpha = opacity;

    for (const p of particles) {
      const s = sample(p.lon, p.lat, tPos);
      if (!s) { seed(p); continue; }
      const [u, v] = s;
      const spd = Math.hypot(u, v);
      const f = SPEED * zoomK * step;
      const nlon = p.lon + (u * f) / Math.max(0.25, Math.cos((p.lat * Math.PI) / 180));
      const nlat = p.lat + v * f;

      const [x0, y0] = lonLatToXY(p.lon, p.lat);
      const [x1, y1] = lonLatToXY(nlon, nlat);
      if (x1 >= 0 && x1 <= cssW && y1 >= 0 && y1 <= cssH) {
        ctx.strokeStyle = windColor(spd);
        ctx.beginPath();
        ctx.moveTo(x0, y0);
        ctx.lineTo(x1, y1);
        ctx.stroke();
      }
      p.lon = nlon; p.lat = nlat;
      if (++p.age > LIFE) seed(p);
    }
    ctx.globalAlpha = 1;
    raf = requestAnimationFrame(tick);
  }

  function start() {
    if (running) return;
    running = true; last = 0;
    raf = requestAnimationFrame(tick);
  }
  function stop() {
    running = false;
    if (raf) cancelAnimationFrame(raf);
    raf = 0;
  }

  function clearCanvas() {
    ctx.save();
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    ctx.restore();
  }

  const api = {
    isOn: () => canvas.style.display !== "none",
    isBusy: () => busy,
    setOpacity(v) { opacity = Math.max(0.1, Math.min(1, v)); },
    onViewChanged() { if (api.isOn()) clearCanvas(); },
    async enable() {
      if (busy) return;
      busy = true;
      if (ui && ui.toggle) ui.toggle.textContent = "⏳";
      try {
        const bbox = getServerView() || worldBbox;
        const manifest = await fetchWind(bbox);
        if (!manifest || !manifest.frames || !manifest.frames.length) {
          if (ui && ui.time) ui.time.textContent = "no wind";
          if (ui && ui.bar) ui.bar.classList.add("on");
          if (ui && ui.toggle) ui.toggle.textContent = "🌬";
          return;
        }
        W = manifest;
        tPos = 0;
        resize();
        initParticles();
        clearCanvas();
        canvas.style.display = "";
        if (ui && ui.bar) ui.bar.classList.add("on");
        if (ui && ui.toggle) { ui.toggle.textContent = "🌬"; ui.toggle.classList.add("active"); }
        if (ui && ui.attr) ui.attr.textContent = manifest.attribution || "Open-Meteo";
        start();
      } catch (err) {
        console.error("[fire-widget] wind fetch failed:", err);
        if (ui && ui.toggle) { ui.toggle.textContent = "🌬"; ui.toggle.classList.remove("active"); }
      } finally {
        busy = false;
      }
    },
    disable() {
      stop();
      clearCanvas();
      canvas.style.display = "none";
      if (ui && ui.toggle) ui.toggle.classList.remove("active");
      if (ui && ui.bar) ui.bar.classList.remove("on");
    },
    toggle() { if (api.isOn() || busy) api.disable(); else api.enable(); },
    async refresh() { if (api.isOn()) { api.disable(); await api.enable(); } },
    togglePlay() { if (running) stop(); else start(); return running; },
  };

  if (typeof ResizeObserver !== "undefined") {
    new ResizeObserver(() => { if (api.isOn()) { resize(); clearCanvas(); } }).observe(mapbox);
  }
  return api;
}
