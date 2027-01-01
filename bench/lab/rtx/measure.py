"""Measure saved V33G runs. Link clocks through the host watcher's cumulative A1 count."""
import csv
import hashlib
import json
import re

from timing import cadence, display, publications, records

DEVICE = "APL CUDA raster on NVIDIA GeForce RTX 5090"
ERRORS = ("different_batches", "different_pages", "different_pixels", "missed", "counter_differences", "errors")


def read(path):
    return json.loads(path.read_bytes())


def checked_batches(log):
    rows = list(records(log, "APL CHECK contexts="))
    for n, row in enumerate(rows, start=1):
        assert row["cpu"] == 1 and row["batches"] == n and not any(row[k] for k in ERRORS), row
    assert "APL CHECK page " not in log
    return rows


def replay(archive, reference):
    """Revalidate the 21 saved comparisons and repeated CUDA runs without launching the replay tool."""
    if not __debug__:
        raise ValueError("Archived checks require Python without -O")
    assert hashlib.sha256(reference.read_bytes()).hexdigest() == "b5de76d4a5eb77afdfc20d7e7cafd6e9302cf735829209a34e1578eedf1fef3a"
    strict = archive / "1229075742-V33G-CXSTRICT"
    repeat = archive / "1229080453-V33G-CXREPEAT"

    def run(folder, scene, engine, loops, expected):
        prefix = folder / f"{scene}-{engine}"
        log = prefix.with_suffix(".log").read_text()
        text = prefix.with_suffix(".txt").read_text()
        assert re.search(rf"^{scene}-{engine} frames=\d+ loops={loops} ", text, re.M), prefix
        assert [x for x in text.splitlines() if x.startswith("check ")] == [
            f"check PASS pages={expected * loops} different=0 stray=0 contexts_failed=0 counter_differences=0 clock_errors=0"
        ], prefix
        assert log.count(DEVICE) == (0 if engine == "cpu" else loops) and "APL CUDA raster off" not in log, prefix
        return checked_batches(log)

    total = internal = repeats = 0
    with reference.open() as stream:
        for expected in csv.DictReader(stream):
            scene, count = expected["scene"], int(expected["replay_pages_per_engine"])
            for engine in ("cpu", "cuda", "diag"):
                check = run(strict, scene, engine, 1, count)
                if engine == "diag":
                    assert len(check) == int(expected["checked_batches"])
                    assert check[-1]["pages"] == int(expected["checked_gpu_pages"])
                    internal += check[-1]["pages"]
            total += count
            jobs = [("scenes", 2)]
            if scene == "boot":
                jobs = [("boot", 3)]
            elif scene == "steady":
                jobs = [(f"steady-{x}", 8) for x in range(1, 5)]
            for subdir, loops in jobs:
                run(repeat / subdir, scene, "cuda", loops, count)
                repeats += count * loops
    print(f"Archived replay: 21 PASS, {total} pages per engine, {internal} internal checks, {repeats} repeated pages")


def first(lines, pattern):
    for n, line in enumerate(lines, start=1):
        m = re.search(pattern, line)
        if m:
            return dict(line=n, text=line.strip(), fields=m.groupdict())
    return None


def chronology(run, console, presents, gaps):
    timeline = read(run / "hp-timeline.json")
    marks = timeline["marks"]
    lines = console.splitlines()
    result = dict(hp_s=marks, exceptions=read(run / "exceptions.json"))
    for name, pattern in (
        ("missing", r"00:00:(?P<s>[\d.]+).*Alive response from '(?P<service>[^']+)' missing"),
        ("reset", r"00:00:(?P<s>[\d.]+).*Requesting reset: ComponentId (?P<component>\d+), Reason (?P<reason>\d+)"),
        ("rte", r"00:00:(?P<s>[\d.]+).*'RTE thread' timeout"),
        ("fb", r"fb0: inteldrmfb"),
        ("exception", r"Task .*exception"),
    ):
        result[name] = first(lines, pattern)
    if not result["reset"]:
        return result
    stamps = [float(result[k]["fields"]["s"]) for k in ("missing", "reset")]
    result["guest_delay_ms"] = round((stamps[1] - stamps[0]) * 1000)
    # Host samples count every APL present, including black frames. Only match a plateau.
    reset = marks["reset request"]
    samples = timeline["samples"]
    a = max(x for x in samples if x[0] < reset)
    b = min(x for x in samples if x[0] > reset)
    assert a[1] == b[1] and 0 < a[1] < len(presents)
    n = a[1]
    result["plateau"] = dict(all_latches=n, before_s=a[0], after_s=b[0],
                             first_sample_s=min(x for x, y in samples if y == n),
                             last_sample_s=max(x for x, y in samples if y == n))
    gap, = [g for g in gaps if g["first_us"] == presents[n-1]["us"] and g["last_us"] == presents[n]["us"]]
    result["gap"] = gap
    return result


def measure(run, evidence):
    name = run.name
    opt = read(run / "experiment.json")["args"]
    log = (run / "qemu.log").read_text(errors="replace")
    console = (run / "console").read_text(errors="replace")
    assert DEVICE in log and "APL CUDA raster off" not in log
    assert log.count("APL present") == len(p := list(records(log, "APL present us=")))
    data, gaps = display(run, log, 12, name)
    if opt["clock_divisor"] != "1" and "drm" in data:
        # The shared analyzer's DRM alignment and phase buckets assume a 60 Hz host clock.
        del data["drm"]
        for field in ("gaps", "steady_gaps"):
            for key in ("peak_phase_60ths", "peak_count", "drm_within_50ms"):
                data[field].pop(key, None)
        for g in gaps:
            g["drm_minus_resume_ms"] = None
    chronology_data = chronology(run, console, p, gaps)
    csi = list(records(log, "APL CSI frame="))
    checks = checked_batches(log)
    assert bool(checks) == (opt["raster_check"] == "1" and data["drawn_presents"] > 0)
    spi = [list(map(int, x)) for x in re.findall(r"APL SPI1 requests (\d+) sequences (\d+) bytes (\d+) overruns (\d+)", log)]
    vehicle = read(run / "vehicle.json")
    pub = read(run / "published.json") if (run / "published.json").exists() else []
    output = dict(profile={k: opt.get(k) for k in ("cpu", "accel", "clock_divisor", "pirq_exclusive", "uart_gsi",
                                                   "raster_check", "duration", "phone")},
                  kss_run="KSS bench accepted=run" in log, a1=data, capture=publications(pub) if len(pub)>1 else None,
                  chronology=chronology_data, cpu_replay=checks[-1] if checks else None,
                  csi_count=len(csi), video_transfers=sum(row["video_id"] > 0 for row in csi),
                  spi_sample=dict(zip(("requests", "sequences", "bytes", "overruns"), spi[-1])),
                  spi_acks=sum(x["name"]=="vehicle.spi_ack" for x in vehicle),
                  rcs_contexts=sum(1 for _ in records(log, "APL RCS context=")))
    if (run / "phone-streams.csv").exists():
        with (run / "phone-streams.csv").open() as f:
            output["phone_markers_logged"] = sum(x["kind"] == "a1" and int(x["seq"]) >= 0 for x in csv.DictReader(f))
    if (evidence / "summary.json").exists():
        output["phone"] = read(evidence / "summary.json")
        output["needles"] = read(evidence / "needles.json")
        matches = read(evidence / "matched.json")
        seen = {}
        for m in matches:
            seen.setdefault(m["seq"], m["capture_us"])
        output["first_seen"] = cadence(list(seen.values()))
        assert len(seen) == output["phone"]["distinct_phone_frames"]
        # A published scan can fall between latches. Use the same host clock, never a frame-number join.
        visible = [x for x in p if matches[0]["capture_us"] <= x["us"] <= matches[-1]["capture_us"]]
        a, b = visible[0], visible[-1]
        within = [x["us"] for x in visible]
        output["phone_window"] = dict(present=cadence(within), rgb_delta=b["changes"]-a["changes"],
                                      rgb_hz=round((b["changes"]-a["changes"])*1e6/(b["us"]-a["us"]), 3))
    return output, gaps


def measure_all(runs, output, names, phone):
    report, pause = {}, []
    for name in names:
        evidence = output / "gsyn" / name
        if name in phone:
            from pixels import verify
            verify(runs / name, evidence)
        item, gaps = measure(runs / name, evidence)
        report[name] = item
        pause.extend(gaps)
        a1 = item["a1"]
        print(name, "A1", a1["drawn_presents"], "Hz", a1.get("present", {}).get("hz"),
              "RGB Hz", a1.get("rgb_hz"), "gaps >100ms", len(gaps),
              "reset", bool(item["chronology"]["reset"]), "exceptions", len(item["chronology"]["exceptions"]),
              "phone", item.get("phone", {}).get("matched"), "needles", item.get("needles", {}).get("paired"),
              flush=True)
    with (output / "gaps.csv").open("w") as f:
        if pause:
            writer = csv.DictWriter(f, fieldnames=pause[0].keys(), lineterminator="\n")
            writer.writeheader()
            writer.writerows(pause)
    (output / "metrics.json").write_text(json.dumps(report, indent=2, allow_nan=False)+"\n")
