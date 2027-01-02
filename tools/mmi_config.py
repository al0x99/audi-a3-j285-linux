"""Read or compare Audi MIB3 manifests and navigation settings from local text files."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

# Preserve quoted strings, including URLs and literal comment markers.
TOKENS = re.compile(r'"(?:[^"\\]|\\.)*"|#[^\r\n]*|//[^\r\n]*|/\*[\s\S]*?\*/')
TRAIN = re.compile(r"(?:MHI3|MPR3)_[A-Z]{2}_AU(?:ASUV)?_[PK]\d{4}", re.ASCII)
PPID = re.compile(r"[0-9A-Fa-f]{8,32}|[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}", re.ASCII)
BUILD_ID = re.compile(r"[A-Za-z0-9._-]{1,64}", re.ASCII)
PRINTABLE_LABEL = re.compile(r"[\x20-\x7e]{1,64}", re.ASCII)
COMPONENTS = ("MMX3", "HmiRes", "SpeechApp", "SpeechResources-EUROW-AU", "SpeechResources-NAR-AU")
ROUTE_GUIDANCE_LIMITS = (
    ("max_current_road_name_length", "MaxCurrentRoadNameLength"),
    ("max_after_maneuver_road_name_length", "MaxAfterManeuverRoadNameLength"),
    ("max_destination_name_length", "MaxDestinationNameLength"),
    ("max_maneuver_description_length", "MaxManeuverDescriptionLength"),
    ("max_lane_guidance_description_length", "MaxLaneGuidanceDescriptionLength"),
    ("max_lane_guidance_storage_capacity", "MaxLaneGuidanceStorageCapacity"),
)
TBT_SURFACES = {
    "native_turn_by_turn": "Displayable_Native_TurnByTurn",
    "native_turn_by_turn_annot": "Displayable_Native_TurnByTurn_Annot",
    "native_turn_by_turn_hud": "Displayable_Native_TurnByTurn_HUD",
}
DISPLAYS = {
    "driver": "Driver_Display",
    "cluster": "Cluster_Display",
    "cluster_subframe": "Cluster_Display_Subframe",
    "cluster_most": "Virtual_Display_Cluster_MOST",
    "cluster_ethernet": "Virtual_Display_Cluster_ETH",
    "hud_most": "Virtual_Display_HUD_MOST",
    "hud_ethernet": "Virtual_Display_HUD_ETH",
}
SURFACES = {
    # Both files use this spelling.
    "phone_video": "Displayable_External_Smarthphone",
    "cluster_map": "Displayable_Cluster_Map",
    "cluster_guidance": "Displayable_Guidance_Cluster",
    "cluster_map_guidance": "Displayable_Cluster_Map_Route_Guidance",
    "native_cluster_map_guidance": "Displayable_Cluster_Map_Route_Guidance_Native",
}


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


def component_versions(obj):
    includes = field(obj, "Includes", list)
    versions = {}
    for item in includes or []:
        name = field(item, "PackageName", str)
        if not name:
            raise ValueError("Missing component name")
        if name not in COMPONENTS:
            continue
        value = field(item, "PackageVersion", str)
        if name in versions or not re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,8}){2}", value or ""):
            raise ValueError("Duplicate component or unrecognised version")
        versions[name] = value
    return {name: versions.get(name) for name in COMPONENTS}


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


def validated_text(obj, dotted_path, pattern):
    value = field(obj, dotted_path, str)
    if value is not None and (not value.strip() or not pattern.fullmatch(value)):
        raise ValueError("Invalid text field")
    return value


def extdev(obj):
    ppid = validated_text(obj, "iAP2.accessoryIdentification.productPlanUUID", PPID)
    fw = validated_text(obj, "iAP2.accessoryIdentification.firmwareVersion", BUILD_ID)
    head_unit = {
        "make": validated_text(obj, "androidAuto.headUnitInfo.head_unit_make", PRINTABLE_LABEL),
        "model": validated_text(obj, "androidAuto.headUnitInfo.head_unit_model", PRINTABLE_LABEL),
        "software_build": validated_text(obj, "androidAuto.headUnitInfo.head_unit_software_build", BUILD_ID),
        "display_name": validated_text(obj, "androidAuto.headUnitInfo.displayName", PRINTABLE_LABEL),
    }
    if ppid is None and fw is None and all(v is None for v in head_unit.values()):
        raise ValueError("Unrecognised extdevconfig")
    return {
        "product_plan_uuid": ppid,
        "firmware_version": fw,
        "head_unit_info": head_unit,
    }


def route_guidance_details(obj):
    route = "iap2.modules.routeGuidance"
    return {
        name: {
            out_key: field(obj, f"{route}.routeGuidanceDisplayComponent{suffix}.{json_key}", int)
            for out_key, json_key in ROUTE_GUIDANCE_LIMITS
        }
        for name, suffix in (("cluster", "IC"), ("hud", "HUD"))
    }


def display_manager(obj, include_tbt=False):
    displays = field(obj, "default.displays", list)
    surfaces = field(obj, "default.displayables", dict)
    if not displays or not surfaces:
        raise ValueError("Missing display tables")

    # Different variants can repeat a display. Its ID is independent of the surface IDs.
    screens: dict[str, int] = {}
    for row in displays:
        name, number = field(row, "name", str), field(row, "id", int)
        if not name or number is None or screens.get(name, number) != number:
            raise ValueError("Missing or conflicting display")
        screens[name] = number
    if len(set(screens.values())) != len(screens):
        raise ValueError("Ambiguous display ID")
    ids = {}
    for code, name in surfaces.items():
        if not isinstance(name, str) or not name:
            raise ValueError("Invalid surface name")
        if code == "-1" and name == "Displayable_Invalid":
            continue
        if not re.fullmatch(r"0|[1-9][0-9]{0,4}", code) or int(code) > 65535 or name in ids:
            raise ValueError("Invalid or ambiguous surface")
        ids[name] = int(code)
    if not any(n in screens for n in DISPLAYS.values()) or not any(n in ids for n in SURFACES.values()):
        raise ValueError("Unrecognised display tables")
    surface_map = {**SURFACES, **TBT_SURFACES} if include_tbt else SURFACES
    return {
        "display_ids": {key: screens.get(name) for key, name in DISPLAYS.items()},
        "surface_ids": {key: ids.get(name) for key, name in surface_map.items()},
    }


def layers(obj):
    groups = {key: field(obj, f"displays.{name}.0", list) for key, name in DISPLAYS.items()}
    if all(group is None for group in groups.values()):
        raise ValueError("Missing layer lists")
    for group in groups.values():
        if group is not None and not all(isinstance(item, str) and item for item in group):
            raise ValueError("Invalid layer list")

    def contains(key, name):
        group = groups[key]
        return None if group is None else name in group

    return {
        "driver_media_base": contains("driver", "Layer_Media_Base"),
        "guidance": {key: contains(key, "Layer_Map_Route_Guidance") for key in groups},
        "native_guidance": {key: contains(key, "Layer_Map_Route_Guidance_Native") for key in groups},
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
    parser.add_argument("--components", action="store_true",
                        help="Read MMX3, HmiRes and speech versions from each --manifest file.")
    parser.add_argument("--route-guidance-details", action="store_true",
                        help="Include cluster and HUD routeGuidance string-length limits from each --carplay file.")
    parser.add_argument("--tbt-surfaces", action="store_true",
                        help="Include Displayable_Native_TurnByTurn* IDs from each --display-manager file.")
    readers = (
        ("manifest", manifest, "main.mnf"),
        ("carplay", carplay, "dio_manager.json"),
        ("android_auto", android_auto, "gal.json"),
        ("extdev", extdev, "extdevconfig.json (iAP2 ProductPlanUUID and Android Auto headUnitInfo)"),
        ("display_manager", display_manager, "displaymanager.json (display and surface IDs)"),
        ("layers", layers, "layerconfig.json (layer lists in group 0)"),
    )
    for key, _, name in readers:
        parser.add_argument("--" + key.replace("_", "-"), type=Path, action="extend",
                            nargs="+", metavar="FILE", help=name)
    args = parser.parse_args()
    if args.package_version and not args.manifest:
        parser.error("--package-version requires --manifest.")
    if args.components and not args.manifest:
        parser.error("--components requires --manifest.")
    if args.route_guidance_details and not args.carplay:
        parser.error("--route-guidance-details requires --carplay.")
    if args.tbt_surfaces and not args.display_manager:
        parser.error("--tbt-surfaces requires --display-manager.")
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
                section = (display_manager(config, include_tbt=args.tbt_surfaces)
                           if key == "display_manager" else reader(config))
                if key == "manifest":
                    if args.package_version:
                        section["package_version"] = package_version(config)
                    if args.components:
                        section["components"] = component_versions(config)
                if key == "carplay":
                    if args.route_guidance_details:
                        section["route_guidance_details"] = route_guidance_details(config)
                    if args.display_manager or args.layers:
                        for attr, expected in (("display", "Driver_Display"), ("layer", "Layer_Media_Base")):
                            value = field(config, "screen.esogfx." + attr, str)
                            if value == "":
                                raise ValueError("Empty CarPlay destination")
                            section["uses_" + expected.lower()] = None if value is None else value == expected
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
