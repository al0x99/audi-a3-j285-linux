"""SIMULATED D02 + D05 feed for an isolated, ephemeral LIVI 11.1.0 container.

Based on LIVI by Lasse Heitgres (https://github.com/f-io/LIVI)
"""

import http.client
import json
import math
import re
import ssl
import subprocess
import threading
from itertools import islice
from time import monotonic_ns

MISSING = "viss-inline:Data-not-available"
_PATH = re.compile(r"Vehicle(?:\.[A-Z][A-Za-z0-9]*)+")
_LIMIT = 1 << 20
MAX_PATHS = 128  # One combined D02 + D05 update has 111 leaves.


class LivIError(RuntimeError):
    """A failed write may already have applied. Never replay it automatically."""

    def __init__(self, reason, status=None, rejected=()):
        super().__init__(reason)
        self.status = status
        self.rejected = rejected


class Busy(LivIError):
    """No request was sent. Merge pending patches at the producer."""


def _json(raw):
    if len(raw) > _LIMIT:
        raise LivIError("Oversized response")
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        body = None
    if not isinstance(body, dict):
        raise LivIError("Invalid response")
    return body


def _cli_value(value):
    # LIVI's CLI implicitly retypes numbers, booleans, null and comma lists.
    if isinstance(value, str):
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", value):
            raise ValueError("Expected an unambiguous VSS enum")
        return value
    return json.dumps(value, allow_nan=False)


def _read(body, paths):
    items = body.get("data")
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list) or len(items) != len(paths):
        raise LivIError("Incomplete read")
    values = {}
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("dp"), dict):
            raise LivIError("Invalid data point")
        path, value = item.get("path"), item["dp"].get("value")
        if path not in paths or path in values:
            raise LivIError("Unexpected data point")
        if not (isinstance(value, str) or
                isinstance(value, list) and all(isinstance(v, str) for v in value)):
            raise LivIError("Invalid VISS value")
        values[path] = value
    return values


class LivIClient:
    """One synchronous writer/reader with no queue, redirects or retries.

    Supply the local public trust PEM for persistent HTTPS. Omitting it
    selects LIVI's locally pinned CLI. No fallback after an HTTPS error.
    """

    def __init__(self, core="livi-core", *, cafile=None, timeout=1.0):
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Expected a finite positive timeout")
        self._core, self._timeout = core, timeout
        self._lock = threading.Lock()
        self._closed = False
        self._http = None
        self.last = None
        if cafile is not None:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_verify_locations(cafile=cafile)
            context.set_alpn_protocols(["http/1.1"])
            self._http = http.client.HTTPSConnection(
                "127.0.0.1", 6443, timeout=timeout, context=context)
            self._http.set_debuglevel(0)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        with self._lock:
            self._closed = True
            if self._http:
                self._http.close()

    def _run(self, action, args):
        return subprocess.run(
            [self._core, "api", action, *args], timeout=self._timeout,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL if action == "publish" else subprocess.PIPE,
            stderr=subprocess.DEVNULL if action == "token" else subprocess.PIPE)

    def _cli(self, paths, patch):
        if patch is None:
            result = self._run("get", paths)
        else:
            result = self._run("publish", [f"{p}={_cli_value(patch[p])}" for p in paths])
        if result.returncode:
            # Only the trailing VISS error object is meaningful. Never echo stderr.
            raw = result.stderr.rstrip().rpartition(b"\n")[2]
            if not raw.startswith(b"{"):
                raise LivIError("Local API command failed")
            body = _json(raw)
            error = body.get("error")
            status = error.get("number") if isinstance(error, dict) else None
            if status not in ("400", "401", "403", "404"):
                raise LivIError("Local API command failed")
            return int(status), body
        return 200, _json(result.stdout) if patch is None else {}

    def _https(self, paths, patch):
        data = {"data": paths} if patch is None else patch
        raw = json.dumps(data, allow_nan=False, separators=(",", ":")).encode()
        if len(raw) > _LIMIT:
            raise ValueError("Feed exceeds LIVI's body limit")
        conn = self._http
        if conn.sock is None:
            conn.connect()
        headers = {"Content-Type": "application/json"}
        if patch is not None:
            scopes = ["provide:" + p for p in paths]
            issued = self._run("token", [*scopes, "--days", "1"])
            if issued.returncode or not re.fullmatch(
                    rb"[\w-]+\.[\w-]+\.[\w-]+\n?", issued.stdout):
                del issued
                raise LivIError("Local token issuance failed")
            headers["Authorization"] = b"Bearer " + issued.stdout.rstrip()
            del issued
        try:
            conn.request("POST", "/" if patch is None else "/_livi/feed", raw, headers)
        finally:
            headers.clear()
        with conn.getresponse() as response:
            raw = response.read(_LIMIT + 1)
            if not response.isclosed() or response.length:
                raise LivIError("Oversized or incomplete HTTP response", response.status)
            return response.status, _json(raw)

    def _send(self, paths, patch):
        # Drop a failed socket, including any incomplete TLS handshake. Do not
        # retain exceptions from the subprocess or HTTP stack (request bytes).
        try:
            return self._https(paths, patch) if self._http else self._cli(paths, patch)
        except ssl.SSLCertVerificationError:
            failure = LivIError("LIVI certificate verification failed")
        except (TimeoutError, subprocess.TimeoutExpired):
            failure = LivIError("LIVI request timed out")
        except (OSError, http.client.HTTPException):
            failure = LivIError("LIVI transport failed")
        except LivIError as exc:
            failure = LivIError(str(exc), exc.status)
        if self._http:
            self._http.close()
        raise failure

    def _exchange(self, paths, patch):
        if not self._lock.acquire(blocking=False):
            raise Busy("LIVI client is busy")
        start, status = monotonic_ns(), None
        try:
            if self._closed:
                raise LivIError("LIVI client is closed")
            if not paths or len(paths) > MAX_PATHS or any(
                    type(p) is not str or len(p) > 128 or not _PATH.fullmatch(p) for p in paths):
                raise ValueError(f"Expected 1 to {MAX_PATHS} canonical Vehicle signal paths")
            status, body = self._send(paths, patch)
            if status != 200 or "error" in body:
                error = body.get("error")
                error = error if isinstance(error, dict) else {}
                reason, desc = error.get("reason"), error.get("description")
                if (patch is None and status == 404 and reason == "unavailable_data"
                        and desc == "Data temporarily unaccessible"):
                    return dict.fromkeys(paths, MISSING)
                if patch is not None and status == 400 and reason == "invalid_data":
                    lines = desc.splitlines() if isinstance(desc, str) else ()
                    refused = {s.partition(": ")[0] for s in lines}
                    raise LivIError("Feed rejected in whole or part", status,
                                    tuple(p for p in paths if p in refused))
                raise LivIError("LIVI request failed", status)
            if (self._http or patch is None) and not isinstance(body.get("ts"), str):
                raise LivIError("Missing server timestamp")
            if patch is None:
                return _read(body, paths)
            return {"start_ns": start, "ack_ns": monotonic_ns(), "count": len(paths)}
        finally:
            self.last = {"start_ns": start, "end_ns": monotonic_ns(), "status": status}
            self._lock.release()

    def publish(self, signals):
        """Send a scalar patch. None clears, omission preserves prior state."""
        if not isinstance(signals, dict) or len(signals) > MAX_PATHS:
            raise ValueError(f"Expected a signal dictionary with at most {MAX_PATHS} leaves")
        patch = signals.copy()
        for value in patch.values():
            if value is not None and type(value) not in (int, float, str, bool):
                raise ValueError("Expected a VSS scalar or None")
            if type(value) is str and len(value) > 256:
                raise ValueError("Oversized string")
            if type(value) is int and not -(1 << 63) <= value < 1 << 63:
                raise ValueError("Oversized integer")
        return self._exchange(tuple(patch), patch)

    def get(self, paths):
        """Read exact leaves in one batch as path -> VISS value, as in D02."""
        if isinstance(paths, str):
            paths = [paths]
        paths = tuple(islice(paths, MAX_PATHS + 1))
        if len(paths) > MAX_PATHS or any(type(p) is not str for p in paths):
            raise ValueError(f"Expected at most {MAX_PATHS} signal paths")
        return self._exchange(tuple(dict.fromkeys(paths)), None)


def get(session, paths):
    return session.get(paths)
