"""Tabular scenarios: time in ms, label, command, value and expected SIMULATED levels.

An expectation key is UNIT.field, with state, missing, dropped and lost taken
from the unit status. The same rows drive the offline check and lab.units.live.
"""
from ..ecu import TTL_MS
from .core import BOOT_MS, Network
from .models import UNITS, Plant


CRUISE = dict(source="SIMULATED", ignition=True, speed_kmh=64, tach_rpm=1990, gear=4, selector="D",
              brake_pressed=False)
_READY = {"J285.speed_kmh": 64, "J285.tach_rpm": 1990, "J285.selector": "D", "J285.gear": 4}


def _faults():
    """Lose one source at a time at constant speed. The rest must not move."""
    rows = [(0, "base", "vehicle", CRUISE, _READY)]
    lost = (("J623", "missing", ("tach_rpm",)), ("J104", "missing", ("speed_kmh",)),
            ("J743", "missing", ("selector", "gear")), ("J104", "stale", ("speed_kmh",)),
            ("propulsion", "off", ("tach_rpm", "selector", "gear")),
            ("J533", "missing", ("speed_kmh", "tach_rpm", "selector", "gear")))
    t = 0
    for target, kind, fields in lost:
        t += 12_000
        rows += [(t, f"{target} {kind}", "fault", (target, kind), _READY),
                 (t + TTL_MS, None, "tick", None, _READY),
                 (t + TTL_MS + 100, None, "tick", None, {**_READY, **{f"J285.{f}": None for f in fields}})]
        t += 12_000
        rows += [(t, f"{target} back", "clear", target, {}),
                 (t + BOOT_MS + 100, None, "tick", None, {**_READY, "J285.state": "ready"})]
    return [*rows, (t + 10_000, "end", "zero", None, {"J285.speed_kmh": 0, "J285.tach_rpm": 0})]


def _drive():
    """Start, reverse, seven gears, VIEW in both directions and a stop."""
    return [
        (0, "P", "ignition", True, {"J285.tach_rpm": lambda v: v is not None, "J285.selector": "P"}),
        (6_000, "refused R", "selector", "R", {"J743.selector": "P", "J743.refused": True, "J772.streaming": False}),
        (8_000, "R", "brake", 0.5, {}),
        (8_100, None, "tick", None, {"J285.selector": "R", "J743.refused": False, "J794.page": "camera",
                                     "J519.lamps": lambda v: v["reverse"] and v["stop"]}),
        (16_000, "N", "selector", "N", {}),
        (16_100, None, "tick", None, {"J285.selector": "N", "J794.page": "home", "J794.picture": None}),
        (24_000, "D", "selector", "D", {}),
        (32_000, "accelerate", "brake", 0.0, {"J285.selector": "D", "J285.speed_kmh": 0}),
        (32_000, None, "throttle", 0.5, {}),
        (47_000, "VIEW", "key", "view", {"J285.pressed": "view", "J285.menu": lambda m: m["view"] == "compact"}),
        (47_500, None, "key", "released", {"J285.pressed": None}),
        (59_000, "VIEW back", "key", "view", {"J285.menu": lambda m: m["view"] == "classic"}),
        (59_500, None, "key", "released", {}),
        (75_000, "coast", "throttle", 0.0, {"J285.speed_kmh": lambda v: v > 100}),
        (76_000, None, "tick", None, {"J285.gear": 7}),
        (85_000, "brake", "brake", 0.25, {}),
        (105_000, "standstill", "tick", None, {"J285.speed_kmh": 0, "J285.selector": "D"}),
        (106_000, "S", "selector", "S", {}),
        (114_000, "P again", "selector", "P", {}),
        (122_000, "end", "tick", None, {"J285.selector": "P", "J285.speed_kmh": 0}),
    ]


def _body():
    """Doors, lights, stalks, wipers and cabin. Nothing here reaches the firmware."""
    lamp = lambda **want: lambda lamps: all(lamps[k] is v for k, v in want.items())
    return [
        (0, "door", "door.RL", True, {"J285.open_doors": ["RL"], "J519.courtesy_light": True, "J794.doors": lambda d: d["RL"]}),
        (1_000, "hatch", "door.hatch", True, {"J285.open_doors": ["RL", "hatch"]}),
        (1_500, None, "door.hatch", False, {"J285.open_doors": ["RL"]}),
        (2_000, "contact lost", "fault", ("door.RL", "invalid"),
         {"J285.unavailable_doors": ["RL"], "J285.door_warning": None, "J519.courtesy_light": None}),
        (2_500, None, "door.RL", False, {"J285.door_warning": None}),
        (3_000, None, "clear", "door.RL", {"J285.door_warning": False, "J285.unavailable_doors": []}),
        (4_000, "lock", "locked.FL", True, {"J519.locked": lambda v: v == dict(FL=True, FR=False, RL=False, RR=False)}),
        (4_500, "window", "window_pct.FR", 40, {"J519.window_pct": lambda v: v["FR"] == 40 and v["FL"] == 0}),
        (5_000, "left", "turn", "left", {"J285.lamps": lamp(left=True, right=False), "J285.open_doors": []}),
        (5_500, None, "tick", None, {"J285.lamps": lamp(left=False, right=False)}),
        (6_000, "hazard", "hazard", True, {"J285.lamps": lamp(left=True, right=True)}),
        (6_500, None, "tick", None, {"J285.lamps": lamp(left=False, right=False)}),
        (7_000, "right", "turn", "right", {"J285.lamps": lamp(left=True, right=True)}),
        (7_500, None, "hazard", False, {"J285.lamps": lamp(left=False, right=True)}),
        (8_000, "stalk lost", "fault", ("lin_body", "off"), {"J285.lamps": lamp(right=False), "J519.state": "ready"}),
        (8_000 + TTL_MS + 100, None, "tick", None,
         {"J519.state": "degraded", "J519.missing": ["J527"], "J285.lamps": lamp(left=False, right=False),
          "J527.state": "bus_off"}),
        (12_000, None, "clear", "lin_body", {}),
        (12_100, None, "tick", None, {"J285.lamps": lamp(right=True), "J519.state": "ready"}),
        (13_000, None, "turn", "neutral", {"J285.lamps": lamp(left=False, right=False)}),
        (14_000, "dark", "ambient_lux", 30, {"J285.lamps": lamp(low_beam=True, daytime_running=False)}),
        (14_500, None, "high_beam", True, {"J285.lamps": lamp(high_beam=True)}),
        (15_000, None, "ambient_lux", 1000, {"J285.lamps": lamp(high_beam=False, daytime_running=True)}),
        (16_000, "wiper", "wiper", "low", {"J519.wiper": lambda w: w["moving"]}),
        (17_000, None, "wiper", "intermittent", {"J519.wiper": lambda w: w["moving"]}),
        (19_000, None, "tick", None, {"J519.wiper": lambda w: not w["moving"]}),
        (23_000, None, "tick", None, {"J519.wiper": lambda w: w["moving"]}),
        (24_000, None, "wiper", "off", {"J519.wiper": lambda w: not w["moving"]}),
        (25_000, "wheel heating", "wheel_heat", 2, {"J527.wheel_heat": 2, "J285.wheel_heat": 2}),
        (26_000, "climate", "target_c", 26, {"J979.action": "heating", "J979.measured_c": None}),
        (146_000, None, "tick", None, {"J979.cabin_c": lambda c: 21 < c < 26}),
        (146_100, "lost setpoint", "fault", ("target_c", "invalid"),
         {"J979.target_c": None, "J979.effective_fan_step": 0}),
        (146_200, None, "clear", "target_c", {"J979.target_c": 26, "J979.action": "heating"}),
        (147_000, "belt", "occupied.FL", True, {"J285.belt_warnings": ["FL"]}),
        (147_500, None, "belt.FL", True, {"J285.belt_warnings": []}),
        (148_000, "ignition off", "ignition", False,
         {"J979.effective_fan_step": 0, "J527.wheel_heat": 0, "J285.lamps": lamp(low_beam=False, daytime_running=False)}),
        (149_000, "power off", "power", False, {"J519.state": "off", "J285.speed_kmh": None}),
        (150_000, None, "power", True, {"J519.state": "booting"}),
        (150_000 + BOOT_MS, None, "tick", None, {"J285.state": "ready", "J285.door_warning": False}),
    ]


def _manoeuvre():
    """Reverse with parking aid and camera, then lose each source."""
    near = lambda zone: lambda s: s["rear.left"]["zone"] == zone
    return [
        (0, None, "distance_cm.rear.left", 90, {"J446.active": False, "J446.tone": "off"}),
        (500, None, "ignition", True, {}),
        (1_000, None, "brake", 0.5, {}),
        (1_100, "R", "selector", "R", {}),
        (1_200, None, "tick", None, {"J794.page": "camera", "J446.tone": "slow", "J794.parking": near("slow")}),
        (2_000, None, "distance_cm.rear.left", 45, {"J446.tone": "fast"}),
        (3_000, None, "distance_cm.rear.left", 20, {"J446.tone": "continuous", "J525.enabled": True}),
        (4_000, "camera hangs", "fault", ("J772", "stale"), {"J794.page": "camera"}),
        (4_600, None, "tick", None, {"J794.page": "parking", "J794.picture": None, "J794.parking": near("continuous")}),
        (6_000, None, "clear", "J772", {"J794.page": "camera"}),
        (7_000, "parking aid missing", "fault", ("J446", "missing"), {"J794.page": "camera"}),
        (7_000 + TTL_MS + 100, None, "tick", None, {"J794.parking": None, "J794.missing": ["J446"], "J794.page": "camera"}),
        (10_000, None, "clear", "J446", {}),
        (10_000 + BOOT_MS, None, "tick", None, {"J794.parking": near("continuous"), "J794.state": "ready"}),
        (11_000, "gearbox missing", "fault", ("J743", "missing"), {}),
        (11_000 + TTL_MS + 100, None, "tick", None,
         {"J446.active": None, "J772.streaming": None, "J794.page": "home", "J285.selector": None}),
        (15_000, None, "clear", "J743", {}),
        (15_000 + BOOT_MS + 100, None, "tick", None, {"J794.page": "camera"}),
        (16_000, "mute", "mute", True, {"J525.enabled": False, "J525.level": 0}),
        (16_500, None, "mute", False, {"J525.level": 10}),
        (17_000, "head unit missing", "fault", ("J794", "missing"), {}),
        (17_000 + TTL_MS + 100, None, "tick", None, {"J525.enabled": False, "J525.state": "degraded"}),
        (20_000, None, "clear", "J794", {}),
        (21_000, "queue bound", "fault", ("J794", "stale"), {}),
        (36_000, None, "tick", None, {"J794.queued": lambda n: n == 32, "J794.dropped": lambda n: n > 0}),
        (37_000, None, "clear", "J794", {"J794.queued": 0, "J794.page": "camera"}),
        (38_000, "N", "selector", "N", {}),
        (38_100, None, "tick", None, {"J794.page": "home", "J446.active": False}),
    ]


# Prescribed vehicle samples. Route and call labels are cues, not phone events.
# Seconds, label, km/h, rpm, gear, indicator, audio changes.
_REROUTE = [
    (0, 'Piazza di Borgofonte', 0, 820, 0, 'neutral', {'audio_source': 'off'}),
    (12, 'Partenza', 18, 2254, 1, 'neutral', {}),
    (24, 'Uscita dal paese', 32, 2309, 2, 'neutral', {}),
    (42, 'Ponte chiuso', 20, 2504, 1, 'neutral', {}),
    (48, 'Primo ricalcolo', 25, 1804, 2, 'neutral', {}),
    (60, 'Via del Mulino', 16, 2003, 1, 'left', {}),
    (66, 'Mulino', 28, 2020, 2, 'neutral', {}),
    (81, 'Provinciale', 52, 2288, 3, 'neutral', {}),
    (105, 'Coda alla stazione', 44, 1936, 3, 'neutral', {}),
    (117, 'Secondo ricalcolo', 32, 2309, 2, 'neutral', {}),
    (132, 'Prima uscita', 18, 2254, 1, 'right', {}),
    (138, 'Salita', 30, 2164, 2, 'neutral', {}),
    (156, 'Valico', 48, 2112, 3, 'neutral', {}),
    (189, 'Ingresso a Valleverde', 35, 2525, 2, 'neutral', {}),
    (207, 'Piazza del Comune', 14, 1753, 1, 'left', {}),
    (213, 'Ricerca parcheggio', 10, 1252, 1, 'neutral', {}),
    (228, 'Sosta', 0, 820, 0, 'neutral', {}),
    (240, 'Fine guida', 0, 820, 0, 'neutral', {}),
]

_PHONE = [
    (0, 'Musica USB', 0, 820, 0, 'neutral', {'audio_source': 'usb', 'volume': 16}),
    (12, 'Partenza', 20, 2504, 1, 'neutral', {}),
    (30, 'Chiamata di Sara', 42, 1848, 3, 'neutral', {'mute': True}),
    (39, 'Risposta in vivavoce', 45, 1980, 3, 'neutral', {}),
    (63, 'Messaggio di Luca', 48, 2112, 3, 'neutral', {}),
    (81, 'Fine chiamata', 40, 1760, 3, 'neutral', {'mute': False}),
    (96, 'Lettura a voce', 33, 2381, 2, 'neutral', {'volume': 5}),
    (108, 'Fine lettura', 28, 2020, 2, 'neutral', {'volume': 16}),
    (120, 'Svolta in via Roma', 15, 1878, 1, 'right', {}),
    (126, 'Via Roma', 24, 1732, 2, 'neutral', {}),
    (144, 'Chiamata di Paolo', 38, 2742, 2, 'neutral', {'mute': True}),
    (153, 'Rifiuto a voce', 40, 1760, 3, 'neutral', {'mute': False}),
    (171, 'Nuovo messaggio', 36, 2597, 2, 'neutral', {'volume': 5}),
    (177, 'Notifica chiusa', 34, 2453, 2, 'neutral', {'volume': 16}),
    (192, 'Passaggio alla radio', 22, 1587, 2, 'neutral', {'audio_source': 'radio'}),
    (207, 'Ingresso in piazza', 12, 1503, 1, 'left', {}),
    (213, 'Parcheggio', 8, 1002, 1, 'neutral', {}),
    (228, 'Sosta e lettura', 0, 820, 0, 'neutral', {'mute': True}),
    (240, 'Fine ascolto', 0, 820, 0, 'neutral', {'audio_source': 'off', 'mute': False}),
]


def _lamps(direction):
    return lambda data: (data["left"], data["right"]) == (direction == "left", direction == "right")


def _journey(events):
    rows = []
    audio = dict(audio_source="radio", volume=10, mute=False)
    for second, label, speed, rpm, gear, turn, changes in events:
        ms = second * 1000
        sample = dict(source="SIMULATED", ignition=True, speed_kmh=speed, tach_rpm=rpm,
                      gear=gear, selector="D", brake_pressed=speed == 0)
        rows.append((ms, label, "vehicle", sample, {"J285.speed_kmh": speed, "J285.tach_rpm": rpm,
                                                    "J285.gear": gear, "J285.selector": "D"}))
        for key, value in changes.items():
            audio[key] = value
            rows.append((ms, None, key, value, {"J794." + key: value}))
        active = audio["audio_source"] != "off" and not audio["mute"]
        rows.append((ms, None, "turn", turn, {
            "J285.lamps": _lamps(turn), "J794.page": "home", "J794.audio_source": audio["audio_source"],
            "J794.volume": audio["volume"], "J794.mute": audio["mute"],
            "J525.enabled": active, "J525.level": audio["volume"] if active else 0,
        }))
        if turn != "neutral":
            rows.append((ms + 500, None, "tick", None, {"J285.lamps": _lamps("neutral")}))
            rows.append((ms + 1000, None, "tick", None, {"J285.lamps": _lamps(turn)}))
    return rows


SCENARIOS = {"drive": _drive, "faults": _faults, "body": _body, "manoeuvre": _manoeuvre,
             "reroute": lambda: _journey(_REROUTE), "phone": lambda: _journey(_PHONE)}


def build(name: str):
    """A fresh network and the commands without their expectations."""
    return Network(UNITS, Plant()), [row[:4] for row in SCENARIOS[name]()]


def run(name: str) -> dict:
    """Execute one scenario and compare every expectation."""
    network, results, failures = Network(UNITS, Plant()), [], []
    for t_ms, label, command, value, expected in SCENARIOS[name]():
        snapshot = network.command(t_ms, command, value)
        for key, want in expected.items():
            unit, field = key.split(".")
            status = snapshot["units"][unit]
            got = status[field] if field in status else (status["data"] or {}).get(field)
            passed = bool(want(got)) if callable(want) else got == want and type(got) is type(want)
            results.append(passed)
            if not passed:
                failures.append(dict(t_ms=t_ms, label=label, key=key, got=got,
                                     want="predicate" if callable(want) else want))
    return dict(scenario=name, source="SIMULATED", sent=False, checks=len(results), passed=sum(results),
                failures=failures)
