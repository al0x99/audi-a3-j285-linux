"""Replay the opaque player texture on two CSI/A1 pairs from one closed run.

Usage: sampling.py L083 [--pair CONTROL CSI.bgrx.zlib A1.bgrx.zlib (twice)]
CONTROL is the stem of the recorded PNG and JSON. Defaults select Passion
and Classic Phone. Matrix coefficients from startup draws are a hypothesis
for the player, not a trace of its constants. Compare RGB only, once per pixel,
without tolerance. Exit 0 for an exact, discriminating fit, 1 for a mismatch,
2 for invalid evidence. All results go to stdout as JSON.
"""
import argparse
from collections import Counter
import json
from pathlib import Path
import re
from zlib import crc32, error as ZlibError

import numpy as np
from PIL import Image

if __package__:
    from . import capture, media_proof, proof, retention, transition
    from .video_audit import AGE, check
else:
    import capture, media_proof, proof, retention, transition
    from video_audit import AGE, check


DEFAULTS = (("passion", "csi-0004.bgrx.zlib", "live-002644.bgrx.zlib"),
            ("usb6paused", "csi-0007.bgrx.zlib", "live-002766.bgrx.zlib"))
WIDTH, HEIGHT, TEX_HEIGHT = 1920, 720, 722
LEFT, TOP, RIGHT, BOTTOM = media_proof.BODY
ROI = np.s_[TOP:BOTTOM, LEFT:RIGHT]
F = np.float32


def pipeline(root):
    """Find an upright projection in the recorded startup draws, independently of RGB."""
    candidates, costs = [], Counter()
    matrix = None
    with retention.reader(root / "qemu.log") as stream:
        for line, raw in enumerate(stream, 1):
            if raw.startswith(b"APL cost ") and b" ps=24371b2e " in raw:
                row = dict(t.split(b"=", 1) for t in raw.split()[2:])
                key = tuple(int(row[k]) for k in (b"tris", b"work", b"pixels"))
                if key[0]:
                    check(row[b"tex_bytes"] == b"5652480,0" and row[b"uniform_mask"] == b"0",
                          f"Unexpected active texture at line {line}")
                costs[key] += 1
            elif raw.startswith(b"APL pipeline draw "):
                matrix = None
            elif raw.startswith((b"APL pipeline vs.relative ", b"APL pipeline viewport ")):
                words = raw.split()[4:]
                check(len(words) == 16, f"Bad matrix at line {line}")
                values = np.frombuffer(bytes.fromhex(b"".join(words).decode()), ">f4").astype(F)
                if raw.startswith(b"APL pipeline vs.relative "):
                    matrix, start = values, line
                elif matrix is not None:
                    w, scale = matrix[15], values[:2]
                    if (w > 0 and tuple(scale) == (WIDTH / 2, -HEIGHT / 2)
                            and np.array_equal(values[3:5], abs(scale))
                            and np.array_equal(matrix[[0, 5]], w / scale)):
                        candidates.append((w, scale, start, line))
                    matrix = None
    check(len(candidates) == 1 and costs, "Missing or ambiguous projection or cost samples")
    (w, scale, start, end), = candidates
    return w, scale, costs, dict(matrix_line=start, viewport_line=end, w=float(w), scale=scale.tolist(),
                                 ps="24371b2e", cost_samples=sum(costs.values()),
                                 active_samples=sum(n for (tris, _, _), n in costs.items() if tris))


def clipped(triangle, w):
    """Sutherland-Hodgman on constant-W clip positions. UV follows each intersection."""
    polygon = list(triangle)
    for axis in (0, 1):
        for sign in (F(1), F(-1)):
            previous, result = polygon[-1], []
            distance = w + sign * previous[axis]
            for vertex in polygon:
                current = w + sign * vertex[axis]
                if (distance < 0) != (current < 0):
                    fraction = distance / (distance - current)
                    result.append(previous + fraction * (vertex - previous))
                if current >= 0:
                    result.append(vertex)
                previous, distance = vertex, current
            if not result:
                return
            polygon = result
    for i in range(2, len(polygon)):
        yield np.array([polygon[0], polygon[i - 1], polygon[i]])


def edge(a, b, x, y):
    return (b[0] - a[0]) * (y - a[1]) - (b[1] - a[1]) * (x - a[0])


def geometry(w, scale, half, costs, *, bounds=media_proof.BODY):
    """Raster coverage in 1/256 units, interpolation inside the requested rectangle."""
    left, top, right, bottom = bounds
    check(0 <= left < right <= WIDTH and 0 <= top < bottom <= HEIGHT, "Invalid sampling rectangle")
    region = np.s_[top:bottom, left:right]
    size = np.array([WIDTH, TEX_HEIGHT], F)
    span = size * (w / scale)
    if half:
        span = span.astype(np.float16).astype(F)
    uv = np.array([(0, 0), (0, 1), (1, 0), (1, 1)], F)
    vertices = np.column_stack((uv * span + np.array([-w, w]), uv))
    y, x = np.ogrid[:HEIGHT, :WIDTH]
    samples = np.zeros((HEIGHT, WIDTH), np.uint8)
    coords = np.empty(samples[region].shape + (2,), F)
    fragments, work = [], 0
    # Non-degenerate triangles of strip 1,0,3,0,3,2, after the odd winding swap.
    for indices in ([1, 0, 3], [3, 0, 2]):
        for triangle in clipped(vertices[indices], w):
            screen = triangle[:, :2] * (F(1) / w) * scale + abs(scale)
            grid = np.rint(screen * 256).astype(np.int64)
            a, b, c = grid
            u, v, t = triangle[:, 2:]
            area = edge(a, b, *c)
            if not area:
                continue
            if area < 0:
                b, c, v, t = c, b, t, v
            lo = np.maximum(0, grid.min(axis=0) // 256)
            hi = np.minimum([WIDTH - 1, HEIGHT - 1], grid.max(axis=0) // 256)
            work += int(np.prod(hi - lo + 1))
            inside = np.ones_like(samples, bool)
            weights = []
            for p, q in ((b, c), (c, a), (a, b)):
                e = edge(p, q, x * 256 + 128, y * 256 + 128)
                inclusive = q[1] < p[1] or (q[1] == p[1] and q[0] > p[0])
                inside &= e >= (0 if inclusive else 1)
                weights.append(e[region].astype(F) * (F(1) / w))
            samples += inside
            fragments.append(int(inside.sum()))
            wa, wb, wc = weights
            reciprocal = F(1) / (wa + wb + wc)
            # Use a wide intermediate to round once per FP32 multiply-add.
            beta, gamma = ((k * reciprocal).astype(np.float64)[..., None] for k in (wb, wc))
            interpolated = ((t - u) * gamma + ((v - u) * beta + u).astype(F)).astype(F)
            mask = inside[region]
            coords[mask] = interpolated[mask] * size - F(0.5)
    check(np.all(samples == 1), "Coverage gap or double ownership")
    offset = coords - np.stack(np.broadcast_arrays(x[:, left:right], y[top:bottom]), axis=-1)
    stats = dict(span=span.tolist(), triangles=len(fragments), work=work, fragments=fragments,
                 covered_pixels=sum(fragments), roi_pixels=int(samples[region].sum()),
                 matching_cost_samples=costs[len(fragments), work, sum(fragments)],
                 min_offset_xy=offset.min((0, 1)).tolist(), max_offset_xy=offset.max((0, 1)).tolist())
    return coords, stats


def filtered(rgb, coords):
    base = np.floor(coords).astype(np.int32)
    x, y = base[..., 0], base[..., 1]
    check(x.min() >= 0 and x.max() + 1 < WIDTH and y.min() >= 0 and y.max() + 1 < HEIGHT,
          "Sampling would require unrecorded texels")
    fx, fy = np.split(coords - base.astype(F), 2, axis=-1)
    a, b, c, d = (rgb[y + j, x + i].astype(F) for j in (0, 1) for i in (0, 1))
    mixed = int(np.any((a != b) | (a != c) | (a != d), axis=2).sum())
    top, bottom = a + fx * (b - a), c + fx * (d - c)
    color = (top + fy * (bottom - top)) * F(1 / 255)
    return color, mixed


def quantize(color, half):
    if half:
        color = color.astype(np.float16).astype(F)
    return np.rint(color * F(255)).astype(np.uint8)


def compare(image, target):
    diff = np.abs(image.astype(np.int16) - target)
    errors = int(np.any(diff, axis=2).sum())
    return dict(different_pixels=errors, matching_pixels=diff.shape[0] * diff.shape[1] - errors,
                max_channel_error=int(diff.max()))


def first_fresh(groups, owners, pub, sha):
    """Find a fresh transition for these bytes, possibly from a different capture."""
    for latch, owner in owners.items():
        if latch > pub["latch"] or owner["source_sha256"] != sha or latch - 1 not in groups:
            continue
        row, prev = groups[latch][0], groups[latch - 1][-1]
        if (row["sha256"] == pub["sha256"] != prev["sha256"]
                and 0 < row["published_us"] - owner["capture_us"] <= AGE
                and owner["previous_swap_us"] is not None and owner["wrapper_us"] > owner["previous_swap_us"]):
            return dict(latch=latch, frame=row["publication_frame"], previous_sha256=prev["sha256"],
                        video_id=owner["video_id"], seq=owner["seq"], dma=row["dma"],
                        capture_to_latch_us=row["us"] - owner["capture_us"],
                        capture_to_publication_us=row["published_us"] - owner["capture_us"])
    return None


def load_pairs(root, pairs, report, *, player=media_proof.PLAYER):
    manifest = proof.load(root / capture.MANIFEST)
    check(manifest["version"] == 1 and manifest["run"] == root.name, "Wrong capture manifest")

    def raster(filename, kind):
        match = re.fullmatch(kind + r"-([0-9]+)\.bgrx\.zlib", filename)
        check(match, f"Expected explicit {kind} archive filename")
        name = filename.removesuffix(".zlib")
        record = manifest["files"][name]
        data = capture._recover(root, name, record)
        image = np.frombuffer(data, np.uint8).reshape(HEIGHT, WIDTH, 4)[:, :, 2::-1]
        return int(match[1]), image, record["sha256"], crc32(data)

    events, source, paired, wrappers, _, _, groups, published, pubs = media_proof.recording(root, report)
    owners = media_proof.ownership(events, source, paired, wrappers, groups, report["origin_us"],
                                   player=player)
    for name, csi, a1 in pairs:
        check(re.fullmatch(r"[a-zA-Z0-9_-]+", name), "Expected a control stem")
        path = root / "controls" / (name + ".json")
        meta = proof.load(path)["meta"]
        frame = meta["frame"]
        check(meta.items() <= published[frame].items() and meta["category"] == "HYBRID"
              and meta["plane"] == "A1" and frame in pubs, f"Unverified A1 publication: {name}")
        pub = pubs[frame]
        check(pub["latch"] in owners, f"No verified {player} capture for {name}")
        owner = owners[pub["latch"]]
        index, rgb, sha, crc = raster(csi, "csi")
        saved, plane, a_sha, a_crc = raster(a1, "live")
        check((sha, crc) == (owner["source_sha256"], owner["source_crc32"])
              and any(s.get("video_id") == index and s["video_sha256"] == sha for s in source.values()),
              f"CSI does not match the recorded player: {name}")
        check(published[saved]["sha256"] == a_sha == pub["sha256"] and a_crc == pub["crc32"],
              f"Archive does not match DMA-verified A1: {name}")
        with Image.open(path.with_suffix(".png"), formats=["PNG"]) as image:
            check(image.mode == "RGB" and image.size == (WIDTH, HEIGHT) and image.tobytes() == plane.tobytes(),
                  f"Control differs from A1: {name}")
        age = pub["us"] - owner["capture_us"]
        sample = dict(control=name, csi=csi, a1=a1, publication=pub, latest_before_swap=owner,
                      first_fresh_byte_match=first_fresh(groups, owners, pub, sha),
                      capture_to_latch_us=age, within_capture_age_limit=0 <= age <= AGE)
        yield sample, rgb, plane[ROI]


def analyze(root, pairs=DEFAULTS, *, player=media_proof.PLAYER):
    if len(root.parts) == 1 and re.fullmatch(r"L\d{3,5}", root.name):
        root = transition.RUNS / root
    report = dict(run=root.name, status="invalid", passed=False, issues=[], clock="CLOCK_MONOTONIC",
                  roi_xyxy_exclusive=media_proof.BODY, capture_age_limit_us=AGE,
                  scope="RGB fit only. Startup matrix assumed. Reused bytes do not identify a unique DMA.")
    try:
        check(len(pairs) == 2 and all(len(set(col)) == 2 for col in zip(*pairs)), "Two distinct pairs required")
        retention.check_run(root)
        before = transition.snapshot(root)
        w, scale, costs, report["pipeline"] = pipeline(root)
        full, stats32 = geometry(w, scale, False, costs)
        half, stats16 = geometry(w, scale, True, costs)
        report["geometry"] = dict(fp32=stats32, fp16=stats16)
        if player != media_proof.PLAYER:
            report["player_screen"] = player
        inputs = list(load_pairs(root, pairs, report, player=player))
        check(before == transition.snapshot(root), "Recording changed during analysis")
        report["samples"] = []
        passed = (stats16["matching_cost_samples"] == report["pipeline"]["active_samples"] > 0
                  and not stats32["matching_cost_samples"])
        for (sample, rgb, target), (other, swapped, _) in zip(inputs, reversed(inputs)):
            color32, _ = filtered(rgb, full)
            color16, sample["nonuniform_neighborhoods"] = filtered(rgb, half)
            scores = dict(same_position=compare(rgb[ROI], target),
                          fp32_position_fp32_color=compare(quantize(color32, False), target),
                          fp32_position_fp16_color=compare(quantize(color32, True), target),
                          fp16_position_fp32_color=compare(quantize(color16, False), target),
                          fp16_position_fp16_color=compare(quantize(color16, True), target),
                          swapped=compare(quantize(filtered(swapped, half)[0], True), target))
            sample.update(scores=scores, swapped_csi=other["csi"])
            report["samples"].append(sample)
            passed &= sample["first_fresh_byte_match"] is not None
            passed &= all((s["different_pixels"] == 0) == (k == "fp16_position_fp16_color")
                          for k, s in scores.items())
        report.update(status="exact_fit" if passed else "inconclusive", passed=passed)
    except (OSError, EOFError, ValueError, TypeError, KeyError, IndexError, AttributeError,
            RuntimeError, ZlibError) as exc:
        report["issues"].append(f"{type(exc).__name__}: {exc}")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--pair", nargs=3, action="append", metavar=("CONTROL", "CSI", "A1"))
    parser.add_argument("--radio", action="store_true",
                        help="Require RADIO_FPK_PLAYER on both recorded pairs instead of USB Media")
    args = parser.parse_args()
    if args.radio and not args.pair:
        parser.error("--radio requires two explicit --pair arguments")
    result = analyze(args.directory, args.pair or DEFAULTS,
                     player=media_proof.RADIO_PLAYER if args.radio else media_proof.PLAYER)
    print(json.dumps(result, indent=2, allow_nan=False))
    raise SystemExit(2 if result["status"] == "invalid" else int(not result["passed"]))
