"""Check extracted NavDB package dependencies and SD payloads without installing them."""
import hashlib
import json
import sys
import tarfile
from pathlib import Path


MAPS = Path(__file__).resolve().parents[1] / ".local-mmi/maps"
VERSION = "1620.158.0"


def selection():
    names = {"NavDB." + part for part in ("ROOT", "ROOT_INSTANT", "CONFIG", "Global", "MUR", "DTM_3", "DTM_4")}
    names.update({"NavDB.ITA_2171_A", "Eggnog.common_eu", "Eggnog.1142_ITA_I1", "Eggnog.1143_ITA_I2",
                  "Eggnog.1144_ITA_I4", "Eggnog.1145_ITA_MLT_I3I5M9", "HWR.ECE_EU", "Truffles.common",
                  "Truffles.malta_2169", "Truffles.san_marino_2170", "Truffles.vatican_2171",
                  "TrufflesSpeech.EU_ITA_common", "TrufflesSpeech.common", "TrufflesSpeech.commonPOI",
                  "TrufflesSpeech.commonPostalCode"})
    for region in range(2159, 2172):
        names.update(f"NavDB.ITA_{region}{suffix}" for suffix in ("", "_E", "_O"))
        names.update({f"Truffles.italia_{region}", f"TrufflesSpeech.EU_ITA_{region}"})
    return sorted(names)


def audit(root):
    root = root.resolve()
    packages = {}
    issues = set()
    for name in selection():
        path = root / "Data" / name / "0/PACKAGE.CFG"
        if path.resolve() != path or not path.is_file():
            issues.add(f"Missing package: {name}")
            continue
        manifest = json.loads(path.read_bytes())
        if manifest["id"] != name or path.resolve() != path:
            raise ValueError(f"Unexpected package path or ID: {name}")
        packages[name] = manifest

    # CUInfo is localized SD release text, not an installable Data package.
    cu = root / "Meta/NavDB/CUInfo"
    for language in ("default", "it_IT"):
        text = cu / (language + ".txt")
        if not text.is_file() or "VERS=2025.12_P1620" not in text.read_text().splitlines():
            issues.add(f"Missing or wrong CUInfo: {language}")
    verified = size_only = unmatched = 0
    for name, manifest in packages.items():
        meta = root / "Meta" / name.replace(".", "/", 1) / (VERSION + ".mnf")
        if not meta.is_file() or meta.resolve() != meta:
            issues.add(f"Missing SD manifest: {name}")
            continue
        module = json.loads(meta.read_bytes())
        installer = root / "Data" / name / "0/installer.txt"
        hw, = module["HWIndex"]
        if (module["PackageName"] != name or module["PackageVersion"] != VERSION
                or hw["InstallerFile"] != name + "/0/installer.txt" or not installer.is_file()
                or installer.resolve() != installer):
            issues.add(f"Invalid SD installer: {name}")
            continue
        # The module metadata does not specify the checksum algorithm or scope.
        if hw["CheckSum"] != [hashlib.sha1(installer.read_bytes()).hexdigest()]:
            unmatched += 1
        for dep in manifest["depends"] + manifest["requires"]:
            target = dep["id"]
            if target == "NavDB.CUInfo" and dep["version"] == manifest["version"]:
                continue
            if target not in packages:
                issues.add(f"{name} requires missing {target}")
            elif packages[target]["version"] != dep["version"]:
                issues.add(f"{name} requires another version of {target}")
        for item in manifest["files"]:
            relative = item["path"]
            if relative.startswith("Meta/"):
                continue  # OTA metadata paths can differ from the SD layout.
            path = root / relative
            if not relative.startswith(f"Data/{name}/0/") or path.resolve() != path:
                raise ValueError(f"Unexpected payload path: {relative}")
            if not path.is_file() or path.stat().st_size != item["size"]:
                issues.add(f"Missing or wrong size: {relative}")
                continue
            if "sha256" not in item:
                size_only += 1
                continue
            with path.open("rb") as stream:
                digest = hashlib.sha256()
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
            if digest.hexdigest() != item["sha256"]:
                issues.add(f"Mismatched SHA-256: {relative}")
                continue
            verified += 1
    print(f"P1620 manifests: {len(packages)} | SHA-256 OK: {verified} | without SHA-256: {size_only} | issues: {len(issues)}")
    if unmatched:
        print(f"SD installer checksums unverified: {unmatched} differ from plain file SHA-1")
    for issue in sorted(issues):
        print(issue)
    return 2 if issues else 0


def regional_archive(output):
    # Only regular files listed in NavDB Copy operations can enter the guest.
    # Do not execute installer commands or fabricate the installation registry.
    seen = {}
    total = 0
    with tarfile.open(output, "x", format=tarfile.USTAR_FORMAT) as archive:
        for name in selection():
            if not name.startswith("NavDB."):
                continue
            folder = MAPS / "Data" / name / "0"
            spec = json.loads((folder / "installer.txt").read_bytes())
            for op in spec["Operations"]:
                if op["Type"] != "Copy":
                    continue
                dest = Path(op["Destination"]).relative_to("/var/navdb/database")
                for item in op["Files"]:
                    source = Path(item["Source"])
                    relative = dest / source
                    path = folder / source
                    if (source.is_absolute() or ".." in relative.parts or path.resolve() != path
                            or not path.is_file() or path.stat().st_size != item["FileSize"]):
                        raise ValueError(f"Invalid regional file: {relative}")
                    with path.open("rb") as stream:
                        sums = [hashlib.sha1(block).hexdigest() for block in iter(lambda: stream.read(8388608), b"")]
                    if item["CheckSumSize"] != 8388608 or sums != item["CheckSum"]:
                        raise ValueError(f"Bad map block: {relative}")
                    if relative in seen:
                        if item["CheckSum"] != seen[relative]:
                            raise ValueError(f"Conflicting map file: {relative}")
                        continue
                    seen[relative] = item["CheckSum"]
                    total += item["FileSize"]
                    if total > 3 * 1024**3:
                        raise ValueError("Regional database exceeds RAM budget")
                    info = tarfile.TarInfo(relative.as_posix())
                    info.uid, info.gid, info.mode, info.size = 1043, 20004, 0o664, item["FileSize"]
                    with path.open("rb") as stream:
                        archive.addfile(info, stream)
    print(f"NavDB regional copy: {len(seen)} files, {total} bytes", flush=True)


if __name__ == "__main__":
    if sys.argv[1:] == ["--selection"]:
        for name in selection():
            print(f"Data/{name}/0/*")
            print("Meta/" + name.replace(".", "/", 1) + "/" + VERSION + ".mnf")
        print("Meta/NavDB/CUInfo/*")
        print("Meta/NavDB/" + VERSION + ".mnf")
    elif len(sys.argv) == 3 and sys.argv[1] == "--regional":
        if audit(MAPS):
            sys.exit(2)
        regional_archive(sys.argv[2])
    else:
        sys.exit(audit(MAPS))
