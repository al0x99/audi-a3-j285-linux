#!/bin/sh
# PID 1, ephemeral guest. No IPC producers other than the original service stack.
bb=/bin/busybox
node=@NODE@
stamp() {
    read -r up rest </proc/uptime
    echo "CHAIN $node t=$up $*"
}

# shellcheck disable=SC2016
observe() {
    local pid exe proc comm name
    for proc in /proc/[0-9]*/comm; do
        read -r comm <"$proc" || continue
        case "$comm" in
            enforcer*|broker|rstp|rccpersistence*|ooc*|servicemgr*|persistence*|medialaunch*|connectivity_la*|smartphone_in*|iap2connection*|dio_manager|gal|logbuf|traceserver|media|cdpub|waitfor|connectionmanag*|scon_audio|srelay|telephone|bluetooth|messaging2|btstack|someipbridges) ;;
            *) continue ;;
        esac
        pid=${proc%/comm}
        pid=${pid##*/}
        exe=$("$bb" readlink "/proc/$pid/exe") || continue
        stamp "pid=$pid exe=$exe $("$bb" awk '/^(Uid|Gid|Threads|PPid|State):/{printf "%s%s ",$1,$2;}' "/proc/$pid/status") profile=$("$bb" cat "/proc/$pid/attr/current")"
        case "$comm" in enforcer*|waitfor|logbuf|traceserver) continue ;; esac
        "$bb" ls -l "/proc/$pid/fd/" 2>/dev/null | "$bb" awk '/socket:\[/{gsub(/[^0-9]/,"",$11);print $11,$9}' >"/tmp/fds-$pid"
        "$bb" awk -v pid="$pid" -v node="$node" '
            FILENAME==ARGV[1] {fd[$1]=$2;next}
            $10 in fd && ($2 ~ /:52(6C|6D|6E|70)$/ || $3 ~ /:52(6C|6D|6E|70)$/) {
                print "CHAIN",node,"tcp","pid=" pid,"fd=" fd[$10],"inode=" $10,"local=" $2,"peer=" $3,"state=" $4
            }' "/tmp/fds-$pid" /proc/net/tcp
        "$bb" awk -v pid="$pid" -v node="$node" '
            FILENAME==ARGV[1] {fd[$1]=$2;next}
            $7 in fd && $8 ~ /\/(ooc|oocl|broker|servicemgr(SYS)?|persistence_mibhigh|medialauncher|media|connectivity_launcher|smartphone_integrator|iap2connectionmanager|dio_manager|gal)$/ {
                print "CHAIN",node,"unix","pid=" pid,"fd=" fd[$7],"inode=" $7,$8,"flags=" $4
            }' "/tmp/fds-$pid" /proc/net/unix
    done
    for name in /tmp/runmode /tmp/rstp /tmp/rstpinitframe /tmp/nft_initialized /tmp/opt_mounted /dev/pminf /dev/ttyRSC /dev/serbt1 /tmp/logbuf_init /var/appdata/persistence/persistence.sqlite; do
        if [ -e "$name" ]; then stamp "present=$name"; else stamp "absent=$name"; fi
    done
}

filter() {
    "$bb" grep -Ei 'waitfor|runmode|rstp|ttyRSC|servicemgr|enforcer|pminf|ooc|broker|persist|traceserver|logbuf|medialaunch|connectivity_la|smartphone_in|iap2connection|dio_manager|(^| )gal( |$)|FW_SM|MIB_SM|registr|startup|domain|DENIED|fatal|exception|error|cannot|fail|abort|no such file|not found' |
        "$bb" grep -Eiv 'key|pass|cert|auth|licen|token|secret|serial|address|deviceid|uuid|https?://|digest|hash|credential|vin=|imei|identif|challenge|pin[ :=]|ssid|bluetoothaddr' |
        "$bb" cut -c1-300 | "$bb" head -n 700
}

report() {
    local log
    for log in /tmp/launch.log /tmp/entry.log /tmp/Performance.txt /var/log/logbuf_out; do
        [ -f "$log" ] && [ -s "$log" ] || continue
        stamp "source=$log lines=$("$bb" wc -l <"$log")"
        filter <"$log"
    done
    if [ -e /tmp/logbuf_init ]; then
        stamp "source=logbufc"
        "$bb" timeout 5 /bin/logbufc -d -a 2>&1 | filter
    fi
    stamp "source=dmesg"
    "$bb" dmesg | filter
}

set -e
trap 'echo "CHAIN $node early exit"; "$bb" poweroff -f' EXIT
"$bb" mount -t devtmpfs devtmpfs /dev
"$bb" mount -t proc proc /proc
"$bb" mount -t sysfs sysfs /sys
"$bb" mount -t securityfs securityfs /sys/kernel/security
"$bb" mount -t tmpfs -o size=100M,mode=1777,nodev,nosuid,noexec tmpfs /tmp
"$bb" mount -t tmpfs -o mode=0755,nodev,nosuid,noexec tmpfs /run
"$bb" mount -t tmpfs -o nodev,nosuid,noexec tmpfs /var/volatile
"$bb" mkdir -m 1777 /dev/shm /var/volatile/tmp /var/volatile/log
"$bb" ln -s /proc/self/fd /dev/fd
"$bb" ln -s /proc/self/fd/0 /dev/stdin
"$bb" ln -s /proc/self/fd/1 /dev/stdout
"$bb" ln -s /proc/self/fd/2 /dev/stderr
"$bb" hostname -F /etc/hostname
"$bb" ip link set lo up
for module in failover net_failover virtio_net; do "$bb" insmod "/$module.ko"; done
if [ "$node" = sys ]; then
    ip=10.0.0.131
else
    ip=10.0.0.130
    "$bb" mount -t tmpfs -o size=4k,mode=0775,nodev,nosuid,noexec tmpfs /sys/fs/cgroup
    "$bb" mkdir /sys/fs/cgroup/memory
    "$bb" mount -t cgroup -o rw,nodev,nosuid,noexec,relatime,memory cgroup /sys/fs/cgroup/memory
    "$bb" mount -t tmpfs -o nodev,nosuid,noexec,nodiratime,size=256M,uid=1031,gid=1031,mode=0755 tmpfs /var/cache/mediadb
    "$bb" mount -t tmpfs -o nodev,nosuid,noexec,nodiratime,size=20M,uid=1060,gid=1060,mode=0775 tmpfs /var/cache/connectivity
    "$bb" mkdir -m 0755 /var/volatile/androidauto /var/volatile/carplay
    "$bb" chown gal:gal /var/volatile/androidauto
    "$bb" chown carplay:carplay /var/volatile/carplay
fi
"$bb" ip link set eth0 up
"$bb" ip addr add "$ip/26" dev eth0
"$bb" ip route show
stamp "kernel=$("$bb" uname -r) hostname=$("$bb" hostname)"
"$bb" sha256sum /etc/eso/framework.json /etc/eso/servicemgr.json /usr/bin/enforcer /usr/bin/enforcerd
if [ "$node" = sys ]; then
    "$bb" sha256sum /etc/rstp.json /gpl/lib/libnss_compat-2.26.so
    "$bb" sha256sum /usr/bin/broker /usr/bin/ooc /etc/enforcer/apparmor/ooc /etc/enforcer/apparmor/tee-forward /usr/bin/servicemgrSYS /etc/eso/servicemgr_sys.json /usr/bin/persistenceTNG_mibhigh
else
    "$bb" sha256sum /etc/enforcer/servicemgrmibhigh.json /etc/enforcer/apparmor/servicemgr
    "$bb" sha256sum /usr/bin/servicemgrmibhigh /etc/eso/dsistartup.json /opt/media/bin/medialauncher /opt/connectivity/connectivity_launcher /opt/smartphone_integration/bin/smartphone_integrator /opt/iap2/bin/iap2connectionmanager /opt/smartphone_integration/bin/dio_manager
fi

tr=/sys/kernel/tracing
"$bb" mount -t tracefs tracefs "$tr"
echo 1 >"$tr/events/sched/sched_process_exec/enable"
for syscall in execve execveat chdir; do
    event="$tr/events/syscalls/sys_exit_$syscall"
    [ -d "$event" ] || continue
    echo 'ret < 0' >"$event/filter"
    echo 1 >"$event/enable"
done
echo 1 >"$tr/tracing_on"
ulimit -c 0
umask 0022
set +e
ulimit -e 32
ulimit -r 20
trap - EXIT
export @ENV@
# Fragments from the verified C3 startup files. No forced run mode or ready flags.
{
@LOGBUF@
/bin/waitfor -t 2 /tmp/logbuf_init
/bin/waitfor -t 2 -v /tmp/enforcerd_init
} </dev/null >/tmp/launch.log 2>&1
if [ ! -p /tmp/enforcerd ]; then
    stamp "error=missing_enforcerd"
    report
    "$bb" poweroff -f
fi
if [ "$node" = sys ]; then
@RSTP@
@BROKER_START@
@OOC@
fi
stamp 'entry=stock_manager_sequence'
{
@STARTUP@
} </dev/null >/tmp/entry.log 2>&1
if [ "$node" = ivi ]; then
@OOC@
fi
@TRACING@
if [ "$node" = sys ]; then limit=123; else limit=97; fi
for delay in 0.1 0.3 1 1 2 3 4 5 5 5 5 5 5 5 5 5 5 5 5 5 5 5 5 5 5 5 5 5 5; do
    "$bb" sleep "$delay"
    observe 2>/dev/null
    read -r now rest </proc/uptime
    [ "${now%.*}" -lt "$limit" ] || break
done
echo 0 >"$tr/tracing_on"
"$bb" grep -E 'filename=|sys_(execve|execveat|chdir) ->' "$tr/trace" | "$bb" grep -Ev 'filename=/bin/busybox' | "$bb" head -n 200
report
stamp "done"
"$bb" poweroff -f
