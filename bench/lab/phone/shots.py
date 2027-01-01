#!/usr/bin/env python3
"""Open the dashboard in a headless browser and save pictures at the given seconds: shots.py URL DIR [--size 1440x1080] 5 9 ..."""
import argparse
from pathlib import Path
import time

from playwright.sync_api import Error, sync_playwright


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("directory", type=Path)
    parser.add_argument("seconds", type=float, nargs="+")
    parser.add_argument("--size", default="1440x1080")
    parser.add_argument("--wait", type=float, default=30, help="Seconds to wait for the server")
    parser.add_argument("--native", action="store_true", help="Count the seconds from the start of the scenario, when the original cluster is ready")
    args = parser.parse_args()
    args.directory.mkdir(parents=True, exist_ok=True)
    width, height = map(int, args.size.split("x"))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(args=["--disable-gpu"])
        page = browser.new_page(viewport=dict(width=width, height=height))
        page.on("console", lambda m: print("desk", m.type, m.text, flush=True))
        page.on("pageerror", lambda e: print("desk error", e, flush=True))
        limit = time.monotonic() + args.wait
        while True:
            try:
                page.goto(args.url)
                break
            except Error:
                if time.monotonic() > limit:
                    raise
                time.sleep(.5)
        if args.native:
            page.wait_for_selector("body[data-ready=true]", timeout=args.wait * 1000)
        start = time.monotonic()
        for second in args.seconds:
            page.wait_for_timeout(max(0, (start + second - time.monotonic()) * 1000))
            page.screenshot(path=args.directory / f"desk-{width}-{second:05.1f}.png", full_page=True)
            for name in ("ultra", "central"):
                page.locator(f"#{name}").screenshot(path=args.directory / f"{name}-{width}-{second:05.1f}.png")
        print("overflow", page.evaluate("document.documentElement.scrollWidth - innerWidth"), flush=True)


main()
