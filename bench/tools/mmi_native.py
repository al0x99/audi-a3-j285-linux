"""Append original P3853 applications to a disposable diagnostic initramfs."""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
import zlib
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from mmi_ramdisk import DATA, IMAGES, LOCAL, copy_tree, record


@contextmanager
def volume(kind, image, crc):
    from kaitaistruct import KaitaiStream
    from tffsmount.interface import TFFS

    with next(DATA.glob(f"MMX3.fs_{kind}_*/9/{image}_C3.img.swup")).open("rb") as src:
        actual = zlib.crc32(src.read(128))
    with (IMAGES / (image + ".img")).open("rb") as src:
        for chunk in iter(lambda: src.read(1024 * 1024), b""):
            actual = zlib.crc32(chunk, actual)
        if actual != crc:
            raise ValueError(f"{image}: unexpected P3853 image")
        src.seek(0)
        yield TFFS(KaitaiStream(src))


def entry(fs, path):
    result = fs.get_dir_entry_from_path(PurePosixPath(path))
    if result is None:
        raise FileNotFoundError(path)
    return result


def libraries(out, fs):
    # Keep the JRE and its Ubuntu glibc separate from the application libraries.
    for folder in ("usr/lib", "lib", "gpl/lib"):
        for name, item in fs.read_dir(entry(fs, folder)):
            if not re.fullmatch(r"lib[\w+.-]+\.so(?:\.\d+)*", name):
                continue
            if re.match(r"lib(c|m|dl|util|pthread|resolv|rt|anl|nss\w*)[.-]", name):
                continue
            path = "opt/audilib/" + name
            if item.type.is_regular:
                record(out, path, 0o100644, fs.read_file(item))
            elif item.type.is_symlink:
                record(out, path, 0o120777, os.path.basename(fs.read_link(item)))


def firmware_config(fs, name):
    text = fs.read_file(entry(fs, f"etc/eso/{name}.json")).decode()
    tokens = r'("(?:\\.|[^"\\])*")|(?:#[^\n]*|//[^\n]*|/\*[\s\S]*?\*/)'
    return json.loads(re.sub(tokens, lambda match: match[1] or "", text))


def managed_runtime(out, fs):
    # Keep the IVI loader, its cache and the unmodified application profiles
    # together. The Java guest continues to use its own Ubuntu glibc.
    for folder in ("ivi", "ivi/usr", "ivi/gpl", "ivi/etc", "ivi/usr/bin",
                   "ivi/etc/eso", "ivi/etc/enforcer", "ivi/etc/enforcer/apparmor"):
        record(out, folder, 0o40755)
    for folder in ("lib", "usr/lib", "gpl/lib"):
        record(out, "ivi/" + folder, 0o40755)
        for name, item in fs.read_dir(entry(fs, folder)):
            if not re.fullmatch(r"(?:lib|ld-)[a-zA-Z0-9.+_-]+", name):
                continue
            target = f"ivi/{folder}/{name}"
            if item.type.is_regular:
                record(out, target, 0o100755, fs.read_file(item))
            elif item.type.is_symlink:
                record(out, target, 0o120777, fs.read_link(item))
    for path in ("usr/bin/enforcer", "usr/bin/servicemgrmibhigh", "usr/bin/mibkombisync2service",
                 "etc/ld.so.cache", "etc/ld.so.conf", "etc/enforcer/mibkombisync2service.json",
                 "etc/enforcer/esoposprovider.json", "etc/enforcer/apparmor/kombisync",
                 "etc/enforcer/apparmor/esoposprovider"):
        mode = 0o100755 if path.startswith("usr/") else 0o100644
        record(out, "ivi/" + path, mode, fs.read_file(entry(fs, path)))
    provider, = (p for p in firmware_config(fs, "framework")["procs"]
                 if p["name"] == "EsoPosProviderProcess" and p["id"] == 349)
    if provider["exec"] != "/opt/esoposprovider/bin/esoposprovider":
        raise ValueError("Unexpected positioning provider")
    return provider


def native_routes(out, fs, provider=None):
    # Only these VIWI directories from the two local processes are exported.
    allowed = json.loads(Path(__file__).with_name("mmi_vehicle.json").read_bytes())
    routes = {}
    for service in firmware_config(fs, "rudi")["services"]:
        path = service["path"]
        if path.removeprefix("/") not in allowed:
            continue
        locator, = service["locators"]
        if service["type"] != "viwi" or not re.fullmatch(r"comm://(323|399):[1-9]\d*", locator):
            raise ValueError(f"Unexpected native route for {path}")
        routes[path] = locator
    if set(routes) != {"/" + name for name in allowed}:
        raise ValueError("Incomplete P3853 route table")

    with tempfile.TemporaryDirectory(dir=LOCAL / "backend") as directory:
        work = Path(directory)
        subprocess.run(["bsdtar", "-xf", LOCAL / "backend/service.cpio",
                        "./app/lib/product-all.jar", "./app/lib/fw_combined.jar",
                        "./app/config/bundles.properties", "./app/framework-native.json"],
                       cwd=work, check=True)
        framework = json.loads((work / "app/framework-native.json").read_bytes())
        if provider:
            pc, = (p for p in framework["procs"] if p["name"] == provider["name"]
                   and p["id"] == provider["id"])
            pc["exec"] = provider["exec"]
            pc["transport"]["comm"] = {"mmx": provider["transport"]["comm"]["ivi"]}
        # The PC sample assigns ID 323 to deadrec. Only replace that unused entry.
        language, = (p for p in firmware_config(fs, "framework")["procs"]
                     if p["name"] == "mcp_languagemaster" and p["id"] == 323)
        previous, = (p for p in framework["procs"] if p["id"] == language["id"])
        if previous["name"] != "deadrec":
            raise ValueError("Unexpected PC process at ID 323")
        language["node"] = "mmx"
        language["transport"]["comm"] = {"mmx": language["transport"]["comm"]["sys"]}
        framework["procs"][framework["procs"].index(previous)] = language
        record(out, "app/framework-native.json", 0o100644, json.dumps(framework).encode())
        bundles = (work / "app/config/bundles.properties").read_text()
        if bundles.count("mw-logging,startup") != 1:
            raise ValueError("Unexpected P3853 bundle order")
        bundles = bundles.replace("mw-logging,startup", "mw-logging,native-routes,startup")
        bundles += "\nnative-routes=NativeRoutes\n"
        record(out, "app/config/bundles.properties", 0o100644, bundles.encode())
        subprocess.run(["javac", "--release", "8", "-proc:none", "-cp", "app/lib/*", "-d", ".",
                        Path(__file__).with_name("NativeRoutes.java").resolve()], cwd=work, check=True)
        with zipfile.ZipFile(work / "routes.jar", "w") as archive:
            for path in work.glob("NativeRoutes*.class"):
                archive.write(path, path.name)
            archive.writestr("native-routes.properties",
                             "".join(f"{key}={value}\n" for key, value in routes.items()))
        record(out, "app/lib/routes.jar", 0o100644, (work / "routes.jar").read_bytes())


def map_catalog(out):
    # The catalog is only the root of the database, not the regional payloads.
    folder = LOCAL / "maps/Data/NavDB.ROOT/0"
    if not (folder / "ROOT.NDS").is_file():
        return
    # Read the stock copy list as data only. Never run installer operations.
    manifest = folder / "installer.txt"
    if manifest.is_symlink() or manifest.stat().st_size > 1024 * 1024:
        raise ValueError("Invalid NavDB catalog manifest")
    package = json.loads(manifest.read_bytes())
    copy, = (op for op in package["Operations"] if op["Type"] == "Copy"
             and op.get("Destination") == "/var/navdb/database")
    validate, = (op for op in package["Operations"] if op["Type"] == "Validate")
    pending = {item["Source"]: item for item in copy["Files"]}
    if [item["Source"] for item in validate["Files"]] != ["PACKAGE.CFG"]:
        raise ValueError("Unexpected NavDB validation list")
    pending["PACKAGE.CFG"] = validate["Files"][0]
    if not {"ROOT.NDS", "package.db", "version.txt"} <= pending.keys():
        raise ValueError("Missing NavDB root metadata")
    total = 0
    for path in sorted(folder.rglob("*")):
        if path.is_symlink():
            raise ValueError("Unexpected symlink in map catalog")
        name = path.relative_to(folder).as_posix()
        target = "var/navdb/database/" + name
        if path.is_dir():
            record(out, target, 0o40775, uid=1043, gid=20004)
        elif name in pending and path.is_file():
            item = pending.pop(name)
            if total + path.stat().st_size > 128 * 1024 * 1024:
                raise ValueError("Catalog exceeds diagnostic RAM budget")
            data = path.read_bytes()
            size = 8 * 1024 * 1024
            checksums = [hashlib.sha1(data[i:i + size]).hexdigest() for i in range(0, len(data), size)]
            if (item["CheckSumSize"] != size or len(data) != item["FileSize"]
                    or checksums != item["CheckSum"]):
                raise ValueError(f"Invalid NavDB file: {name}")
            if name != "PACKAGE.CFG":
                total += len(data)
                record(out, target, 0o100664, data, uid=1043, gid=20004)
    if pending or total != copy["TotalSize"]:
        raise ValueError("Incomplete NavDB root catalog")
    print(f"NavDB catalog: {total} bytes verified", flush=True)


def build(out, managed=False):
    with (LOCAL / "backend/service.cpio").open("rb") as base:
        shutil.copyfileobj(base, out)
    for path in ("opt", "opt/audilib", "etc/eso", "var/navdb"):
        record(out, path, 0o40755)
    record(out, "var/navdb/database", 0o40775, uid=1043, gid=20004)
    with volume("root_ivi", "ivi_root", 0x7F5FCFCA) as fs:
        libraries(out, fs)
        provider = managed_runtime(out, fs) if managed else None
        if os.environ.get("MMI_USB_DIAGNOSTIC") == "1":
            record(out, "sbin", 0o40755)
            for path in ("sbin/device.s", "sbin/devicebinder.s", "sbin/automount.s",
                         "sbin/mediaconnector", "etc/device.rc", "etc/devicebinder.rc",
                         "etc/automount.rc", "etc/mediaconnector.json"):
                mode = 0o100755 if path.startswith("sbin/") else 0o100644
                record(out, path, mode, fs.read_file(entry(fs, path)))
        for name in ("layerconfig", "displaymanager", "servicemgr", "persistence", "rudi",
                     "viwibridge_whitelist", "scopes", "rudi_dos", "dsistartup",
                     "servicemgr_restart"):
            path = f"etc/eso/{name}.json"
            record(out, path, 0o100644, fs.read_file(entry(fs, path)))
        for path in ("usr/bin/servicemgrmibhigh", "usr/bin/mibkombisync2service", "usr/bin/rstp"):
            record(out, path, 0o100755, fs.read_file(entry(fs, path)))
        record(out, "usr/bin/rstp_fpk", 0o120777, b"/usr/bin/rstp")
        for path in ("etc/rstp.json", "etc/eso/fpk2mib.json"):
            record(out, path, 0o100644, fs.read_file(entry(fs, path)))
    with volume("opt_ivi", "opt_ivi", 0x8430FB32) as fs:
        folders = ["media", "navigation", "audio", "iap2", "cinemo"]
        if managed:
            folders.append("esoposprovider")
        for name in folders:
            record(out, "opt/" + name, 0o40755)
            copy_tree(out, fs, entry(fs, name), "opt/" + name)
    with volume("root_sys", "sys_root", 0xF9C6500D) as fs:
        native_routes(out, fs, provider)
        for path in ("usr/bin/persistenceTNG_mibhigh", "usr/bin/native_bl", "usr/bin/mcp_languagemaster"):
            record(out, path, 0o100755, fs.read_file(entry(fs, path)))
    if os.environ.get("MMI_NAV_WATCH") == "1":
        with tempfile.TemporaryDirectory() as work:
            exe = Path(work) / "nav-watch"
            env = dict(os.environ, GOOS="linux", GOARCH="arm64", CGO_ENABLED="0", GOPROXY="off", GOTOOLCHAIN="local")
            subprocess.run(["go", "build", "-p", "2", "-o", exe, Path(__file__).with_name("mmi_nav_watch.go")],
                           env=env, check=True)
            record(out, "app/nav-watch", 0o100755, exe.read_bytes())
    map_catalog(out)
    record(out, "app/native.sh", 0o100644, Path(__file__).with_suffix(".sh").read_bytes())
    record(out, "TRAILER!!!", 0)


if __name__ == "__main__":
    with Path(sys.argv[1]).open("wb") as stream:
        build(stream, managed=sys.argv[2:] == ["--managed"])
