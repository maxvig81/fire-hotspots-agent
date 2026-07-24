from pathlib import Path
from playwright.sync_api import sync_playwright
HERE = Path(__file__).resolve().parent
with sync_playwright() as p:
    b = p.chromium.launch()
    page = b.new_page(viewport={"width": 900, "height": 600})
    msgs = []
    page.on("console", lambda m: msgs.append(f"console.{m.type}: {m.text}"))
    page.on("pageerror", lambda e: msgs.append(f"PAGEERROR: {e}"))
    page.goto((HERE / "assets" / "preview.html").as_uri())
    page.wait_for_timeout(2000)
    for fr in page.frames:
        if fr == page.main_frame:
            continue
        land = fr.eval_on_selector_all("path.land", "e=>e.length")
        dots = fr.eval_on_selector_all("circle.hotspot", "e=>e.length")
        sub = fr.eval_on_selector("#subtitle", "e=>e.textContent")
        print(f"BRIDGE iframe: land={land} hotspots={dots} subtitle={sub!r}")
    page.screenshot(path=str(HERE / "assets" / "preview.png"))
    for m in msgs[:20]:
        print("  ", m[:200])
    b.close()
