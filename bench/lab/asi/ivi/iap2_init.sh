#!/bin/sh
# PID 1 of the ephemeral guest. Neither the PC supervisor nor any USB device is present.
bb=/bin/busybox
stamp() {
    read -r up rest </proc/uptime
    echo "IVI t=$up $*"
}
shutdown() {
    "$bb" poweroff -f
}
set -e
"$bb" mount -t devtmpfs devtmpfs /dev
"$bb" mount -t proc proc /proc
"$bb" mount -t sysfs sysfs /sys
"$bb" mount -t securityfs securityfs /sys/kernel/security
"$bb" mount -t tmpfs -o mode=1777,nodev,nosuid,noexec tmpfs /tmp
"$bb" mount -t tmpfs -o mode=0755,nodev,nosuid,noexec tmpfs /run
"$bb" mkdir -p /dev/shm
"$bb" chmod 1777 /dev/shm
"$bb" hostname -F /etc/hostname
"$bb" ip link set lo up
"$bb" syslogd -O /tmp/ivi-syslog
ulimit -c 0
stamp "kernel=$("$bb" uname -r) hostname=$("$bb" hostname) net=$("$bb" ls /sys/class/net)"
"$bb" sha256sum /etc/eso/framework.json /etc/enforcer/iap2connectionmanager.json /etc/enforcer/apparmor/iap2 /usr/bin/enforcer @APP@
# Keep only execution events and syscall results. No read/write buffers, arguments or packet data.
tr=/sys/kernel/tracing
set +e
if "$bb" mount -t tracefs tracefs "$tr"; then
    for event in sched/sched_process_exec syscalls/sys_exit_execve syscalls/sys_exit_connect syscalls/sys_exit_bind syscalls/sys_exit_listen; do
        if [ -e "$tr/events/$event/enable" ]; then
            echo 1 >"$tr/events/$event/enable"
            stamp "trace=$event"
        fi
    done
    echo 1 >"$tr/tracing_on"
fi

# The dollar expressions below belong to awk, invoked as a BusyBox applet.
# shellcheck disable=SC2016
sample() {
    exe=$("$bb" readlink "/proc/$pid/exe") || return
    fields=$("$bb" awk '/^(Uid|Gid|Threads|PPid|State):/{printf "%s%s ",$1,$2;}' "/proc/$pid/status")
    stamp "pid=$pid exe=$exe $fields"
    [ "$exe" = "@APP@" ] || return
    "$bb" awk '$6 ~ /\/(libesoiap2|libusb-1.0|libcomm|ld-2.26|libtracing|libRemoteConnectBackend)[.0-9a-z-]*$/ && !seen[$6]++ {print "IVI map",$6}' "/proc/$pid/maps"
    "$bb" awk '$8 ~ /iap2connectionmanager$/ {print "IVI endpoint", $7, $8, "flags=" $4, "type=" $5}' /proc/net/unix
    "$bb" ls -l "/proc/$pid/fd/" 2>/dev/null | "$bb" awk '/socket:\[/ {print "IVI fd",$9,$11}'
}

stamp "launch /usr/bin/enforcer @APP@"
"$bb" env -i LANG=en_US.UTF-8 @ENV@ /usr/bin/enforcer @APP@ </dev/null >/tmp/ivi-output 2>&1 &
pid=$!
stamp "launcher_pid=$pid"
for delay in 0.02 0.05 0.1 0.25 0.5 1 2 3 5 5 5 5 10 10; do
    "$bb" sleep "$delay"
    kill -0 "$pid" 2>/dev/null || break
    sample
done
if kill -0 "$pid" 2>/dev/null; then
    stamp "pid=$pid alive_at_end=1"
    for task in /proc/"$pid"/task/*; do
        read -r name <"$task/comm"
        stamp "tid=${task##*/} name=$name wait=$("$bb" cat "$task/wchan")"
    done
    stamp "profile=$("$bb" cat "/proc/$pid/attr/current")"
else
    wait "$pid"
    stamp "pid=$pid exit=$?"
fi
if [ -e "$tr/tracing_on" ]; then
    echo 0 >"$tr/tracing_on"
    "$bb" grep -E 'filename=(/usr/bin/enforcer|/opt/iap2/bin/)|sys_(connect|bind|listen) ->' "$tr/trace" | "$bb" head -n 80
fi
for src in /tmp/ivi-output /tmp/ivi-syslog; do
    [ -s "$src" ] || continue
    stamp "log=$src lines=$("$bb" wc -l <"$src")"
    "$bb" grep -Ei 'enforcer|iap2connection|error|fail|abort|warn|terminat|exception|denied|startup|initializ|process|start|missing|invalid|not found|not exist|bad |cannot|unable|usage|load|open|waiting|connect' "$src" |
        "$bb" grep -Eiv 'key|pass|cert|auth|licen|token|secret|serial|address|deviceid|uuid|https?://|digest|hash|credential' |
        "$bb" cut -c1-240 | "$bb" head -n 45
done
"$bb" dmesg | "$bb" grep -Ei 'enforcer|iap2connect|apparmor=.*DENIED|segfault' |
    "$bb" grep -Eiv 'key|pass|cert|auth|licen|token|secret|serial|address|deviceid|uuid|https?://|digest|hash|credential' |
    "$bb" cut -c1-240 | "$bb" head -n 20
echo "IVI done"
shutdown
