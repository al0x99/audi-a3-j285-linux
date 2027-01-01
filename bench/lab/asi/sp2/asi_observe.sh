#!/bin/sh
# Serial observations only. No shell, ports or host shares.
export PATH=/bin
name=$1
launcher=
bb=/bin/busybox
stamp() {
    read -r up rest </proc/uptime
    echo "ASI t=$up $*"
}
while [ ! -e /tmp/servicemgrmibhigh.log ]; do
    "$bb" sleep 1
done
stamp "manager-started mode=$name"
if [ -f /asi-ooc ]; then /bin/sh /asi-ooc start; fi
# The manager can launch an original process itself. Never start a duplicate.
sample() {
    for pname in smartphone_integrator dio_manager gal; do
        for pid in $(pidof "$pname"); do
            path=$(readlink "/proc/$pid/exe")
            status=$(awk '/^(Uid|Threads|PPid|State):/{printf "%s%s ",$1,$2;}' "/proc/$pid/status")
            stamp "process=$pname pid=$pid exe=$path $status"
        done
    done
}
resources() {
    for pname in smartphone_integrator dio_manager gal; do
        for pid in $(pidof "$pname"); do
            sockets=$(ls -l "/proc/$pid/fd" 2>/dev/null | grep -c 'socket:\[')
            mapped=$(awk '$6 ~ /\/(libairplay|libautoreceiver|libgalrfcomm)\.so$/ {seen[$6]=1}
                       END {for(lib in seen) print lib}' "/proc/$pid/maps" 2>/dev/null)
            stamp "process=$pname pid=$pid sockets=$sockets mapped=$mapped"
        done
    done
}
summary() {
    resources
    awk '/[Ss]martphone_integrator|dio_manager|[[:space:]]gal[[:space:]]/{c++}
         END {print "ASI manager-lines", c+0}' /tmp/servicemgrmibhigh.log
    tail -n 500 /tmp/servicemgrmibhigh.log | grep -Ei 'smartphone_integrator|dio_manager|[[:space:]]gal[[:space:]]' | tail -15 |
        grep -Eiv 'key|pass|cert|auth|licen|token|secret|serial|address|deviceid|uuid|https?://' |
        cut -c1-260 | sed 's/^/ASI manager /'
    if [ -f /tmp/asi-process.log ]; then
        echo "ASI launched-lines $(wc -l </tmp/asi-process.log) bytes=$(wc -c </tmp/asi-process.log)"
        dmesg | awk '/(enforcer|dio_manager|comm="gal")/{n++;if(/DENIED/) d++;if(/segfault|fault at/) f++}
                     END {printf "ASI kernel-events total=%d denied=%d fault=%d\n",n,d,f}'
        awk '/error while loading shared libraries/{link++}
             /[[:space:]](denied|DENIED)/{deny++}
             /[Uu]sage:/{usage++}
             /[Ff]atal|[Ee]xception/{fatal++}
             END {printf "ASI launch-events loader=%d denied=%d usage=%d fatal=%d\n",link,deny,usage,fatal}' /tmp/asi-process.log
        if [ -f /tmp/asi-system.log ]; then
            grep -Ei 'enforcer|dio_manager|[[:space:]]gal\[' /tmp/asi-system.log |
                grep -Eiv 'key|pass|cert|auth|licen|token|secret|serial|address|deviceid|uuid|https?://|digest|hash' |
                grep -Ei 'error|fail|abort|warn|terminat|exception|denied|startup|initializ|process|start|missing|invalid|not found|not exist|bad |cannot|unable|usage|load|open|waiting' |
                cut -c1-245 | tail -10 | sed 's/^/ASI system /'
        fi
        grep -Eiv 'key|pass|cert|auth|licen|token|secret|serial|address|deviceid|uuid|https?://|digest|hash|Error decoding user defined' /tmp/asi-process.log |
            grep -Ei 'error|fail|abort|warn|terminat|exception|denied|startup|initializ|process:|start|missing|invalid|not found|not exist|bad |cannot|unable|usage|load|open|waiting|stop_|shut[dD]own' |
            cut -c1-260 >/tmp/asi-events
        head -40 /tmp/asi-events | sed 's/^/ASI first /'
        tail -40 /tmp/asi-events | sed 's/^/ASI last /'
    fi
}
for step in 1 2 3 4 5; do sleep 2; sample; done
summary
if [ "$name" != supervisor ] && ! pidof "$name" >/dev/null; then
    export IPL_CONFIG_DIR=/etc/eso LD_LIBRARY_PATH=/opt/iap2/lib:/opt/smartphone_integration/lib:/usr/lib:/gpl/lib:/lib
    export IPL_CONFIG_DIR_SMARTPHONE_INTEGRATOR=/opt/smartphone_integration/etc IPL_CONFIG_DIR_EXTDEVCONFIG=/opt/iap2/etc
    export OEM=AU PROJECT=MIB3H REGION=ER HMI_TYPE=G4x CHIP_VENDOR=SAMSUNG BUILD_MODE=production
    # P3853 opt_ivi/smartphone_integration/etc/smartphone_integrator.json, children.
    case "$name" in
        gal)
            export LD_LIBRARY_PATH=/opt/smartphone_integration/lib:/opt/cinemo/lib:/gpl/lib
            export IPL_CONFIG_DIR_GAL=/opt/smartphone_integration/etc
            ;;
        dio_manager)
            export LD_LIBRARY_PATH=/opt/smartphone_integration/lib:/opt/iap2/lib:/opt/cinemo/lib:/opt/opus/lib:/gpl/lib
            export IPL_CONFIG_DIR_DIO_MANAGER=/opt/smartphone_integration/etc LIBIMG_CFGFILE=/etc/config/img.conf
            ;;
    esac
    if [ ! -e /dev/log ]; then
        /bin/busybox syslogd -O /tmp/asi-system.log
    fi
    binary=/opt/smartphone_integration/bin/$name
    stamp "starting enforcer $binary"
    env 'IPL_CONFIG_DIR_SMARTPHONE-VERSIONS=/opt/smartphone_integration/etc' \
        chroot /ivi /usr/bin/enforcer "$binary" </dev/null >/tmp/asi-process.log 2>&1 &
    launcher=$!
    stamp "launcher=$name pid=$launcher"
    for step in 1 2 3 4 5 6 7 8 9 10; do
        [ -d "/proc/$launcher" ] || break
        stamp "launcher=$name exe=$(readlink /proc/$launcher/exe) state=$(awk '/^State:/{print $2}' /proc/$launcher/status)"
        sleep 0.1
    done
fi
for step in 1 2 3 4 5 6 7 8 9 10 11 12; do
    sample
    if [ "$step" = 1 ]; then resources; fi
    if [ -n "$launcher" ] && ! kill -0 "$launcher" 2>/dev/null; then
        wait "$launcher"
        stamp "launcher=$name exit=$?"
        break
    fi
    sleep 5
done
sample
summary
if [ -f /asi-ooc ]; then /bin/sh /asi-ooc report; fi
echo "ASI done $name"
poweroff -f
