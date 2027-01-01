"""Time one synthetic USB selection on the paired local viewer, without changing its code.

    .local-mmi/linux/venv/bin/python -B lab/central_measure.py --live L123 [--diagnose-titles]

Prepare Audio with TRACK07.WAV paused and give this measurement exclusive use of
the controls. It opens a private Chromium context and uses pointer input to select
Urban. Navigation and list opening are setup. Never infer a human click from
isTrusted. Only structured observations go to stdout. Exit 1 means insufficient
evidence. Record the run separately with --confirm-plane for a subsequent DMA audit.
The optional title diagnostic compares a direct clip to a viewport crop outside
the timed interval. It emits only title signatures and numerical observations.
--retain-title-clips keeps the actual, small player regions in the local report.
--paired-input requests one simulated slider change immediately after the Urban
click. It never retries. Use the same option on separate observations to cycle
0/0, 72/2200, 118/3300, 0/0 and audit the completed run with dual_display.py.
"""
import argparse
import asyncio
import base64
from contextlib import contextmanager
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile

import numpy as np
from PIL import Image
from playwright.async_api import TimeoutError as PlaywrightTimeout, async_playwright

if __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import browser
import playback


URL = "http://127.0.0.1:3857/?mmi=1&source=live"
OLD, NEW = 7, 3
NOW = browser.now
WINDOW_US = 4_500_000
SLIDER_ACK_US = 3_800_000
# L087 post118/urban and controls/passion118/urban118. The native reference is
# SHA-256 of RGB [725:1110, 240:302]. No recording is loaded by the probe.
RGB = {
    "4369feccd9ee51d7c8bc58063d1b2e1312fa0913feb328b37cf6176c22769720": OLD,
    "ff4534cb02bc6ffd124ec8877e9716e1da15d96b9e64ac4b7dd3e1c7e0d02820": NEW,
}
# At 1440x810, DPR 2, the displayed titles have different glyphs and scales.
# Store only the 32x12 binary signatures, not screenshots or arbitrary text.
GLYPHS = {
    "central": {
        OLD: (108, 22, 0xf000100090000000900000009308818297bdd3cf90a11249f0b11249e399d249868c524984845249848c534987b9d1c9),
        NEW: (86, 23, 0x84040000840400008404000084a5861684f7cf1f84c44191848441918484679184846f9184844991fc86c99178878f91),
    },
    "cluster": {
        OLD: (104, 22, 0xe0000800f0000800900000009000000097bdc9cf90a10b49f0b10a49e398ca49848c4a4984842a49879dcbc98399c9c9),
        NEW: (81, 22, 0x8404000084040000840400008404000084f7cf1f84c6419184c4609184c46f9184c46c9184c46891fcc7cf9178c78f91),
    },
}


# Column spans and 16x16 ink signatures from L087 post118.png and urban.png.
# Both browsers render the same letters with different inter-letter spacing.
LETTERS = {
    "central": {
        OLD: (
            (0, 15, 0xfff0fffee01ee00fe007e007e00fe00ee03efffce000e000e000e000e000e000),
            (17, 30, 0x00000000000000000ff07ffc7c7f000f000f0fff7ffffc0ff00ff00fffff3fcf),
            (35, 47, 0x00000000000000000ff87ffefe1ef000f000fff007fe007f000f000ffffe7ff0),
            (50, 62, 0x00000000000000000ff87ffefe1ef000f000fff007fe007f000f000ffffe7ff0),
            (66, 69, 0xffffffff00000000ffffffffffffffffffffffffffffffffffffffffffffffff),
            (74, 89, 0x00000000000000000ff03ffc7e7ee00ee007e007e007e007e00e700e7ffc0ff0),
            (94, 108, 0x0000000000000000e3f8fffcff7fe007e007e007e007e007e007e007e007e007),
        ),
        NEW: (
            (0, 16, 0x0000e007e007e007e007e007e007e007e007e007e007e007e007f01f7ffe0ff0),
            (22, 31, 0x00000000000000000000fffffffffe00f800f800f800f800f800f800f800f800),
            (35, 50, 0xe000e000e000e000e000fff8fc7ce01ee00ee00ee00fe00ee00ee01efffceff0),
            (53, 66, 0x000000000000000000007ffc7c7e001f000f000f7ffffc0ff00ff00fffff3fcf),
            (72, 86, 0x00000000000000000000fffcff7ee01fe007e007e007e007e007e007e007e007),
        ),
    },
    "cluster": {
        OLD: (
            (0, 14, 0xffc0fffce03ee01fe007e007e01fe01ee07efffce000e000e000e000e000c000),
            (16, 29, 0x000000000000000001803ffc7fff000f000f0fff3ffffc0ff00ff80f7fff0fcf),
            (34, 45, 0x000000000000000001c07ffefffff000f000fff80ffe007f000f000fffff1ff0),
            (49, 61, 0x000000000000000001801ffefffef000f000fff00ff800ff000f001efffe1fe0),
            (65, 68, 0xffe0ffff07e0000007e0ffffffffffffffffffffffffffffffffffffffffffff),
            (72, 86, 0x000000000000000001801ffc7ffef807e007e007e007e007e007781e3ffe07e0),
            (91, 104, 0x00000000000000004040fffcfffff00ff00ff00ff00ff00ff00ff00ff00ff00f),
        ),
        NEW: (
            (0, 16, 0xc006e007e007e007e007e007e007e007e007e007e007e00fe00e701e7ffc0fe0),
            (21, 30, 0x0000000000000000301cf9fffffffe00f800f800f800f800f800f800f800f800),
            (33, 47, 0xe000e000e000e000e080fffcfffee01fe007e007e007e007e01fe01efffee7c0),
            (50, 63, 0x000000000000000001807ffc7ffe000f000f0fff7ffffc0ff00ff00f7fff0fcf),
            (68, 81, 0x00000000000000004060fffefffff00ff00ff00ff00ff00ff00ff00ff00ff003),
        ),
    },
}


def register_title(surface, track, title, detail):
    h, w = title.shape
    width, height, _ = GLYPHS[surface][track]
    if h not in (height, height-1) or abs(w-width) > 2:
        return None
    cuts = np.flatnonzero(np.diff(np.r_[False, title.any(axis=0), False])).reshape(-1, 2)
    letters = LETTERS[surface][track]
    if len(cuts) != len(letters):
        return None
    # Align to the bottom of the ink. The scaled cluster can lose its top row.
    aligned = np.zeros((height, width), dtype=bool)
    errors = []
    for (x, y), (a, b, ink) in zip(cuts, letters):
        if abs(x-a) > 2 or abs((y-x)-(b-a)) > 1:
            return None
        letter = np.pad(title[:, x:y], ((height-h, 0), (0, 0)))
        errors.append((signature(letter, (16, 16)) ^ ink).bit_count())
        if b-a != y-x:
            resized = Image.fromarray(letter.astype(np.uint8)*255).resize(
                (b-a, height), Image.Resampling.BOX)
            letter = np.array(resized) > 120
        aligned[:, a:b] = letter
    if detail is not None:
        detail["letter_distances"] = errors
    return signature(aligned) if max(errors) <= 28 else None


def signature(mask, size=(32, 12)):
    small = Image.fromarray(mask.astype(np.uint8)*255).resize(size, Image.Resampling.BOX)
    return int.from_bytes(np.packbits(np.array(small) > 120).tobytes(), "big")


def glyph(surface, patch, detail=None, *, anchor=None, diagnose=False):
    if anchor is None:
        anchor = (31, 49) if surface == "central" else (36, 35)
    mask = np.array(patch.convert("RGB"))[:, :, 1] >= 112
    y, x = np.where(mask)
    if not len(y):
        return None
    left, top, right, bottom = map(int, (x.min(), y.min(), x.max()+1, y.max()+1))
    title = mask[top:bottom, left:right]
    h, w = title.shape
    bits = signature(title)
    if detail is not None:
        detail.update(size=[w, h], distances={str(k): (bits ^ v[2]).bit_count()
                                             for k, v in GLYPHS[surface].items()})
    for track, (width, height, reference) in GLYPHS[surface].items():
        if abs(w-width) > 5 or abs(h-height) > 2:
            continue
        if surface == "central":
            # Keep the location check independent of the text and the DOM.
            x0, y1 = anchor
            x1, y0 = x0+width, y1-height
            if not (0 <= x0 < x1 <= patch.width and 0 <= y0 < y1 <= patch.height):
                return None
            delta = [left-x0, top-y0, right-x1, bottom-y1]
            fixed = signature(mask[y0:y1, x0:x1])
            if detail is not None:
                detail.update(offsets=delta, candidate=track, anchored_distance=(fixed ^ reference).bit_count())
                if diagnose:
                    detail.update(tight=f"{bits:096x}", anchored=f"{fixed:096x}")
        if abs(left-anchor[0]) > 2 or abs(bottom-anchor[1]) > 1:
            return None
        aligned = register_title(surface, track, title, detail)
        if aligned is None:
            return None
        distance = (aligned ^ reference).bit_count()
        if detail is not None:
            detail["registered_distance"] = distance
        if distance <= 28:
            return track
    return None


def require(condition):
    if not condition:
        raise ValueError("Insufficient evidence")


def identity(run, root, session):
    require(playback._session(root, run) == session)
    status = browser.driver(root, run, session[1])
    require(status["driver"] and status["available"] and status["active"] == "Audio")


def usb(row, run, instance):
    require(row.get("available") is True and row["run"] == run and row["instance"] == instance)
    number = row["number"]
    require(type(number) is int and number in (OLD, NEW))
    name = f"TRACK{number:02}.WAV"
    title, duration = playback._TRACKS[number - 1]
    require(row["title"] == title and row["duration"] == duration and row["file"] == name
            and row["sha256"] == playback.WAV_SHA256[name] and row["state"] in ("PAUSED", "PLAYING")
            and type(row["position"]) is int and 0 <= row["position"] <= duration)
    return dict(track=number, position_s=row["position"], duration_s=duration, state=row["state"])


async def read_usb(root, run, instance):
    start = NOW()
    row = await asyncio.to_thread(playback.current, root, run)
    return dict(us=[start, NOW()], **usb(row, run, instance))


async def local_socket(route):
    if route.url in ("ws://localhost:14717/", "ws://127.0.0.1:14717/"):
        route.connect_to_server()
    else:
        await route.close()


@contextmanager
def scratch():
    # Playwright's driver creates the transient browser profile under TMPDIR.
    prior = os.environ.get("TMPDIR")
    with tempfile.TemporaryDirectory(prefix="mmi-click-", dir="/dev/shm") as home:
        os.environ["TMPDIR"] = home
        try:
            yield
        finally:
            if prior is None:
                del os.environ["TMPDIR"]
            else:
                os.environ["TMPDIR"] = prior


# The P3853 queue pages its rows. A label can exist above the clipped list.
# Check the native hit at all three levels, including the scaled inner iframe.
QUEUE_POINT = r"""(el, scroll) => {
  const list = el.closest('au3-media-playview-list#PlayviewList au3-list');
  if (!list || !el.isConnected || !location.hash.startsWith('#/main/media/')) return null;
  const box = list.getBoundingClientRect();
  const project = (x, y, owner) => {
    if (!owner.contains(document.elementFromPoint(x,y))) return null;
    let win = window;
    while (win !== win.top) {
      const frame = win.frameElement, r = frame.getBoundingClientRect();
      x = r.left + x*r.width/win.innerWidth;
      y = r.top + y*r.height/win.innerHeight;
      win = win.parent;
      if (win.document.elementFromPoint(x,y) !== frame) return null;
    }
    return [x,y];
  };
  if (scroll) {
    const x = box.left + box.width/2;
    if (scroll === 'wheel') return project(x, box.top + box.height/2, list);
    // Releasing on a moving row can dispatch an extra browser click.
    const y = Math.min(innerHeight-6, box.bottom+12);
    const gutter = document.elementFromPoint(x,y);
    if (!gutter || y <= box.bottom || list.contains(gutter) ||
        gutter.closest('button,a,input,[role=button],.mib3-haptic')) return null;
    const from = project(x, box.top + box.height*.25, list);
    const to = project(x, y, gutter);
    return from && to ? [from, to] : null;
  }
  const row = el.closest('au3-media-playview-list-item');
  if (!row || row.matches('.state-disabled,.state-disabled-brighter') ||
      el.innerText.trim() !== 'Urban' ||
      !el.checkVisibility({opacityProperty:true, visibilityProperty:true})) return null;
  const walk = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
  let node = walk.nextNode();
  while (node && node.nodeValue.trim() !== 'Urban') node = walk.nextNode();
  if (!node) return null;
  const range = document.createRange();
  range.selectNodeContents(node);
  const r = range.getBoundingClientRect();
  if (r.width < 1 || r.height < 1 || r.left < Math.max(box.left,0) ||
      r.top < Math.max(box.top,0) || r.right > Math.min(box.right,innerWidth) ||
      r.bottom > Math.min(box.bottom,innerHeight)) return null;
  return project(r.left+r.width/2, r.top+r.height/2, row);
}"""


async def reveal_urban(page, inner, report):
    queue = inner.locator("au3-media-playview-list#PlayviewList au3-list").filter(visible=True)
    await queue.wait_for(timeout=4000)
    labels = queue.locator("au3-media-playview-list-item .title-info__title-name").filter(visible=True)
    await labels.first.wait_for(timeout=3000)
    item = labels.filter(has_text=re.compile(r"^\s*Urban\s*$"))
    for action in ("wheel", "drag", None):
        # Allow the original list to settle before any hit test or USB check.
        await asyncio.sleep(.6)
        count = await item.count()
        require(count <= 1)
        point = await item.evaluate(QUEUE_POINT, False, timeout=1000) if count else None
        if point:
            await asyncio.sleep(.08)
            require(await item.evaluate(QUEUE_POINT, False, timeout=1000) == point)
            return item
        require(action)
        points = await queue.evaluate(QUEUE_POINT, action, timeout=1000)
        require(points)
        if action == "wheel":
            await page.mouse.move(*points)
            await page.mouse.wheel(0, -360)
        else:
            await page.mouse.move(*points[0])
            await page.mouse.down()
            try:
                await page.mouse.move(*points[1], steps=18)
            finally:
                await page.mouse.up()
        report["preparation"].append(action)


# Use the same iframe clock for the three scoped input events and both clock
# calibrations. No keyboard, global click handler, text, URL or pointer position.
ARM = """element => {
  if (!element.isConnected || element.innerText.trim() !== 'Urban' ||
      !['/', '/index.html'].includes(location.pathname) ||
      !location.hash.startsWith('#/main/media/')) throw Error();
  const row = element.closest('au3-media-playview-list-item');
  const events = [];
  for (const kind of ['pointerdown', 'pointerup', 'click']) {
    row.addEventListener(kind, e => {
      const hit = row.contains(element) && row.contains(e.target) &&
                  row.contains(document.elementFromPoint(e.clientX,e.clientY));
      events.push([kind, e.isTrusted && hit && element.isConnected && element.textContent.trim() === 'Urban',
                   Math.round(e.timeStamp*1000), Math.round(performance.now()*1000)]);
    }, {once:true, capture:true, passive:true});
  }
  return events;
}"""


async def calibrate(handle):
    samples = []
    for _ in range(5):
        start = NOW()
        tick = await handle.evaluate("() => Math.round(performance.now()*1000)")
        samples.append([start, tick, NOW()])
    return min(samples, key=lambda a: a[2] - a[0])


def event_bounds(calibration, action, events):
    # Allow 1 ms quantization per JS timestamp. Disjoint offset intervals
    # indicate a clock change, not a reason to choose the nearest estimate.
    before, after = calibration
    require(before[0] <= before[2] <= action[0] <= action[1] <= after[0] <= after[2])
    low = max(a-b for a, b, _ in calibration) - 1000
    high = min(c-b for _, b, c in calibration) + 1000
    require(low <= high and [e[0] for e in events] == ["pointerdown", "pointerup", "click"])
    result = {}
    prior = prior_handler = before[1]
    for kind, trusted, tick, dispatch in events:
        require(trusted is True and prior <= tick <= dispatch <= after[1] and dispatch >= prior_handler)
        bounds = [max(action[0], tick + low - 1000), min(action[1], tick + high + 1000)]
        require(bounds[0] <= bounds[1])
        result[kind] = bounds
        prior, prior_handler = tick, dispatch
    return result


# Evaluate in the viewer only. Inspect the visible two-level central frame,
# never its separate BrowserFpk sibling. Reduce all content to fixed labels.
OBSERVE = r"""async ({instance, hashes}) => {
  if (mode !== 'live' || session !== instance || info?.mmi?.instance !== instance ||
      !connected || !showMMI || document.hidden || scrollX || scrollY ||
      !central.src.endsWith('/display?display=10')) return null;
  const inner = central.contentDocument.querySelector('.surface > iframe');
  const app = inner?.contentWindow;
  if (!app || app.location.origin !== location.origin || app.document.hidden ||
      !['/', '/index.html'].includes(app.location.pathname) ||
      !app.location.hash.startsWith('#/main/media/')) return null;
  const visible = el => el.checkVisibility({opacityProperty:true, visibilityProperty:true});
  const clip = (el, left, top, right, bottom) => {
    const r = el.getBoundingClientRect();
    const x = Math.floor(r.x + r.width*left), y = Math.floor(r.y + r.height*top);
    const w = Math.ceil(r.x + r.width*right)-x, h = Math.ceil(r.y + r.height*bottom)-y;
    if (!visible(el) || x < 0 || y < 0 || x+w > innerWidth || y+h > innerHeight ||
        document.elementFromPoint(x+w/2, y+h/2) !== el) return null;
    return {x, y, width:w, height:h};
  };
  const clips = {central:clip(central,.09,.315,.27,.44), cluster:clip(image,.374,.316,.535,.42)};
  if (!clips.central || !clips.cluster || !visible(inner)) return null;
  const r = central.getBoundingClientRect();
  if (innerWidth !== 1440 || innerHeight !== 810 || devicePixelRatio !== 2 ||
      app.innerWidth !== 1540 || app.innerHeight !== 720 ||
      Math.abs(r.width*2 - 1170) > 1 || Math.abs(r.height*2 - 547) > 1) return null;
  const anchor = [Math.round(r.x*2)+136 - clips.central.x*2,
                  Math.round(r.y*2)+221 - clips.central.y*2];
  const doc = app.document, walk = doc.createTreeWalker(doc.body, NodeFilter.SHOW_TEXT);
  const times = [], titles = [];
  let player = false;
  while (walk.nextNode()) {
    const node = walk.currentNode, text = node.nodeValue.trim();
    if (!/^(Riproduzione|Urban|Passion|[-−]?0:[01]\d)$/i.test(text) ||
        !visible(node.parentElement)) continue;
    const range = doc.createRange();
    range.selectNodeContents(node);
    const r = range.getBoundingClientRect();
    if (r.width < 1 || r.height < 1 || r.left < 0 || r.right > app.innerWidth ||
        r.top < 0 || r.bottom > app.innerHeight) continue;
    if (/^Riproduzione$/i.test(text)) { player = true; continue; }
    if (!node.parentElement.closest('au3-media-nps#NowPlayingScreen')) continue;
    if (text.includes(':')) times.push([r.left, Number(text.slice(-2))]);
    else if (r.left > 120 && r.left < 240 && r.top > 205 && r.top < 310)
      titles.push(text === 'Urban' ? 3 : text === 'Passion' ? 7 : null);
  }
  const dom = player && titles.length === 1 ? titles[0] : null;
  const clock = dom && times.length === 2 ? times.sort((a,b)=>a[0]-b[0]).map(t=>t[1]) : null;
  const item = previous;
  let a1 = null;
  if (item?.source === 'HYBRID' && image.dataset.source === item.source && image.complete &&
      image.currentSrc === blob && image.naturalWidth === 1920 && image.naturalHeight === 720) {
    const digest = async (x,y,w,h) => {
      const canvas = document.createElement('canvas');
      canvas.width = w; canvas.height = h;
      const ctx = canvas.getContext('2d');
      ctx.drawImage(image,x,y,w,h,0,0,w,h);
      const rgb = ctx.getImageData(0,0,w,h).data.filter((_,i)=>i%4!==3);
      const bytes = new Uint8Array(await crypto.subtle.digest('SHA-256',rgb));
      return Array.from(bytes).map(v=>v.toString(16).padStart(2,'0')).join('');
    };
    const [title, time] = await Promise.all([digest(725,240,385,62), digest(970,508,212,50)]);
    const track = hashes[title];
    if (track && item === previous && image.currentSrc === blob)
      a1 = {track, token:item.token, frame:item.frame, stamp:item.time, time};
  }
  return {clips, anchor, dom, clock, a1};
}"""


def plane(item, end):
    if not item:
        return dict(track=None)
    frame, stamp = item["frame"], item["stamp"]
    prefix = f"HYBRID-A1-{frame}-{stamp}-"
    require(type(frame) is int and frame > 0 and type(stamp) is int and 0 <= end-stamp <= 2_500_000
            and item["track"] in (OLD, NEW) and re.fullmatch(prefix + "[0-9a-f]{64}", item["token"])
            and re.fullmatch("[0-9a-f]{64}", item["time"]))
    return dict(track=item["track"], frame=frame, metadata_us=stamp,
                bgrx_sha256=item["token"][len(prefix):], clock_rgb_sha256=item["time"])


async def pixels(page, view, surface, *, viewport=False, diagnose=False, retain=False):
    rect = view["clips"][surface]
    start = NOW()
    png = await page.screenshot(clip=None if viewport else rect, type="png", scale="device",
                                caret="initial", timeout=1100)
    end = NOW()
    detail = {}
    with Image.open(io.BytesIO(png)) as image:
        width, height = rect["width"]*2, rect["height"]*2
        if viewport:
            require(image.size == (2880, 1620))
            x, y = rect["x"]*2, rect["y"]*2
            require(0 <= x < x+width <= image.width and 0 <= y < y+height <= image.height)
            patch = image.crop((x, y, x+width, y+height))
        else:
            require(image.size == (width, height))
            patch = image
        # L087 at 1440x810@2. Anchor the cluster separately from the MMI iframe.
        anchor = (view["anchor"] if surface == "central"
                  else (656-rect["x"]*2, 363-rect["y"]*2))
        track = glyph(surface, patch, detail, anchor=anchor, diagnose=diagnose)
    row = dict(us=[start, end], track=track)
    if retain:
        require(not viewport and len(png) <= 256 * 1024)
        row["clip"] = dict(rect=rect, anchor=anchor, sha256=sha256(png).hexdigest(),
                           png=base64.b64encode(png).decode("ascii"))
    if diagnose:
        row.update(detail)
    elif track is None:
        row["unmatched"] = detail
    return row


async def compare_titles(page, instance, expected):
    # Sequential observations only. Never substitute either for a timed sample.
    args = dict(instance=instance, hashes=RGB)
    first = await page.evaluate(OBSERVE, args)
    if not first or first["dom"] != expected:
        return dict(status="missing_player")
    clip = await pixels(page, first, "central", diagnose=True)
    viewport = await pixels(page, first, "central", viewport=True, diagnose=True)
    last = await page.evaluate(OBSERVE, args)
    if not last or any(first[k] != last[k] for k in ("dom", "clips", "anchor")):
        return dict(status="changed_context")
    distance = None
    if clip.get("candidate") == viewport.get("candidate") == expected:
        distance = (int(clip["anchored"], 16) ^ int(viewport["anchored"], 16)).bit_count()
    return dict(status="sampled", clip=clip, viewport=viewport, anchored_difference_bits=distance)


async def sample(page, instance, *, retain=False):
    require(page.url == URL)
    start = NOW()
    view = await page.evaluate(OBSERVE, dict(instance=instance, hashes=RGB))
    end = NOW()
    require(view is not None)
    dom, clock = view["dom"], view["clock"]
    if clock and (not dom or abs(sum(clock) - playback._TRACKS[dom - 1][1]) > 1
                  or max(clock) > playback._TRACKS[dom-1][1]):
        clock = None
    row = dict(central_dom=dict(us=[start, end], track=dom, clock_s=clock),
               a1=dict(us=[start, end], **plane(view["a1"], end)))
    for surface in view["clips"]:
        row[surface+"_pixels"] = await pixels(page, view, surface, retain=retain)
    return row


def transition(rows, key, click):
    """Bounds on the first *sampled* sustained change. Unknown is never a negative."""
    data = [row[key] for row in rows]
    prior = data[0]
    require(prior["track"] == OLD and prior["us"][1] <= click[0])
    sighting = first = None
    for i, current in enumerate(data[1:], 1):
        start, end = current["us"]
        require(click[1] <= start <= end and data[i-1]["us"][1] <= start)
        if current["track"] == OLD:
            if sighting is not None:
                return dict(status="reversion")
            prior = current
        elif current["track"] == NEW:
            if sighting is None:
                sighting = i
            if first is None and data[i-1]["track"] == NEW:
                first = i-1
    if first is None:
        return dict(status="insufficient")
    target = data[first]
    if key == "a1" and (target["frame"] <= data[0]["frame"] or target["metadata_us"] <= click[1]):
        return dict(status="stale")
    # A list entry is not a player. Keep the independent compositor sample
    # but do not attribute its timing to playback without matching context.
    if key.endswith("_pixels"):
        other = "central_dom" if key == "central_pixels" else "a1"
        if any(rows[i][other]["track"] != NEW for i in (first, first+1)):
            return dict(status="unpaired")
    isolated = {"first_sighting": sighting} if sighting != first else {}
    return dict(status="observed", first=first, confirmed=first+1, **isolated,
                transition_us=[prior["us"][0], target["us"][1]],
                relative_to_click_us=[prior["us"][0]-click[1], target["us"][1]-click[0]])


def summarize(report):
    rows = report["samples"]
    click = report["event_us"]["click"]
    edges = {key: transition(rows, key, click) for key in rows[0]}
    report["timing"] = edges
    usb = report["usb"]
    target = []
    valid_usb = len(usb) == 5
    previous_end = 0
    for i, reading in enumerate(usb):
        begin, end = reading["us"]
        valid_usb &= previous_end <= begin < end <= click[0] + WINDOW_US
        previous_end = end
        if i < 2:
            valid_usb &= end <= click[0]
        else:
            valid_usb &= begin >= click[1]
        if reading["track"] == OLD:
            valid_usb &= (not target and reading["state"] == "PAUSED"
                          and reading["position_s"] == usb[0]["position_s"])
        elif reading["track"] == NEW:
            valid_usb &= i >= 2 and reading["state"] == "PLAYING"
            target.append(reading)
        else:
            valid_usb = False
    # An isolated hit before the first confirmed pair cannot establish progress.
    frames = [r["a1"] for r in rows[edges["a1"].get("first", len(rows)):] if r["a1"]["track"] == NEW]
    clocks = [r["central_dom"]["clock_s"] for r in rows[edges["central_dom"].get("first", len(rows)):]
              if r["central_dom"]["track"] == NEW and r["central_dom"]["clock_s"]]
    usb_positions = [r["position_s"] for r in target]
    clock_positions = [pair[0] for pair in clocks]

    def advanced(values):
        return len(values) >= 2 and values == sorted(values) and values[-1] > values[0]

    report["evidence"] = dict(
        paired=all(d["status"] == "observed" for d in edges.values()),
        usb_advanced=valid_usb and advanced(usb_positions),
        central_clock_advanced=advanced(clock_positions),
        a1_advanced=advanced([r["frame"] for r in frames]) and advanced([r["metadata_us"] for r in frames])
        and frames[-1]["clock_rgb_sha256"] != frames[0]["clock_rgb_sha256"])
    return all(report["evidence"].values())


SLIDER_STATE = """({expected, target}) => {
  if (!connected || mode !== 'live' || !accepted || accepted.expired || accepted.key ||
      vehicle.hidden || !vehicle.getClientRects().length) return null;
  const {instance, seq, speed_kmh, tach_rpm} = accepted;
  const state = {instance, seq, speed_kmh, tach_rpm};
  if (accepted.pending || sending || speed.disabled || rpm.disabled) return {waiting: true};
  if (target) {
    if (instance !== expected.instance ||
        !Object.keys(expected.before).every(k => state[k] === expected.before[k])) return null;
    speed.valueAsNumber = target.speed_kmh;
    rpm.valueAsNumber = target.tach_rpm;
    speed.dispatchEvent(new Event('input', {bubbles:true}));
    rpm.dispatchEvent(new Event('input', {bubbles:true}));
    speed.dispatchEvent(new Event('change', {bubbles:true}));
    if (!sending) return null;
  }
  return state;
}"""


async def prepare_sliders(page, control):
    state = await page.evaluate(SLIDER_STATE, {})
    require(state and not state.get("waiting") and re.fullmatch(r"[a-f0-9]{32}", state["instance"]))
    control["instance"] = state.pop("instance")
    require(all(type(v) is int for v in state.values()) and state["seq"] >= 0)
    cycle = {(0, 0): (72, 2200), (72, 2200): (118, 3300), (118, 3300): (0, 0)}
    before = state["speed_kmh"], state["tach_rpm"]
    require(before in cycle)
    kmh, rpm = cycle[before]
    control.update(before=state, target=dict(seq=state["seq"] + 1, speed_kmh=kmh, tach_rpm=rpm))


async def confirm_sliders(page, control):
    deadline = control["dispatch_us"][0] + SLIDER_ACK_US
    while NOW() < deadline:
        start = NOW()
        state = await page.evaluate(SLIDER_STATE, {})
        stop = NOW()
        require(state and stop <= deadline)
        if not state.get("waiting"):
            require(state.pop("instance") == control["instance"] and state == control["target"])
            control.update(ack_seen_us=[start, stop], after=state)
            return
        await asyncio.sleep(.05)
    raise TimeoutError("No matching slider acknowledgement")


async def measure(page, run, root, session, report):
    instance = session[1]
    panel = page.frame_locator("main > iframe")
    inner = panel.frame_locator(".surface > iframe")

    def label(text):
        return inner.get_by_text(text, exact=True).filter(visible=True)

    def guard(stage):
        report["stage"] = stage
        identity(run, root, session)
        require(page.url == URL)

    report["stage"] = "load"
    await page.goto(URL, wait_until="domcontentloaded", timeout=12000)
    await page.wait_for_function("id => session === id && connected && mode === 'live'",
                                 arg=instance, timeout=8000)
    guard("media")
    player = label(re.compile("^Riproduzione$", re.I))
    tile = inner.locator("au3-home-screen-tile").filter(has_text=re.compile(r"^\s*Media\s*$", re.I))
    wizard = inner.locator('au3-first-time-wizard au3-popup[id="POPUP:PopupFirstTimeWizard"]')

    async def close_welcome():
        guard("welcome")
        require("close_welcome" not in report["preparation"])
        start = NOW()
        await wizard.locator("au3-icon.popup__title--closebutton").click(timeout=3000)
        await wizard.wait_for(state="hidden", timeout=3800)
        report["preparation"].append("close_welcome")
        report["welcome_us"] = [start, NOW()]

    await panel.locator("aside[role=status]").wait_for(state="hidden", timeout=24000)
    await label(re.compile("^(Media|Riproduzione)$", re.I)).first.wait_for(timeout=24000)
    if not await player.count():
        guard("home_ready")
        # The tile is painted before the guest attaches its tap handler.
        enabled = tile.locator(".container:not(.state-disabled)").filter(visible=True)
        await enabled.wait_for(timeout=8500)
        ready = NOW()
        await asyncio.sleep(1.1)
        guard("home_media")
        require(await enabled.is_visible())
        report["home_ready_us"] = ready
        media = enabled.get_by_text(re.compile("^Media$", re.I))
        # A late welcome dialog can cover an already enabled tile.
        try:
            await media.click(trial=True, timeout=1600)
        except PlaywrightTimeout:
            if not await wizard.is_visible():
                raise
        if await wizard.is_visible():
            await close_welcome()
            guard("home_media")
        await media.click(timeout=4000)
        report["preparation"].append("home_media")
        guard("media_navigation")
        await page.wait_for_function(
            """() => central.contentDocument.querySelector('.surface > iframe')
                ?.contentWindow.location.hash.startsWith('#/main/media/')""", timeout=6000)
        report["media_entered_us"] = NOW()
    guard("paused_player")
    await player.wait_for(timeout=15000)
    # The play queue appears before the full-screen player. Both have a
    # "Riproduzione" heading and may display the same selected track.
    # A home widget and the animated queue may also carry the paused title.
    # Wait for the list control on the full player before resolving its title.
    report["stage"] = "player_controls"
    screen = inner.locator("#NowPlayingScreen").filter(visible=True)
    queue = screen.get_by_text("Lista", exact=True).filter(visible=True)
    await queue.first.wait_for(timeout=22000)
    guard("player_title")
    title = screen.get_by_text("Passion", exact=True).filter(visible=True)
    await title.first.wait_for(timeout=5000)
    require(await title.count() == 1 and await queue.count() == 1)
    guard("player_pixels")
    retain = report.get("retain_title_clips", False)
    # Allow the player transition to finish before accepting its title.
    for _ in range(18):
        if await wizard.is_visible():
            await close_welcome()
            guard("player_pixels")
        before = await sample(page, instance, retain=retain)
        if all(x["track"] == OLD for x in before.values()):
            break
        require(all(x["track"] != NEW for x in before.values()))
        await asyncio.sleep(.15)
    report["samples"].append(before)
    if "title_diagnostics" in report:
        report["title_diagnostics"]["before"] = await compare_titles(page, instance, OLD)
    require(all(x["track"] == OLD for x in before.values()))
    guard("open_list")
    await queue.click(timeout=3000)
    report["preparation"].append("open_list")
    guard("queue_position")
    item = await reveal_urban(page, inner, report)
    guard("negative")
    last = await read_usb(root, run, instance)
    report["usb"].append(last)
    require(last["track"] == OLD and last["state"] == "PAUSED"
            and last["position_s"] == report["usb"][0]["position_s"])
    negative = await sample(page, instance, retain=retain)
    report["list"] = negative
    require(all(x["track"] != NEW for x in negative.values()) and negative["a1"]["track"] == OLD)
    guard("select_urban")
    require(await item.count() == 1)
    element = await item.element_handle(timeout=1500)
    point = await element.evaluate(QUEUE_POINT, False)
    require(point)
    handle = await element.evaluate_handle(ARM)
    control = report.get("vehicle_input")
    if control:
        await prepare_sliders(page, control)
    pre = await calibrate(handle)
    guard("click")
    require(await page.evaluate("id => session === id && mode === 'live' && connected", instance))
    require(await item.count() == 1 and await element.evaluate(QUEUE_POINT, False) == point)
    start = NOW()
    await page.mouse.click(*point)
    end = NOW()
    report["action_us"] = [start, end]
    if control:
        sent = NOW()
        try:
            state = await page.evaluate(SLIDER_STATE, dict(expected=control, target=control["target"]))
            require(state == dict(instance=control["instance"], **control["before"]))
        except Exception as error:
            report["vehicle_input_error"] = type(error).__name__
        finally:
            control["dispatch_us"] = [sent, NOW()]
    report["calibration"] = [pre, await calibrate(handle)]
    report["events"] = await handle.json_value()
    report["event_us"] = event_bounds(report["calibration"], report["action_us"], report["events"])
    guard("observe")
    deadline = report["event_us"]["click"][0] + WINDOW_US

    async def verify_usb():
        for offset in (450_000, 2_100_000, 3_100_000):
            await asyncio.sleep(max(0, (end+offset-NOW()) / 1e6))
            try:
                report["usb"].append(await read_usb(root, run, instance))
            except ValueError:
                report["usb_incomplete"] = True
                return

    async def verify_sliders():
        try:
            await confirm_sliders(page, control)
        except Exception as error:
            report["vehicle_input_error"] = type(error).__name__

    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(verify_usb())
        if control and "vehicle_input_error" not in report:
            tasks.create_task(verify_sliders())
        while NOW()+200_000 < deadline:
            guard("observe")
            row = await sample(page, instance, retain=retain)
            if NOW() <= deadline:
                report["samples"].append(row)
            await asyncio.sleep(.065)
    guard("evaluate")
    if "title_diagnostics" in report:
        report["title_diagnostics"]["after"] = await compare_titles(page, instance, NEW)
        guard("evaluate")
    require(summarize(report) and not report.get("usb_incomplete"))
    report["status"] = "observed"


async def live(run, report):
    owner = json.loads(playback.viewer.read_private(playback.LINUX / "active.json", 4096))
    root = Path(owner["root"])
    session = playback._session(root, run)
    identity(run, root, session)
    report["instance"] = session[1]
    report["stage"] = "verify_paused_usb"
    initial = await read_usb(root, run, session[1])
    report["usb"].append(initial)
    require(initial["track"] == OLD and initial["state"] == "PAUSED")
    report["stage"] = "chromium"
    with scratch():
        async with async_playwright() as runtime:
            chromium = await runtime.chromium.launch(headless=True, args=[
                "--disable-background-networking", "--disable-component-update", "--disable-sync",
                "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1",
                "--no-proxy-server", "--mute-audio"])
            try:
                context = await chromium.new_context(viewport=dict(width=1440, height=810),
                    device_scale_factor=2, service_workers="block", locale="it-IT",
                    timezone_id="Europe/Rome", accept_downloads=False)
                await context.route("**/*", browser.route_local)
                await context.route_web_socket("**/*", local_socket)
                await measure(await context.new_page(), run, root, session, report)
            finally:
                await chromium.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--live", required=True, metavar="RUN")
    parser.add_argument("--diagnose-titles", action="store_true",
                        help="Compare title signatures from a clip and a DPR 2 viewport outside timing")
    parser.add_argument("--retain-title-clips", action="store_true",
                        help="Include the exact two small PNG clips per timed sample for offline verification")
    parser.add_argument("--paired-input", action="store_true",
                        help="Also change the viewer sliders once, recording the ack separately from the title")
    args = parser.parse_args()
    run = args.live
    if not re.fullmatch(r"L[0-9]{3,5}", run):
        parser.error("Choose one active Linux run")
    report = dict(run=run, status="insufficient", stage="identity", clock="CLOCK_MONOTONIC",
                  actor="Playwright pointer", action="USB Passion paused to Urban", samples=[], usb=[],
                  preparation=[], resolution="1440x810@2", profile="HYBRID A1",
                  calibration_fields=["host_start_us", "iframe_performance_us", "host_end_us"],
                  event_fields=["type", "trusted_urban", "iframe_event_us", "iframe_handler_us"],
                  limits="Signed sampling brackets. A1 metadata is not a latch. A1 clock hash is not OCR.")
    if args.diagnose_titles:
        report["title_diagnostics"] = {}
    if args.paired_input:
        report["vehicle_input"] = dict(actor="viewer sliders")
    if args.retain_title_clips or args.paired_input:
        report["retain_title_clips"] = True
    try:
        asyncio.run(asyncio.wait_for(live(run, report), timeout=65))
    except Exception as error:
        # Playwright exceptions can include DOM excerpts. Never emit their messages.
        report.update(status="insufficient", error=type(error).__name__)
        if "strict mode violation" in str(error):
            report["reason"] = "ambiguous_target"
    print(json.dumps(report, indent=2, allow_nan=False))
    return 0 if report["status"] == "observed" and "vehicle_input_error" not in report else 1


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main())
