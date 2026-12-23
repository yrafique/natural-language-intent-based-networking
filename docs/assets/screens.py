"""Take the screen-*.png pictures from the running app.

    python web.py --port 8765 &
    python docs/assets/screens.py        # needs: pip install playwright && playwright install chromium
"""
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:8765"
HERE = Path(__file__).resolve().parent
PAGES = {"intent": "/?example=16", "refused": "/?example=14", "topology": "/topology", "pipeline": "/pipeline?example=16"}

with sync_playwright() as p:
    browser = p.chromium.launch()
    for scheme in ("light", "dark"):
        page = browser.new_page(viewport={"width": 1440, "height": 900}, device_scale_factor=2, color_scheme=scheme)
        for name, path in PAGES.items():
            page.goto(BASE + path)
            page.wait_for_timeout(1500)
            page.screenshot(path=HERE / f"screen-{name}-{scheme}.png")
        phone = browser.new_page(viewport={"width": 390, "height": 844}, device_scale_factor=2, is_mobile=True, has_touch=True, color_scheme=scheme)
        phone.goto(BASE + PAGES["intent"])
        phone.wait_for_timeout(1500)
        phone.evaluate("scrollTo(0, document.querySelector('.verdict').getBoundingClientRect().top + scrollY - 20)")
        phone.wait_for_timeout(300)
        phone.screenshot(path=HERE / f"screen-phone-{scheme}.png")
    browser.close()
