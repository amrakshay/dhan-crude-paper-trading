"""Takes the guide's pictures from the made-up market. Needs playwright and Chrome.

  python tests/demo.py            in one terminal, then in another:
  python handover/shots.py
"""
import base64
import json
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

OUT = Path(__file__).resolve().parent / "pictures"
URL = "http://127.0.0.1:8499"
part = lambda x: base64.urlsafe_b64encode(json.dumps(x).encode()).decode().rstrip("=")  # noqa: E731
TOKEN = f"{part({'alg': 'none'})}.{part({'exp': time.time() + 9e7, 'dhanClientId': '1000000001'})}.made-up"

OUT.mkdir(exist_ok=True)
with sync_playwright() as p:
    b = p.chromium.launch(channel="chrome")
    page = b.new_page(viewport={"width": 1280, "height": 720}, color_scheme="dark")
    to = lambda where: page.request.post(URL + "/demo", data={"to": where, "speed": 1})  # noqa: E731
    to("setup")
    page.goto(URL)
    page.wait_for_selector("#w1")
    panel = page.locator("[data-page=setup]")
    panel.screenshot(path=OUT / "setup-dhan.png")
    page.fill("#w1", TOKEN)
    page.click("#next")
    page.wait_for_selector("#w2")
    page.fill("#w2", "1234567890:" + "x" * 30)
    page.click("#wfind")
    page.locator('#wnote', has_text='Using').wait_for()
    panel.screenshot(path=OUT / "setup-telegram.png")
    page.click("#next")
    page.wait_for_selector("#wiz .pick")
    panel.screenshot(path=OUT / "setup-indices.png")
    to("watching")
    page.goto(URL)
    page.wait_for_timeout(4000)
    page.screenshot(path=OUT / "live.png")
    b.close()
