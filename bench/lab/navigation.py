r"""Audit saved P3853 navigation evidence offline. JSON to stdout, no raw replies.

From the Linux bench root, on the assigned CPU:
  PY=.local-mmi/linux/venv/bin/python P=.local-mmi/linux/p
  "$PY" -B lab/navigation.py "$P"/{A001,A003,A004,A005,A081,A087} --summary
  "$PY" -B lab/navigation.py --d31 "$P"/{A087,A088} --image .local-mmi/paired/radio.cpio \
    --maps .local-mmi/maps --maps source/.local-mmi/maps
  "$PY" -B lab/navigation.py "$P"/A002             # no service evidence, exit 1

Normally only closed A boots and closed L runs are accepted. --d31 reads only
the two frozen prefixes documented in D31-radio.md and the t390/t480 details.
--image and --maps require the bench source/tools modules on the Python path
(automatic in a full checkout). Exit 0 means the audit found observations,
never a P5 pass. Exit 2 means invalid input. No requests or map installation.
"""
import argparse
from collections import Counter
import hashlib
import io
import json
import mmap
import os
from pathlib import Path
import re
import sys
import zipfile

if __package__:
    from . import overlay, registration as reg, retention
else:
    import overlay
    import registration as reg
    import retention


# Exact service and resource names from P3853 rudi.json and product-all.jar.
SERVICES = ("/gnss", "/navi", "/map", "/navicluster", "/navsearch", "/guidancefocus", "/mcpdisplaymanager")
GNSS = ("/gnss/gnssModules", "/gnss/locations", "/gnss/svStatusInfos")
POSITION = ("/navi/carpositioninfos", "/map/positioninfos")
APP = "/navi/appstates"
TARGETS = (*GNSS, *POSITION, APP, "/map/renderers", "/map/viewinfos",
           "/navicluster/navi", "/navsearch/searches", "/guidancefocus/owners")
CONTROLS = ("/mcpdisplaymanager/", "/ui/displays", "/radio/stations")
# Read exactly these bytes. A later append cannot change the comparison.
# Each entry pins services.jsonl, mmi.log and the digest of t390 + t480 in order.
D31 = {
    "A087": ((22611, "ee1345fb3e30205dcae1c9f4c1895b5860464c095e0972b7d56ca8d341c744ed"),
             (3200, "be5ad54c3b6ddcd61a00d7978daffde29a9c5c622c692bcd34ad9af07118b89b"),
             "2dbe506087ed466a8f588e23639d4e14b4e51e894250e01aa325722ac655a220"),
    "A088": ((25617, "a962eb31f6d4ce1e391540133f37a241b4cf7e7d32eb649939f23317483f2c45"),
             (3269, "ceeeb39c4abddbf201bdbc4b1bfd4e5974850cc947b3c63edcac735e424a2c0c"),
             "7809afab029ccb8389e523d91b78683ccfa3a7b02ec70c7087102300ccb91b67"),
}


class InvalidEvidence(ValueError):
    """Only fixed messages may be printed. Input values and paths stay private."""


def require(condition, message):
    if not condition:
        raise InvalidEvidence(message)


def read(path, prefix=None):
    with retention.reader(path) as source:
        if prefix is None:
            return source.read()
        size, digest = prefix
        data = os.pread(source.fileno(), size, 0)
        require(hashlib.sha256(data).hexdigest() == digest, "D31 prefix differs from the saved evidence")
        return data


def load(path):
    return json.loads(read(path))


def ordered(*stamps):
    return all(reg.count(t) is not None for t in stamps) and all(a <= b for a, b in zip(stamps, stamps[1:]))


def boot_evidence(root, d31):
    """Return full-list probes, D3 summaries and console bytes as distinct sources."""
    boot = root.name
    if d31:
        require(boot in D31, "D31 only covers A087 and A088")
        raw = [read(root / f"services-detail-t{t}.json") for t in (390, 480)]
        require(hashlib.sha256(b"".join(raw)).hexdigest() == D31[boot][2], "D31 snapshots changed")
        details = [json.loads(data) for data in raw]
        first, last = (d["observation"] for d in details)
        origin = first["start_us"] - first["elapsed_us"]
        # A local bound for probe_time, without opening a running supervisor's status.
        status = dict(boot=boot, birth=first["birth"], started_us=origin, host_us=last["end_us"])
        history = read(root / "services.jsonl", D31[boot][0])
        log = read(root / "mmi.log", D31[boot][1])
        limit = origin + 480_000_000
    else:
        status = load(root / "status.json")
        require(status.get("boot") == boot and status.get("phase") == "closed"
                and ordered(status.get("started_us"), status.get("host_us")), "Expected a matching closed ARM boot")
        metadata = load(root / "boot.json")
        require(metadata.get("boot") == boot and metadata.get("supervisor") == status.get("supervisor")
                and ordered(metadata.get("started_us"), status["started_us"]), "Unrelated boot metadata")
        limit = status["host_us"]
        history = read(root / "services.jsonl") if (root / "services.jsonl").exists() else b""
        log = read(root / "mmi.log") if (root / "mmi.log").exists() else b""
        details = [load(path) for path in sorted(root.glob("services-detail*.json"))]

    require(not history or history.endswith(b"\n"), "Truncated supervisor history")
    rows = [json.loads(line) for line in history.splitlines()]
    previous = status["started_us"]
    for row in rows:
        require(ordered(previous, row["start_us"], row["host_us"], limit), "Unordered supervisor history")
        previous = row["host_us"]
    if not d31:
        require((previous if rows else None) == status.get("checked_us"), "Missing final supervisor sample")
    intervals = [reg.probe_time("D3", row, status)["interval_s"] for row in details]
    info = dict(boot=boot, scope="D31_prefix" if d31 else "closed_boot",
                detail_intervals_s=sorted(x for x in intervals if x is not None), untimed_details=intervals.count(None))
    if not d31:
        # Keep early, independent manual lists out of the supervisor denominator.
        extra = [reg.manual(load(path)) for path in sorted(root.glob("manual-*.json"))]
        if (root / "probe-isolated.json").exists():
            extra.append(load(root / "probe-isolated.json"))
        if extra:
            info["additional_registries"] = registry_counts(extra)
            info["additional_checks"] = resources(extra, [])["checks"]
    return info, rows, details, log


def run_evidence(root):
    """Early standalone RUDI captures or the saved attachment, never the active ARM."""
    if root.name == "L001":
        # This capture predates experiment.json and the normal run close record.
        raw, log = read(root / "rudi.json"), read(root / "media.log")
        digests = ("774a8a741552f4d2a157e9a26a8890067016db1342deef35616a5b672e770ba2",
                   "8bbb24ca0227571c752db92f4698cb2bc21c4e609916ad8e8729bc8165268760")
        require(tuple(hashlib.sha256(b).hexdigest() for b in (raw, log)) == digests, "Unrecognized legacy capture")
        return dict(scope="legacy_snapshot"), [json.loads(raw)], [], log

    retention.check_run(root)
    args = load(root / "experiment.json")["args"]
    require(args["name"] == root.name, "Run identifier mismatch")
    log = read(root / "mmi.log") if (root / "mmi.log").exists() else b""
    if not (root / "arm.json").exists():
        rows = [load(p) for p in sorted(root.glob("rudi-*.json"))]
        return dict(scope="standalone_snapshots"), rows, [], log

    arm = load(root / "arm.json")
    boot, status = arm["boot"], arm["status"]
    require(re.fullmatch(r"A[0-9]{3,5}", boot) and boot == status["boot"] == args["attach"],
            "Mismatched attachment")
    rows = arm["confirmations"]
    require(len(rows) == 3 and rows[-1] == arm["check"], "Incomplete attachment confirmations")
    previous = status["started_us"]
    for row in rows:
        require(ordered(previous, row["start_us"], row["host_us"], arm["attached_us"]),
                "Unordered attachment confirmations")
        previous = row["host_us"]
    if log:
        meta = load(root / "mmi-log.json")
        require(meta["boot"] == boot and meta["sha256"] == hashlib.sha256(log).hexdigest(),
                "Unrelated ARM console copy")
    return dict(boot=boot, scope="pre_launch_attachment"), rows, [], log


def registry_counts(rows):
    """Only explicit path lists can establish a service was not seen in a sample."""
    lists = [paths for row in rows if (paths := reg.paths(row)) is not None]
    reads = sum(len(row.get("checks", {})) for row in rows if not row.get("error"))
    seen = {service: sum(service in paths for paths in lists) for service in SERVICES}
    return dict(attempts=len(rows), observed=len(lists), unavailable=len(rows) - len(lists),
                empty_lists=sum(not paths for paths in lists), resource_checks=reads,
                peak=max(map(len, lists), default=None), published=seen if lists else None,
                not_seen=[key for key, n in seen.items() if not n] if any(lists) else None)


def detail_registry_ok(row):
    registry = row["registry"]
    return (registry.get("tested") is True and type(registry.get("status")) is int
            and registry["status"] == 200 and reg.count(registry.get("items")) is not None)


def detail_flags(details):
    """D3 keeps the count and selected per-service flags, never the full registry."""
    flags = {}
    for service in SERVICES:
        samples = Counter()
        for row in details:
            values = [chk.get("registered") for key, chk in row["checks"].items()
                      if key.rpartition("/")[0] == service]
            if detail_registry_ok(row) and values and all(type(v) is bool and v == values[0] for v in values):
                samples["seen" if values[0] else "not_seen"] += 1
        if samples:
            flags[service] = samples
    return flags


def outcome(key, check, checks, registered):
    """Classify a saved summary without reconstructing a body or guessing a state."""
    code, items = check.get("status"), reg.count(check.get("items"))
    content = check.get("content")
    if check.get("tested") is False:
        require(code is None, "A skipped operation has a response")
        return "privacy_excluded" if check.get("reason") == "location_data" else "not_run"
    if code is None:
        return "timeout" if "timeout" in (check.get("error"), check.get("reason")) else "no_reply"
    require(type(code) is int and 100 <= code <= 599, "Bad response status")
    if code != 200:
        return "non_200"
    if (check.get("error") or check.get("reason") or content == "unexpected" or (content == "empty" and items != 0)
            or (content == "nonempty" and not items) or (check.get("items") is not None and items is None)):
        return "inconsistent"
    if items == 0:
        return "empty_placeholder"
    if items is None or content in ("status_only", "count_only", "unobserved"):
        return "status_or_count_only"
    if key == APP and "declared_states" in check:
        states = reg.count(check["declared_states"])
        if states is None or states > items:
            return "inconsistent"
        return "state_value_not_saved" if states else "missing_state_placeholder"
    if key == reg.STATIONS:
        tuner = checks.get(reg.TUNERS, {})
        if (registered and tuner.get("tested", True) is True and not tuner.get("error")
                and tuner.get("registered", True) is True and type(tuner.get("status")) is int
                and reg.radio(checks, registered)["usable"] is True):
            return "lab_fm_catalog"
    elif key in CONTROLS and content == "nonempty":
        if check.get("usable") is True and registered:
            return "directory_valid" if key.endswith("/") else "main_display_ready"
        if check.get("usable") is False:
            return "not_ready"
    return "nonempty_unverified"


def resources(rows, details):
    records, tested, codes, results = Counter(), Counter(), {}, {}
    detail_results = {}
    for index, row in enumerate((*rows, *details)):
        detail = index >= len(rows)
        if row.get("error"):
            continue
        paths = reg.paths(row)
        checks = row.get("checks", {})
        for key in (*TARGETS, *CONTROLS):
            if key not in checks:
                continue
            check = checks[key]
            require(isinstance(check, dict) and type(check.get("tested", None if detail else True)) is bool,
                    "Invalid resource summary")
            service = key.rpartition("/")[0]
            registered = (detail_registry_ok(row) and check.get("registered") is True if detail
                          else paths is not None and service in paths)
            state = outcome(key, check, checks, registered)
            records[key] += 1
            tested[key] += check.get("tested", True)
            if check.get("status") is not None:
                codes.setdefault(key, Counter())[str(check["status"])] += 1
            results.setdefault(key, Counter())[state] += 1
            if detail:
                detail_results.setdefault(key, Counter())[state] += 1
    summary = {k: dict(records=records[k], tested=tested[k], codes=codes.get(k, {}), outcomes=results[k])
               for k in records}
    for key, values in detail_results.items():
        if sum(values.values()) < records[key]:
            summary[key]["detail_outcomes"] = values
    return dict(checks=summary, no_check_recorded=[k for k in TARGETS if k not in records],
                gnss_reads=sum(tested[key] for key in GNSS), position_reads=sum(tested[key] for key in POSITION))


def console(data, prefix):
    """D5 n[4] and kp[1] are process states. Samples 12..15 deliberately skip procfs."""
    text = data.decode("utf-8", errors="replace")
    lines = text.splitlines()
    result = dict(pidof=Counter(line.split()[-1] for line in lines if line in (
        "Process esoposprovider running", "Process esoposprovider stopped")),
        root_nonempty_marker="NavDB ROOT present" in lines,
        root_missing_marker="NavDB ROOT missing" in lines,
        root_open_marker="HERE opened ROOT.NDS" in lines,
        here_init_failure=any(re.fullmatch(r"HERE failed to reach FULLY_INITIALIZED at line [0-9]+", line)
                              for line in lines),
        invalid_device_marker="IVI positioning reported invalid GNSS device" in lines,
        dsi_connected=[name for name in ("DSINavigation", "DSINavSystem", "DSIMapViewerControl")
                       if any(re.fullmatch(rf"DSI {name},[0-9]+ CONNECTED", line) for line in lines)])
    trace = "1" if re.search(r"^D5v1 R .* trace=1 ", text, re.MULTILINE) else "0"
    record = reg.d5_report(text, trace)
    result["d5"] = record["status"]
    if not prefix and record["status"] not in ("observed", "legacy_no_radio_records"):
        return result

    # D31 ends before the D5 footer. Its digest pins the individual complete S lines.
    nav, provider, positioning = Counter(), Counter(), Counter()
    states = ("AS_UNDEFINED", "AS_INITIALIZING", "AS_INITIALIZED", "AS_RUNNING", "AS_STOPPED")
    log_only = 0
    for line in lines:
        if not line.startswith("D5v1 S "):
            continue
        fields = line.removeprefix("D5v1 S ")
        require(re.fullmatch(reg.D5_RECORD["S"], fields, re.ASCII), "Invalid D5 process sample")
        sample = dict(pair.split("=") for pair in fields.split())
        if int(sample["i"]) < 12:
            nav[sample["n"][4]] += 1
            provider[sample["kp"][1]] += 1
        else:
            log_only += 1
        if sample["sm"] != "?" and sample["sm"][1] != "-":
            positioning[states[int(sample["sm"][1])]] += 1
    result.update(navStartup=nav, esoposprovider=provider, log_only_samples=log_only,
                  positioning_state_windows=positioning)
    return result


def analyze(root, d31=False):
    if re.fullmatch(r"A[0-9]{3,5}", root.name):
        info, rows, details, log = boot_evidence(root, d31)
    else:
        require(not d31 and re.fullmatch(r"L[0-9]{3,5}", root.name), "Expected an A or L evidence directory")
        info, rows, details, log = run_evidence(root)
    registry = registry_counts(rows)
    checks = resources(rows, details)
    observed = (registry["observed"] or info.get("additional_registries", {}).get("observed")
                or any(detail_registry_ok(row) for row in details)
                or any(row["codes"] for row in checks["checks"].values()))
    return dict(dataset=root.name, **info, service_evidence=bool(observed), registry=registry,
                detail_samples=len(details), detail_registry=detail_flags(details), **checks, console=console(log, d31))


def image_inventory(path):
    """Match the paired image before reading configuration and the final newc entries."""
    if __package__:
        from .assets import newc_entries
    else:
        from assets import newc_entries

    with retention.reader(path) as source, mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_READ) as data:
        require(len(data) == overlay.BASE_SIZE and hashlib.sha256(data).hexdigest() == overlay.BASE_SHA256,
                "Not the recorded P3853 paired image")
        files = {name: (p, size) for name, p, size in newc_entries(data)}

        def content(name):
            p, size = files[name]
            return data[p:p + size]

        db = "var/navdb/database/"
        actual = {name[len(db):]: size for name, (_, size) in files.items() if name.startswith(db)}
        version = json.loads(content(db + "version.txt"))
        verify = version["Verify"]
        listed = {f["FilePath"]: f["FileSize"] for f in verify["Files"]}
        root_only = (version["PackageName"] == "NavDB.ROOT" and listed.get("ROOT.NDS", 0) > 0
                     and all(actual.get(k) == v for k, v in listed.items())
                     and actual.keys() - listed.keys() == {"version.txt", "package.db"})
        # The stock RUDI file contains comments. Match only the named VIWI blocks.
        routes = content("etc/eso/rudi.json").decode()
        configured = {s: bool(re.search(r'"path"\s*:\s*"' + re.escape(s) + r'"\s*,\s*"type"\s*:\s*"viwi"',
                                       routes)) for s in SERVICES}
        with zipfile.ZipFile(io.BytesIO(content("app/lib/routes.jar"))) as jar:
            properties = jar.read("native-routes.properties").decode().splitlines()
            bridge = {line.partition("=")[0].strip() for line in properties}
        core = json.loads(content("opt/navigation/config/audi/navcore_configuration.json"))["navcore"]
        provider = json.loads(content("opt/esoposprovider/etc/esoposprovider.json"))
        return dict(paired_sha256=overlay.BASE_SHA256, viwi_configured=configured,
                    native_bridge_routes=[key for key in SERVICES if key in bridge],
                    gnss_routes_to_provider=bool(re.search(
                        r'"path"\s*:\s*"/gnss"[^{}]*"locators"\s*:\s*\[\s*"comm://349:1"', routes)),
                    gnss_client_instance=provider.get("gnssClientInstId"),
                    sm_gnss_proc="opt/navigation/bin/SM_GnssProc" in files,
                    gps_driver_proc="usr/bin/GpsDriverProc" in files,
                    navStartup_bytes=files["opt/navigation/bin/navStartup"][1],
                    esoposprovider_bytes=files["opt/esoposprovider/bin/esoposprovider"][1],
                    configured_root=core.get("nds_data_path") == "/" + db + "ROOT.NDS",
                    database=dict(scope="ROOT_catalog_only" if root_only else "undetermined",
                                  package=version["PackageName"], version=version["PackageVersion"],
                                  files=len(actual), bytes=sum(actual.values()), root_bytes=actual.get("ROOT.NDS"),
                                  listed_files=len(listed), listed_bytes=sum(listed.values()),
                                  declared_total_bytes=verify["TotalSize"],
                                  config_files=sum(name.startswith("CONFIG/") for name in actual),
                                  installation_record="var/persist/swup/filecopy/versions/NavDB.map" in files))


def map_inventory(root):
    """Only inspect expected P1620 package metadata in explicitly supplied map roots."""
    from mmi_map_audit import selection

    expected = [name for name in selection() if name.startswith("NavDB.")]
    found, mismatches = set(), 0
    for name in expected:
        path = root / "Data" / name / "0/PACKAGE.CFG"
        if path.is_file():
            if load(path).get("id") == name:
                found.add(name)
            else:
                mismatches += 1
    regions = sum(name.startswith("NavDB.ITA_") for name in found)
    return dict(directory_present=root.is_dir(), navdb_manifests=len(found), expected=len(expected),
                italian_manifests=regions, expected_italian=sum(n.startswith("NavDB.ITA_") for n in expected),
                mismatched_ids=mismatches, scope="metadata_only" if regions else "no_matching_italian_manifests")


LIMITS = (
    "Only selected P3853 paths in saved probes. A count alone does not identify the registered services.",
    "D3 flags and path lists are separate. L attachments precede launch and can share an ARM console copy.",
    "D3 and bench summaries omit RUDI message type. Counts and declared states do not prove HERE readiness.",
    "A valid display directory, lab FM catalog or guidance focus does not establish navigation.",
    "D5 R/S identify tasks, ? is unknown. D31 prefixes lack the footer. A process state cannot establish a fix.",
    "No synchronized receiver, location and satellite evidence. Missing GNSS reads are not a NONE fix.",
    "Static routes cannot prove publication. An open marker does not identify the process reading ROOT.",
    "ROOT and package names cannot establish regional coverage, authorization, routing or native display output.",
)


def summary(report):
    for item in report["datasets"]:
        registry, log = item["registry"], item["console"]
        print(f"{item['dataset']} {item['scope']}: {registry['observed']}/{registry['attempts']} registry lists, "
              f"{item['detail_samples']} D3 reports, {item['gnss_reads']} GNSS reads, "
              f"{item['position_reads']} position reads")
        if registry["observed"]:
            print("  Published in lists: " + " ".join(f"{k}={v}" for k, v in registry["published"].items()))
        if item.get("additional_registries"):
            extra = item["additional_registries"]
            print(f"  Independent registry lists: {extra['observed']}/{extra['attempts']}")
        print(f"  pidof={dict(log['pidof'])} D5={log['d5']} esoposprovider={dict(log.get('esoposprovider', {}))} "
              f"navStartup={dict(log.get('navStartup', {}))} ROOT marker={log['root_nonempty_marker']}")
        for key, row in item["checks"].items():
            subset = f" of which D3={dict(row['detail_outcomes'])}" if "detail_outcomes" in row else ""
            print(f"  {key} tested={row['tested']} codes={dict(row['codes'])} outcomes={dict(row['outcomes'])}{subset}")
        print("  No check recorded: " + ", ".join(item["no_check_recorded"]))
    if report["image"]:
        image = report["image"]
        print("Configured VIWI paths:", ", ".join(k for k, present in image["viwi_configured"].items() if present))
        print("Native bridge paths in scope:", ", ".join(image["native_bridge_routes"]))
        print("Paired database:", json.dumps(image["database"]))
    for index, inventory in enumerate(report["map_roots"], 1):
        print(f"P1620 root {index}:", json.dumps(inventory))
    print("P5:", report["p5"])
    print(*report["limits"], sep="\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("directory", nargs="+", type=Path, help="Closed A boot or L run directory")
    parser.add_argument("--d31", action="store_true", help="Only the documented A087/A088 prefixes and snapshots")
    parser.add_argument("--image", type=Path, help="Known paired radio.cpio (read only)")
    parser.add_argument("--maps", type=Path, action="append", default=[], help="Local P1620 root (repeatable)")
    parser.add_argument("--summary", action="store_true", help="Print compact results instead of JSON")
    args = parser.parse_args()
    try:
        datasets = [analyze(root, args.d31) for root in args.directory]
        if args.maps:
            sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "source/tools"))
        # These summaries cannot certify a fix, HERE initialization or map use on the original display.
        verdict = "not_demonstrated" if any(item["service_evidence"] for item in datasets) else "unobserved"
        report = dict(p5=verdict, datasets=datasets, detail_clock="host monotonic seconds from ARM start",
                      image=image_inventory(args.image) if args.image else None,
                      map_roots=[map_inventory(root) for root in args.maps], limits=LIMITS)
    except InvalidEvidence as exc:
        parser.error(str(exc))
    except ImportError:
        parser.error("Image and package inspection require the bench venv and source/tools on PYTHONPATH")
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError, zipfile.BadZipFile):
        parser.error("Unreadable, inconsistent or incomplete evidence")
    if args.summary:
        summary(report)
    else:
        print(json.dumps(report, indent=2, allow_nan=False))
    return int(any(not row["service_evidence"] for row in datasets))


if __name__ == "__main__":
    raise SystemExit(main())
