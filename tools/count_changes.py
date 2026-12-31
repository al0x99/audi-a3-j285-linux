"""Count changed pixels in consecutive local PNGs, optionally within one rectangle."""

import argparse
from pathlib import Path

try:
    from PIL import Image, ImageChops
except ImportError:
    raise SystemExit("Install Pillow or run with 'uv run --with pillow tools/count_changes.py'.") from None


def peak_channel(image):
    red, green, blue = image.split()
    return ImageChops.lighter(ImageChops.lighter(red, green), blue)


def changed_pixels(before, after, tolerance=0):
    peak = peak_channel(ImageChops.difference(before, after))
    return sum(peak.histogram()[tolerance + 1:])


def source_matches(source, before, after):
    """Count nonblack source pixels, prior matches and new exact matches."""
    def mask(image):
        return peak_channel(image).point(lambda value: 255 if value else 0)

    active = mask(source)
    eligible = ImageChops.darker(active, mask(ImageChops.difference(source, before)))
    added = ImageChops.subtract(eligible, mask(ImageChops.difference(source, after)))
    total = active.histogram()[255]
    return total, total - eligible.histogram()[255], added.histogram()[255]


def read_png(path, label, box, size):
    try:
        with Image.open(path, formats=["PNG"]) as source:
            if getattr(source, "is_animated", False):
                raise ValueError(f"{label} is animated. Use one PNG per frame.")
            if size is not None and source.size != size:
                raise ValueError(f"{label} has different dimensions.")
            if box is not None:
                left, top, right, bottom = box
                if not (0 <= left < right <= source.width and 0 <= top < bottom <= source.height):
                    raise ValueError("The rectangle must be nonempty and inside the image.")
            pixels = source.crop(box).convert("RGBA")
            current = Image.new("RGB", pixels.size, "black")
            current.paste(pixels, mask=pixels.getchannel("A"))
            return source.size, current
    except (OSError, Image.DecompressionBombError) as error:
        raise ValueError(f"Cannot read {label.lower()} as a PNG.") from error


def compare(paths, box, tolerance=0, source_path=None):
    if source_path is not None and len(paths) != 2:
        raise ValueError("--source needs exactly two display images in before, after order.")
    if len(paths) < 2:
        raise ValueError("Provide at least two PNGs.")
    size = previous = reference = None
    if source_path is not None:
        size, reference = read_png(source_path, "Source", box, None)
    changes = 0
    for index, path in enumerate(paths, start=1):
        size, current = read_png(path, f"Image {index}", box, size)
        if previous is not None:
            count = changed_pixels(previous, current, tolerance)
            print(f"{index - 1} -> {index}: {count} of {current.width * current.height} pixels")
            if reference is not None:
                total, prior, added = source_matches(reference, previous, current)
                print(f"Nonblack source pixels: {total}")
                print(f"Already matched before: {prior}")
                print(f"New exact matches: {added}")
            changes += int(count > 0)
        previous = current
    print(f"Changed pairs: {changes} of {len(paths) - 1}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", nargs="+", type=Path, help="PNG paths in order, or one directory sorted by filename")
    parser.add_argument("--box", nargs=4, type=int, metavar=("LEFT", "TOP", "RIGHT", "BOTTOM"),
                        help="Pixel coordinates, excluding the right and bottom edges")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--tolerance", type=int, default=0, metavar="N",
                      help="Count a pixel if any RGB channel changes by more than N (0–255, default 0)")
    mode.add_argument("--source", type=Path, metavar="PNG",
                      help="Count new exact RGB matches to a nonblack source over two display images")
    args = parser.parse_args()
    if not 0 <= args.tolerance <= 255:
        parser.error("--tolerance must be between 0 and 255.")
    paths = args.inputs
    try:
        if len(paths) == 1 and paths[0].is_dir():
            paths = sorted(p for p in paths[0].iterdir() if p.suffix.lower() == ".png")
        compare(paths, args.box, args.tolerance, args.source)
    except OSError:
        parser.error("Cannot read the input directory.")
    except ValueError as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
