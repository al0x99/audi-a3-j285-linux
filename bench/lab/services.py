"""One read-only sample of the D3 catalog, or an offline comparison of saved samples.

bench.rudi returns status and body, not the RUDI message type. A 200 is
therefore only a code. 'usable' evaluates a specific readiness check where
one exists, and stays null for counts alone. No raw reply leaves check().

--compare FILE [FILE ...] reads services-detail JSON files only. It never
calls check() or reads adjacent boot files. --summary omits the 52-row matrix.
--playback RUN_DIR CENTRAL_JSON adds separate, closed USB observations.
No arguments retains the original live probe.
"""
import argparse
from collections import Counter
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import re
import stat
import time

try:
    if __package__:
        from .bench import rudi
    else:
        from bench import rudi
    from websocket import WebSocketException, WebSocketTimeoutException
except ModuleNotFoundError as error:
    if error.name != "websocket":
        raise
    rudi = None


PORT = 31853
# Keep the exact order, spelling and trailing slashes of mmi_status.mjs --check.
PATHS = (
    "/ui/", "/sound/", "/perceivablecontext/", "/system/", "/addressbook/", "/personalisation/",
    "/ui/displays", "/perceivablecontext/displays", "/ui/transitions", "/ui/issuers",
    "/perceivablecontext/displayelements", "/perceivablecontext/locks",
    "/sound/activevolumes", "/sound/toneplayers", "/sound/status", "/sound/settings",
    "/system/resettables", "/system/dialogdisablersContinuous", "/system/dialogdisablers",
    "/system/speechassistants", "/personalisation/actions", "/personalisation/personalisables",
    "/addressbook/contacts", "/addressbook/profiles", "/system/components", "/navi/appstates",
    "/language/components", "/map/renderers", "/map/viewinfos", "/mcpdisplaymanager/",
    "/entertainmentcontrol/targets", "/entertainmentcontrol/groups", "/entertainmentcontrol/sources",
    "/entertainmentcontrol/activemediagroups", "/media/browserlistentries",
    "/radio/tuners", "/radio/stations", "/radio/tunersettings", "/media/aspectratios",
    "/media/playerupdatehandles", "/media/players", "/media/playviewentries", "/media/browsers",
    "/media/displaysettings", "/smartphoneintegration/devices", "/smartphoneintegration/player",
    "/smartphoneintegration/displayconfiguration", "/smartphoneintegration/applicationStates",
    "/phone/", "/bluetooth/", "/connectivity/", "/maintenance/",
)
EXCLUDED = {
    "/system/speechassistants": "assistant_accounts",
    "/personalisation/actions": "profile_references",
    "/personalisation/personalisables": "personal_preferences",
    "/addressbook/contacts": "private_contacts",
    "/addressbook/profiles": "private_profiles",
    "/map/viewinfos": "location_data",
    "/smartphoneintegration/devices": "personal_devices",
    "/smartphoneintegration/player": "personal_media",
    "/smartphoneintegration/applicationStates": "personal_apps",
}
STATUS_ONLY = {"/system/dialogdisablersContinuous", "/smartphoneintegration/displayconfiguration"}
PHONE = ("/calls", "/devices", "/participants", "/recentcalls", "/ringtonepreviews", "/volumesettings")
# Resolve these references in this sample only, after reading players and browsers.
PAGES = {
    "/media/browserlistentries": ("browserId", 1, "usb_browser_readiness_unverified"),
    "/media/playviewentries": ("playerId", 20, "usb_playview_count_unverified"),
}


def _id(item):
    value = item.get("id") if isinstance(item, dict) else None
    return value if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,90}", value) else None


def _count(value):
    return type(value) is int and value >= 0


def _read(request, key, row, query=None):
    service, _, path = key.rpartition("/")
    row.update(tested=True, reason=None)
    try:
        code, body = request(service, "/" + path, query or {}, command="retrieve")
    except (TimeoutError, WebSocketTimeoutException):
        row["reason"] = "timeout"
        return None
    except (ValueError, TypeError, AttributeError):
        row["reason"] = "invalid_response"
        return None
    if type(code) is not int or not 100 <= code <= 599:
        row["reason"] = "invalid_status"
        return None
    row["status"] = code
    if code != 200:
        row["reason"] = "non_200"
        return None
    return body


def _registry(request, row):
    records = _read(request, "/registry/", row, {"pattern": "/.*"})
    if row["status"] != 200:
        return None
    if not isinstance(records, list):
        row["reason"] = "invalid_registry"
        return None
    paths = set()
    for record in records:
        if not isinstance(record, dict) or not isinstance(record.get("updateType"), str):
            row["reason"] = "invalid_registry"
            return None
        if record["updateType"] != "ADDED":
            continue
        element = record.get("element")
        path = element.get("path") if isinstance(element, dict) else None
        if not isinstance(path, str) or not path.startswith("/"):
            row["reason"] = "invalid_registry"
            return None
        paths.add(path)
    row["items"] = len(paths)
    return paths


def _entertainment(key, data, row, refs):
    if key == "/entertainmentcontrol/targets":
        main = next((t for t in data if t.get("type") == "MAIN"), None)
        row["usable"] = main is not None
        if main:
            refs["group"] = _id(main.get("activeGroup"))
    elif key == "/entertainmentcontrol/groups":
        group = next((g for g in data if g.get("relatedTargetType") == "MAIN"
                      and refs.get("group") and _id(g) == refs["group"]), None)
        row["main_group_resolved"] = group is not None
        row["usable"] = group is not None and group.get("initializing") is not True
        if row["usable"]:
            refs["source"] = _id(group.get("activeSource"))
    elif key == "/entertainmentcontrol/sources":
        main = [s for s in data if s.get("relatedTargetType") == "MAIN"]
        row["main_active"] = any(refs.get("source") and _id(s) == refs["source"]
                                 and s.get("sourceState") == "ACTIVE" for s in main)
        usb = next((s for s in main if s.get("type") == "USB"
                    and type(s.get("deviceIndex")) is int and s["deviceIndex"] == 0
                    and s.get("mediaType") == "MASS_STORAGE_DEVICE"
                    and s.get("sourceState") in ("READY_FOR_ACTIVATION", "ACTIVE")), None)
        row["usb_ready"] = usb is not None
        row["usable"] = row["main_active"] or row["usb_ready"]
        if usb:
            refs["usb"] = _id(usb)
            refs["usb_player"] = _id(usb.get("player"))
    elif key == "/entertainmentcontrol/activemediagroups":
        # Last media group is independent of MAIN's active group.
        row["group_types"] = {kind: sum(g.get("groupType") == kind for g in data)
                              for kind in ("MEDIA", "TV", "TUNER")}


def _media(key, data, row, refs):
    if key == "/media/players":
        player = next((p for p in data if refs.get("usb_player") and _id(p) == refs["usb_player"]
                       and _count(p.get("numberOfPlayviewListEntries"))), None)
        row["usb_entries"] = player["numberOfPlayviewListEntries"] if player else None
        row["usable"] = player is not None and row["usb_entries"] > 0 and player.get("playbackState") in (
            "PLAYING", "PAUSED", "STOPPED", "READY_TO_PLAY")
        if player:
            refs["playerId"] = _id(player)
    elif key == "/media/browsers":
        ready = [b for b in data if _id(b) and (b.get("syncReadyForFileSystem") is True
                                                or b.get("syncReadyForMetaData") is True)]
        row["ready_browsers"] = len(ready)
        browser = next((b for b in ready if refs.get("usb")
                        and _id(b.get("currentSource")) == refs["usb"]), None)
        row["usable"] = browser is not None
        if browser:
            refs["browserId"] = _id(browser)
    elif key in PAGES:
        row["usable"] = bool(data) and len(data) <= PAGES[key][1]


def _classify(key, body, row, refs):
    if key in STATUS_ONLY:
        row["content"] = "status_only"
        return
    directory = key.endswith("/")
    data = body
    if not directory:
        data = body.get("data") if isinstance(body, dict) else None
        if isinstance(body, dict) and _count(body.get("total")):
            row["total"] = body["total"]
    if not isinstance(data, list):
        row["content"] = "count_only" if "total" in row else "unexpected"
        return
    row["items"] = len(data)
    row["content"] = "nonempty" if data else "empty"
    if directory:
        if not all(isinstance(item, str) and item.startswith("/") for item in data):
            row["content"] = "unexpected"
            return
        row["usable"] = bool(data)
        if key == "/phone/":
            row["expected_resources"] = sum(name in data for name in PHONE)
            row["usable"] = row["expected_resources"] == len(PHONE)
        elif key == "/addressbook/":
            row["usable"] = "/profiles" in data
        return
    if not all(isinstance(item, dict) for item in data):
        row["content"] = "unexpected"
        return
    if key == "/ui/displays":
        row["usable"] = any(d.get("displayName") == "main" and d.get("isReadyForVisualisation") is True
                            for d in data)
    elif key == "/perceivablecontext/displays":
        row["usable"] = any(d.get("name") == "MAIN" and isinstance(d.get("domain"), str)
                            and d["domain"].strip() for d in data)
    elif key == "/sound/activevolumes":
        row["disable_reason_present"] = any(bool(v.get("disableReason")) for v in data)
    elif key in ("/sound/status", "/navi/appstates"):
        field = "status" if key == "/sound/status" else "state"
        row["declared_states"] = sum(isinstance(s.get(field), str) and bool(s[field].strip()) for s in data)
    elif key.startswith("/entertainmentcontrol/"):
        _entertainment(key, data, row, refs)
    elif key.startswith("/media/"):
        _media(key, data, row, refs)
    elif key == "/radio/stations":
        row["virtual_fm"] = sum(any(s.get("list") == "FM" and s.get("name") == f"Rai Radio {n}"
                                    and s.get("frequencyKhz") == 90000 + 1000 * n for s in data)
                                for n in (1, 2, 3))
        row["usable"] = row["virtual_fm"] == 3


def _sample(registry, checks):
    if rudi is None:
        return "missing_websocket_client"
    refs = {}
    try:
        with rudi(PORT) as request:
            registered = _registry(request, registry)
            if registered is not None:
                for key, row in checks.items():
                    row["registered"] = key.rpartition("/")[0] in registered
            # Registration alone neither proves nor rules out a resource response.
            for key in [p for p in PATHS if p not in EXCLUDED and p not in PAGES] + list(PAGES):
                row = checks[key]
                query = None
                if key in PAGES:
                    field, limit, reason = PAGES[key]
                    if not refs.get(field):
                        row["reason"] = reason
                        continue
                    query = {"offset": 0, "limit": limit, "search": {field: refs[field]}}
                body = _read(request, key, row, query)
                if row["status"] == 200:
                    _classify(key, body, row, refs)
    except (TimeoutError, WebSocketTimeoutException):
        return "connection_timeout"
    except (OSError, WebSocketException):
        return "unavailable"
    return None


def check() -> dict:
    """Return all 52 positions, even for an unavailable bench or a partial sample."""
    registry = {"tested": False, "status": None, "items": None}
    checks = {key: {"position": i, "registered": None, "tested": False, "status": None,
                    "content": "unobserved", "items": None, "usable": None, "reason": EXCLUDED.get(key)}
              for i, key in enumerate(PATHS, 1)}
    report = {"port": PORT, "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "message_type_available": False, "registry": registry, "checks": checks}
    reason = _sample(registry, checks)
    if reason:
        for row in (registry, *checks.values()):
            if row["status"] is None and not row.get("reason"):
                row["reason"] = reason

    report["summary"] = _summary(checks)
    return report


def _summary(checks):
    rows = checks.values()
    display = [checks[key]["usable"] for key in ("/ui/displays", "/perceivablecontext/displays")]
    return {
        "total": len(checks),
        "tested": sum(row["tested"] for row in rows),
        "not_tested": sum(not row["tested"] for row in rows),
        "status_200": sum(row["status"] == 200 for row in rows),
        "nonempty": sum(row["content"] == "nonempty" for row in rows),
        "empty": sum(row["content"] == "empty" for row in rows),
        "usable": sum(row["usable"] is True for row in rows),
        "timeouts": sum(row["reason"] == "timeout" for row in rows),
        "base_nonempty": sum(checks[key]["content"] == "nonempty" for key in PATHS[:6]),
        "display_ready": all(display) if None not in display else None,
    }


# The ordered "service<TAB>/path<LF>" list in D3-coverage.md. A different
# catalog cannot be compared by silently shifting positions.
CATALOG_SHA256 = "d4da804561b8630e7bef23123650314986c150b77108ef6821e6028dc204cff0"
CONNECTION_ERRORS = {"unavailable", "connection_timeout", "missing_websocket_client"}
READ_ERRORS = {"timeout", "invalid_response", "invalid_status", "unavailable", "connection_timeout"}
FACTS = {
    "/phone/": {"expected_resources"}, "/sound/activevolumes": {"disable_reason_present"},
    "/sound/status": {"declared_states"}, "/navi/appstates": {"declared_states"},
    "/entertainmentcontrol/groups": {"main_group_resolved"},
    "/entertainmentcontrol/sources": {"main_active", "usb_ready"},
    "/entertainmentcontrol/activemediagroups": {"group_types"},
    "/media/players": {"usb_entries"}, "/media/browsers": {"ready_browsers"},
    "/radio/stations": {"virtual_fm"},
}
PREDICATES = {"/ui/displays", "/perceivablecontext/displays", "/entertainmentcontrol/targets",
              "/entertainmentcontrol/groups", "/entertainmentcontrol/sources", "/radio/stations",
              "/media/players", "/media/browsers", *PAGES}


def _require(ok, message):
    if not ok:
        raise ValueError(message)


def _unique(pairs):
    _require(len(dict(pairs)) == len(pairs), "Duplicate JSON field")
    return dict(pairs)


def _detail_file(path):
    """Keep the caller's explicit file boundary, including for frozen prefixes."""
    folder = path.parent.name
    _require(re.fullmatch(r"A[0-9]{3,5}", folder) and not path.parent.is_symlink()
             and re.fullmatch(r"services-detail-t?[0-9]+\.json", path.name)
             and stat.S_ISREG(path.lstat().st_mode), "Expected Axxx/services-detail-*.json")
    with path.open("rb") as stream:
        raw = stream.read(65537)
    _require(len(raw) <= 65536, "Oversized D3 sample")
    data = json.loads(raw, object_pairs_hook=_unique)
    _require(type(data["port"]) is int and data["port"] == PORT and data["message_type_available"] is False
             and set(data["checks"]) == set(PATHS), "Wrong D3 profile or endpoint set")
    stamp = datetime.strptime(data["utc"], "%Y-%m-%dT%H:%M:%SZ")
    _require(data["utc"] == stamp.strftime("%Y-%m-%dT%H:%M:%SZ"), "Invalid D3 UTC timestamp")
    sample = dict(file=f"{folder}/{path.name}", sha256=sha256(raw).hexdigest(),
                  utc=stamp.strftime("%Y-%m-%dT%H:%M:%SZ"), timing="directory_only")
    base = {"port", "utc", "message_type_available", "registry", "checks", "summary"}
    timing = {"boot", "birth", "start_us", "end_us"}
    if set(data) == base:
        return data, sample, (None, None)
    nested = "observation" in data
    _require(set(data) == base | ({"observation"} if nested else timing), "Unexpected D3 metadata")
    meta = data.get("observation", data)
    birth, start, end = meta["birth"], meta["start_us"], meta["end_us"]
    _require(meta["boot"] == folder and type(birth) in (int, float) and 0 < birth < float("inf")
             and _count(start) and _count(end) and 0 < start < end, "Invalid D3 identity or interval")
    sample.update(timing="recorded_interval", interval_us=[start, end])
    origin = None
    if nested:
        runs = [meta["run_begin"], meta["run_end"]]
        _require(set(meta) == timing | {"clock", "elapsed_us", "run_begin", "run_end"}
                 and meta["clock"] == "CLOCK_MONOTONIC" and _count(meta["elapsed_us"])
                 and meta["elapsed_us"] < start
                 and all(v is None or re.fullmatch(r"L[0-9]{3,5}", v) for v in runs),
                 "Invalid D3 observation")
        origin = start - meta["elapsed_us"]
        sample.update(elapsed_us=meta["elapsed_us"], run_endpoints=runs, endpoints_differ=runs[0] != runs[1])
    return data, sample, (birth, origin)


def _validate_facts(key, row):
    """Check only the technical aggregates retained by _classify."""
    n, usable = row["items"], row["usable"]
    for field in FACTS.get(key, ()):
        value = row[field]
        if field in ("main_active", "usb_ready", "main_group_resolved", "disable_reason_present"):
            _require(type(value) is bool and (not value or n), "Invalid readiness flag")
        elif field == "group_types":
            _require(set(value) == {"MEDIA", "TV", "TUNER"} and all(_count(v) for v in value.values())
                     and sum(value.values()) <= n, "Invalid media group counts")
        elif field == "usb_entries":
            _require(value is None or (_count(value) and n > 0), "Invalid USB queue count")
        else:
            _require(_count(value) and value <= n, "Invalid D3 aggregate")
    predicate = key.endswith("/") or key in PREDICATES
    _require((type(usable) is bool if predicate else usable is None) and (not usable or n > 0),
             "Unexpected functional verdict")
    if key == "/radio/stations":
        _require(row["virtual_fm"] <= 3 and usable == (row["virtual_fm"] == 3), "Inconsistent FM catalog")
    elif key == "/entertainmentcontrol/sources":
        _require(usable == (row["main_active"] or row["usb_ready"]), "Inconsistent source readiness")
    elif key == "/phone/":
        _require(row["expected_resources"] <= len(PHONE) and usable == (row["expected_resources"] == len(PHONE)),
                 "Inconsistent phone directory")
    elif key.endswith("/") and key != "/addressbook/":
        _require(usable == bool(n), "Inconsistent directory verdict")
    elif key in PAGES:
        _require(usable == (0 < n <= PAGES[key][1]), "Inconsistent page verdict")
    elif usable and key in ("/media/players", "/media/browsers", "/entertainmentcontrol/groups"):
        field, = FACTS[key]
        _require(row[field], "Unsubstantiated readiness")


def _cell(key, position, row):
    fields = {"position", "registered", "tested", "status", "reason", "content", "items", "usable"}
    tested, code, reason = row["tested"], row["status"], row["reason"]
    items, content = row["items"], row["content"]
    _require(type(row["position"]) is int and row["position"] == position and type(tested) is bool
             and (row["registered"] is None or type(row["registered"]) is bool)
             and (code is None or (tested and type(code) is int and 100 <= code <= 599)),
             "Invalid D3 position or result type")
    if key in EXCLUDED:
        _require(not tested and reason == EXCLUDED[key], "Unexpected excluded result")
    elif code is None:
        _require(reason in (READ_ERRORS if tested else CONNECTION_ERRORS)
                 or (not tested and key in PAGES and reason == PAGES[key][2]),
                 "Missing reason for absent result")
    else:
        _require(reason == (None if code == 200 else "non_200"), "Inconsistent D3 response")
    if code != 200:
        _require(content == "unobserved" and items is None and row["usable"] is None,
                 "Unexpected content without a 200 response")
    else:
        if "total" in row:
            _require(not key.endswith("/") and key not in STATUS_ONLY and _count(row["total"]),
                     "Invalid collection total")
            fields.add("total")
        if content in ("empty", "nonempty"):
            _require(key not in STATUS_ONLY and _count(items) and bool(items) == (content == "nonempty")
                     and items <= row.get("total", items), "Invalid D3 collection count")
            fields.update(FACTS.get(key, ()))
            _validate_facts(key, row)
        else:
            _require(row["usable"] is None and (items is None or _count(items))
                     and ((key in STATUS_ONLY and content == "status_only" and items is None)
                          or (key not in STATUS_ONLY and (content == "unexpected" or
                              (content == "count_only" and items is None and "total" in row)))),
                     "Invalid D3 content class")
    _require(set(row) == fields, "Unexpected D3 fields")
    return dict(registered=row["registered"], tested=tested, rudi_status=code, reason=reason,
                content=content, items=items, usable=row["usable"],
                facts={k: row[k] for k in sorted(FACTS.get(key, set()) | {"total"}) if k in row})


def _matrix_column(data, sample):
    registry = data["registry"]
    size, code = registry["items"], registry["status"]
    _require(set(registry) == {"tested", "status", "items", "reason"} and type(registry["tested"]) is bool
             and (code is None or (registry["tested"] and type(code) is int and 100 <= code <= 599)),
             "Invalid registry sample")
    if code is None:
        reasons = READ_ERRORS if registry["tested"] else CONNECTION_ERRORS
    elif code == 200:
        reasons = {None} if _count(size) else {"invalid_registry"}
    else:
        reasons = {"non_200"}
    _require(registry["reason"] in reasons and (size is None or (code == 200 and _count(size))),
             "Inconsistent registry evidence")
    checks = data["checks"]
    services, cells = {}, []
    for i, key in enumerate(PATHS, 1):
        cell = _cell(key, i, checks[key])
        service = key.rpartition("/")[0]
        present = cell["registered"]
        _require((present is None) == (size is None) and services.setdefault(service, present) is present,
                 "Conflicting registration evidence")
        cells.append(cell)
    registered = sum(v is True for v in services.values()) if size is not None else None
    _require(size is None or registered <= size, "Catalog registration exceeds registry size")
    sources = checks["/entertainmentcontrol/sources"]
    players, browsers = checks["/media/players"], checks["/media/browsers"]
    entries = players.get("usb_entries")
    for key, ready in (("/media/browserlistentries", browsers["usable"] is True),
                       ("/media/playviewentries", entries is not None)):
        row = checks[key]
        _require((not ready or sources.get("usb_ready") is True)
                 and (not row["tested"] or ready) and (row["reason"] != PAGES[key][2] or not ready),
                 "Contradictory USB page prerequisite")
    group = checks["/entertainmentcontrol/groups"]
    _require((not sources.get("main_active") or group["usable"] is True)
             and (not group.get("main_group_resolved") or checks["/entertainmentcontrol/targets"]["usable"] is True),
             "Unresolved MAIN group")
    summary = _summary(checks)
    _require(json.dumps(data["summary"], sort_keys=True) == json.dumps(summary, sort_keys=True),
             "D3 summary differs from its rows")
    tuners, stations = checks["/radio/tuners"], checks["/radio/stations"]
    page = checks["/media/playviewentries"]
    sample.update(registry_count=size, registry_status=code, registered_catalog_services=registered,
                  summary=summary, rudi_codes=dict(Counter(str(c["rudi_status"]) for c in cells
                                                           if c["rudi_status"] is not None)),
                  main_active=sources.get("main_active"), usb_ready=sources.get("usb_ready"),
                  usb_entries=entries, fm_matches=stations.get("virtual_fm"),
                  fm_catalog_observed=bool(tuners["registered"] and tuners["content"] == "nonempty"
                                           and stations["usable"]),
                  usb_queue_observed=bool(players["usable"] and page["usable"]
                                          and page["items"] == min(entries, PAGES["/media/playviewentries"][1])))
    return cells


def _playback(root, central_path, samples, identities):
    """Relate a closed preparation read and the first central USB read to D3, without scoring them."""
    if __package__:
        from . import radio_proof as proof, retention
    else:
        import radio_proof as proof
        import retention

    def read(path):
        with retention.reader(path) as stream:
            data = stream.read((1 << 20) + 1)
        _require(len(data) <= 1 << 20, "Oversized playback evidence")
        return json.loads(data, object_pairs_hook=_unique), sha256(data).hexdigest()

    run = root.name
    _require(re.fullmatch(r"L[0-9]{3,5}", run) and re.fullmatch(run + r"-central[0-9]*\.json", central_path.name),
             "Expected one closed run and matching central report")
    retention.check_run(root)
    args = read(root / "experiment.json")[0]["args"]
    arm = read(root / "arm.json")[0]
    status, boot = arm["status"], arm["boot"]
    browser = read(root / "browser.json")[0]
    host = read(root / "host.json")[0]
    start, = (t for t, key in host if key == "qemu.launch")
    stop, = (t for t, key in host if key == "observation.end")
    opened = browser["started_us"]
    _require(args["name"] == browser["run"] == run and args["attach"] == status["boot"] == boot
             and re.fullmatch(r"A[0-9]{3,5}", boot) and status["phase"] == "available"
             and status["ready"] is True and browser["source"] == "P3853 BrowserFpk"
             and browser["running"] is False and not browser.get("error")
             and re.fullmatch(r"[0-9]+-[0-9]+", browser["instance"])
             and proof.ordered(status["started_us"], status["host_us"], arm["attached_us"], start,
                               opened, stop, browser["stopped_us"]), "Invalid closed playback session")
    prep, prep_hash = read(root / "radio" / "prep-rudi.json")
    central, central_hash = read(central_path)
    _require(all(d["run"] == run and d["instance"] == browser["instance"] and d["clock"] == "CLOCK_MONOTONIC"
                 for d in (prep, central)) and central["actor"] == "Playwright pointer"
             and central["action"] == "USB Passion paused to Urban" and central["profile"] == "HYBRID A1",
             "Mismatched playback evidence")
    # The first central sample is taken before any browser action. It can
    # survive a failed pixel test and never implies that the planned click ran.
    initial = central["usb"][0]
    a, b = prep["start_us"], prep["end_us"]
    c, d = initial["us"]
    row = prep["reading"]
    _require(proof.ordered(opened, a, row["host_us"], b, c, d, stop)
             and 0 < b - a <= proof.FRESH_US and 0 < d - c <= proof.FRESH_US
             and central["status"] in ("observed", "insufficient"), "Invalid playback timing")
    _require(proof.active(row, "USB") and row["fileName"] == "TRACK07.WAV"
             and all(_count(row[k]) and row[k] == v for k, v in (
                 ("playviewListEntryIndex", 6), ("numberOfPlayviewListEntries", 10), ("totalPlayTime", 15)))
             and row["playbackState"] in ("PAUSED", "PLAYING")
             and _count(row["currentPlaytime"]) and row["currentPlaytime"] <= 15,
             "Unexpected USB preparation")
    _require(_count(initial["track"]) and initial["track"] == 7 and initial["state"] in ("PAUSED", "PLAYING")
             and _count(initial["duration_s"]) and initial["duration_s"] == 15
             and _count(initial["position_s"]) and initial["position_s"] <= 15, "Invalid central USB reading")
    same = row["playbackState"] == initial["state"] == "PAUSED" and row["currentPlaytime"] == initial["position_s"]
    links = []
    for sample in samples:
        link = dict(file=sample["file"], relation="other_boot", pause_during_probe=None)
        links.append(link)
        if not sample["file"].startswith(boot + "/"):
            continue
        if "run_endpoints" not in sample:
            link["relation"] = "missing_run_metadata"
            continue
        _require(identities[(boot, "birth")] == status["birth"]
                 and identities[(boot, "origin")] == status["started_us"], "Playback ARM identity mismatch")
        lo, hi = sample["interval_us"]
        if sample["run_endpoints"] != [run, run]:
            link["relation"] = ("before_attachment" if hi < arm["attached_us"]
                                else "run_endpoints_not_matched")
            continue
        _require(opened <= lo < hi <= stop, "D3 interval outside its recorded run")
        bracket = b < lo and hi < c
        link.update(relation="inside_run", prep_to_probe_us=lo - b, probe_to_readback_us=c - hi,
                    bracketed=bracket, fresh_matching_pause=bracket and same and c - b <= proof.FRESH_US)
    return dict(run=run, boot=boot, scope="Two USB observations only; no continuous state, pixels or PCM",
                clock="CLOCK_MONOTONIC", attached_us=arm["attached_us"], track=7, duration_s=15,
                prep=dict(sha256=prep_hash, interval_us=[a, b], state=row["playbackState"],
                          position_s=row["currentPlaytime"]),
                initial=dict(sha256=central_hash, interval_us=[c, d], state=initial["state"],
                             position_s=initial["position_s"], central_status=central["status"]),
                matched_pause_endpoints=same, gap_us=c - b, freshness_limit_us=proof.FRESH_US, links=links)


def compare(paths, *, summary=False, playback=None):
    """Align strict D3 snapshots by endpoint, never by position alone or by a union of boots."""
    catalog = "".join(f"{p.rpartition('/')[0]}\t/{p.rpartition('/')[2]}\n" for p in PATHS)
    _require(sha256(catalog.encode()).hexdigest() == CATALOG_SHA256, "D3 catalog changed")
    names, digests, identities, intervals = set(), set(), {}, set()
    samples, columns = [], []
    for path in paths:
        data, sample, identity = _detail_file(path)
        _require(sample["file"] not in names and sample["sha256"] not in digests, "Duplicate D3 sample")
        names.add(sample["file"])
        digests.add(sample["sha256"])
        if "interval_us" in sample:
            stamp = (path.parent.name, *sample["interval_us"])
            _require(stamp not in intervals, "Duplicate D3 interval")
            intervals.add(stamp)
        for field, value in zip(("birth", "origin"), identity):
            if value is not None:
                _require(identities.setdefault((path.parent.name, field), value) == value,
                         "Mixed boot identities or clock origins")
        columns.append(_matrix_column(data, sample))
        samples.append(sample)
    _require(samples, "No D3 samples")
    rows = []
    for i, (key, values) in enumerate(zip(PATHS, zip(*columns)), 1):
        comparison = ("historical_skip" if i == 23 else "excluded" if key in EXCLUDED else
                      "usb_specific_query" if key in PAGES else "same_endpoint_only")
        rows.append(dict(position=i, endpoint=key, comparison=comparison, values=values))
    # Counts of observations, not the score of a hypothetical combined boot.
    totals = Counter()
    for sample in samples:
        totals.update(sample["rudi_codes"])
    observations = {k: sum(s["summary"][k] for s in samples)
                    for k in ("tested", "not_tested", "nonempty", "empty", "usable", "timeouts")}
    observations.update(samples=len(samples), rudi_codes=dict(totals))
    result = dict(catalog_sha256=CATALOG_SHA256, positions=len(PATHS), observations=observations,
                  catalog_services=len({p.rpartition("/")[0] for p in PATHS}),
                  historical=dict(reported_200=44, errors=5, skipped=3, registry_claim=51,
                                  comparable=False, registry_paths_available=False, per_endpoint_codes_available=False,
                                  score=None, reason="Missing message types, different scope, queries and deadlines"),
                  http_status=None, transport="RUDI over WebSocket; HTTP status not recorded",
                  samples=samples, never_tested=[r["endpoint"] for r in rows
                                                 if not any(v["tested"] for v in r["values"])])
    if not summary:
        result["matrix"] = rows
    if playback:
        result["playback"] = _playback(*playback, samples, identities)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--compare", nargs="+", type=Path, metavar="FILE", help="Compare saved D3 samples offline")
    parser.add_argument("--summary", action="store_true", help="Omit per-endpoint values from --compare")
    parser.add_argument("--playback", nargs=2, type=Path, metavar=("RUN_DIR", "CENTRAL_JSON"),
                        help="Separately compare the closed run's prep-rudi and initial central USB sample")
    args = parser.parse_args()
    if (args.summary or args.playback) and not args.compare:
        parser.error("--summary and --playback require --compare")
    if args.compare:
        try:
            print(json.dumps(compare(args.compare, summary=args.summary, playback=args.playback),
                             indent=2, allow_nan=False))
        except (ValueError, KeyError, IndexError, TypeError, RecursionError, OSError):
            parser.error("Expected distinct, consistent D3 samples and closed playback evidence when requested")
    else:
        print(json.dumps(check()))
