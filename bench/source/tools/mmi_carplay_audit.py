"""Read CarPlay display routing from extracted MHI3 TFFS images, offline."""
import argparse
import json
import re
from pathlib import Path, PurePosixPath

from kaitaistruct import KaitaiStream
from tffsmount.interface import TFFS


def read_files(image, paths):
    with image.open("rb") as stream:
        fs = TFFS(KaitaiStream(stream))
        for path in paths:
            entry = fs.get_dir_entry_from_path(PurePosixPath(path))
            if entry is None or not entry.type.is_regular:
                raise FileNotFoundError(f"{image}: {path}")
            yield fs.read_file(entry)


def config(data):
    # The stock files have hash-prefixed metadata and inline // comments.
    clean = re.sub(r'(?m)"(?:[^"\\]|\\.)*"|#.*|//.*',
                   lambda m: m[0] if m[0].startswith('"') else '', data.decode())
    return json.loads(clean)


def audit(folder, suffix=""):
    manager, = read_files(folder / f"ivi_root{suffix}.img", ["etc/eso/displaymanager.json"])
    display = config(manager)["default"]
    dio, airplay, receiver = read_files(folder / f"opt_ivi{suffix}.img", [
        "smartphone_integration/etc/dio_manager.json",
        "smartphone_integration/lib/libairplay.so",
        "smartphone_integration/bin/dio_manager",
    ])
    apple = config(dio)
    route = apple["screen"]["esogfx"]
    # Route metadata and the additional video stream are independent.
    # Leave an absent setting as null rather than interpreting it as disabled.
    guidance = apple.get("iap2", {}).get("modules", {}).get("routeGuidance", {})
    surfaces = display["displayables"]
    return {
        "alt_screen_configured": apple.get("enabledFeatures", {}).get("altScreen"),
        "route_guidance_enabled": guidance.get("enabled"),
        "maneuver_capacity": {
            target: guidance.get("routeGuidanceDisplayComponent" + target, {}).get("MaxGuidanceManeuverStorageCapacity")
            for target in ("IC", "HUD")
        },
        "screen_sections": [k for k in apple if re.search("screen|display|cluster", k, re.I)],
        "route": {k: route[k] for k in ("display", "displayable", "displayableID", "layer")},
        "surface_name_matches": surfaces.get(str(route["displayableID"])) == route["displayable"],
        "cluster_displays": [d["name"] for d in display["displays"] if "Cluster" in d["name"]],
        "cluster_surfaces": {k: v for k, v in surfaces.items() if "Cluster" in v},
        "literal_counts_only": {
            name: {s: data.lower().count(s.encode()) for s in ("altscreen", "mainscreen", "cluster")}
            for name, data in [("libairplay.so", airplay), ("dio_manager", receiver)]
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("images", type=Path, help="Directory with ivi_root.img and opt_ivi.img")
    parser.add_argument("--compare-p4398", action="store_true",
                        help="Also inspect ivi_root_p4398.img and opt_ivi_p4398.img in the same folder")
    args = parser.parse_args()
    result = audit(args.images)
    if args.compare_p4398:
        result = {"P3853": result, "P4398": audit(args.images, "_p4398")}
    print(json.dumps(result, indent=2))
