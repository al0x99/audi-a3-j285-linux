"""SIMULATED units of an Audi A3 8Y. Topology from ECU_MATRIX.md, behaviour from K2, K3 and I01 to I04.

Control names, defaults and ranges come from lab.ecu where it defines them.
Thresholds, timing and tones are lab conventions, not Audi data. Attribution
of a value to a unit follows the documented bus, not a decoded message.
"""
from .. import dynamics
from ..ecu import DARK_LUX, DOORS, HALF_BLINK_MS, KEYS, SEATS, EcuState, _validate
from .climate import Climate
from .core import Unit


_SIDES = ("FL", "FR", "RL", "RR")
SECTORS = tuple(f"{end}.{spot}" for end in ("front", "rear")
                for spot in ("left", "center_left", "center_right", "right"))
WIPER = ("off", "intermittent", "low", "high")
_WIPES_MS = {"intermittent": (6000, 1500), "low": (1500, 1500), "high": (1000, 1000)}
_ZONES_CM = ((30, "continuous"), (60, "fast"), (120, "slow"))
_PARK_KMH = 10
_PICTURE_MS = 500
_DEFAULTS = EcuState()._values


def _shared(*names):
    """Controls already defined by lab.ecu, with its default and its validator."""
    def check(name):
        def valid(value):
            try:
                _validate(name, value)
            except ValueError:
                return False
            return True
        return valid
    return {name: (_DEFAULTS[name], check(name)) for name in names}


def _number(value, low, high):
    return value, lambda v: type(v) in (int, float) and low <= v <= high


def _step(value, high):
    return value, lambda v: type(v) is int and 0 <= v <= high


def _choice(*options):
    return options[0], lambda v: isinstance(v, str) and v in options


def _switch(value=False):
    return value, lambda v: type(v) is bool


class Plant:
    """Physical car: motion from lab.dynamics or a prescribed sample, plus the cabin.

    The vehicle command prescribes the motion until a pedal, the selector or
    the slope changes. The trajectory of lab.dynamics then starts from rest.
    """

    _CONTROLS = ("ignition", "selector", "throttle", "brake", "drive_mode", "grade_pct", "ambient_c")

    def __init__(self):
        self._trip = dynamics.Trip.cold()
        self._cabin_c = 20.0
        self._prescribed = None
        self._driver = None
        self._accepted = "P"
        self.sample = None
        self._publish()

    def check(self, sample):
        _validate("vehicle", sample)

    def prescribe(self, sample):
        """None holds both dials at zero, like the zero command of lab.ecu."""
        self._prescribed = dict(sample) if sample else dict(speed_kmh=0, tach_rpm=0)
        self._publish()

    def _select(self, values):
        """P, R and D need standstill, leaving P or N also needs the brake."""
        wanted, now = values["selector"], self._accepted
        moving = self._trip.speed_kmh > 0
        same_way = {now, wanted} <= {"D", "S"} or wanted == "N"
        returning = now == "N" and wanted in ("D", "S") and self._trip.direction > 0
        if wanted != now and values["ignition"] and (
                moving and (same_way or returning) or not moving and (values["brake"] or wanted in ("P", "N"))):
            self._accepted = wanted

    def advance(self, dt_ms, values, outputs):
        controls = {k: values[k] for k in self._CONTROLS}
        pedals = {k: controls[k] for k in ("selector", "throttle", "brake", "grade_pct")}
        if self._driver is not None and pedals != self._driver and self._prescribed is not None:
            self._prescribed = None
        self._driver = pedals
        if self._prescribed is None:
            self._select(values)
            controls["selector"] = self._accepted
            self._trip = self._trip.advance(dt_ms, dynamics.Driver(**controls))
        # Without its control unit the blower stops, the cabin keeps drifting.
        fan = outputs.get("J979") or dict(effective_fan_step=0, target_c=20, thermal_enabled=False)
        # J979 reports a missing setpoint with the blower off. Preserve that fault on the bus.
        target = self._cabin_c if fan["target_c"] is None else fan["target_c"]
        self._cabin_c, _ = Climate(target, fan["effective_fan_step"], fan["thermal_enabled"]).advance(
            self._cabin_c, dt_ms / 1000, ambient_c=values["ambient_c"],
            open_doors=sum(values["door." + side] for side in _SIDES))
        self._publish()

    def _publish(self):
        motion = self._trip.snapshot() if self._prescribed is None else self._prescribed
        self.sample = dict(motion, cabin_c=self._cabin_c)


class J533(Unit):
    name, title = "J533", "Gateway"
    buses = ("propulsion", "chassis", "comfort", "assistance", "ethernet", "lin_wheel")
    controls = _shared("drive_mode")

    def step(self, now, car, frames):
        return dict(drive_mode=car["drive_mode"])


class J623(Unit):
    name, title = "J623", "Motore"
    buses = ("propulsion",)
    controls = dict(throttle=_number(0.0, 0, 1))

    def step(self, now, car, frames):
        p = car.plant
        return dict(tach_rpm=p["tach_rpm"], engine_running=p["tach_rpm"] > 0,
                    **{k: p.get(k) for k in ("coolant_c", "oil_c", "flow_l_h", "wheel_power_kw")})


class J743(Unit):
    name, title = "J743", "Cambio automatico"
    buses = ("propulsion",)
    controls = dict(selector=_choice("P", "R", "N", "D", "S"))

    def step(self, now, car, frames):
        p, wanted = car.plant, car["selector"]
        selector = p.get("selector")
        return dict(requested=wanted, selector=selector, gear=p.get("gear"), clutch=p.get("clutch"),
                    refused=None if None in (selector, wanted) else selector != wanted,
                    reverse_confirmed=p.get("reverse_confirmed") if selector is None else selector == "R")


class J104(Unit):
    name, title = "J104", "ABS e velocità"
    buses = ("chassis",)
    controls = dict(brake=_number(0.0, 0, 1), grade_pct=_number(0.0, -30, 30))

    def step(self, now, car, frames):
        p = car.plant
        return dict(speed_kmh=p["speed_kmh"], standstill=p["speed_kmh"] == 0,
                    brake_pressed=p.get("brake_pressed") if "brake" not in p else p["brake"] > 0)


class J453(Unit):
    """Counting presses lets a reader see an edge once and never replay a lost one."""
    name, title = "J453", "Tasti del volante"
    buses = ("lin_wheel",)
    controls = _shared("key")

    def __init__(self):
        self.presses, self.last_key, self._level = 0, None, None

    def reset(self):
        self._level = None

    def step(self, now, car, frames):
        level = car["key"]
        if self._level == "released" and level in KEYS:
            self.presses, self.last_key = self.presses + 1, level
        self._level = level
        return dict(key=level, presses=self.presses, last_key=self.last_key)


class J527(Unit):
    name, title = "J527", "Piantone e leve"
    buses = ("lin_body",)
    controls = dict(_shared("turn", "high_beam"), wiper=_choice(*WIPER), wheel_heat=_step(0, 3))
    senses = ("ignition",)

    def step(self, now, car, frames):
        return dict(turn=car["turn"], high_beam=car["high_beam"], wiper=car["wiper"],
                    wheel_heat=car["wheel_heat"] if car["ignition"] else 0)


def _both(a, b):
    """Three-valued and: one known False decides, otherwise None is unknown."""
    return False if a is False or b is False else None if None in (a, b) else True


def lighting(now: int, blink_start: int, values: dict, any_open: bool | None) -> dict:
    """I04 projection of validated levels. An unknown illuminance (I02) is neither dark nor bright."""
    ignition, selector = values["ignition"], values["light_selector"]
    direction = "both" if values["hazard"] else (values["turn"] or "neutral") if ignition else "neutral"
    active = direction != "neutral"
    halves, offset = divmod(now - blink_start, HALF_BLINK_MS)
    phase = active and halves % 2 == 0
    dark = None if values["ambient_lux"] is None else values["ambient_lux"] < DARK_LUX
    low = _both(ignition, selector == "low" or selector == "auto" and dark)
    lamps = dict(
        left=phase and direction in ("left", "both"), right=phase and direction in ("right", "both"),
        position=selector == "position" or low, low_beam=low, high_beam=_both(low, values["high_beam"]),
        daytime_running=_both(ignition, selector == "auto" and (None if dark is None else not dark)),
        rear_fog=_both(low, values["rear_fog"]), stop=_both(ignition, values["brake_pressed"]),
        reverse=_both(ignition, values["reverse_confirmed"]))
    ambient = _both(ignition, dark)
    return dict(
        direction=direction, phase=phase, lamps=lamps,
        next_blink_ms=now + HALF_BLINK_MS - offset if active else None,
        courtesy_light=_both(values["door_contact"], any_open),
        cabin={k: None if ambient is None else values[k] if ambient else 0 for k in ("doors_pct", "cockpit_pct")})


class J519(Unit):
    """Seats and belts are grouped here as in lab.ecu. Their real source is open."""
    name, title = "J519", "Rete di bordo"
    buses = ("comfort", "lin_body")
    reads = ("J527", "J104", "J743")
    controls = dict(_shared(
        *("door." + s for s in DOORS), *("locked." + s for s in _SIDES), *("window_pct." + s for s in _SIDES),
        *("occupied." + s for s in SEATS), *("belt." + s for s in SEATS), "central_locked", "unlock_scope",
        "door_contact", "doors_pct", "cockpit_pct", "ambient_lux", "light_selector", "hazard", "ignition"),
        rear_fog=_switch())

    def __init__(self):
        self.reset()

    def reset(self):
        self._blink = self._wipe = ("neutral", 0)

    def step(self, now, car, frames):
        def group(prefix, places):
            return {place: car[f"{prefix}.{place}"] for place in places}

        doors = group("door", DOORS)
        any_open = any(doors.values())
        if not any_open and None in doors.values():
            any_open = None
        single = {k: car[k] for k in ("ignition", "hazard", "light_selector", "ambient_lux", "rear_fog",
                                      "door_contact", "doors_pct", "cockpit_pct", "central_locked", "unlock_scope")}
        levels = dict(single, turn=frames.get("J527", "turn"), high_beam=frames.get("J527", "high_beam"),
                      brake_pressed=frames.get("J104", "brake_pressed") if single["ignition"] else None,
                      reverse_confirmed=frames.get("J743", "reverse_confirmed") if single["ignition"] else None)
        lights = lighting(now, self._blink[1], levels, any_open)
        if lights["direction"] != self._blink[0]:
            self._blink = lights["direction"], now
            lights = lighting(now, now, levels, any_open)
        stalk = frames.get("J527", "wiper")
        mode = stalk if single["ignition"] and stalk else "off"
        if mode != self._wipe[0]:
            self._wipe = mode, now
        period, stroke = _WIPES_MS.get(mode, (1, 0))
        return dict(
            single, doors=doors, any_open=any_open, locked=group("locked", _SIDES),
            window_pct=group("window_pct", _SIDES), **lights,
            brake_pressed=levels["brake_pressed"], reverse_confirmed=levels["reverse_confirmed"],
            occupied=group("occupied", SEATS), belts=group("belt", SEATS),
            wiper=dict(requested=stalk, mode=mode, moving=(now - self._wipe[1]) % period < stroke),
            wheel_heat=frames.get("J527", "wheel_heat"))


class J979(Unit):
    """The cabin level is the simulated truth. No sensor value is claimed (K2)."""
    name, title = "J979", "Clima"
    buses = ("comfort",)
    reads = ("J519",)
    controls = dict(target_c=_number(21.5, 16, 30), fan_step=_step(3, 6), thermal_enabled=_switch(True),
                    ambient_c=_number(20.0, -60, 65))

    def step(self, now, car, frames):
        asked = {k: car[k] for k in self.controls}
        on = frames.get("J519", "ignition") is True and None not in asked.values()
        fan = asked["fan_step"] if on else 0
        cabin = car.plant["cabin_c"]
        _, action = Climate(asked["target_c"] or 20, fan, bool(asked["thermal_enabled"])).advance(
            cabin, 0, ambient_c=asked["ambient_c"] or 0, open_doors=0)
        return dict(asked, effective_fan_step=fan, action=action, cabin_c=cabin, measured_c=None)


class J446(Unit):
    name, title = "J446", "Ausilio al parcheggio"
    buses = ("chassis",)
    reads = ("J104", "J743")
    controls = {"park_button": _switch(), **{
        "distance_cm." + s: (None, lambda v: v is None or type(v) is int and 0 <= v <= 500) for s in SECTORS}}

    def step(self, now, car, frames):
        reverse, speed = frames.get("J743", "reverse_confirmed"), frames.get("J104", "speed_kmh")
        if reverse is None or speed is None:
            return dict(active=None, sectors=None, tone=None)
        active = reverse or bool(car["park_button"]) and speed <= _PARK_KMH
        distances = {s: car["distance_cm." + s] for s in SECTORS} if active else {}
        # Rear sectors warn in reverse only.
        zones = {s: next((zone for limit, zone in _ZONES_CM if cm is not None and cm < limit), None)
                 for s, cm in distances.items() if reverse or s.startswith("front")}
        tone = next((zone for _, zone in _ZONES_CM if zone in zones.values()), "off")
        return dict(active=active, tone=tone,
                    sectors={s: dict(distance_cm=distances[s], zone=zones[s]) for s in zones})


class J772(Unit):
    name, title = "J772", "Retrocamera"
    buses = ("assistance",)
    reads = ("J743",)

    def step(self, now, car, frames):
        reverse = frames.get("J743", "reverse_confirmed")
        return dict(streaming=reverse, picture=now // 100 if reverse else None)


class J794(Unit):
    """Expected MMI levels only. The P3853 firmware is a separate bench."""
    name, title = "J794", "MMI atteso"
    buses = ("ethernet", "a2b")
    reads = ("J533", "J519", "J979", "J446", "J772")
    controls = dict(volume=_step(10, 40), mute=_switch(), audio_source=_choice("radio", "usb", "off"))

    def step(self, now, car, frames):
        camera = frames.fresh("J772")
        picture = camera.data["picture"] if camera and now - camera.t_ms <= _PICTURE_MS else None
        parking = frames.get("J446", "active")
        body = frames.fresh("J519")
        return dict(
            page="camera" if picture is not None else "parking" if parking else "home", picture=picture,
            parking=frames.get("J446", "sectors"), doors=body and body.data["doors"], locked=body and body.data["locked"],
            climate={k: frames.get("J979", k) for k in ("target_c", "fan_step", "cabin_c", "action")},
            drive_mode=frames.get("J533", "drive_mode"),
            **{k: car[k] for k in self.controls})


class J525(Unit):
    name, title = "J525", "Amplificatore"
    buses = ("a2b",)
    reads = ("J794",)

    def step(self, now, car, frames):
        source, volume = frames.get("J794", "audio_source"), frames.get("J794", "volume")
        # Losing the head unit mutes the output, it does not hold the last level.
        enabled = source not in (None, "off") and frames.get("J794", "mute") is False
        return dict(enabled=enabled, level=volume if enabled else 0)


class J285(Unit):
    """Expected cluster levels. Only cluster.py decides what the original firmware receives."""
    name, title = "J285", "Quadro atteso"
    buses = ("ethernet",)
    reads = ("J533", "J104", "J623", "J743", "J519", "J453")

    def __init__(self):
        self.reset()

    def reset(self):
        self._menu = dict(view="classic", row=1, column=1, detail=False)
        self._wheel = None

    def _press(self, key):
        # A local three-by-three selector on a fixed simulated page (K3).
        menu = self._menu
        if key == "view":
            menu["view"] = "compact" if menu["view"] == "classic" else "classic"
        elif key == "ok":
            menu["detail"] = not menu["detail"]
        else:
            axis = "row" if key in ("up", "down") else "column"
            menu[axis] = min(2, max(0, menu[axis] + (1 if key in ("down", "right") else -1)))

    def step(self, now, car, frames):
        body = frames.fresh("J519")
        body = body.data if body else {}
        ignition = body.get("ignition")
        # Only the frame right after the previous one can carry an edge. A gap adopts the count.
        wheel, pressed = frames.fresh("J453"), None
        if wheel:
            seq, presses = self._wheel or (None, None)
            if wheel.seq - 1 == seq and wheel.data["presses"] - 1 == presses and ignition:
                pressed = wheel.data["last_key"]
                self._press(pressed)
        self._wheel = (wheel.seq, wheel.data["presses"]) if wheel else None
        doors = body.get("doors", dict.fromkeys(DOORS))
        occupied, belts = body.get("occupied"), body.get("belts")
        speed = frames.get("J104", "speed_kmh")
        fuel = car.plant if None not in (speed, frames.get("J623", "tach_rpm")) else {}
        return dict(
            speed_kmh=None if speed is None else round(speed), tach_rpm=frames.get("J623", "tach_rpm"),
            selector=frames.get("J743", "selector"), gear=frames.get("J743", "gear"),
            coolant_c=frames.get("J623", "coolant_c"), oil_c=frames.get("J623", "oil_c"),
            range_km=fuel.get("range_km"), fuel_l=car.plant.get("fuel_l"),
            menu=dict(self._menu), pressed=pressed, drive_mode=frames.get("J533", "drive_mode"),
            open_doors=[k for k, v in doors.items() if v],
            unavailable_doors=[k for k, v in doors.items() if v is None], door_warning=body.get("any_open"),
            belt_warnings=[s for s in SEATS if ignition and occupied[s] and not belts[s]] if body else None,
            lamps=body.get("lamps"), wheel_heat=body.get("wheel_heat"))


UNITS = (J533, J623, J743, J104, J453, J527, J519, J979, J446, J772, J794, J525, J285)
