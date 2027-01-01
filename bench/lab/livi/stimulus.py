#!/usr/bin/env python3
"""Exercise the local LIVI Cluster with stationary SIMULATED signals in a private bench."""
import json
import math
from pathlib import Path
import subprocess
import time

OUT = Path("/evidence")
APP = "/opt/native/out/bin/livi-core"


def update(command, signals, log, start):
    args = [key + "=" + (v if isinstance(v, str) else json.dumps(v, allow_nan=False))
            for key, v in signals.items()]
    stamp = time.monotonic_ns()
    result = subprocess.run([APP, "api", command, *args], capture_output=True, timeout=4)
    print(json.dumps(dict(command=command, elapsed_ns=stamp-start, begin_ns=stamp,
                          end_ns=time.monotonic_ns(), returncode=result.returncode, signals=args)),
          file=log, flush=True)
    result.check_returncode()


def run():
    with (OUT / "input.jsonl").open("x") as log:
        begin = time.monotonic_ns()
        time.sleep(1)
        with open("/opt/values.json") as source:
            data = json.load(source)[0]["signals"]
        assert data["Vehicle.Speed"] == 0 and data["Vehicle.Powertrain.Transmission.IsParkLockEngaged"]
        update("publish", data, log, begin)
        for _ in range(2):
            time.sleep(.65)
            update("set", {"Cabin.Infotainment.HMI.Key": "clusterLayout"}, log, begin)
        start = time.monotonic()
        index = 0
        while (t := time.monotonic() - start) < 108:
            if not (52 <= t < 57 or t > 98):
                update("publish", {
                    "Vehicle.Powertrain.CombustionEngine.Speed": round(2000 + 1140 * math.sin(t)),
                    "Vehicle.Body.Lights.DirectionIndicator.Left.IsSignaling": bool(int(t * 2) % 2),
                    "Vehicle.Powertrain.FuelSystem.RelativeLevel": round(55 + 35 * math.cos(.6 * t))
                }, log, begin)
            index += 1
            time.sleep(max(0, start + index / 9 - time.monotonic()))


if __name__ == "__main__":
    run()
