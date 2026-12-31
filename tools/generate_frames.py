"""Generate three PNG sequences to distinguish visible changes from transport changes."""

import argparse
from pathlib import Path
import struct
import zlib


def chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def frame(width: int, height: int, right: bool, extra_rows: int = 0, bright: bool = False) -> bytes:
    # Filter byte 0 precedes each RGB scanline. The marker scales with the visible area.
    background = b"\x20\x28\x30"
    marker = b"\xf0\xb4\x5a"
    side = width // 60
    x = width * (3 if right else 1) // 4 - side // 2
    y = (height - side) // 2
    plain = b"\0" + background * width
    marked = b"\0" + background * x + marker * side + background * (width - x - side)
    pixels = plain * y + marked * side + plain * (height - y - side)
    stripe = b"\x00\x99\xff" if bright else b"\0\0\0"
    pixels += (b"\0" + stripe * width) * extra_rows
    header = struct.pack(">IIBBBBB", width, height + extra_rows, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b""))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="A new directory to create")
    root = parser.parse_args().output
    try:
        root.mkdir()
    except OSError as error:
        parser.error(str(error))

    profiles = (("alt", 1440, 540, 0), ("visible", 1920, 720, 0), ("transport", 1920, 720, 2))
    for name, width, height, extra in profiles:
        folder = root / name
        folder.mkdir()
        for index, position in enumerate("AABBA"):
            image = frame(width, height, position == "B", extra, index % 2 == 1)
            (folder / f"{index:03d}.png").write_bytes(image)
        print(f"{folder}: 5 PNGs, {width} x {height + extra}")


if __name__ == "__main__":
    main()
