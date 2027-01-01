#!/usr/bin/env python3
"""Make a test film with known content: clip.py OUTPUT.mkv --fps 60 --seconds 60 [--size 1280x720]

Every picture is different: large picture number, a disc that turns once in two seconds and a
bar that crosses the screen. Each second starts with a white field of 50 ms and a tone of 1 kHz
with the same start and length. The sound is FLAC, without encoder delay.
"""
import argparse
from fractions import Fraction
import math
from pathlib import Path
import subprocess
import sys
import tempfile
import wave

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import numpy as np
from PIL import Image, ImageDraw

from video.screen import AMBER, WHITE, font
from video.source import tool

FLASH = .05


def draw(size, n, fps):
    w, h = size
    at = n / fps
    image = Image.new("RGB", size, (24, 32, 38))
    pen = ImageDraw.Draw(image)
    for i in range(0, w, w // 16):
        pen.line((i, 0, i, h), (44, 56, 64), 2)
    for i in range(0, h, h // 9):
        pen.line((0, i, w, i), (44, 56, 64), 2)
    r, cx, cy = h * .28, w * .2, h * .42
    pen.ellipse((cx - r, cy - r, cx + r, cy + r), outline=WHITE, width=4)
    pen.pieslice((cx - r, cy - r, cx + r, cy + r), -90, -90 + at % 2 * 180, fill=AMBER)
    pen.text((w * .82, h * .36), f"{n}", WHITE, font(h // 7, "SemiBold"), anchor="mm")
    pen.text((w * .82, h * .52), f"{at:.2f} s", WHITE, font(h // 14), anchor="mm")
    x = at % 4 / 4 * w
    pen.rectangle((x, h * .72, x + w * .02, h * .8), AMBER)
    if at % 1 < FLASH - 1e-6:
        pen.rectangle((w * .4, h * .3, w * .62, h * .7), (255, 255, 255))
    return image


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("output", type=Path)
    parser.add_argument("--fps", type=Fraction, default=Fraction(60))
    parser.add_argument("--seconds", type=int, default=60)
    parser.add_argument("--size", type=lambda v: tuple(map(int, v.split("x"))), default=(1280, 720))
    args = parser.parse_args()
    rate = 48000
    t = np.arange(args.seconds * rate) / rate
    tone = np.where(t % 1 < FLASH, .5 * np.sin(2 * math.pi * 1000 * t), 0)
    with tempfile.TemporaryDirectory() as folder:
        sound = Path(folder) / "tone.wav"
        with wave.open(str(sound), "wb") as out:
            out.setparams((2, 2, rate, 0, "NONE", ""))
            out.writeframes(np.repeat((tone * 32767).astype(np.int16)[:, None], 2, 1).tobytes())
        w, h = args.size
        encoder = subprocess.Popen(
            [tool("ffmpeg"), "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-r", str(args.fps),
             "-i", "pipe:0", "-i", str(sound), "-c:v", "libx264", "-preset", "veryfast", "-crf", "14", "-g", "60",
             "-pix_fmt", "yuv420p", "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", "-vf",
             "scale=out_color_matrix=bt709:out_range=tv", "-c:a", "flac", "-metadata", f"title=Prova {float(args.fps):g} al secondo",
             "-metadata", "artist=Banco", str(args.output)], stdin=subprocess.PIPE)
        for n in range(round(args.seconds * args.fps)):
            encoder.stdin.write(draw(args.size, n, args.fps).tobytes())
        encoder.stdin.close()
        sys.exit(encoder.wait())


if __name__ == "__main__":
    main()
