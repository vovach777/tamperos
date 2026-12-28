"""hxshot — look at what you built: render a page or local HTML in headless Chromium and save a PNG.

Needs the harness to run with allow_browser=true. One-time setup inside the session venv:

    from hxshot import ensure, shot
    ensure()                                    # pip install playwright + playwright install chromium
    shot("chart.html")                          # -> ./preview.png (shown to you at the next step)
    shot("https://example.com", out="full.png", full_page=True)
    shot("ui.html", clip=(0, 0, 400, 300), scale=2)   # zoom into a region at capture time

The harness shows previews small (long side <= 768 px); keep the full-size file and use
hximg.crop(...) to look closer at a detail.
"""
from __future__ import annotations

import os

__all__ = ["ensure", "shot"]


def ensure(quiet=True):
    """Make sure a browser is there (installs Playwright, and Chromium if the machine has none). Safe to call again."""
    import hxpage
    hxpage._install()
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        hxpage._launch(p).close()
    print("browser ready")


def shot(target, out="preview.png", width=1024, height=768, full_page=False, clip=None, scale=1,
         wait_ms=300):
    """Screenshot a URL or a workspace HTML file into a PNG (default ./preview.png)."""
    import hxpage
    hxpage._install()
    from playwright.sync_api import sync_playwright
    srv = None
    if target.startswith(("http://", "https://")):
        url = target
    else:
        rel = hxpage._local(target)
        srv, base = hxpage._serve()
        url = base + rel
    with sync_playwright() as p:
        b = hxpage._launch(p)
        try:
            page = b.new_page(viewport={"width": width, "height": height}, device_scale_factor=scale)
            page.goto(url, wait_until="load", timeout=30000)
            if wait_ms:
                page.wait_for_timeout(wait_ms)
            kw = {"path": out, "type": "png", "full_page": full_page}
            if clip:
                x, y, w, h = clip
                kw["clip"] = {"x": x, "y": y, "width": w, "height": h}
                kw.pop("full_page")
            page.screenshot(**kw)
            title = page.title()
        finally:
            b.close()
            if srv is not None:
                srv.shutdown()
                srv.server_close()
    size = os.path.getsize(out)
    print(f"shot {target} -> {out} ({size} B), title={title[:60]!r}")
    return out
