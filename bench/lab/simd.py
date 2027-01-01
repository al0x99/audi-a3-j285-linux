"""Generate a private 8-lane counterpart of the pinned K29 pixel shader table.

The original bytecode match in gen9_kernel is still required. An empty table
slot always means scalar execution. No shader code or image goes into Git.
"""
import argparse
from pathlib import Path
import re

if __package__:
    from . import cache
else:
    import cache


_VALUE = re.compile(r"\b(?:0x[0-9a-f]+\.[0-9a-f]+p[+-]\d+f|[01]\.0f|p\[\d+\])")
_SELECT = re.compile(r"\((\((?:[^()]|\([^()]*\))*\)|t\d+) \? ([^?:]+) : ([^()]+)\)")
_SAMPLE = re.compile(r"    gen9_sample(_mask)?\((images \+ [01], t\d+, t\d+, tex\d+)(?:, (\d+u))?\);")
_OPS = {
    "fmaf": "_mm256_fmadd_ps",
    "gen9_half": "lab_half8",
    "gen9_saturate": "lab_saturate8",
    "fabsf": "lab_abs8",
    "floorf": "_mm256_floor_ps",
    "ceilf": "_mm256_ceil_ps",
}
_CALL = re.compile(r"(\w+)\(")


def expression(expr: str) -> str:
    """Translate the straight-line K29 grammar after validating the whole input."""
    expr = _CALL.sub(lambda m: _OPS[m[1]] + "(", expr)
    if "?" in expr:
        # A true comparison is an all-ones vector, including saved bools.
        expr, n = _SELECT.subn(r"_mm256_blendv_ps(\3, \2, (__m256)\1)", expr)
        cache.require(n == 1 and "?" not in expr, "Unexpected conditional")
    expr = _VALUE.sub(lambda m: "_mm256_set1_ps(" + m[0] + ")", expr)
    expr = expr.replace("v[2]", "wb").replace("v[3]", "wc")
    cache.require("v[" not in expr, "Unexpected pixel payload")
    return expr


def body(lines: list[str]) -> list[str]:
    result = []
    for line in lines:
        if m := cache.STORE.fullmatch(line):
            rhs = expression(m[2])
            if line.startswith("    const bool"):
                rhs = "(__m256)" + rhs
            result.append(f"    const __m256 {m[1]} G_GNUC_UNUSED = {rhs};")
        elif m := _SAMPLE.fullmatch(line):
            cache.require(bool(m[1]) == bool(m[3]), "Sampler mask mismatch")
            result.append(f"    lab_sample8({m[2]}, {m[3] or '15u'});")
        elif re.fullmatch(r"    float tex\d+\[4\];", line):
            result.append(line.replace("float", "__m256"))
        elif cache.OUTPUT.fullmatch(line):
            result.append(line)
        else:
            raise ValueError("Unsupported K29 statement")
    return result


def generate(data: bytes) -> bytes:
    cache.verify("K29", data, cache.K29)
    code, _, catalog = data.decode("ascii").partition("static const BxtKernel gen9_catalog[]")
    entries = cache.ENTRY.findall(catalog)
    blocks = code.split("}\n")
    cache.require(blocks.pop() == "" and len(entries) == len(blocks) == 274, "Invalid kernel table")
    functions, table = [], []
    for idx, (block, (stage, writes, name)) in enumerate(zip(blocks, entries, strict=True)):
        if stage != "1" or "powf(" in block:
            continue
        signature, brace, *lines = block.splitlines()
        cache.require(signature.startswith(f"static void {name}(") and brace == "{" and writes == "15",
                      "Invalid pixel stage")
        functions.extend([f"static void lab8_{name}(const float *p, __m256 wb, __m256 wc,",
                          "                               const BxtTexture *images, __m256 *out)",
                          "{", *body(lines), "}"])
        table.append(f"    [{idx}] = lab8_{name},")
    cache.require(len(table) == 165, "Unexpected SIMD kernel coverage")
    return ("\n".join([*functions, "static const LabPixel8 lab_pixel8[G_N_ELEMENTS(gen9_catalog)] = {",
                       *table, "};", ""])).encode("ascii")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("cache", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    result = generate(args.cache.read_bytes())
    with args.output.open("xb") as out:
        out.write(result)
