"""Original 720p30 visual timecode and stereo test tones for a parked LIVI session."""
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import shutil
import subprocess as sp
import wave
import zlib

import numpy as np
from PIL import Image, ImageDraw, ImageFont

W, H, FPS, SECONDS, RATE = 1280, 720, 30, 24, 48_000
COUNT = FPS * SECONDS
NAME = "Zaffiro30"
VIDEO = Path("/tmp/audio/Videos") / (NAME + ".mp4")
OUT = Path("/evidence")
# One note per second, with rounded integer pitches so a half-second FFT can identify each.
TONES = (392, 494, 588, 740, 660, 524, 440, 392, 330, 440, 554, 660,
         784, 698, 588, 466, 350, 392, 494, 620, 524, 440, 392, 294)
PALETTES = [
    ("#103F48", "#6AEAC8", "LAGUNA"),
    ("#162C62", "#94BCFF", "NOTTE"),
    ("#452451", "#E6ACFA", "ALBA"),
    ("#672C23", "#FFCA74", "TRAMONTO"),
]
BASE = "/usr/share/fonts/truetype/dejavu/DejaVuSans"
X, Y, STEP = 113, 242, 34
WIDTHS = {"main": W, "cluster": 1920}
TEMP = Path("/tmp/frames")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def sha(path):
    with path.open("rb") as stream:
        return sha256(stream.read()).hexdigest()


def read(name):
    return json.loads((OUT / name).read_bytes())


def rows(name):
    return [json.loads(line) for line in (OUT / name).read_bytes().splitlines()]


def save(name, value):
    (OUT / name).write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n")


def bits(index):
    checksum = zlib.crc32(index.to_bytes(2, "big")) & 31
    value = 0x8000 | (index << 5) | checksum
    word = [(value >> n) & 1 for n in range(15, -1, -1)]
    return word + [1 - v for v in word]


def marker(pixels, origin_y=0):
    """Read 32 gray patches. Return None on a weak, inconsistent or out-of-range word."""
    y = Y - origin_y
    tiles = pixels[y-4:y+4, X-4:X-4+32*STEP, :3].reshape(8, 32, STEP, 3)[:, :, :8, :]
    levels = np.median(tiles, axis=(0, 2, 3)).astype(np.uint8).tolist()
    word = [int(x >= 160) for x in levels]
    frame = sum(v << (9-i) for i, v in enumerate(word[1:11]))
    ok = frame < COUNT and all(x <= 95 or x >= 160 for x in levels) and bits(frame) == word
    return (frame if ok else None), levels


def draw_tone(path):
    t = np.arange(RATE) / RATE
    envelope = np.minimum(1, t * 80) * np.exp(-1.5*t) * np.clip((.94-t)*14, 0, 1)
    with wave.open(str(path), "wb") as stream:
        stream.setparams((2, 2, RATE, 0, "NONE", "not compressed"))
        for i, hz in enumerate(TONES):
            phase = 2*np.pi*hz*t
            chord = np.sin(phase) + .18*np.sin(2*phase)
            levels = (0.17, 0.13) if i % 2 == 0 else (0.13, 0.17)
            audio = (envelope * chord * (1 if i % 3 else .68))[:, None] * levels
            stream.writeframesraw(np.rint(audio * 32767).astype("<i2").tobytes())


def cards():
    mono = ImageFont.truetype(BASE + "Mono.ttf", 28)
    heading = ImageFont.truetype(BASE + "-Bold.ttf", 64)
    number = ImageFont.truetype(BASE + "Mono-Bold.ttf", 94)
    for i in range(COUNT):
        bg, accent, name = PALETTES[i // 180]
        if i % 180 == 0:
            base = Image.new("RGB", (W, H), bg)
            d = ImageDraw.Draw(base)
            d.text((144, 48), "ZAFFIRO   /   VIDEO LOCALE", font=mono, fill="white")
            d.text((94, 105), name, font=heading, fill=accent)
            d.rounded_rectangle((76, 182, 1203, 300), radius=20, fill="#131C27")
            d.text((94, 566), "1280 × 720    30 fps    H.264 + AAC", font=mono, fill="white")
            for x in range(96, 1185, 68):
                d.line((x, 445, x, 475), fill=accent, width=2)
            d.line((96, 460, 1184, 460), fill=accent, width=3)
        photo = base.copy()
        d = ImageDraw.Draw(photo)
        d.text((1184, 67), f"{i:03}", font=number, fill="white", anchor="rt")
        for j, v in enumerate(bits(i)):
            x = X + j*STEP
            d.rectangle((x-13, Y-36, x+12, Y+35), fill="#F2F2F2" if v else "#262626")
        phase = i * 2 * math.pi / 120
        x = round(640 - 544*math.cos(phase))
        d.ellipse((x-20, 440, x+20, 480), fill=accent, outline="white", width=3)
        d.text((1184, 571), f"{i//FPS:02}s    {TONES[i//FPS]} Hz", font=mono, fill=accent, anchor="rt")
        yield photo


def create():
    require(Path(os.environ["XDG_VIDEOS_DIR"]) == VIDEO.parent, "Invalid local video root")
    with wave.open(str(Path(os.environ["XDG_MUSIC_DIR"]) / "A.wav"), "wb") as stream:
        stream.setparams((2, 2, RATE, 0, "NONE", "not compressed"))
        stream.writeframes(bytes(RATE * 4))
    wav = Path("/tmp/notes.wav")
    draw_tone(wav)
    command = ["ffmpeg", "-nostdin", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
               "-s", f"{W}x{H}", "-framerate", str(FPS), "-i", "pipe:0", "-i", str(wav),
               "-codec:v", "libx264", "-threads:v", "3", "-preset", "veryfast", "-crf", "14",
               "-pix_fmt", "yuv420p", "-g", str(FPS*2), "-bf", "0", "-movflags", "+faststart",
               "-codec:a", "aac", "-b:a", "192k", "-metadata", f"title={NAME}", str(VIDEO)]
    with sp.Popen(command, stdin=sp.PIPE) as encoder:
        for photo in cards():
            encoder.stdin.write(photo.tobytes())
        encoder.stdin.close()
        require(encoder.wait(20) == 0, "Movie encoding failed")
    info = json.loads(sp.check_output(["ffprobe", "-v", "error", "-show_entries",
        "stream=codec_name,width,height,pix_fmt,r_frame_rate,nb_frames,duration,sample_rate,channels",
        "-of", "json", str(VIDEO)], timeout=4))["streams"]
    require(len(info) == 2 and info[0]["codec_name"] == "h264" and info[1]["codec_name"] == "aac"
            and int(info[0]["nb_frames"]) == COUNT, "Unexpected local movie")
    shutil.copyfile(VIDEO, OUT / VIDEO.name)
    save("input.json", dict(file=VIDEO.name, source=str(VIDEO), sha256=sha(VIDEO), streams=info,
        origin="SIMULATED", generator_sha256=sha(Path(__file__)), fps=FPS, duration_ms=SECONDS*1000,
        frame_index_base=0, tones_hz=TONES, audio_rate=RATE, marker="1 + 10-bit ID + low 5 bits of "
        "CRC32(big endian uint16 ID), MSB first, then inverted word", first_center=[X, Y], step=STEP,
        encoder_version=sp.check_output(["ffmpeg", "-version"], text=True).splitlines()[0],
        encoder=command))


if __name__ == "__main__":
    create()
