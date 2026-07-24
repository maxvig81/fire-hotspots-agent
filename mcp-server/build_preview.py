"""Build a standalone browser preview of the map widget.

Emits ``assets/preview.html`` — a tiny *host harness* that embeds the real
widget in a sandboxed iframe and replays the MCP Apps postMessage handshake
(``ui/initialize`` -> ``ui/notifications/initialized`` -> tool-result) with
real hotspot data. Open it in any browser to see exactly what Copilot renders.
"""
import json
from pathlib import Path

from server import widget_html
from fire_data import get_data

HERE = Path(__file__).resolve().parent


def main() -> None:
    data = get_data()
    feats = data.query()
    summary = data.summary(feats)
    payload = data.points_payload(feats)
    payload["acquired_from"] = summary["acquired_from"]
    payload["acquired_to"] = summary["acquired_to"]
    payload["by_satellite"] = summary["by_satellite"]
    payload["bbox"] = summary["bbox"]

    widget = widget_html()
    host = """<!doctype html>
<html><head><meta charset="utf-8"><title>Fire widget preview (host harness)</title>
<style>html,body{margin:0;height:100%;background:#060c14}
#frame{border:0;width:100%;height:100vh}</style></head>
<body>
<iframe id="frame" sandbox="allow-scripts"></iframe>
<script>
const PAYLOAD = __PAYLOAD__;
const WIDGET = __WIDGET__;
const frame = document.getElementById("frame");
frame.srcdoc = WIDGET;
window.addEventListener("message", (e) => {
  const m = e.data; if (!m || m.jsonrpc !== "2.0") return;
  const win = frame.contentWindow;
  if (m.method === "ui/initialize") {
    win.postMessage({ jsonrpc:"2.0", id:m.id, result:{
      protocolVersion:"2026-01-26", hostInfo:{name:"preview-harness",version:"1.0.0"},
      hostCapabilities:{}, hostContext:{ theme:"dark", displayMode:"inline",
        containerDimensions:{ maxHeight:640 } } } }, "*");
  } else if (m.method === "ui/notifications/initialized") {
    win.postMessage({ jsonrpc:"2.0", method:"ui/notifications/tool-result",
      params:{ structuredContent: PAYLOAD, content:[], isError:false } }, "*");
  }
});
</script></body></html>
"""
    host = host.replace("__PAYLOAD__", json.dumps(payload, separators=(",", ":")))
    # Escape </script> etc. so the widget HTML (assigned to a JS string inside the
    # harness <script>) doesn't prematurely close the harness script tag.
    widget_literal = json.dumps(widget).replace("</", "<\\/")
    host = host.replace("__WIDGET__", widget_literal)
    out = HERE / "assets" / "preview.html"
    out.write_text(host, encoding="utf-8")
    print(f"Wrote {out} ({out.stat().st_size/1024:.1f} KB) — open it in a browser.")


if __name__ == "__main__":
    main()
