"""Passive SW0088 x86 signal observations for the private Linux bench.

Call install(mode) once after boot.configure(args). Use --app-trace and
--observer full with the normal display sites, without manager or boot probes.
After run.py has saved lifecycle.sites, summary(directory) reads the closed
trace. All times are host CLOCK_MONOTONIC microseconds relative to origin_us.
Sparse scalar sites report omitted counts. APP and MOVS must be complete to
associate a copy with a dispatch. An unlinked copy has app_n=None.

The generic l4c.packet site sees the ID before dispatch. Its omitted count
covers all IDs. The kss.* sites see GSS just after it stores a decoded field.
BL is the L4C status and RSI points to the data. The per-ID ipc.* entry sites
see ECX, BL and the data pointer R13 even after the generic ipc.data prefix
is exhausted. Only BL == 0 reaches the raw IPC loads. APP dispatch, completed
copies and later reads are separate observations. None proves A1 rendering.

* H24, mode 1. L4C 0xe1, IPC 53, APP0/21 event 836, HMI 614. Signed raw
  142 → 158 → 142 gives 82 → 98 → 82 °C with valid=visible=1 and unit=0.
  The copied number is a little-endian float32 at +4.
* H25, mode 2. L4C 0x101, IPC 115, APP0/56 event 814, HMI 745. The direct
  APP3 delivery of 814 does not update the gear. W[2]=4 and W[1]=3 → 4 → 3
  become position and ratio at +0 and +1 of 745, respectively (D3 → D4 → D3).
* H26, mode 3. First observe 0x48, IPC 45, 719 → 730 and range.profile=1.
  Then 0x23, IPC 109, 689 → 837 → 840. On the source-1 path range.selected
  records the slot (1 is primary) and raw tenths before division. With km
  and symbol 0 expect 2573 → 842 → 2573 and valid copies of 257 → 84 → 257.
  Event 841 is the total. Profile changes can reprocess an older input.
"""
from collections import Counter
import hashlib
from itertools import batched, pairwise
import json
from pathlib import Path
import struct

from bench import sha256
from loader import APP_SITE_COUNT, CPUS, DISPATCH_SITES, ELF_SHA256, FIRST, INITRD_SHA256
import mmi_j285_lab as k28


SITES = {
    1: """
15 70323 kss.oil rbx rdx rsi
36 1dc47df ipc.oil rcx rbx r13
36 1dc481e ipc.oil.raw mem
36 b5444d oil.copy0 mem
36 b5444f oil.copy8 mem
36 ac50c3 oil.read mem
""",
    2: """
15 71c0d kss.gear rbx rax rsi
15 71c14 kss.gear.position rbx rax rsi
36 1dc9042 ipc.gear rcx rbx r13
36 1dc91cc ipc.gear.raw mem
36 1dc91d7 ipc.gear.position mem
36 b561e1 gear.copy0 mem
36 b561e3 gear.copy8 mem
36 b561e4 gear.copy12 mem
36 f5567d gear.read mem
36 f555a5 gear.position.read mem
""",
    3: """
15 68fb3 kss.range.profile rbx rax rsi
15 6c15e kss.range rbx rax rsi
36 1dc3b9b ipc.range.profile rcx rbx r13
36 1dc8a22 ipc.range rcx rbx r13
36 1dc8b00 ipc.range.raw mem
36 1cee51d range.profile mem
36 1cf7e40 range.selected rdi rax
36 b5743f range.copy0 mem
36 b57441 range.copy8 mem
36 20528f range.read mem
""",
}

# Pin the complete binary (VA, PA, instruction bytes, selectors) and the
# canonical JSON metadata separately. The binary alone omits all labels.
TABLES = {
    1: ("e7a843c719ecb98307072b77b3526599265dc9f1024b8e896a86011f1e4b7321",
        "831ff6c6df3ed26253f9a044435df2f379047d5622892232b4f87d6a321117dd"),
    2: ("2255cb9bb7cbae303223d236bcd12b30edc6a8d80a3ff364133a17fece1432e6",
        "7a7c184bcdbc14b31b32dd52ae92ab4bd24c95ce20c666d960f62083cbbc2515"),
    3: ("7e19cda7f23aa39240830ac73ad8a64913b82f870e8fece2d07dff332c06c5a3",
        "4e19665f2bbb38cd419dfa0a3db75321f9ba51722817b5f2569181649b0228cf"),
}
IMAGES = {"stage.initrd": INITRD_SHA256, "stage.elf": ELF_SHA256}
# The observer emits both sides of MOVS and preserves up to 65,536 APP samples.
OBSERVER_SHA256 = "8504f75ea2806ae465b817393be8de7bc9788447f7b7b7ee1fcf596dd1276a9a"
L4C_IDS = {1: (0xe1,), 2: (0x101,), 3: (0x48, 0x23)}
IPC_IDS = {"ipc.oil": 53, "ipc.gear": 115, "ipc.range.profile": 45, "ipc.range": 109}
# Each route ends with the event whose payload is copied by the HMI.
EVENTS = {1: (836, 614), 2: (814, 972, 745), 3: (719, 730, 689, 837, 838, 841, 840)}
DESTINATIONS = {1: 0x29b2934, 2: 0x29b2ac1, 3: 0x29b2958}


def _profile(directory):
    args = json.loads((directory / "experiment.json").read_bytes())["args"]
    expected = dict(name=directory.name, accel="tcg", observer="full", app_trace="True",
                    manager_trace="False", boot_trace="False")
    if not expected.items() <= args.items():
        raise ValueError("Expected full TCG observation with APP and no manager or boot probes")


def _layout(root, entries, mode):
    metadata = json.dumps(entries, sort_keys=True, separators=(",", ":")).encode()
    found = sha256(root / "lifecycle.sites"), hashlib.sha256(metadata).hexdigest()
    if found != TABLES[mode]:
        raise ValueError(f"Unexpected SW0088 signal table or site metadata, found {found}")


def install(mode: int) -> None:
    """Extend the stock builder in this runner process, preserving all 524 indices."""
    if type(mode) is not int or mode not in SITES:
        raise ValueError("Expected signal mode 1, 2 or 3")
    builder = k28.build_probe
    if builder.__module__ != k28.__name__ or builder.__name__ != "build_probe":
        raise ValueError("Signal probes require the original K28 builder")
    if sha256(Path(k28.__file__).with_name("mmi_j285_lifecycle.c")) != OBSERVER_SHA256:
        raise ValueError("Unexpected K28 lifecycle observer")

    def build(root, capture=False, app_trace=False, display_trace=False):
        _profile(root.parent)
        if capture or app_trace is not True or display_trace is not True:
            raise ValueError("Expected APP and display probes without GLES capture")
        if any(sha256(root / name) != digest for name, digest in IMAGES.items()):
            raise ValueError("Unexpected SW0088 image")
        original = k28.DISPLAY_SITES
        try:
            k28.DISPLAY_SITES = original + SITES[mode]
            entries = builder(root, capture, app_trace, display_trace)
        finally:
            k28.DISPLAY_SITES = original
        _layout(root, entries, mode)
        return entries

    k28.build_probe = build


def _dispatch(events, mode):
    """Follow each dispatcher stack across CPU migrations and multiple targets."""
    frames, rows = {}, []
    for event in events:
        name = event["name"]
        if name not in DISPATCH_SITES:
            continue
        stack, us = event["rsp"], event["us"]
        if name == "app.event":
            frames.pop(stack, None)
            if event["rax"] in EVENTS[mode]:
                row = dict(us=us, n=event["n"], queue=event["r13"], event=event["rax"],
                           rsp=stack, targets=[])
                frames[stack] = row
                rows.append(row)
        elif stack in frames:
            row = frames[stack]
            targets = row["targets"]
            queue = event["rcx"] if name == "app.target" else event["r13"]
            if not stack or queue != row["queue"]:
                raise ValueError("Inconsistent APP dispatch stack")
            if name == "app.target" and (not targets or "return_us" in targets[-1]):
                targets.append(dict(us=us, id=event["r8"], rsi=event["rsi"]))
            elif name == "app.handler" and targets and "handler" not in targets[-1]:
                targets[-1].update(handler=event["r11"], handler_us=us)
            elif (name == "app.return" and targets and "handler" in targets[-1]
                  and "return_us" not in targets[-1]):
                targets[-1]["return_us"] = us
            else:
                raise ValueError("Inconsistent APP target sequence")
    return rows


def _copies(mode, accesses, app):
    """A MOVS produces a read and a write at the same PC. Retain unlinked copies."""
    base = DESTINATIONS[mode]
    sizes = (8, 4, 1) if mode == 2 else (8, 4)
    for block in batched(accesses, 2 * len(sizes)):
        if len(block) != 2 * len(sizes):
            raise ValueError("Incomplete HMI memory copy")
        source = block[0]["address"]
        data = bytearray()
        for size, (read, write) in zip(sizes, batched(block, 2), strict=True):
            offset = len(data)
            if (read["name"] != write["name"] or not read["name"].endswith(f".copy{offset}")
                    or read["access"] != "rd" or write["access"] != "wr"
                    or read["address"] != source + offset or write["address"] != base + offset
                    or read["size"] != size or write["size"] != size
                    or read["cpu"] != write["cpu"] or read["n"] + 1 != write["n"]
                    or read["value"] != write["value"]):
                raise ValueError("Inconsistent HMI memory copy")
            data.extend(write["value"].to_bytes(size, "little"))
        start, end = block[0]["us"], block[-1]["us"]
        matches = [row["n"] for row in app if row["queue"] == 3 and row["event"] == EVENTS[mode][-1]
                   for t in row["targets"] if t["id"] == 50 and t["rsi"] + 0x18 == source
                   and t.get("handler") == 0x1db4bed and t["handler_us"] <= start
                   and end <= t.get("return_us", -1)]
        if len(matches) > 1:
            raise ValueError("Ambiguous HMI event source")
        row = dict(start_us=start, us=end, source=source, destination=base,
                   app_n=matches[0] if matches else None)
        if mode == 1:
            row.update(valid=data[0], visible=data[1], value=struct.unpack_from("<f", data, 4)[0],
                       unit=data[8])
        elif mode == 2:
            row.update(position=data[0], value=data[1], paddle=data[11])
        else:
            row.update(valid=data[0])
            if data[0] == 1:
                row.update(value=struct.unpack_from("<I", data, 4)[0], unit=data[8], symbol=data[9])
        yield row


def _sample(event, mode):
    row = event.copy()
    name = row["name"]
    if name in IPC_IDS and row["rcx"] != IPC_IDS[name]:
        raise ValueError(f"Unexpected IPC ID at {name}")
    if "access" in row and name.startswith("ipc."):
        if row["access"] != "rd" or row["size"] != {1: 2, 2: 1, 3: 4}[mode]:
            raise ValueError(f"Invalid IPC payload load at {name}")
    if name == "range.profile" and (row["access"], row["size"]) != ("wr", 4):
        raise ValueError("Unexpected range profile store")
    if "rbx" in row:
        row["status"] = row["rbx"] & 255
    if name == "kss.oil" or name == "ipc.oil.raw":
        raw = row["rdx"] if name == "kss.oil" else row["value"]
        row["value"] = raw - 65536 if raw & 0x8000 else raw
    elif name.startswith("kss."):
        row["value"] = row["rax"] & (0xffffffff if name == "kss.range" else 255)
    elif name == "range.selected":
        if row["rdi"] not in (0, 12, 24):
            raise ValueError("Unexpected range slot")
        row.update(slot=row["rdi"] // 12, value=row["rax"] & 0xffffffff)
    elif name.endswith(".read"):
        offset = 0 if name == "gear.position.read" else 1 if mode == 2 else 4
        if (row["access"] != "rd" or row["address"] != DESTINATIONS[mode] + offset
                or row["size"] != (1 if mode == 2 else 4)):
            raise ValueError("Unexpected HMI read")
        if mode == 1:
            row["value"] = struct.unpack("<f", row["value"].to_bytes(4, "little"))[0]
    return row


def summary(directory) -> dict:
    """Read one closed run. app_n links a copy to app.event.n only inside Q3/50."""
    root = Path(directory).absolute()
    _profile(root)
    run = json.loads((root / "run.json").read_bytes())
    hashes = run["sha256"]
    mode = next((m for m, (digest, _) in TABLES.items() if digest == hashes.get("lifecycle.sites")), None)
    plugins = [arg for option, arg in pairwise(run["command"]) if option in ("-plugin", "--plugin")]
    images = json.loads((root / "boot-files.json").read_bytes())
    expected = dict(name=root.name, observer="full", app_trace="True", display_trace="True",
                    capture="0", flow="None")
    if (mode is None or not expected.items() <= run["options"].items()
            or plugins != ["./exec.so", "./lifecycle.so"]
            or hashes.get("mmi_j285_lifecycle.c") != OBSERVER_SHA256
            or not IMAGES.items() <= hashes.items() or not IMAGES.items() <= images.items()):
        raise ValueError("Inconsistent SW0088 signal run manifest")
    entries = json.loads((root / "sites.json").read_bytes())
    _layout(root, entries, mode)
    origin, events, totals = k28.decode(root / "lifecycle.trace", entries)
    if totals != json.loads((root / "totals.json").read_bytes()):
        raise ValueError("Inconsistent lifecycle totals")
    names = {s["label"] for s in entries[FIRST + APP_SITE_COUNT:]} | DISPATCH_SITES.keys() | {"l4c.packet"}
    counts, last, samples, accesses = Counter(), {}, [], []
    for e in events:
        name = e["name"]
        if name not in names:
            continue
        if e["cpu"] not in CPUS or None in e.values() or ("access" in e and e.get("device") != "ram"):
            raise ValueError(f"Invalid observation at {name}")
        counts[name] += 1
        last[name] = e["us"]
        if ".copy" in name:
            accesses.append(e)
        elif name == "l4c.packet":
            if (e["rdi"] & 0xffff) in L4C_IDS[mode]:
                samples.append(e)
        elif name not in DISPATCH_SITES:
            samples.append(_sample(e, mode))
    omitted = {}
    for name in sorted(names):
        total = totals[name]
        missing = total["count"] - counts[name]
        if total["mismatches"] or (not missing and last.get(name) != total["last_us"]):
            raise ValueError(f"Inconsistent signal summary at {name}")
        if missing and (name in DISPATCH_SITES or ".copy" in name or last[name] > total["last_us"]):
            raise ValueError(f"Incomplete signal coverage at {name}")
        if missing:
            omitted[name] = missing
    app = _dispatch(events, mode)
    return dict(run=root.name, mode=mode, clock="CLOCK_MONOTONIC", origin_us=origin,
                sites_sha256=TABLES[mode][0], omitted=omitted, samples=samples, app=app,
                copies=list(_copies(mode, accesses, app)))
