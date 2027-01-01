#!/usr/bin/env python3
"""Boot two private P3853 service slices. Preserve the stock startup gates and policies."""
import argparse
from contextlib import ExitStack
from functools import lru_cache
import hashlib
import json
import mmap
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import socket
import subprocess
import time

import iap2_probe as base
import ivi_sys as pair
from assets import newc_entries, record
from bench import LINUX, save, sha256
from iap2_probe import check, utc
from smartphone import Volume, clean

SCRIPT = Path(__file__).with_name("ivi_chain_init.sh")
IVI = base.VOLUMES / "9_ivi_root_C3.img"
OPT = base.VOLUMES / "9_opt_ivi_C3.img"
PROGRAMS = {
    "sys": ("rstp", "rccpersistencebackend", "broker", "ooc", "servicemgrSYS", "persistenceTNG_mibhigh"),
    "ivi": ("servicemgrmibhigh", "oocl", "medialauncher", "connectivity_launcher",
            "smartphone_integrator", "iap2connectionmanager", "dio_manager", "gal"),
}
IDS = {100: "broker", 101: "ooc", 102: "servicemgr", 103: "servicemgrSYS",
       104: "persistence_mibhigh", 105: "oocl", 280: "scon_audioProc",
       307: "medialauncher", 315: "connectivity_launcher", 351: "dio_manager",
       353: "smartphone_integrator", 375: "iap2connectionmanager"}


def digest(blob):
    return hashlib.sha256(blob).hexdigest()


def inspect(root, opt, node):
    """Select only original startup fragments and check the role of each guest."""
    def lines(path, first, last):
        return "\n".join(root.read(path).decode().splitlines()[first-1:last])

    fw = clean(root.read("etc/eso/framework.json").decode())
    rows = {r["id"]: r for r in fw["procs"] if r["id"] in IDS}
    check({n: r["name"] for n, r in rows.items()} == IDS, "Unexpected process IDs")
    sm = clean(root.read("etc/eso/servicemgr.json").decode())
    check(sm["use_proc_launcher"] and sm["proc_launcher_exec_name"] == base.LAUNCHER and
          sm["sm_process_name"] == IDS[102 if node == "ivi" else 103], "Wrong service manager")
    meta = dict(routes=rows, manager=sm["sm_process_name"])
    if node == "sys":
        meta.update(pair.settings(root))
        init = "sbin/init"
        start = lines(init, 319, 328)
        check('/bin/waitfor /tmp/runmode' in start and 'read RUNMODE < /tmp/runmode' in start
              and '"$RUNMODE" = "normal"' in start, "Missing SYS gate")
        meta.update(logbuf=lines(init, 155, 156), rstp=lines(init, 179, 186), startup=start, ooc=lines(init, 296, 296),
                    tracing=lines(init, 721, 721), broker_start=lines(init, 219, 219))
        module = root.read("lib/modules/4.4.36/extra/pmnotify.ko")
        meta["pmnotify"] = dict(sha256=digest(module), abi=re.search(rb"vermagic=(\S+)", module)[1].decode(),
                                init=lines(init, 295, 295), pminf=b"/dev/pminf" in root.read("usr/bin/ooc"))
        seq = clean(root.read("etc/eso/servicemgr_sys.json").decode())["on_startup_normal"][:2]
        check([(x["cmd"], x["app"], x["blocking"]) for x in seq] ==
              [("init", "persistence", True), ("run", "persistence", True)], "Unexpected SYS order")
        meta["sequence"] = seq
    else:
        env = lines("etc/rc.d/23_path_env", 1, 25)
        names = "IPL_CONFIG_DIR|IPL_CONFIG_FILE_POPUPCONF|OEM|PROJECT|REGION|HMI_TYPE|CHIP_VENDOR|BUILD_MODE|PATH"
        common = dict(re.findall(rf'^\s*export ({names})="?([/\w.:_-]+)"?\s*$', env, re.M))
        check(len(common) == 9 and common["BUILD_MODE"] == "production", "Unexpected IVI environment")
        start = lines("etc/rc.d/62_servicemanager", 5, 13)
        check(start.count("/bin/waitfor -t 5") == 2 and 'SM_RUNMODE="on_startup_normal"' in start,
              "Missing IVI waits")
        meta.update(environment=dict(common, LANG="en_US.UTF-8"), startup=start,
                    logbuf=lines("etc/rc.d/15_logbuf", 8, 11), ooc=lines("etc/rc.d/90_apps", 15, 15),
                    tracing=lines("etc/rc.d/90_apps", 18, 18))
        seq = clean(root.read("etc/eso/dsistartup.json").decode())["on_startup_normal"][3]["commands"][:7]
        check(seq[0]["cmd"] == "sleep" and seq[0]["timeout"] == 5000 and
              [(x["cmd"], x["app"], x["blocking"]) for x in seq[1:]] ==
              [(cmd, IDS[n], n != 353) for n in (307, 315, 353) for cmd in ("init", "run")], "Bad DSI order")
        children = clean(opt.read(base.PARENT).decode())["children"]
        meta["children"] = {name: children[name] for name in ("iap2connectionmanager", "carplay", "gal")}
        check(all(child["useEnforcer"] for child in meta["children"].values()), "Unexpected child launcher")
        meta["sequence"] = seq
    return meta


def pack(out, root, opt, node, meta):
    """Assemble a newc image in a memfd directly from read-only TFFS files."""
    files, dirs = {}, {"/"}
    meta.update(files=files, profiles={}, permissions={})
    defaults = root.read("etc/ld.so.conf").decode().split()
    check(defaults == ["/lib", "/usr/lib", "/gpl/lib"], "Unexpected loader configuration")

    @lru_cache(None)
    def lookup(path):
        fs, rel = (opt.fs, path[5:]) if path.startswith("/opt/") else (root.fs, path[1:])
        return fs, fs.get_dir_entry_from_path(PurePosixPath(rel))

    permissions = root.read("usr/bin/permissions_" + node + ".sh").decode()
    for path in ["/var/appdata/irc", "/var/appdata/tracing"] + (
            ["/var/persist/persistence"] if node == "sys" else
            ["/var/appdata/carplay", "/var/appdata/media/icab", "/var/appdata/media/mediadb_backup",
             "/var/appdata/media/gracenotedb", "/var/cache/mediadb"]):
        mode = re.search(rf"^chmod (0[0-7]+) {path}$", permissions, re.M)
        ids = re.search(rf"^chown -h (\d+):(\d+) {path}$", permissions, re.M)
        check(mode and ids, path)
        meta["permissions"][path] = [int(mode[1], 8) | 0o40000, int(ids[1]), int(ids[2])]

    def folder(path):
        if path in dirs:
            return
        folder(posixpath.dirname(path))
        _, ent = lookup(path)
        mode, uid, gid = meta["permissions"].get(path, (0o40755, 0, 0))
        if path not in meta["permissions"] and ent:
            check(ent.is_dir, "Unexpected directory alias " + path)
            mode, uid, gid = ent.type.mode, ent.uid, ent.gid
        record(out, path[1:], mode, b"", uid, gid)
        dirs.add(path)

    def put(path, search=()):
        if path in files:
            return
        fs, ent = lookup(path)
        check(ent and (ent.type.is_regular or ent.type.is_symlink), "Missing stock path " + path)
        folder(posixpath.dirname(path))
        blob = fs.read_link(ent) if ent.type.is_symlink else fs.read_file(ent)
        record(out, path[1:], ent.type.mode, blob, ent.uid, ent.gid)
        if ent.type.is_symlink:
            target = posixpath.normpath(posixpath.join(posixpath.dirname(path), blob.decode()))
            files[path] = {"link": target}
            if target not in dirs:
                put(target, search)
            return
        if path in ("/etc/passwd", "/etc/group"):
            return
        files[path] = dict(sha256=digest(blob), size=len(blob))
        if blob[:4] != b"\x7fELF":
            return
        with os.fdopen(os.memfd_create("stock"), "wb") as file:
            file.write(blob)
            file.flush()
            fd = file.fileno()
            text = subprocess.check_output(["readelf", "-hld", f"/proc/self/fd/{fd}"],
                                           pass_fds=(fd,), text=True, env=dict(os.environ, LC_ALL="C"))
        check(re.search(r"Machine:\s+AArch64", text), path)
        deps = files[path]["needed"] = {}
        for name in re.findall(r"\(NEEDED\).*?\[(.*?)\]", text):
            target = next((f"{d}/{name}" for d in (*search, *defaults) if lookup(f"{d}/{name}")[1]), None)
            check(target, f"{node} {path}: unresolved {name}")
            deps[name] = target
            put(target, search)

    def profile(name, search=()):
        path = f"/etc/enforcer/{name}.json"
        p = clean(root.read(path[1:]).decode())
        check(p["apparmor"]["enabled"], name)
        put(path)
        policies = p["apparmor"]["file"]
        for file in policies if isinstance(policies, list) else [policies]:
            put(file)
        meta["profiles"][name] = dict(program=p["program"], policies=policies, ids=p["accessids"])
        put(p["program"], search)

    for path in ("/proc", "/dev", "/sys", "/tmp", "/run", "/var/flags", "/var/persist", "/var/volatile",
                 *meta["permissions"]):
        folder(path)
    if node == "ivi":
        folder("/var/log")
        folder("/var/cache/connectivity")
    else:
        folder("/var/volatile/log")
        put("/var/log")
    folder("/var/volatile/tmp")
    for path in ("/var/run", "/var/tmp", "/var/appdata/persistence", "/bin/sh", "/bin/waitfor", "/bin/logbufc",
                 "/usr/bin/enforcer", "/usr/bin/enforcerd", "/lib/ld-linux-aarch64.so.1",
                 "/usr/lib/libtracing.so", "/etc/ld.so.conf", "/etc/ld.so.cache", "/etc/hosts",
                 "/etc/hostname", "/etc/nsswitch.conf", "/etc/passwd", "/etc/group", "/gpl/lib/libnss_files.so.2",
                 "/gpl/lib/libnss_compat.so.2",
                 "/etc/eso/framework.json", "/etc/eso/comm_access.json", "/etc/eso/servicemgr.json",
                 "/etc/eso/servicemgr_restart.json", "/etc/eso/servicemgr_usercommands.json",
                 "/etc/eso/persistence.json", "/etc/persistence_mapping.json", "/etc/eso/tracing.json",
                 "/etc/eso/traceserver" + node.upper() + ".sembin"):
        put(path)
    for name in (["servicemgrSYS", "rccpersistence", "persistence", "logbuf"] if node == "sys" else
                 ["servicemgrIVI", "media", "media_framework", "connectivity_launcher",
                  "smartphone_integration", "gal", "logbuf"]):
        put(f"/etc/eso/presets/{name}.json")
    plugins = "/usr/lib/tracingPlugins"
    for name, ent in root.fs.read_dir(lookup(plugins)[1]):
        if node == "sys" and name == "libSDCardLogger.so":
            check("SDCardLogger" not in clean(root.read("etc/eso/tracing.json").decode())["server"]["default"]["plugins"],
                  "Unexpected SYS logger")
            continue
        if re.fullmatch(r"lib\w+\.so", name):
            put(plugins + "/" + name)
    searches = {}
    if node == "ivi":
        for child in meta["children"].values():
            lib, = [x for x in child["envs"] if x.startswith("LD_LIBRARY_PATH=")]
            searches[child["exec"]] = lib.split("=")[1].split(":")
        searches["smartphone_integrator"] = meta["routes"][353]["environment"]["LD_LIBRARY_PATH"].split(":")[:2]
    for name in ("logbuf", "traceserver", *PROGRAMS[node]):
        profile(name, searches.get(name, ()))
    if node == "sys":
        put("/bin/mkdir")
        put("/bin/chown")
        put("/etc/rstp.json")
        put("/etc/eso/broker.json")
        put("/etc/eso/servicemgr_sys.json")
    else:
        for path in ("/etc/eso/dsistartup.json", "/etc/eso/connectivity.json", "/opt/" + base.PARENT,
                     "/opt/iap2/etc/iap2connectionmanager.json", "/opt/iap2/etc/extdevconfig.json",
                     "/opt/smartphone_integration/etc/smartphone-versions.json",
                     "/opt/smartphone_integration/etc/gal.json", "/opt/smartphone_integration/etc/dio_manager.json",
                     "/opt/smartphone_integration/etc/extdevconfig.json", "/opt/media/etc/medialauncher.json",
                     "/opt/media/etc/media-versions.json", "/opt/media/etc/media.json", "/opt/media/etc/cdpub.json",
                     "/opt/media/bin/cdpub"):
            put(path)
        put("/opt/media/bin/media", ("/opt/media/lib", "/opt/cinemo/lib", "/opt/iap2/lib"))
        launcher = clean(root.read("etc/eso/connectivity.json").decode())["launcher"]
        for app in launcher["applications"]:
            row = launcher[app["process"]]
            check(row["exec"] == base.LAUNCHER, app)
            profile(posixpath.basename(row["args"][0]))
        put(meta["routes"][315]["exec"])
        check(files[meta["routes"][315]["exec"]] == files[meta["profiles"]["connectivity_launcher"]["program"]],
              "The two stock connectivity paths differ")
    meta["count"] = len(files)


def build(stack, dest):
    cell = base.offline()
    check(int(cell[4:]) >= 3, "Preserve IUSB01 and IUSB02")
    for path, expected in pair.INPUTS.items():
        check(sha256(path) == expected, str(path))
    _, busybox = base.inspect_pc()
    modules = {}
    with base.RADIO.open("rb") as file, mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as data:
        for path, start, size in newc_entries(data):
            if path.startswith("modules/") and Path(path).name in ("failover.ko", "net_failover.ko", "virtio_net.ko"):
                modules[Path(path).name] = data[start:start+size]
    check(len(modules) == 3, "Missing lab adapters")
    images = {}
    meta = dict(cell=cell, utc=utc(), firmware="MHI3_ER_AU_P3853_8W0906961BA C3 index 9",
                inputs={str(p): h for p, h in pair.INPUTS.items()},
                scripts={p.name: sha256(p) for p in (Path(__file__), SCRIPT, Path(pair.__file__),
                                                      Path(base.__file__), Path(base.smartphone.__file__))},
                modules={k: digest(v) for k, v in modules.items()})
    for node in pair.PAIR:
        root = Volume(pair.SYS if node == "sys" else IVI)
        opt = None if node == "sys" else Volume(OPT)
        info = meta[node] = inspect(root, opt, node)
        image = images[node] = stack.enter_context(os.fdopen(os.memfd_create(node), "w+b"))
        pack(image, root, opt, node, info)
        for name, blob in modules.items():
            record(image, name, 0o100400, blob)
        record(image, "bin/busybox", 0o100755, busybox)
        env = " ".join(f"{key}={value}" for key, value in info["environment"].items())
        shell = SCRIPT.read_text().replace("@NODE@", node).replace("@ENV@", env)
        for key in ("startup", "logbuf", "ooc", "tracing", "broker_start", "rstp"):
            snippet = info.get(key, "")
            shell = shell.replace("@" + key.upper() + "@", snippet)
        subprocess.run(["bash", "-n"], input=shell, text=True, check=True)
        record(image, "chain", 0o100700, shell.encode())
        record(image, "TRAILER!!!", 0)
        info["size"] = image.tell()
        image.seek(0)
        info["sha256"] = hashlib.file_digest(image, "sha256").hexdigest()
        image.seek(0)
        print(node, info["count"], info["size"], info["sha256"], flush=True)
    save(dest / "run.json", meta)
    return meta, images


def boot(dest, meta, images):
    """Use only connected, unnamed AF_UNIX endpoints. Keep every failure in its own directory."""
    guests = {}
    start = time.monotonic()
    with ExitStack() as stack:
        wires = [stack.enter_context(x) for x in socket.socketpair()]
        try:
            for index, node in enumerate(pair.PAIR):
                if node == "ivi":
                    while time.monotonic() - start < 45:
                        log = (dest / "sys.log").read_text(errors="replace")
                        if "state=0A" in log and "profile=/usr/bin/broker (enforce)" in log:
                            break
                        check(guests["sys"].poll() is None, "SYS stopped before broker readiness")
                        time.sleep(0.25)
                    else:
                        raise TimeoutError("No stock SYS broker")
                check(base.offline() == meta["cell"], "Cell changed")
                wire = wires[index]
                cmd = [str(base.QEMU), "-L", str(base.QEMU.parent), "-name", meta["cell"] + "-" + node,
                       "-machine", "virt,accel=tcg", "-cpu", "max", "-smp", "2", "-m", "1536", "-nodefaults",
                       "-netdev", f"socket,id=pair,fd={wire.fileno()}", "-device",
                       f"virtio-net-device,netdev=pair,mac=02:00:00:00:00:0{index+1}",
                       "-display", "none", "-serial", "stdio", "-monitor", "none", "-no-reboot",
                       "-kernel", str(base.KERNEL), "-initrd", f"/proc/{os.getpid()}/fd/{images[node].fileno()}",
                       "-append", "console=ttyAMA0 rdinit=/chain quiet panic=1"]
                meta[node].update(start_utc=utc(), command=cmd)
                with (dest / f"{node}.log").open("xb") as log:
                    guests[node] = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log,
                                                    stderr=subprocess.STDOUT, cwd=dest, pass_fds=(wire.fileno(),))
                wire.close()
                meta[node]["qemu_pid"] = guests[node].pid
                save(dest / "run.json", meta)
                print(node, meta[node]["start_utc"], guests[node].pid, flush=True)
            while time.monotonic() - start < 195:
                for node, proc in guests.items():
                    if proc.poll() is not None and "exit_code" not in meta[node]:
                        meta[node].update(end_utc=utc(), exit_code=proc.returncode)
                if all("exit_code" in meta[n] for n in pair.PAIR):
                    break
                time.sleep(0.25)
        finally:
            for node, proc in guests.items():
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                    meta[node]["forced_stop"] = True
                meta[node].setdefault("end_utc", utc())
                meta[node]["exit_code"] = proc.returncode
            meta["closed_utc"] = utc()
            save(dest / "run.json", meta)


def verify(dest):
    meta = json.loads((dest / "run.json").read_bytes())
    for node in pair.PAIR:
        info = meta[node]
        log = (dest / f"{node}.log").read_text(errors="replace")
        check(info["exit_code"] == 0 and not info.get("forced_stop") and "Power down" in log and
              re.search(rf"CHAIN {node} t=[\d.]+ done", log), node + " incomplete")
        hashes = re.findall(r"^([0-9a-f]{64})  (/\S+)$", log, re.M)
        expected = 13 if "/etc/rstp.json" in meta["sys"]["files"] else 11
        check(len(hashes) == expected and all(info["files"][p]["sha256"] == h for h, p in hashes),
              node + " runtime hash mismatch")
        print(node, info["qemu_pid"], info["start_utc"], info["end_utc"], len(hashes), "runtime hashes verified")
        seen = set(re.findall(r"pid=(\d+) exe=(/\S+) .*PPid:(\d+) Uid:(\d+) Gid:(\d+) .*profile=(.*)", log))
        for pid, path, parent, uid, gid, profile in sorted(seen, key=lambda x: int(x[0])):
            if path in ("/bin/waitfor", "/usr/bin/enforcer", "/usr/bin/enforcerd"):
                continue
            print(node, path, "pid", pid, "parent", parent, "uid/gid", uid, gid, profile)
            name = Path(path).name
            if name in info["profiles"]:
                ids = info["profiles"][name]["ids"]
                check(profile.endswith("(enforce)"), path)
                if ids["enabled"]:
                    check((int(uid), int(gid)) == (ids["setuid"], ids["setgid"]), name + " identity mismatch")
        for name in PROGRAMS[node]:
            print(node, name, "exec", len(re.findall(rf"filename=/\S+/{name} ", log)),
                  "sampled", sorted({pid for pid, path, *_ in seen if Path(path).name == name}))
        print(node, "runmode present", log.count("present=/tmp/runmode"),
              "absent", log.count("absent=/tmp/runmode"))
    print("Process and socket checks alone do not prove application registration.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify", type=Path)
    parser.add_argument("--boot", action="store_true")
    parser.add_argument("--series", type=int, default=1)
    args = parser.parse_args()
    if args.verify:
        verify(args.verify)
        return
    os.umask(0o077)
    check(int(base.offline()[4:]) >= 3, "Preserve IUSB01 and IUSB02")
    dest = LINUX / "ivi-chain" / str(args.series) / ("boot" if args.boot else "inspect")
    dest.mkdir(parents=True, exist_ok=False)
    with ExitStack() as stack:
        meta, images = build(stack, dest)
        if args.boot:
            prior = json.loads((dest.parent / "inspect/run.json").read_bytes())
            check(all(prior[n]["sha256"] == meta[n]["sha256"] for n in pair.PAIR) and
                  prior["scripts"] == meta["scripts"], "Preflight mismatch")
            boot(dest, meta, images)
            verify(dest)


if __name__ == "__main__":
    main()
