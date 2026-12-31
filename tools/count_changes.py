"""Count changed pixels in consecutive local PNGs, optionally within one rectangle."""

import argparse
from pathlib import Path

try:
    from PIL import Image, ImageChops
except ImportError:
    raise SystemExit("Install Pillow or run with 'uv run --with pillow tools/count_changes.py'.") from None


def changed_pixels(before, after, tolerance=0):
    red, green, blue = ImageChops.difference(before, after).split()
    peak = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    return sum(peak.histogram()[tolerance + 1:])


def compare(paths, box, tolerance=0):
    if len(paths) < 2:
        raise ValueError("Provide at least two PNGs.")
    size = previous = None
    changes = 0
    for index, path in enumerate(paths, start=1):
        try:
            with Image.open(path, formats=["PNG"]) as source:
                if getattr(source, "is_animated", False):
                    raise ValueError(f"Image {index} is animated. Use one PNG per frame.")
                if size is not None and source.size != size:
                    raise ValueError(f"Image {index} has different dimensions.")
                size = source.size
                if box is not None:
                    left, top, right, bottom = box
                    if not (0 <= left < right <= source.width and 0 <= top < bottom <= source.height):
                        raise ValueError("The rectangle must be nonempty and inside the image.")
                pixels = source.crop(box).convert("RGBA")
                current = Image.new("RGB", pixels.size, "black")
                current.paste(pixels, mask=pixels.getchannel("A"))
        except (OSError, Image.DecompressionBombError) as error:
            raise ValueError(f"Cannot read image {index} as a PNG.") from error
        if previous is not None:
            count = changed_pixels(previous, current, tolerance)
            print(f"{index - 1} -> {index}: {count} of {current.width * current.height} pixels")
            changes += int(count > 0)
        previous = current
    print(f"Changed pairs: {changes} of {len(paths) - 1}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", nargs="+", type=Path, help="PNG paths in order, or one directory sorted by filename")
    parser.add_argument("--box", nargs=4, type=int, metavar=("LEFT", "TOP", "RIGHT", "BOTTOM"),
                        help="Pixel coordinates, excluding the right and bottom edges")
    parser.add_argument("--tolerance", type=int, default=0, metavar="N",
                        help="Count a pixel if any RGB channel changes by more than N (0–255, default 0)")
    args = parser.parse_args()
    if not 0 <= args.tolerance <= 255:
        parser.error("--tolerance must be between 0 and 255.")
    paths = args.inputs
    try:
        if len(paths) == 1 and paths[0].is_dir():
            paths = sorted(p for p in paths[0].iterdir() if p.suffix.lower() == ".png")
        compare(paths, args.box, args.tolerance)
    except OSError:
        parser.error("Cannot read the input directory.")
    except ValueError as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
