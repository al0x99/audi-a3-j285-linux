#!/bin/bash
[ "$$" = 1 ] || { echo "Guest init only" >&2; exit 1; }
export PATH=/bin:/sbin:/usr/bin:/usr/sbin:/gpl/bin:/opt/java/bin
export HOME=/tmp LANG=C TERM=vt100
export PROJECT=MIB3H OEM=AU REGION=ER HMI_TYPE=G4x IPL_CONFIG_DIR=/etc/eso
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
mkdir -p /dev/shm /dev/pts /run /var/log
mount -t tmpfs tmpfs /dev/shm
mount -t devpts devpts /dev/pts
mount -t securityfs securityfs /sys/kernel/security
echo "P3853 | Isolated IVI userspace"
cat /etc/lsb-release
uname -srmo
java -version
/usr/bin/enforcerd >/tmp/enforcerd.log 2>&1 &
/bin/waitfor -t 2 /tmp/enforcerd_init
echo "Starting the original HMI launcher (log: /tmp/hmi.log)"
/usr/bin/runHMI.sh >/tmp/hmi.log 2>&1 &
hmi=$!
sleep 2
head -n 15 /tmp/hmi.log
if kill -0 "$hmi" 2>/dev/null; then
    echo "HMI launcher still running (PID $hmi)"
else
    wait "$hmi"
    echo "HMI launcher exit: $?"
    dmesg | grep -F '/opt/hmi/bl/bin/product' | tail -n 2
fi
echo "Console offline. Digita exit per spegnere la VM."
export PS1='P3853:\w$ '
/bin/bash --noprofile --norc -i
poweroff -f
