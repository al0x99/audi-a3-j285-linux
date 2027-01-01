#!/usr/bin/env python3
"""Run the original BrowserFpk as a local off-screen device for one J285 session."""
import argparse
import asyncio
from collections import Counter
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import socket
import time
from urllib.parse import urlsplit

from playwright.async_api import async_playwright

from bench import LINUX, LIVE, RUNS, save
from mmi_j285_viewer import mmi_instance, read_private
import sync


ORIGIN = "http://127.0.0.1:3857"
PAGE = "/?fpk=1&video=1&mmi=0&layers=1"
MENUS = ("Audio", "BC", "Navi", "Phone")
REPLY_WINDOW_US = 4_200_000


def now():
    return time.monotonic_ns() // 1000


def load(path):
    return json.loads(path.read_bytes())


def belongs(root, owner):
    try:
        return root.is_dir() and load(LINUX / "active.json") == owner
    except (OSError, ValueError):
        return False


@contextmanager
def controls():
    """Reserve the one BrowserFpk request file for a click or an entire scenario."""
    with (LINUX / "context.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def driver(root, run, instance):
    status = json.loads(read_private(root.parent / "browser.json", 16384))
    if (not instance or status["run"] != run or status["instance"] != instance
            or status["source"] != "P3853 BrowserFpk" or status["running"] is not True
            or not 0 <= now() - status["observed_us"] <= 2_500_000):
        raise ValueError("No current BrowserFpk sample")
    return status


def select(owner, instance, menu):
    """Caller owns controls(). A successful post only queues the request."""
    root = Path(owner["root"])
    run = owner["run"]
    if (menu not in MENUS or not re.fullmatch(r"L[0-9]{3,5}", run) or root.parent != RUNS / run
            or not root.name.startswith("vm-") or root.resolve(strict=True) != root
            or not instance or mmi_instance(root) != instance or mmi_instance(LIVE) != instance
            or (LIVE / "r.sock").resolve(strict=True) != root / "r.sock" or not belongs(root, owner)):
        raise ValueError("Not the active MMI")
    current = driver(root, run, instance)
    if not current.get("available") or not current.get("driver") or current.get("menu_waiting"):
        raise ValueError("BrowserFpk is not available")
    path = root / "context.json"
    if path.exists():
        prior = json.loads(read_private(path, 1024))
        if (prior["instance"] != instance or now() - prior["host_us"] <= 2_500_000
                or current["observed_us"] <= prior["host_us"]):
            raise ValueError("A menu request is pending")
    os.kill(owner["pid"], 0)
    if not belongs(root, owner) or mmi_instance(LIVE) != instance:
        raise ValueError("Session changed")
    requested_us = now()
    save(path, dict(host_us=requested_us, instance=instance, menu=menu))
    return requested_us


async def wait_session(run):
    owner = load(LINUX / "active.json")
    root = Path(owner["root"])
    if owner["run"] != run or root.parent != RUNS/run or root.resolve(strict=True) != root:
        raise ValueError("Selected session is not active")
    limit = now() + 920000000
    while belongs(root, owner) and now() < limit:
        instance = mmi_instance(root)
        if instance and (LIVE / "r.sock").resolve() == root / "r.sock" and mmi_instance(LIVE) == instance:
            return owner, root, instance
        await asyncio.sleep(.2)
    raise RuntimeError("No matching MMI publication")


async def route_local(route):
    parsed = urlsplit(route.request.url)
    if parsed.scheme in ("blob", "data") or (parsed.scheme == "http" and
            parsed.hostname in ("localhost", "127.0.0.1") and parsed.port == 3857):
        await route.continue_()
    else:
        await route.abort()


async def install_routes(context, projection, isolated, summary):
    if projection and isolated:
        return
    pattern = "**/*"
    if projection and os.environ.get("A3_PLAYER_DRIVER_ROUTING") == "1":
        # The driver can continue these exact loopback URLs without waiting for Python.
        # Keep every other request, including query variants, on the existing filter.
        pattern = re.compile(rf"^(?!{re.escape(ORIGIN)}/(?:lab/projection|x86/(?:annotations|video))$)")
        summary["player_routing"] = "driver"
    await context.route(pattern, route_local)


def contexts(rows):
    sent = {(r["connection"], r["requestId"]) for r in rows if r.get("direction") == "HMI"
            and r.get("command") == "insert" and r.get("path") == "/mmidisplaystatuses"}
    return any(r.get("direction") == "P3853" and r.get("statusCode") in (200, 201)
               and r.get("path") == "/mmidisplaystatuses"
               and (r.get("connection"), r.get("requestId")) in sent for r in rows)


def finish_menus(pending, rows, sampled, log, summary):
    """Keep each click until its own observation window is complete."""
    while pending:
        action = pending[0]
        end = action["clicked_us"] + REPLY_WINDOW_US
        if len(pending) > 1:
            end = min(end, pending[1]["start_us"])
        if sampled < end:
            return
        pending.pop(0)
        observe_reply = getattr(sync, "display_observation", None)
        action["rudi"] = (observe_reply(rows, action["start_us"], end, action["context"])
                          if observe_reply else dict(status="unavailable"))
        summary["last_observation"] = action
        log("menu_observation", **action)


async def observe(page, root, owner, instance, log, traces, summary):
    seen = set()
    rows = []
    pending = []
    last = None
    ready = False
    missed_trace = False
    command = root / "context.json"
    previous = None
    while belongs(root, owner) and mmi_instance(LIVE) == instance:
        sampled = now()
        state = await page.evaluate("""async () => {
          const signal = AbortSignal.timeout(2200)
          let trace
          try {
            const response = await fetch('/x86/kombi', {cache:'no-store', signal})
            trace = await response.json()
          } catch (error) {
            if (signal.aborted && (error === signal.reason || error.name === 'AbortError')) return null
            throw error
          }
          const doc = document.getElementById('driver')?.contentDocument
          const screen = doc?.querySelector('au3-fpk-screen')
          const ids = doc?.defaultView?.debuggingService?.fpk?.FpkContext
          return {driver:!!doc, screen:screen?.id || null, note:document.querySelector('#fpkState').textContent,
                  contexts:Object.fromEntries(Array.from(document.querySelectorAll('#contexts button[data-context]'),
                    b => [b.dataset.context, ids?.[b.dataset.context]])),
                  reply:document.querySelector('#contextResult').textContent,
                  active:document.querySelector('#contexts [aria-pressed=true]')?.dataset.context || null,
                  available:!document.querySelector('#contexts').hidden,
                  menu_waiting:document.querySelector('#contexts').getAttribute('aria-busy') === 'true',
                  trace}
        }""")
        if state is None:
            # Retry a missing read once without refreshing the last observation or replaying a click.
            summary["trace_timeouts"] = summary.get("trace_timeouts", 0) + 1
            log("trace_timeout", start_us=sampled, count=summary["trace_timeouts"])
            if missed_trace:
                raise TimeoutError("Two consecutive BrowserFpk trace reads timed out")
            missed_trace = True
            continue
        missed_trace = False
        trace = state.pop("trace")
        targets = state.pop("contexts")
        if trace["instance"] != instance:
            if not ready and now() - summary["started_us"] < 30000000:
                await asyncio.sleep(.2)
                continue
            if not belongs(root, owner) or mmi_instance(LIVE) != instance:
                return
            raise RuntimeError("BrowserFpk instance changed")
        ready = True
        for row in trace["events"]:
            record = json.dumps(dict(row, instance=instance, run=owner["run"]),
                                sort_keys=True, separators=(",", ":"))
            if record not in seen:
                traces.write(record + "\n")
                seen.add(record)
                rows.append(row)
        finish_menus(pending, rows, sampled, log, summary)
        state["menu_waiting"] |= bool(pending)
        state["status_accepted"] = contexts(trace["events"])
        if state != last:
            log("screen", **state)
            last = state
        summary.update(state, observed_us=now(), events=len(seen))
        save(root.parent / "browser.json", summary)
        if command.exists():
            action = load(command)
            if action != previous:
                previous = action
                menu = action["menu"]
                if (menu in MENUS and action["instance"] == instance and state["available"] and not state["menu_waiting"]
                        and 0 <= now() - action["host_us"] <= 2500000
                        and mmi_instance(LIVE) == instance and belongs(root, owner)):
                    start = now()
                    await page.locator('#contexts button[data-context="' + menu + '"]').click(timeout=1500)
                    summary["last_menu"] = dict(requested_us=action["host_us"], menu=menu, clicked_us=now(),
                                                start_us=start, context=targets.get(menu))
                    pending.append(summary["last_menu"])
                    log("click", menu=menu, requested_us=action["host_us"])
                else:
                    summary["last_menu"] = dict(requested_us=action["host_us"], menu=menu, clicked_us=None)
                    log("rejected", menu=menu, requested_us=action["host_us"])
        await asyncio.sleep(.35)


async def run_session(run, stop, projection=False):
    owner, root, instance = await wait_session(run)
    output = root.parent
    counts = Counter()
    summary = dict(source="P3853 BrowserFpk", run=run, url=ORIGIN + PAGE, instance=instance,
                   started_us=now(), http=counts, running=True)
    if projection:
        summary["projection"] = "hybrid: local player pictures, original P3853 annotations"
    with (output/"browser.jsonl").open("x", buffering=1) as stream, (
            output/"rudi-browser.jsonl").open("x", buffering=1) as traces:
        def log(event, **fields):
            stream.write(json.dumps(dict(host_us=now(), event=event, **fields),
                                    separators=(",", ":")) + "\n")

        def console(msg):
            text = msg.text
            if text.startswith(("FPK/layers ", "BrowserFpk ")):
                log("console", level=msg.type, text=text[:560])
            elif msg.type == "error":
                counts["console_errors"] += 1
                if counts["console_errors"] <= 4:
                    log("console_error", kind="socket" if "websocket" in text.lower() else "other",
                        code=next(iter(re.findall(r"ERR_[A-Z_]+", text)), None))

        def failed(request):
            path = urlsplit(request.url).path
            if path not in ("/lab/projection", "/x86/annotations", "/x86/video"):
                return
            # Keep failures without an HTTP response separate from status codes.
            found = re.search(r"\bERR_[A-Z0-9_]{1,60}\b", request.failure or "")
            code = found[0] if found else "unknown"
            key = f"{path} failed {code}"
            counts[key] += 1
            if counts[key] <= 16 or counts[key] % 100 == 0:
                log("request_failed", path=path, code=code, count=counts[key])

        def response(item):
            path = urlsplit(item.url).path
            if projection and path == "/x86/current.png":
                counts[f"{path} {item.status}"] += 1
                return
            if path not in ("/x86/browser-fpk.js", "/lab/projection", "/x86/annotations", "/x86/video"):
                return
            counts[f"{path} {item.status}"] += 1
            if projection and path in ("/lab/projection", "/x86/annotations", "/x86/video"):
                activity = summary.setdefault("last_response_us", {})
                activity[f"{path} {item.status}"] = now()
            if path == "/x86/annotations":
                log("annotations", status=item.status)
            elif path == "/x86/video":
                request = item.request
                # The two lab headers arrive with the event. A later round trip
                # for raw headers can race the shutdown of the projection page.
                headers = item.headers
                length = headers.get("x-fpk-bytes")
                wire = headers.get("x-fpk-wire-bytes")
                size = int(length) if length and length.isdecimal() else None
                if size == 5529600 and item.status == 204:
                    counts["raster_accepted"] += 1
                log("video", status=item.status, size=size, size_source="receiver",
                    wire_bytes=int(wire) if wire and wire.isdecimal() else None,
                    screen=request.headers.get("x-fpk-screen"),
                    sha256=request.headers.get("x-fpk-video"),
                    projection=request.headers.get("x-lab-projection"),
                    annotation=request.headers.get("x-fpk-annotation"))

        try:
            async with async_playwright() as runtime:
                browser = await runtime.chromium.launch(headless=True, args=[
                    "--disable-background-networking", "--disable-component-update",
                    "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1",
                    "--disable-sync", "--disable-background-timer-throttling",
                    "--disable-renderer-backgrounding", "--disable-backgrounding-occluded-windows"])
                summary["browser"] = browser.version
                try:
                    context = await browser.new_context(viewport={"width":1920,"height":1080},
                        service_workers="block", timezone_id="Europe/Rome", locale="it-IT")
                    isolated = {name for _, name in socket.if_nameindex()} == {"lo"}
                    await install_routes(context, projection, isolated, summary)
                    if projection:
                        summary["transport"] = "loopback-blob" if isolated else "routed-deflate"
                        summary["player_tile"] = not isolated and os.environ.get("A3_PLAYER_TILE") == "1"
                        summary["player_dom"] = not isolated and os.environ.get("A3_PLAYER_DOM") == "1"
                        headers = {"X-Lab-Player": instance}
                        summary["player_preview"] = os.environ.get("A3_PLAYER_PREVIEW") != "0"
                        if not summary["player_preview"]:
                            headers["X-Lab-Preview"] = "off"
                        if not isolated:
                            headers["X-Lab-Transport"] = "deflate"
                        await context.set_extra_http_headers(headers)
                    # Preserve the browser's own Origin. The viewer's connect-src
                    # permits only the same origin and the loopback RUDI bridge.
                    page = await context.new_page()
                    page.on("console", console)
                    page.on("response", response)
                    page.on("requestfailed", failed)
                    await page.goto(ORIGIN + PAGE, wait_until="domcontentloaded", timeout=15000)
                    watcher = asyncio.create_task(observe(page, root, owner, instance, log, traces, summary))
                    interrupted = asyncio.create_task(stop.wait())
                    done, pending = await asyncio.wait((watcher, interrupted), return_when=asyncio.FIRST_COMPLETED)
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    for task in done:
                        task.result()
                finally:
                    await browser.close()
        except BaseException as exc:
            summary["error"] = type(exc).__name__
            raise
        finally:
            summary.update(running=False, stopped_us=now())
            save(output / "browser.json", summary)


async def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("run")
    parser.add_argument("--select", choices=MENUS, help="Ask the existing BrowserFpk for a context")
    parser.add_argument("--projection", action="store_true", help="Enable the local hybrid player input")
    args = parser.parse_args()
    if not re.fullmatch(r"L\d{3,5}", args.run):
        parser.error("Choose the active Linux run")
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    os.umask(0o077)
    if args.select:
        owner, root, instance = await wait_session(args.run)
        try:
            with controls():
                select(owner, instance, args.select)
        except (OSError, ValueError, KeyError) as exc:
            parser.error(f"Cannot queue menu request: {exc}")
        return
    with (LINUX / "browser.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        await run_session(args.run, stop, args.projection)


if __name__ == "__main__":
    asyncio.run(main())
