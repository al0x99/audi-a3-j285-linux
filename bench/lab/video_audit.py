"""Audit one closed BrowserFpk -> SW0088 -> A1 recording, offline.

Acquisition counts saved band samples or distinct raster captures. For the band,
composition stops at the 722-line wrapper. Only the raster enters the 720-line
display. Its composition requires confirmed selection. Null means no
independent measurement. Reported K28 values alone cannot pass this audit.
video_dma tracks replayed transfers. Raster reception, interpretation and
video_wrappers also require saved source bytes matching both digests.
video_periods separates transfers by CSI start. matched_wrappers includes
uploads of old captures. Only credited_wrappers contributes to video_wrappers.
The first capture since a start can have the same pixels as an older image.
offered_only records browser images advertised during a two-line capture.
These have no video transfer ID and never contribute to raster reception.
Matches are K28 claims. Only a complete, unambiguous check counts as display.
decoder_cutoff describes a final decode across observation.end. It earns no credit.
prior_output records a screen image already present before its claimed upload.
Times are host CLOCK_MONOTONIC microseconds relative to the trace origin,
except for origin_us and the source's original video_host_us.
--f31 adds an independent first-texture diagnostic. Its predictions have no
bearing on the video verdict, queue capacity, drop cause or A1 visibility.
"""
import argparse
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict, deque
from hashlib import sha256
import json
from pathlib import Path
import re
import struct
from zlib import crc32, error as ZlibError

if __package__:
    from . import retention
    from .capture import decode, publication_planes, verify_bands
    from .sync import analyze as analyze_sync, context_report, read_rows
else:
    import retention
    from capture import decode, publication_planes, verify_bands
    from sync import analyze as analyze_sync, context_report, read_rows


RASTER, BAND, AGE = 1920 * 720 * 4, 1920 * 2 * 4, 2_500_000
RASTER_SUFFIXES = (".bgrx", ".bgrx.zlib")
STAGES = "production acquisition transport reception interpretation composition display".split()
DECODER = ("video.dm", "video.dm.counter", "video.hmi.counter", "video.hmi")
UPLOAD = ("raster_us", "texture_us", "upload_us", "upload_return_us", "wrapper_us")
VISIBILITY = ("media.visibility.fade", "media.visibility.fsg", "media.visibility.gates", "media.visibility.result")
RENDER = ("render.result", "esel.swap.result", "swap.result")
IDENTITY = ("instance", "video_id", "video_capture", "video_host_us",
            "video_frame", "video_screen", "video_sha256", "video_crc32")
BROWSER_VIDEO = {"video_source", "video_capture", "video_host_us", "video_frame", "video_screen",
                 "video_sha256", "video_width", "video_height", "video_format"}
UART = r" UART sampled\s+state 3 context 32 view \d+ focus 8"


def check(condition, message):
    if not condition:
        raise ValueError(message)


def same_source(record, offer):
    return all(record[k] == offer.get(k) for k in IDENTITY if k in record)


def ordered(rows, key):
    result = {}
    last = 0
    for row in rows:
        value = row[key]
        check(type(value) is int and last < value, f"Duplicate or regressing {key} {value}")
        result[value] = row
        last = value
    return result


def sources(directory, rows, mode, video):
    source = ordered(rows, "frame")
    samples, prev, last = 0, None, None
    if mode == "black":
        black = (directory / "source.rgbx").read_bytes()
        check(black == bytes(BAND) and not video, "Invalid black control")
        expected = dict(source="black", sha256=sha256(black).hexdigest(), crc32=crc32(black), bgrx_crc32=crc32(black))
    else:
        expected = dict(source="P3853", hmi="BrowserFpk", dm="mcp_displaymanager", instance=rows[0]["instance"],
                        width=1920, height=2, format="RGBX")
        check(mode == "live" and isinstance(expected["instance"], str) and expected["instance"],
              "Missing P3853 publisher")
    for seq, s in source.items():
        check(expected.items() <= s.items() and seq <= 0xffffffff and 0 <= s["sent_us"] - s["host_us"] <= AGE
              and (not prev or prev["host_us"] <= s["host_us"] and prev["sent_us"] < s["sent_us"]),
              f"Invalid offer {seq}")
        prev = s
        if mode == "live":
            check(s["dm_counter"] == (seq - 1) % 256 and 0 <= s["hmi_counter"] <= 255
                  and re.fullmatch("[0-9a-f]{64}", s["sha256"]), f"Invalid band {seq}")
            path = directory / f"cluster-{seq:06}.rgbx"
            if path.is_file():
                data = path.read_bytes()
                swapped = bytearray(data)
                swapped[0::4], swapped[2::4] = data[2::4], data[0::4]
                check(len(data) == BAND and not any(data[3::4]) and sha256(data).hexdigest() == s["sha256"]
                      and (data[4], data[2004]) == (s["hmi_counter"], s["dm_counter"])
                      and (crc32(data), crc32(swapped)) == (s["crc32"], s["bgrx_crc32"]), f"Bad RGBX {seq}")
                samples += 1
        vid = s.get("video_id")
        if not video or not vid:
            fields = {k: v for k, v in s.items() if k.startswith("video_")}
            if video:
                check(fields == {"video_id": 0, "video_crc32": 0}
                      and all(type(v) is int for v in fields.values()), f"Partial video reference {seq}")
                continue
            if not fields:
                continue
            # A bands-only sender forwards the browser metadata but never assigns an ID or CRC.
            check(mode == "live" and fields.keys() == BROWSER_VIDEO, f"Partial video reference {seq}")
        else:
            check(type(vid) is int and vid > 0 and type(s.get("video_crc32")) is int
                  and 0 <= s["video_crc32"] <= 0xffffffff, f"Invalid video reference {seq}")
        capture, stamp = s["video_capture"], s["video_host_us"]
        check(s["video_source"] == "BrowserFpk" and s["video_frame"] == seq
              and (s["video_width"], s["video_height"], s["video_format"]) == (1920, 720, "BGRX")
              and isinstance(s["video_screen"], str) and s["video_screen"] not in ("", "KOMBI_NATIVE")
              and re.fullmatch("[0-9a-f]{64}", s["video_sha256"])
              and all(type(v) is int and v > 0 for v in (stamp, capture, s["video_frame"],
                                                        s["video_width"], s["video_height"]))
              and stamp <= s["host_us"],
              f"Invalid raster provenance {seq}")
        if last:
            if video:
                same = all(s[k] == last[k] for k in ("video_sha256", "video_crc32"))
                check(vid > last["video_id"] or (vid == last["video_id"] and same), f"Recycled raster {seq}")
            repeat = all(s.get(k) == last.get(k) for k in IDENTITY if k != "video_frame")
            check(stamp >= last["video_host_us"] and (capture > last["video_capture"] or repeat),
                  f"Recycled capture {seq}")
        last = s
    return source, samples


def matched_captures(captures, replies):
    """Consume one response per capture, even when consecutive bodies are identical."""
    posts = defaultdict(deque)
    for r in replies:
        posts[r["sha256"], r["screen"]].append(r["host_us"])
    matched = set()
    for n, s in captures.items():
        times = posts[s["video_sha256"], s["video_screen"]]
        while times and times[0] < s["video_host_us"]:
            times.popleft()
        if times and times[0] <= s["video_host_us"] + AGE:
            times.popleft()
            matched.add(n)
    return matched


def video_posts(log, http, source, saved, out):
    """A 204 can also acknowledge an empty refresh with the same digest and screen."""
    replies = [r for r in log if r["event"] == "video" and r["status"] == 204]
    check(all(r["size"] is None or type(r["size"]) is int and r["size"] in (0, RASTER) for r in replies),
          "Invalid BrowserFpk video POST size")
    full = [r for r in replies if r["size"] == RASTER]
    captures = {s["video_capture"]: s for s in source.values() if s.get("video_capture")}
    measured = matched_captures(captures, full)
    correlated = matched_captures(captures, (r for r in replies if r["size"] != 0))
    bodies = {source[n]["video_capture"] for n in saved}
    out["video_posts"] = dict(accepted=len(replies), full_size=len(full),
                              unknown_size=sum(r["size"] is None for r in replies),
                              matched_captures=len(correlated), with_pixels=len(correlated & bodies),
                              full_size_matches=len(measured))
    check(http.get("/x86/video 204", len(replies)) == len(replies)
          and http.get("raster_accepted", len(full)) == len(full), "BrowserFpk POST count mismatch")
    if captures and out.get("video_enabled") is False:
        check(not saved and captures.keys() == measured, "Unconfirmed browser offer in bands-only capture")
        out["offered_only"] = {"frames": sum("video_capture" in s for s in source.values()),
                               "captures": len(captures), "full_size_matches": len(measured)}
    unmatched = captures.keys() - correlated
    if unmatched:
        out["issues"].append(f"BrowserFpk capture or screen mismatch at {min(unmatched)}")
    if correlated - measured:
        out["issues"].append("Unknown BrowserFpk POST size: a matching digest can also be an empty refresh")


def bind_session(directory, load, source, out, manifests, saved):
    """Keep anonymous RUDI counts historical even if their timestamps look plausible."""
    run, instance = directory.name, next(iter(source.values()))["instance"]
    browser = load("browser")
    session = out["session"] = dict(instance=instance, browser="missing", rudi="missing", bound=False)
    check(all(s.get("run", run) == run and s["instance"] == instance for s in source.values())
          and all(m.get("run", run) == run and m.get("instance", instance) == instance for m in manifests),
          "Foreign run or instance in source manifests")
    for path in directory.glob("media-scenario*.json"):
        scenario = load(path.stem)
        check((scenario["run"], scenario["instance"]) == (run, instance), "Foreign media scenario")
    path = directory / "rudi-browser.jsonl"
    rows, status = read_rows(path)
    session["rudi"] = status
    if rows:
        check(all(r.get("run", run) == run and r.get("instance", instance) == instance for r in rows),
              "Foreign RUDI run or instance")
        session["rudi"] = "bound" if all("instance" in r for r in rows) else "indeterminate"
        if all((directory / f).is_file() for f in ("from-ivi", "from-j285", "uart-timing.log")):
            rudi = analyze_sync(directory)["rudi"]
        else:
            rudi, _ = context_report(path, [])
        start, stop = out["origin_us"], out["origin_us"] + out["end_us"]
        if not any(start <= r["host_us"] <= stop for r in rows):
            session["rudi"] = "outside_observation"
        inserts = [r for r in rudi["requests"] if start <= r["host_us"] <= stop
                   and r.get("context") == 32 and r.get("insert_201")]
        out["reported"]["rudi_audio_201"] = len(inserts)
        out["reported"]["rudi_audio_200"] = sum(r["outcome"] == "accepted" and r["response_us"] <= stop
                                                 for r in inserts)
    if browser is not None:
        check((browser["run"], browser["instance"]) == (run, instance)
              and browser.get("source", "P3853 BrowserFpk") == "P3853 BrowserFpk"
              and not browser.get("running") and not browser.get("error"), "Foreign or unfinished BrowserFpk session")
        log, log_status = read_rows(directory / "browser.jsonl")
        check(log_status in ("ok", "missing") and browser.get("events", len(rows)) == len(rows)
              and all(r.get("run", run) == run and r.get("instance", instance) == instance for r in log),
              "Incomplete or foreign browser log")
        begin, finish = browser.get("started_us", 0), browser.get("stopped_us", float("inf"))
        check(all(begin <= r["host_us"] <= finish for r in (*rows, *log))
              and all(begin <= s.get("video_host_us", s["host_us"]) <= s["host_us"] <= finish
                      for s in source.values()), "Evidence outside BrowserFpk session")
        session["browser"] = "bound"
    session["bound"] = session["browser"] == session["rudi"] == "bound"
    for field in ("rudi_audio_201", "rudi_audio_200"):
        out[field] = out["reported"].get(field) if session["bound"] else None
    if not session["bound"]:
        out["issues"].append(f"Indeterminate source binding: browser={session['browser']}, RUDI={session['rudi']}")
    if browser is not None:
        http = browser.get("http", {})
        if log:
            video_posts(log, http, source, saved, out)
        elif (http.get("raster_accepted") or http.get("/x86/video 204")
              or any(s.get("video_capture") for s in source.values())):
            out["issues"].append("Missing BrowserFpk video POST log")


def corroborate(directory, events, origin, end):
    """Match device log rows one-to-one. The proof borrows its latch's clock."""
    tags = {"CSI start": "csi.start", "CSI frame": "csi.dma", "present": "gpu.present", "proof": "gpu.proof"}
    hexa = "cookie iova band irq dma_crc video_crc live ctx ppgtt ggtt target scan".split()
    logged = defaultdict(list)
    presentations = {}
    excluded = []
    for line in (directory / "qemu.log").read_text(errors="replace").splitlines():
        match = re.match(r"APL (CSI start|CSI frame|present|proof)[ =]", line)
        if not match:
            continue
        name = tags[match[1]]
        row = {k: v if k == "dma" else int(v, 16 if k in hexa else 10)
               for k, v in re.findall(r"(\w+)=([\da-f/]+)", line)}
        if "tsc" in row:
            row["device_tsc"] = row.pop("tsc")
        if name != "gpu.proof":
            row["us"] = row.pop("host_us" if name.startswith("csi") else "us") - origin
            if name == "gpu.present":
                key = row["tick"], row["frame"]
                check(key not in presentations, "Duplicate device presentation")
                presentations[key] = row
            if row["us"] > end:
                continue
        logged[name].append(row)
    # A proof has no timestamp of its own. The device can finish one more
    # scan after observation.end, before the runner closes the guest.
    in_window, seen = [], set()
    for row in logged["gpu.proof"]:
        key = row["tick"], row["frame"]
        check(key in presentations and key not in seen, "Unpaired or duplicate device proof")
        seen.add(key)
        present = presentations[key]
        if present["us"] > end:
            check(present["live"] == row["ggtt"] and present["different"] > 0
                  and 0 < row["draws"] <= present["draws"], "Inconsistent late device proof")
            excluded.append(dict(tick=key[0], frame=key[1], after_end_us=present["us"] - end))
        else:
            in_window.append(row)
    logged["gpu.proof"] = in_window
    for name in tags.values():
        check(len(logged[name]) == len(events[name]), f"Device log count mismatch at {name}")
        for i, (row, event) in enumerate(zip(logged[name], events[name], strict=True), 1):
            if name == "gpu.proof":
                check(presentations[row["tick"], row["frame"]]["us"] == event["us"],
                      "Device proof time differs from the paired presentation")
                row.update(clock_source="matching_latch", us=event["us"], valid=True)
            check(dict(row, name=name, n=i) == event, f"Device log mismatch at {name} #{i}")
    return excluded


def index_events(timeline, totals, end):
    probes = {*DECODER, *VISIBILITY, *RENDER, "cluster.context", "sync.display", "ipu.frame",
              "ipu.get.result", "ipu.buffer.head", "ipu.buffer.enqueue", "lvds.raster",
              "lvds.texture", "lvds.upload", "lvds.upload.return", "lvds.texture.result"}
    probes.update(k for k in totals if k.startswith("media.visibility."))
    events, counts, last = defaultdict(list), Counter(), {}
    for e in timeline:
        name = e["name"]
        if name in probes or name.startswith("media.visibility."):
            probes.add(name)
            counts[name] += 1
            last[name] = e["us"]
            check(e["n"] == counts[name], f"Duplicate or missing event at {name}")
        if 0 <= e["us"] <= end:
            events[name].append(e)
    for name in sorted(probes):
        total = totals[name]
        check(counts[name] == total["count"] and not total["mismatches"]
              and total.get("last_us", last.get(name)) == last.get(name), f"Incomplete sample at {name}")
    check(len({len(events[name]) for name in VISIBILITY}) == 1, "Missing visibility probe")
    for group in zip(*(events[name] for name in VISIBILITY), strict=True):
        check(all(a["n"] == b["n"] and a["us"] <= b["us"] for a, b in zip(group, group[1:])),
              "Unpaired visibility probes")
    return events


def progress(out, name, stamps, reported, required_us):
    """Measure gaps from the first observed event and include the final unfinished interval."""
    if not stamps:
        out["issues"].append(f"No progress at {name}")
        return
    stats = dict(count=len(stamps), first_us=stamps[0], last_us=stamps[-1], span_us=stamps[-1] - stamps[0],
                 tail_us=out["end_us"] - stamps[-1],
                 max_gap_us=max((b - a for a, b in zip(stamps, stamps[1:])), default=0))
    out["continuity"][name] = stats
    if any(reported.get(k, v) != v for k, v in stats.items()):
        out["issues"].append(f"Reported progress disagrees at {name}")
    if (stamps[0] < 0 or stats["span_us"] < required_us or stats["max_gap_us"] > AGE
            or not 0 <= stats["tail_us"] <= AGE):
        out["issues"].append(f"Insufficient progress at {name}")


def replay(timeline, source, records, origin):
    """The queue can retain an old pointer across START, even with a new DMA on that cookie."""
    received, pairs, wrappers, rejected = {}, set(), {}, []
    slots, latest, buffers, mapping, textures, uploads = {}, {}, {}, {}, {}, {}
    head = ready = current = start = None
    previous = 0
    for e in timeline:
        name, us = e["name"], e["us"]
        if name == "csi.start":
            check(e["after"] == len(received), "START disagrees with DMA count")
            latest, buffers, mapping, textures, uploads = {}, {}, {}, {}, {}
            head = ready = current = None
            start = us
        elif name == "csi.dma":
            seq, cookie = e["seq"], e["cookie"]
            s = source[seq]
            vid = s.get("video_id", 0)
            check(start is not None and previous < seq and e["frame"] == e["n"] == len(received) + 1
                  and origin + start <= s["host_us"] <= s["sent_us"] <= origin + us <= s["host_us"] + AGE
                  and e["bytes"] == RASTER + BAND and e["bgrx"] == 1 and cookie and e["iova"]
                  and (not ready or ready["cookie"] != cookie) and e["faults"] == e["invalid"] == 0
                  and (e["band"], e["dma_crc"]) == (s["crc32"], s["bgrx_crc32"])
                  and (e["video_id"], e["video_crc"], e["video_bytes"]) ==
                  (vid, s.get("video_crc32", 0), RASTER if vid else 0), f"Invalid DMA {seq}")
            previous, received[seq] = seq, start
            buffers.pop(mapping.get(cookie), None)
            latest[cookie] = dict(seq=seq, cookie=cookie, dma_us=us)
            if vid:
                latest[cookie].update(video_id=vid, video_crc=e["video_crc"], fresh=s["video_host_us"] >= origin + start)
        elif name == "ipu.buffer.enqueue":
            slot = e["rcx"] + 0x100 + e["rsi"]
            check(slot not in slots and e["rsi"] in range(0, 48, 8), "Overwritten queue slot")
            slots[slot] = latest[e["r13"]]
        elif name == "ipu.buffer.head":
            head = slots.pop(e["address"], None)
            check(e["value"] == (head["cookie"] if head else 0), "Queue head mismatch")
        elif name == "ipu.get.result":
            check(e["rax"] == (head["cookie"] if head else 0), "Dequeue mismatch")
            if head:
                check(not ready, "Overlapping dequeues")
                ready = head if latest.pop(e["rax"], None) is head else None
            head = None
        elif name == "ipu.frame":
            current, ready, va = ready, None, e["rsi"]
            buffers.pop(va, None)
            if not current:
                rejected.append(e["n"])
                continue
            check(va and (e["rdx"], e["r8"]) == (722, 7680)
                  and mapping.setdefault(current["cookie"], va) == va, "Wrong buffer or geometry")
            current.update(n=e["n"], us=us, va=va)
            buffers[va] = current
        elif name in DECODER and current:
            check(name not in current and (name == DECODER[0] or DECODER[DECODER.index(name) - 1] in current),
                  f"Duplicate or out-of-order decoder event {name}")
            current[name] = e["rax"]
            if name == "video.hmi":
                seq = current["seq"]
                s, r = source[seq], records[current["n"]]
                current.update(last_us=us, bands_valid=True)
                check(buffers.get(current["va"]) is current and current["video.dm"] == current[name] == 1
                      and current["video.dm.counter"] == s["dm_counter"]
                      and current["video.hmi.counter"] == s["hmi_counter"]
                      and r.get("video_id", 0) == s.get("video_id", 0) and same_source(r, s)
                      and all(r[k] == current[k] for k in current.keys() - {"raster_us"}), f"Decoder mismatch {seq}")
                pairs.add(seq)
        elif name == "lvds.raster" and current:
            if (e["rsi"], e["rdx"], e["r8"], e["r9"]) == (current["va"], current["cookie"], 1920, 722):
                current["raster_us"] = us
        elif name == "lvds.texture":
            row = buffers.get(e["rdx"])
            textures.pop(e["rsp"], None)
            if row and "raster_us" in row and (e["r11"], e["r9"]) == (0x11f6323, 1920):
                textures[e["rsp"]] = row
                row["texture_us"] = us
        elif name == "lvds.upload":
            row = textures.get(e["rsp"] + 0x70)
            uploads.pop(e["rsp"], None)
            if (row and row is buffers.get(e["r12"]) and (e["r8"], e["r9"], e["rax"], e["r11"])
                    == (1920, 722, 0x1401, 0x17c3200)):
                uploads[e["rsp"]] = row
                row["upload_us"] = us
        elif name == "lvds.upload.return":
            row = uploads.pop(e["rsp"], None)
            if row and row is buffers.get(e["r12"]):
                row["upload_return_us"] = us
        elif name == "lvds.texture.result":
            row = textures.pop(e["rsp"], None)
            if (row and row is buffers.get(row["va"]) and row["seq"] in pairs and e["rax"] & 255 == 1
                    and row.get("upload_return_us", -1) >= row["texture_us"]):
                row.update(wrapper_result=1, wrapper_us=us)
                if row.get("video_id"):
                    check(row.items() <= records[row["n"]].items(), f"Upload mismatch {row['seq']}")
                check(row["seq"] not in wrappers, f"Duplicate wrapper for {row['seq']}")
                wrappers[row["seq"]] = us
    return received, pairs, wrappers, rejected, ready["cookie"] if ready else None


def video_periods(starts, received, refs, fresh, saved, wrappers, origin):
    """Split by the DMA count checked in replay, even when two starts share a timestamp."""
    transfers = list(received)
    periods = []
    for i, start in enumerate(starts):
        first = start["after"]
        end = starts[i + 1]["after"] if i + 1 < len(starts) else len(transfers)
        video = [n for n in transfers[first:end] if n in refs]
        uploaded = [wrappers[n] for n in video if n in wrappers]
        current = [n for n in video if n in fresh]
        credited = [wrappers[n] for n in current if n in saved and n in wrappers]
        periods.append(dict(
            start_us=start["us"], after_dma=first, dma=end - first, video_dma=len(video),
            cached_before_start=len(video) - len(current),
            first_capture_since_start_us=min((refs[n]["video_host_us"] - origin for n in current), default=None),
            last_capture_us=max((refs[n]["video_host_us"] - origin for n in video), default=None),
            matched_wrappers=len(uploaded),
            first_wrapper_us=min(uploaded, default=None), last_wrapper_us=max(uploaded, default=None),
            credited_wrappers=len(credited),
            first_credited_us=min(credited, default=None), last_credited_us=max(credited, default=None)))
    return periods


def decoder_cutoff(timeline, frame, record, source, end):
    """Explain a split final decode without admitting any post-observation samples."""
    seq, n = record.get("seq"), frame["n"]
    if seq not in source or record.get("bands_valid") or record.get("us") != frame["us"]:
        return None
    expected = (1, source[seq]["dm_counter"], source[seq]["hmi_counter"], 1)
    start = timeline.index(frame, bisect_left(timeline, frame["us"], key=lambda e: e["us"]))
    probes = []
    for event in timeline[start + 1:]:
        name = event["name"]
        if name in ("ipu.frame", "csi.start") or (name == "csi.dma" and event["cookie"] == record["cookie"]):
            break
        if name in DECODER:
            probes.append(event)
    if (tuple(e["name"] for e in probes) == DECODER and all(e["n"] == n for e in probes)
            and tuple(e["rax"] for e in probes) == expected and frame["us"] <= end < probes[-1]["us"]):
        return {"diagnostic_only": True, "frame": n, "reported_sequence": seq,
                "start_before_end_us": end - frame["us"], "finish_after_end_us": probes[-1]["us"] - end}
    return None


def index_raster(path, saved, issues, expected=None):
    """Keep the original file for comparison, indexed by the decoded bytes."""
    try:
        data = decode(path)
        digest = sha256(data).hexdigest()
        if expected is None:
            check(not any(data[3::4]), "Nonzero BGRX padding")
        else:
            check(digest == expected, "A1 publication hash mismatch")
        saved[digest] = path, crc32(data)
    except (OSError, ValueError) as exc:
        issues.append(f"{path.name}: {exc}")


def pixels_for(saved, digest):
    path, checksum = saved[digest]
    data = decode(path)
    check(sha256(data).hexdigest() == digest and crc32(data) == checksum, f"Raster changed: {path.name}")
    return data


def scanout(directory, events, published, planes, origin, end, issues):
    planes = publication_planes(directory, planes, published)
    present, proofs = events["gpu.present"], events["gpu.proof"]
    ordered(present, "latch")
    ordered(present, "frame")
    ordered(published, "frame")
    proof = {(p["frame"], p["tick"]): p for p in proofs}
    check(len(proof) == len(proofs), "Duplicate GPU proof")
    good, saved, verified = {}, {}, {}
    for p in present:
        if not p["different"]:
            continue
        q = proof.get((p["frame"], p["tick"]))
        if (q and q["valid"] is True and q["clock_source"] == "matching_latch" and q["us"] == p["us"]
                and q["dma"] == "1350/1350" and q["target"] == q["scan"] and q["ggtt"] == p["live"]
                and 0 < q["draws"] <= p["draws"] and q["pending"] == q["resets"] == p["pending"] == p["resets"] == 0):
            good[p["latch"]] = q["scan"]
    times = [p["us"] for p in present]
    frames = [p["frame"] for p in present]
    stamps = [t for t, _ in planes]
    check(all(a < b for seq in (times, stamps) for a, b in zip(seq, seq[1:])), "Unordered A1 recording")
    check(all(a["monotonic_us"] <= b["monotonic_us"] and a["host_us"] <= b["host_us"]
              for a, b in zip(published, published[1:])), "Unordered A1 publications")
    excluded = Counter()
    images = set()
    for row in published:
        frame, sha, stamp = row["frame"], row["sha256"], row["monotonic_us"]
        when = row["host_us"] - origin
        if not 0 <= stamp - origin <= when < end:
            excluded["outside_observation"] += 1
            continue
        images.add(sha)
        for suffix in RASTER_SUFFIXES:
            path = directory / f"live-{frame:06}{suffix}"
            if path.is_file():
                index_raster(path, saved, issues, sha)
        i = bisect_right(times, stamp - origin)
        j = bisect_right(stamps, stamp)
        if i != bisect_right(frames, frame):
            excluded["latch_time_frame_disagree"] += 1
            continue
        if not i or not j:
            excluded["missing_latch_or_plane"] += 1
            continue
        p, (sample, state) = present[i - 1], planes[j - 1]
        if sample <= origin + p["us"]:
            excluded["plane_not_after_latch"] += 1
        elif i < len(times) and when >= times[i]:
            excluded["publication_after_next_latch"] += 1
        elif not p["frame"] <= state["frame"] <= frame:
            excluded["plane_frame"] += 1
        elif not row["different"] == state["different"] == p["different"] > 0:
            excluded["different"] += 1
        elif (row["category"] != "HYBRID" or row["plane"] != "A1"
              or state["planeEnables"] != ["A1"] or state["blockedMask"]):
            excluded["inactive_plane"] += 1
        elif stamp - sample > AGE or when - p["us"] > AGE:
            excluded["stale"] += 1
        elif sha not in saved or good.get(p["latch"]) != saved[sha][1]:
            excluded["missing_pixels_or_proof"] += 1
        else:
            verified[frame] = dict(latch=p["latch"], latch_frame=p["frame"], publication_frame=frame,
                                   us=p["us"], published_us=when, sha256=sha, crc32=saved[sha][1])
    published_latches = {v["latch"] for v in verified.values()}
    unique = len(published_latches)
    missing = len(images - saved.keys())
    if missing:
        issues.append(f"Missing pixels for {missing} distinct A1 images")
    return dict(valid_latches=len(good), publications=len(verified), distinct_latches=unique,
                latches_without_verified_publication=sorted(good.keys() - published_latches),
                repeated_publications=len(verified) - unique, distinct_images=len(saved),
                compressed_images=sum(path.suffix == ".zlib" for path, _ in saved.values()), missing_images=missing,
                excluded_publications=dict(excluded)), verified, saved


def threshold(p):
    return (0 <= p["control_exact"] and 500 <= p["newly_exact"] <= p["nonblack"] - p["control_exact"]
            and p["nonblack"] <= min(2 * p["newly_exact"], RASTER // 4)
            and 20 <= p["rows"] <= 720 and 20 <= p["columns"] <= 1920
            and 8 <= p["distinct_rgb_capped"] <= min(4096, p["newly_exact"]))


def overlap_reference(source, control, screen):
    rows, columns, colors = set(), set(), set()
    active = same = old = 0
    channels = [struct.iter_unpack("<I", buf) for buf in (source, control, screen)]
    for i, ((s,), (b,), (a,)) in enumerate(zip(*channels, strict=True)):
        s &= 0xffffff
        if s:
            active += 1
            if s == b & 0xffffff:
                old += 1
            elif s == a & 0xffffff:
                same += 1
                rows.add(i // 1920)
                columns.add(i % 1920)
                if len(colors) < 4096:
                    colors.add(s)
    stats = dict(nonblack=active, newly_exact=same, control_exact=old, rows=len(rows),
                 columns=len(columns), distinct_rgb_capped=len(colors))
    return dict(passed=threshold(stats), **stats)


def overlap(source, control, screen):
    """Compare every RGB pixel, keeping temporary arrays local to a strip of rows."""
    buffers = source, control, screen
    if any(memoryview(buf).nbytes != RASTER for buf in buffers):
        return overlap_reference(*buffers)
    try:
        import numpy as np
    except ModuleNotFoundError:
        return overlap_reference(*buffers)

    frames = [np.frombuffer(buf, "<u4").reshape(720, 1920) for buf in buffers]
    active = same = old = rows = 0
    columns = np.zeros(1920, dtype=bool)
    colors = set()
    strip = 60
    for start in range(0, 720, strip):
        s, b, a = (frame[start:start + strip] & 0xffffff for frame in frames)
        nonblack = s != 0
        prior = nonblack & (s == b)
        added = nonblack & ~prior & (s == a)
        active += np.count_nonzero(nonblack)
        old += np.count_nonzero(prior)
        same += np.count_nonzero(added)
        rows += np.count_nonzero(added.any(axis=1))
        columns |= added.any(axis=0)
        if len(colors) < 4096:
            colors.update(np.unique(s[added])[:4096])
    stats = dict(nonblack=int(active), newly_exact=int(same), control_exact=int(old), rows=int(rows),
                 columns=int(np.count_nonzero(columns)), distinct_rgb_capped=min(len(colors), 4096))
    return dict(passed=threshold(stats), **stats)


def reported_matches(composite, capture, records, end, host, origin, issues=None):
    """Reconcile the reports even when the underlying traces and BGRX have expired."""
    matches = []
    seen = set()
    previous = -1
    for activation in composite.get("activations", []):
        begin, stop = activation["request_us"], activation["until_us"]
        check(previous < begin <= stop <= end, "Overlapping or invalid Audio window")
        previous = stop
        for m in activation["matches"]:
            r, a, b = records[m["seq"]], m["a1"], activation["control"]
            pixels, sha = m["pixels"], m["source_sha256"]
            # A new Audio request can reproduce the same bytes, never the same events.
            ids = {("seq", r["seq"]), ("source", begin, sha), ("output", begin, a["sha256"])}
            ids.update((k, a[k]) for k in ("latch", "latch_frame", "publication_frame"))
            check(not ids & seen and sha in capture["raster_counts"] and b["sha256"] != a["sha256"]
                  and m["screen"] not in ("", "KOMBI_NATIVE", "ENTERTAINMENT_FPK_INIT")
                  and sha not in (b["sha256"], a["sha256"]) and b["latch"] < a["latch"]
                  and b["latch_frame"] <= b["publication_frame"] < a["latch_frame"] <= a["publication_frame"]
                  and begin - AGE <= b["us"] <= b["published_us"] < begin <= r["dma_us"] == m["dma_us"]
                  and r["wrapper_us"] == m["wrapper_us"] and r["video_crc"] == m["source_crc32"]
                  and r["fresh"] is True and r["bands_valid"] is True and r["video_id"] > 0 and r["wrapper_result"] == 1
                  and 0 <= a["us"] - r["wrapper_us"] <= AGE and 0 <= a["published_us"] - a["us"] <= AGE
                  and a["published_us"] <= stop <= end and pixels["passed"] is True and threshold(pixels),
                  f"Inconsistent or recycled match {m['seq']}")
            claim = dict(seq=r["seq"], screen=m["screen"], latch=a["latch"], declared_pixels=pixels,
                         wrapper_to_latch_us=a["us"] - r["wrapper_us"],
                         latch_to_publication_us=a["published_us"] - a["us"], recomputed_pixels=None)
            for side in ("MMI", "J285"):
                stamp = activation["uart_us"][side]
                status = [(t - origin, name) for t, name in host if stamp <= t - origin <= a["us"]
                          and name.startswith(side + " UART sampled")]
                if not (status and status[0][0] == stamp and all(re.fullmatch(side + UART, name) for _, name in status)):
                    message = f"Missing or superseded {side} confirmation for match {m['seq']}"
                    if issues is None:
                        raise ValueError(message)
                    issues.append(message)
                    claim.setdefault("unconfirmed_uart", []).append(side)
            check(all(begin <= t <= a["us"] for t in (activation["context_us"], activation["visible_us"][0],
                                                        *activation["uart_us"].values())), "Late context or visibility")
            seen.update(ids)
            matches.append(claim)
    return matches


def first_outputs(verified, start, stop):
    """Include every verified output since the last confirmed return to the cluster."""
    first = {}
    for p in verified.values():
        if start <= p["us"] < stop:
            first.setdefault(p["sha256"], p["us"])
    return first


def verify_display(composite, out, events, source, wrappers, verified, planes, rasters, *, reference=False):
    """Determine ownership before comparing pixels, including candidates K28 did not select."""
    compare = overlap_reference if reference else overlap
    by_seq = {m["seq"]: m for m in out["matches"]}
    origin, end = out["origin_us"], out["end_us"]
    requests = ordered(events["sync.display"], "us")
    gates = ordered(events["media.visibility.gates"], "n")
    check([a["request_us"] for a in composite["activations"]] ==
          [t for t, e in requests.items() if e["rsi"] == 32], "Missing or repeated Audio activation")
    uploads = sorted((us, n) for n, us in wrappers.items())
    times = [us for us, _ in uploads]
    candidates, comparisons = {}, {}
    for activation in composite["activations"]:
        start, b = activation["request_us"], activation["control"]
        stop = next((t for t in requests if t > start), end + 1)
        check(stop - 1 == activation["until_us"], "Wrong Audio window")
        # Inputs remain negative controls even if this window's A1 control fails.
        eligible = {}
        for us, n in uploads:
            s = source[n]
            if not (start <= us < stop and s.get("video_id") and s["video_screen"] != "ENTERTAINMENT_FPK_INIT"):
                continue
            captured = s["video_host_us"] - origin
            if (start <= captured <= us <= captured + AGE
                    and not any(captured < e["us"] <= us for e in events["csi.start"])):
                eligible[n] = captured
                candidates.setdefault(s["video_sha256"], n)

        before = [p for p in verified.values() if p["published_us"] < start]
        prior = next((e for e in reversed(events["cluster.context"]) if e["us"] < start), None)
        if not (before and before[-1].items() <= b.items() and prior and prior["rsi"] == 177
                and prior["us"] <= b["us"]):
            out["issues"].append(f"Unverified Audio control {b['publication_frame']} for request {start}")
            continue
        first = first_outputs(verified, b["us"], stop)
        contexts = {e["us"]: e["rsi"] for e in events["cluster.context"] if start <= e["us"] < stop}
        visibility = {}
        for result in events["media.visibility.result"]:
            if start <= result["us"] < stop:
                gate = gates[result["n"]]
                visibility[result["us"]] = (
                    start <= gate["us"] <= result["us"] and result["rcx"] == 1
                    and (gate["rdi"], gate["rsi"], gate["rdx"], gate["rax"]) == (4, 4, 1, 1))
        check(contexts.get(activation["context_us"]) == 32 and visibility.get(activation["visible_us"][0]),
              "Unconfirmed Audio context or visibility")
        confirmed = max(activation["context_us"], activation["visible_us"][0], *activation["uart_us"].values())

        owners = {}
        for p in verified.values():
            latch = p["us"]
            if not confirmed <= latch <= p["published_us"] < stop:
                continue
            if (next((contexts[t] for t in reversed(contexts) if t <= latch), None) != 32
                    or not next((visibility[t] for t in reversed(visibility) if t <= latch), False)):
                continue
            # A later wrapper supersedes the exact acquisition, even for byte-identical images.
            i = bisect_right(times, latch)
            if not i or times[i - 1] == latch or (i > 1 and times[i - 2] == times[i - 1]):
                continue
            us, n = uploads[i - 1]
            if (n not in eligible or latch - eligible[n] > AGE
                    or any(us < e["us"] <= latch for e in events["csi.start"])):
                continue
            owners[p["publication_frame"]] = n
            comparisons.setdefault((source[n]["video_sha256"], b["sha256"], p["sha256"]), p["latch"])

        for m in activation["matches"]:
            a, seq = m["a1"], m["seq"]
            publication = verified.get(a["publication_frame"])
            if not publication or not publication.items() <= a.items():
                out["issues"].append(f"Unverified A1 publication {a['publication_frame']} for match {seq}")
                continue
            s, sha = source[seq], m["source_sha256"]
            problem = f"Stale or ambiguous raster or output {seq}"
            check(owners.get(a["publication_frame"]) == seq == s["frame"] == s["video_frame"]
                  and same_source(m, s) and ("run" not in m or m["run"] == out.get("run"))
                  and (sha, m["source_crc32"], m["screen"]) == (s["video_sha256"], s["video_crc32"], s["video_screen"])
                  and sha not in planes and wrappers[seq] == m["wrapper_us"],
                  problem)
            first_us = first[a["sha256"]]
            if first_us < wrappers[seq]:
                out["prior_output"] = {
                    "diagnostic_only": True, "seq": seq, "latch": a["latch"],
                    "first_us": first_us, "wrapper_us": wrappers[seq],
                    "lead_us": wrappers[seq] - first_us,
                }
                raise ValueError(problem)
            if by_seq[seq].get("unconfirmed_uart"):
                continue
            by_seq[seq].update({k: s[k] for k in ("instance", "video_id", "video_capture", "video_host_us")})
            pixels = compare(pixels_for(rasters, sha), pixels_for(planes, b["sha256"]),
                             pixels_for(planes, a["sha256"]))
            by_seq[seq]["recomputed_pixels"] = pixels
            check(pixels == m["pixels"] and pixels["passed"], f"Pixel mismatch {seq}")

    # Keep each output's own pre-request control across all Audio windows.
    claimed = {source[n]["video_sha256"] for n in by_seq}
    out["cross_checks"] = 0
    for (owner, control, screen), latch in comparisons.items():
        alternatives = (candidates.keys() if owner in claimed else claimed) - {owner}
        if not alternatives:
            continue
        baseline, output = pixels_for(planes, control), pixels_for(planes, screen)
        for sha in sorted(alternatives):
            crossed = compare(pixels_for(rasters, sha), baseline, output)
            out["cross_checks"] += 1
            check(not crossed["passed"], f"Alternative source {candidates[sha]} also matches A1 latch {latch}")


def audit(directory, out, *, f31=None, reference=False):
    def load(name, default=None):
        path = directory / (name + ".json")
        return json.loads(path.read_bytes()) if path.is_file() else default

    host, timeline = load("host", []), retention.timeline(directory, [])
    cap, comp, render, totals = (load(k, {}) for k in ("capture", "composite", "rendering", "totals"))
    run = load("run", {})
    options = run["options"]
    mode, video = options["csi_input"], options["csi_video"] == "True"
    out.update(input=mode, video_enabled=video)
    experiment = load("experiment", {}).get("args", {})
    check(directory.name == options["name"] == experiment.get("name", directory.name)
          and options["csi_bgrx"] == "True", "Directory, run or experiment disagree or CSI is not BGRX")
    stops = [t for t, name in host if name == "observation.end"]
    ends = [e["us"] for e in timeline if e["name"] == "observation.end"]
    if not timeline and render.get("complete"):
        ends = [render["a1"]["last_us"] + render["a1"]["tail_us"]]
    check(len(stops) == len(ends) == 1, "Missing or duplicate observation.end")
    stop, end, origin = stops[0], ends[0], stops[0] - ends[0]
    out.update(origin_us=origin, end_us=end)
    records = ordered(cap.get("records", []), "n")
    paired = ordered((r for r in records.values() if r.get("bands_valid")), "seq")
    wrapped = [r for r in paired.values() if r.get("fresh") and r.get("wrapper_result") == 1]
    for seq, r in paired.items():
        check(r["video.dm"] == r["video.hmi"] == 1 and r["video.dm.counter"] == (seq - 1) % 256
              and 0 <= r["video.hmi.counter"] <= 255 and 0 <= r["dma_us"] <= r["us"] <= r["last_us"] <= end,
              f"Invalid reported pair {seq}")
    previous_id, previous_crc = 0, None
    for r in wrapped:
        times = [r["us"], *(r[k] for k in UPLOAD), end]
        check(times == sorted(times) and r["video_id"] > 0 and (r["video_id"] > previous_id or
              (r["video_id"], r["video_crc"]) == (previous_id, previous_crc)), "Invalid reported wrapper")
        previous_id, previous_crc = r["video_id"], r["video_crc"]
    out["reported"] = dict(offers=cap.get("producer", {}).get("count"), dma=cap.get("verified_dma"),
                           bands_valid=len(paired) if cap else None, annotations_passed=cap.get("annotations_passed"),
                           video_dma=cap.get("video_dma"), captures=cap.get("video_captures"),
                           distinct_rasters=len(cap.get("raster_counts", {})), video_wrappers=len(wrapped),
                           a1=render.get("dma_crc_ok"), publications=comp.get("matched_publications"),
                           rendering=render.get("passed"), composite=comp.get("passed"))
    if cap:
        check(cap["complete"] is True and cap["decoded"]["count"] == len(paired)
              and len(records) == totals["ipu.frame"]["count"]
              and cap["video_fresh_with_bands_and_wrapper"] == len(wrapped)
              and cap["video_dma"] == sum(cap["raster_counts"].values()), "Capture totals disagree")
    if not timeline or mode == "black":
        out["matches"] = reported_matches(comp, cap, paired, end, host, origin)
    if not timeline:
        out["status"] = "reported_only"
        out["issues"].append("No timeline to bind source pixels to A1. Pixel counts are historical only.")
        return

    with (directory / "lifecycle.trace").open("rb") as stream:
        check(stream.readline().split()[:2] == [b"origin", str(origin).encode()], "Clock origin mismatch")
        stream.seek(max(0, stream.seek(0, 2) - 128))
        footer = re.search(rb"\nend (\d+)\n\Z", stream.read())
        check(footer and int(footer[1]) >= stop, "Truncated lifecycle")
    check(all(a["us"] <= b["us"] for a, b in zip(timeline, timeline[1:])), "Unordered timeline")
    events = index_events(timeline, totals, end)
    forecast = None
    if f31 is not None:
        try:
            forecast = first_textures(*([e["us"] for e in events.get(k, ())]
                                        for k in ("video.hmi", "lvds.texture", "render.frame")))
            f31.update(predictions=len(forecast), forecast_sha256=sha256(
                json.dumps(forecast, separators=(",", ":")).encode()).hexdigest())
            f31["probes"] = f31_probes(directory, timeline, totals, origin)
        except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
            forecast = None
            f31["reason"] = str(exc)
    out["proofs_after_observation"] = corroborate(directory, events, origin, end)
    out["a1"], verified, planes = scanout(directory, events, load("published", []), load("planes", []),
                                          origin, end, out["issues"])
    archive = directory / "cluster-bands.rgbx.gz"
    all_offers = load("cluster-source", [])
    offers = [s for s in all_offers if s["sent_us"] <= stop]
    check(offers, "No CSI offers in observation")
    source, raw = sources(directory, offers, mode, video)
    if mode == "live" and (archive.exists() or load("csi-recording") is not None
                           or ("clock_divisor" in experiment and int(experiment.get("capture_ms", 0)))):
        recording = load("csi-recording", {})
        count = verify_bands(archive, all_offers)
        check(count == recording.get("bands") and recording.get("verified") is True
              and archive.stat().st_size == recording.get("band_bytes"), "Annotation archive mismatch")
        out["band_archive"] = dict(verified=count, observed=len(offers), raw_samples=raw)
        raw = len(offers)
    received, pairs, wrappers, rejected, pending = replay(
        (e for e in timeline if 0 <= e["us"] <= end), source, records, origin)
    if forecast is not None:
        try:
            check(not rejected, "Rejected queue slots")
            histories, reuse = f31_generations(events, pairs)
            observed, open_calls = f31_selections(events, histories, wrappers, end)
            f31.update(f31_compare(events, forecast, source, observed, reuse, open_calls))
            f31["tail"]["open_dequeue_cookie"] = pending
            f31["coverage"]["band_probe_total"] = totals.get("video.buffer", {}).get("count")
            f31.pop("reason", None)
        except (ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
            f31["reason"] = str(exc)
    out.update(offers=len(offers), starts=len(events["csi.start"]), dma=len(received), rejected_dequeues=rejected,
               wrapper_returns=sum(e["rax"] & 255 == 1 for e in events["lvds.texture.result"]),
               audio_requests=sum(e["rsi"] == 32 for e in events["sync.display"]))
    if mode == "black":
        out.update(status="black_control", black_dma=len(received))
        out["band"].update(dict.fromkeys(STAGES[:-1], 0))
        out["raster"] = dict.fromkeys(STAGES, 0)
        return
    check(cap["producer"]["count"] == len(offers) and cap["verified_dma"] == len(received)
          and cap["starts"] == out["starts"], "Source or DMA totals disagree")
    out["band"].update(production=len(source), acquisition=raw, transport=len(offers),
                       reception=len(received), interpretation=len(pairs), composition=len(wrappers))
    rasters = {}
    for prefix in ("csi", "input"):
        for suffix in RASTER_SUFFIXES:
            for path in sorted(directory.glob(f"{prefix}-*{suffix}")):
                index_raster(path, rasters, out["issues"])
    refs = {seq: s for seq, s in source.items() if s.get("video_id")}
    delivered = received.keys() & refs.keys()
    raster_counts = Counter(refs[n]["video_sha256"] for n in delivered)
    check(cap["raster_counts"] == raster_counts
          and cap["video_captures"] == len({refs[n]["video_capture"] for n in delivered}),
          "Video DMA or capture count mismatch")
    fresh = {seq for seq in delivered if refs[seq]["video_host_us"] >= origin + received[seq]}
    saved = {n for n, s in refs.items() if s["video_sha256"] in rasters
             and rasters[s["video_sha256"]][1] == s["video_crc32"]}
    missing = {refs[n]["video_sha256"] for n in delivered - saved}
    out["video_dma"] = dict(total=len(delivered), fresh=len(fresh), decoded=len(fresh & pairs),
                            wrappers=len(fresh & wrappers.keys()), distinct_rasters=len(raster_counts),
                            saved_rasters=len(raster_counts) - len(missing), missing_rasters=len(missing),
                            without_pixels=len(delivered - saved))
    out["video_wrappers"] = len(fresh & saved & wrappers.keys())
    out["video_periods"] = video_periods(events["csi.start"], received, refs, fresh, saved, wrappers, origin)
    out["raster"].update(production=len({s["video_capture"] for s in refs.values()}),
                         acquisition=len({refs[n]["video_capture"] for n in saved}), transport=len(refs),
                         reception=len(fresh & saved), interpretation=len(fresh & saved & pairs),
                         composition=0 if not out["video_wrappers"] else None, display=0)
    if missing:
        out["issues"].append(f"Missing or corrupt source pixels for {len(missing)} distinct DMA rasters")
    # K28 can pair a recycled cookie to a newer DMA. Never reinstate a rejected queue slot.
    excluded = {records[n]["seq"] for n in rejected if records[n].get("bands_valid")}
    out["rejected_pairs"] = sorted(excluded)
    if not rejected and len(pairs) + 1 == len(events["ipu.frame"]) == len(records) and pairs == paired.keys():
        frame = events["ipu.frame"][-1]
        cutoff = decoder_cutoff(timeline, frame, records[frame["n"]], source, end)
        if cutoff:
            out["decoder_cutoff"] = cutoff
    check(pairs == paired.keys() - excluded and len(pairs) + len(rejected) == len(events["ipu.frame"])
          and cap.get("unconsumed_dma", len(received) - len(paired)) == len(received) - len(paired),
          "Missing or extra decoded sequence")
    if pending or cap.get("open_dequeue"):
        out["issues"].append(f"Open dequeue at observation end: replay={pending}, reported={cap.get('open_dequeue')}")
    expected = {n: r["wrapper_us"] for n, r in paired.items()
                if r.get("video_id") and r.get("wrapper_result") == 1 and n not in excluded}
    video_pairs = len(delivered & paired.keys())
    check(cap.get("video_with_valid_bands", video_pairs) == video_pairs
          and cap.get("video_wrapper_success", len(expected)) == len(expected)
          and expected == {n: t for n, t in wrappers.items() if n in refs}
          and fresh & wrappers.keys() == {r["seq"] for r in wrapped} - excluded,
          "Missing or extra video pair or wrapper")
    if rejected:
        out["issues"].append("Rejected queue slots invalidate decoder and wrapper coverage")
    elif not (len(events["ipu.buffer.head"]) == len(events["ipu.get.result"])
              and all(len(events[name]) == len(pairs) for name in DECODER)
              and len(events["lvds.upload"]) == len(events["lvds.upload.return"])
              and len(events["lvds.texture"]) == len(events["lvds.texture.result"])
              == out["wrapper_returns"] == len(wrappers)):
        out["issues"].append("Incomplete decoder or wrapper coverage")

    active = [p for p in events["gpu.present"] if p["different"]]
    if (len(active) != out["a1"]["valid_latches"] or len(active) != len(events["gpu.proof"])
            or render.get("dma_crc_total", len(active)) != len(active)
            or any(b["latch"] != a["latch"] + 1 for a, b in zip(active, active[1:]))):
        out["issues"].append("Incomplete A1 latch coverage")
    required = int(options.get("require_render", cap.get("requested_s", 0)))
    check(required >= 0 and all(r.get("requested_s", required) == required for r in (cap, render)),
          "Inconsistent requested duration")
    out["continuity"] = {}
    streams = {
        "producer": ([s["host_us"] - origin for s in offers], cap["producer"]),
        "transport": ([s["sent_us"] - origin for s in offers], {}),
        "dma": ([e["us"] for e in events["csi.dma"]], cap.get("dma", {})),
        "decoded": ([r["last_us"] for n, r in paired.items() if n in pairs], cap["decoded"] if not excluded else {}),
        "wrapper": (list(wrappers.values()), {}),
        "a1": ([p["us"] for p in active], render["a1"]),
        "gpu.proof": ([p["us"] for p in events["gpu.proof"]], render.get("dma", {})),
        "publication": ([p["published_us"] for p in verified.values()], {}),
    }
    if "work" in render:
        work = [p["us"] for i, p in enumerate(active)
                if not i or (p["draws"] > active[i - 1]["draws"] and p["fragments"] > active[i - 1]["fragments"])]
        streams["gpu.work"] = work, render["work"]
    for name in RENDER:
        stamps = [e["us"] for e in events[name] if e["rax"] == (0 if name == "render.result" else 1)]
        if len(stamps) != len(events[name]):
            out["issues"].append(f"Failed call at {name}")
        streams[name] = stamps, render.get("esel", {}) if name == "esel.swap.result" else {}
    for name, (stamps, report) in streams.items():
        progress(out, name, stamps, report, required * 1_000_000)
    bind_session(directory, load, source, out,
                 (run, options, experiment, cap, comp, render, *records.values(), *comp.get("activations", [])), saved)
    # A bad display claim must not hide independent transport and scanout measurements.
    upstream_ok = not out["issues"]
    out["matches"] = reported_matches(comp, cap, paired, end, host, origin, out["issues"])
    if out["matches"]:
        check(out["session"]["bound"] and video and raw and all(m["seq"] in fresh for m in out["matches"]),
              "Missing session-bound fresh source evidence")
        uart = ("MMI UART sampled", "J285 UART sampled")
        check([(t - origin, name) for t, name in host if origin <= t <= stop and name.startswith(uart)]
              == [(e["us"], e["name"]) for e in timeline if 0 <= e["us"] <= end and e["name"].startswith(uart)],
              "Host and timeline UART samples disagree")
        check(render["complete"] is True and render["dma_crc_ok"] == out["a1"]["valid_latches"]
              and render["a1"]["last_us"] + render["a1"]["tail_us"] == end
              and out["audio_requests"] == len(comp["activations"]) and all(a["matches"] for a in comp["activations"]),
              "Incomplete display evidence")
        if upstream_ok:
            verify_display(comp, out, events, source, wrappers, verified, planes, rasters, reference=reference)
        if not out["issues"]:
            out["raster"]["composition"] = out["raster"]["display"] = len(out["matches"])
    out["passed"] = bool(out["raster"]["display"] and not out["issues"] and cap["annotations_passed"] is True
                         and all(r.get("passed") is True and not r.get("failures") for r in (cap, comp, render)))
    out["status"] = "verified" if out["passed"] else "unverified" if refs else "band_only"


def first_textures(hmi_us, texture_us, render_us):
    """F31. No identities enter this function. Ordinals in each stream start at one."""
    for name, times in (("HMI", hmi_us), ("T", texture_us), ("render", render_us)):
        check(times and all(type(t) is int and t >= 0 for t in times)
              and all(a < b for a, b in zip(times, times[1:])), f"Missing or ambiguous {name} times")
    forecast = []
    last_h = last_frame = 0
    for i, t in enumerate(texture_us, 1):
        h, frame = bisect_left(hmi_us, t), bisect_left(render_us, t)
        check(frame and t not in hmi_us[h:h+1] and t not in render_us[frame:frame+1],
              f"Unresolved clock boundary at T{i}")
        if frame != last_frame:
            check(h > last_h, f"No new HMI at first T{i}")
            forecast.append((i, t, frame, last_h, h, max(last_h + 1, h - 3)))
        # Count from the immediately preceding T, including intra-frame calls.
        last_h, last_frame = h, frame
    return forecast


def f31_probes(directory, timeline, totals, origin):
    """Check selected raw samples, including those outside the observation window."""
    retention.check_run(directory)
    probes = {*DECODER, "render.frame", "ipu.frame", "ipu.get.result", "ipu.buffer.head",
              "ipu.buffer.enqueue", "lvds.raster", "lvds.texture", "lvds.upload",
              "lvds.upload.return", "lvds.texture.result"}
    entries = json.loads((directory / "sites.json").read_bytes())
    if ("video.buffer" in totals or any(s["label"] == "video.buffer" for s in entries)
            or any(e["name"] == "video.buffer" for e in timeline)):
        probes.add("video.buffer")
    sites = {str(i): s for i, s in enumerate(entries) if s["label"] in probes}
    check(len(sites) == len(probes) and {s["label"] for s in sites.values()} == probes,
          "Missing or duplicate F31 probe")
    expected, last, summaries = {}, {}, {}
    for e in timeline:
        name = e["name"]
        if name not in probes:
            continue
        previous = last.get(name, 0)
        check(e["us"] >= 0 and previous < e["n"] <= totals[name]["count"]
              and (name == "video.buffer" or e["n"] == previous + 1),
              f"Missing or duplicate {name} #{e['n']}")
        last[name] = e["n"]
        expected[name, e["n"]] = e
    for name in probes:
        total = totals[name]
        check(not total["mismatches"] and total["translations"] > 0
              and (name == "video.buffer" or (last.get(name) == total["count"]
                   and expected[name, last[name]]["us"] == total["last_us"])), f"Incomplete {name}")
    # vCPUs can flush out of order. Match by probe and ordinal, never by file position.
    with (directory / "lifecycle.trace").open() as stream:
        check(stream.readline().split()[:2] == ["origin", str(origin)], "Wrong F31 clock origin")
        for line in stream:
            kind, index, *values = line.split()
            if kind == "end":
                check(not values and not stream.readline()
                      and all((s["last_us"] or 0) <= int(index) - origin for s in summaries.values()),
                      "Unexpected F31 trace end")
                break
            check(kind != "origin", "Duplicate F31 trace origin")
            if index not in sites or kind == "boot":
                continue
            name, regs = sites[index]["label"], sites[index]["regs"]
            if kind == "sum":
                count, stamp, translations, mismatches = map(int, values)
                check(name not in summaries, f"Duplicate summary for {name}")
                summaries[name] = dict(count=count, last_us=stamp-origin if count else None,
                                       translations=translations, mismatches=mismatches)
                continue
            when, cpu, n = map(int, values[:3])
            sample = dict(us=when-origin, name=name, cpu=cpu, n=n)
            if kind == "rd" and regs == ["mem"]:
                address, size, value, pa, device = values[3:]
                sample.update(access=kind, address=int(address, 16), size=int(size), value=int(value, 16),
                              pa=int(pa, 16), device=device)
            else:
                check(kind == "pc" and regs != ["mem"], f"Wrong event type at {name}")
                sample.update((k, int(v, 16)) for k, v in zip(regs, values[3:], strict=True))
            check(0 <= cpu < 8 and sample == expected.pop((name, n), None), f"Raw trace mismatch at {name} #{n}")
        else:
            raise ValueError("Missing F31 trace end")
    check(not expected and summaries == {k: totals[k] for k in probes}, "Missing raw F31 data or summary mismatch")
    return len(probes)


def f31_generations(events, pairs):
    """Align the successful replay prefix. A new DMA already invalidates the old VA at D."""
    dma, rasters, frames, hmi = (events[k] for k in ("csi.dma", "lvds.raster", "ipu.frame", "video.hmi"))
    count = len(hmi)
    check(len(events["csi.start"]) == 1 and events["csi.start"][0]["after"] == 0,
          "Expected a single uninterrupted CSI stream")
    check(count <= len(rasters) <= len(frames) <= len(dma) and len(frames) <= count + 1
          and all(count <= len(events[k]) <= len(frames) for k in DECODER)
          and len(pairs) == count and pairs == {d["seq"] for d in dma[:count]},
          "Unresolved decoder gap or duplicate pair")
    slots = {}
    for i, (d, r, frame, h) in enumerate(zip(dma, rasters, frames, hmi), 1):
        slot = (d["iova"], r["rsi"])
        check(i == d["frame"] == r["n"] == h["n"] == frame["n"] and d["cookie"] == r["rdx"]
              and r["rsi"] == frame["rsi"] and (r["r8"], r["r9"]) == (1920, 722)
              and d["us"] <= frame["us"] <= r["us"] <= h["us"]
              and slots.setdefault(d["cookie"], slot) == slot, f"Unresolved buffer at HMI #{i}")
    check(len(slots) == len({va for _, va in slots.values()}) == len({io for io, _ in slots.values()}) == 6,
          "Expected six unique cookie/IOVA/VA mappings")
    histories, reuse = defaultdict(list), {}
    for d in dma:
        check(d["cookie"] in slots and slots[d["cookie"]][0] == d["iova"], "Unmapped CSI DMA")
        history = histories[slots[d["cookie"]][1]]
        if history:
            check(history[-1][0] < d["us"], "Simultaneous DMA reuse")
            reuse[history[-1][1]] = d["us"]
        history.append((d["us"], d["frame"]))
    return histories, reuse


def f31_selections(events, histories, wrappers, end):
    """Identify T/U generations independently. Keep a final unreturned call right-censored."""
    textures, uploads, returns, results = (events[k] for k in (
        "lvds.texture", "lvds.upload", "lvds.upload.return", "lvds.texture.result"))
    calls = [u for u in uploads if (u["r8"], u["r9"]) == (1920, 722)]
    check(len(uploads) - len(returns) in (0, 1)
          and len(results) <= len(calls) <= len(textures) <= len(results) + 1,
          "Unresolved T/U/R/W counts")
    for i, r in enumerate(returns):
        u = uploads[i]
        check((u["rsp"], u["r12"]) == (r["rsp"], r["r12"]) and u["us"] <= r["us"]
              and (i+1 == len(uploads) or r["us"] < uploads[i+1]["us"]), f"Ambiguous GL return #{i+1}")
    samples = {b["n"]: b for b in events.get("video.buffer", ())}
    check(all(1 <= i <= len(results) for i in samples), "Unpaired video.buffer")
    observed, completed, pending = [], {}, []
    for i, (t, u) in enumerate(zip(textures, calls), 1):
        va, stamp = t["rdx"], t["us"]
        history = histories.get(va, ())
        j = bisect_left(history, (stamp,))
        check(j and (t["r11"], t["r9"]) == (0x11f6323, 1920) and va == u["r12"]
              and t["rsp"] == u["rsp"] + 0x70 and (u["rax"], u["r11"]) == (0x1401, 0x17c3200)
              and stamp <= u["us"], f"Unresolved T{i}/U{u['n']}")
        n = history[j-1][1]
        seq = events["csi.dma"][n-1]["seq"]
        check((not observed or n > observed[-1]) and n <= len(events["video.hmi"])
              and events["video.hmi"][n-1]["us"] < stamp, f"Duplicate, regressing or premature selection at T{i}")
        observed.append(n)
        returned = u["n"] <= len(returns)
        last = returns[u["n"]-1]["us"] if returned else u["us"]
        if i <= len(results):
            w = results[i-1]
            check(returned and last <= w["us"] and w["rsp"] == t["rsp"] and w["rax"] & 255 == 1
                  and (i == len(textures) or w["us"] < textures[i]["us"]), f"Ambiguous wrapper T{i}")
            last = completed[seq] = w["us"]
            if i in samples:
                b = samples[i]
                check(b["us"] >= last and (i == len(textures) or b["us"] < textures[i]["us"])
                      and (b["rdx"], b["rcx"]) == (va + RASTER, BAND),
                      f"Second band read differs at T{i}")
                last = b["us"]
        else:
            pending.append(dict(seq=seq, texture=i, upload=u["n"], missing="W" if returned else "R,W",
                                since_upload_us=end-u["us"]))
        check(j == len(history) or history[j][0] > last, f"Generation overwritten during T{i}")
    check(completed == wrappers, "T/U/R/W identities disagree with queue replay")
    if len(calls) < len(textures):
        pending.append(dict(texture=len(textures), missing="U,R,W", since_texture_us=end-textures[-1]["us"]))
    if len(returns) < len(uploads) and (uploads[-1]["r8"], uploads[-1]["r9"]) != (1920, 722):
        pending.append(dict(other_upload=uploads[-1]["n"], missing="R", since_upload_us=end-uploads[-1]["us"]))
    return observed, pending


def f31_compare(events, forecast, source, observed, reuse, pending):
    dma, hmi = events["csi.dma"], events["video.hmi"]
    groups = {key: dict(predictions=0, compared=0, matches=0, wrappers=0, distinct_live=0,
                        distinct_live_matches=0, repeated_va=0, recycled=0, skipped=0, skipped_recycled=0)
              for key in ("N<4", "N=4", "N>4")}
    first = {row[0]: row for row in forecast}
    details, inside, skipped, carry = [], [], [], []
    selected = set()
    for i in range(1, len(events["lvds.texture"]) + 1):
        previous = observed[i-2] if i > 1 else 0
        actual = observed[i-1] if i <= len(observed) else None
        gap = dma[previous:actual-1] if actual else []
        if actual:
            selected.add(dma[actual-1]["seq"])
        if i not in first:
            inside.extend(d["seq"] for d in gap)
            continue
        _, stamp, frame, start, h, predicted = first[i]
        count = h - start
        group = groups["N<4" if count < 4 else "N=4" if count == 4 else "N>4"]
        group["predictions"] += 1
        if not actual:
            continue
        if previous != start:
            carry.append(dict(texture=i, previous_selected=previous, previous_hmi=start))
        distinct = len({d["cookie"] for d in dma[start:h]})
        offsets = [reuse[n] - stamp for n in range(start+1, h+1) if n in reuse]
        check(0 not in offsets, f"DMA boundary tied at T{i}")
        recycled = sum(delta < 0 for delta in offsets)
        live = distinct == count and not recycled
        group["compared"] += 1
        group["matches"] += actual == predicted
        group["wrappers"] += i <= len(events["lvds.texture.result"])
        group["distinct_live"] += live
        group["distinct_live_matches"] += live and actual == predicted
        group["repeated_va"] += distinct < count
        group["recycled"] += bool(recycled)
        group["skipped"] += len(gap)
        group["skipped_recycled"] += sum(reuse.get(d["frame"], stamp) < stamp for d in gap)
        skipped.extend(d["seq"] for d in gap)
        if count > 4 or actual != predicted or gap:
            details.append(dict(texture=i, render=frame, count=count, distinct_va=distinct,
                                recycled=recycled, first_hmi_age_us=stamp-hmi[start]["us"],
                                predicted_seq=dma[predicted-1]["seq"], observed_seq=dma[actual-1]["seq"],
                                skipped=[d["seq"] for d in gap],
                                skipped_reuse_us=[reuse[d["frame"]]-stamp if d["frame"] in reuse else None
                                                  for d in gap]))
    refs = {d["seq"]: source[d["seq"]]["video_sha256"] for d in dma if d["video_id"]}
    selected_refs = {refs[s] for s in selected if s in refs}
    selected_ids = {source[s]["video_id"] for s in selected if s in refs}
    video_gaps = sorted(refs.keys() & set(skipped + inside))
    matches = sum(g["matches"] for g in groups.values())
    compared = sum(g["compared"] for g in groups.values())
    live_five = sum(d["count"] == d["distinct_va"] == 5 and not d["recycled"] for d in details)
    complete = compared == len(first) and len(observed) == len(events["lvds.texture"])
    limits = []
    if not complete:
        limits.append("Not all texture calls reached a confirmed upload")
    if carry:
        limits.append("Previous render left HMI pairs outstanding")
    if not groups["N=4"]["distinct_live"] or not live_five:
        limits.append("Need both four and five distinct live generations")
    status = "contradicted" if matches != compared else "inconclusive" if limits else "consistent"
    last = observed[-1] if observed else 0
    return dict(status=status, limits=limits, predictions=len(first), compared=compared, matches=matches, groups=groups,
                distinct_live_five=live_five, details=details, carry=carry, inside_skipped=inside,
                coverage=dict(renders=len(events["render.frame"]), dma=len(dma), paired=len(hmi),
                              textures=len(events["lvds.texture"]), selected=len(observed),
                              wrappers=len(events["lvds.texture.result"]),
                              band_samples=len(events.get("video.buffer", ())),
                              uploads=len(events["lvds.upload"]), returns=len(events["lvds.upload.return"]),
                              other_uploads=len(events["lvds.upload"])-len(observed)),
                video=dict(dma=len(refs), distinct_ids=len({d["video_id"] for d in dma if d["video_id"]}),
                           distinct_source_hashes=len(set(refs.values())), selected=len(refs.keys() & selected),
                           skipped=video_gaps,
                           skipped_hash_also_selected=[s for s in video_gaps if refs[s] in selected_refs],
                           skipped_id_also_selected=[s for s in video_gaps if source[s]["video_id"] in selected_ids]),
                tail=dict(unpaired_dma=[d["seq"] for d in dma[len(hmi):]],
                          paired_without_confirmed_selection=[d["seq"] for d in dma[last:len(hmi)]],
                          open_calls=pending))


def analyze(directory: Path, *, f31=False, reference=False) -> dict:
    out = dict(run=directory.name, clock="CLOCK_MONOTONIC", status="incomplete", passed=False,
               band=dict.fromkeys(STAGES), raster=dict.fromkeys(STAGES), matches=[], issues=[])
    unavailable = "Replay unavailable or incomplete"
    if f31:
        out["f31"] = dict(status="inconclusive", diagnostic_only=True, reason=unavailable)
    try:
        audit(directory, out, f31=out.get("f31"), reference=reference)
    except (OSError, EOFError, ZlibError, ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
        out["issues"].append(f"{type(exc).__name__}: {exc}")
        if f31 and out["f31"].get("reason") == unavailable:
            out["f31"]["reason"] = f"Upstream validation failed: {exc}"
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--f31", action="store_true", help="Compare first-texture choices with timing-only forecasts")
    parser.add_argument("--reference", action="store_true", help="Use the original scalar RGB comparison")
    args = parser.parse_args()
    report = analyze(args.directory, f31=args.f31, reference=args.reference)
    print(json.dumps(report, allow_nan=False, indent=2))
    raise SystemExit(not report["passed"])
