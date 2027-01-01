"""Specialize the pinned K28 Gen9 EU cache for the K29 raster without IGA."""

import argparse
import os
import re
import tempfile
from collections import Counter
from hashlib import sha256
from pathlib import Path


# docs/evidence/B3-eu.md pins both translations and the shared kernel table.
K28 = (1_286_745, "0e89c9bad213eb4c06c8e9608d4694582ab8320c4db70f1835a29a08686b6884")
K29 = (1_288_319, "3993fe2412fd2c301f30dc593111a362c0129896ca7d02ac1127c924e988526b")
CATALOG = (613_886, "4e0c6e2a22602ead9219717e195cc90089414589202ccb71c10205ea5310deed")
MASKS = {1: 56, 2: 9, 3: 40, 4: 6, 5: 15, 6: 4, 7: 29, 8: 3, 9: 4, 10: 2, 12: 6, 15: 20}

ENTRY = re.compile(r'^    \{ ([01]), .+ULL, (\d+)u, "[^"]+", (eu_[a-f0-9]{20}) \},$', re.M)
TEMP = re.compile(r"\bt\d+\b")
STORE = re.compile(r"    const (?:float|bool) (t\d+) G_GNUC_UNUSED = (.+);")
CHANNEL = re.compile(r"gen9_half\((tex\d+)\[([0-3])\]\)")
SAMPLE = re.compile(r"    gen9_sample\((images \+ [01], t\d+, t\d+, (tex\d+))\);")
OUTPUT = re.compile(r"    out\[(\d+)\] = t\d+;")
MASKED = re.compile(r"    gen9_sample_mask\(([^();]+), \d+u\);")


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def verify(label: str, data: bytes, expected: tuple[int, str]) -> str:
    size, expected_digest = expected
    require(len(data) == size, f"{label} must be exactly {size} bytes")
    digest = sha256(data).hexdigest()
    require(digest == expected_digest, f"Unexpected {label} SHA-256 {digest}")
    return f"{label} bytes={size} sha256={digest}"


def specialize_shader(lines: list[str], pixel: bool, writes: int) -> tuple[int, list[int]]:
    dependencies: dict[str, set[str]] = {}
    samples: dict[str, tuple[int, str, list[str]]] = {}
    live: set[str] = set()
    outputs = 0
    for index, line in enumerate(lines):
        store = STORE.fullmatch(line)
        refs = set(TEMP.findall(store[2] if store else line))
        require(refs <= dependencies.keys(), "Undefined temporary")
        if store:
            name, expr = store.groups()
            require(name not in dependencies, "Duplicate temporary")
            dependencies[name] = refs
            if channel := CHANNEL.fullmatch(expr):
                tex, component = channel.groups()
                require(tex in samples, "Unknown sampler response")
                at, _, channels = samples[tex]
                require(index == at + 1 + len(channels) and int(component) == len(channels),
                        "Nonconsecutive sampler response")
                channels.append(name)
            continue

        # All coordinates are roots, even if the fetched color is unused.
        live.update(refs)
        if output := OUTPUT.fullmatch(line):
            outputs |= 1 << int(output[1])
        elif sample := SAMPLE.fullmatch(line):
            args, tex = sample.groups()
            require(pixel and tex not in samples and index > 0
                    and lines[index - 1] == f"    float {tex}[4];", "Invalid sampler")
            samples[tex] = (index, args, [])
        elif not re.fullmatch(r"    float tex\d+\[4\];", line):
            raise ValueError("Unexpected shader statement")
    require(outputs == writes and (not pixel or outputs == 15), "Invalid shader outputs")

    # Single assignments are in definition order, including inlined flag tests.
    for name, refs in reversed(dependencies.items()):
        if name in live:
            live.update(refs)
    masks = []
    for index, args, channels in samples.values():
        require(1 <= len(channels) <= 4, "Invalid sampler response size")
        mask = sum(1 << i for i, name in enumerate(channels) if name in live)
        masks.append(mask)
        if mask != 15:
            lines[index] = f"    gen9_sample_mask({args}, {mask}u);"
    return len(dependencies), masks


def specialize(raw: bytes) -> tuple[bytes, str]:
    source = verify("K28", raw, K28)
    code, marker, tail = raw.decode("ascii").partition("static const BxtKernel gen9_catalog[]")
    catalog = marker + tail
    table = verify("catalog", catalog.encode("ascii"), CATALOG)
    entries = ENTRY.findall(catalog)
    blocks = code.split("}\n")
    require(blocks.pop() == "" and len(blocks) == len(entries) == 274, "Invalid shader count")
    require(len({name for _, _, name in entries}) == len(entries), "Duplicate kernel")
    stages = Counter(stage for stage, _, _ in entries)
    require(stages == {"0": 108, "1": 166}, "Invalid shader stages")

    masks: Counter[int] = Counter()
    temporaries = sampling_ps = changed_ps = 0
    for i, (stage, writes, name) in enumerate(entries):
        header, brace, *lines = blocks[i].splitlines()
        require(header.startswith(f"static void {name}(") and brace == "{", "Kernel mismatch")
        count, values = specialize_shader(lines, stage == "1", int(writes))
        temporaries += count
        sampling_ps += bool(values)
        changed_ps += any(value != 15 for value in values)
        masks.update(values)
        blocks[i] = "\n".join([header, brace, *lines, "}\n"])

    require((temporaries, sampling_ps, changed_ps) == (9408, 134, 114), "Unexpected shader counts")
    require(masks == MASKS, "Unexpected channel masks")
    candidate = "".join(blocks) + catalog
    restored, changed = MASKED.subn(r"    gen9_sample(\1);", candidate)
    require(changed == masks.total() - masks[15] == 174 and restored.encode("ascii") == raw,
            "K29 substitutions did not round-trip to K28")
    data = candidate.encode("ascii")
    target = verify("K29", data, K29)
    histogram = " ".join(f"{key}={masks[key]}" for key in sorted(masks))
    return data, (
        f"{source}\n{target}\n{table}\n"
        f"shaders={len(entries)} vs={stages['0']} ps={stages['1']} temporaries={temporaries} "
        f"sampling_ps={sampling_ps} non_sampling_ps={stages['1'] - sampling_ps} "
        f"changed_ps={changed_ps}\n"
        f"samples={masks.total()} changed={changed} unchanged={masks[15]} roundtrip=ok\n"
        f"masks {histogram}"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("infile", type=Path, metavar="INFILE", help="original K28 cache")
    parser.add_argument("outfile", type=Path, metavar="OUTFILE", help="new private K29 cache")
    args = parser.parse_args()
    try:
        with args.infile.open("rb") as stream:
            data, report = specialize(stream.read(K28[0] + 1))
        # Publish a complete private file atomically, never replacing an existing path.
        with tempfile.NamedTemporaryFile(dir=args.outfile.parent) as tmp:
            tmp.write(data)
            tmp.flush()
            os.fchmod(tmp.fileno(), 0o600)
            os.link(tmp.name, args.outfile)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")
    print(report)


if __name__ == "__main__":
    main()
