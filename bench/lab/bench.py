"""Local-only adapters shared by the ARM and x86 bench processes."""
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import socket
import sys
import time

from websocket import WebSocketTimeoutException, create_connection

ROOT = Path(__file__).resolve().parents[1]
LOCAL = ROOT / ".local-mmi"
LINUX = LOCAL / "linux"
RUNS = LINUX / "runs"
LIVE = LINUX / "live"
VIEW = ROOT / "source/tools"
RUDI_PORT = 31853
PORTS = {"r.sock": (31853, 14713), "app.sock": (31854, 8080), "media.sock": (31855, 8081)}
LAB_SIGNALS = {"oil": 1, "gear": 2, "range": 3}
sys.path[:0] = [str(ROOT / "tools"), str(VIEW)]


def atomic(path, data):
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(data)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def save(path, data):
    atomic(path, (json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode())


def sha256(path):
    with path.open("rb") as src:
        return hashlib.file_digest(src, "sha256").hexdigest()


def needs_long_observer(duration_s: int, app_trace: bool) -> bool:
    # IPU can emit 20 reads/s. APP targets averaged up to 47/s on SW0088.
    # This sizes the recording. Only the trace counts can prove coverage.
    return duration_s * (50 if app_trace else 20) > 65_536


def qmp_request(path, request):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(4)
        sock.connect(str(path))
        with sock.makefile("rb") as stream:
            if "QMP" not in json.loads(stream.readline()):
                raise ValueError("Invalid QMP greeting")
            for body in [{"execute": "qmp_capabilities"}, request]:
                sock.sendall(json.dumps(body).encode() + b"\n")
                while True:
                    reply = json.loads(stream.readline())
                    if "event" not in reply:
                        break
                if "return" not in reply:
                    raise ValueError(reply)
            return reply["return"]


def qmp(path, command):
    return qmp_request(path, {"execute": "human-monitor-command",
                              "arguments": {"command-line": command}})


@contextmanager
def rudi(port=RUDI_PORT, timeout=5):
    with closing(create_connection(f"ws://127.0.0.1:{port}/", host="localhost:14713",
                                   origin="http://127.0.0.1:3853", timeout=timeout,
                                   http_no_proxy=["127.0.0.1"])) as ws:
        counter = 0

        def request(service, path, body=None, command="retrieve"):
            nonlocal counter
            counter += 1
            end = time.monotonic() + timeout
            ws.send(json.dumps(dict(type="actionRequest", service=service, path=path,
                                    requestId=counter, command=command, body=body or {}, headers=None)))
            while time.monotonic() < end:
                msg = json.loads(ws.recv())
                if (msg.get("type") in ("actionResponse", "actionError") and msg.get("requestId") == counter
                        and msg.get("service") == service):
                    return msg.get("statusCode"), msg.get("body")
            raise TimeoutError(f"{service}{path} exceeded {timeout} seconds")

        yield request


def probe(port=RUDI_PORT, *, include_requests=True):
    result = {"port": port, "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "checks": {}}
    with rudi(port) as request:
        code, records = request("/registry", "/", {"pattern": "/.*"})
        if code != 200 or not isinstance(records, list):
            raise ValueError("Registry unavailable")
        result["registry"] = sorted({item["element"]["path"] for item in records
                                     if item.get("updateType") == "ADDED"})
        paths = [("kombisync", "mmidisplaystatuses"), ("radio", "stations"), ("radio", "tuners"),
                 ("media", "players"), ("entertainmentcontrol", "sources"), ("language", "system")]
        # A retrieve on this event channel may wait for a request from the cluster.
        if include_requests:
            paths.append(("kombisync", "kombidisplayrequests"))
        for svc, sub in paths:
            key = f"/{svc}/{sub}"
            try:
                code, response = request("/" + svc, "/" + sub)
            except (TimeoutError, WebSocketTimeoutException):
                result["checks"][key] = {"status": None, "error": "timeout"}
                continue
            data = response.get("data") if isinstance(response, dict) else None
            row = {"status": code}
            if code == 200 and isinstance(data, list):
                row["items"] = len(data)
                if sub == "stations":
                    row["FM"] = [{k: s.get(k) for k in ("name", "frequencyKhz", "isSelected")}
                                 for s in data if s.get("list") == "FM"]
            result["checks"][key] = row
    return result


if __name__ == "__main__":
    data = probe()
    if len(sys.argv) > 1:
        save(Path(sys.argv[1]), data)
    print(json.dumps(data))
