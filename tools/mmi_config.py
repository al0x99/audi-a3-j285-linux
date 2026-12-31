"""Summarise an Audi MIB3 manifest and navigation settings from local text files."""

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


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--manifest", type=Path, help="main.mnf from the same package")
    parser.add_argument("--carplay", type=Path, help="dio_manager.json")
    parser.add_argument("--android-auto", type=Path, help="gal.json")
    args = parser.parse_args()
    result = {}
    for key, reader in (("manifest", manifest), ("carplay", carplay), ("android_auto", android_auto)):
        path = getattr(args, key)
        if path is not None:
            try:
                result[key] = reader(read_config(path))
            except (OSError, TypeError, ValueError, RecursionError):
                parser.error(f"Cannot read --{key.replace('_', '-')}. Check the file and its format.")
    if not result:
        parser.error("Choose at least one local file.")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
