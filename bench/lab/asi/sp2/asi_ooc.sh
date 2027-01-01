#!/bin/sh
# Runs only in the one-use ARM guest. Nothing here sends lifecycle messages.
export PATH=/bin
stamp() {
    read -r up rest </proc/uptime
    echo "OOC t=$up $*"
}
sample() {
    for pid in $(pidof ooc); do
        stamp "pid=$pid exe=$(readlink /proc/$pid/exe) $(awk '/^(Uid|Threads|State):/{printf "%s%s ",$1,$2;}' /proc/$pid/status)"
    done
    awk '/@ooc$|\/ooc$/{n++} END {print "OOC local sockets",n+0}' /proc/net/unix
}
case "$1" in
    start)
        set -e
        for dir in proc dev sys sys/kernel/security tmp var; do
            mkdir -p "/asys/$dir"
            mount --bind "/$dir" "/asys/$dir"
        done
        cp /etc/hosts /asys/etc/hosts
        if [ ! -e /dev/log ]; then /bin/busybox syslogd -O /tmp/asi-system.log; fi
        export OEM=AU PROJECT=MIB3H REGION=ER HMI_TYPE=G4x CHIP_VENDOR=SAMSUNG BUILD_MODE=production
        export IPL_CONFIG_DIR=/etc/eso
        stamp 'launching SYS OOC'
        (
            set +e
            chroot /asys /usr/bin/enforcer /usr/bin/ooc </dev/null >/tmp/asi-ooc.log 2>&1
            stamp "launcher exit=$?"
        ) &
        for n in 1 2 3 4; do sleep 0.25; sample; done
        ;;
    report)
        sample
        for src in /tmp/asi-ooc.log /tmp/asi-system.log /tmp/asi-process.log /tmp/servicemgrmibhigh.log; do
            [ -s "$src" ] || continue
            stamp "$src"
            grep -Ei 'ooc|xen|lifecycle|loading shared libraries|missing|fatal|exception|cannot (load|open)|not found|startup.*mode|START_MODULES expired|MODULE_ERROR' "$src" |
                grep -Eiv 'key|pass|cert|auth|licen|token|secret|serial|address|deviceid|uuid|https?://|digest|hash' |
                cut -c1-245 | head -55 | sed 's/^/OOC event /'
        done
        ;;
esac
