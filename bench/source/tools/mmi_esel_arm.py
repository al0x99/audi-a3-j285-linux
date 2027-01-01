"""Run the P3853 ESEL runtime in a separate, offline ARM64 graphics guest."""

import argparse
import concurrent.futures
from contextlib import contextmanager
import hashlib
import io
import os
from pathlib import Path
import re
import socket
import struct
import subprocess
import tarfile
import tempfile
import threading
import time
import zlib

from mmi_ramdisk import LOCAL, record
from mmi_rstp import guest

TOOLS = Path(__file__).resolve().parent
LAB = LOCAL / "j285" / "esel"
IMAGE = LAB / "renderer.cpio"
ROOT = LOCAL / "ivi.cpio"
MANIFEST = TOOLS / "mmi_esel_mesa.sha256"
LIBRARY = "4dec60a029929ac607c31ad0b1fad10e99ebc50348e4c4ec07c96279a06ebc28"
BUSYBOX = "0a41864f87a0737804f0f4a68a1cfa1ed22374f4f75a1be3eb376e2659ce1316"
KERNEL = "75b6003ed539bc2cd916f2a4a16585e40017c36ac47902bc8cc7e2b1a35f6dea"
WIDTH, HEIGHT = 1920, 720
# The gear number and GIA selector share a little-endian word. A zero selector
# retains the original bench's automatic P/D behaviour.
SAMPLE = struct.Struct("<2HBB15H")
HEADER = struct.Struct("<III")
MAX_FRAME = HEIGHT * (4 * WIDTH + 1) + 8192
IDLE = SAMPLE.pack(0, 820, 0, 0, 0, 0, 300, 1000, 3, 0, 82, 3600, 700, *([0] * 6))

# Only the public graphics stack and its shared library dependencies. No
# network device, credentials, service startup scripts or disk in the guest.
IVI_LIBS = """
libdisplayinit libFor libair libiplutil libosal libiplcommon libarcore
libdisplayableannotations libubm liblayerconfig libdns_sd libbufferqueue
libubm_SVGL libvbb libbufmgr libAndroidComp libOpenglSystemCommon libdirectEGL_enc
libubm_enc libGLESv2_enc libGLESv1_enc libOpenglCodecCommon libtracing
""".split()
INIT = b"""#!/bin/sh
set -e
b=/bin/busybox
$b mount -t devtmpfs devtmpfs /dev
$b mount -t proc proc /proc
$b mount -t sysfs sysfs /sys
$b mkdir -p /dev/shm /dev/pts
$b mount -t tmpfs tmpfs /dev/shm
$b chown 1000:1000 /dev/vport0p1
export HOME=/tmp LANG=C TERM=vt100 IPL_CONFIG_DIR=/etc/eso
export LIBGL_ALWAYS_SOFTWARE=true GALLIUM_DRIVER=llvmpipe LP_NUM_THREADS=2
export EGL_PLATFORM=surfaceless LIBGL_DRIVERS_PATH=/mesa __EGL_VENDOR_LIBRARY_FILENAMES=/mesa/mesa.json
export MESA_SHADER_CACHE_DISABLE=true
rc=0
$b start-stop-daemon -S -c 1000:1000 -x /mesa/ld-linux-aarch64.so.1 -- --library-path /mesa:/usr/lib:/gpl/lib /display "$mmi_scene" "$mmi_point" || rc=$?
echo "ESEL status $rc"
$b poweroff -f
"""


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def package(row):
    expected, path = row.split()
    if not re.fullmatch(r"pool/main/[-+a-zA-Z0-9._~/]+_arm64\.deb", path) or ".." in path:
        raise ValueError(f"Unexpected Mesa package path {path}")
    target = LAB / "packages" / Path(path).name
    if target.is_file() and digest(target) == expected:
        return target
    with tempfile.NamedTemporaryFile(dir=target.parent) as part:
        subprocess.run(["curl", "-fsSL", "--proto", "=https", "--retry", "2", "--max-time", "180",
                        "-o", part.name, "https://deb.debian.org/debian/" + path], check=True)
        if digest(Path(part.name)) != expected:
            raise ValueError(f"Checksum mismatch for {target.name}")
        target.unlink(missing_ok=True)
        os.link(part.name, target)
    return target


def mesa(out, packages, *, directory="mesa", driver="swrast_dri.so"):
    # Extract only libraries into newc. Never install packages, unpack archive
    # paths on the host or execute maintainer scripts. Mesa uses hard links.
    for deb in packages:
        data = subprocess.check_output(["bsdtar", "-xOf", deb, "data.tar.*"])
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as archive:
            for entry in archive:
                if entry.name.endswith("/50_mesa.json"):
                    record(out, directory + "/mesa.json", 0o100644, archive.extractfile(entry).read())
                if not re.fullmatch(r"\./(?:usr/)?lib/aarch64-linux-gnu/(dri/)?[^/]+\.so(?:\.\d+)*", entry.name):
                    continue
                name = Path(entry.name).name
                if "/dri/" in entry.name and name != driver:
                    continue
                if entry.issym():
                    record(out, directory + "/" + name, 0o120777, Path(entry.linkname).name.encode())
                elif entry.isreg() or entry.islnk():
                    record(out, directory + "/" + name, 0o100755, archive.extractfile(entry).read())
    for name in ("libEGL.so.1", "libGLESv2.so.2"):
        record(out, directory + "/" + name[:-2], 0o120777, name.encode())


def original(archive, path, expected=None):
    data = subprocess.check_output(["bsdtar", "-xOf", archive, path])
    if expected and hashlib.sha256(data).hexdigest() != expected:
        raise ValueError(f"Unsupported version of {path}")
    return data


def program(work, esel):
    # Link by library name for the two EGL entry points. Inside the VM they
    # resolve to the software renderer from the Debian packages.
    (work / "libesel.so").write_bytes(esel)
    libs = ["usr/lib/libEGL.so", "usr/lib/libGLESv2.so", "gpl/lib/libc-2.26.so", "lib/libz.so.1.2.11"]
    for path in libs:
        (work / Path(path).name).write_bytes(original(ROOT, path))
    subprocess.run(["clang", "-target", "aarch64-linux-gnu", "-O2", "-Wall", "-Wextra", "-Werror",
                    "-ffreestanding", "-fno-stack-protector", "-fPIC", "-c", TOOLS / "mmi_esel_arm.c",
                    "-o", "display.o"], cwd=work, check=True)
    subprocess.run(["ld.lld", "-e", "_start", "-o", "display", "-dynamic-linker", "/mesa/ld-linux-aarch64.so.1",
                    "--allow-shlib-undefined", "-E", "display.o", "-L.", "-lesel", "libc-2.26.so",
                    "-lEGL", "-lGLESv2", "libz.so.1.2.11"], cwd=work, check=True)
    return (work / "display").read_bytes()


def assemble(work, image, *, previews=False):
    from mmi_j285 import preview_scenes
    from mmi_web import SCENES, cluster_scene

    esel = original(ROOT, "usr/lib/libesel.so", LIBRARY)
    busybox = original(LOCAL / "backend/full.cpio", "./bin/busybox", BUSYBOX)
    adapter = program(work, esel)
    (LAB / "packages").mkdir(exist_ok=True)
    entries = MANIFEST.read_text().splitlines()
    print(f"Verifying {len(entries)} Debian ARM64 runtime packages", flush=True)
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        packages = list(pool.map(package, entries))
    with image.open("wb") as out:
        for folder in ("bin", "lib", "mesa", "tmp", "sys", "proc", "dev", "run", "usr", "usr/lib",
                       "gpl", "gpl/lib", "etc", "etc/eso", "var", "var/log"):
            record(out, folder, 0o41777 if folder == "tmp" else 0o40755)
        record(out, "bin/busybox", 0o100755, busybox)
        record(out, "bin/sh", 0o120777, b"busybox")
        record(out, "etc/passwd", 0o100644, b"root:x:0:0::/:/bin/sh\nrenderer:x:1000:1000::/tmp:/bin/sh\n")
        record(out, "etc/group", 0o100644, b"root:x:0:\nrenderer:x:1000:\n")
        record(out, "usr/lib/libesel.so", 0o100755, esel)
        record(out, "init", 0o100755, INIT)
        record(out, "display", 0o100755, adapter)
        mesa(out, packages)
        graphs = (preview_scenes(work) if previews else
                  ((name, cluster_scene(path)) for path, (name, _) in SCENES.items()))
        for name, content in graphs:
            record(out, name + ".esel", 0o100444, content)
        record(out, "TRAILER!!!", 0)
        out.flush()
        includes = ["usr/lib/" + lib + ".so" for lib in IVI_LIBS]
        includes.extend(("usr/lib/libdns_sd.so.1", "gpl/lib/libexif.so", "gpl/lib/libiptcdata.so",
                         "etc/eso/tracing.json", "etc/eso/layerconfig.json"))
        subprocess.run(["bsdtar", "-cf", "-", "--format=newc", *("--include=" + p for p in includes),
                        "@" + str(ROOT)], stdout=out, check=True)


def valid(body):
    if len(body) != SAMPLE.size:
        return False
    speed, rpm, gear, mode, compact, diesel, scale, sweep, section, page, oil, angle, progress, *doors = SAMPLE.unpack(body)
    return (compact <= 1 and diesel <= 1 and scale in (280, 300) and speed <= scale
            and rpm <= (6000 if diesel else 8000) and gear <= 7 and sweep <= 1000
            and (mode == 0 or (11 <= mode <= 16 and (mode >= 14) == bool(gear)))
            and section <= 3 and page <= 3 and oil <= 180 and angle <= 3600 and progress <= 1000
            and all(value <= 1000 for value in doors))


def png_chunk(tag, body):
    return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body))


def png(pixels):
    header = struct.pack(">IIBBBBB", WIDTH, HEIGHT, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", header) + png_chunk(b"IDAT", pixels) + png_chunk(b"IEND", b"")


def rgba_rows(body):
    """Our renderer sends one compressed IDAT with unfiltered RGBA rows."""
    stride = WIDTH * 4 + 1
    stream = zlib.decompressobj()
    pixels = stream.decompress(body, stride * HEIGHT + 1)
    if len(pixels) != stride * HEIGHT or not stream.eof or stream.unused_data or any(pixels[::stride]):
        raise ValueError("Invalid ESEL RGBA scanlines")
    return (memoryview(pixels)[i + 1:i + stride] for i in range(0, len(pixels), stride))


def check_pixels(data):
    """Count nonblack pixels with nonzero alpha and compare decoded frames."""
    digest = hashlib.sha256()
    lit = 0
    for row in rgba_rows(data[41:-16]):
        digest.update(row)
        lit += sum(1 for r, g, b, a in struct.iter_unpack("4B", row) if a and (r or g or b))
    if not lit:
        raise ValueError("No visible nonblack pixels in ESEL render")
    return digest.digest(), lit


# Speed and RPM sweep positions (0, half, full), then compact view.
POINTS = {"zero": "000", "rpm": "010", "speed": "100", "half": "110", "full": "220",
          "compact-rpm": "011", "compact": "111"}


def scene_preview(work, image, name, point):
    """Use a fresh guest per graph, with only the display output connected."""
    frame = work / "pixels"
    frame.unlink(missing_ok=True)
    options = f"mmi_scene=/{name}.esel"
    if point:
        options += f" mmi_point={POINTS[point]}"
    cmd = guest("P3853-ESEL-Preview", 1376, image, options, "-nic", "none",
                "-chardev", "file,id=graphics,path=pixels", "-device", "virtio-serial-device",
                "-device", "virtserialport,chardev=graphics,name=display")
    task = subprocess.run(cmd, cwd=work, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, timeout=20, check=True)
    if (b"ESEL status 0" not in task.stdout or not frame.is_file() or
            not HEADER.size < frame.stat().st_size <= HEADER.size + MAX_FRAME):
        raise ValueError(f"No ESEL output for {name}\n{task.stdout[-450:].decode(errors='replace')}")
    data = frame.read_bytes()
    size, nodes, borrowed = HEADER.unpack_from(data)
    if size != len(data) - HEADER.size or not nodes or borrowed != (name == "AU651_Tubes"):
        raise ValueError(f"Unexpected preview header for {name}")
    body = data[HEADER.size:]
    alpha = sum(WIDTH - bytes(row[3::4]).count(0) for row in rgba_rows(body))
    if not alpha:
        raise ValueError(f"Transparent preview for {name}")
    camera = "A3_Sportback_CarOutline" if borrowed else name
    return png(body), nodes, alpha, camera, task.stdout.count(b"Falling back to source shaders")


def write_gallery(destination, stems):
    template = (TOOLS / "mmi_esel_gallery.html").read_text()
    # Stems come exclusively from the pinned scene names and test points.
    images = "\n".join(f'<img id="{stem}" src="{stem}.png" alt="">' for stem in stems)
    (destination / "index.html").write_text(template.replace("<!--FRAMES-->", images))


def export_scenes(destination, inputs):
    from mmi_j285 import PREVIEW_SCENES

    if digest(LOCAL / "linux-jammy") != KERNEL:
        raise ValueError("Unsupported ARM64 kernel")
    LAB.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=LAB) as folder:
        work = Path(folder)
        image = work / "preview.cpio"
        assemble(work, image, previews=True)
        manifest = ["scene\tinput\tnodes\tpixels_with_alpha\tcamera\tsource_shader_fallbacks\tpng_sha256"]
        frames = {}
        for name in PREVIEW_SCENES:
            points = ["", *POINTS] if inputs and "Tubes" in name else [""]
            for point in points:
                data, nodes, alpha, camera, fallbacks = scene_preview(work, image, name, point)
                stem = f"{name}-{point}" if point else name
                frames[stem] = data
                manifest.append(f"{name}\t{point or 'default'}\t{nodes}\t{alpha}\t{camera}\t{fallbacks}\t"
                                f"{hashlib.sha256(data).hexdigest()}")
                print(f"{stem:33}  {nodes:3} nodes  {alpha:7} pixels with alpha  camera {camera}", flush=True)
    destination.mkdir(parents=True)
    for name, data in frames.items():
        (destination / f"{name}.png").write_bytes(data)
    (destination / "scenes.tsv").write_text("\n".join(manifest) + "\n")
    write_gallery(destination, frames)
    print(destination / "index.html")


class Renderer:
    """One serialized request/response channel for this display session."""

    def __init__(self, work, image=IMAGE):
        self.work = work
        self.image = image
        self.process = self.link = self.stream = None
        self.lock = threading.RLock()
        self.frames = 0
        self.nodes = (0, 0)
        self.generation = 0
        self.online = False

    @property
    def ready(self):
        process = self.process
        return bool(self.online and process and process.poll() is None)

    def start(self):
        with self.lock:
            if self.ready:
                return
            self._stop()
            self._start()

    def _start(self):
        if digest(LOCAL / "linux-jammy") != KERNEL:
            raise ValueError("Unsupported ARM64 kernel")
        path = self.work / "graphics.sock"
        cmd = guest("P3853-ESEL", 1376, self.image, "", "-nic", "none",
                    "-chardev", "socket,id=graphics,path=graphics.sock", "-device", "virtio-serial-device",
                    "-device", "virtserialport,chardev=graphics,name=display")
        try:
            with socket.socket(socket.AF_UNIX) as server, (self.work / "esel.log").open("wb") as out:
                server.bind(str(path))
                server.listen(1)
                server.settimeout(5)
                self.process = subprocess.Popen(cmd, cwd=self.work, stdin=subprocess.DEVNULL,
                                                stdout=out, stderr=subprocess.STDOUT)
                self.link, _ = server.accept()
            self.link.settimeout(12)
            self.stream = self.link.makefile("rb")
            self.frame(IDLE)
            self.link.settimeout(3)
            self.generation += 1
            self.online = True
        except BaseException:
            self._stop()
            raise
        finally:
            path.unlink(missing_ok=True)

    @contextmanager
    def managed(self):
        """Bound recovery to this guest. Leave the two UART peers and USB running."""
        if not self.image.is_file():
            yield
            return
        shutdown = threading.Event()

        def launch():
            try:
                self.start()
                print(f"P3853 ESEL ARM64      renderer ready (boot {self.generation})", flush=True)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                print(f"ESEL unavailable, using WebGL: {error}", flush=True)

        def recover():
            for delay in (1, 3, 10):
                while self.ready:
                    if shutdown.wait(0.5):
                        return
                if shutdown.wait(delay):
                    return
                launch()

        worker = threading.Thread(target=recover, name="esel-recovery")
        try:
            launch()
            worker.start()
            yield
        finally:
            shutdown.set()
            if worker.is_alive():
                worker.join()
            self.close()

    def frame(self, body):
        if not valid(body):
            raise ValueError("Invalid instrument sample")
        if not self.lock.acquire(timeout=0.5):
            raise BlockingIOError("Renderer busy")
        try:
            if not self.stream:
                raise ConnectionError("ESEL guest unavailable")
            self.link.sendall(body)
            header = self.stream.read(HEADER.size)
            if len(header) != HEADER.size:
                raise ConnectionError("ESEL guest disconnected")
            size, tubes, digits = HEADER.unpack(header)
            if not 0 < size <= MAX_FRAME or not tubes or not digits:
                raise ConnectionError("No complete ESEL frame")
            data = self.stream.read(size)
            if len(data) != size:
                raise ConnectionError("Incomplete ESEL frame")
            self.frames += 1
            self.nodes = (tubes, digits)
            return png(data)
        except OSError:
            self._stop()
            raise
        finally:
            self.lock.release()

    def _stop(self):
        self.online = False
        if self.link:
            try:
                self.link.sendall(b"\xff" * SAMPLE.size)
            except OSError:
                pass
            if self.stream:
                self.stream.close()
            self.link.close()
            self.link = self.stream = None
        if self.process and self.process.poll() is None:
            try:
                self.process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.process.terminate()
                try:
                    self.process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()
        self.process = None

    def close(self):
        with self.lock:
            self._stop()


def check(image):
    with tempfile.TemporaryDirectory(prefix="mmi-esel-", dir="/tmp") as name:
        work = Path(name)
        renderer = Renderer(work, image)
        try:
            renderer.start()
            idle, lit = check_pixels(renderer.frame(IDLE))
            print(f"P3853 ESEL ARM64  idle  {lit} nonblack pixels with alpha")
            frames = [
                (80, 3200, 5, 0, 0, 0, 300, 1000, 3, 0, 89, 900),
                (100, 4050, 6, 15, 0, 1, 280, 1000, 0, 1, 93, 3600),
                (125, 2500, 7, 16, 1, 0, 300, 1000, 0, 2, 98, 3600),
                (40, 2600, 3, 14, 0, 0, 300, 1000, 0, 3, 90, 3600),
                (0, 820, 0, 11, 0, 0, 300, 600, 0, 1, 83, 3600),
                (0, 820, 0, 12, 0, 0, 300, 1000, 3, 0, 82, 3600),
                (0, 820, 0, 13, 0, 0, 300, 1000, 3, 0, 82, 3600),
            ]
            seen = {idle}
            for values in frames:
                begin = time.monotonic()
                data = renderer.frame(SAMPLE.pack(*values, 700, *([1000] * 6)))
                dt = round((time.monotonic() - begin) * 1000, 1)
                fingerprint, lit = check_pixels(data)
                seen.add(fingerprint)
                print(f"ESEL 1920x720  {values[0]:3d} km/h  {values[1]:4d} rpm  "
                      f"nodes {renderer.nodes[0]}+{renderer.nodes[1]}  {lit} nonblack with alpha  {dt} ms")
            if len(seen) != len(frames) + 1 or check_pixels(renderer.frame(IDLE))[0] != idle:
                raise ValueError("Unexpected change or stale image after switching display modes")
            print(f"ESEL ARM64  {len(seen)} distinct RGBA frames, idle restored")
        except Exception:
            log = work / "esel.log"
            if log.is_file():
                print(log.read_text(errors="replace")[-1200:])
            raise
        finally:
            renderer.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build", action="store_true", help="Build and validate the isolated display guest")
    parser.add_argument("--check", action="store_true", help="Run the installed guest with test inputs")
    parser.add_argument("--scenes", type=Path, metavar="DIR",
                        help="Export full SW0088 scene previews with the offline P3853 runtime")
    parser.add_argument("--inputs", action="store_true",
                        help="Also test speed, RPM and compact view on the five instrument scenes")
    args = parser.parse_args()
    os.umask(0o077)
    if args.inputs and args.scenes is None:
        parser.error("--inputs requires --scenes")
    if args.scenes is not None:
        if args.build or args.check or args.scenes.exists():
            parser.error("--scenes requires a new output directory and runs on its own")
        export_scenes(args.scenes, args.inputs)
    elif args.build:
        LAB.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=LAB) as name:
            work = Path(name)
            image = work / "renderer.cpio"
            assemble(work, image)
            check(image)
            os.replace(image, IMAGE)
            print("ARM64 graphics ready for the next J285 session")
    elif IMAGE.is_file():
        check(IMAGE)
    else:
        parser.error("Build with ./tools/mmi-backend esel --build first")


if __name__ == "__main__":
    main()
