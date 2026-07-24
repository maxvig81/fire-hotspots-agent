"""Headless render check for the widget test files (diagnostics)."""
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
FILES = ["standalone.html", "preview.html"]


def main() -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch()
        for name in FILES:
            page = browser.new_page(viewport={"width": 900, "height": 600})
            errors = []
            page.on("console", lambda m: errors.append(f"console.{m.type}: {m.text}"))
            page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
            url = (HERE / "assets" / name).as_uri()
            page.goto(url)
            page.wait_for_timeout(1500)
            shot = HERE / "assets" / (name.replace(".html", ".png"))
            page.screenshot(path=str(shot))
            # count rendered SVG elements as a sanity check
            land = page.eval_on_selector_all("path.land", "els => els.length")
            dots = page.eval_on_selector_all("circle.hotspot", "els => els.length")
            sub = page.eval_on_selector("#subtitle", "el => el.textContent")
            print(f"[{name}] land_paths={land} hotspots={dots} subtitle={sub!r}")
            for e in errors:
                print(f"   {e}")
            page.close()
        browser.close()


if __name__ == "__main__":
    main()
