#!/bin/sh
# Only for two guests connected by an unnamed, private QEMU socket pair.
bb=/bin/busybox
node=@NODE@
ip=@IP@
stamp() {
    read -r up rest </proc/uptime
    echo "PAIR $node t=$up $*"
}

# Report socket ownership and state only. The awk dollar fields refer to procfs.
# shellcheck disable=SC2016
observe() {
    pid=$1
    exe=$("$bb" readlink "/proc/$pid/exe") || return 1
    stamp "pid=$pid exe=$exe $("$bb" awk '/^(Uid|Gid|Threads|PPid|State):/{printf "%s%s ",$1,$2;}' "/proc/$pid/status") profile=$("$bb" cat "/proc/$pid/attr/current")"
    "$bb" ls -l "/proc/$pid/fd/" 2>/dev/null | "$bb" awk '/socket:\[/{gsub(/[^0-9]/,"",$11);print $11,$9}' >"/tmp/sockets-$pid"
    "$bb" awk -v pid="$pid" -v node="$node" '
        FILENAME==ARGV[1] {fd[$1]=$2;next}
        $10 in fd && ($2 ~ /:526C$/ || $3 ~ /:526C$/) {
            print "PAIR",node,"tcp","pid=" pid,"fd=" fd[$10],"inode=" $10,"local=" $2,"peer=" $3,"state=" $4
        }' "/tmp/sockets-$pid" /proc/net/tcp
    "$bb" awk -v pid="$pid" -v node="$node" '
        FILENAME==ARGV[1] {fd[$1]=$2;next}
        $7 in fd && $8 ~ /\/(broker|iap2connectionmanager|smartphone_integrator)$/ {
            print "PAIR",node,"unix","pid=" pid,"fd=" fd[$7],"inode=" $7,$8,"flags=" $4
        }' "/tmp/sockets-$pid" /proc/net/unix
}

report() {
    for log in /tmp/broker.log /tmp/syslog /tmp/parent.log; do
        [ -s "$log" ] || continue
        stamp "source=$log lines=$("$bb" wc -l <"$log")"
        "$bb" grep -Ei 'enforcer|broker|iap2connection|integrator|error|fail|abort|warn|terminat|exception|denied|startup|initializ|process|start|missing|invalid|not found|not exist|bad |cannot|unable|usage|load|open|waiting|connect' "$log" |
            "$bb" grep -Eiv 'key|pass|cert|auth|licen|token|secret|serial|address|deviceid|uuid|https?://|digest|hash|credential' |
            "$bb" cut -c1-240 | "$bb" head -n 40
    done
    "$bb" dmesg | "$bb" grep -Ei 'enforcer|broker|integrator|apparmor=.*DENIED|segfault' |
        "$bb" grep -Eiv 'key|pass|cert|auth|licen|token|secret|serial|address|deviceid|uuid|https?://|digest|hash|credential' |
        "$bb" cut -c1-240 | "$bb" head -n 20
}

set -e
trap 'echo "PAIR $node early exit"; "$bb" poweroff -f' EXIT
for module in failover net_failover virtio_net; do
    "$bb" insmod "/$module.ko"
done
"$bb" ip link set eth0 up
"$bb" ip addr add "$ip/26" dev eth0
echo "PAIR $node interface=eth0 ip=$ip/26"
"$bb" ip route show
if [ "$node" = ivi ]; then
    # Keep the whole IUSB01 launcher and observer unchanged, including its poweroff.
    # BusyBox opens /dev/null for background jobs before /init mounts devtmpfs.
    [ -c /dev/null ] || "$bb" mknod /dev/null c 1 3
    (
        for delay in 2 2 3 5 5 5 5 5 5 5 4; do
            "$bb" sleep "$delay"
            for proc in /proc/[0-9]*/comm; do
                read -r name <"$proc" || continue
                [ "$name" = iap2connectionm ] || continue
                child=${proc%/comm}
                observe "${child##*/}" || :
            done
        done
    ) &
    exec /init
fi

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
"$bb" syslogd -O /tmp/syslog
ulimit -c 0
stamp "kernel=$("$bb" uname -r) hostname=$("$bb" hostname) net=$("$bb" ls /sys/class/net)"
"$bb" sha256sum /etc/eso/framework.json /etc/eso/broker.json /etc/enforcer/broker.json /etc/enforcer/apparmor/broker /usr/bin/enforcerd /usr/bin/broker
set +e
trap - EXIT
"$bb" env -i @ENV@ /usr/bin/enforcerd </dev/null >/tmp/broker.log 2>&1 &
launcher=$!
stamp "enforcerd=$launcher"
for _ in 1 2 3 4 5 6 7 8 9 10; do
    [ -p /tmp/enforcerd ] && [ -e /tmp/enforcerd_init ] && break
    "$bb" sleep 0.3
done
if [ -p /tmp/enforcerd ] && kill -0 "$launcher" 2>/dev/null; then
    stamp 'enqueue=/usr/bin/broker via=/tmp/enforcerd'
    echo "/usr/bin/broker" >/tmp/enforcerd
else
    stamp "error=enforcerd_unavailable"
fi
for delay in 0.2 0.4 1 2 3 5 5 5 5 5 5 5 5 5 5 5 5 5 5 5; do
    "$bb" sleep "$delay"
    broker=$("$bb" pidof broker)
    if [ -n "$broker" ]; then
        observe "$broker" || break
    elif [ "$delay" = 3 ] || [ "$delay" = 5 ]; then
        stamp "error=broker_not_running"
        break
    fi
done
report
stamp "done"
"$bb" poweroff -f
