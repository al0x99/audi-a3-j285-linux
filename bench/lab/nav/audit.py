"""Recompute the original GNAV correlation from an immutable run directory."""
from collections import Counter
import gzip
import hashlib
import json
import lzma
import re
import zlib

import numpy as np
import capture
import sync

ROI = np.s_[290:570, 720:1200]
TEXT = np.s_[290:460, 740:1180]
MARK = np.s_[272:288, 896:1024]
COLORS = (0xcd2b25, 0x1fe5d1)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def rgb(data):
    return np.frombuffer(data, '<u4').reshape(720, 1920) & 0xffffff


def decode_marker(screen):
    grid = screen[MARK].reshape(2, 8, 16, 8)[:, 2:6, :, 2:6]
    bits = grid[:, 0, :, 0]
    if not np.all(grid == bits[:, None, :, None]):
        return None
    if not np.isin(bits, COLORS).all() or np.any(bits[0] == bits[1]):
        return None
    return sum(int(c == COLORS[1]) << i for i, c in enumerate(bits[0])) or None


def audit(p):
    name = p.name
    if not re.fullmatch(r"L[0-9]{3,5}", name) or not __debug__:
        raise ValueError("Expected a run number and enabled assertions")
    def load(file):
        return json.loads((p / file).read_bytes())
    def lines(file):
        return [json.loads(t) for t in (p / file).read_bytes().splitlines()]
    def raster(kind, index):
        return capture.decode(p / f"{kind}-{index}.bgrx.zlib")
    def series(key, field="value"):
        return [[e["us"], e[field]] for e in events if e["name"] == key]
    def latest(rows, t):
        return next((v for when, v in reversed(rows) if when <= t), None)
    with lzma.open(p / "timeline.json.xz") as f:
        events = json.load(f)
    with (p / "lifecycle.trace").open() as stream:
        origin = int(stream.readline().split()[1])
    end = next(e["us"] for e in events if e["name"] == "observation.end")
    settings = load("experiment.json")
    output = dict(run=name, revision=settings["revision"], args=settings["args"], origin=origin, end=end)
    sources = load("cluster-source.json")
    by_id = {s["video_id"]: s for s in sources if s.get("video_id")}
    assert len(by_id) == sum(bool(s.get("video_id")) for s in sources)
    output["bands"] = capture.verify_bands(p / "cluster-bands.rgbx.gz", sources)
    layouts = Counter()
    with gzip.open(p / "cluster-bands.rgbx.gz") as f:
        for s in sources:
            raw = f.read(15364)[4:]
            text = bytes(x for i, x in enumerate(raw[:400]) if i % 4 != 3)[11:].split(b'|')[1]
            layouts[text.decode()] += 1
            if s.get("video_id"):
                assert text == b"16-0-0-16-1-2-0-0-0-0" and s["video_frame"] == s["frame"]
    output["layouts"] = layouts
    j, m = [sync.Stream(p / file, num) for file, num in (("from-j285", 2), ("from-ivi", 3))]
    output["uart"] = dict(id2=Counter(s.value.hex() for s in j.displays), id3=Counter(s.value.hex() for s in m.displays),
                          id0=[s.value.hex() for i, s in j.transactions if i == 0],
                          id1=[s.value.hex() for i, s in m.transactions if i == 1],
                          errors=[j.errors, m.errors])
    peer = lines("mmi-peer.jsonl")
    request = [q for q in peer if q["event"] == "menu.request"]
    assert len(request) == 1 and request[0]["context"] == 16
    tid = request[0]["transaction"]
    assert [s.value for _,s in m.transactions if s.value[0] in (1,9)] == [bytes((1,16,8,0,0,0,0,tid))]
    reply = bytes((4,16,8,0,0,0,0,tid))
    assert any(s.value == reply for i,s in j.transactions if i == 0)
    id2 = [(e["host_us"] - origin, bytes.fromhex(e["value"])) for e in peer if e["event"] == "id2"]
    assert [x for t,x in id2] == [s.value for s in j.displays]
    first = next((t for t,x in id2 if x[:3] == b"\x03\x10\x08" and x[6] & 2), None)
    assert any(t < request[0]["host_us"] - origin and x[:3] == b"\x03\xb1\x01" and x[6] & 2 for t,x in id2)
    output["first_id2_us"] = first
    output["id2_timed"] = [[t,x.hex()] for t,x in id2]
    output["navi_id2"] = sum(x[:3] == b"\x03\x10\x08" and bool(x[6] & 2) for _,x in id2)
    output["navi_id3"] = sum(s.value[:3] == b"\x03\x10\x18" for s in m.displays)
    output["bap"] = [q for q in lines("bap.jsonl") if q.get("lsg") == "0x32"
                     and q.get("fct") in ("0x1","0x2","0xf")]
    output["heartbeats"] = sum(q.get("lsg") == "0x32" and q["event"] == "heartbeat" for q in lines("bap.jsonl"))
    probes = {key:series(key) for key in ("navi.fsg.input","navi.fsg.source","navi.fsg.passed",
              "navi.fsg.defaulted","navi.fsg.write","navi.fsg.read","navi.init.write","navi.init.connected",
              "navi.init.defect","navi.tab","navi.mode","fade.mode.dest","fade.tab.dest","main.connected.set",
              "lvds.defect.set","anno.match","anno.received.skin","anno.skin")}
    probes.update({key:series(key,"rsi") for key in ("sync.display","cluster.context")})
    probes["anno.context"] = [[e["us"],[e["rax"],e["r12"]]] for e in events if e["name"]=="anno.context"]
    probes["navi.gates"] = [[e["us"], [e["rbx"] & 255, e["rdx"] & 255]]
                            for e in events if e["name"]=="navi.gates"]
    output["probes"] = probes
    starts = [t for t,v in probes["sync.display"] if v==16]
    assert len(starts)==1
    cap = load("capture.json")
    render = load("rendering.json")
    output["capture"] = {k:v for k,v in cap.items() if k not in ("records","raster_counts")}
    output["render"] = {k:render[k] for k in ("passed","failures","a1","dma_crc_ok","dma_crc_total","task_exceptions")}
    output["exceptions"] = load("exceptions.json")
    transfers = {e["seq"]:e for e in events if e["name"]=="csi.dma" and e["us"] <= end}
    completed = set()
    for seq,d in transfers.items():
        s = sources[seq-1]
        assert s["frame"]==seq
        if (d["band"]==s["crc32"] and d["dma_crc"]==s["bgrx_crc32"] and d["bgrx"]==1 and
                not d["faults"] and not d["invalid"] and d["video_id"]==s["video_id"]
                and d["video_crc"]==s["video_crc32"] and d["video_bytes"]==5529600 and d["cookie"]
                and d["bytes"]==5544960):
            completed.add(seq)
    output["video_dma_crc"] = len(completed)
    uploads = {r["video_id"]:r for r in cap["records"] if r.get("seq") in completed and r.get("fresh")
               and r.get("bands_valid") and r.get("wrapper_result")==1
               and starts[0] <= r["dma_us"] <= r.get("raster_us",0) <= r.get("texture_us",0)
               <= r.get("upload_us",0) <= r.get("upload_return_us",0) <= r["wrapper_us"] <= end}
    output["fresh_uploads"] = len(uploads)
    route = {v["capture"]:v for v in lines("navigation.jsonl")}
    pub = load("published.json")
    capture.publication_planes(p, load("planes.json"), pub)
    paths = {}
    for q in pub:
        path = p / f"live-{q['frame']:06}.bgrx.zlib"
        if path.is_file():
            paths.setdefault(q["sha256"], path)
    proof = {(q["frame"],q["tick"]):q for q in events if q["name"] == "gpu.proof"}
    present = [q for q in events if q["name"] == "gpu.present"]
    # BGRX as little-endian 0x00RRGGBB. Italian from L9603/1113, German from archived L923/3101.
    alert = {
        "True": "4d9672e29f38efdeff6332e0d322833ac38fef106090e53be617c8b1b2bc3048",
        "False": "cadf2692e5de13d15ace0f16ae7a92407c35505f8c48746d9d997800ca7fe0b5",
    }[settings["args"]["italian"]]
    output["init_text_sha"] = alert
    # The visual classification must not depend on the FSG state being tested.
    a1, exclusions = [], Counter()
    for index,q in enumerate(pub):
        t = q["plane_sample_us"] - origin
        if first is None or not (first <= t <= end):
            continue
        if not (q["plane"]=="A1" and q["different"] and q["sha256"] in paths):
            exclusions["unavailable"] += 1
            continue
        raw = capture.decode(paths[q["sha256"]])
        assert sha(raw) == q["sha256"]
        latch = next(e for e in reversed(present) if e["us"] <= t and e["frame"] <= q["frame"])
        k = proof.get((latch["frame"],latch["tick"]))
        if not (k and k["valid"] and k["dma"]=="1350/1350" and k["target"]==k["scan"]==zlib.crc32(raw)
                and 0 <= t-k["us"] <= 2500000 and k["us"] >= first):
            exclusions["latch_or_crc"] += 1
            continue
        at = k["us"]
        status = latest(id2,at)
        if not (status and status[:3]==b"\x03\x10\x08" and status[6] & 2
                and latest(probes["cluster.context"],at)==16 and latest(probes["fade.mode.dest"],at)==6
                and latest(probes["fade.tab.dest"],at)==6 and latest(probes["main.connected.set"],at)==1
                and latest(probes["lvds.defect.set"],at)==0 and latest(probes["anno.match"],at)==1
                and latest(probes["anno.context"],at)==[16,16] and latest(probes["anno.skin"],at)==0
                and latest(probes["anno.received.skin"],at)==0):
            exclusions["state"] += 1
            continue
        pixels = rgb(raw)
        marker = decode_marker(pixels)
        row = dict(index=index, frame=q["frame"], sample_us=t, latch_us=at, latch_frame=k["frame"],
                   file=paths[q["sha256"]].name, a1_sha=q["sha256"], a1_crc=k["scan"], marker=marker,
                   fsg=latest(probes["navi.fsg.write"],at), fsg_read=latest(probes["navi.fsg.read"],at),
                   init=latest(probes["navi.init.write"],at), text=sha(pixels[TEXT].tobytes())==alert)
        u = uploads.get(marker) if marker else max((v for v in uploads.values() if v["wrapper_us"]<=at),
                                                  key=lambda v:v["wrapper_us"], default=None)
        if u and 0 <= at-u["wrapper_us"] <= 2500000:
            s = by_id[u["video_id"]]
            source = raster("csi", f"{u['video_id']:04}")
            assert s["frame"]==u["seq"] and sha(source)==s["video_sha256"]
            assert zlib.crc32(source)==s["video_crc32"]==u["video_crc"]
            source_rgb = rgb(source)
            assert decode_marker(source_rgb)==u["video_id"]
            pos = route[s["video_capture"]]
            exact = pixels==source_rgb
            row.update(street=pos["street"], next_turn=pos["manoeuvre"]["street"],
                       turn_m=pos["to_manoeuvre_m"], speed_kmh=pos["speed_kmh"])
            row.update(video_id=u["video_id"], video_sha=s["video_sha256"], video_crc=u["video_crc"],
                       seq=u["seq"], dma_us=u["dma_us"], wrapper_us=u["wrapper_us"], gap_us=at-u["wrapper_us"],
                       full_exact=int(exact.sum()), roi_exact=int(exact[ROI].sum()), marker_exact=int(exact[MARK].sum()),
                       route_capture=s["video_capture"], matched=bool(marker and marker==u["video_id"]
                       and exact[ROI].mean() >= .80))
        a1.append(row)
    output["a1"], output["excluded"] = a1, exclusions
    if first is None:
        output["inconclusive"] = "No synchronized ID2 03 10 08 after the single request"
    matches = [r for r in a1 if r.get("matched")]
    pairs = [[a["frame"],b["frame"]] for a,b in zip(matches,matches[1:])
             if b["index"]==a["index"]+1 and b["marker"]>a["marker"] and b["latch_us"]>a["latch_us"]]
    output["summary"] = dict(qualified=len(a1), alert=sum(r["text"] for r in a1),
                    alert_uploads=sum(r["text"] and "video_id" in r for r in a1),
                    matched=len(matches), markers=len({r["marker"] for r in matches}), adjacent=pairs)
    return output
