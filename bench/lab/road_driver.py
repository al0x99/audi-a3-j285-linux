#!/usr/bin/env python3
"""Drive the road page like a person: real key presses in a real browser, eyes on the page.

  lab/road_driver.py OUT [--seconds N] [--size 1440x900] [--quality Q] [--every S] [--run NAME] [--browser PATH]

The script holds and releases the same keys that lab/road.py documents for a
person. It reads only what the page shows (speed, limit, traffic light, road
ahead) and never writes to the car model or to the cluster. With --run it waits
until that run draws its first panel image. Screenshots, actions, report.json and
machine.jsonl go to OUT. Use the same --data-dir and --port as the road server.
"""
import argparse
from contextlib import suppress
import http.client
import json
from math import sqrt
from pathlib import Path
import re
import time

from playwright.sync_api import Error, sync_playwright
from road import PORT, STORE, report

FLAGS = ["--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--ignore-gpu-blocklist"]
SIDE_MPS2, STOP_MPS2 = 2.4, 1.7


class Driver:
    def __init__(self, page, route, out, every, wheel=True):
        self.page, self.route, self.out, self.every = page, route, out, every
        self.wheel = wheel
        self.log = (out / "actions.jsonl").open("x", buffering=1)
        self.began, self.held, self.shot_due, self.shots = time.monotonic(), set(), 0, 0
        self.interruption = None
        self.live_run = None

    def note(self, kind, **data):
        self.log.write(json.dumps(dict(type=kind, t=round(time.monotonic() - self.began, 3), **data)) + "\n")

    def interrupt(self, cause):
        if self.interruption is None and not self.log.closed:
            self.interruption = dict(cause=cause, host_us=time.monotonic_ns() // 1000)
            self.note("interrupted", **self.interruption)

    def check(self):
        if self.interruption:
            raise InterruptedError(self.interruption["cause"])

    def look(self):
        self.check()
        view = self.page.evaluate("drivingView()")
        if not view or not view.get("link"):
            self.interrupt("Road page lost telemetry")
        elif self.live_run and view["link"]["run"] != self.live_run:
            self.interrupt("The instrument run changed or stopped")
        self.check()
        return view

    def tap(self, key, why):
        self.check()
        if key in ("v", "i", "j", "k", "l", "o") and (not self.wheel or not self.look()["link"]["keys"]):
            self.note("skip", key=key, why="Wheel controls unavailable" if self.wheel else "Wheel controls disabled")
            return
        self.page.keyboard.press(key, delay=90)
        self.note("tap", key=key, why=why)

    def hold(self, key, on):
        self.check()
        if on != (key in self.held):
            (self.page.keyboard.down if on else self.page.keyboard.up)(key)
            (self.held.add if on else self.held.discard)(key)
            self.note("down" if on else "up", key=key)

    def release(self):
        for key in list(self.held):
            self.hold(key, False)

    def shoot(self, label=None):
        name = label or f"{self.shots:03d}"
        self.shots += not label
        try:
            self.page.screenshot(path=self.out / f"drive-{name}.png", timeout=8000)
            self.note("shot", name=name)
        except Error as error:
            self.note("shot-failed", name=name, error=str(error).splitlines()[0])

    # Reading the road ----------------------------------------------------------

    def target(self, view):
        """Speed in m/s that a careful driver wants here."""
        world, route = view["world"], self.route
        step, count = route["step_m"], len(route["curvature"])
        want = min(world["limit_kmh"] + 1, 126) / 3.6
        for metres in range(0, 220, 8):  # Curves and lower limits ahead
            i = int((world["s"] + metres) % route["length_m"] / step) % count
            bend = sqrt(SIDE_MPS2 / max(abs(route["curvature"][i]), 1e-5))
            goal = min(bend, (route["limit"][i] + 1) / 3.6)
            want = min(want, sqrt(goal * goal + 2 * 1.1 * metres))
        gaps = []
        light = world["light"]
        if light and light["state"] != "green":
            gaps.append((light["distance_m"] - 3, 0.0))
        for _, s, d, mps, direction, *_ in world["traffic"]:
            if direction > 0 and abs(d - world["d"]) < 1.9 and 0 < s - world["s"] < 160:
                gaps.append((s - world["s"] - 9 - 1.1 * mps, mps))
        for gap, mps in gaps:
            want = min(want, sqrt(mps * mps + 2 * STOP_MPS2 * max(0.0, gap)))
        return want

    def pedals(self, view):
        speed, want = view["car"]["speed_kmh"] / 3.6, self.target(view)
        gas, brake = "w" in self.held, "s" in self.held
        self.hold("s", want < 0.7 or speed > want + (0.2 if brake else 1.4))
        self.hold("w", "s" not in self.held and speed < want - (0.1 if gas else 0.9))

    def lane(self, view, goal):
        """Tap the wheel towards another lane. The lane assistant settles the car there."""
        error = goal - view["world"]["d"]
        turning = abs(error) > 1.7
        self.hold("d", turning and error > 0)
        self.hold("a", turning and error < 0)
        return not turning


def places(route):
    """Distances where the script does something, found on the route itself."""
    kind, step = route["kind"], route["step_m"]
    first = lambda name: kind.index(name) * step
    return dict(country=first("country"), motorway=first("motorway"))


def phone_state(folder, name, timeout):
    """Wait for an atomic state from this run only. Never infer content from a screenshot."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            row = json.loads((folder / f"phone-{name}.json").read_bytes())
            if row["run"] != folder.name or not 0 < row["host_us"] <= time.monotonic_ns() // 1000:
                raise ValueError(f"Wrong phone {name} state")
            return row
        except FileNotFoundError:
            if time.monotonic() >= deadline:
                raise SystemExit(f"Missing phone {name} state")
            time.sleep(.1)


def parked(driver, seconds, phone_dir, *, phase="park"):
    """Exercise the tachometer while the simulated car remains stationary with the brake held."""
    page = driver.page
    started = time.monotonic()
    driver.note(f"{phase}.start", host_us=time.monotonic_ns() // 1000, seconds=seconds)
    for i, at in enumerate((5, 11, 17, 23, 29)):
        page.wait_for_timeout(max(0, (started + at - time.monotonic()) * 1000))
        view = driver.look()
        car = view["car"]
        if car["selector"] not in ("P", "N") or car["speed_kmh"] != 0 or view["inputs"]["brake"] < .1:
            raise SystemExit("Stationary drive requires P or N, zero speed and the brake")
        driver.hold("w", True)
        page.wait_for_timeout(700)
        driver.hold("w", False)
        if i in (0, 2, 4):
            driver.shoot(f"{phase}-{at:02}")
    page.wait_for_timeout(max(0, (started + seconds - time.monotonic()) * 1000))
    if phone_dir:
        ready = phone_state(phone_dir, "ready", 0)
        status = phone_state(phone_dir, "content", 3)
        deadline = time.monotonic() + 5
        while status.get("content") == "video" and time.monotonic() < deadline:
            page.wait_for_timeout(100)
            status = phone_state(phone_dir, "content", 1)
        # The initial content is published just before ready, even without any video grant.
        if status["host_us"] + 1_000_000 < ready["host_us"] or not status.get("content") or status["content"] == "video":
            raise SystemExit("The phone has not left the movie page")
        driver.note(f"{phase}.content", **status)
    driver.note(f"{phase}.end", host_us=time.monotonic_ns() // 1000)


def drive(driver, seconds, park_seconds=0, phone_dir=None, return_video=False):
    page, at = driver.page, places(driver.route)
    lanes = driver.route["lanes"]
    plan = [  # distance, action
        (40, lambda: driver.tap("v", "VIEW")), (110, lambda: driver.tap("l", "scheda a destra")),
        (150, lambda: driver.tap("j", "scheda a sinistra")),
        (at["country"] - 60, lambda: driver.tap("k", "menu giù")),
        (at["country"] + 40, lambda: weather(driver, night=True)), (at["country"] + 90, lambda: driver.tap("n", "abbaglianti")),
        (at["country"] + 700, lambda: driver.tap("n", "abbaglianti spenti")),
        (at["country"] + 900, lambda: weather(driver, night=False)),
        (at["motorway"] + 100, lambda: weather(driver, wind=60)),
        (at["motorway"] + 300, lambda: driver.tap("q", "freccia sinistra")),
        (at["motorway"] + 380, lambda: setattr(driver, "goal", "fast")),
        (at["motorway"] + 1500, lambda: driver.tap("e", "freccia destra")),
        (at["motorway"] + 1580, lambda: setattr(driver, "goal", "slow")),
        (at["motorway"] + 2300, lambda: weather(driver, wind=0)),
    ]
    driver.goal, started, end = None, time.monotonic(), time.monotonic() + seconds
    driver.tap("m", "avviamento")
    if park_seconds:
        parked(driver, park_seconds, phone_dir)
        end = time.monotonic() + seconds
    else:
        page.wait_for_timeout(2500)
        driver.tap("w", "colpo di gas in P")
        for _ in range(3):  # Free revs at rest also exercise the engine model without a cluster.
            page.wait_for_timeout(3500)
            driver.hold("w", True)
            page.wait_for_timeout(700)
            driver.hold("w", False)
        page.wait_for_timeout(3000)
    driver.tap("b", "luci di posizione")
    page.wait_for_timeout(600)
    driver.tap("b", "anabbaglianti")
    driver.shoot("start")
    driver.tap("4", "selettore in D")
    if park_seconds:
        driver.hold("s", False)
    page.wait_for_timeout(1500)
    driver.tap("q", "freccia sinistra")
    page.wait_for_timeout(2500)
    driver.shoot("leaving")
    driver.tap("q", "freccia spenta")
    while time.monotonic() < end:
        view = driver.look()
        s = view["world"]["s"]
        if plan and s >= plan[0][0]:
            plan.pop(0)[1]()
        driver.pedals(view)
        if driver.goal and driver.lane(view, lanes[driver.goal]):
            driver.goal = None
        now = time.monotonic()
        if now >= driver.shot_due:
            driver.shot_due = now + driver.every
            driver.note("view", s=s, d=view["world"]["d"], speed=view["car"]["speed_kmh"], limit=view["world"]["limit_kmh"],
                        place=view["world"]["place"], note=view["note"], link=view["link"])
            driver.shoot()
        page.wait_for_timeout(70)
    # Stop, park and switch off as at the end of a journey.
    driver.release()
    driver.hold("s", True)
    for _ in range(300):
        if driver.look()["car"]["speed_kmh"] == 0:
            break
        page.wait_for_timeout(100)
    driver.tap("1", "selettore in P")
    page.wait_for_timeout(1500)
    if return_video:
        deadline = time.monotonic() + 120
        while phone_state(phone_dir, "content", 1).get("content") != "video":
            if time.monotonic() >= deadline:
                raise SystemExit("Missing return to the movie after parking")
            page.wait_for_timeout(100)
        parked(driver, 38, phone_dir, phase="return")
    driver.hold("s", False)
    driver.shoot("parked")
    driver.tap("m", "motore spento")
    page.wait_for_timeout(2500)
    driver.shoot("off")
    view = driver.look()
    driver.note("end", seconds=round(time.monotonic() - started, 1), view=view)
    return view


def weather(driver, night=None, wind=None):
    """Open the dialog and use its controls, as a person would."""
    page = driver.page
    driver.release()
    page.click("[data-open=conditions]")
    if night is not None:
        page.set_checked("[name=night]", night)
    if wind is not None:
        page.locator("[name=wind_kmh]").fill(str(wind))
        page.select_option("[name=wind_from_deg]", "0")
    page.keyboard.press("Escape")
    driver.note("weather", night=night, wind=wind)


def wait(page, seconds, ready, driver=None):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        view = driver.look() if driver else page.evaluate("globalThis.drivingView?.()")
        if view and ready(view):
            return view
        page.wait_for_timeout(400)
    raise SystemExit("the page is not ready: " + json.dumps(page.evaluate("globalThis.drivingView?.()?.link")))


def ready_url(port, timeout):
    """Wait for this lab's HTML, even if the driver wins the startup race."""
    start = time.monotonic()
    url = f"http://127.0.0.1:{port}/"
    attempts, last = 0, "no response"
    while (remaining := timeout - (time.monotonic() - start)) > 0:
        attempts += 1
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=min(remaining, 1))
        try:
            conn.request("GET", "/")
            response = conn.getresponse()
            if response.status == 200 and b'src="/road.js"' in response.read(65536):
                print(f"Road HTTP 200 at {url} after {attempts} attempts ({time.monotonic()-start:.3f}s)", flush=True)
                return url
            last = f"HTTP {response.status}, missing road page"
        except (OSError, http.client.HTTPException) as error:
            last = str(error)
        finally:
            conn.close()
        time.sleep(min(remaining, 0.1))
    raise SystemExit(f"Road HTTP timeout at {url} after {attempts} attempts: {last}")


def incident(folder, event, receipts):
    """Derive interruption times from the recorded host clock, even after a truncated last line."""
    data = dict(clock="CLOCK_MONOTONIC", **event)
    if receipts:
        data["last_receipt_us"] = receipts[-1]["us"]
    with (folder / "drive.jsonl").open("rb") as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except ValueError:
                data["invalid_record"] = True
                break
            kind = row["type"]
            if kind == "start":
                data["started_us"] = row["us"]
            elif kind == "frame":
                # The page can resume painting while the interrupted drive closes.
                if not data.get("last_paint_us", 0) <= row["painted_us"] <= data["host_us"]:
                    continue
                data.update(last_frame=row["frame"], last_paint_us=row["painted_us"])
                data.pop("plane_lost_us", None)
            elif kind == "link":
                if row["input"]:
                    data.pop("input_lost_us", None)
                elif "last_frame" in data:
                    data.setdefault("input_lost_us", row["us"])
                if row["plane"] != "live" and "last_frame" in data:
                    data.setdefault("plane_lost_us", row["us"])
            elif kind == "state":
                data.update(last_state_us=row["host_us"], last_speed_kmh=row["car"]["speed_kmh"],
                            last_selector=row["car"]["selector"])
            elif kind == "end":
                data["recording_end_us"] = row["us"]
    if "last_paint_us" in data:
        data["since_last_paint_ms"] = round((data["host_us"] - data["last_paint_us"]) / 1000, 3)
    if "started_us" in data:
        data["elapsed_s"] = round((data["host_us"] - data["started_us"]) / 1e6, 3)
    return data


def collect(folder, out, receipts, interruption=None):
    """Keep receipts and diagnostics even if the drive ended before the planned shutdown."""
    end = time.monotonic() + (1 if interruption else 10)
    closed = False
    with (folder / "drive.jsonl").open("rb") as stream:
        while True:
            # Direct-bus drives include the final transport counters in the last record.
            stream.seek(max(0, stream.seek(0, 2) - 4096))
            tail = stream.read()
            if tail.endswith(b"\n") and tail.rsplit(b"\n", 2)[-2].startswith(b'{"type":"end",'):
                closed = True
                break
            if time.monotonic() > end:
                break
            time.sleep(0.05)
    valid = [r for r in receipts if r["drive"] == folder.name]
    with (folder / "client.jsonl").open("x") as stream:
        for r in valid:
            stream.write(json.dumps(r) + "\n")
    try:
        summary = report(folder, out / "machine.jsonl" if closed else None)
    except (ValueError, KeyError) as error:
        summary = dict(drive=folder.name, complete=False, report_error=str(error), client_states=len(valid))
    if not interruption:
        reason = None
        if not closed or not summary["complete"]:
            reason = "Incomplete drive log"
        elif not valid or len(valid) != len(receipts):
            reason = "Missing telemetry or a different drive reconnected"
        elif not summary["input_timing"] or not summary["input_timing"]["observed"]:
            reason = "Drive missing applied inputs or telemetry"
        if reason:
            interruption = dict(cause=reason, host_us=time.monotonic_ns() // 1000)
    if interruption:
        summary.update(recording_complete=summary["complete"], complete=False,
                       interruption=incident(folder, interruption, valid))
    with (out / "report.json").open("x") as stream:
        stream.write(json.dumps(summary, indent=2, allow_nan=False) + "\n")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("out", type=Path)
    parser.add_argument("--seconds", type=float, default=240)
    parser.add_argument("--park-seconds", type=int, default=0, help="Additional stationary phase of at least 38 s")
    parser.add_argument("--phone-dir", type=Path, help="Check ready and content before leaving the parked phase")
    parser.add_argument("--return-video", action="store_true", help="Repeat the parked test on the next movie scene")
    parser.add_argument("--size", default="1440x900")
    parser.add_argument("--scene-divisor", type=int, choices=(1, 2, 3, 6), default=1,
                        help="Draw the synthetic 3D road every N animation frames while retaining all A1 paints")
    parser.add_argument("--quality", type=float)
    parser.add_argument("--every", type=float, default=10)
    parser.add_argument("--run")
    parser.add_argument("--no-wheel", action="store_true", help="Keep the current cluster page and focus")
    parser.add_argument("--data-dir", type=Path, default=STORE)
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--ready-timeout", type=float, default=30, help="Seconds to wait for the road server")
    parser.add_argument("--browser", help="Chromium executable, by default the one of Playwright")
    args = parser.parse_args()
    if args.park_seconds and not 38 <= args.park_seconds <= 14400:
        parser.error("--park-seconds must be zero or 38..14400")
    if args.phone_dir and (not args.park_seconds or args.run != args.phone_dir.name):
        parser.error("--phone-dir requires the same --run and a parked phase")
    if args.return_video and not args.phone_dir:
        parser.error("--return-video requires --phone-dir")
    if not 0 < args.ready_timeout < float("inf") or not 1 <= args.port <= 65535:
        parser.error("Use a valid port and a positive, finite readiness timeout")
    if args.out.exists() and any(args.out.iterdir()):
        parser.error("Use a new or empty output directory")
    url = ready_url(args.port, args.ready_timeout)
    args.out.mkdir(parents=True, exist_ok=True)
    width, height = map(int, args.size.split("x"))
    receipts = []
    driver = None

    def received(raw):
        if isinstance(raw, str):
            stamp = time.monotonic_ns() // 1000
            row = json.loads(raw)
            if row["type"] == "state" and row.get("link"):
                receipts.append(dict(drive=row["link"]["drive"], us=stamp, tick=row["tick"], input_id=row["input_id"]))
            elif row["type"] == "blank" and driver and driver.live_run:
                driver.interrupt(f"A1 unavailable ({row.get('plane', 'unknown')})")

    def connected(socket):
        if socket.url.endswith("/drive"):
            socket.on("framereceived", received)
            socket.on("close", lambda *_: driver and driver.interrupt("Road WebSocket closed"))

    with sync_playwright() as play:
        browser = play.chromium.launch(args=FLAGS, executable_path=args.browser)
        page = browser.new_page(viewport=dict(width=width, height=height), locale="it-IT", timezone_id="Europe/Rome")
        failures = []
        page.on("pageerror", lambda error: failures.append(str(error)))
        page.on("console", lambda m: failures.append(m.text) if m.type == "error" else None)
        page.on("websocket", connected)
        query = [f"quality={args.quality}"] if args.quality else []
        if args.scene_divisor != 1:
            query.append(f"sceneDivisor={args.scene_divisor}")
        page.goto(url + ("?" + "&".join(query) if query else ""))
        link = wait(page, 90, lambda view: view["link"])["link"]
        if args.run and link["offline"]:
            raise SystemExit("A cluster run cannot be requested from an offline server")
        if not re.fullmatch(r"\d{8}T\d{12}Z", link["drive"]):
            raise SystemExit("Invalid drive identifier")
        folder = args.data_dir.resolve() / link["drive"]
        if not (folder / "drive.jsonl").is_file():
            raise SystemExit(f"Check --data-dir on both processes. No drive log at {folder}")
        driver = Driver(page, page.evaluate("fetch('/route.json').then(r => r.json())"), args.out, args.every,
                        wheel=not args.no_wheel)
        try:
            if args.park_seconds:
                driver.hold("s", True)
                wait(page, 5, lambda v: v["inputs"]["brake"] >= .1, driver)
            if args.run:
                wait(page, 1200, lambda v: v["live"] and v["link"]["run"] == args.run and v["link"]["input"], driver)
                driver.live_run = args.run
                if args.phone_dir:
                    phone_state(args.phone_dir, "ready", args.ready_timeout)
                else:
                    page.wait_for_timeout(12000)  # The panel still paints its first page.
            driver.check()
            divisor = driver.look().get("sceneDivisor", 1)
            if divisor != args.scene_divisor:
                raise ValueError("The page did not apply the requested scene divisor")
            driver.note("ready", run=args.run, scene_divisor=divisor, renderer=page.evaluate(
                "(() => { const g = document.createElement('canvas').getContext('webgl2'), e = g?.getExtension('WEBGL_debug_renderer_info');"
                " return e && g.getParameter(e.UNMASKED_RENDERER_WEBGL) })()"))
            view = drive(driver, args.seconds, args.park_seconds, args.phone_dir, args.return_video)
        except (Error, InterruptedError, SystemExit, OSError, ValueError, KeyError) as error:
            driver.interrupt(str(error))
            driver.shoot("interrupted")
        finally:
            driver.log.close()
            with suppress(Error):
                page.close()
            with suppress(Error):
                browser.close()
    summary = collect(folder, args.out, receipts, driver.interruption)
    if not summary["complete"]:
        print(json.dumps(dict(drive_dir=str(folder), report=str(args.out / "report.json"), errors=failures,
                              interruption=summary["interruption"]), ensure_ascii=False))
        raise SystemExit("Drive interrupted: " + summary["interruption"]["cause"])
    print(json.dumps(dict(drive_dir=str(folder), report=str(args.out / "report.json"), errors=failures,
                          route_m=summary["route_m"], link=view["link"], trip=view["trip"]), ensure_ascii=False))
    if args.run and (summary["run"] != args.run or not summary["frame_count"]):
        raise SystemExit("No confirmed cluster frames for the requested run")
    if failures or summary["peak_kmh"] <= 0 or view["car"]["selector"] != "P" or view["car"]["ignition"]:
        raise SystemExit("The browser reported errors or the drive did not move, park and switch off")


if __name__ == "__main__":
    main()
