"""Render FIXVERI raster brand assets with Playwright (Chromium, headless, sync API).

Outputs:
    web/src/assets/og.png          1200x630 social preview from web/og/og.html (device scale 1, PNG, < 300 KB)
    web/src/apple-touch-icon.png   180x180 full-bleed version of the favicon design

Run from the project root:
    uv run python web/og/render.py

Standard library + Playwright only. No network access is needed: og.html references local files only.
"""

from __future__ import annotations

import base64
import struct
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

WEB = Path(__file__).resolve().parent.parent
OG_HTML = WEB / "og" / "og.html"
OG_PNG = WEB / "src" / "assets" / "og.png"
MARK_SVG = WEB / "src" / "assets" / "logo-mark.svg"
APPLE_PNG = WEB / "src" / "apple-touch-icon.png"

OG_SIZE = (1200, 630)
OG_MAX_BYTES = 300 * 1024
APPLE_SIZE = 180
MIDNIGHT_900 = "#0A1024"


def png_size(path: Path) -> tuple[int, int]:
    """Read width and height from a PNG IHDR chunk."""
    head = path.read_bytes()[:24]
    if head[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError(f"{path} is not a PNG")
    width, height = struct.unpack(">II", head[16:24])
    return width, height


def apple_icon_html() -> str:
    """The mark at 80% on a full-bleed midnight square (iOS applies its own corner mask)."""
    svg_uri = "data:image/svg+xml;base64," + base64.b64encode(MARK_SVG.read_bytes()).decode("ascii")
    mark = 144
    # The mark's visual centre sits at x=33.4 of 64, so nudge left to centre it optically.
    left = (APPLE_SIZE - mark) / 2 - (33.4 - 32) / 64 * mark
    top = (APPLE_SIZE - mark) / 2
    return (
        "<!DOCTYPE html><html><head><meta charset='utf-8'><style>"
        f"html,body{{margin:0;width:{APPLE_SIZE}px;height:{APPLE_SIZE}px;overflow:hidden;background:{MIDNIGHT_900}}}"
        f"img{{position:absolute;left:{left:.2f}px;top:{top:.2f}px;width:{mark}px;height:{mark}px}}"
        f"</style></head><body><img src='{svg_uri}' alt=''></body></html>"
    )


def main() -> int:
    failures: list[str] = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page(
                viewport={"width": OG_SIZE[0], "height": OG_SIZE[1]}, device_scale_factor=1
            )
            page.goto(OG_HTML.as_uri(), wait_until="load")
            page.evaluate("document.fonts.ready.then(() => true)")
            page.screenshot(path=str(OG_PNG), type="png", full_page=False)
            page.close()

            page = browser.new_page(
                viewport={"width": APPLE_SIZE, "height": APPLE_SIZE}, device_scale_factor=1
            )
            page.set_content(apple_icon_html(), wait_until="load")
            page.screenshot(path=str(APPLE_PNG), type="png", full_page=False)
            page.close()
        finally:
            browser.close()

    og_bytes = OG_PNG.stat().st_size
    og_dims = png_size(OG_PNG)
    apple_dims = png_size(APPLE_PNG)
    print(f"{OG_PNG.relative_to(WEB)}: {og_dims[0]}x{og_dims[1]}, {og_bytes} bytes")
    print(f"{APPLE_PNG.relative_to(WEB)}: {apple_dims[0]}x{apple_dims[1]}, {APPLE_PNG.stat().st_size} bytes")
    if og_dims != OG_SIZE:
        failures.append(f"og.png is {og_dims}, expected {OG_SIZE}")
    if og_bytes >= OG_MAX_BYTES:
        failures.append(f"og.png is {og_bytes} bytes, limit {OG_MAX_BYTES}")
    if apple_dims != (APPLE_SIZE, APPLE_SIZE):
        failures.append(f"apple-touch-icon.png is {apple_dims}, expected {APPLE_SIZE}x{APPLE_SIZE}")
    for failure in failures:
        print("FAIL:", failure, file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
