"""One row per confirmed A1 publication and per acknowledged film offer. No inferred source frames."""
import json
import lzma
import zlib

import numpy as np

import audit
from bench_movie import SHA, decode, canvas
from navigation_session import mark
import dials


def get(path):
    return json.loads(path.read_bytes())


def interruptions(log, video, vehicles, acks, instruments, incoming, origin):
    """Every resumed segment needs a new, timely 0 km/h exchange after the interruption."""
    assert log["instance"] == video["instance"] and log["version"] == 1 and log["origin"] == "CLOCK_MONOTONIC"
    requests = {v["seq"]: v for v in vehicles if v["name"] == "vehicle.request"}
    last = video["start_us"]
    for gap in log["gaps"]:
        stop, resume = gap["stop_us"], gap["resume_us"]
        assert last is not None and last <= stop and gap["reason"] == "stale SPI acknowledgement"
        assert gap["pending"] == gap["last_ack"] + 1 and requests[gap["pending"]]["issued_us"] <= stop
        assert gap["last_ack_us"] == acks[gap["last_ack"]]["host_us"] < stop - 1500000
        assert not any(stop <= s["video_host_us"] and (resume is None or s["video_host_us"] < resume)
                       for s in incoming.values())
        if resume is not None:
            seq = gap["new_ack"]
            command, ack, wire = requests[seq], acks[seq], instruments[seq]
            assert seq > gap["pending"] and stop <= gap["new_request_us"] == command["issued_us"]
            assert command["issued_us"] <= command["host_us"] <= wire["us"] + origin
            assert wire["us"] + origin <= ack["host_us"] == gap["new_ack_us"] <= resume
            assert ack["host_us"] - command["issued_us"] <= 1500000 and resume - ack["host_us"] <= 1500000
            assert command["tach_rpm"] == ack["tach_rpm"] == wire["rpm"] and wire["speed"] == 0
        last = resume
    return log["gaps"]


def assess(root, film, x):
    name = root.name
    t0 = x["origin"]
    with lzma.open(root / "timeline.json.xz") as f:
        events = json.load(f)
    video = get(root / "movie.json")
    assert video["source"] == "SIMULATED" and video["sha256"] == SHA
    vehicles = get(root / "vehicle.json")
    assert all(v["speed_kmh"] == 0 and v["instance"] == video["instance"] for v in vehicles)
    acks = {v["seq"]: v for v in vehicles if v["name"] == "vehicle.spi_ack"}
    instruments = {e["command"]: e for e in events if e["name"] == "kss.instruments" and e["command"]}
    assert instruments and all(e["speed"] == 0 for e in instruments.values())
    speed = [e["value"] for e in events if e["name"] == "speed.raw"]
    assert speed and set(speed) == {0}, set(speed)
    sources = get(root / "cluster-source.json")
    incoming = {s["video_id"]: s for s in sources if s.get("video_source") == "SIMULATED-FILM"}
    frames = decode(film)
    offers = []
    for index, src in incoming.items():
        when = src["video_host_us"]
        assert video["start_us"] <= when and (not video["stop"] or when < video["stop"]["host_us"])
        lap, n = divmod((when - video["start_us"]) * 30 // 1000000, 240)
        assert lap == src["movie_loop"] and n == src["movie_index"]
        assert zlib.crc32(frames[n]) == src["movie_bgr_crc32"]
        ack = acks[src["movie_ack"]]
        wire = instruments[ack["seq"]]
        assert ack["host_us"] == src["movie_ack_us"] and src["movie_kmh"] == 0
        assert wire["rpm"] == ack["tach_rpm"] == src["movie_rpm"]
        assert 0 <= when - ack["host_us"] <= 1500000 and 0 <= when - src["movie_vehicle_us"] <= 1000000
        assert wire["us"] <= ack["host_us"] - t0
        raster = mark(canvas(frames[n]), index)
        assert zlib.crc32(raster) == src["video_crc32"] and audit.sha(raster) == src["video_sha256"]
        offers.append(dict(id=index, seq=src["frame"], when_us=when-t0, loop=lap, file_frame=n,
                           file_crc=src["movie_bgr_crc32"], csi_crc=src["video_crc32"],
                           ack=ack["seq"], ack_age_us=when-ack["host_us"], rpm=ack["tach_rpm"]))
    saves = [e for e in events if e["name"] == "rpm.store"]
    present = [e["us"] for e in events if e["name"] == "gpu.present" and e["us"] <= x["end"]]
    report = dict(name=name, video=video, speed_raw_zero=len(speed), kss=len(instruments), ack=len(acks),
                  offered=len(offers), id2=x["navi_id2"], verified=[], offers=offers)
    if (root / "movie-gaps.json").exists():
        report["interruptions"] = interruptions(get(root / "movie-gaps.json"), video, vehicles,
                                                acks, instruments, incoming, t0)
    # Retain frame-number glyphs and decimal seconds, independent of the two-row input marker.
    digits = np.ascontiguousarray(frames[:, 120:240, 475:570, :])
    digits = digits.astype(np.uint32) @ np.array([1, 256, 65536], dtype=np.uint32)
    rows = report["verified"]
    for row in x["a1"]:
        if not row.get("matched") or row["marker"] not in incoming:
            continue
        src = incoming[row["marker"]]
        assert src["frame"] == row["seq"] and row["fsg_read"] == row["fsg"] == 0
        raw = audit.capture.decode(root / row["file"])
        assert audit.sha(raw) == row["a1_sha"]
        panel = audit.rgb(raw)
        rank = (digits == panel[300:420, 1115:1210]).sum(axis=(1, 2))
        n = src["movie_index"]
        rivals = np.delete(rank, n)
        needle = dials.read(raw)
        store = next(e for e in reversed(saves) if e["us"] <= row["latch_us"])
        rows.append(dict(frame=row["frame"], ordinal=row["index"], at=row["sample_us"], latch=row["latch_us"],
                         a1_crc=row["a1_crc"], seq=row["seq"], video_id=row["marker"], csi_crc=row["video_crc"],
                         loop=src["movie_loop"], file_frame=n, file_crc=src["movie_bgr_crc32"],
                         digits_exact=int(rank[n]), best_other=int(rivals.max()), digits_unique=bool(rank[n] > rivals.max()),
                         roi_exact=row["roi_exact"], wrapper_us=row["wrapper_us"], dma_us=row["dma_us"],
                         ack=src["movie_ack"], rpm_input=src["movie_rpm"], rpm_register=store["value"] & 65535,
                         rpm_store_us=store["us"], dials=needle))
    if rows:
        first, last = rows[0], rows[-1]
        a, b = first["at"], last["at"]
        times = [t for t in present if a <= t <= b]
        span = b - a
        pauses = [(u, v) for u, v in zip(present, present[1:]) if v-u > 2500000 and v > a and u < b]
        clean = span - sum(min(v, b) - max(u, a) for u, v in pauses)
        pubs = get(root / "published.json")[first["ordinal"]:last["ordinal"]+1]
        changed = sum(u["video_id"] != v["video_id"] for u, v in zip(rows, rows[1:]))
        report["clip"] = dict(start=a, end=b, span=span, sampled=len(pubs), samples_distinct=len({p["sha256"] for p in pubs}),
                              gpu_present=len(times), k28_pauses=pauses, active_us=clean, verified=len(rows),
                              ids=len({e["video_id"] for e in rows}), file_frames=len({e["file_frame"] for e in rows}),
                              glyphs_unique=sum(e["digits_unique"] for e in rows), changes=changed,
                              counted_hz=round(changed*1e6/span, 5) if span else None,
                              excluding_pauses_hz=round(changed*1e6/clean, 5) if clean else None)
    records = ledger(root, report, t0, events, frames, pubs) if rows else []
    return report, records


def ledger(root, check, origin, events, frames, pub):
    """Match even repeated A1 samples, separating wire evidence from complete GPU attribution."""
    pts = [dict(frame=q["frame"], pts_us=q["plane_sample_us"] - pub[0]["plane_sample_us"],
                sample_us=q["plane_sample_us"], source_sha256=q["sha256"]) for q in pub]
    full = {row["frame"]:row for row in check["verified"]}
    offers = {row["id"]:row for row in check["offers"]}
    source = get(root / "cluster-source.json")
    dma = {e["seq"]:e for e in events if e["name"] == "csi.dma"}
    glyphs = frames[:, 120:240, 475:570, :].astype(np.uint32) @ np.array([1, 256, 65536], dtype=np.uint32)
    paths = {}
    for q in get(root / "published.json"):
        path = root / f'live-{q["frame"]:06}.bgrx.zlib'
        if path.is_file():
            paths[q["sha256"]] = path
    rows = []
    maps = {s["video_id"]: s for s in source if s.get("video_source") == "OPEN-MAP"}
    for i, t in enumerate(pts):
        buf = audit.capture.decode(paths[t["source_sha256"]])
        assert audit.sha(buf) == t["source_sha256"]
        rgb = audit.rgb(buf)
        marker = audit.decode_marker(rgb)
        if marker not in offers and check.get("interruptions") and marker in maps:
            m = maps[marker]
            assert any(g["stop_us"] <= m["sent_us"] and
                       (g["resume_us"] is None or m["host_us"] <= g["resume_us"]) for g in check["interruptions"])
            o = dict(seq=m["frame"], when_us=m["video_host_us"]-origin, csi_crc=m["video_crc32"])
        else:
            o = offers[marker]
        src, wire = source[o["seq"]-1], dma[o["seq"]]
        assert wire["video_id"] == marker and wire["video_crc"] == o["csi_crc"] == src["video_crc32"]
        assert wire["band"] == src["crc32"] and wire["dma_crc"] == src["bgrx_crc32"]
        assert o["when_us"] <= wire["us"] <= t["sample_us"] - origin and not wire["faults"] and not wire["invalid"]
        assert wire["video_bytes"] == 5529600 and wire["bytes"] == 5544960 and wire["cookie"] and wire["bgrx"] == 1
        if marker in maps:
            image = audit.capture.decode(root / f"csi-{marker:04}.bgrx.zlib")
            assert audit.sha(image) == src["video_sha256"] and zlib.crc32(image) == wire["video_crc"]
            assert (audit.rgb(image)[audit.ROI] == rgb[audit.ROI]).mean() >= .80
            rows.append(dict(packet=i, pts_us=t["pts_us"], frame=t["frame"], raw_a1_crc32=f"{zlib.crc32(buf):08x}",
                             video_id=marker, dma_seq=o["seq"], csi_crc32=f'{o["csi_crc"]:08x}',
                             chain="map", us_from_offer=t["sample_us"] - origin - o["when_us"]))
            continue
        scores = (rgb[300:420, 1115:1210] == glyphs).sum(axis=(1, 2))
        n = o["file_frame"]
        assert scores[n] > np.delete(scores, n).max()
        needle = dials.read(buf)
        proof = full.get(t["frame"], {})
        if proof:
            assert proof["video_id"] == marker and proof["a1_crc"] == zlib.crc32(buf)
        rows.append(dict(packet=i, pts_us=t["pts_us"], frame=t["frame"], raw_a1_crc32=f"{zlib.crc32(buf):08x}",
                         video_id=marker, dma_seq=o["seq"], csi_crc32=f'{o["csi_crc"]:08x}',
                         loop=o["loop"], source_index=n, source_bgr24_crc32=f'{o["file_crc"]:08x}',
                         glyphs_exact=int(scores[n]), next_best=int(np.delete(scores, n).max()),
                         ack=o["ack"], rpm_ack=o["rpm"], rpm_register=proof.get("rpm_register", ""),
                         rpm_visual=(needle["rpm"] or {}).get("reading",""), kmh_visual=(needle["kmh"] or {}).get("reading",""),
                         chain="full" if proof else "wire+pixels", us_from_offer=t["sample_us"] - origin - o["when_us"]))
    return rows
