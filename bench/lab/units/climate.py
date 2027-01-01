"""SIMULATED single-zone cabin from I03. All gains are lab assumptions.

There is no calibration to J979 or to an observed cabin temperature.
"""
from dataclasses import dataclass
from math import exp, expm1


# Reporting tolerance only. Do not feed rounding back into the thermal model.
_IDLE_TOLERANCE_C = 1e-8


@dataclass(frozen=True, slots=True)
class Climate:
    target_c: float = 21.5
    fan_step: int = 3
    thermal_enabled: bool = True

    def advance(self, cabin_c: float, dt_s: float, *, ambient_c: float, open_doors: int) -> tuple[float, str]:
        """Exact solution for constant inputs. Return the cabin level and the actuator action."""
        # Rates in 1/s. Leakage, open doors and fresh air act in parallel.
        outside = 1 / 3600 + open_doors / 180 + self.fan_step / 21600
        control = self.fan_step / 1200 if self.thermal_enabled else 0.0
        rate = outside + control
        equilibrium = ambient_c + (self.target_c - ambient_c) * (control / rate)
        # Anchor small changes at the initial value and long waits at equilibrium.
        elapsed = rate * dt_s
        if elapsed < 0.5:
            cabin = cabin_c + (cabin_c - equilibrium) * expm1(-elapsed)
        else:
            cabin = equilibrium + (cabin_c - equilibrium) * exp(-elapsed)
        error = self.target_c - cabin
        if not self.fan_step:
            action = "off"
        elif not self.thermal_enabled:
            action = "ventilating"
        elif abs(error) <= _IDLE_TOLERANCE_C:
            action = "idle"
        else:
            action = "heating" if error > 0 else "cooling"
        return cabin, action
