"""P3853 central display manager and app file server in the isolated Media VM."""

import asyncio
from dataclasses import dataclass
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import zipfile

from mmi_ramdisk import LOCAL, record

TOOLS = Path(__file__).parent.resolve()
BACKEND = LOCAL / "backend"
IMAGE = BACKEND / "mcp.cpio"
SYS = LOCAL / "estrazione-p3853/Volumi/211-sys_root_C3"
INDEX = "b979be539073e73d398c83c7712f56f16e0668b70356ab45e59be74f5fefb63d"
IVI = SYS.with_name("215-ivi_root_C3")
IVI_INDEX = "fa6e93cb14995bb54f08547664735ffb8c6fec605aff92c2e4091271606f0cb8"
MODULES = """drm rc-core cec fb_sys_fops syscopyarea sysfillrect sysimgblt
             drm_kms_helper virtio_dma_buf virtio-gpu""".split()
LIBS = """ubm bufferqueue vbb bufmgr servmngt comm iplutil osal iplcommon drum
          displayableannotations layerconfig air exif iptcdata rudi_runtime rudi_comm
          rudi_core tracing rudi_viwi""".split()


@dataclass(frozen=True)
class DisplayImage:
    path: Path
    fileserver: bool = False


class BrowserInput:
    """Release just this PC window's touch regions when its RUDI link closes."""

    service = "/mcpinputmanager"
    path = "/Driver_Display/HMI_ID_BROWSER_DRIVER"

    def __init__(self):
        self.component = None

    def track(self, msg):
        if (self.component or msg.get("type") != "actionRequest" or msg.get("command") != "update"
                or msg.get("service") != self.service or msg.get("path") != self.path):
            return
        body = msg.get("body")
        if not isinstance(body, dict) or not body.get("infoForAllLayers"):
            return
        component = body.get("subComponent")
        if isinstance(component, str) and re.fullmatch(r"#/main#[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}#[0-9]{13}", component):
            self.component = component

    async def release(self, upstream):
        if not self.component:
            return
        from websockets.exceptions import ConnectionClosed

        # Same empty layer list as the HMI's clearInputAndHapticRegionsForSubcomponent.
        msg = dict(type="actionRequest", command="update", requestId=2147483647,
                   service=self.service, path=self.path, headers=None,
                   body=dict(subComponent=self.component, infoForAllLayers=[]))
        try:
            await asyncio.wait_for(upstream.send(json.dumps(msg)), 0.5)
        except (ConnectionClosed, OSError, TimeoutError):
            pass


def load_config(data):
    tokens = r'("(?:\\.|[^"\\])*")|(?:#[^\n]*|//[^\n]*|/\*[\s\S]*?\*/)'
    return json.loads(re.sub(tokens, lambda match: match[1] or "", data.decode()))


def read_volume(root, digest):
    index = root.with_suffix(".tsv").read_bytes()
    if hashlib.sha256(index).hexdigest() != digest:
        raise ValueError(f"Unexpected P3853 index: {root.name}")
    hashes = {path: digest for path, _, digest, _ in
              (line.split("\t") for line in index.decode().splitlines())}

    def read(path):
        data = (root / path).read_bytes()
        if hashlib.sha256(data).hexdigest() != hashes[path]:
            raise ValueError(f"Unexpected P3853 image member: {path}")
        return data

    return read


def panel(data):
    # The RSC is absent. Select Audi's single 10.1" variant for the VM, not
    # the dual-screen default. The pinned virtio card presents connector 34.
    config = load_config(data)
    settings = config["default"]
    single, = (v for v in settings["display_variants"] if (v["coding"], v.get("subcoding")) == (3, 0))
    driver, = (t for t in single["terminals"] if t["display_variant_ids"] == [0])
    sink, = (t for t in settings["terminals"] if t["variant_id"] == driver["terminal_variant_id"])
    if (sink["name"], sink["width"], sink["height"]) != ("BLACK_CONNECTOR", 1540, 720):
        raise ValueError("Unexpected G45S geometry")
    sink["terminal"] = "34"
    settings["resolution_by_coding"] = False
    settings["display_variants"] = [{"coding": 0, "terminals": [driver]}]
    return json.dumps(config).encode()


def build():
    import mmi_esel_arm as graphics

    os.umask(0o077)
    source = read_volume(SYS, INDEX)
    if graphics.digest(LOCAL / "linux-jammy") != graphics.KERNEL:
        raise ValueError("Unexpected guest kernel")
    row, = (s for s in (TOOLS / "mmi_backend_packages.txt").read_text().splitlines() if "/linux-modules-" in s)
    expected, url = row.split()
    deb = BACKEND / "packages" / Path(url).name
    if graphics.digest(deb) != expected:
        raise ValueError("Unexpected kernel modules")
    archive = subprocess.check_output(["bsdtar", "-xOf", deb, "data.tar.*"])
    busybox = graphics.original(BACKEND / "full.cpio", "./bin/busybox", graphics.BUSYBOX)
    (graphics.LAB / "packages").mkdir(exist_ok=True, parents=True)
    packages = [graphics.package(row) for row in graphics.MANIFEST.read_text().splitlines()]
    with tempfile.TemporaryDirectory(dir=BACKEND) as temp:
        work = Path(temp)
        subprocess.run(["clang", "-target", "aarch64-linux-gnu", "-O2", "-Wall", "-Wextra", "-Werror",
                        "-ffreestanding", "-fno-stack-protector", "-fPIC", "-c", TOOLS / "mmi_mcp_card.c",
                        "-o", "card.o"], cwd=work, check=True)
        subprocess.run(["ld.lld", "-shared", "-o", "card.so", "card.o"], cwd=work, check=True)
        with (work / "mcp.cpio").open("wb") as out:
            record(out, "mcp", 0o40755)
            for name in ("bin", "usr", "usr/bin", "lib", "k", "mesa", "etc", "etc/eso", "dev",
                         "proc", "sys", "run", "var", "var/appdata", "var/log"):
                record(out, "mcp/" + name, 0o40755)
            record(out, "mcp/tmp", 0o41777)
            record(out, "mcp/bin/busybox", 0o100755, busybox)
            record(out, "mcp/usr/bin/mcp_displaymanager", 0o100755, source("usr/bin/mcp_displaymanager"))
            record(out, "mcp/lib/card.so", 0o100755, (work / "card.so").read_bytes())
            record(out, "mcp/lib/ld-linux-aarch64.so.1", 0o120777, b"/mesa/ld-linux-aarch64.so.1")
            record(out, "mcp/mesa/libgbm.so", 0o120777, b"libgbm.so.1")
            graphics.mesa(out, packages, directory="mcp/mesa", driver="kms_swrast_dri.so")
            for name in LIBS:
                filename = "lib" + name + ".so"
                directory = "gpl/lib/" if name in ("exif", "iptcdata") else "usr/lib/"
                record(out, "mcp/lib/" + filename, 0o100755, source(directory + filename))
            for name in ("comm_access", "layerconfig", "displaymanager", "rudi", "tracing", "servicemgr",
                         "servicemgr_sys", "persistence"):
                path = "etc/eso/" + name + ".json"
                data = source(path)
                record(out, "mcp/" + path, 0o100644, panel(data) if name == "displaymanager" else data)
            for name in MODULES:
                module = subprocess.check_output(["bsdtar", "-xOf", "-", "*/" + name + ".ko"], input=archive)
                if not module.startswith(b"\x7fELF"):
                    raise ValueError(f"Missing kernel module {name}")
                record(out, "mcp/k/" + name + ".ko", 0o100644, module)
            record(out, "TRAILER!!!", 0)
        (work / "mcp.cpio").replace(IMAGE)
    print("P3853 MCP guest prepared. Next --media boot will use the virtual G45S panel.")


def attach_fileserver(image, config):
    from mmi_sources import catalog
    from mmi_web import RAMDISK, index_files

    source = read_volume(IVI, IVI_INDEX)
    process, = (p for p in load_config(source("etc/eso/framework.json"))["procs"] if p.get("id") == 107)
    # The single-node guest has no remote COMM forwarder. Its unused
    # placeholder occupies the IVI process number of FileserverApplication.
    placeholder, = (p for p in config["procs"] if p.get("id") == 107)
    if (placeholder["name"] != "comm_forwarder" or placeholder["exec"] is not None
            or process["exec"] != "/usr/bin/filesrv" or process["name"] != "FileserverApplication"):
        raise ValueError("Unexpected P3853 file server registration")
    process.update(node="mmx", transport={"comm": {"mmx": process["transport"]["comm"]["ivi"]}})
    config["procs"][config["procs"].index(placeholder)] = process
    with image.open("ab") as out, RAMDISK.open("rb") as disk:
        files = index_files(disk)
        for folder in ("opt", "opt/hmi", "opt/hmi/ui", "opt/hmi/ui/app", "opt/hmi/ui/app/fonts"):
            record(out, "ivi/" + folder, 0o40755)
        record(out, "ivi/usr/bin/filesrv", 0o100755, source("usr/bin/filesrv"))
        for item in ("etc/eso/filesrv_config.json", "etc/enforcer/filesrv.json", "etc/enforcer/apparmor/filesrv"):
            record(out, "ivi/" + item, 0o100644, source(item))
        for path, (size, checksum, is_app) in catalog().items():
            if not is_app:
                continue
            offset, length = files[path]
            data = os.pread(disk.fileno(), size, offset)
            if length != size or hashlib.sha256(data).hexdigest() != checksum:
                raise ValueError(f"Unexpected P3853 app file: {path}")
            record(out, "ivi/opt/hmi/ui/app" + path, 0o100644, data)
        record(out, "TRAILER!!!", 0)


def attach(work, image, config, routes):
    # Keep the display, popup and input managers on the same local COMM bus.
    source = read_volume(SYS, INDEX)
    processes = load_config(source("etc/eso/framework.json"))["procs"]
    services = load_config(source("etc/eso/rudi.json"))["services"]
    with zipfile.ZipFile(io.BytesIO(routes)) as archive:
        props = archive.read("native-routes.properties")
    vehicle, = (s for s in services if s["path"] == "/vehicleinformation")
    if (vehicle["type"] != "viwi" or vehicle["locators"] != ["comm://399:31"]
            or not any(p["id"] == 399 and p["name"] == "native_bl" for p in processes)):
        raise ValueError("Unexpected P3853 vehicle data service")
    props += b"\n/vehicleinformation=comm://399:31\n"
    for pid, role in ((398, "display"), (397, "popup"), (395, "input")):
        path = f"/mcp{role}manager"
        process, = (p for p in processes if p.get("id") == pid)
        service, = (s for s in services if s["path"] == path)
        if (process["name"] != f"mcp_{role}manager" or service["type"] != "rsi"
                or service["locators"] != [f"comm://{pid}:1"]
                or any(p.get("id") == pid or p["name"] == process["name"] for p in config["procs"])):
            raise ValueError(f"Incompatible P3853 route: {path}")
        process.update(node="mmx", transport={"comm": {"mmx": process["transport"]["comm"]["sys"]}})
        config["procs"].append(process)
        props += f"\n{path}=comm://{pid}:1\n".encode()
    jar = work / "app/lib/routes.jar"
    with zipfile.ZipFile(jar, "w") as archive:
        for path in work.glob("NativeRoutes*.class"):
            archive.write(path, path.name)
        archive.writestr("native-routes.properties", props)
    jar.chmod(0o644)  # The guest launches Java as mmi, not as the initramfs owner.
    with image.open("ab") as out, IMAGE.open("rb") as src:
        shutil.copyfileobj(src, out)
        record(out, "mcp/etc/passwd", 0o100644,
               b"root:x:0:0::/:/bin/false\ndisplaymgr:x:1081:1081::/tmp:/bin/false\n"
               b"popupmgr:x:1082:1082::/tmp:/bin/false\ninputmgr:x:1083:1083::/tmp:/bin/false\n")
        record(out, "mcp/etc/group", 0o100644,
               b"root:x:0:\nvideo:x:44:displaymgr\ndisplaymgr:x:1081:\npopupmgr:x:1082:\ninputmgr:x:1083:\n")
        for item in ("usr/bin/mcp_inputmanager", "usr/bin/mcp_popupmanager"):
            record(out, "mcp/" + item, 0o100755, source(item))
        record(out, "mcp/etc/eso/popupmanager.json", 0o100644, source("etc/eso/popupmanager.json"))
        record(out, "mcp/etc/eso/framework.json", 0o100644, json.dumps(config).encode())
        record(out, "app/mcp.sh", 0o100755, (TOOLS / "mmi_mcp_init.sh").read_bytes())
        record(out, "TRAILER!!!", 0)


if __name__ == "__main__":
    build()

