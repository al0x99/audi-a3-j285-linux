"""Read or compare Audi MIB3 manifests and navigation settings from local text files."""

import argparse
import json
import re
from pathlib import Path

# Preserve quoted strings, including URLs and literal comment markers.
TOKENS = re.compile(r'"(?:[^"\\]|\\.)*"|#[^\r\n]*|//[^\r\n]*|/\*[\s\S]*?\*/')
TRAIN = re.compile(r"(?:MHI3|MPR3)_[A-Z]{2}_AU(?:ASUV)?_[PK]\d{4}", re.ASCII)


def unique_keys(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("Duplicate key")
        result[key] = value
    return result


def invalid_number(_):
    raise ValueError("Non-finite number")


def read_config(path):
    if not path.is_file():
        raise ValueError("Expected a regular file")
    with path.open("rb") as stream:
        raw = stream.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError("Input exceeds 1 MiB")
    text = TOKENS.sub(lambda match: match[0] if match[0][0] == '"' else " ", raw.decode("utf-8-sig"))
    return json.loads(text, object_pairs_hook=unique_keys, parse_constant=invalid_number)


def field(obj, dotted_path, expected):
    for key in dotted_path.split("."):
        if not isinstance(obj, dict):
            raise TypeError("Expected a nested object")
        if key not in obj:
            return None
        obj = obj[key]
    if type(obj) is not expected:
        raise TypeError("Unexpected value type")
    if expected is int and not 0 <= obj <= 65535:
        raise ValueError("Out of range")
    return obj


def manifest(obj):
    train = field(obj, "Release", str)
    mu = field(obj, "MUVersion", str)
    if not TRAIN.fullmatch(train or "") or not re.fullmatch(r"[0-9]{4}", mu or ""):
        raise ValueError("Unrecognised release")
    if obj.get("PackageName", train) != train:
        raise ValueError("Inconsistent package name")
    return {"train": train, "mu_version": mu}


def package_version(obj):
    value = field(obj, "PackageVersion", str)
    if value is not None and not re.fullmatch(r"[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,6}", value):
        raise ValueError("Unrecognised package version")
    return value


def carplay(obj):
    route = "iap2.modules.routeGuidance"
    surface = field(obj, "screen.esogfx.displayableID", int)
    if surface is None:
        raise ValueError("Missing video surface")
    return {
        "video_surface": surface,
        "alternate_screen": field(obj, "enabledFeatures.altScreen", bool),
        "route_guidance": field(obj, route + ".enabled", bool),
        "maneuver_capacity": {
            name: field(obj, route + ".routeGuidanceDisplayComponent" + suffix
                        + ".MaxGuidanceManeuverStorageCapacity", int)
            for name, suffix in (("cluster", "IC"), ("hud", "HUD"))
        },
    }


def android_auto(obj):
    surface = field(obj, "video.sink.renderer.displayableID", int)
    if surface is None:
        raise ValueError("Missing video surface")
    return {
        "video_surface": surface,
        "navigation_status": field(obj, "navigation.isNavigationStatusServiceSupported", bool),
    }


def fields(section, prefix=""):
    for key, value in section.items():
        name = prefix + key
        if isinstance(value, dict):
            yield from fields(value, name + ".")
        else:
            yield name, value


def compare(before, after):
    changed = {}
    unchanged = {}
    unspecified = []
    current = dict(fields(after))
    for name, old in fields(before):
        new = current[name]
        if old != new:
            changed[name] = {"before": old, "after": new}
        elif old is None:
            unspecified.append(name)
        else:
            unchanged[name] = old
    return {"changed": changed, "unchanged": unchanged, "unspecified": unspecified}


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--compare", action="store_true",
                        help="Give two files per option, before then after, to compare selected fields.")
    parser.add_argument("--package-version", action="store_true",
                        help="Include the numeric PackageVersion from each --manifest file.")
    readers = (
        ("manifest", manifest, "main.mnf"),
        ("carplay", carplay, "dio_manager.json"),
        ("android_auto", android_auto, "gal.json"),
    )
    for key, _, name in readers:
        parser.add_argument("--" + key.replace("_", "-"), type=Path, action="extend",
                            nargs="+", metavar="FILE", help=name)
    args = parser.parse_args()
    if args.package_version and not args.manifest:
        parser.error("--package-version requires --manifest.")
    reports: list[dict[str, object]] = [{}, {}] if args.compare else [{}]
    for key, reader, _ in readers:
        paths = getattr(args, key)
        if paths is None:
            continue
        option = "--" + key.replace("_", "-")
        if len(paths) != len(reports):
            expected = "two files in comparison mode" if args.compare else "one file without --compare"
            parser.error(f"{option} expects {expected}.")
        for index, path in enumerate(paths):
            try:
                config = read_config(path)
                section = reader(config)
                if key == "manifest" and args.package_version:
                    section["package_version"] = package_version(config)
                reports[index][key] = section
            except (OSError, TypeError, ValueError, RecursionError):
                side = (" (before)", " (after)")[index] if args.compare else ""
                parser.error(f"Cannot read {option}{side}. Check the file and its format.")
    if not reports[0]:
        parser.error("Choose at least one local file.")
    result = compare(*reports) if args.compare else reports[0]
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
