"""Rebuild the README images from their HTML sources in docs/assets/src.

Each source uses only the brand files in docs/brand (tokens.css, the logo SVGs, the patterns
and the font files), so every word in an image is real text set in the brand fonts.

    pip install playwright
    python -m playwright install chromium
    python scripts/build-brand-assets.py            # every image
    python scripts/build-brand-assets.py banner     # only the ones whose name starts with "banner"

Set DEXRAFLOW_CHROMIUM to the path of a Chromium binary to use one already installed.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC, OUT = ROOT / "docs" / "assets" / "src", ROOT / "docs" / "assets"

# output file, source file, theme, width and height in CSS pixels, scale
IMAGES = [
    ("banner-light.png", "banner.html", "light", 1280, 480, 2),
    ("banner-dark.png", "banner.html", "dark", 1280, 480, 2),
    ("how-it-works-light.png", "diagram.html", "light", 1080, 480, 2),
    ("how-it-works-dark.png", "diagram.html", "dark", 1080, 480, 2),
    ("social-preview.png", "social-preview.html", "dark", 1280, 640, 1),
]


def build(only: list[str]) -> list[Path]:
    from playwright.sync_api import sync_playwright
    made = []
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("DEXRAFLOW_CHROMIUM") or None)
        for name, source, theme, width, height, scale in IMAGES:
            if only and not any(name.startswith(o) for o in only):
                continue
            page = browser.new_page(viewport={"width": width, "height": height}, device_scale_factor=scale)
            page.goto((SRC / source).as_uri() + ("#dark" if theme == "dark" else ""))
            page.wait_for_load_state("networkidle")
            missing = page.evaluate("""async () => {
                const faces = ['400 16px "Instrument Sans"', '600 16px "Instrument Sans"', '400 16px "JetBrains Mono"'];
                await Promise.all(faces.map(f => document.fonts.load(f)));
                await document.fonts.ready;
                return faces.filter(f => !document.fonts.check(f));
            }""")
            if missing:
                raise SystemExit(f"{source}: the brand font did not load: {missing}")
            path = OUT / name
            page.screenshot(path=str(path), clip={"x": 0, "y": 0, "width": width, "height": height})
            page.close()
            made.append(path)
        browser.close()
    return made


if __name__ == "__main__":
    for path in build(sys.argv[1:]):
        print(path.relative_to(ROOT))
