"""Collect paired BrowserFpk and DisplayManager evidence, then check it offline.

The raster is the viewer's unaltered output before CSI. The SW0088 harness
reads only the two annotation lines. There is no A1 capture here.
"""
import hashlib
import json

from PIL import Image

from bench import LINUX, LIVE, save
import mmi_j285_fpk as fpk

PLAYER, EMPTY = "TERMINAL_MODE_FPK_NPS", "TERMINAL_MODE_FPK_NO_DEVICE"
SIZE = (1920, 720)


def require(ok, message):
    if not ok:
        raise ValueError(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def live_frame(view, screen, since):
    """Atomic replacements are per file. Reject mixed generations and heartbeats of older pictures."""
    try:
        row = read(LIVE / "cluster.json")
        if (row.get("video_screen") != screen or row["video_host_us"] < since or
                row["video_frame"] != row["frame"]):
            return
        header = read(LIVE / "fpk.json")
        pair = (LIVE / "fpk.rgb").read_bytes()
        band = (LIVE / "cluster.rgbx").read_bytes()
        raw = (LIVE / "cluster-video.bgrx").read_bytes()
        if (row != read(LIVE / "cluster.json") or header != read(LIVE / "fpk.json") or
                header["instance"] != row["instance"] or digest(pair) != header["sha256"] or
                digest(band) != row["sha256"] or digest(raw) != row["video_sha256"]):
            return
    except FileNotFoundError:
        return
    hmi = pair[:fpk.SURFACE]
    v2 = fpk.validate_hmi(hmi)[3:].decode("ascii")
    if v2.split("|")[1].split("-")[:6] != ["32", "0", "1", "32", str(view), "2"]:
        return
    if bytes(v for i, v in enumerate(band[:2000]) if i % 4 != 3) != hmi[:fpk.BAND]:
        return
    return dict(view=view, cluster=row, fpk=header, annotation=v2), pair, band, Image.frombytes("RGB", SIZE, raw, "raw", "BGRX")


def cover_pixels(image, index):
    # The page skews the square but the two flat colours remain exact away from the edges.
    colors = {value: n for n, value in image.crop((1080, 225, 1370, 515)).getcolors(290 * 290)}
    back, sun = [((23, 65, 79), (255, 165, 74)), ((91, 47, 42), (240, 217, 168))][index]
    return colors.get(back, 0), colors.get(sun, 0)


def stable_no_device(image):
    # The screen id changes before the previous layer has faded away.
    return (image.getbbox() == (520, 166, 1400, 413)
            and image.crop((720, 340, 1200, 430)).getextrema()[0][1] == 255)


def playback(image, view, media):
    """Measure the solid progress bar and hash the same title box in both layouts."""
    left, width = (564, 792) if view == 2 else (745, 430)
    pixels = image.crop((left, 569, left + width, 570)).tobytes()
    yellow, grey = bytes((250, 187, 37)), bytes((138, 137, 137))
    filled = pixels.count(yellow)
    if pixels != yellow * filled + grey * (width - filled):
        return
    position = int(media["position_s"])
    # The player updates once per second. A moving source can be one tick ahead.
    times = (position, position - 1) if media["playing"] else (position,)
    if not any(abs(width * t / media["duration_s"] - filled) <= 1 for t in times if t >= 0):
        return
    title = image.crop((left, 225, left + 428, 345))
    if title.getextrema()[0][1] != 255:
        return
    return dict(title_sha256=digest(title.tobytes()), progress_px=filled, width_px=width)


def save_frame(out, name, sample, dom, phone):
    header, pair, band, image = sample
    (out / f"{name}.rgb").write_bytes(pair)
    (out / f"{name}.rgbx").write_bytes(band)
    image.save(out / f"{name}.png")
    save(out / f"{name}.json", dict(header, dom=dom, phone=phone,
                                    source="HYBRID BrowserFpk before CSI", a1=False))
    print(name, header["annotation"], dom["text"], flush=True)


def verify_frames(out, expected):
    """Recreate the ARM64 output up to each saved frame, then run the stock x86 reader on the saved bytes."""
    fpk.MANAGER = LINUX / "assets/mcp_displaymanager"
    writer, reader = fpk.Compositor(), fpk.Reader()
    stats, instance, titles = {}, None, {}
    for name, (view, track) in expected.items():
        doc = read(out / f"{name}.json")
        row, header = doc["cluster"], doc["fpk"]
        pair = (out / f"{name}.rgb").read_bytes()
        band = (out / f"{name}.rgbx").read_bytes()
        image = Image.open(out / f"{name}.png")
        instance = instance or row["instance"]
        screen = EMPTY if track is None else PLAYER
        require(doc["a1"] is False and row["video_source"] == "BrowserFpk"
                and row["video_screen"] == screen and doc["dom"]["screen"] == "Screen:" + screen
                and row["video_frame"] == row["frame"] and row["video_format"] == "BGRX"
                and header["instance"] == instance == row["instance"], f"{name}: wrong producer or session")
        require(image.size == SIZE and image.mode == "RGB" and digest(image.tobytes("raw", "BGRX")) == row["video_sha256"]
                and digest(pair) == header["sha256"] and digest(band) == row["sha256"], f"{name}: mismatched hashes")
        hmi = pair[:fpk.SURFACE]
        fpk.validate_layer(pair[fpk.SURFACE:])
        packet = fpk.validate_hmi(hmi)
        v2 = packet[3:].decode("ascii")
        require(doc["view"] == view and v2 == doc["annotation"]
                and v2.split("|")[1].split("-")[:6] == ["32", "0", "1", "32", str(view), "2"],
                f"{name}: expected Audio and MMI focus")
        require(writer.frame < row["frame"] <= 12000, f"{name}: frame order")
        while writer.frame < row["frame"]:
            original, dm = writer.compose(hmi)
        require(original == band, f"{name}: DisplayManager mismatch")
        mask, read_dm, read_hmi = reader.decode(band)
        require((mask, read_dm, read_hmi) == (6, (row["dm_counter"], dm[8:]), (row["hmi_counter"], packet)),
                f"{name}: SW0088 annotation mismatch")
        stats[name] = dict(frame=row["frame"], mask=mask, exact_rgbx=True, exact_bgrx=True,
                           context=32, view=view, video_us=row["video_host_us"])
        if track is not None:
            media = doc["phone"]["track"]
            require(media["index"] == track and all(media[key] in doc["dom"]["text"]
                    for key in ("title", "artist", "album")), f"{name}: metadata mismatch")
            metrics = playback(image, view, media)
            require(metrics, f"{name}: missing title or incorrect progress bar")
            title = metrics["title_sha256"]
            require(titles.setdefault(track, title) == title, f"{name}: title changed across views")
            stats[name].update(metrics)
            if view == 2:
                back, sun = cover_pixels(image, track)
                require(back > 30000 and sun > 6000, f"{name}: cover missing")
                stats[name].update(cover_background=back, cover_disc=sun)
        else:
            require(not doc["phone"].get("track") and stable_no_device(image)
                    and "No medium inserted" in doc["dom"]["text"], f"{name}: transient or wrong empty screen")
    require(len(set(titles.values())) == len(titles), "Distinct tracks need distinct raster titles")
    return stats
