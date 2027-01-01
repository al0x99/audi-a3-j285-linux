"""Translate pinned SW0088 Gen9 SIMD8 kernels into a private QEMU build cache.

Intel IGA supplies instruction decoding. Only lane-independent kernels with
known messages are accepted. Generated code is local, firmware-derived data.
"""
import argparse
from collections import Counter
import hashlib
import json
import math
from pathlib import Path
import re
import struct
import subprocess
import tempfile
import zlib

from mmi_j285_gl import sources, u32


# OR cr0.0, cr0.0, 0x400 at the beginning of each compiled variant.
PROLOGUE = bytes.fromhex("06800000040000300010001600040004")
REL = {"gt": ">", "ge": ">=", "lt": "<", "le": "<=", "eq": "==", "ne": "!="}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def kernels(binary):
    starts = [m.start() for m in re.finditer(re.escape(PROLOGUE), binary)]
    require(3 <= len(starts) <= 4, "Unknown program layout")
    # First vertex kernel and first pixel kernel. Never substitute SIMD16/32.
    for ps, pos in enumerate(starts[:2]):
        size = u32(binary, pos-4)
        require(0 < size <= 65536 and pos + size <= len(binary), "Invalid kernel length")
        off = pos
        while off+8 <= pos+size:
            w = u32(binary, off)
            length = 8 if w & (1 << 29) else 16
            off += length
            if (off <= pos+size and length == 16 and (w & 127) in (0x31, 0x32, 0x33, 0x34)
                    and u32(binary, off-4) >> 31):
                yield bool(ps), binary[pos:off]
                break
        else:
            raise ValueError("Missing end of thread")


def immediate(src, element=0):
    value, kind = src["value"], src["type"]
    if kind == "vf":
        # Packed s:e3:m4 vector, least significant byte is channel zero.
        byte = (int(value, 16) >> (8*(element % 4))) & 255
        x = math.ldexp(1.0+(byte & 15)/16.0, ((byte >> 4) & 7) - 3) if byte & 127 else 0.0
        return (-x if byte & 128 else x).hex()+"f"
    require(kind in ("f", "hf"), "Integer immediate")
    fmt, size = ("<e", 2) if kind == "hf" else ("<f", 4)
    if value.startswith("0x"):
        bits = int(value, 16).to_bytes(size, "little")
    else:
        bits = struct.pack(fmt, float(value))
    f = struct.unpack(fmt, bits)[0]
    if math.isinf(f):
        return "(-INFINITY)" if f < 0 else "INFINITY"
    require(math.isfinite(f), "Invalid immediate")
    return f.hex()+"f"


def regnum(reg):
    require(reg["rn"] == "r" and 0 <= reg.get("r", 0) < 128, "Indirect register")
    return reg.get("r", 0)


def position(operand):
    r = operand["reg"]
    unit = {"hf": 2, "f": 4, "w": 2, "d": 4}[operand["type"]]
    return regnum(r)*32 + r.get("sr", 0)*unit, unit


class Shader:
    def __init__(self, pixel):
        self.pixel = pixel
        self.values = {}
        self.flags = {}
        self.lines = []
        self.expressions = []
        self.samples = []
        self.live = set()
        self.samplers = self.scalar_end = self.vectors = self.writes = 0
        self.header = {1}

    def append(self, code):
        self.lines.append("    " + code)

    def store(self, pos, size, expr, kind="float"):
        require(0 <= pos and pos + size <= 4096, "GRF overflow")
        # A scalar or a vector of eight independent lanes occupies one region.
        # An overlapping write kills the old value, including any aliases.
        for start, n in list(self.values):
            if start < pos+size and pos < start+n:
                self.values[start, n] = None
        name = f"t{len(self.lines)}"
        self.append(f"const {kind} {name} G_GNUC_UNUSED = {expr};")
        self.values[pos, size] = name
        self.expressions.append((name, expr))
        return name

    def load(self, pos, size):
        if (pos, size) in self.values:
            value = self.values[pos, size]
            require(value is not None, "Partially overwritten input")
            return value
        require(not any(a < pos+size and pos < a+b for a,b in self.values),
                "Cross-lane GRF alias")
        n = pos//32
        if size == 32 and pos % 32 == 0:
            require(2 <= n < 64, "Unknown lane input")
            self.vectors |= 1 << n
            return f"v[{n}]"
        require(size == 4 and pos % 4 == 0 and 2 <= n < 64, "Unknown uniform input")
        self.scalar_end = max(self.scalar_end, pos//4+1)
        return f"p[{pos//4}]"

    def source(self, operand, es, element):
        if operand["kind"] == "IM":
            require(es <= 4 or operand["type"] != "vf", "Vector immediate across lanes")
            return immediate(operand, element)
        pos, unit = position(operand)
        r = operand["rgn"]
        group = (r["v"], r["w"], r["h"])
        require(group in ((0, 1, 0), (1, 1, 0), (2, 2, 1), (4, 4, 1), (8, 8, 1)),
                "Noncontiguous region")
        if r["v"] == 0:
            value = self.load(pos, unit)
        elif es == 8:
            value = self.load(pos, unit*8)
        else:
            value = self.load(pos+element*unit, unit)
        mod = operand.get("mods", "")
        require(mod in ("", "n", "a", "na"), "Unknown modifier")
        if "a" in mod:
            value = "fabsf(" + value + ")"
        return "(-"+value+")" if "n" in mod else value

    def message(self, op, e):
        src = e["srcs"]
        ex, desc = (int(t["value"], 16) for t in src[-2:])
        base = regnum(src[0]["areg"])
        require(e["es"] == 8, "Unexpected dispatch width")
        if op == "sendc":
            require(self.pixel and ex == 0x25 and desc in (0x48031430, 0x08031430)
                    and "EOT" in e.get("opts", []), "Unknown render target write")
            for i in range(4):
                value = self.load((base+i)*32, 16 if desc >> 30 else 32)
                self.live.add(value)
                self.append(f"out[{i}] = {value};")
            self.writes = 15
        elif op == "sends" and ex == 0x42:
            slot, length = (desc >> 8) & 15, (desc >> 20) & 31
            require(self.pixel and slot < 2 and length in (1, 2, 3, 4)
                    and desc == 0x42020010 + (length << 20) + slot*257,
                    "Unknown sampler message")
            self.samplers |= 1 << slot
            u = self.load(base*32, 32)
            v = self.load(regnum(src[1]["reg"])*32, 32)
            name = f"tex{len(self.lines)}"
            self.append(f"float {name}[4];")
            # Even an unused sample must still validate its coordinates and pages.
            self.live.update((u, v))
            args = f"images + {slot}, {u}, {v}, {name}"
            outputs = []
            self.samples.append((len(self.lines), args, outputs))
            self.append(f"gen9_sample({args});")
            for i in range(length):
                pos = (regnum(e["dst"]["reg"])+i)*32
                outputs.append(self.store(pos, 16, f"gen9_half({name}[{i}])"))
        elif op == "sends" and not self.pixel:
            require(base in self.header and ex in (0x206, 0x226, 0x106, 0x126) and
                    desc in (0x2080007, 0x2080027, 0x2080047, 0x2080067), "Unknown URB write")
            count = (ex >> 6) & 31
            require(count == src[1]["len"], "Mismatched URB write length")
            start = regnum(src[1]["reg"])
            for i in range(count):
                at = ((desc >> 4) & 15)*4 + i
                value = self.values.get(((start+i)*32, 32))
                # Unwritten padding in a VUE slot is undefined and never supplied
                # as a valid position. Track explicit writes for the raster stage.
                if at >= 4 and value is not None:
                    self.append(f"out[{at}] = {value};")
                    self.writes |= 1 << at
        else:
            raise ValueError("Unknown EU send")

    def instruction(self, e):
        op, es = e["op"], e["es"]
        require("dst" in e, "Unsupported control flow " + op)
        src, dst = e["srcs"], e["dst"]
        require(es in (1, 2, 4, 8) and not e.get("eo") and
                set(e.get("opts", ())) <= {"EOT", "Switch", "Compacted"}, "Unsupported lanes")
        if op == "or" and e["id"] == 1 and dst["reg"]["rn"] == "cr":
            return
        if op in ("send", "sends", "sendc"):
            self.message(op, e)
            return
        if op == "mov" and dst["type"] == "ud":
            if dst["reg"]["rn"] == "null" and src[0]["reg"]["rn"] == "f":
                return
            require(not self.pixel and es == 8 and regnum(src[0]["reg"]) == 1,
                    "Unexpected URB header")
            self.header.add(regnum(dst["reg"]))
            return
        require(dst["rgn"]["h"] == 1 and (es == 8 or e.get("wren")), "Masked scalar")
        require("pred" not in e or (op == "sel" and e["pred"] == {"func": ""}), "Predicate")
        flag = e.get("freg", {})
        flag_id = flag.get("r", 0), flag.get("sr", 0)
        cond = REL[e["fm"]["cond"]] if "fm" in e else None
        expressions = []
        for j in range(1 if es == 8 else es):
            if op == "and":
                # A CMP writes an all-ones or zero mask. The compiler selects
                # the floating-point encoding of 1 by ANDing its bit pattern.
                require((dst["type"], int(src[1]["value"])) in (("w", 15360), ("d", 1065353216)),
                        "Unsupported bit mask")
                expr = f"({self.source(src[0], es, j)} ? 1.0f : 0.0f)"
            else:
                a = [self.source(t, es, j) for t in src]
                if op == "mov":
                    expr = a[0]
                elif op in ("add", "mul"):
                    expr = f"({a[0]} {'+' if op == 'add' else '*'} {a[1]})"
                elif op == "mad":
                    expr = f"fmaf({a[1]}, {a[2]}, {a[0]})"
                elif op == "lrp":
                    expr = f"fmaf({a[0]}, {a[1]}, (1.0f - {a[0]}) * {a[2]})"
                elif op == "pln":
                    require(self.pixel and a[1] == "v[2]", "Unexpected barycentric payload")
                    pos, unit = position(src[0])
                    b, c = self.load(pos+unit, 4), self.load(pos+3*unit, 4)
                    expr = f"fmaf({b}, v[3], fmaf({a[0]}, v[2], {c}))"
                elif op == "math" and e["subop"] == "inv":
                    expr = f"(1.0f / {a[0]})"
                elif op == "math" and e["subop"] in ("sin", "cos", "sqrt", "rsqt", "pow", "exp", "log"):
                    fn = {"exp":"exp2", "log":"log2", "rsqt":"sqrt"}.get(e["subop"], e["subop"])
                    expr = f"{fn}f({', '.join(a)})"
                    if e["subop"] == "rsqt":
                        expr = f"(1.0f / {expr})"
                elif op in ("rndu", "rndd"):
                    expr = f"{'ceilf' if op == 'rndu' else 'floorf'}({a[0]})"
                elif op == "frc":
                    expr = f"({a[0]} - floorf({a[0]}))"
                elif op in ("sel", "cmp"):
                    test = f"({a[0]} {cond} {a[1]})" if cond else self.flags[flag_id]
                    if op == "cmp":
                        expr = test
                        self.flags[flag_id] = test
                    else:
                        expr = f"({test} ? {a[0]} : {a[1]})"
                else:
                    raise ValueError("Unsupported instruction " + op)
            if dst.get("sat"):
                expr = f"gen9_saturate({expr})"
            if dst["type"] == "hf" and op != "cmp":
                expr = f"gen9_half({expr})"
            expressions.append(expr)
        if dst["reg"]["rn"] == "null":
            require(op == "cmp", "Null destination")
            return
        pos, unit = position(dst)
        for j, expr in enumerate(expressions):
            name = self.store(pos+unit*j, unit*(8 if es == 8 else 1), expr,
                              "bool" if op == "cmp" else "float")
            if cond and op not in ("cmp", "sel"):
                self.flags[flag_id] = f"({name} {cond} 0.0f)"

    def specialize_samples(self):
        # Each temporary is assigned once. Follow dependencies from render
        # target writes and sampler coordinates, including inlined flag tests.
        for name, expr in reversed(self.expressions):
            if name in self.live:
                self.live.update(re.findall(r"\bt[0-9]+\b", expr))
        for index, args, outputs in self.samples:
            mask = sum(1 << i for i, t in enumerate(outputs) if t in self.live)
            if mask != 15:
                self.lines[index] = f"    gen9_sample_mask({args}, {mask}u);"

    def translate(self, data, name):
        ops = [e for e in data["elems"] if e["kind"] == "I"]
        require(data["version"] == "2.0" and "EOT" in ops[-1].get("opts", ()), "Incomplete IGA output")
        for op in ops:
            self.instruction(op)
        if self.samples:
            self.specialize_samples()
        required = 15 if self.pixel else 0xf0
        require(self.writes & required == required, "Missing shader result")
        return (f"static void {name}(const float *p, const float *v, const BxtTexture *images, "
                "float *out)\n{\n"+"\n".join(self.lines)+"\n}\n")


def generate(iga, destination):
    catalog = {}
    for group, number, _, _, binary in sources():
        for ps, code in kernels(binary):
            catalog.setdefault((ps, code), []).append([group, number])
    entries, failures, report = [], Counter(), {}
    with tempfile.TemporaryDirectory(prefix="j285-eu-") as work, destination.open("w") as out:
        path = Path(work)/"kernel.krn9"
        for (ps, code), origins in catalog.items():
            digest = hashlib.sha256(code).hexdigest()
            name = "eu_" + digest[:20]
            path.write_bytes(code)
            shader = Shader(ps)
            report[digest] = dict(pixel=ps, size=len(code), origins=origins)
            try:
                raw = subprocess.check_output([iga, "-d", "-p=9", "-Xprint-json", path], timeout=10)
                text = shader.translate(json.loads(raw), name)
            except (KeyError, ValueError, subprocess.CalledProcessError) as err:
                failures[str(err)] += 1
                report[digest]["reason"] = str(err)
                continue
            out.write(text)
            payload = "".join(f"\\x{b:02x}" for b in code)
            entries.append(f"    {{ {int(ps)}, {len(code)}, 0x{zlib.crc32(code):08x}u, "
                           f"{shader.samplers}, {shader.scalar_end}, {shader.vectors}ULL, "
                           f"{shader.writes}u, \"{payload}\", {name} }},\n")
        require(entries, "No shader could be translated")
        out.write("static const BxtKernel gen9_catalog[] = {\n"+"".join(entries)+"};\n")
    destination.with_suffix(".json").write_text(json.dumps(report, indent=2)+"\n")
    print(f"Translated {len(entries)}/{len(catalog)} distinct Gen9 kernels")
    for reason, count in failures.most_common():
        print(f"Rejected {count} kernels with {reason}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--iga", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    generate(args.iga.resolve(strict=True), args.output)
