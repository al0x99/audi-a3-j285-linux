"""Two short original instrumental tracks for a virtual PulseAudio sink."""
import os
import subprocess as sp
import wave
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from lab.road_world import MOTORWAY, route

MUSIC = Path("/tmp/audio/Music")
RATE = 48_000
ALBUM = "Suite urbana"
TRACKS = ("Via dei Portici", "Viali al tramonto")


def _render_wave(index, wav):
    t = np.arange(2 * RATE) / RATE
    rng = np.random.default_rng(8554 + index)
    bars = ((45, 52, 59, 60, 64), (41, 48, 55, 57, 64), (48, 55, 59, 62, 67), (43, 50, 57, 59, 62))
    if index:
        bars = ((38, 45, 50, 53, 60), (43, 50, 53, 59, 64), (40, 47, 52, 55, 62), (45, 52, 55, 61, 65))
    with wave.open(str(wav), "wb") as stream:
        stream.setparams((2, 2, RATE, 0, "NONE", "not compressed"))
        for bar in range(30):
            chord = bars[bar % 4]
            audio = np.zeros((len(t), 2))
            for n, note in enumerate(chord):
                phase = t * (2 * np.pi * 440 * 2 ** ((note - 69) / 12))
                level = np.minimum(1, t * 32) * np.exp(-t * 1.8)
                voice = np.sin(phase) + .23 * np.sin(2.002 * phase) + .09 * np.sin(3 * phase)
                audio += (voice * level * .08)[:, None] * (1 - n * .12, .56 + n * .11)
            for beat in range(8):
                idx = beat * RATE // 4
                s = t[:RATE // 4]
                drum = .015 * rng.normal(size=s.shape) * np.exp(-s * 70)
                if beat in (0, 4):
                    drum += .19 * np.sin(2 * np.pi * (55 * s + 3 * (1 - np.exp(-s*40)))) * np.exp(-s * 22)
                if beat in ((0, 3, 4, 6, 7) if index else (1, 3, 5, 6)):
                    f = 440 * 2 ** ((chord[(bar + beat) % 4 + 1] + 12 - 69) / 12)
                    drum += .052 * np.sin(2 * np.pi * f * s) * np.exp(-s * 12)
                audio[idx:idx + len(s)] += (drum * np.minimum(1, (.25 - s) * 90))[:, None]
            audio *= np.minimum(1, (2 - t) * 16)[:, None]
            stream.writeframesraw(np.rint(audio.clip(-.95, .95)*32767).astype("<i2").tobytes())


def cover(index):
    """Draw a record sleeve using successive sections of the synthetic road."""
    ink, land, street, river, accent, label = (
        ("#102941", "#17465C", "#30657A", "#148896", "#53E5C8", "#FFCA55"),
        ("#391E3A", "#612741", "#88405C", "#AB4D57", "#FF8951", "#FFE078"),
    )[index]
    paper = "#FFF4D8"
    art = Image.new("RGB", (1040, 1040), land)
    d = ImageDraw.Draw(art)
    font = "/usr/share/fonts/truetype/liberation/Liberation"
    bold = ImageFont.truetype(font + "Sans-Bold.ttf", 151 if index else 172)
    mono = ImageFont.truetype(font + "Mono-Bold.ttf", 36)

    # Street blocks, a river and two broad boulevards.
    for n in range(18):
        x, y = 85*n, 164 + 62*n
        d.line((x, 443, x-172, 1040), fill=street, width=5 if n % 4 else 12)
        d.line((0, y, 1040, y+300), fill=street, width=11 if n % 4 == 2 else 5)
    d.polygon([(234, 443), (234, 596), (434, 796), (649, 796), (649, 443)], fill=land)
    for n in range(5):
        d.line((260+80*n, 443, 260+80*n, 622+min(160, 80*n)), fill=street, width=6)
        d.line((237+max(0, 74*n-113), 478+74*n, 649, 478+74*n), fill=street, width=6)
    d.line([(234, 443), (234, 596), (434, 796), (649, 796)], fill=street, width=9)
    d.line([(0, 785), (223, 785), (510, 498), (1040, 498)], fill=street, width=15)
    d.line([(113, 1040), (422, 731), (850, 731), (1040, 541)], fill=street, width=15)
    d.ellipse((476, 464, 544, 532), fill=street)
    d.ellipse((491, 479, 529, 517), fill=land)
    d.polygon([(650, 443), (650, 590), (485, 755), (485, 895), (340, 1040),
               (424, 1040), (543, 921), (543, 780), (709, 614), (709, 443)], fill=river)

    if index:
        art = art.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        d = ImageDraw.Draw(art)
    d.rectangle((0, 0, 1040, 442), fill=ink)

    # Vinyl grooves and a paper label.
    for r in range(223, 87, -13):
        d.ellipse((879-r, 141-r, 879+r, 141+r), outline=street, width=4)
    d.ellipse((793, 55, 965, 227), fill=label)
    d.text((879, 141), f"{index+1:02d}", font=ImageFont.truetype(font + "Sans-Bold.ttf", 94),
           anchor="mm", fill=ink)
    d.text((61, 58), " ".join(ALBUM.upper()), font=mono, anchor="lt", fill=accent)
    first, last = TRACKS[index].rsplit(" ", 1)
    for y, part in ((117, first), (268, last)):
        d.text((49, y), part, font=bold, anchor="lt", fill=paper)

    # Stretch the lateral bends of each section to fill the sleeve.
    road = route()
    split = road["kind"].index(MOTORWAY)
    section = road["line"][split:] if index else road["line"][:split + 1]
    across, _, along, _ = np.asarray(section).T
    t = (along - along[0]) / (along[-1] - along[0])
    bend = across - np.interp(t, [0, 1], across[[0, -1]])
    bend += .64 * np.ptp(bend) * t
    x = -20 + 1100 * t
    y = 923 - 310 * (bend - bend.min()) / max(1.0, np.ptp(bend))
    for r, color in ((33, ink), (25, accent)):
        for cx, cy in zip(x, y):
            d.ellipse((cx-r, cy-r, cx+r, cy+r), fill=color)
    length = np.r_[0, np.cumsum(np.hypot(np.diff(x), np.diff(y)))]
    for s in np.arange(0, length[-1], 40):
        xy = [tuple(np.interp(p, length, v) for v in (x, y)) for p in (s, s+20)]
        d.line(xy, fill=ink, width=6)

    # Two beamed pairs sit on the road like notes on a staff.
    for a, b in ((100, 308), (653, 878)):
        ya, yb = np.interp([a, b], x, y)
        top = min(ya, yb) - 117
        for offset, color in ((8, ink), (0, paper)):
            left, right = a+17-offset, b+31+offset
            d.polygon([(left, top-16-offset), (right, top-39-offset),
                       (right, top-8+offset), (left, top+15+offset)], fill=color)
            for u, v, h in ((a, ya, top), (b, yb, top-23)):
                d.rectangle((u+17-offset, h, u+31+offset, v), fill=color)
                d.ellipse((u-34-offset, v-27-offset, u+31+offset, v+26+offset), fill=color)
    return art.resize((520, 520), Image.Resampling.LANCZOS)


def render(index):
    """Publish only a complete FLAC track, with one embedded front cover."""
    MUSIC.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(dir=MUSIC.parent) as tmp:
        wav, png, flac = (Path(tmp) / name for name in ("audio.wav", "cover.png", "track.flac"))
        _render_wave(index, wav)
        cover(index).save(png)
        sp.run(["ffmpeg", "-nostdin", "-v", "error", "-i", wav, "-i", png,
                "-map", "0:a", "-map", "1:v", "-c:a", "flac", "-c:v", "copy",
                "-disposition:v:0", "attached_pic", "-metadata:s:v:0", "comment=Cover (front)",
                "-metadata", f"title={TRACKS[index]}", "-metadata", f"album={ALBUM}",
                "-metadata", f"track={index+1}", flac], check=True, timeout=15)
        flac.replace(MUSIC / (TRACKS[index] + ".flac"))
        if os.environ.get("A3_MUSIC_CARD") == "1":
            # These bytes, copied by the FLAC muxer above, are the only allowed covers.
            with Path(f"/exchange/front-{index}.png").open("xb") as file:
                file.write(png.read_bytes())


if __name__ == "__main__":
    for i in range(len(TRACKS)):
        render(i)
