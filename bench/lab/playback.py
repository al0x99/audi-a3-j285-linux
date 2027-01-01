"""Read MAIN's USB selection for the viewer. Never activate a source or fetch audio."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import stat
import threading
import time

from websockets.exceptions import WebSocketException

from bench import LINUX, LIVE, RUNS
from media_scenario import route
from mmi_j285_board import media_id
import mmi_j285_viewer as viewer
from mmi_telemetry import guest
from pcm import WAV_SHA256


# CATALOG.TSV on the FAT verified by pcm.load_wavs. MediaLab reports whole seconds.
_TRACKS = (
    ("Moon", 3), ("Photograph", 8), ("Urban", 6), ("Hunt", 8), ("Voice", 7),
    ("Classic Phone", 5), ("Passion", 15), ("Space Echo", 5), ("Kalimba", 2), ("Bells", 4),
)
_LIMIT = 1.25
_BUSY = threading.Lock()
_READER = ThreadPoolExecutor(max_workers=1, thread_name_prefix="usb-read")


def _session(root, run):
    if (not isinstance(root, Path) or not isinstance(run, str) or not re.fullmatch(r"L[0-9]{3,5}", run)
            or root.parent != RUNS / run or not root.name.startswith("vm-")
            or root.resolve(strict=True) != root):
        raise ValueError("Invalid run directory")
    viewer.private_directory(root.parent)
    viewer.private_directory(root)
    viewer.private_directory(LIVE)
    owner = viewer.read_private(LINUX / "active.json", 4096)
    active = json.loads(owner)
    if (active["run"] != run or active["root"] != str(root)
            or type(active["pid"]) is not int or not 0 < active["pid"] < 2**31):
        raise ValueError("Run is not active")
    os.kill(active["pid"], 0)  # Check the owner without sending a signal.
    instance = viewer.mmi_instance(root)
    media = (root / "media.sock").lstat()
    if (not instance or viewer.mmi_instance(LIVE) != instance
            or not stat.S_ISSOCK(media.st_mode) or media.st_uid != os.getuid()
            or any((LIVE / name).resolve(strict=True) != root / name
                   for name in ("r.sock", "media.sock"))):
        raise ValueError("Unpaired MMI sockets")
    return owner, instance, media.st_ino, media.st_ctime_ns


def _reference(item, path):
    service = "/media" if path == "/players" else "/entertainmentcontrol"
    if item["uri"] != f"rudi:{service}${path}/{media_id(item)}":
        raise ValueError("Inconsistent RUDI reference")


def _consistent(row, expected):
    """Optional fields may be absent, but cannot contradict a verified value."""
    if not isinstance(row, dict) or any(
            key in row and (type(row[key]) is not type(value) or row[key] != value)
            for key, value in expected.items()):
        raise ValueError("Inconsistent RUDI fields")


class _Reader(viewer.MMIPlayer):
    """Keep the seven retrieves on one socket, with a different ID for each reply."""

    def __init__(self, ws):
        self.ws = ws
        self.sequence = 0
        self.rows = {}

    async def request(self, service, path):
        self.sequence += 1
        await self.ws.send(json.dumps(dict(type="actionRequest", requestId=self.sequence,
                                           service=service, path=path, command="retrieve", headers=None, body={})))
        raw = await self.ws.recv()
        if len(raw) > 256 * 1024:
            raise ValueError("Oversized RUDI collection")
        reply = json.loads(raw)
        if (not isinstance(reply, dict) or reply["type"] != "actionResponse"
                or reply["service"] != service or reply.get("path", path) != path
                or type(reply["requestId"]) is not int or reply["requestId"] != self.sequence
                or type(reply["statusCode"]) is not int or reply["statusCode"] != 200):
            raise ValueError("Unexpected RUDI reply")
        if reply.get("headers") is not None:
            _consistent(reply["headers"], {"$request-path": path, "$service-path": service,
                                           "$request-command": "retrieve"})
        rows = reply["body"]["data"]
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError("Invalid RUDI collection")
        _consistent(reply["body"], dict(offset=0, total=len(rows), totalPages=1))
        self.rows[path] = rows
        return rows

    async def usb(self):
        selected = await route(self, "USB")

        def resource(path, key):
            row, = (r for r in self.rows[path] if r.get("id") == selected[key])
            _reference(row, path)
            return row

        target = resource("/targets", "target_id")
        group = resource("/groups", "group_id")
        source = resource("/sources", "source_id")
        _reference(target["activeGroup"], "/groups")
        _reference(group["activeSource"], "/sources")
        _reference(source["player"], "/players")
        _consistent(target["activeGroup"], dict(type="MEDIA", relatedTargetType="MAIN", initializing=False))
        _consistent(source, dict(deviceName="USB 1"))
        _consistent(group["activeSource"], {k: source[k] for k in (
            "type", "sourceState", "activationState", "deviceIndex", "relatedTargetType", "relatedGroupType",
            "mediaType")})
        if group.get("initializing") is not False or selected["activationState"] != "ACTIVE":
            raise ValueError("USB activation not confirmed")
        return selected


def _track(row):
    # MMIPlayer.track already checked the player ID, filename/index pair, queue and time bounds.
    _reference(row, "/players")
    number = row["playviewListEntryIndex"] + 1
    title, duration = _TRACKS[number - 1]
    flags = row["trackDataState"]
    # P3853 combines the USB source (3) and MediaLab's DSI entry (1001..1010).
    entry = f"00000003-0000-0000-0000-{1000 + number:012x}"
    _consistent(row, dict(trackNo=number, numTracks=len(_TRACKS), albumOriginalText="USB 1"))
    if (row["type"] != "AUDIO" or row["playbackState"] not in ("PLAYING", "PAUSED")
            or type(row["numberOfPlayviewListEntries"]) is not int
            or row["titleOriginalText"] != title or row["totalPlayTime"] != duration
            or row["currentPlayviewListEntryId"] != entry or row["noPlayableFilesLeft"] is not False
            or not isinstance(flags, list) or not {"DETAIL_INFO_VALID", "PLAYVIEW_INDEX_VALID"}.issubset(flags)):
        raise ValueError("USB track not confirmed")
    name = row["fileName"]
    return dict(number=number, title=title, file=name, sha256=WAV_SHA256[name],
                state=row["playbackState"], position=row["currentPlaytime"], duration=duration)


async def _sample(root, run, session, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    async with asyncio.timeout(remaining):
        async with guest(root / "r.sock", "http://localhost:3857") as ws:
            ws.close_timeout = .1
            if _session(root, run) != session:
                raise ValueError("MMI changed during connection")
            reader = _Reader(ws)
            before = await reader.usb()
            track = _track(await reader.track(before["player_id"]))
            if await reader.usb() != before:
                raise ValueError("USB selection changed during readback")
    return track


def _read(root, run, deadline):
    session = _session(root, run)
    track = asyncio.run(_sample(root, run, session, deadline))
    if _session(root, run) != session or time.monotonic() >= deadline:
        raise ValueError("MMI changed or sample expired during readback")
    return dict(available=True, run=run, instance=session[1], **track)


def current(root: Path, expected_run: str) -> dict:
    """Pass the VM root from active.json and the requested run. Times are integer seconds."""
    if not _BUSY.acquire(blocking=False):
        return {"available": False}
    deadline = time.monotonic() + _LIMIT
    try:
        job = _READER.submit(_read, root, expected_run, deadline)
    except RuntimeError:
        _BUSY.release()
        return {"available": False}
    # A slow WebSocket shutdown must neither block the HTTP thread nor admit another poll.
    job.add_done_callback(lambda _: _BUSY.release())
    try:
        return job.result(timeout=max(0, deadline - time.monotonic()))
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, WebSocketException):
        return {"available": False}
