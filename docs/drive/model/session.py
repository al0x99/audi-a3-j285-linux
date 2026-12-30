"""One drive: the car, the road and the driver's switches, advanced in fixed steps.

The page sends pedals and commands, step() answers with the new state. Time comes
only from the number of steps, so the same inputs always give the same drive.
"""
import json

import road_dynamics
import road_world

STEP_S = road_dynamics.STEP_MS / 1000
LIGHTS = ("off", "parking", "low")
NOTE_S = 5.0
KEEP = ("speed_kmh", "tach_rpm", "gear", "selector", "ignition", "engine", "direction", "fuel_l", "level_percent",
        "range_km", "instant_l_100km", "flow_l_h", "coolant_c", "oil_c", "ambient_c", "t_ms")


def wind_grade(mps, headwind_mps):
    """Express the extra air drag of a headwind as the slope with the same force."""
    air = mps + headwind_mps
    force = road_dynamics.DRAG_N_PER_MPS2 * (air * abs(air) - mps * abs(mps))
    return 100 * force / (road_dynamics.MASS_KG * 9.80665)


class Session:
    def __init__(self):
        self.reset()

    def reset(self):
        self.car = road_dynamics.Car(fuel_l=38.0, ambient_c=20.0, coolant_c=88.0, oil_c=92.0)
        self.world = road_world.World()
        self.throttle = self.brake = self.steer = self.ground = 0.0
        self.lights, self.high, self.blink, self.turned = "off", False, None, False
        self.ambient_c, self.elapsed_s = 20.0, 0.0
        self.note, self.note_s = "", -NOTE_S

    def say(self, text):
        self.note, self.note_s = text, self.elapsed_s

    # Requests ------------------------------------------------------------------

    def pedals(self, throttle, brake, steer):
        self.throttle = min(1.0, max(0.0, float(throttle)))
        self.brake = min(1.0, max(0.0, float(brake)))
        self.steer = min(1.0, max(-1.0, float(steer)))

    def command(self, name, value):
        """Apply one switch. A refusal becomes a note for the driver."""
        try:
            self._command(name, value)
        except ValueError as error:
            self.say(f"{error}.")

    def _command(self, name, value):
        world = self.world
        if name in ("ignition", "selector"):
            # The model checks the pedal, which may have moved since its last step.
            self.car.command(dict(brake=self.brake))
        if name == "ignition":
            self._ignite()
        elif name == "selector":
            self.car.command(dict(selector=value))
        elif name == "blink" and value in ("left", "right", "hazard"):
            self.blink, self.turned = None if self.blink == value else value, False
        elif name == "lights" and value in LIGHTS:
            self.lights = value
            self.high = self.high and value == "low"
        elif name == "high":
            if value and self.lights != "low":
                raise ValueError("Switch on the low beam first")
            self.high = bool(value)
        elif name == "assist":
            world.assist = bool(value)
        elif name == "weather":
            world.weather = dict(wind_kmh=min(80.0, max(0.0, float(value["wind_kmh"]))),
                                 wind_from_deg=float(value["wind_from_deg"]),
                                 traffic=bool(value["traffic"]), night=bool(value["night"]))
            self.ambient_c = min(45.0, max(-20.0, float(value["ambient_c"])))
        elif name == "restart":
            self.reset()
        else:
            raise ValueError("Unknown command")

    def _ignite(self):
        car = self.car
        if car.ignition and car.engine != "off":
            if abs(car.mps) > 0.3:
                raise ValueError("Stop before switching off")
            car.command(dict(ignition="off"))
        else:
            car.command(dict(ignition="start"))

    # Time ----------------------------------------------------------------------

    def _step(self):
        car, world = self.car, self.world
        drag = 1.0 if world.contact() else self.ground if car.mps else 0.0
        grade = world.grade_pct() + wind_grade(car.mps, world.headwind_mps())
        car.command(dict(throttle=0.0 if drag >= 1 else self.throttle, brake=max(self.brake, drag),
                         ambient_c=self.ambient_c, grade_pct=max(-30.0, min(30.0, grade))))
        before = car.mps
        car.advance(1)
        self.ground = world.advance(STEP_S, (before + car.mps) / 2 * STEP_S, self.steer)
        self.elapsed_s += STEP_S
        for text in world.events:
            self.say(text)
        world.events.clear()
        side = {"left": -1, "right": 1}.get(self.blink)
        if side and world.steer * side > 0.25:
            self.turned = True
        elif side and self.turned and abs(world.steer) < 0.05:
            self.blink, self.turned = None, False

    def step(self, count):
        for _ in range(count):
            self._step()
        return json.dumps(self.snapshot())

    def snapshot(self):
        car = self.car.snapshot()
        return dict(at_ms=round(self.elapsed_s * 1000), world=self.world.snapshot(), car={k: car[k] for k in KEEP},
                    lamps=dict(lights=self.lights, high=self.high, left=self.blink in ("left", "hazard"),
                               right=self.blink in ("right", "hazard")),
                    blink=self.blink, inputs=dict(throttle=self.throttle, brake=self.brake, steer=self.steer),
                    trip=car["trips"]["start"],
                    note=self.note if self.elapsed_s - self.note_s < NOTE_S else "")


def route():
    return json.dumps(road_world.route())
