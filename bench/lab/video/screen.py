"""Draw the 1920x720 picture that the simulated head unit sends to the cluster.

SIMULATED source. Black outside the visible rectangle of the original centre. Text and bar
follow the proportions of the original player page: white text, thin amber bar, no boxes.
The font is Barlow Semi Condensed, SIL Open Font License, from lab/phone/ui/fonts.
"""
from functools import lru_cache
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

WIDTH, HEIGHT = 1920, 720
FONTS = Path(__file__).resolve().parents[1] / "phone/ui/fonts"
WHITE, GREY, AMBER = (244, 246, 247), (178, 184, 188), (251, 178, 21)
MARK_BITS, MARK_CELL = 18, 10


@lru_cache(None)
def font(size, weight="Regular"):
    return ImageFont.truetype(str(FONTS / f"BarlowSemiCondensed-{weight}.ttf"), size)


def clock(seconds):
    seconds = max(0, int(seconds))
    return f"{seconds // 3600}:{seconds // 60 % 60:02}:{seconds % 60:02}" if seconds >= 3600 else f"{seconds // 60}:{seconds % 60:02}"


def shorten(text, face, width):
    if face.getlength(text) <= width:
        return text
    while text and face.getlength(text + "…") > width:
        text = text[:-1]
    return text.rstrip() + "…"


def mark(number):
    """Append white and black references so even 0 and 4095 have contrast."""
    n = number & 4095
    word = n | ((n ^ n >> 4 ^ n >> 8) & 15) << 12 | 1 << 16
    strip = np.full((MARK_CELL + 4, MARK_BITS * MARK_CELL + 4, 4), 12, np.uint8)
    for i in range(MARK_BITS):
        strip[2:-2, 2 + i * MARK_CELL:2 + (i + 1) * MARK_CELL] = 235 if word >> i & 1 else 12
    return strip


def mark_place(area):
    x, y, w, h = area
    return x + w // 2 - MARK_BITS * MARK_CELL // 2, y + h - 36


def read_mark(pixels, area):
    """Decode the picture number from an A1 image, None when it is not visible or damaged."""
    x, y = mark_place(area)
    row = pixels[y + 4:y + 6, x:x + MARK_BITS * MARK_CELL, :3].astype(np.float32).mean(axis=(0, 2))
    cells = row.reshape(MARK_BITS, MARK_CELL)[:, 3:7].mean(axis=1)
    white, black = cells[-2:]
    if white < 90 or white - black < 60:
        return None
    word = int(((cells[:-2] > (white + black) / 2) << np.arange(16)).sum())
    n = word & 4095
    return n if word >> 12 == (n ^ n >> 4 ^ n >> 8) & 15 else None


class Layer:
    """A drawing with alpha, kept ready for a fast blend."""

    def __init__(self, image, x, y):
        rgba = np.asarray(image, np.uint16)
        alpha = rgba[..., 3:]
        self.keep = 255 - alpha
        self.color = np.dstack((rgba[..., 2::-1] * alpha, np.zeros_like(alpha)))
        self.x, self.y = x, y

    def blend(self, canvas):
        h, w = self.keep.shape[:2]
        part = canvas[self.y:self.y + h, self.x:self.x + w]
        part[...] = (part * self.keep + self.color) >> 8


class Screen:
    def __init__(self, area, marker=False):
        self.canvas = np.zeros((HEIGHT, WIDTH, 4), np.uint8)
        self.marker = marker
        self.place(area)

    def place(self, area):
        self.canvas[:] = 0
        self.area = tuple(area)
        self.cache = {}

    def layer(self, name, key, draw):
        """Draw again only when the content changed."""
        old = self.cache.get(name)
        if old is None or old[0] != key:
            self.cache[name] = old = key, draw()
        return old[1]

    def film(self, pixels, number, state=None, message=""):
        """One picture of the film. state adds title, time and bar, message a line at the top."""
        x, y, w, h = self.area
        ph, pw = pixels.shape[:2]
        left, top = x + (w - pw) // 2, y + (h - ph) // 2
        if (pw, ph) != (w, h):
            self.canvas[y:y + h, x:x + w] = 0
        self.canvas[top:top + ph, left:left + pw] = pixels
        if state:
            key = state["title"], state["artist"], int(state["position"]), int(state["duration"]), state["paused"]
            self.layer("strip", key, lambda: self.strip(state)).blend(self.canvas)
            key = state["volume"], state["muted"], message
            self.layer("top", key, lambda: self.top(state, message)).blend(self.canvas)
        if self.marker:
            self.stamp(number)

    def stamp(self, number):
        left, top = mark_place(self.area)
        strip = mark(number)
        self.canvas[top - 2:top - 2 + strip.shape[0], left - 2:left - 2 + strip.shape[1]] = strip

    def strip(self, state):
        x, y, w, h = self.area
        size = min(104, h)
        image = Image.new("RGBA", (w, size))
        image.putalpha(Image.linear_gradient("L").resize((w, size)).point(lambda v: min(215, v * 5 // 4)))
        draw = ImageDraw.Draw(image)
        edge, bar = round(w * .06), size - 16
        times = clock(state["position"]), "-" + clock(state["duration"] - state["position"])
        face, small = font(28, "Medium"), font(23)
        right = w - edge
        draw.text((right, bar - 12), times[1], WHITE, small, anchor="rs")
        middle = right - small.getlength(times[1]) - 11
        draw.line((middle, bar - 30, middle, bar - 10), WHITE, 1)
        draw.text((middle - 11, bar - 12), times[0], WHITE, small, anchor="rs")
        left = edge
        if state["paused"]:
            for at in (left, left + 9):
                draw.rectangle((at, bar - 31, at + 4, bar - 12), WHITE)
            left += 24
        room = middle - 22 - small.getlength(times[0]) - left
        draw.text((left, bar - 12), shorten(state["title"], face, room), WHITE, face, anchor="ls")
        self.bar(draw, edge, right, bar, state)
        return Layer(image, x, y + h - size)

    @staticmethod
    def bar(draw, left, right, y, state):
        at = left + (right - left) * min(1, state["position"] / max(.1, state["duration"]))
        draw.rectangle((left, y, right, y + 2), (140, 140, 140))
        draw.rectangle((left, y, round(at), y + 2), AMBER)

    def top(self, state, message):
        x, y, w, _ = self.area
        image = Image.new("RGBA", (w, 54))
        image.putalpha(Image.linear_gradient("L").rotate(180).resize((w, 54)).point(lambda v: v * 3 // 4))
        draw, edge, face = ImageDraw.Draw(image), round(w * .06), font(21)
        sound = "Muto" if state["muted"] else f"Volume {state['volume']}"
        draw.text((w - edge, 28), sound, GREY if state["muted"] else WHITE, face, anchor="rs")
        if message:
            draw.text((edge, 28), shorten(message, face, w - 3 * edge - face.getlength(sound)), GREY, face, anchor="ls")
        return Layer(image, x, y)

    def page(self, state, cover, message):
        """Title and cover instead of the film, while the sound goes on."""
        x, y, w, h = self.area
        key = tuple(state[k] for k in ("title", "artist", "paused", "volume", "muted")) + (
            int(state["position"]), int(state["duration"]), message, id(cover))
        self.canvas[y:y + h, x:x + w] = self.layer("page", key, lambda: self.draw_page(state, cover, message))

    def draw_page(self, state, cover, message):
        _, _, w, h = self.area
        image = Image.new("RGB", (w, h))
        draw, edge = ImageDraw.Draw(image), round(w * .06)
        size = min(170, h - 150)
        top = 22
        if cover is not None:
            image.paste(Image.fromarray(cover[..., 2::-1]).resize((size, size), Image.LANCZOS), (edge, top))
        else:
            self.sleeve(draw, edge, top, size)
        left = edge + size + 24
        big, small = font(32, "Medium"), font(23)
        lines, line = [], ""
        for word in state["title"].split():
            if line and big.getlength(f"{line} {word}") > w - edge - left:
                lines.append(line)
                line = word
            else:
                line = f"{line} {word}".strip()
        lines.append(line)
        if len(lines) > 3:
            lines[2:] = [" ".join(lines[2:])]
        for i, text in enumerate(lines):
            draw.text((left, top + 28 + i * 38), shorten(text, big, w - edge - left), WHITE, big, anchor="ls")
        draw.text((left, top + 28 + len(lines) * 38), shorten(state["artist"], small, w - edge - left), GREY, small, anchor="ls")
        y = h - 88
        draw.text((edge, y), message, GREY, font(21), anchor="ls")
        draw.text((w - edge, y), f"{clock(state['position'])} | -{clock(state['duration'] - state['position'])}", WHITE, small,
                  anchor="rs")
        self.bar(draw, edge, w - edge, y + 16, state)
        pixels = np.zeros((h, w, 4), np.uint8)
        pixels[..., :3] = np.asarray(image)[..., ::-1]
        return pixels

    @staticmethod
    def sleeve(draw, x, y, size):
        """Neutral film sleeve for a file without a cover."""
        draw.rectangle((x, y, x + size, y + size), (34, 40, 44))
        hole = size // 12
        for i in range(6):
            at = y + hole // 2 + i * 2 * hole
            for side in (x + hole // 2, x + size - hole - hole // 2):
                draw.rectangle((side, at, side + hole, at + hole), (10, 12, 13))
        c, r = size / 2, size / 7
        draw.polygon([(x + c - r * .8, y + c - r), (x + c - r * .8, y + c + r), (x + c + r, y + c)], GREY)
