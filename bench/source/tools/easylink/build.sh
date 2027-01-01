#!/bin/bash
# Cross-build on x86_64 Linux. The only output on stdout is the guest module.
set -euo pipefail
umask 077
source_dir=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cd "$work"
cp "$source_dir"/{Makefile,mmi_easylink.c} .
version=5.15.0-217
fetch() {
  local name=$1 sum=$2 dest=$3 origin=$4
  curl -fsSL --retry 2 -o "$name" "$origin/pool/main/l/linux/$name"
  printf '%s  %s\n' "$sum" "$name" | sha256sum --check - >&2
  dpkg-deb -x "$name" "$dest"
}
ports=https://ports.ubuntu.com/ubuntu-ports
fetch "linux-headers-${version}_${version}.227_all.deb" dd233b9c9e983f8daabf102a672975363eaf93a61cc0b3fde5b95a4335e40d97 arm "$ports"
fetch "linux-headers-$version-generic_${version}.227_arm64.deb" ead2b2f2f2eb924ed95c85541b650b69053b943b426f397e7a3fb8ce10213b15 arm "$ports"
fetch "linux-headers-$version-generic_${version}.227_amd64.deb" 12d726685a07c4067ae116f44c6e1b74dd698d05f00e7433a170f18bdc632a72 host https://archive.ubuntu.com/ubuntu
headers=usr/src/linux-headers-$version-generic
for tool in scripts/basic/fixdep scripts/mod/modpost; do
  cp "host/$headers/$tool" "arm/$headers/$tool"
done
make -C "arm/$headers" M="$PWD" ARCH=arm64 CROSS_COMPILE=aarch64-linux-gnu- modules >&2
aarch64-linux-gnu-strip -g mmi_easylink.ko
cat mmi_easylink.ko
