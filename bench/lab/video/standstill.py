"""Confirm standstill across the viewer request and the emulated SPI input."""
import json
from pathlib import Path
import struct

# The local bench registers the original viewer and its SPI key definitions.
if __package__ == "video":
    import bench
else:
    from .. import bench
import mmi_j285_viewer as viewer
from mmi_j285_lab import MFL_KEYS


def _packet(command):
    payload = struct.pack("<IHH", command["seq"], command["speed_kmh"], command["tach_rpm"])
    return payload + (bytes([MFL_KEYS[command["key"]]]) if "key" in command else b"")


def _stationary_request(state, request):
    if (not request or state["expired"] or request["instance"] != state["instance"]
            or request["seq"] != state["pending"] or request["seq"] != state["seq"] + 1
            or request["speed_kmh"] != 0 or not 0 <= viewer.host_us() - request["host_us"] < viewer.MAX_AGE_US
            or set(request) - {"instance", "seq", "host_us", "tach_rpm", "speed_kmh", "key"}):
        return False
    if "key" in request:
        return (state.get("mfl") is True and request["key"] in MFL_KEYS
                and request["tach_rpm"] == state["tach_rpm"])
    return request["tach_rpm"] != state["tach_rpm"]


def parked(vehicle, root=None):
    """A sole RPM or wheel request at zero speed need not blank the film."""
    if vehicle is None:
        return False
    try:
        if root is None:
            base = vehicle.directory.parent
            owner = json.loads(viewer.read_private(base / "active.json", 4096))
            root = Path(owner["root"])
            if root.parent != base / "runs" / owner["run"]:
                return False
        else:
            root = Path(root)
        if not root.is_dir():
            return False
        for _ in range(3):
            state = vehicle.status()
            if not state or state["speed_kmh"] != 0:
                return False
            request = vehicle.read("vehicle-request.json")
            if request and (request["instance"] != state["instance"] or request["speed_kmh"] != 0
                            or request["seq"] > state["seq"] + 1):
                return False
            # A second writer may overwrite a pending request under the same ID.
            # Check the bytes already selected for SPI as well as the viewer file.
            try:
                issued = viewer.read_private(root / "vehicle.bin", 9)
                if len(issued) not in (8, 9) or struct.unpack_from("<H", issued, 4)[0] != 0:
                    return False
            except FileNotFoundError:
                issued = None
            # A harmless RPM acknowledgement can land between the two reads.
            # Re-sample only if every observed speed was zero.
            after = vehicle.status()
            updated = vehicle.read("vehicle-request.json")
            if (not after or after["instance"] != state["instance"] or after["speed_kmh"] != 0
                    or not state["seq"] <= after["seq"] <= state["seq"] + 1):
                return False
            if updated != request and (not updated or updated["speed_kmh"] != 0
                                       or updated["instance"] != state["instance"]
                                       or updated["seq"] != after["seq"] + 1
                                       or (request and request["seq"] == updated["seq"])):
                return False
            if after != state or updated != request:
                continue
            allowed = {_packet(state) if state["seq"] else None}
            if "pending" in state:
                if not _stationary_request(state, request):
                    return False
                allowed.add(_packet(request))
            elif request and _packet(request) not in allowed:
                return False
            return issued in allowed
        return False
    except (OSError, ValueError, KeyError, TypeError, struct.error):
        return False
