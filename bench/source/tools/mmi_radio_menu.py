# /// script
# requires-python = ">=3.12"
# dependencies = ["websockets==17.4"]
# ///
"""Serve an isolated Audi display with a virtual tuner and the original radio backend."""
import asyncio
from contextlib import nullcontext
import hashlib
from http.server import ThreadingHTTPServer
import json
import mmap
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import wave
import zipfile

import mmi_mcp
from mmi_radio import stop
from mmi_tone import BACKEND, LOCAL
from mmi_web import RAMDISK, View, index_files

ORIGIN = "http://localhost:29735"
SOCKET = "ws://127.0.0.1:14715/"
STATIONS = {f"Rai Radio {n}": 90000 + n * 1000 for n in (1, 2, 3)}


class RadioView(View):
    ws_port = 14715

    def document(self, path):
        if path == self.server.vendor_path:
            return self.server.vendor, "text/javascript"
        if path == "/etc/eso/rudi.json":
            locators = [f"rudi-ws://localhost:{self.ws_port}/registry"]
            return json.dumps({"service_registry_locators": locators}).encode(), "application/json"
        return super().document(path)

    def log_message(self, fmt, *args):
        pass


async def bridge(client, socket_path, port=14715, origin=ORIGIN, *, observe=None):
    from websockets.asyncio.client import unix_connect
    from websockets.exceptions import WebSocketException

    if client.request.path != "/" or client.request.headers.get("Host") not in {f"localhost:{port}", f"127.0.0.1:{port}"}:
        await client.close(1008)
        return
    clock = None
    inputs = mmi_mcp.BrowserInput()
    if port in {14713, 14716, 14717}:
        from mmi_telemetry import BenchClock

        clock = BenchClock(client)
    try:
        async with unix_connect(str(socket_path), uri="ws://localhost:14713/",
                                origin=origin, compression=None, max_size=8388608) as upstream:
            async def relay(source, target):
                async for raw in source:
                    if observe is not None:
                        observe(source is client, raw)
                    if clock and isinstance(raw, str) and ('"/time"' in raw or '"/mcpinputmanager"' in raw):
                        msg = json.loads(raw)
                        if not isinstance(msg, dict):
                            return
                        if source is client and msg.get("service") == inputs.service:
                            inputs.track(msg)
                        if source is client and await clock.request(msg):
                            continue
                        if source is upstream and msg.get("service") == "/time":
                            clock.reply(msg)
                            raw = json.dumps(msg)
                    if port != 14713 and source is upstream and isinstance(raw, str) and ":14713/" in raw:
                        msg = json.loads(raw)
                        if msg.get("service") == "/registry":
                            raw = raw.replace(":14713/", f":{port}/")
                    await target.send(raw)

            tasks = [asyncio.create_task(relay(client, upstream)), asyncio.create_task(relay(upstream, client))]
            if clock:
                tasks.append(asyncio.create_task(clock.updates()))
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await inputs.release(upstream)
    except (OSError, WebSocketException, TimeoutError):
        await client.close(1011)


async def server(work, vm, *, view=RadioView, port=29735, monitor=None, listener=None, transport=bridge):
    from websockets.asyncio.server import serve

    origin = f"http://localhost:{port}"
    with RAMDISK.open("rb") as disk, (
        nullcontext(listener) if listener else ThreadingHTTPServer(("127.0.0.1", port), view)
    ) as http:
        http.app_paths = set()
        http.disk, http.files = disk, index_files(disk, http.app_paths)
        http.app_socket = work / "app.sock"
        http.usb_socket = work / "media.sock"
        http.panel_state = {}
        # The PC bundle fetches configuration from port 29734 even in a different
        # viewer. Route configuration and registry to this guest only.
        http.vendor_path, = (p for p in http.files if p.startswith("/vendor.") and p.endswith(".js"))
        offset, size = http.files[http.vendor_path]
        vendor = os.pread(disk.fileno(), size, offset)
        for original, local in (
            (b'"http://"+i.getFrameworkDomain()+":29734",configPath:', b'location.origin,configPath:'),
            (b'rudi-ws://localhost:14713', f'rudi-ws://localhost:{view.ws_port}'.encode()),
        ):
            if vendor.count(original) != 1:
                raise ValueError("Unexpected P3853 registry configuration")
            vendor = vendor.replace(original, local)
        http.vendor = vendor
        async with serve(lambda client: transport(client, work / "r.sock", view.ws_port, origin),
                         "127.0.0.1", view.ws_port,
                         origins=[origin, f"http://127.0.0.1:{port}"], compression=None):
            if listener:
                # The boot page already owns this socket. Switch handlers only
                # once both the Audi files and the WebSocket bridge are ready.
                http.RequestHandlerClass = view
            else:
                threading.Thread(target=http.serve_forever, daemon=True).start()
            try:
                print(origin, flush=True)
                if monitor:
                    return await monitor(http)
                while vm.poll() is None:
                    await asyncio.sleep(1)
                raise SystemExit("Radio VM exited")
            finally:
                if not listener:
                    http.shutdown()


async def request(service, path, body=None, command="retrieve"):
    from websockets.asyncio.client import connect

    async with connect(SOCKET, origin=ORIGIN, proxy=None, open_timeout=3) as ws:
        await ws.send(json.dumps(dict(type="actionRequest", service=service, path=path, requestId=1,
                                      command=command, body=body or {}, headers=None)))
        msg = json.loads(await asyncio.wait_for(ws.recv(), 6))
        if msg.get("statusCode") != 200 or msg.get("type") != "actionResponse" or msg.get("service") != service:
            raise OSError("RUDI request unavailable")
        return msg.get("body")


async def stations():
    items = (await request("/radio", "/stations"))["data"]
    return [s for s in items if s.get("list") == "FM"]


async def monitor(listen):
    from websockets.exceptions import WebSocketException

    player = previous = None
    deadline = time.monotonic() + 150
    try:
        while time.monotonic() < deadline:
            try:
                sources = (await request("/entertainmentcontrol", "/sources"))["data"]
                active = any(s.get("type") == "FM" and s.get("sourceState") == "ACTIVE" for s in sources)
                rows = await stations() if active else []
            except (OSError, WebSocketException, TimeoutError):
                rows = []
            found = {s["name"]: s["frequencyKhz"] for s in rows if s.get("name") in STATIONS}
            if found == STATIONS:
                if not listen:
                    tuners = (await request("/radio", "/tuners"))["data"]
                    tuner, = (t for t in tuners if t.get("list") == "FM")
                    print("FM ACTIVE |", ", ".join(sorted(found)), flush=True)
                    for number in (2, 3, 1):
                        name = f"Rai Radio {number}"
                        index = next(i for i, s in enumerate(await stations()) if s.get("name") == name)
                        await request("/radio", "/tuners/" + tuner["id"], {"selectedStationIndex": index}, "update")
                        async with asyncio.timeout(12):
                            while [s["name"] for s in await stations() if s.get("isSelected")] != [name]:
                                await asyncio.sleep(0.3)
                        print("RUDI selected", name, flush=True)
                    return
                deadline = time.monotonic() + 150
            selected = next((s["name"] for s in rows if s.get("isSelected")
                             and s.get("frequencyKhz") == STATIONS.get(s.get("name")) and s.get("name") in STATIONS), None)
            if selected != previous:
                stop(player)
                previous = selected
                if selected:
                    print(selected, flush=True)
                    player = subprocess.Popen(["ffplay", "-nodisp", "-loglevel", "error", "-volume", "20",
                                               f"https://icestreaming.rai.it/{selected[-1]}.mp3"],
                                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
            await asyncio.sleep(1)
        raise SystemExit("Radio menu unavailable")
    finally:
        stop(player)


def overlay_file(image, name):
    # The last newc archive overrides the base ramdisk. bsdtar only sees the first.
    path = name.encode() + b"\0"
    header = image.rfind(path) - 110
    start = (header + 110 + len(path) + 3) & ~3
    if header < 0 or image[header:header+6] != b"070701" or int(image[header+94:header+102], 16) != len(path):
        raise ValueError(f"Missing native overlay: {name}")
    return image[start:start + int(image[header+54:header+62], 16)]


def prepare_usb(work):
    """Create a private FAT16 disk from the guest's own stereo PCM files."""
    directory = "opt/audio/share/Wavefiles"
    subprocess.run(["bsdtar", "-xf", "radio.cpio", "./" + directory], cwd=work, check=True)
    with (work / "media.img").open("xb") as disk:
        disk.truncate(64 * 1024 * 1024)
    config = work / "mtools.conf"
    config.write_text('drive x: file="media.img" partition=1 fat_bits=16\n')

    def run(*args):
        subprocess.run(args, cwd=work, env=dict(os.environ, MTOOLSRC=str(config)), check=True)

    run("mpartition", "-I", "x:")
    run("mpartition", "-c", "-h", "64", "-s", "32", "-b", "2048", "-l", "129024", "x:")
    run("mformat", "-v", "MMI", "x:")
    catalog = []
    for path in sorted((work / directory).glob("[0-9][0-9]-*.wav")):
        with wave.open(str(path), "rb") as wav:
            length = round(1000 * wav.getnframes() / wav.getframerate())
        name = "TRACK.WAV" if not catalog else f"TRACK{len(catalog) + 1:02}.WAV"
        title = path.stem[3:].replace("_", " ")
        run("mcopy", path, "x:" + name)
        catalog.append(f"{name}\t{title}\t{length}\t{path.stat().st_size}\n")
    if len(catalog) != 10 or not catalog[0].startswith("TRACK.WAV\tMoon\t"):
        raise ValueError("Unexpected P3853 audio samples")
    (work / "catalog.tsv").write_text("".join(catalog), encoding="utf-8")
    run("mcopy", "catalog.tsv", "x:CATALOG.TSV")


def media_forwarding(image, usb):
    if isinstance(image, mmi_mcp.DisplayImage) and image.fileserver:
        return (f",hostfwd=unix:{usb}-10.0.2.15:8081"
                f",hostfwd=unix:{usb.with_name('app.sock')}-10.0.2.15:8080")
    return f",hostfwd=unix:{usb}-10.0.2.15:8080"


def prepare_menu(work, media=False):
    """Build the private FM guest for either the radio viewer or the cluster."""
    display = media and mmi_mcp.IMAGE.is_file()
    fileserver = display and mmi_mcp.IVI.with_suffix(".tsv").is_file()
    shutil.copyfile(BACKEND / "full.cpio", work / "radio.cpio")
    subprocess.run(["bsdtar", "-xf", "radio.cpio", "./app/lib/product-all.jar",
                    "./app/lib/fw_combined.jar", "./init"], cwd=work, check=True)
    sources = [Path(__file__).with_name("RadioLab.java").resolve()]
    if media:
        prepare_usb(work)
        sources.extend(Path(__file__).with_name(name).resolve() for name in ("MediaLab.java", "PhoneLab.java"))
    routes = [Path(__file__).with_name("NativeRoutes.java").resolve()] if display else []
    subprocess.run(["javac", "--release", "8", "-proc:none", "-cp", "app/lib/*", "-d", ".",
                    *sources, *routes], cwd=work, check=True)
    jar = work / "app/lib/radio-lab.jar"
    with zipfile.ZipFile(jar, "w") as archive:
        for source in sources:
            for entry in work.glob(source.stem + "*.class"):
                archive.write(entry, entry.name)
    jar.chmod(0o644)
    root = LOCAL / "estrazione-p3853/Volumi/211-sys_root_C3"
    members = ["init", "app/lib/radio-lab.jar", "app/framework-native.json"]
    for name, digest in {
        "bin/rstp": "b1f4bf9c7f425d98f7896ec79a4468d565185507741c1dabd6c96f6c8dc6d4d6",
        "etc/rstp.json": "98f51b7f6035ba21aed1c637ccaf33ed6f883880f4889c72726920b4581ea244",
        "bin/fecmanager": "6487008e33882dbf93c55b7cf7b054fc7b4e4b77beb9bb1825b1ba6f0fa0f56c",
        "etc/enforcer/fecmanager.json": "9f3c916fcdf7b6404c8fdb7883af0dd3817ec67261c1d76a9ea84002d859e906",
        "etc/enforcer/apparmor/fecmanager": "680565b0c941521dfc92ddcff04222c04af5a2fc62c0f5ead6f6720f622c4b77",
        "lib/libcrypto.so.1.1": "88bdefcc8b94a0bb520aba264e24ebca124de71f3bf8e3d1458843721da8a745",
        "lib/libMcClient.so": "612d1124e7c1c19cba549d708cb758921b2e092d1b02d6e0ba7dc7b526082253",
        "lib/libvwcrypto3.so": "f9d5a1bc7f198c9f41297f7459a20a0e0f7bc607be4d3ac8e1a0adbba0cdf243",
    }.items():
        data = (root / name if name.startswith("etc/") else root / "usr" / name).read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(name)
        member = "app/" + Path(name).name
        if name.startswith("etc/enforcer/"):
            member = "ivi/" + name
        elif name == "bin/fecmanager" or name.startswith("lib/"):
            member = "ivi/usr/" + name
        (work / member).parent.mkdir(parents=True, exist_ok=True)
        (work / member).write_bytes(data)
        (work / member).chmod(0o755)
        members.append(member)
    with (work / "radio.cpio").open("rb") as src, mmap.mmap(src.fileno(),0,access=mmap.ACCESS_READ) as image:
        config = json.loads(overlay_file(image, "app/framework-native.json"))
        if display:
            original_routes = overlay_file(image, "app/lib/routes.jar")
        native = overlay_file(image, "app/native.sh").decode()
        # The standalone menu uses the second PL011 for RSC. A paired guest uses a PCI UART for RSC.
        condition = 'if [ -c /dev/ttyAMA1 ]; then'
        if native.count(condition) != 1:
            raise ValueError("Unexpected FPK initialization")
        native = native.replace(condition, 'if [ -c /dev/ttyAMA1 ] && [ "${mmi_mode:-}" != MMI-Menu ]; then')
        if media:
            # Only one provider per DSI instance. Keep the native profile unchanged.
            for command in ("start_application /opt/media/bin/media media:media",
                            "start_application /opt/audio/bin/audioProc audioman:audioman"):
                if native.count(command) != 1:
                    raise ValueError("Unexpected media startup")
                native = native.replace(command, "")
        if fileserver:
            marker = "  cp /etc/passwd /etc/group /etc/hosts /ivi/etc/"
            if native.count(marker) != 1:
                raise ValueError("Unexpected IVI user setup")
            native = native.replace(marker,
                                    "  echo 'filesrv:x:1019:1019:Fileserver:/nonexistent:/bin/false' >> /etc/passwd\n"
                                    "  echo 'filesrv:x:1019:' >> /etc/group\n" + marker)
        (work / "app/native.sh").write_text(native)
        members.append("app/native.sh")
    manager, = (x for x in config["procs"] if x["name"] == "fecmanager" and x["id"] == 358)
    manager["exec"] = "/usr/bin/fecmanager"
    manager["transport"]["comm"]["mmx"] = {"local": {"path": "fecmanager"}}
    if fileserver:
        mmi_mcp.attach_fileserver(work / "radio.cpio", config)
    if display:
        mmi_mcp.attach(work, work / "radio.cpio", config, original_routes)
        members.append("app/lib/routes.jar")
    (work / members[2]).write_text(json.dumps(config))
    (work / members[2]).chmod(0o644)
    main = "MediaLab" if media else "RadioLab"
    init = (work / "init").read_text().replace("main=de.eso.mw.Launcher", "main=" + main)
    if display:
        if init.count("broker=$!") != 1:
            raise ValueError("Unexpected broker startup")
        # Repeated driver messages would eventually fill the guest's 128 MiB /tmp.
        # Keep startup diagnostics, then drain the pipe so the manager keeps running.
        init = init.replace("broker=$!", "broker=$!\n/bin/sh /app/mcp.sh 2>&1 | "
                            "{ head -c 262144 >/tmp/mcp.log; cat >/dev/null; } &")
    if media:
        # Serve only the read-only stick, inside the restricted guest network.
        usb_port = 8081 if fileserver else 8080
        init = init.replace("launcher=$!", f"launcher=$!\n/bin/httpd -p 10.0.2.15:{usb_port} -u mmi -h /media/sda1")
    init = init.replace("  /bin/sh /app/native.sh start", "  /bin/sh /app/radio-init.sh\n  mmi_profile=full /bin/sh /app/native.sh start")
    shutil.copyfile(Path(__file__).with_name("mmi_radio_init.sh"), work / "app/radio-init.sh")
    members.append("app/radio-init.sh")
    (work / "init").write_text(init)
    (work / "init").chmod(0o755)
    with (work / "radio.cpio").open("ab") as out:
        subprocess.run(["cpio", "-o", "--format", "newc", "-R", "0:0"], cwd=work, check=True,
                       input=("\n".join(members) + "\n").encode(), stdout=out)
    image = work / "radio.cpio"
    return mmi_mcp.DisplayImage(image, fileserver) if display else image


def main():
    if sys.argv[1:] in (["--check"], ["--listen"]):
        asyncio.run(monitor(sys.argv[1] == "--listen"))
        return
    if sys.argv[1:]:
        raise SystemExit("Usage: mmi-backend radio-menu [--check|--listen]")
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="fm.", dir=BACKEND) as tmp:
        work = Path(tmp)
        prepare_menu(work)
        cmd = ["qemu-system-aarch64", "-name", "RadioMenu", "-machine", "virt,accel=hvf", "-cpu", "host",
               "-smp", "2", "-m", "4096", "-nodefaults", "-serial", "stdio", "-monitor", "none",
               "-display", "none", "-chardev", "ringbuf,id=rsc,size=65536", "-serial", "chardev:rsc",
               "-netdev", f"user,id=private,restrict=on,hostfwd=unix:{work}/r.sock-10.0.2.15:14713",
               "-device", "virtio-net-device,netdev=private", "-no-reboot", "-kernel", LOCAL / "linux-jammy",
               "-initrd", "radio.cpio", "-append", f"console=ttyAMA0 rdinit=/init quiet panic=1 mmi_epoch={int(time.time())} mmi_mode=MMI-Menu"]
        with subprocess.Popen(cmd, cwd=work, stdin=subprocess.DEVNULL) as vm:
            try:
                asyncio.run(server(work, vm))
            finally:
                stop(vm)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    signal.signal(signal.SIGHUP, signal.default_int_handler)
    try:
        main()
    except KeyboardInterrupt:
        pass
