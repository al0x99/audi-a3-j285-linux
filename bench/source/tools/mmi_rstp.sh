#!/bin/sh
# Runs only inside a disposable ARM guest.
set -eu
export PATH=/bin
/bin/busybox --install -s /bin
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
mkdir -p /dev/pts
mount -t devpts devpts /dev/pts
echo 'rstprsc:x:1090:1090:RSC:/tmp:/bin/false' >> /etc/passwd
echo 'rstprsc:x:1090:rscpersist' >> /etc/group
echo 'rscpersist:x:1092:1092:RSC persistence:/tmp:/bin/false' >> /etc/passwd
echo 'rscpersist:x:1092:' >> /etc/group
set --
if [ "${mmi_rstp:-}" = fpk ] || [ "${mmi_rstp:-}" = receiver ]; then
  echo 'kombisync:x:1013:1013:KombiSync:/nonexistent:/bin/false' >> /etc/passwd
  echo 'kombisync:x:1013:' >> /etc/group
  set -- -r 1.6
fi
if [ "${mmi_rstp:-}" = receiver ]; then
  # rstp also creates /tmp/rstp-pid as the unprivileged service user.
  chmod 1777 /tmp
  mkdir /tmp/rstpfpk
  chown 1090:1090 /tmp/rstpfpk /dev/ttyAMA1
  chmod 700 /tmp/rstpfpk
  chmod 600 /dev/ttyAMA1
  if [ "${mmi_observe:-}" = live ]; then stty -echo; fi
  start-stop-daemon -S -c rstprsc:rstprsc -x /usr/bin/rstp -- -b 115200 -d /dev/ttyAMA1 "$@" >/tmp/receiver.log 2>&1 &
  receiver=$!
  if ! start-stop-daemon -S -c rstprsc:rstprsc -x /relay; then
    echo 'FPK receiver unavailable'
    poweroff -f
    exit 1
  fi
  kill -0 "$receiver"
  awk '/^1:/ {for (i=1;i<=NF;i++) if ($i ~ /^(tx|rx):[0-9]+$/) print "FPK peer UART", $i}' /proc/tty/driver/ttyAMA
  echo 'FPK receiver complete'
  poweroff -f
  exit 0
fi
for root in /a /b; do
 mkdir -p "$root"/tmp/rstp
 if [ "${mmi_rstp:-}" = fpk ]; then ln -s rstp "$root/tmp/rstpfpk"; fi
 chown -R 1090:1090 "$root/tmp"
 for dir in bin lib usr etc dev proc; do
  mkdir -p "$root/$dir"
  mount -o bind "/$dir" "$root/$dir"
 done
 mount -o bind /dev/pts "$root/dev/pts"
done
/relay &
relay=$!
for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do [ -L /dev/rsc1 ] && break; sleep 0.1; done
chroot /b /bin/start-stop-daemon -S -m -p /tmp/rstp.pid -c rstprsc:rstprsc -x /usr/bin/rstp -- -b 115200 -d /dev/rsc1 "$@" -v -v -v >/dev/logB 2>&1 &
b=$!
sleep 0.2
chroot /a /bin/start-stop-daemon -S -m -p /tmp/rstp.pid -c rstprsc:rstprsc -x /usr/bin/rstp -- -b 115200 -d /dev/rsc0 "$@" -v -v -v -f -k >/dev/logA 2>&1 &
a=$!
for _ in $(seq 1 110); do [ -f /tmp/peer-ready ] && break; sleep 0.1; done
if [ ! -f /tmp/peer-ready ]; then
  echo 'RSTP peer unavailable'
  poweroff -f
  exit 1
fi
ip link set lo up
ip addr add 172.16.250.248/32 dev lo
ip addr add 172.16.250.1/32 dev lo
export IPL_CONFIG_DIR=/app/config LD_LIBRARY_PATH=/gpl/lib
if [ "${mmi_rstp:-}" = fpk ]; then
  cp /app/framework-native.json /app/config/framework.json
  ln -s /etc/eso/fpk2mib.json /app/config/fpk2mib.json
  ln -s /a/tmp/rstp /tmp/rstpfpk
  chgrp 1013 /a/tmp/rstp/kombisync
else
  cp /app/framework-local.json /app/config/framework.json
fi
start-stop-daemon -S -c broker:broker -x /usr/bin/broker >/tmp/broker.log 2>&1 &
broker=$!
if [ "${mmi_control:-}" = silent ]; then
  kill -0 "$broker"
  touch /tmp/broker-started
elif [ "${mmi_rstp:-}" = fpk ]; then
  LD_LIBRARY_PATH=/opt/audilib start-stop-daemon -S -c kombisync:kombisync -x /usr/bin/mibkombisync2service >/tmp/rcc.log 2>&1 &
else
  start-stop-daemon -S -c rscpersist -x /usr/bin/rccpersistencebackend -- -r /a/tmp/rstp/persistence >/tmp/rcc.log 2>&1 &
fi
backend=$!
for _ in $(seq 1 125); do [ -f /tmp/probe-done ] && break; sleep 0.1; done
if kill -0 "$broker"; then echo 'RSTP broker running'; fi
if [ "${mmi_control:-}" != silent ] && kill -0 "$backend"; then echo 'RSTP backend running'; fi
if [ "${mmi_rstp:-}" = fpk ]; then
  awk '$6=="03" && $8=="/tmp/rstpfpk/kombisync" {n++} END {if(n>=2) print "RSTP KombiSync socket connected"}' /proc/net/unix
fi
if [ -f /tmp/rcc.log ]; then
  if grep -q "on='360'.*destination='100' info='established'" /tmp/rcc.log; then echo 'RSTP backend connected to broker'; fi
  if grep -q 'JSON Parser Error' /tmp/rcc.log; then echo 'RSTP mapping parse error'; fi
  if grep -qi 'rstp.*failed' /tmp/rcc.log; then echo 'RSTP backend connection error'; fi
fi
for p in "$a" "$b"; do
  if kill -0 "$p"; then echo "endpoint $p running"; else echo "endpoint $p down"; fi
done
if grep -q 'got INIT_ACK' /tmp/A.log && grep -q 'initDoneCallback' /tmp/A.log && grep -q 'Got Init Message' /tmp/B.log; then
  echo 'RSTP handshake confirmed'
fi
touch /tmp/stop-relay
wait "$relay" || true
poweroff -f
