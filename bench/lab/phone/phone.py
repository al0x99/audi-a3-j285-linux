#!/usr/bin/env python3
"""Run the synthetic phone page in its own headless browser until this process is stopped."""
import os
import signal
import sys

from playwright.sync_api import sync_playwright


def main(url):
    renderer = os.environ.get("A3_PHONE_RENDERER", "serial")
    if renderer not in ("serial", "parallel"):
        raise SystemExit("A3_PHONE_RENDERER must be serial or parallel")
    if renderer == "parallel":
        url += ("&" if "?" in url else "?") + "renderer=parallel"

    def stop(*_):
        raise SystemExit
    signal.signal(signal.SIGTERM, stop)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(args=["--disable-gpu", "--disable-background-timer-throttling"])
        page = browser.new_page(viewport=dict(width=320, height=240))
        page.on("console", lambda message: print("phone", message.type, message.text, flush=True))
        page.on("pageerror", lambda error: print("phone error", error, flush=True))
        page.goto(url)
        while True:
            page.wait_for_timeout(1000)


main(sys.argv[1])
