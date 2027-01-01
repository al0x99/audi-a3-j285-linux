"""Opt-in CUDA raster and L8109 host affinity settings for the integrated runner."""
import hashlib
import os
from pathlib import Path


CUDA_IMAGE = "lab/cuda/raster.cubin"
CUDA_SHA = "da7ba0fb44534d5a985abc992d032b4c4288a4cb57fe949922067f13cec51b27"
GEN9 = set(range(12, 24))
CPU_IDS = {f"CPU {i}/{mode}": {i} for mode in ("KVM", "TCG") for i in (0, 2, 4, 6)}
CPU_IDS.update({"j285-rcs": {10}, "j285-gen9": GEN9})
MAIN = {8}


def cuda_environment(env, root, movie):
    """Resolve the same offline CUDA assets for the standalone and P3853 paths."""
    image = root / CUDA_IMAGE
    if hashlib.sha256(image.read_bytes()).hexdigest() != CUDA_SHA:
        raise ValueError("Unexpected L8109 CUDA image")
    if not env.get("A3_DATA"):
        raise ValueError("Missing mounted p31web data directory")
    web = Path(env["A3_DATA"]) / "p31web"
    if not (web / "fonts.conf").is_file() or not (web / "libs").is_dir():
        raise ValueError("Incomplete p31web")
    lib_path = f"{web}/libs:/usr/lib/wsl/lib" if Path("/usr/lib/wsl/lib").is_dir() else f"{web}/libs"
    env.update(PLAYWRIGHT_BROWSERS_PATH=str(web), FONTCONFIG_FILE=str(web / "fonts.conf"),
               LD_LIBRARY_PATH=lib_path, OPENBLAS_NUM_THREADS="1")
    if movie:
        ffmpeg = Path(env["A3_DATA"]) / "ffmpeg"
        if not (ffmpeg / "lib").is_dir() or not all(os.access(ffmpeg / name, os.X_OK)
                                                    for name in ("ffmpeg", "ffprobe")):
            raise ValueError("Incomplete local ffmpeg data")
        env.update(PATH=f"{ffmpeg}:{env['PATH']}", LD_LIBRARY_PATH=f"{ffmpeg}/lib:{env['LD_LIBRARY_PATH']}")
    return image


def add_arguments(parser):
    parser.add_argument("--raster", choices=("cpu", "cuda"), default="cpu", help="Gen9 raster backend")
    parser.add_argument("--raster-image", type=Path, help="Local CUDA kernel image from lab/cuda/build")
    parser.add_argument("--raster-check", type=int, choices=(0, 1), default=0,
                        help="Verify CUDA batches against the private CPU replay")
    parser.add_argument("--pin-host-threads", action="store_true",
                        help="Apply the L8109 CPU layout after the board reaches its load stage")


def validate(parser, args):
    if args.raster == "cuda":
        from bench import LINUX
        image = (args.raster_image or LINUX / "cuda/raster.cubin").resolve()
        if not args.rcs_thread:
            parser.error("--raster cuda requires --rcs-thread")
        if not image.is_file() or not image.stat().st_size or "," in str(image):
            parser.error("Provide a nonempty local --raster-image with no comma in its path")
    elif args.raster_check or args.raster_image:
        parser.error("--raster-image and --raster-check 1 require --raster cuda")
    if args.pin_host_threads and not MAIN.union(*CPU_IDS.values()) <= os.sched_getaffinity(0):
        parser.error("The L8109 affinity layout needs CPUs 0,2,4,6,8,10 and 12..23")


def configure_raster(options, command, k28):
    if options.raster == "cuda":
        from bench import LINUX
        image = (options.raster_image or LINUX / "cuda/raster.cubin").resolve()
        k28.device_options(command, "apollo-500", f"x-raster=cuda,x-raster-image={image}")
        if options.raster_check:
            k28.device_options(command, "apollo-500", "x-raster-check=1")


def configure_affinity(args, board):
    if not args.pin_host_threads:
        return
    from bench import save
    load_stage = board.load_stage

    def pinned_stage(root, proc):
        loaded = load_stage(root, proc)
        assigned = {}
        for task in (Path("/proc") / str(proc.pid) / "task").iterdir():
            tid = int(task.name)
            try:
                name = (task / "comm").read_text().strip()
                ids = MAIN if tid == proc.pid else CPU_IDS.get(name)
                if ids:
                    os.sched_setaffinity(tid, ids)
                    assigned[tid] = (name, sorted(os.sched_getaffinity(tid)))
            except ProcessLookupError:
                continue
        save(root.parent / "affinity.json", assigned)
        return loaded

    board.load_stage = pinned_stage


if __name__ == "__main__":
    # Inspect the real device option builder without creating a board or pinning any thread.
    import argparse
    import json
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from bench import LINUX, sha256
    import mmi_j285_lab as k28

    parser = argparse.ArgumentParser(description="Check raster arguments offline", allow_abbrev=False)
    parser.add_argument("--rcs-thread", action="store_true")
    add_arguments(parser)
    args = parser.parse_args()
    validate(parser, args)
    command = ["-device", "apollo-500,id=probe"]
    configure_raster(args, command, k28)
    image = args.raster_image or LINUX / "cuda/raster.cubin"
    print(json.dumps(dict(device=command[1], raster=args.raster,
                          sha256=sha256(image) if args.raster == "cuda" else None,
                          pin_requested=args.pin_host_threads, started=False)))
