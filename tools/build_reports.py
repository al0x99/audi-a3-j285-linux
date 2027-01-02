"""Refresh the Audi model picker, software index and cluster navigation reports."""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter, defaultdict
from html import escape
from pathlib import Path
from urllib.parse import urlsplit

DOCS = Path(__file__).resolve().parents[1] / "docs"
CLUSTER_MAPS = {"phone": "Phone map", "audi": "Audi map", "none": "No map", "no-phone": "No phone map"}
# Offer narrower choices where drivers reported several codes for one model.
MODEL_CODES = {"A3": ("8V", "8Y"), "Q3": ("F3", "FJ"), "RS3": ("8V", "8Y", "8Y.5"), "S5": ("B9", "B9.5")}
RELEASE = re.compile(r"[0-9]{2}\.[0-9]{2}\.[0-9]{2}(?:/[A-Z])?")
TRAIN = re.compile(
    r"(?:(?:MHI2_(?:ER|JP|US|CN)_AU37x|MHI2_(?:ER|TW)_AU43x|MHI2_(?:ER|CN|US|KR)_AU57x|(?:[A-Z0-9]+|MH2p)(?:_[A-Z0-9]+)+)_[PK]"
    r"|MHI2_(?:(?:ER|US)_AUG24|CN_AUG22|(?:ER|TW)_AUG11)_S)[0-9]{4}"
    r"|(?:MH2[pP]_ER_AUG35|MHI2_(?:ER|CN)_AU57x|MHI2_US_AU37x)_K[0-9]{4}_[0-9]"
)
ALLOWED_KEYS = {
    "alsoAsked", "benchTopic", "bulletin", "campaign", "cluster", "clusterTarget", "family",
    "followUp", "hudFitted", "id", "installed", "installedBelow", "installedReleases", "kind",
    "mapDatabase", "mmiBuild", "models", "muVersion", "navigation", "packageVersion", "part",
    "platform", "prCode", "region", "release", "releaseUncertain", "reportedIn", "revision",
    "source", "summary", "targetVersion", "train", "variant", "version", "years",
}
LABELS = {
    "owner": "Owner report",
    "version": "Version only",
    "bench": "Bench result",
    "package": "Package settings",
    "bulletin": "Audi bulletin",
    "ota": "Audi OTA notice",
    "announcement": "Audi announcement",
    "question": "Open question",
}


def check_source(url, key):
    link = urlsplit(url)
    if link.scheme != "https" or not link.hostname or link.username is not None:
        raise ValueError(f"Expected a public HTTPS source: {key}")


def check_setup(setup, key):
    observations = {"clusterArrows", "clusterGuidance", "clusterLanes", "hudGuidance"}
    fields = {"system", "app", "version", "appVersion", "connection", "source", "hudView", "clusterMap"} | observations
    if not isinstance(setup, dict) or setup.keys() - fields:
        raise ValueError(f"Unknown phone setup fields: {key}")
    if not all(isinstance(s, str) and s.strip() for k, s in setup.items() if k not in observations):
        raise ValueError(f"Invalid phone setup: {key}")
    if "system" in setup:
        if setup["system"] not in ("CarPlay", "Android Auto"):
            raise ValueError(f"Unknown phone system: {key}")
    elif "version" in setup:
        raise ValueError(f"Missing phone system: {key}")
    elif "app" not in setup and not setup.keys() & (observations | {"clusterMap", "hudView"}):
        raise ValueError(f"Missing phone setup or display observation: {key}")
    if "appVersion" in setup and "app" not in setup:
        raise ValueError(f"Missing app name: {key}")
    if "connection" in setup and setup["connection"] not in ("wired", "wireless"):
        raise ValueError(f"Unknown phone connection: {key}")
    if "clusterGuidance" in setup and "clusterArrows" in setup:
        raise ValueError(f"Use one cluster turn observation per setup: {key}")
    if "clusterMap" in setup and setup["clusterMap"] not in CLUSTER_MAPS:
        raise ValueError(f"Unknown cluster map: {key}")
    if "hudView" in setup and ("hudGuidance" in setup or setup["hudView"] not in ("street", "arrows", "symbol", "no-arrow")):
        raise ValueError(f"Expected one HUD view (street, arrows, symbol or no-arrow): {key}")
    for field in observations & setup.keys():
        if type(setup[field]) is not bool:
            raise ValueError(f"Invalid {field} observation: {key}")
    if "source" in setup:
        check_source(setup["source"], key)


def check_release(entry, key, kind):
    if "release" in entry:
        value = entry["release"]
        if (kind not in {"owner", "version", "ota", "bulletin"} or not isinstance(value, str)
                or not RELEASE.fullmatch(value)):
            raise ValueError(f"Invalid combined software version: {key}")
    if "reportedIn" in entry and (
        kind != "version" or "release" not in entry or entry["reportedIn"] not in ("myAudi", "MMI")
    ):
        raise ValueError(f"Expected a combined version read in myAudi or the MMI: {key}")
    if "installedReleases" in entry:
        versions = entry["installedReleases"]
        if (kind != "bulletin" or "release" not in entry or not isinstance(versions, list) or not versions
                or not all(isinstance(v, str) and RELEASE.fullmatch(v) for v in versions)
                or len(set(versions)) != len(versions) or entry["release"] in versions):
            raise ValueError(f"Expected distinct starting releases for a service update: {key}")
    if "releaseUncertain" in entry and (
        "release" not in entry or kind not in {"owner", "version"} or type(entry["releaseUncertain"]) is not bool
    ):
        raise ValueError(f"Only a reported release can be uncertain: {key}")
    if kind == "ota":
        code = entry.get("campaign")
        revision = entry.get("revision")
        if ("release" not in entry or not isinstance(code, str) or not re.fullmatch(r"[A-Z0-9]{4}", code)
                or type(revision) is not int or revision < 1 or not entry.get("years")
                or not isinstance(entry.get("region"), str) or not entry["region"].strip()):
            raise ValueError(f"Missing OTA campaign, revision, release, years or market: {key}")
    elif "campaign" in entry or "revision" in entry:
        raise ValueError(f"Only OTA notices can use campaign fields: {key}")


def has_hud_comparison(setups):
    observations = set()
    for setup in setups:
        if "app" not in setup:
            continue
        outcome = setup.get("hudGuidance", setup.get("hudView"))
        if outcome is not None:
            observations.add((setup["app"].strip().casefold(), True if outcome in ("arrows", "symbol") else outcome))
    return len(observations) >= 2


def validate(records):
    if not isinstance(records, list):
        raise ValueError("Expected a JSON list of records")
    seen = set()
    for entry in records:
        if not isinstance(entry, dict):
            raise ValueError("Expected each record to be a JSON object")
        key = entry.get("id")
        if not isinstance(key, str) or not re.fullmatch(r"[a-z0-9-]+", key) or key in seen:
            raise ValueError(f"Invalid or duplicate record ID: {key}")
        if entry.keys() - ALLOWED_KEYS:
            raise ValueError(f"Unknown record fields: {key}")
        for text_key in ("variant", "region", "family"):
            if text_key in entry and (not isinstance(entry[text_key], str) or not entry[text_key].strip()):
                raise ValueError(f"Invalid {text_key}: {key}")
        seen.add(key)
        source = entry.get("source")
        if not isinstance(source, str):
            raise ValueError(f"Invalid source: {key}")
        check_source(source, key)
        kind = entry.get("kind")
        summary = entry.get("summary")
        if kind not in LABELS or not isinstance(summary, str) or not summary.strip():
            raise ValueError(f"Missing evidence for {key}")
        if kind == "bench":
            if entry.get("benchTopic") not in ("navigation", "media"):
                raise ValueError(f"Specify what the bench test measured: {key}")
        elif "benchTopic" in entry:
            raise ValueError(f"Only bench results have a test topic: {key}")
        if "navigation" in entry:
            setups = entry["navigation"]
            if kind != "owner" or not isinstance(setups, list) or not setups:
                raise ValueError(f"Only owner reports can list phone setups: {key}")
            for setup in setups:
                check_setup(setup, key)
        if "followUp" in entry:
            pair = entry.get("navigation", [])
            if (entry["followUp"] is not True or len(pair) != 2
                    or not pair[0].get("app") or pair[0]["app"] != pair[1].get("app")):
                raise ValueError(f"A follow-up needs two observations of the same app: {key}")
        if "hudFitted" in entry:
            if type(entry["hudFitted"]) is not bool or "navigation" not in entry:
                raise ValueError(f"HUD equipment needs a phone report and a boolean: {key}")
            if not entry["hudFitted"] and any("hudGuidance" in s or "hudView" in s for s in entry["navigation"]):
                raise ValueError(f"Cannot report guidance on a missing HUD: {key}")
        models = entry["models"]
        if not isinstance(models, list) or not all(isinstance(m, str) and m.strip() and "|" not in m for m in models):
            raise ValueError(f"Invalid model names: {key}")
        if len(set(models)) != len(models):
            raise ValueError(f"List each model only once: {key}")
        if (kind == "package") != (models == []):
            raise ValueError(f"Only package inspections omit vehicle models: {key}")
        if kind == "version" and len(models) != 1:
            raise ValueError(f"Record the software seen on one model at a time: {key}")
        years = entry.get("years", [])
        if (not isinstance(years, list) or not all(type(y) is int and 1900 <= y <= 2100 for y in years)
                or years != sorted(set(years))):
            raise ValueError(f"Use distinct model years in ascending order: {key}")
        identifiers = ("train", "version", "installed", "installedBelow", "platform", "release")
        if sum(field in entry for field in identifiers) != 1:
            raise ValueError(f"Give one train, version, bulletin input, platform or release: {key}")
        check_release(entry, key, kind)
        if (kind == "announcement") != ("platform" in entry):
            raise ValueError(f"Use a platform for Audi announcements only: {key}")
        if kind == "announcement" and (
            entry["platform"] not in ("PPC", "PPE") or not isinstance(entry.get("region"), str)
            or not entry["region"].strip() or "part" in entry or "family" in entry
        ):
            raise ValueError(f"Expected a vehicle platform and market: {key}")
        if kind == "bulletin":
            ref = entry.get("bulletin")
            if not isinstance(ref, str) or not re.fullmatch(r"[0-9]{7}/[1-9][0-9]*", ref):
                raise ValueError(f"Expected a bulletin number and revision: {key}")
        elif "bulletin" in entry:
            raise ValueError(f"Only bulletin records have a document number: {key}")
        if "cluster" in entry and (not isinstance(entry["cluster"], str) or not entry["cluster"].strip()):
            raise ValueError(f"Expected a cluster description: {key}")
        if "clusterTarget" in entry:
            target = entry["clusterTarget"]
            if (kind != "bulletin" or "version" not in entry or entry["version"] is not None
                    or entry.get("family") != "Instrument cluster" or "part" in entry or "cluster" in entry
                    or not isinstance(target, str) or not re.fullmatch(r"[0-9]{4}", target)):
                raise ValueError(f"Keep the J285 bulletin target separate from MMI software: {key}")
        if "part" in entry and (kind not in {"bulletin", "package"} or not isinstance(entry["part"], str)
                                or not re.fullmatch(r"[A-Z0-9]{3} [0-9]{3} [0-9]{3} [A-Z]{1,2}", entry["part"])):
            raise ValueError(f"Invalid media part number: {key}")
        if "installed" in entry:
            versions = entry["installed"]
            if (kind != "bulletin" or not isinstance(versions, list) or not versions
                    or not all(isinstance(v, str) and re.fullmatch(r"[0-9]{2}(?:[0-9]{2}|xx)", v) for v in versions)
                    or len(set(versions)) != len(versions)):
                raise ValueError(f"Invalid installed versions: {key}")
        if "installedBelow" in entry:
            limit = entry["installedBelow"]
            if (kind != "bulletin" or not isinstance(limit, str)
                    or not re.fullmatch(r"[0-9]{4}", limit) or limit == "0000"):
                raise ValueError(f"Expected a four-digit upper bound in a bulletin: {key}")
        if "targetVersion" in entry:
            target = entry["targetVersion"]
            if ("installed" not in entry or not isinstance(target, str) or not re.fullmatch(r"[0-9]{4}", target)
                    or target in entry["installed"]):
                raise ValueError(f"Expected a distinct four-digit bulletin target: {key}")
        if "prCode" in entry and (
            kind != "bulletin" or not isinstance(entry["prCode"], str) or not re.fullmatch(r"[A-Z0-9]{3}", entry["prCode"])
        ):
            raise ValueError(f"Invalid equipment code: {key}")
        if "train" in entry:
            train = entry["train"]
            if not isinstance(train, str) or not TRAIN.fullmatch(train):
                raise ValueError(f"Incomplete software train: {key}")
        if "muVersion" in entry:
            mu = entry["muVersion"]
            if (kind not in {"version", "owner", "package"} or "train" not in entry
                    or not isinstance(mu, str) or not re.fullmatch(r"[0-9]{4}", mu)):
                raise ValueError(f"Expected a four-digit MU version alongside a software train: {key}")
        if "packageVersion" in entry:
            package = entry["packageVersion"]
            if (kind != "package" or "train" not in entry or not isinstance(package, str)
                    or not re.fullmatch(r"[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,6}", package)):
                raise ValueError(f"Expected a numeric manifest version on a package record: {key}")
        if "alsoAsked" in entry:
            other = entry["alsoAsked"]
            if kind != "question" or not isinstance(other, str) or not re.fullmatch(r"[PK]?[0-9]{4}", other):
                raise ValueError(f"Invalid additional software number: {key}")
        if kind == "bulletin" and ("release" in entry or "installedBelow" in entry
                                   or ("version" in entry and entry["version"] is None)):
            if not years or not all(isinstance(entry.get(k), str) and entry[k].strip()
                                    for k in ("region", "family")):
                raise ValueError(f"A bulletin without an MMI version needs years, market and family: {key}")
        elif "version" in entry:
            version = entry["version"]
            if version is None:
                setups = entry.get("navigation", [])
                app_version = any("appVersion" in setup for setup in setups)
                if (kind != "owner" or not years or "mmiBuild" in entry
                        or not (app_version or has_hud_comparison(setups))):
                    raise ValueError(f"Unknown MMI needs a dated vehicle and an app version or HUD comparison: {key}")
            elif not isinstance(version, str) or not re.fullmatch(r"[PK]?[0-9]{4}", version):
                raise ValueError(f"Invalid version: {key}")
        if "mmiBuild" in entry:
            build = entry["mmiBuild"]
            if (kind not in {"owner", "version"} or not isinstance(build, str)
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{1,39}", build)):
                raise ValueError(f"Invalid MMI build: {key}")
        if "mapDatabase" in entry:
            maps = entry["mapDatabase"]
            if (kind not in {"owner", "version"} or not isinstance(maps, str)
                    or not re.fullmatch(r"[A-Z]{2,5} [0-9]{4}\.(?:0[1-9]|1[0-2])", maps)):
                raise ValueError(f"Expected a map region and year.month: {key}")


def detail(*values):
    text = " · ".join(str(value) for value in values if value)
    return f"<small>{escape(text)}</small>" if text else ""


def phone_detail(setup, hud_fitted=None, when=""):
    system = setup.get("system", "")
    if "version" in setup:
        system += (" · iOS " if system == "CarPlay" else " ") + setup["version"]
    if "connection" in setup:
        system = (setup["connection"].capitalize() + " " + system).rstrip()
    app = setup.get("app", "App unknown" if system else "Phone system and app unspecified")
    if "appVersion" in setup:
        app += " " + setup["appVersion"]
    text = escape(" · ".join(filter(None, (when, system, app))))
    cluster = ""
    outcome = setup.get("clusterArrows", setup.get("clusterGuidance"))
    if outcome is not None:
        cluster = ' data-cluster="shown"' if outcome else ' data-cluster="none"'
    if "clusterArrows" in setup:
        text += " · Arrows shown in cluster" if outcome else " · No turn arrows in cluster"
    elif "clusterGuidance" in setup:
        text += " · Cluster guidance" if outcome else " · No cluster guidance"
    if "clusterLanes" in setup:
        cluster += ' data-lanes="shown"' if setup["clusterLanes"] else ' data-lanes="none"'
        text += " · Lane guidance in cluster" if setup["clusterLanes"] else " · No lane guidance in cluster"
    map_attr = ""
    if "clusterMap" in setup:
        view = setup["clusterMap"]
        map_attr = f' data-map="{view}"'
        text += f" · {CLUSTER_MAPS[view]} in cluster"
    hud = ""
    if setup.get("hudView") == "street":
        hud = ' data-hud="street"'
        text += " · Street name only on HUD"
    elif setup.get("hudView") in ("arrows", "symbol"):
        hud = ' data-hud="shown" data-hud-symbol'
        text += " · Arrows shown on HUD" if setup["hudView"] == "arrows" else " · Turn symbol on HUD"
    elif setup.get("hudView") == "no-arrow":
        hud = ' data-hud="no-arrow"'
        text += " · No turn symbol on HUD"
    elif "hudGuidance" in setup:
        hud = ' data-hud="shown"' if setup["hudGuidance"] else ' data-hud="none"'
        text += " · HUD guidance" if setup["hudGuidance"] else " · No HUD guidance"
    elif hud_fitted is False:
        hud = ' data-hud="absent"'
        text += " · No HUD fitted"
    elif hud_fitted is True:
        text += " · HUD fitted, guidance unknown"
    if "source" in setup:
        text = f'<a href="{escape(setup["source"])}">{text}</a>'
    return f'<small class="phone-setup"{cluster}{map_attr}{hud}>{text}</small>'


def model_filters(entry):
    models = entry["models"]
    code = entry.get("variant", "").partition(" ")[0]
    if len(models) == 1 and code in MODEL_CODES.get(models[0], ()):
        return [models[0], f"{models[0]} {code}"]
    return models


def model_options(records):
    totals: Counter[str] = Counter()
    undated: Counter[str] = Counter()
    years: defaultdict[str, Counter[int]] = defaultdict(Counter)
    for entry in records:
        # A bulletin can cover several models. Count it once under All models.
        for model in ["", *model_filters(entry)]:
            totals[model] += 1
            years[model].update(entry.get("years", []))
            if not entry.get("years"):
                undated[model] += 1
    for model in sorted(totals, key=str.casefold):
        counts = json.dumps(years[model], sort_keys=True, separators=(",", ":"))
        yield (f'            <option value="{escape(model)}" data-total="{totals[model]}" '
               f'data-undated="{undated[model]}" data-years=\'{counts}\'>{escape(model or "All models")}</option>')


def split_train(train):
    # K2716_1 is one code. Keep the revision visible but index 2716 as the number.
    return re.split(r"_(?=[PKS][0-9]{4}(?:_[0-9])?$)", train)


def row(entry, index):
    key, kind = entry["id"], entry["kind"]
    models = entry["models"]
    car = ", ".join(models) or "Package only"
    if "variant" in entry:
        car += " " + entry["variant"]
    years = entry.get("years", [])
    period = ", ".join(map(str, years))
    if len(years) > 1 and years[-1] - years[0] == len(years) - 1:
        period = f"{years[0]}–{years[-1]}"
    context = detail(period, entry.get("region"), entry.get("cluster"))
    train_number = None
    if "platform" in entry:
        version = entry["platform"] + " platform"
    elif "installed" in entry:
        version = "Installed " + " / ".join(entry["installed"])
    elif "installedBelow" in entry:
        version = "Installed below " + entry["installedBelow"]
    elif "release" in entry:
        version = escape(entry["release"])
    elif "train" in entry:
        prefix, suffix = split_train(entry["train"])
        train_number = suffix[1:5]
        version = f"{prefix}_<wbr>{suffix}"
    elif "clusterTarget" in entry:
        version = f'J285 {entry["clusterTarget"]} or higher'
    elif kind == "bulletin" and entry["version"] is None:
        version = "MMI version not listed"
    else:
        version = escape(entry["version"] or "MMI unknown")
    # A threshold, part number or build is not an exact software version.
    software_ids = (train_number, entry.get("version"), entry.get("alsoAsked"),
                    entry.get("targetVersion"), entry.get("muVersion"), *entry.get("installed", []))
    numbers = list(dict.fromkeys(value[-4:] for value in software_ids if value and value[-4:].isdigit()))
    if not index:
        numbers.extend(map(str, years))
    filters = model_filters(entry) if index else models
    attrs = f' data-models="{escape("|".join(filters))}" data-numbers="{" ".join(numbers)}"'
    if index:
        attrs += f' data-kind="{kind}"'
        if years:
            attrs += f' data-years="{" ".join(map(str, years))}"'
        if "train" in entry:
            attrs += f' data-train="{entry["train"]}"'
        if "mmiBuild" in entry:
            attrs += f' data-build="{entry["mmiBuild"]}"'
        codes = [v for v in (entry.get("version"), entry.get("alsoAsked"))
                 if v and re.fullmatch(r"[PK][0-9]{4}", v)]
        if kind == "ota":
            codes.append(entry["campaign"])
        if codes:
            attrs += f' data-codes="{" ".join(codes)}"'
        if "muVersion" in entry:
            attrs += f' data-mu="{entry["muVersion"]}"'
        reading = re.fullmatch(r"(?:J285 )?SW([0-9]{4})", entry.get("cluster", ""))
        cluster = reading[1] if reading else entry.get("clusterTarget")
        if cluster:
            attrs += f' data-j285="{cluster}"'
        if "part" in entry:
            attrs += f' data-part="{entry["part"].replace(" ", "")}"'
        version = f'<a class="permalink" href="#{key}">{version}</a>'
        if "targetVersion" in entry:
            version += detail("Update target " + entry["targetVersion"])
        number_only = kind != "version" and entry.get("version") and "mmiBuild" not in entry
        note = entry.get("part") or ("Number only" if number_only else "")
        if "platform" in entry:
            note = "No MMI number"
        if "clusterTarget" in entry:
            note = "Bulletin target"
        version += detail(entry.get("family"), note, entry.get("prCode"))
        if "packageVersion" in entry:
            attrs += f' data-package="{entry["packageVersion"]}"'
            version += detail("Package " + entry["packageVersion"])
    if kind == "ota":
        version += detail("Update target", entry["campaign"], f'Revision {entry["revision"]}')
    elif kind == "bulletin" and "release" in entry:
        version += detail("Service update target")
        if "installedReleases" in entry:
            version += detail("Installed " + ", ".join(entry["installedReleases"]))
    elif "release" in entry:
        screen = {"myAudi": "Reported in myAudi", "MMI": "Reported in car"}.get(entry.get("reportedIn"))
        version += detail(screen or "Screen unspecified", "Version uncertain" if entry.get("releaseUncertain") else "")
    if "muVersion" in entry:
        version += detail("MU " + entry["muVersion"])
    if "mmiBuild" in entry:
        version += detail("MMI " + entry["mmiBuild"])
    if "mapDatabase" in entry:
        version += detail("Maps " + entry["mapDatabase"])
    if "alsoAsked" in entry:
        version += detail("Also asked about " + entry["alsoAsked"])
    evidence = LABELS[kind]
    if "bulletin" in entry:
        ref = entry["bulletin"]
        attrs += f' data-bulletin="{escape(ref)}"'
        evidence += " " + ref
    software = (entry.get("train") or entry.get("version") or entry.get("release") or entry.get("part")
                or entry.get("platform") or (period if kind == "bulletin" else "MMI unknown"))
    label = escape(f"{evidence} for {car}" + (f", {software}" if software else ""))
    labels = ("Earlier", "Later") if entry.get("followUp") else ()
    setups = "".join(phone_detail(s, entry.get("hudFitted"), labels[i] if labels else "")
                     for i, s in enumerate(entry.get("navigation", [])))
    return f"""      <tr id="{key}"{attrs}>
        <th scope="row">{escape(car)}{context}</th>
        <td>{version}</td>
        <td>{escape(entry["summary"], quote=False)}{setups}</td>
        <td><a href="{escape(entry["source"])}" aria-label="{label}">{escape(evidence)}</a></td>
      </tr>"""


def version_index(records):
    """Keep the navigation fallback limited to software readings from the same model."""
    index: defaultdict[str, set[str]] = defaultdict(set)
    for record in records:
        if record["kind"] != "version":
            continue
        version = record.get("version")
        codes = [version]
        if version and len(version) == 5 and version[1:].isdigit():
            codes.append(version[1:])
        if "release" in record:
            release = record["release"]
            codes.extend((release, release.partition("/")[0]))
        if "train" in record:
            train = record["train"]
            _, suffix = split_train(train)
            codes.extend((train, suffix, suffix[1:5]))
        if "muVersion" in record:
            codes.extend((record["muVersion"], "MU" + record["muVersion"]))
        for code in codes:
            if code:
                index[code.upper()].update(model_filters(record))
    return {code: sorted(models) for code, models in sorted(index.items())}


def replace_block(page, path, start, end, rows):
    if page.count(start) != 1:
        raise ValueError(f"Expected one {start} section in {path}")
    before, body = page.split(start)
    _, close, after = body.partition(end)
    if not close:
        raise ValueError(f"Missing {end} in {path}")
    indent = before.rpartition("\n")[2]
    return before + start + "\n" + "\n".join(rows) + "\n" + indent + end + after


def doc_counts(records):
    nav = [r for r in records if r["kind"] in {"owner", "question"} or r.get("benchTopic") == "navigation"]
    owners_with_setups = [r for r in nav if r["kind"] == "owner" and r.get("navigation")]
    return {
        "total": len(records),
        "models": len({m for r in records for m in r["models"]}),
        "undated": sum(1 for r in records if not r.get("years")),
        "nav_rows": len(nav),
        "nav_owners": sum(1 for r in nav if r["kind"] == "owner"),
        "nav_owners_with_setups": len(owners_with_setups),
        "nav_setups": sum(len(r["navigation"]) for r in owners_with_setups),
        "nav_models": len({m for r in owners_with_setups for m in r["models"]}),
    }


def check_doc_counts(records, root=None):
    base = root or DOCS.parent
    c = doc_counts(records)
    checks = (
        ("README.md", "top nav record count",
         re.compile(r"<b>(\d+) model records</b>"), (c["total"],)),
        ("README.md", "bullet record/model count",
         re.compile(r"\[(\d+) records across (\d+) Audi models\]"), (c["total"], c["models"])),
        ("README.md", "section record/model count",
         re.compile(r"\*\*(\d+) records across (\d+) model names\*\*"), (c["total"], c["models"])),
        ("docs/firmware.md", "index record/model count",
         re.compile(r"\*\*(\d+) records across (\d+) model names\*\*"), (c["total"], c["models"])),
        ("docs/firmware.md", "undated record count",
         re.compile(r"Selecting a year hides the (\d+) records with no model year\."), (c["undated"],)),
        ("docs/firmware.md", "navigation table breakdown",
         re.compile(r"has \*\*(\d+) rows\*\*\. It counts (\d+) owner reports,.*?Of the (\d+) owner reports, (\d+) describe (\d+) setups across (\d+) model names\."),
         (c["nav_rows"], c["nav_owners"], c["nav_owners"], c["nav_owners_with_setups"], c["nav_setups"], c["nav_models"])),
        ("docs/models/index.html", "meta description counts",
         re.compile(r'<meta name="description" content="Search (\d+) sourced .*? across (\d+) models\.">'),
         (c["total"], c["models"])),
        ("docs/models/index.html", "og:description counts",
         re.compile(r'<meta property="og:description" content="Search (\d+) sourced .*? across (\d+) models\.">'),
         (c["total"], c["models"])),
        ("docs/models/index.html", "JSON-LD Dataset model count",
         re.compile(r'"@type":"Dataset".*?across (\d+) models\.'),
         (c["models"],)),
        (".github/ISSUE_TEMPLATE/config.yml", "contact link record count",
         re.compile(r"across (\d+) sourced records\."),
         (c["total"],)),
    )
    errors = []
    for rel, label, pattern, expected in checks:
        text = (base / rel).read_text(encoding="utf-8")
        matches = list(pattern.finditer(text))
        if len(matches) != 1:
            errors.append(f"  {rel} ({label}): expected 1 match for count pattern, found {len(matches)}")
            continue
        actual = tuple(int(g) for g in matches[0].groups())
        if actual != expected:
            line = text.count("\n", 0, matches[0].start()) + 1
            errors.append(f"  {rel}:{line} ({label}): found {actual}, expected {expected}")
    if errors:
        raise SystemExit(
            "Stale hardcoded counts in documentation (update to match docs/models/records.json):\n"
            + "\n".join(errors)
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Fail if the tables or documented counts are out of date")
    args = parser.parse_args()
    records = json.loads((DOCS / "models/records.json").read_text(encoding="utf-8"))
    validate(records)
    for name in ("navigation", "models", "home"):
        if name == "home":
            path = DOCS / "index.html"
            start, end = '<select id="model">', '</select>'
            rows = list(model_options(records))
        else:
            index = name == "models"
            path = DOCS / name / "index.html"
            start, end = "<tbody>", "</tbody>"
            rows = [row(r, index) for r in records
                    if index or r["kind"] in {"owner", "question"} or r.get("benchTopic") == "navigation"]
        page = path.read_text(encoding="utf-8")
        updated = replace_block(page, path, start, end, rows)
        if name == "navigation":
            data = json.dumps(version_index(records), separators=(",", ":")).replace("<", "\\u003c")
            updated = replace_block(updated, path, '<script id="readings" type="application/json">',
                                    "</script>", [data])
        if updated != page:
            if args.check:
                raise SystemExit(f"Run tools/build_reports.py to refresh {name}")
            path.write_text(updated, encoding="utf-8")
        print(f"{name}: {len(rows)} entries")
    if args.check:
        check_doc_counts(records)


if __name__ == "__main__":
    main()
