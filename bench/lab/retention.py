#!/usr/bin/env python3
"""Pack, verify or restore a closed Linux bench run without changing the source.

Run IDs must agree in experiment.json and run.json. A closed lifecycle.trace
and totals.json are required even when the experiment itself failed.
The first tar member is MANIFEST.jsonl. Each path has a size and SHA-256
(null for directories). With --preserve-modes, v2 also seals ordinary file
and directory permissions inside a private 0700 root. Verification detects
both versions. Keep the printed tree digest separately for comparison.
"""
import argparse
from contextlib import contextmanager, nullcontext
import ctypes
from dataclasses import dataclass
import hashlib
import json
import lzma
import os
from pathlib import Path
import re
import signal
import stat
import struct
import subprocess
import tarfile
import tempfile


CHUNK = 1 << 20
BLOCK = tarfile.BLOCKSIZE
MANIFEST = "MANIFEST.jsonl"
METADATA = {"experiment.json": "args", "run.json": "options"}
REQUIRED = {*METADATA, "lifecycle.trace", "totals.json"}
EXCLUDED = re.compile(
    r"firmware|ramdisk|initrd|initramfs|rootfs|^vm-|^linux-jammy|^vmlinuz|"
    r"\.(?:cpio|img|bin|elf|rom|fw|iso|qcow2?|squashfs|7z|vmdk|ext4|s19|srec)(?:\.|$)", re.I)


def check_path(name):
    parts = name.split("/")
    if (any(p in ("", ".", "..") or EXCLUDED.search(p) or len(p.encode()) > 255 for p in parts)
            or re.search(r"[\\:\x00-\x1f\x7f]", name) or len(name.encode()) >= 4096):
        raise ValueError(f"Unsafe or non-evidence path: {name!r}")


@contextmanager
def directory(path):
    """Open every component without following links, including the run root."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for part in path.absolute().parts[1:]:
            if part == "..":
                raise ValueError(f"Parent traversal: {path}")
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def stamp(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


def check_regular(info, path):
    # lab/cell base hard-links closed runs, so a second name is expected.
    # stamp() still rejects any change of inode, size, time or link count.
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Expected a regular file: {path}")


@contextmanager
def reader(path, expected=None):
    with directory(path.parent) as parent:
        before = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        check_regular(before, path)
        if expected is not None and stamp(before) != stamp(expected):
            raise ValueError(f"File changed: {path}")
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as source:
            if stamp(os.fstat(fd)) != stamp(before):
                raise ValueError(f"File replaced: {path}")
            yield source
            if stamp(os.fstat(fd)) != stamp(before) or stamp(path.lstat()) != stamp(before):
                raise ValueError(f"File changed: {path}")


@contextmanager
def private_file(path):
    with directory(path.parent) as parent:
        fd = os.open(path.name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=parent)
        with os.fdopen(fd, "wb") as file:
            yield file
            file.flush()
            os.fsync(fd)


def _check_navigation_trace(root, path, info):
    """Validate the bounded BAP record stream used by the read-only GNAV movie exporter."""
    tx = path.name == "bap-tx.bin"
    header = struct.Struct("<IBBH" if tx else "<BBH")
    if not 0 < info.st_size <= 16 * CHUNK:
        raise ValueError(f"Invalid BAP trace size: {path}")
    with reader(root / path, info) as stream:
        while raw := stream.read(header.size):
            if len(raw) != header.size:
                raise ValueError(f"Truncated BAP header: {path}")
            lun, cid, size = header.unpack(raw)[-3:]
            if tx:
                valid = lun == 6 and 0 < size <= 128
            else:
                valid = (lun == 6 and 0 < size <= 8) or (lun == 20 and cid == 0 and 0 < size <= 112)
            if not valid or len(stream.read(size)) != size:
                raise ValueError(f"Invalid BAP record: {path}")


def _check_navigation_log(root, path, info):
    """Require complete, time-ordered records for the two companion logs."""
    if not info.st_size:
        raise ValueError(f"Empty navigation log: {path}")
    field = "event" if path.name == "bap.jsonl" else "origin"
    previous = 0
    with reader(root / path, info) as stream:
        while raw := stream.readline(CHUNK):
            if not raw.endswith(b"\n"):
                raise ValueError(f"Incomplete navigation record: {path}")
            row = json.loads(raw)
            if (not isinstance(row, dict) or type(row.get("host_us")) is not int
                    or not 0 < row["host_us"] or row["host_us"] < previous
                    or not isinstance(row.get(field), str) or not row[field]):
                raise ValueError(f"Invalid navigation record: {path}")
            previous = row["host_us"]


def snapshot(root, *, bus_timing=False, navigation=False):
    entries = {}

    def visit(folder, parent):
        for name in os.listdir(parent):
            path = folder / name
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if bus_timing and path == Path("a1-timing.bin"):
                # Only the read-only, standalone bus movie uses this QEMU telemetry.
                # Pack, restore and ordinary run snapshots still reject all .bin files.
                header = struct.Struct("<8sIIIIQ")
                if info.st_size != header.size + 32 * (1 << 19):
                    raise ValueError("Invalid A1 timing buffer size")
                with reader(root / path, info) as stream:
                    magic, stride, capacity, count, lost, _ = header.unpack(stream.read(header.size))
                if (magic, stride, capacity) != (b"A1TIME01", 32, 1 << 19) or not 0 < count <= capacity or lost:
                    raise ValueError("Invalid or incomplete A1 timing trace")
            elif navigation and path in (Path("bap-tx.bin"), Path("bap-rx.bin")):
                _check_navigation_trace(root, path, info)
            elif navigation and path in (Path("bap.jsonl"), Path("navigation.jsonl")):
                _check_navigation_log(root, path, info)
            else:
                check_path(str(path))
            entries[path] = info
            if stat.S_ISDIR(info.st_mode):
                with directory(root / path) as child:
                    visit(path, child)
            else:
                check_regular(info, path)

    with directory(root) as fd:
        entries[Path(".")] = os.fstat(fd)
        visit(Path("."), fd)
    if navigation and not {Path("bap-tx.bin"), Path("bap-rx.bin"), Path("navigation.jsonl"),
                           Path("bap.jsonl")} <= entries.keys():
        raise ValueError("Incomplete navigation traces")
    return entries


def encode(record):
    return (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode()


@dataclass(frozen=True)
class Entry:
    path: str
    size: int
    sha256: str | None


@dataclass(frozen=True)
class ModeEntry(Entry):
    mode: int


class Manifest:
    def __init__(self):
        self.version = 1
        self.entries = {}
        self.tree = hashlib.sha256()
        self.files = hashlib.sha256()
        self.count = self.size = 0

    def add(self, entry):
        name, size, digest = entry.path, entry.size, entry.sha256
        if not isinstance(name, str) or type(size) is not int or size < 0:
            raise ValueError("Invalid manifest entry")
        version = 2 if isinstance(entry, ModeEntry) else 1
        if self.entries and version != self.version:
            raise ValueError("Mixed manifest versions")
        if version == 2 and (type(entry.mode) is not int or not 0 <= entry.mode <= 0o777):
            raise ValueError(f"Invalid ordinary permissions: {name}")
        self.version = version
        check_path(name)
        path = Path(name)
        if self.entries and path <= next(reversed(self.entries)):
            raise ValueError(f"Duplicate or unordered path: {name}")
        if path.parent != Path(".") and (path.parent not in self.entries
                                         or self.entries[path.parent].sha256 is not None):
            raise ValueError(f"Missing directory: {path.parent}")
        if digest is None:
            if size:
                raise ValueError(f"Non-empty directory record: {name}")
        else:
            if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
                raise ValueError(f"Invalid digest: {name}")
            self.count += 1
            self.size += size
            # Same ordered SHA-256 list as docs/evidence/J1-retention.md.
            self.files.update(f"{digest}  {name}\n".encode())
        self.entries[path] = entry
        self.tree.update(encode(vars(entry)))

    def summary(self):
        for name in REQUIRED:
            entry = self.entries.get(Path(name))
            if entry is None or not entry.size:
                raise ValueError(f"Missing run evidence: {name}")
        return dict(version=self.version, files=self.count, directories=len(self.entries) - self.count,
                    bytes=self.size, files_sha256=self.files.hexdigest(), tree_sha256=self.tree.hexdigest())

    def lines(self):
        for entry in self.entries.values():
            yield encode(vars(entry))
        yield encode(self.summary())


def check_closed(proof):
    try:
        experiment, run = (json.loads(proof[key])[field]["name"] for key, field in METADATA.items())
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("Invalid run metadata") from error
    if experiment != run or not isinstance(run, str) or not re.fullmatch(r"L[0-9]{3,5}", run):
        raise ValueError("Inconsistent run identifiers")
    start = re.match(rb"origin ([0-9]+) [0-9]+\n", proof["origin"])
    end = re.search(rb"\nend ([0-9]+)\n\Z", proof["end"])
    if not start or not end or int(end[1]) <= int(start[1]):
        raise ValueError("Missing or incomplete lifecycle trace")


def check_run(root):
    if any(EXCLUDED.search(part) for part in root.parts):
        raise ValueError(f"Not a run directory: {root}")
    proof = {}
    for name in METADATA:
        with reader(root / name) as source:
            proof[name] = source.read(CHUNK + 1)
            if len(proof[name]) > CHUNK:
                raise ValueError(f"Oversized metadata: {name}")
    with reader(root / "lifecycle.trace") as source:
        proof["origin"] = source.read(128)
        source.seek(max(0, os.fstat(source.fileno()).st_size - 128))
        proof["end"] = source.read(128)
    check_closed(proof)


def transfer(source, size, target=None, *, name=None, proof=None):
    if name in METADATA and size > CHUNK:
        raise ValueError(f"Oversized metadata: {name}")
    digest = hashlib.sha256()
    while size:
        data = source.read(min(size, CHUNK))
        if not data:
            raise ValueError("Truncated file")
        if name in METADATA:
            proof[name] = data
        elif name == "lifecycle.trace":
            proof.setdefault("origin", data[:128])
            proof["end"] = (proof.get("end", b"") + data[-128:])[-128:]
        digest.update(data)
        if target is not None:
            target.write(data)
        size -= len(data)
    return digest.hexdigest()


@contextmanager
def recorded(root, *, preserve_modes=False):
    check_run(root)
    before = snapshot(root)
    if preserve_modes and stat.S_IMODE(before[Path(".")].st_mode) != 0o700:
        raise ValueError(f"Expected a private 0700 run root: {root}")
    manifest = Manifest()
    for path in sorted(before):
        if path == Path("."):
            continue
        info = before[path]
        size, digest = 0, None
        if not stat.S_ISDIR(info.st_mode):
            size = info.st_size
            with reader(root / path, info) as source:
                digest = transfer(source, size)
        if preserve_modes:
            manifest.add(ModeEntry(str(path), size, digest, stat.S_IMODE(info.st_mode)))
        else:
            manifest.add(Entry(str(path), size, digest))
    manifest.summary()
    yield manifest, before
    after = snapshot(root)
    if before.keys() != after.keys() or any(stamp(info) != stamp(after[p]) for p, info in before.items()):
        raise ValueError(f"Run changed: {root}")


def header(name, size, folder=False):
    member = tarfile.TarInfo(name)
    member.type = tarfile.DIRTYPE if folder else tarfile.REGTYPE
    member.mode = 0o700 if folder else 0o600
    member.size = size
    return member.tobuf(format=tarfile.PAX_FORMAT)


def padding(size):
    return bytes(-size % BLOCK)


@contextmanager
def zstd(file, decompress=False):
    # Bound worker memory even for very large traces. zstd can also decode
    # other formats, so require a Zstandard frame explicitly.
    if decompress and os.pread(file.fileno(), 4, 0) != bytes.fromhex("28b52ffd"):
        raise ValueError("Expected a Zstandard frame")
    # A 16 MiB window spans two 1920x720 BGRX images, including tar headers.
    args = ["zstd", "-q", "-c"]
    args.extend(["-d", "-M16M"] if decompress else ["--single-thread", "-3", "--long=24"])
    src, dst = (file, subprocess.PIPE) if decompress else (subprocess.PIPE, file)
    with subprocess.Popen(args, stdin=src, stdout=dst) as process:
        with (process.stdout if decompress else process.stdin) as pipe:
            yield pipe
        if process.wait():
            raise ValueError("Zstandard failed")


def write_tar(stream, root, manifest, before):
    size = sum(map(len, manifest.lines()))
    stream.write(header(MANIFEST, size))
    stream.writelines(manifest.lines())
    stream.write(padding(size))
    for path, entry in manifest.entries.items():
        stream.write(header(f"run/{path}", entry.size, entry.sha256 is None))
        if entry.sha256 is not None:
            with reader(root / path, before[path]) as source:
                if transfer(source, entry.size, stream) != entry.sha256:
                    raise ValueError(f"File changed: {path}")
            stream.write(padding(entry.size))
    stream.write(bytes(2 * BLOCK))


def expect(stream, data):
    if stream.read(len(data)) != data:
        raise ValueError("Unexpected or truncated tar record")


def read_manifest(stream):
    block = stream.read(BLOCK)
    size = tarfile.TarInfo.frombuf(block, "utf-8", "strict").size
    if size <= 0 or block != header(MANIFEST, size):
        raise ValueError("Invalid manifest header")
    remaining = size
    manifest = Manifest()
    while remaining:
        line = stream.readline(min(remaining, 65536))
        if not line.endswith(b"\n"):
            raise ValueError("Invalid manifest line")
        remaining -= len(line)
        if not remaining:
            if line != encode(manifest.summary()):
                raise ValueError("Manifest seal mismatch")
            break
        try:
            record = json.loads(line)
            entry = (ModeEntry if "mode" in record else Entry)(**record)
        except TypeError as error:
            raise ValueError("Invalid manifest entry") from error
        if line != encode(vars(entry)):
            raise ValueError("Invalid manifest encoding")
        manifest.add(entry)
    expect(stream, padding(size))
    return manifest


def read_tar(stream, target, *, preserve_modes=False):
    manifest = read_manifest(stream)
    if preserve_modes and manifest.version != 2:
        raise ValueError("Version 1 has no recorded permissions")
    if target and manifest.version == 2 and not preserve_modes:
        raise ValueError("Version 2 restore requires --preserve-modes")
    proof = {}
    for path, entry in manifest.entries.items():
        # Compare canonical PAX headers verbatim, including long names. No tar
        # extraction or implicit handling of extra records, aliases or links.
        expect(stream, header(f"run/{path}", entry.size, entry.sha256 is None))
        if entry.sha256 is None:
            if target:
                with directory(target / path.parent) as parent:
                    os.mkdir(path.name, mode=0o700, dir_fd=parent)
            continue
        with private_file(target / path) if target else nullcontext() as file:
            digest = transfer(stream, entry.size, file, name=entry.path, proof=proof)
        if digest != entry.sha256:
            raise ValueError(f"SHA-256 mismatch: {path}")
        expect(stream, padding(entry.size))
    expect(stream, bytes(2 * BLOCK))
    if stream.read(1):
        raise ValueError("Trailing tar data")
    check_closed(proof)
    return manifest


def _restore_modes(root, manifest):
    # Keep the staging tree private until the complete stream has passed
    # verification. Change children first, before restricting their parents.
    for path, entry in reversed(manifest.entries.items()):
        with directory(root / path.parent) as parent:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            if entry.sha256 is None:
                flags |= os.O_DIRECTORY
            fd = os.open(path.name, flags, dir_fd=parent)
            try:
                if entry.sha256 is not None:
                    check_regular(os.fstat(fd), path)
                os.fchmod(fd, entry.mode)
                os.fsync(fd)
            finally:
                os.close(fd)


def verify(archive, *, target=None, against=None, preserve_modes=False):
    if target and against:
        raise ValueError("Choose either a staging directory or a comparison run")
    if target:
        with directory(target) as fd:
            info = os.fstat(fd)
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700 or os.listdir(fd):
                raise ValueError("Expected an empty private 0700 staging directory")
    with reader(archive) as source:
        with zstd(source, decompress=True) as stream:
            archive_manifest = read_tar(stream, target, preserve_modes=preserve_modes)
        summary = archive_manifest.summary()
        if target and preserve_modes:
            _restore_modes(target, archive_manifest)
        if root := target or against:
            with recorded(root, preserve_modes=archive_manifest.version == 2) as (manifest, before):
                if summary != manifest.summary():
                    raise ValueError(f"Archive differs from {root}")
                if target:
                    for path, info in reversed(before.items()):
                        if stat.S_ISDIR(info.st_mode):
                            with directory(target / path) as fd:
                                os.fsync(fd)
        return summary


@contextmanager
def publish(destination):
    destination = destination.absolute()
    with directory(destination.parent) as parent:
        if os.path.lexists(destination):
            raise FileExistsError(f"Destination already exists: {destination}")
        with tempfile.TemporaryDirectory(prefix=".retention-", dir=destination.parent) as scratch:
            pending = Path(scratch) / "pending"
            yield pending
            # Linux renameat2(RENAME_NOREPLACE) also protects an empty directory
            # created by another writer between the initial check and publication.
            libc = ctypes.CDLL(None, use_errno=True)
            if libc.renameat2(parent, os.fsencode(pending.relative_to(destination.parent)),
                              parent, os.fsencode(destination.name), 1):
                error = ctypes.get_errno()
                raise OSError(error, os.strerror(error), destination)
            os.fsync(parent)


MAX_TIMELINE = 512 * CHUNK


def _read_xz(path):
    with reader(path) as source:
        if os.fstat(source.fileno()).st_size > MAX_TIMELINE:
            raise ValueError("Oversized compressed timeline")
        stream = lzma.LZMADecompressor(format=lzma.FORMAT_XZ, memlimit=32 * CHUNK)
        try:
            data = stream.decompress(source.read(), max_length=MAX_TIMELINE + 1)
        except lzma.LZMAError as error:
            raise ValueError("Damaged XZ timeline") from error
        if (len(data) > MAX_TIMELINE or not stream.eof or stream.unused_data
                or stream.check != lzma.CHECK_SHA256):
            raise ValueError("Expected one complete SHA-256 XZ timeline")
        return data


def timeline(root, default=...):
    """Read K28 JSON or a single verified Linux archive, never guess between copies."""
    raw, packed = root / "timeline.json", root / "timeline.json.xz"
    if os.path.lexists(packed):
        if os.path.lexists(raw):
            raise ValueError("Duplicate timeline files")
        return json.loads(_read_xz(packed))
    if default is not ... and not os.path.lexists(raw):
        return default
    with reader(raw) as stream:
        return json.load(stream)


def compact_timeline(root):
    """Seal a completed K28 timeline in place only after a byte-for-byte read-back."""
    check_run(root)
    raw, packed = root / "timeline.json", root / "timeline.json.xz"
    with reader(raw) as source:
        before = os.fstat(source.fileno())
        if not CHUNK <= before.st_size <= MAX_TIMELINE:
            return None
        data = source.read()
        compressed = lzma.compress(data, format=lzma.FORMAT_XZ, check=lzma.CHECK_SHA256, preset=0)
        if len(compressed) >= len(data):
            return None
        with publish(packed) as pending:
            with private_file(pending) as out:
                out.write(compressed)
            if _read_xz(pending) != data:
                raise ValueError("Timeline read-back mismatch")
    # publish() fsynced the packed file and directory. A crash before unlink
    # leaves both files, which the reader will report as ambiguous.
    with directory(root) as parent:
        if stamp(os.stat(raw.name, dir_fd=parent, follow_symlinks=False)) != stamp(before):
            raise ValueError("Timeline changed after compression")
        os.unlink(raw.name, dir_fd=parent)
        os.fsync(parent)
    return dict(raw_bytes=len(data), packed_bytes=len(compressed), sha256=hashlib.sha256(data).hexdigest())


def pack(root, archive, *, preserve_modes=False):
    source = Path("/", *root.absolute().parts[1:])
    destination = Path("/", *archive.absolute().parts[1:])
    if not archive.name.endswith(".tar.zst") or destination.is_relative_to(source):
        raise ValueError("Choose a new .tar.zst outside the run")
    with publish(archive) as pending, recorded(root, preserve_modes=preserve_modes) as (manifest, before):
        with private_file(pending) as file, zstd(file) as stream:
            write_tar(stream, root, manifest, before)
        if verify(pending) != manifest.summary():
            raise ValueError("Archive read-back mismatch")
        return manifest.summary()


def interrupted(signum, frame):
    raise SystemExit(128 + signum)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("pack", allow_abbrev=False, help="Archive a closed run and verify the result")
    create.add_argument("run", type=Path, metavar="run-dir")
    create.add_argument("archive", type=Path, metavar="archive.tar.zst")
    create.add_argument("--preserve-modes", action="store_true",
                        help="Write v2 with ordinary permissions under a 0700 run root (default: v1)")
    check = commands.add_parser("verify", allow_abbrev=False, help="Verify every record and file")
    check.add_argument("archive", type=Path)
    check.add_argument("--against", type=Path, metavar="run-dir")
    check.add_argument("--preserve-modes", action="store_true",
                       help="Require v2 (a v2 comparison always checks permissions)")
    restore = commands.add_parser("restore", allow_abbrev=False, help="Restore into a new private directory")
    restore.add_argument("archive", type=Path)
    restore.add_argument("new_dir", type=Path, metavar="new-dir")
    restore.add_argument("--preserve-modes", action="store_true",
                         help="Require v2 and restore sealed permissions inside a new 0700 root")
    args = parser.parse_args()
    os.umask(0o077)
    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, interrupted)
    try:
        if args.command == "pack":
            summary = pack(args.run, args.archive, preserve_modes=args.preserve_modes)
        elif args.command == "verify":
            summary = verify(args.archive, against=args.against, preserve_modes=args.preserve_modes)
        else:
            with publish(args.new_dir) as pending:
                pending.mkdir(mode=0o700)
                # mkdir can inherit setgid even with a restrictive umask.
                with directory(pending) as fd:
                    os.fchmod(fd, 0o700)
                summary = verify(args.archive, target=pending, preserve_modes=args.preserve_modes)
    except (OSError, ValueError, RecursionError, tarfile.TarError) as error:
        parser.exit(1, f"retention: {error}\n")
    print(json.dumps(summary, sort_keys=True))


if __name__ == "__main__":
    main()
