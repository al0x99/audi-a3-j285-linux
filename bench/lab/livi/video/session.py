"""Select the synthetic movie through the public LIVI interface on a disposable Xvfb."""
import json
import os
from pathlib import Path
import re
import subprocess as sp
import time

from PIL import ImageGrab
from movie import NAME, OUT, SECONDS, VIDEO, require, save, sha
from observe import recording

BIN = Path("/opt/native/out/bin")
CORE = BIN / "livi-core"
CONFIG = Path(os.environ["XDG_CONFIG_HOME"]) / "LIVI"
INF = "Cabin.Infotainment."
PAGE = INF + "HMI.CurrentPage"
MEDIA = INF + "Media.Played."
PARK = {"Speed": 0, "Body.Lights.Hazard.IsSignaling": True, "Powertrain.Transmission.SelectedGear": 126,
        "Chassis.ParkingBrake.IsEngaged": True, "Powertrain.CombustionEngine.Speed": 0,
        "Powertrain.FuelSystem.RelativeLevel": 63, "Exterior.AirTemperature": 17}
SCREEN = {
    "language": "en", "timezone": "Europe/Rome", "speedUnit": "kmh",
    "mainScreenWidth": 1280, "mainScreenHeight": 720,
    "clusterScreenActive": True, "clusterScreenWidth": 1920, "clusterScreenHeight": 720,
    "projectionWidth": 1280, "projectionHeight": 720, "clusterLayout": "livi.navMini",
    "auxScreenActive": False, "kiosk": {"main": False, "cluster": False, "aux": False},
    "media": {"main": True, "cluster": False, "aux": False},
    "dashboard": {"main": False, "cluster": True, "aux": False},
    "camera": {"main": False, "cluster": False, "aux": False},
}
PROCS = []


def event(kind, **values):
    with (OUT / "events.jsonl").open("a") as f:
        print(json.dumps({"event": kind, "time_ns": time.monotonic_ns(), **values}), file=f)


def command(*args, timeout=4):
    return sp.check_output(args, timeout=timeout, stderr=sp.DEVNULL, text=True).strip()


def start(name, *args, env=None):
    with Path(f"/tmp/{name}.log").open("wb") as stream:
        process = sp.Popen(args, env=env, stdin=sp.DEVNULL, stdout=stream, stderr=sp.STDOUT)
    PROCS.append((name, process))
    event("start", name=name, pid=process.pid)
    return process


def wait_for(check, reason, seconds=12):
    until = time.monotonic()+seconds
    while time.monotonic() < until:
        for name, process in PROCS:
            require(process.poll() is None, name + " exited")
        try:
            value = check()
            if value:
                return value
        except (sp.CalledProcessError, FileNotFoundError):
            pass
        time.sleep(.15)
    raise RuntimeError(reason)


def api(op, *args):
    return command(CORE, "api", op, *args)


def read(*keys):
    reply = json.loads(api("get", *keys))["data"]
    rows = reply if isinstance(reply, list) else [reply]
    result = {x["path"].removeprefix("Vehicle."): x["dp"]["value"] for x in rows}
    require(result.keys() == set(keys), "Incomplete VISS response")
    return result


def parked():
    values = read(*PARK)
    for k, expected in PARK.items():
        valid = values[k] == "true" if expected is True else float(values[k]) == expected
        require(valid, f"Unexpected simulated vehicle state: {k}")
    return values


def media():
    fields = ("Source", "Track", "Position", "Duration", "PlaybackRate", "URI")
    data = read(PAGE, *(MEDIA+k for k in fields))
    return {k.removeprefix(MEDIA): v for k,v in data.items()}


def await_page(path):
    wait_for(lambda: read(PAGE)[PAGE] == path, f"Missing page {path}", 5)
    time.sleep(.65)
    event("page", path=path)


def pid_for(name):
    exe = BIN/name
    matches = []
    for process in Path("/proc").glob("[0-9]*"):
        try:
            target = (process / "exe").readlink()
        except (FileNotFoundError, ProcessLookupError):
            # Short-lived helpers can exit between readdir and readlink.
            continue
        if target == exe:
            matches.append(int(process.name))
    require(len(matches) <= 1, f"Ambiguous {name} PID")
    return matches[0] if matches else None


def geometry(wid):
    text = command("xdotool", "getwindowgeometry", "--shell", str(wid))
    d = dict(line.split("=", 1) for line in text.splitlines())
    return [int(d[k]) for k in ("X", "Y", "WIDTH", "HEIGHT")]


def screenshot():
    require(os.environ["DISPLAY"] == ":77", "Unexpected display")
    return ImageGrab.grab(xdisplay=":77")


def point(x, y):
    require(0 <= x < 3456 and 0 <= y < 984, "Point outside private Xvfb")
    # Enter updates the active screen only. A second motion updates LIVI's local pointer.
    command("xdotool", "mousemove", str(x+2), str(y))
    time.sleep(.09)
    command("xdotool", "mousemove", str(x), str(y))
    time.sleep(.09)


def click(x, y):
    point(x, y)
    command("xdotool", "click", "1")
    event("click", x=x, y=y)


def log_text(path):
    return path.read_text(errors="replace") if path.is_file() else ""


def traces():
    # Keep only useful display, sink and file playback events. Discard all raw logs with tmpfs.
    patterns = ("playbin3 ", "no video sink", "waylandsink", "Failed to initialise Wayland",
                "Could not initialise Wayland", "Failed to connect to the wayland display",
                "Failed to connect to a Wayland display", "Could not initialise support library",
                "[gst_video]", "videoshow video", "videocfg video", "-> ui on screen",
                "new output -> screen", "-> video on screen", "request_fullscreen screen",
                "Running livi-compositor on", "resize ", "EGLContext", "EGLDisplay", "GlesRenderer",
                "running without the compositor", "no outer wayland session", "compositor exited",
                "new toplevel", "wl_output", "compositor on", "no window for the", "GL Renderer:",
                "failed to create", "Failed to create", "wl_shm", "EGLSurface", "panicked at")
    with (OUT / "display.log").open("w") as stream:
        for path in [Path("/tmp/core.log"), CONFIG/"log/output.log", CONFIG/"log/compositor.log", Path("/tmp/weston.log")]:
            for line in log_text(path).splitlines():
                if any(p in line for p in patterns) and not re.search(
                        r"(?i)(token|secret|cert|passw|authorization|pin:|pair|address|credential|mfi|<key>)",line):
                    print(path.name, line[:400], file=stream)


def scene():
    return command("weston-debug","scene-graph")


def views():
    raw = scene()
    pattern = (r"role xdg_toplevel, PID (\d+), surface ID (\d+), top-level window '(LIVI|Cluster)'"
               r" of dev\.f-io\.livi,[^\n]*\n\s*position: \((-?\d+), (-?\d+)\) -> \((-?\d+), (-?\d+)\)")
    result = {}
    compositor = pid_for("livi-compositor")
    for pid, surface, name, x, y, x1, y1 in re.findall(pattern, raw):
        require(int(pid) == compositor and name not in result, "Unknown or repeated Weston client")
        result[name] = dict(pid=int(pid), surface=int(surface), x=int(x), y=int(y),
                            width=int(x1)-int(x), height=int(y1)-int(y))
    return result


def full_views():
    v = views()
    return v if (len(v)==2 and v["LIVI"]["width"]==1280 and v["Cluster"]["width"]==1920
                 and all(item["height"]==752 for item in v.values())) else None


def handle(view, cover):
    # Use an exposed point on the native titlebar, away from resize edges and controls.
    for dx in range(110,view["width"]-165,32):
        x,y = view["x"]+dx, view["y"]+16
        if not cover or not (cover["x"]-3<=x<cover["x"]+cover["width"]+3
                             and cover["y"]-3<=y<cover["y"]+cover["height"]+3):
            return dx
    return None


def move_window(name, target):
    windows = full_views()
    view = windows[name]
    if (view["x"],view["y"]) == target:
        return
    front = next(iter(windows))
    dx = handle(view, None if front==name else windows[front])
    require(dx is not None, "Window titlebar is obstructed")
    point(view["x"]+dx, view["y"]+16)
    command("xdotool","mousedown","1")
    try:
        time.sleep(.2)
        command("xdotool","mousemove",str(target[0]+dx),str(target[1]+16))
        time.sleep(.2)
    finally:
        command("xdotool","mouseup","1")
    time.sleep(.2)
    after=views()[name]
    event("move", title=name, before=view, after=after, target=target)
    require(abs(after["x"]-target[0])<8 and abs(after["y"]-target[1])<8, "Unexpected move on Weston")


def prepare_weston():
    ini = Path("/tmp/weston.ini")
    ini.write_text("[shell]\nlocking=false\npanel-position=none\nanimation=none\n"
                   "startup-animation=none\nbackground-color=0xff121924\n")
    west = start("weston","weston","--backend=x11","--renderer=pixman","--width=3440",
                 "--height=960","--socket=a06-west","--idle-time=0","--config="+str(ini),"--debug")
    os.environ["WAYLAND_DISPLAY"] = "a06-west"
    wait_for(lambda: Path("/tmp/runtime/a06-west").is_socket(), "No private Wayland socket")
    wait_for(scene, "Missing private Weston scene")
    event("weston", pid=west.pid)
    return west.pid


def arrange(ui):
    windows=wait_for(full_views,"Main and Cluster did not settle on Weston")
    tree = command("xwininfo","-root","-tree")
    matches = re.findall(r'0x([a-fA-F0-9]+) "Weston Compositor - screen0"',tree)
    require(len(matches)==1, "Missing or ambiguous Weston display")
    wid = str(int(matches[0],16))
    require(geometry(int(wid)) == [0,0,3440,960], "Unexpected Weston display")
    command("xdotool","windowfocus",wid)
    time.sleep(.65)
    front,back=windows.keys()
    targets={"LIVI":(40,72),"Cluster":(1420,72)}
    tx,ty=targets[front]
    if handle(windows[back],dict(windows[front],x=tx,y=ty)) is None:
        move_window(front,(40,174))
    else:
        move_window(front,targets[front])
    move_window(back,targets[back])
    move_window(front,targets[front])
    windows=full_views()
    a,b=windows["LIVI"],windows["Cluster"]
    require(a["surface"]!=b["surface"] and a["x"]+1280<b["x"], "Overlapping surfaces")
    event("windows", x11_weston=int(wid), ui=ui, wayland=windows)
    return (a["x"], a["y"]+32), (b["x"], b["y"]+32), int(wid), windows


def frame(image, origin, width=1280):
    x,y = origin
    return image.crop((x,y,x+width,y+720))


def playback(main, cluster, wid, layout, weston):
    api("set",PAGE+"=/media/sources")
    await_page("/media/sources")
    frame(screenshot(),main).save(OUT/"sources.png")
    click(main[0]+200,main[1]+197)
    await_page("/media/local")
    frame(screenshot(),main).save(OUT/"folders.png")
    # With both XDG roots, row 1 is Music and row 2 is Videos.
    click(main[0]+250,main[1]+145)
    time.sleep(.65)
    frame(screenshot(),main).save(OUT/"local.png")
    with recording(wid, weston, main, cluster) as check:
        event("before", state=parked(), wayland=full_views())
        # Row 1 is ".." inside a folder with a parent.
        click(main[0]+250, main[1]+145)
        origin = time.monotonic()
        for delay in range(1, SECONDS, 2):
            time.sleep(max(0, origin+delay-time.monotonic()))
            check()
            state, vehicle, current = media(), parked(), full_views()
            event("readback", state=state, vehicle=vehicle, wayland=current)
            require(current == layout, "Native windows moved")
            require(state["Track"] == NAME and state["URI"] == str(VIDEO), "Unexpected file in player")
            if delay in (3, 21):
                data = json.loads(command("pactl", "--format=json", "list", "sink-inputs"))
                clients = [dict(sink=r["sink"], pid=r.get("properties", {}).get("application.process.id"),
                                muted=r["mute"], corked=r["corked"]) for r in data]
                event("pulse", clients=clients, output_pid=pid_for("livi-output"))
        time.sleep(max(0, origin+SECONDS+1-time.monotonic()))
        check()
        event("after", state=media(), vehicle=parked(), wayland=full_views())
    frame(screenshot(), main).save(OUT / "after.png")


def run():
    require(os.getuid() == 1000, "Invalid runtime")
    affinity=sorted(os.sched_getaffinity(0))
    limits={key:Path("/sys/fs/cgroup",key).read_text().strip() for key in ("cpu.max","memory.max","memory.swap.max")}
    require(affinity == list(range(64, 72)) and int(limits["memory.max"]) <= 4_000_000_000
            and limits["memory.swap.max"] == "0", "Invalid resource limits")
    save("environment.json",dict(mode="nested", cpu_set=affinity, limits=limits,
                                 interfaces=os.listdir("/sys/class/net"), renderer="LIVI NATIVE",
                                 input="SIMULATED", timebase="CLOCK_MONOTONIC", timezone="Europe/Rome"))
    save("configured.json",SCREEN)
    (CONFIG/"config.json").write_text(json.dumps(SCREEN))
    weston = prepare_weston()
    env = os.environ.copy()
    env.pop("DISPLAY", None)
    env.update(XDG_SESSION_TYPE="wayland", LIVI_COMPOSITOR_BACKEND="wayland")
    core=start("core",CORE,env=env)
    wait_for(lambda: api("get",PAGE), "API unavailable", 18)
    api("publish",*(f"{key}={json.dumps(v)}" for key,v in PARK.items()))
    event("parked", state=parked())
    ui=wait_for(lambda:pid_for("LIVI"),"No UI process")
    require(sha(Path(f"/proc/{ui}/exe"))==sha(BIN/"LIVI"),"Wrong UI image")
    event("ui",pid=ui,core=core.pid,sha256=sha(BIN/"LIVI"))
    playback(*arrange(ui), weston)


if __name__=="__main__":
    try:
        run()
    except Exception as exc:
        event("failure", kind_name=type(exc).__name__, reason=str(exc)[:160])
        screenshot().save(OUT/"failure.png")
        if os.environ.get("WAYLAND_DISPLAY"):
            save("failed-views.json", views())
        raise
    finally:
        for name, p in reversed(PROCS):
            if p.poll() is None:
                p.terminate()
            try:
                status=p.wait(7)
            except sp.TimeoutExpired:
                p.kill()
                status=p.wait()
            event("exit",name=name,status=status)
        traces()
