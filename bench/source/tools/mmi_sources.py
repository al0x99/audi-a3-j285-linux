"""Compare the active viewer's responses with the local P3853 and SW0088 extracts."""
import argparse
import hashlib
from http.client import HTTPConnection, HTTPException
import os
import subprocess
import sys
from urllib.parse import quote

from mmi_web import RAMDISK, SCENES, cluster_scene, index_files

# The indices describe this extraction, not a manufacturer signature.
CATALOGS = (
    ("129-opt_ivi_C3", "hmi/ui/app/", "e5b0907f320850b6a772f536a97e6f880c8b2ebad4ff6309d528418883ccd816"),
    ("48-hmi_ui_res", "", "3db25af69a9358025deeadceb7ae171471effd40487e7a06c754f607fdbb0b96"),
)


def catalog():
    files = {}
    for volume, prefix, digest in CATALOGS:
        index = RAMDISK.parent / "estrazione-p3853/Volumi" / (volume + ".tsv")
        raw = index.read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError(f"Unexpected extraction index: {volume}")
        for line in raw.decode().splitlines():
            name, size, checksum, _ = line.split("\t")
            if not name.startswith(prefix) or size == "link":
                continue
            key = "/" + name[len(prefix):]
            if key in files or ".." in key.split("/"):
                raise ValueError(f"Invalid source path: {key}")
            files[key] = (int(size), checksum, bool(prefix))
    return files


def compare(client, path, expected, *, scene=False):
    headers = {"Host": f"localhost:{client.port}", "Accept-Encoding": "gzip"}
    if scene:
        headers["X-MMI-Scene"] = "AU651"
    client.request("GET", quote(path), headers=headers)
    response = client.getresponse()
    if response.status != 200:
        raise ValueError(f"HTTP {response.status} for {path}")
    if response.read(len(expected) + 1) != expected:
        raise ValueError(f"HTTP payload differs from the expected file: {path}")
    return response.getheader("X-MMI-Source")


def check_renderer():
    from mmi_esel_arm import IMAGE, LIBRARY, original

    if not IMAGE.is_file():
        print("Immagine ARM64 assente · confronto del motore ESEL non eseguito")
        return
    library = "usr/lib/libesel.so"
    expected = original(RAMDISK, library, LIBRARY)
    if original(IMAGE, library) != expected:
        raise ValueError("The renderer library differs from P3853")
    for path, (name, _) in SCENES.items():
        if original(IMAGE, name + ".esel") != cluster_scene(path):
            raise ValueError(f"The renderer scene differs from SW0088: {name}")
    print(f"Immagine ARM64 su disco · libesel.so identica al P3853 ({len(expected)} byte)"
          f" · {len(SCENES)} scene identiche al J285 0088")


def check(port):
    sources = catalog()
    client = HTTPConnection("127.0.0.1", port, timeout=15)
    app = assets = routed = native = total = 0
    try:
        with RAMDISK.open("rb") as disk:
            archive = index_files(disk)
            if archive.keys() != sources.keys():
                raise ValueError("P3853 archive and extraction have different file lists")
            print(f"Banco locale {port} · confronto in sola lettura", flush=True)
            for path, (size, checksum, is_app) in sources.items():
                offset, n = archive[path]
                data = os.pread(disk.fileno(), size, offset)
                if n != size or hashlib.sha256(data).hexdigest() != checksum:
                    raise ValueError(f"P3853 archive differs from the extraction: {path}")
                if port == 3856 and path.startswith("/vendor.") and path.endswith(".js"):
                    # Match only the two expected local endpoint substitutions.
                    for old, new in (
                        (b'"http://"+i.getFrameworkDomain()+":29734",configPath:', b'location.origin,configPath:'),
                        (b'rudi-ws://localhost:14713', b'rudi-ws://localhost:14716'),
                    ):
                        if data.count(old) != 1:
                            raise ValueError("Unexpected P3853 endpoint declarations")
                        data = data.replace(old, new)
                    routed += 1
                origin = compare(client, path, data)
                if is_app:
                    app += 1
                    if origin == "P3853-FileserverApplication":
                        native += 1
                else:
                    assets += 1
            if routed != int(port == 3856):
                raise ValueError("Unexpected number of locally routed bundles")
            print(f"App PC P3853 · {app - routed}/{app} file identici")
            if routed:
                print("Un file vendor.*.js adattato solo per configurazione locale e RUDI sulla porta 14716")
            print(f"Server Audi FileserverApplication · {native}/{app - routed} risposte confermate "
                  "per i file senza modifiche")
            print(f"Risorse P3853 · {assets}/{assets} file identici")
        for path in SCENES:
            data = cluster_scene(path)
            compare(client, path, data, scene=True)
            total += len(data)
        print(f"Scene J285 0088 · {len(SCENES)} file identici · {total} byte")
        if port == 3856:
            check_renderer()
        print("La composizione dei display, i comandi e OpenStreetMap sono del banco.")
        print("Il confronto dei file non attesta l’uscita video nativa.")
    finally:
        client.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--j285", action="store_true", help="check the paired bench on port 3856")
    args = parser.parse_args()
    try:
        check(3856 if args.j285 else 3853)
    except (OSError, ValueError, RuntimeError, HTTPException, subprocess.SubprocessError) as exc:
        sys.exit(f"Source comparison incomplete: {exc}")
