"""Run one private Linux/Chromium trial with an instrumented, real two-window console."""
import asyncio
import json
import os
import re
import socket
import time

from aiohttp import web
from playwright.async_api import async_playwright, expect

from . import dashboard, evidence, session
from .build import require, locked

NS = 1_000_000_000


def video_audit(captured, draws):
    from .video.movie import COUNT, SECONDS, bits

    frames = [r for r in captured if r.get("video_id") is not None]
    decoded = [r for r in draws if r.get("video_id") is not None]
    require(frames and decoded, "No marked frames in the video trial")
    for rows in (frames, decoded):
        require(all(0 <= r["video_id"] < COUNT for r in rows) and
                all(a["video_id"] <= b["video_id"] for a, b in zip(rows, rows[1:])), "Unordered video")
    good, invalid = [], []
    for row in decoded:
        expected = int("".join(map(str, bits(row["video_id"]))), 2)
        if row.get("canvas_word") != expected:
            invalid.append(row["seq"])
        elif not good or row["video_id"] != good[-1]["video_id"]:
            good.append(row)
    observed = {r["video_id"] for r in frames}
    confirmed = {r["video_id"] for r in good}
    require(confirmed <= observed, "Video without a matching source")
    return dict(expected=COUNT, source_seconds=SECONDS, sampled=len(observed), confirmed=len(confirmed),
                source_fps=len(confirmed)/SECONDS, missing_at_capture=sorted(set(range(COUNT))-observed),
                missing_after_capture=sorted(observed-confirmed), invalid_canvas_sequences=invalid,
                sample_to_canvas_ack_ms=evidence.stats((r["ns"]-r["sample_ns"])/1e6 for r in good),
                canvas_gaps_ms=evidence.stats((b["ns"]-a["ns"])/1e6 for a,b in zip(good, good[1:])),
                first_last_s=(good[-1]["ns"]-good[0]["ns"])/NS if good else None)


def audit(folder, trial):
    start, stop = trial["start_ns"], trial["stop_ns"]
    duration = (stop - start) / NS
    pages = list(evidence.rows(folder / trial["browser_log"]))
    require(pages and pages[0]["event"] == "open" and pages[-1]["event"] == "close", "Incomplete browser log")
    measurements = {}
    for screen in evidence.SCREENS:
        frames = {r["seq"]: r for r in evidence.rows(folder / "frames.jsonl") if r["screen"] == screen}
        sent = [r for r in pages if r.get("screen") == screen and start <= r["sample_ns"] < stop]
        captured = [r for r in frames.values() if start <= r["sample_ns"] < stop]
        draws = [r for r in sent if r["event"] == "draw_ack"]
        require(draws and len({r["seq"] for r in sent}) == len(sent), "Missing or duplicate browser sequences")
        require(all(all(frames[r["seq"]][k] == r[k] for k in ("sample_ns", "sha256", "jpeg_sha256", "bytes"))
                    and r["sample_ns"] <= r["send_ns"] <= r["ns"] for r in sent), "Browser trace mismatch")
        require(all(a["seq"] < b["seq"] for a, b in zip(draws, draws[1:])), "Unordered drawing")
        if trial["scenario"] == "video" and screen == "main":
            require(all(r.get("video_id") == frames[r["seq"]].get("video_id") for r in sent),
                    "Video timecode mismatch")
            trial["video"] = video_audit(captured, draws)
        changes = [r for i, r in enumerate(draws) if i == 0 or r["sha256"] != draws[i-1]["sha256"]]
        gaps = [(b["ns"]-a["ns"])/1e6 for a, b in zip(changes, changes[1:])]
        measurements[screen] = dict(capture=evidence.timing(captured, start, stop), received=len(sent),
            discarded=len(sent)-len(draws), undelivered=len(captured)-len(sent),
            draw_changes=len(changes), draw_changes_s=round(len(changes)/duration, 3),
            display_gaps_ms=evidence.stats(gaps),
            sample_to_ack_ms=evidence.stats((r["ns"]-r["sample_ns"])/1e6 for r in draws),
            dispatch_to_ack_ms=evidence.stats((r["ns"]-r["send_ns"])/1e6 for r in draws))
    trial["windows"] = measurements
    trial["duration_s"] = round(duration, 6)
    trial["vss_ack_ms"] = evidence.stats((r["ack_ns"]-r["start_ns"])/1e6
        for r in evidence.rows(folder / "feed.jsonl") if start <= r["start_ns"] < stop)
    trial["both_30"] = all(w["draw_changes_s"] >= 30 for w in measurements.values())
    trial["both_60"] = all(w["draw_changes_s"] >= 60 for w in measurements.values())
    trial["both_below_100ms"] = all(w["sample_to_ack_ms"]["max"] < 100 for w in measurements.values())
    trial["both_no_gaps_above_100ms"] = all(w["display_gaps_ms"] and not w["display_gaps_ms"]["over_100ms"]
                                             for w in measurements.values())


async def observe(origin, trial, folder):
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(args=["--use-angle=swiftshader", "--disable-background-networking"])
        try:
            page = await browser.new_page(viewport={"width":1440, "height":1050}, service_workers="block")
            page.set_default_timeout(10000)
            errors = trial["browser_errors"] = []
            page.on("pageerror", lambda exc: errors.append(str(exc)[:140]))
            page.on("response", lambda r: errors.append(f"HTTP {r.status}") if r.status >= 400 else None)
            video = trial["scenario"] == "video"
            query = "?verify-video" if video else ""
            if video:
                trial["audio_hold"] = os.environ.get("A3_VIDEO_AUDIO_HOLD") == "1"
                if trial["audio_hold"]:
                    query += "&hold-audio"
                if os.getenv("A3_VIDEO_AUDIO_TRACE") == "1":
                    query += "&trace-audio"
            await page.goto(f"{origin}/{query}#{trial['mode']}")
            await page.wait_for_selector("body[data-ready=true]")
            trial["chromium"] = browser.version
            trial["browser_log"] = await page.locator("body").get_attribute("data-log")
            require(re.fullmatch(r"browser-[0-9]+\.jsonl",trial["browser_log"]), "Missing draw log")
            if trial["mode"] == "drive":
                await expect(page.locator("#windshield")).to_have_attribute("height", re.compile(r"[1-9]\d{2,}"))
                require(not await page.locator("#noRoad").is_visible(), "No WebGL renderer")
            await page.locator("#listen").click()
            if video:
                # Start with a ready browser. Do not write a screenshot during playback.
                trial["start_ns"] = time.monotonic_ns()
                await page.locator("#play").click()
                await expect(page.locator("#track")).to_contain_text("Zaffiro30", timeout=15000)
                await expect(page.locator("#kmh")).to_have_text("0")
                await expect(page.locator("#gear")).to_have_text("P")
                await expect(page.locator("#listen")).to_have_attribute("data-nonzero", re.compile(r"[1-9]\d*"))
            else:
                await expect(page.locator("#listen")).to_have_attribute("data-nonzero", re.compile(r"[1-9]\d*"))
                await page.locator(f'[data-scenario="{trial["scenario"]}"]').click()
                await expect(page.locator("#kmh")).to_have_text(re.compile(r"^(?:[6-9]|[1-9]\d+)$"))
                trial["start_ns"] = time.monotonic_ns()
            await asyncio.sleep(trial["requested_s"] + (1 if video else 0))
            trial["stop_ns"] = time.monotonic_ns()
            trial["browser_audio"] = await page.locator("#listen").evaluate(
                "(n) => Object.fromEntries(Object.entries(n.dataset).map(([k,v])=>[k, Number(v)]))")
            if video and os.getenv("A3_VIDEO_AUDIO_TRACE") == "1":
                trial["audio_startup"] = await page.locator("#listen").evaluate("(n) => n.audioStartup ?? null")
            trial["readback"] = await asyncio.to_thread(session.ask, {"op":"check"})
            await page.screenshot(path=str(folder / "console.png"), full_page=True)
            await asyncio.sleep(.2)
            await page.close()
        finally:
            await browser.close()


async def collect(trial, folder):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        app = dashboard.application(port)
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=2)
        await runner.setup()
        try:
            await web.SockSite(runner, sock).start()
            await observe(f"http://127.0.0.1:{port}", trial, folder)
        finally:
            await runner.cleanup()


def run(args):
    video = args.scenario == "video"
    if args.seconds is None:
        args.seconds = 24 if video else 15
    if video:
        require(args.seconds == 24 and args.mode == "livi", "Video is a 24 s trial in LIVI Park")
    else:
        require(3 <= args.seconds <= (27 if args.scenario == "city" else 37),
                "Use 3 to 27 seconds for city or 3 to 37 for highway")
    with locked("benchmark"):
        state = session.start(1920, args.record, exclusive=True, wayland_video=video)
        row = session.identity()
        require(row["run"] == state["run"], "Session changed")
        folder = session.dirs(row)[1] / "data"
        trial = dict(run=row["run"], path=str(folder), scenario=args.scenario, mode=args.mode,
                     classification=["LIVI NATIVE","SIMULATED"], requested_s=args.seconds,
                     range="X11 sample to host receipt of browser canvas/rAF acknowledgement",
                     scope="Lab Linux. No physical panel or phone. Idle content may not change.")
        try:
            if not video:
                trial["media"] = session.ask({"op":"media"}, row, timeout=18)
            asyncio.run(collect(trial, folder))
        finally:
            trial["exits"] = session.stop(row["run"]).get("exits")
            (folder / "trial.json").write_bytes(session.encode(trial))
        audit(folder, trial)
        report = evidence.report(row["run"])
        trial["ok"] = (report.get("ok") is True and not trial["browser_errors"] and
                       trial["browser_audio"].get("nonzero", 0) > 0 and not trial["readback"]["different"])
        if video:
            trial["ok"] &= bool(trial["video"]["confirmed"]) and not trial["video"]["invalid_canvas_sequences"]
            trial["all_video_frames"] = trial["video"]["confirmed"] == trial["video"]["expected"]
        with (folder / "benchmark.json").open("xb") as file:
            file.write(session.encode(trial))
        return trial
