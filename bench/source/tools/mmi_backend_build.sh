#!/bin/bash
# Build the isolated Java lab from pinned Ubuntu packages and the local Audi IVI.
set -euo pipefail
cd "$(dirname "$0")/.."
project=$PWD
backend=$project/.local-mmi/backend
test -s .local-mmi/ivi.cpio || { echo 'Missing IVI ramdisk' >&2; exit 1; }
umask 077
mkdir -p "$backend/packages"
work=$(mktemp -d "$backend/build.XXXXXXXX")
trap 'rm -rf "$work"' EXIT
mkdir "$work/root"
cd "$work/root"
chmod 755 .
umask 022
mkdir -p dev proc sys tmp run app/lib var/log var/tmp modules
while read -r sha path; do
    pkg="$backend/packages/${path##*/}"
    if ! test -s "$pkg"; then
        curl --fail --location --retry 2 -o "$work/download" "https://ports.ubuntu.com/ubuntu-ports/$path"
        printf '%s  %s\n' "$sha" "$work/download" | shasum -a 256 -c -
        mv "$work/download" "$pkg"
    fi
    printf '%s  %s\n' "$sha" "$pkg" | shasum -a 256 -c -
    data=$(ar t "$pkg" | awk '/^data\.tar\./ {print $1}')
    if [[ $pkg == */linux-modules-* ]]; then
        ar -p "$pkg" "$data" | bsdtar -xf - -C modules --strip-components=1 \
            --include='*/net_failover.ko' --include='*/virtio_net.ko' --include='*/failover.ko' \
            --include='*/soundcore.ko' --include='*/snd.ko' --include='*/snd-timer.ko' \
            --include='*/snd-pcm.ko' --include='*/snd-seq-device.ko' --include='*/snd-rawmidi.ko' \
            --include='*/gameport.ko' --include='*/snd-ens1370.ko' \
            --include='*/xhci-pci-renesas.ko' --include='*/xhci-pci.ko' \
            --include='*/usb-storage.ko' --include='*/nls_iso8859-1.ko'
    else
        ar -p "$pkg" "$data" | bsdtar -xf -
    fi
done < "$project/tools/mmi_backend_packages.txt"

ln -s busybox bin/sh
bsdtar -xf "$project/.local-mmi/ivi.cpio" \
    opt/hmi/bl/bin/{config,product} opt/hmi/bl/lib/product-all.jar opt/hmi/bl/lib-speech/speech-dialogs-all.jar \
    usr/share/esofw/fw_combined.jar opt/java/lib/ext/{junixdomainnet,conscrypt_openjdk_jni}.jar \
    opt/java/lib/aarch64/{libjni_fw_util_os,libjunixdomainnet}.so \
    etc/eso/{viwibridge_whitelist,scopes,rudi_dos,comm_access}.json etc/version_info.txt \
    usr/bin/broker usr/lib/{libcomm,libiplutil,libosal,libiplcommon,libtracing}.so 'usr/lib/libdns_sd.so*'
mv opt/hmi/bl/bin/config app/config
# Read only the two release identifiers. Never execute the vehicle launcher.
python3 - <<'PY'
import re
from pathlib import Path

launcher = Path("opt/hmi/bl/bin/product").read_text()
flags = []
for name in ("HMI", "MW"):
    flag, = re.findall(rf'"(-D{name}_Version=release-[a-zA-Z0-9.:-]+)"', launcher)
    flags.append(flag)
Path("app/versions.args").write_text("\n".join(flags) + "\n")
PY
rm opt/hmi/bl/bin/product
mv opt/hmi/bl/lib/product-all.jar opt/hmi/bl/lib-speech/speech-dialogs-all.jar \
    usr/share/esofw/fw_combined.jar opt/java/lib/ext/*.jar opt/java/lib/aarch64/*.so app/lib/
mv etc/eso/*.json app/config/
printf 'root:x:0:0:root:/root:/bin/sh\nmmi:x:1022:1022:MMI:/tmp:/bin/sh\nbroker:x:1010:1010:Broker:/tmp:/bin/sh\n' > etc/passwd
printf 'root:x:0:\nmmi:x:1022:\nbroker:x:1010:\n' > etc/group
printf '127.0.0.1 localhost mmi\n::1 localhost\n' > etc/hosts

ivi_archive="$project/.local-mmi/ivi.cpio"
bsdtar -tf "$ivi_archive" > "$work/ivi-entries"
if awk '
    $0 == "opt/audio/bin/audioProc" { executable=1 }
    $0 == "opt/audio/etc/audio.json" { config=1 }
    END { exit !(executable && config) }' "$work/ivi-entries"; then
    bsdtar -xf "$ivi_archive" opt/audio/bin/audioProc opt/audio/etc/audio.json \
        etc/asound.conf usr/bin/audioProc \
        usr/lib/{libdsicommon,libservmngt,libsadheader,librudi_comm,librudi_core,librudi_runtime,librudi_viwi}.so \
        'usr/lib/libxml2.so.2*' 'gpl/lib/libasound.so.2*'
    if grep -qx 'opt/audio/share/Wavefiles' "$work/ivi-entries"; then
        bsdtar -xf "$ivi_archive" opt/audio/share/Wavefiles
    fi
    ln -s /app/config/comm_access.json etc/eso/comm_access.json
    ln -s /app/config/tracing.json etc/eso/tracing.json
    persistence_runtime=no
    if awk '
        $0 == "opt/persistence/persistenceTNG_mibhigh" { executable=1 }
        $0 == "opt/persistence/persistence.json" { config=1 }
        END { exit !(executable && config) }' "$work/ivi-entries"; then
        bsdtar -xf "$ivi_archive" opt/persistence/persistenceTNG_mibhigh opt/persistence/persistence.json
        mv opt/persistence/persistenceTNG_mibhigh usr/bin/
        mv opt/persistence/persistence.json etc/eso/
        rmdir opt/persistence
        persistence_runtime=yes
    fi
    bsdtar -xOf "$ivi_archive" etc/eso/framework.json > "$work/ivi-framework.json"
    python3 - app/config/framework.json "$work/ivi-framework.json" app/framework-local.json "$persistence_runtime" <<'PY'
import json
import re
import sys
from pathlib import Path


def read_framework(path):
    # Firmware configuration permits comments outside quoted strings.
    tokens = r'("(?:\\.|[^"\\])*")|(?:#[^\n]*|//[^\n]*|/\*[\s\S]*?\*/)'
    return json.loads(re.sub(tokens, lambda match: match[1] or "", path.read_text()))


pc_path, ivi_path, output_path = map(Path, sys.argv[1:4])
pc = read_framework(pc_path)
ivi = read_framework(ivi_path)
pc["nodes"]["mmx"]["transport"]["comm"]["mmx"] = ivi["nodes"]["ivi"]["transport"]["comm"]["ivi"]
pc_processes = {process["name"]: process for process in pc["procs"]}
ivi_processes = {process["name"]: process for process in ivi["procs"]}
local_processes = [("broker", "sys"), ("hmi", "ivi"), ("audioProc", "ivi")]
if sys.argv[4] == "yes":
    local_processes.append(("persistence_mibhigh", "sys"))
for name, node in local_processes:
    pc_processes[name]["transport"]["comm"]["mmx"] = ivi_processes[name]["transport"]["comm"][node]
output_path.write_text(json.dumps(pc, indent=2) + "\n")
# Only the disposable full application guest includes these additional processes.
for name, node in (("persistence_mibhigh", "sys"), ("media", "ivi"), ("navigationProc", "ivi"),
                   ("esohwr", "ivi")):
    pc_processes[name]["transport"]["comm"]["mmx"] = ivi_processes[name]["transport"]["comm"][node]
pc_processes["esohwr"]["exec"] = ivi_processes["esohwr"]["exec"]
sync = pc_processes["mibkombisync2server"]
ivi_sync = ivi_processes["mibkombisync2server"]
if sync["id"] != 365 or ivi_sync["id"] != sync["id"] or ivi_sync["exec"] != "/usr/bin/mibkombisync2service":
    raise ValueError("Unexpected P3853 KombiSync configuration")
sync["exec"] = ivi_sync["exec"]
sync["transport"]["comm"] = {"mmx": ivi_sync["transport"]["comm"]["ivi"]}
manager = pc_processes["servicemgr"]
manager["exec"] = "/usr/bin/servicemgrmibhigh"
manager["transport"]["comm"]["mmx"] = ivi_processes["servicemgr"]["transport"]["comm"]["ivi"]
native = ivi_processes["native_bl"]
native["node"] = "mmx"
native["transport"]["comm"] = {"mmx": native["transport"]["comm"]["sys"]}
pc["procs"].append(native)
output_path.with_name("framework-native.json").write_text(json.dumps(pc, indent=2) + "\n")
PY
else
    echo 'IVI ramdisk lacks the native audio runtime. Rebuild it with tools/mmi_ramdisk.py to enable audio DSI.'
fi

install -m 755 "$project/tools/mmi_backend_init.sh" init
umask 077
find . -print0 | cpio -o -0 --format newc -R 0:0 > "$work/service.cpio"
mv "$work/service.cpio" "$backend/service.cpio"
