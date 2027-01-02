"""Count pixel changes in local PNGs or compare two recordings by filename or visible state."""

from __future__ import annotations

import argparse
import csv
import sys
from collections import Counter
from hashlib import sha256
from itertools import chain
from pathlib import Path

try:
    from PIL import Image, ImageChops
except ImportError:
    raise SystemExit("Install Pillow or run with 'uv run --with pillow tools/count_changes.py'.") from None


def peak_channel(image):
    red, green, blue = image.split()
    return ImageChops.lighter(ImageChops.lighter(red, green), blue)


def pixel_deltas(before, after):
    return peak_channel(ImageChops.difference(before, after))


def count_above(peak, tolerance):
    return sum(peak.histogram()[tolerance + 1:])


def changed_pixels(before, after, tolerance=0):
    return count_above(pixel_deltas(before, after), tolerance)


def source_matches(source, before, after):
    """Count nonblack source pixels, prior matches and new exact matches."""
    def mask(image):
        return peak_channel(image).point(lambda value: 255 if value else 0)

    active = mask(source)
    eligible = ImageChops.darker(active, mask(ImageChops.difference(source, before)))
    added = ImageChops.subtract(eligible, mask(ImageChops.difference(source, after)))
    total = active.histogram()[255]
    return total, total - eligible.histogram()[255], added.histogram()[255]


def crop_rgb(source, box):
    if box is not None:
        left, top, right, bottom = box
        if not (0 <= left < right <= source.width and 0 <= top < bottom <= source.height):
            raise ValueError("The rectangle must be nonempty and inside the image.")
    if source.mode == "RGB" and "transparency" not in source.info:
        return source.crop(box)
    pixels = source.crop(box).convert("RGBA")
    current = Image.new("RGB", pixels.size, "black")
    current.paste(pixels, mask=pixels.getchannel("A"))
    return current


def read_regions(path, label, boxes, size):
    try:
        with Image.open(path, formats=["PNG"]) as source:
            if getattr(source, "is_animated", False):
                raise ValueError(f"{label} is animated. Use one PNG per frame.")
            if size is not None and source.size != size:
                raise ValueError(f"{label} has different dimensions.")
            return source.size, [crop_rgb(source, box) for box in boxes]
    except (OSError, Image.DecompressionBombError) as error:
        raise ValueError(f"Cannot read {label.lower()} as a PNG.") from error


def png_files(folder):
    return sorted(p for p in folder.iterdir() if p.suffix.lower() == ".png")


def index_views(folder, label, keys, box):
    if not folder.is_dir():
        raise ValueError("--match-box needs two directories of PNGs.")
    paths = png_files(folder)
    if not paths:
        raise ValueError(f"Directory {label} has no PNGs.")
    views: dict[tuple[bytes, ...], set[bytes]] = {}
    size = None
    for index, path in enumerate(paths, start=1):
        size, regions = read_regions(path, f"{label} image {index}", [*keys, box], size)
        # Count each distinct view once, even when one recording holds it longer.
        *state, view = (sha256(region.tobytes()).digest() for region in regions)
        views.setdefault(tuple(state), set()).add(view)
    return views, len(paths), size


def compare_recordings(folders, keys, box):
    if len(folders) != 2:
        raise ValueError("--match-box needs two directories of PNGs.")
    a, na, size_a = index_views(folders[0], "A", keys, box)
    b, nb, size_b = index_views(folders[1], "B", keys, box)
    if box is None and size_a != size_b:
        raise ValueError("Different image dimensions. Use --box to compare a shared rectangle.")
    common = a.keys() & b.keys()
    same = different = equal_sets = overlap = disjoint = 0
    for key in common:
        left, right = a[key], b[key]
        if len(left) == len(right) == 1:
            if left == right:
                same += 1
            else:
                different += 1
        elif left == right:
            equal_sets += 1
        elif left.isdisjoint(right):
            disjoint += 1
        else:
            overlap += 1
    print(f"A: {na} PNGs, {len(a)} states. B: {nb} PNGs, {len(b)} states.")
    print(f"Shared states: {len(common)}. Only A: {len(a) - len(common)}. Only B: {len(b) - len(common)}.")
    print(f"One distinct view per side: {same + different}. Identical: {same}. Different: {different}.")
    print(f"Multiple views: {equal_sets + overlap + disjoint}. "
          f"Identical sets: {equal_sets}. Partial overlap: {overlap}. Disjoint: {disjoint}.")


def describe_locations(peak, tolerance, box):
    mask = peak.point(lambda value: 255 if value > tolerance else 0)
    bounds = mask.getbbox()
    if bounds is None:
        return "0 pixels"
    x, y = box[:2] if box else (0, 0)
    left, top, right, bottom = bounds
    count = mask.histogram()[255]
    unit = "pixel" if count == 1 else "pixels"
    return f"{count} {unit} (--box {x + left} {y + top} {x + right} {y + bottom})"


def compare_by_name(folders, boxes, tolerance, *, locate=False):
    """Keep repeated states and reject missing frames before comparing two ordered captures."""
    if len(folders) != 2 or not all(folder.is_dir() for folder in folders):
        raise ValueError("--pair-by-name needs two directories of PNGs.")
    if folders[0].samefile(folders[1]):
        raise ValueError("Choose two different directories.")
    a, b = ({path.name: path for path in png_files(folder)} for folder in folders)
    if not a or not b:
        raise ValueError("Both directories must contain PNGs.")
    if a.keys() != b.keys():
        raise ValueError(f"PNG filenames must match exactly. Only A: {len(a.keys() - b.keys())}. "
                         f"Only B: {len(b.keys() - a.keys())}.")

    size_a = size_b = None
    results = []
    extrema = []
    for index, name in enumerate(sorted(a), start=1):
        size_a, first = read_regions(a[name], f"A image {index}", boxes or [None], size_a)
        size_b, second = read_regions(b[name], f"B image {index}", boxes or [None], size_b)
        if not boxes and size_a != size_b:
            raise ValueError("Different image dimensions. Use --box to compare a shared rectangle.")
        counts = []
        for region, (old, new) in enumerate(zip(first, second)):
            delta = pixel_deltas(old, new)
            counts.append(count_above(delta, tolerance))
            if not locate:
                continue
            # Compare positions even when different colour channels change in each pair.
            if index == 1:
                extrema.append((delta, delta))
            else:
                low, high = extrema[region]
                extrema[region] = ImageChops.darker(low, delta), ImageChops.lighter(high, delta)
        results.append(counts)

    for index, counts in enumerate(results, start=1):
        values = str(counts[0]) if len(counts) == 1 else f"box A {counts[0]}, box B {counts[1]}"
        print(f"Pair {index}: {values} pixels")
    print(f"Changed pairs: {sum(any(row) for row in results)} of {len(results)}")
    for region, (low, high) in enumerate(extrema):
        prefix = ("Box A. ", "Box B. ")[region] if len(extrema) == 2 else ""
        box = boxes[region] if boxes else None
        print(f"{prefix}Different in every pair: {describe_locations(low, tolerance, box)}")
        print(f"{prefix}Different in at least one pair: {describe_locations(high, tolerance, box)}")


def pairs(paths, boxes, size=None):
    previous = None
    for index, path in enumerate(paths, start=1):
        size, current = read_regions(path, f"Image {index}", boxes, size)
        if previous is not None:
            yield index, previous, current
        previous = current


def frame_times(path, paths):
    """Keep the caller's image order and verify each timestamp against its filename."""
    times: list[int] = []
    try:
        with path.open(encoding="utf-8-sig", newline="") as stream:
            rows = csv.reader(stream, strict=True)
            if next(rows, []) != ["file", "time_us"]:
                raise ValueError("The CSV must start with file,time_us.")
            for index, image in enumerate(paths, start=1):
                row = next(rows, [])
                if len(row) != 2 or row[0] != image.name:
                    raise ValueError(f"Expected a matching filename and time for image {index}.")
                value = row[1]
                if not (1 <= len(value) <= 20 and value.isascii() and value.isdigit()):
                    raise ValueError(f"Expected integer microseconds for image {index}.")
                stamp = int(value)
                if times and stamp <= times[-1]:
                    raise ValueError(f"Time must increase at image {index}.")
                times.append(stamp)
            if next(rows, None) is not None:
                raise ValueError("The CSV has extra rows.")
    except (OSError, UnicodeError, csv.Error) as error:
        raise ValueError("Cannot read the frame times as UTF-8 CSV.") from error
    return times


def report_times(times, changes):
    gap = max(times[i] - times[i - 1] for i in range(1, len(times)))
    print(f"Sample span: {times[-1] - times[0]} us. Largest gap: {gap} us.")
    for label, starts in changes.items():
        if starts:
            first, last = starts[0], starts[-1]
            print(f"{label} first change: frame {first + 1} (+{times[first] - times[0]} us). "
                  f"Last: frame {last + 1} (+{times[last] - times[0]} us).")
        # A change at index i ends the previous span at i - 1, even for irregular samples.
        spans = zip(chain([0], starts), chain(starts, [len(times)]))
        begin, end = max(spans, key=lambda span: times[span[1] - 1] - times[span[0]])
        if end - begin > 1:
            print(f"{label} longest span without a counted change: frames {begin + 1} to {end}, "
                  f"{times[end - 1] - times[begin]} us.")
            if end < len(times):
                print(f"{label} next change: {times[end] - times[begin]} us from frame {begin + 1}.")
    if changes.get("A") and changes.get("B"):
        for event, pos in (("First", 0), ("Last", -1)):
            offset = times[changes["B"][pos]] - times[changes["A"][pos]]
            print(f"{event} change (B minus A): {offset:+d} us")


def frame_matches(target, current, tolerance):
    """Test the RGB differences without counting every changed pixel."""
    delta = ImageChops.difference(target, current)
    if tolerance == 0:
        return delta.getbbox() is None
    return all(high <= tolerance for _, high in delta.getextrema())


def matching_runs(paths, reference, box, tolerance):
    """Yield inclusive sample ranges that match the fixed reference, including black pixels."""
    if not paths:
        raise ValueError("Provide at least one PNG to search.")
    reference_size, (target,) = read_regions(reference, "Reference", [box], None)
    size = None if box else reference_size
    start = None
    for index, path in enumerate(paths):
        size, (current,) = read_regions(path, f"Image {index + 1}", [box], size)
        if frame_matches(target, current, tolerance):
            if start is None:
                start = index
        elif start is not None:
            yield start, index - 1
            start = None
    if start is not None:
        yield start, len(paths) - 1


def write_runs(spans, times):
    writer = csv.writer(sys.stdout, lineterminator="\n")
    columns = ["first_frame", "last_frame", "samples"]
    if times is not None:
        columns.extend(["previous_us", "first_us", "last_us", "next_us"])
    writer.writerow(columns)
    for first, last in spans:
        row = [first + 1, last + 1, last - first + 1]
        if times is not None:
            row.extend(times[i] - times[0] if 0 <= i < len(times) else None
                       for i in (first - 1, first, last, last + 1))
        writer.writerow(row)


def find_frame(paths, reference, box, tolerance, times, *, runs_csv=False):
    spans = matching_runs(paths, reference, box, tolerance)
    if runs_csv:
        # Validate even the last PNG before emitting a usable CSV header.
        return write_runs(list(spans), times)
    hits = runs = 0
    first = last = None
    for start, end in spans:
        hits += end - start + 1
        runs += 1
        if first is None:
            first, last = start, end

    def label(index):
        stamp = "" if times is None else f" (+{times[index] - times[0]} us)"
        return f"frame {index + 1}{stamp}"

    print(f"Matching frames: {hits} of {len(paths)}. Matching runs: {runs}.")
    if first is not None:
        print(f"Previous sample: {label(first - 1) if first else 'none'}.")
        print(f"First match: {label(first)}. Last match in that run: {label(last)}.")


def compare_boxes(paths, boxes, tolerance, times=None):
    changes: dict[str, list[int]] = {"A": [], "B": []}
    totals: Counter[tuple[bool, bool]] = Counter()
    for index, before, after in pairs(paths, boxes):
        a, b = (changed_pixels(old, new, tolerance) for old, new in zip(before, after))
        print(f"{index - 1} -> {index}: A {a}, B {b} pixels")
        totals[a > 0, b > 0] += 1
        for label, count in (("A", a), ("B", b)):
            if count and (times is not None or not changes[label]):
                changes[label].append(index - 1)
    print(f"Pair counts: A only {totals[True, False]}, B only {totals[False, True]}, "
          f"both {totals[True, True]}, neither {totals[False, False]}")
    if changes["A"] and changes["B"]:
        offset = changes["B"][0] - changes["A"][0]
        print(f"First change (B minus A): {offset:+d} {'frame' if abs(offset) == 1 else 'frames'}")
    else:
        print("First change (B minus A): unavailable, at least one box stayed unchanged")
    if times is not None:
        report_times(times, changes)


def compare(paths, box, tolerance=0, source_path=None, second_box=None, times=None):
    if source_path is not None and len(paths) != 2:
        raise ValueError("--source needs exactly two display images in before, after order.")
    if len(paths) < 2:
        raise ValueError("Provide at least two PNGs.")
    if second_box is not None:
        if source_path is not None:
            raise ValueError("--source accepts at most one --box.")
        return compare_boxes(paths, (box, second_box), tolerance, times)
    size = reference = None
    if source_path is not None:
        size, (reference,) = read_regions(source_path, "Source", [box], None)
    changes = 0
    starts = []
    for index, (previous,), (current,) in pairs(paths, [box], size):
        count = changed_pixels(previous, current, tolerance)
        print(f"{index - 1} -> {index}: {count} of {current.width * current.height} pixels")
        if reference is not None:
            total, prior, added = source_matches(reference, previous, current)
            print(f"Nonblack source pixels: {total}")
            print(f"Already matched before: {prior}")
            print(f"New exact matches: {added}")
        changes += int(count > 0)
        if count and times is not None:
            starts.append(index - 1)
    print(f"Changed pairs: {changes} of {len(paths) - 1}")
    if times is not None:
        report_times(times, {"Region": starts})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", nargs="+", type=Path,
                        help="PNG paths, one directory in filename order, or two directories to compare")
    parser.add_argument("--box", nargs=4, type=int, action="append", default=[],
                        metavar=("LEFT", "TOP", "RIGHT", "BOTTOM"),
                        help="Exclude right and bottom edges. Repeat once to compare boxes A and B in order.")
    parser.add_argument("--frame-times", type=Path, metavar="CSV",
                        help="Measure changes using file,time_us rows in PNG order for one recording")
    parser.add_argument("--pair-by-name", action="store_true",
                        help="Compare PNGs with identical filenames in two directories, keeping repeated states")
    parser.add_argument("--locate", action="store_true",
                        help="With --pair-by-name, locate pixels that differ in every pair or in at least one pair")
    parser.add_argument("--find-frame", type=Path, metavar="PNG",
                        help="Find the first match to a reference image and count separate runs of matching frames")
    parser.add_argument("--runs-csv", action="store_true",
                        help="With --find-frame, write one CSV row per match interval, including times when available")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--tolerance", type=int, metavar="N",
                      help="Count a pixel if any RGB channel changes by more than N (0–255, default 0)")
    mode.add_argument("--source", type=Path, metavar="PNG",
                      help="Count new exact RGB matches to a nonblack source over two display images")
    mode.add_argument("--match-box", nargs=4, type=int, action="append", default=[],
                      metavar=("LEFT", "TOP", "RIGHT", "BOTTOM"),
                      help="Match two directories by exact RGB in this region. Repeat once to require both regions.")
    args = parser.parse_args()
    # Older argparse versions treat an explicit 0 as absent when it is also the default.
    tolerance = 0 if args.tolerance is None else args.tolerance
    if not 0 <= tolerance <= 255:
        parser.error("--tolerance must be between 0 and 255.")
    if len(args.box) > 2:
        parser.error("Use --box at most twice.")
    if len(args.match_box) > 2:
        parser.error("Use --match-box at most twice.")
    if args.locate and not args.pair_by_name:
        parser.error("--locate requires --pair-by-name.")
    if args.runs_csv and not args.find_frame:
        parser.error("--runs-csv requires --find-frame.")
    if args.find_frame and (args.source or args.match_box or args.pair_by_name or len(args.box) > 1):
        parser.error("--find-frame accepts one recording, at most one --box, --tolerance and --frame-times.")
    if args.pair_by_name and (args.source or args.match_box or args.frame_times):
        parser.error("--pair-by-name cannot be combined with --source, --match-box or --frame-times.")
    if args.match_box and len(args.box) > 1:
        parser.error("--match-box accepts at most one --box to compare.")
    if args.frame_times and (args.source or args.match_box):
        parser.error("--frame-times cannot be combined with --source or --match-box.")
    paths = args.inputs
    try:
        if args.pair_by_name:
            return compare_by_name(paths, args.box, tolerance, locate=args.locate)
        first = args.box[0] if args.box else None
        if args.match_box:
            return compare_recordings(paths, args.match_box, first)
        if len(paths) == 1 and paths[0].is_dir():
            paths = png_files(paths[0])
        second = args.box[1] if len(args.box) == 2 else None
        times = frame_times(args.frame_times, paths) if args.frame_times else None
        if args.find_frame:
            return find_frame(paths, args.find_frame, first, tolerance, times, runs_csv=args.runs_csv)
        compare(paths, first, tolerance, args.source, second, times)
    except OSError:
        parser.error("Cannot read the input directory.")
    except ValueError as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
