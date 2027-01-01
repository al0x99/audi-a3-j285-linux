#!/bin/sh
# PID 1 in an isolated ARM guest. Only fixed diagnostic labels reach the host.
[ "$$" = 1 ] || { echo "Guest init only" >&2; exit 1; }
set -eu
export PATH=/bin
/bin/busybox --install -s /bin
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
mkdir -p /dev/shm /dev/mqueue
mount -t mqueue mqueue /dev/mqueue
chmod 1777 /tmp /dev/shm
# shellcheck disable=SC3045
ulimit -c 0
ip link set lo up
ip addr add 172.16.250.248/32 dev lo
ip addr add 172.16.250.1/32 dev lo
date -u -s "@${mmi_epoch:?}" >/dev/null

start() {
  executable=$1
  user=$2
  name=${executable##*/}
  shift 2
  start-stop-daemon -S -c "$user" -x "$executable" -- "$@" >"/tmp/$name.log" 2>&1 &
  echo "$name $!" >> /tmp/pids
}

cat >> /etc/passwd <<'USERS'
persist:x:1012:1012:Persistence:/var/appdata/persistence:/bin/false
audioman:x:1070:1070:Audio:/var/appdata/audio:/bin/false
cpdiag:x:5000:2002:CP diagnostics:/tmp:/bin/false
cpsystem:x:5005:2002:CP system:/tmp:/bin/false
asi:x:5002:2002:Bridge:/tmp:/bin/false
cpaudio:x:5004:2002:Companion audio:/tmp:/bin/false
USERS
printf 'persist:x:1012:\naudioman:x:1070:\ncpaudio:x:2002:\n' >> /etc/group
mkdir -p /var/appdata/persistence /var/appdata/audio
chown 1012:1012 /var/appdata/persistence
chown 1070:1070 /var/appdata/audio
ln -s /opt/audio/etc/audio.json /etc/eso/audio.json
ln -s /etc/eso/persistence.json /app/config/persistence.json
export OEM=AU IPL_CONFIG_DIR=/app/config IPL_CONFIG_DIR_PERSISTENCE=/etc/eso
export IPL_CONFIG_DIR_AUDIO=/etc/eso LD_LIBRARY_PATH=/gpl/lib
if [ -f /app/tone.conf ]; then
  for module in soundcore snd snd-timer snd-pcm snd-seq-device snd-rawmidi gameport snd-ens1370; do
    insmod "$(find /modules -name "$module.ko")"
  done
  chown 1070:1070 /dev/snd/pcmC0D0p /dev/snd/controlC0
  export ALSA_CONFIG_PATH=/app/tone.conf
fi
start /usr/bin/broker 1010:1010
cd /var/appdata/persistence
start /usr/bin/persistenceTNG_mibhigh 1012:1012
cd /var/appdata/audio
start /usr/bin/audioProc 1070:1070
cd /

ln -s /cp32/libc.so /lib/ld-musl-armhf.so.1
ln -s libstdc++.so.6.0.24 /cp32/libstdc++.so.6
ln -s libz.so.1.2.11 /cp32/libz.so.1
export IPL_CONFIG_DIR=/stdf/etc/config/production LD_LIBRARY_PATH=/stdf/usr/lib:/cp32
# The XSAL name service and its clients share only the guest's group 2002.
umask 002
start /cp32/procman 5002:2002 -n
for _ in 1 2 3 4 5; do
  sleep 1
  [ ! -s /dev/shm/XSAL_Shm_0_0 ] || break
done
start /cp32/SoundCube 5004:2002
start /stdf/bin/ASIBridge 5002:2002
start /stdf/bin/AudioRouter 5004:2002
start /stdf/bin/SoundController 5004:2002
if [ -x /cp32/SystemManager ]; then
  # Let the IVI subscribe before starting the additional CP clients.
  for _ in 1 2 3 4 5 6 7 8 9 10 11 12; do
    if grep -q 'initial routes received' /tmp/audioProc.log; then break; fi
    sleep 1
  done
  mkdir -p /ramdisk /datastorage/persistence/persistence_bkup /datastorage/dataset_storage /datastorage/dtc_storage
  mount -t tmpfs -o size=10M,mode=0770,uid=0,gid=2002,nodev,nosuid,noexec,strictatime tmpfs /ramdisk
  chown -R 5005:2002 /datastorage/persistence
  chown 5000:2002 /datastorage/dataset_storage /datastorage/dtc_storage
  export TRACE_CONFIG_PATH=/etc
  cat >/etc/trace_config.json <<'TRACE'
{"client":{"default":{"enabled":true,"levels":{"channels":{"*":"info"},"threads":{"*":"info"}},"backends":{"SerialBackend":{"enabled":true}}}}}
TRACE
  if [ -x /usr/bin/rccpersistencebackend ]; then
    echo 'rscpersist:x:1092:1092:RSC persistence:/tmp:/bin/false' >> /etc/passwd
    echo 'rscpersist:x:1092:' >> /etc/group
    IPL_CONFIG_DIR=/app/config LD_LIBRARY_PATH=/gpl/lib start /usr/bin/rccpersistencebackend 1092:1092
  fi
  if [ -f /mmi_easylink.ko ]; then
    if ! insmod /mmi_easylink.ko; then
      echo 'Companion | EasyLink module load failed'
      poweroff -f
    fi
    for ipu in 1 2; do
      node=HiSIP_IPU${ipu}_to_MPU_Queue
      chown 5005:2002 "/dev/$node"
      echo probe > "/sys/class/misc/$node/state"
    done
    if ! start-stop-daemon -S -c 5005:2002 -x /rx-probe; then
      echo 'Companion | ARM32 RX preflight failed'
      poweroff -f
    fi
    if ! rmmod mmi_easylink || ! insmod /mmi_easylink.ko; then
      echo 'Companion | EasyLink reset failed'
      poweroff -f
    fi
    echo 'Companion | ARM32 RX preflight passed and queues reset'
    mkdir -p /dev/easylink
    for node in /dev/HiSIP_*_Queue; do
      chown 5005:2002 "$node"
      ln -s "$node" /dev/easylink/
    done
    echo 'Companion | EasyLink virtual devices ready'
    (
      while :; do
        for ipu in 1 2; do
          state=/sys/class/misc/HiSIP_MPU_to_IPU${ipu}_Queue/state
          read -r _ _ seq bytes _ _ < "$state"
          if [ "$bytes" -gt 0 ]; then
            echo "MBX $ipu $seq"
            # BusyBox ash supports timed reads on the private serial console.
            # shellcheck disable=SC3045
            read -r -t 5 target receipt < /dev/ttyAMA0 || exit 1
            [ "$target $receipt" = "$ipu $seq" ] || exit 1
            echo "$seq" > "$state"
          fi
        done
        # Sample between notifications, after both TX acknowledgements.
        if [ -f /tmp/mbx-sample ]; then
          idle=yes
          for state in /sys/class/misc/HiSIP_*_Queue/state; do
            path=${state%/state}
            read -r maps opens sent pending delivered reads < "$state"
            if [ "$pending" != 0 ]; then idle=no; fi
            echo "Companion | ${path##*/} $maps $opens $sent $pending $delivered $reads"
          done > /tmp/mbx-snapshot
          if [ "$idle" = yes ]; then
            echo 'Companion | mailbox relay snapshot complete'
            cat /tmp/mbx-snapshot
            touch /tmp/mbx-done
            exit 0
          fi
        fi
        sleep 0.05
      done
    ) &
    relay_pid=$!
  fi
  start /cp32/StartupManager 5005:2002
  start /cp32/ECD 5005:2002
  start /cp32/SystemManager 5005:2002
  start /stdf/bin/PersistenceManager 5005:2002 -t
  persistence_pid=$!
  start /stdf/bin/DiagRouter 5000:2002
  start /stdf/bin/DiagCustClient 5000:2002
  start /stdf/bin/DSIBridge 5002:2002
  start /stdf/bin/DsiAsiWrapper 5005:2002
  start /stdf/bin/TunerManager 5005:2002
  if [ -x /app/nav-watch ]; then
    echo 'nav:x:1043:20004:Navigation:/var/navdb/navcache:/bin/false' >> /etc/passwd
    echo 'navdb:x:20004:nav' >> /etc/group
    mkdir -p /tmp/navi /var/navdb/navcache /var/flags /var/persist/swup/filecopy/versions
    chown 1043:1046 /tmp/navi
    chmod 0750 /tmp/navi
    chown 1043:20004 /var/navdb/navcache
    touch /var/flags/HERE_read_variant_info_from_version_info
    (
      export PROJECT=MIB3H REGION=ER HMI_TYPE=G4x CHIP_VENDOR=SAMSUNG BUILD_MODE=production
      export IPL_CONFIG_DIR=/app/config NAVIGATION_ROOT=/opt/navigation NAVIGATION_CONFIGURATION=/opt/navigation/etc
      export NAVIGATION_RESOURCES=/opt/navigation/share NAVIGATION_MAP_PATH=/var/navdb/database/ROOT.NDS
      export ICU_DATA=/opt/audilib LD_LIBRARY_PATH=/opt/audilib:/opt/navigation/lib:/opt/cinemo/lib:/opt/iap2/lib
      start-stop-daemon -S -c nav:navdb -x /app/nav-watch
    ) >/tmp/navStartup.log 2>&1 &
    nav_pid=$!
    for _ in $(seq 1 150); do
      kill -0 "$nav_pid" 2>/dev/null || break
      sleep 1
    done
    if kill -0 "$nav_pid" 2>/dev/null; then echo 'Companion | HERE supervisor still running at 150s'; fi
    awk '/^HERE (opened |termination signal |normal exit |config watches |launch failed)/ {print "Companion |", $0}
         /PersistenceProxyHandler::.*(not finished in time|before some t)/ {timeouts++}
         /PD init failed/ && !position++ {print "Companion | HERE positioning initialization failed"}
         /parse_variant_info_from_version_file.*using variant override/ && !variant++ {print "Companion | HERE version file supplied variant"}
         /NavDB[.]map].*No such file/ && !missing++ {print "Companion | HERE missing NavDB.map"}
         /Navi App FEC not valid/ && !fec++ {print "Companion | HERE navigation FEC invalid in guest"}
         /Navigation not allowed/ && !denied++ {print "Companion | HERE navigation not allowed"}
         /Failed to set_state FULLY_INITIALIZED/ {print "Companion | HERE initialization failed"}
         /on=.311.*destination=.104. info=.established/ && !seen++ {print "Companion | HERE connected to 104"}
         END {print "Companion | HERE persistence timeouts", timeouts + 0}' /tmp/navStartup.log
  elif [ -f /app/tone.conf ]; then
    (
      cd /app
      set --
      while IFS= read -r property; do set -- "$@" "$property"; done < /app/versions.args
      exec env HOME=/tmp IPL_CONFIG_DIR=/app/config LD_LIBRARY_PATH=/gpl/lib mmi_tone=0 mmi_radio_probe=1 \
        start-stop-daemon -S -c mmi:mmi -x /usr/lib/jvm/java-8-openjdk-arm64/jre/bin/java -- "$@" \
        -Xmx768m -Xss512k -Djava.awt.headless=true -Djava.library.path=/app/lib \
        -Dstartup.choreograph.parallel.goals=16 -DHMI_START_TIMEOUT=1800000 \
        -Dipl.config.myProcName=hmi -Dipl.config.dir=/app/config \
        -Dipl.config.dir.hmi_startup=/app/config -Dipl.config.dir.mwservices=/app/config \
        -Dfw.json.buffer=1024 -Drx2.buffer-size=16 -cp '/app/lib/*' WaveProbe
    ) >/tmp/java.log 2>&1 &
    player=$!
    echo 'Companion | Java audio and tuner clients starting'
    for _ in $(seq 1 130); do
      kill -0 "$player" 2>/dev/null || break
      if [ -f /tmp/tone.done ]; then
        echo 'Companion | WavePlayer playback complete'
        for _ in $(seq 1 25); do
          grep -q 'RadioProbe ' /tmp/java.log && break
          sleep 1
        done
        break
      fi
      sleep 1
    done
    awk '/ProviderState changed/ && match($0,/DSI(UnifiedTuner|HybridRadio|AudioManagement|WavePlayer),[0-9]+/) {
      service=substr($0,RSTART,RLENGTH)
      if (match($0,/to=[A-Z_]+/)) state[service]=substr($0,RSTART+3,RLENGTH-3)
    } END {for (item in state) print "Companion | DSI", item, state[item]}' /tmp/java.log
    grep -oE 'WaveProbe (error [0-9]+|failed [A-Za-z]+)|RadioProbe [A-Z_]+' /tmp/java.log | sort -u | head -15 | sed 's/^/Companion | client /'
  else
    sleep 45
  fi
  if [ -f /tmp/rccpersistencebackend.log ]; then
    for target in 100 400 104; do
      if grep -q "on='360'.*destination='$target' info='established'" /tmp/rccpersistencebackend.log; then
        echo "Companion | RCC connected to $target"
      fi
    done
    if grep -Fq 'registered Persistence Backend ASI' /tmp/rccpersistencebackend.log; then
      echo 'Companion | RCC registered Persistence Backend ASI'
    fi
    if grep -Fq 'could not open /tmp/rstp/persistence' /tmp/rccpersistencebackend.log; then
      echo 'Companion | RCC serial channel unavailable'
    fi
  fi
  if grep -Fq 'EV_DCC_RSTP_MMX_PROXY_IS_ALIVE' /tmp/DiagCustClient.log; then
    echo 'Companion | DiagCustClient observed live RSTP proxy'
  fi
  for event in 'SM finished' 'Timeout for group' 'CPA_US_ECD_READY' 'ECD_EV_SUBSCRIBE_SPECIAL_CFM' 'RSTP keys subscribe failed' 'RSTP keys ready with state' 'EV_DCC_RSTP_MMX_PROXY_IS_ALIVE' 'PM_OFF to PM_ON' 'EV_PERSISTENCE_READY' 'assume HIGH' 'HW type detected' 'Region from shared memory' 'Registered sound interface' 'updateAmplifierIdentifier' 'Power Mode of tunermanager'; do
    if grep -Fq "$event" /tmp/*.log; then echo "Companion | observed $event"; fi
  done
  for db in ap_pers vip_pers; do
    file=/ramdisk/$db.db3
    if [ -s "$file" ]; then
      echo "Companion | $db database present"
      if [ "$(head -c 16 "$file" | od -An -tx1 | tr -d ' \n')" = 53514c69746520666f726d6174203300 ]; then
        echo "Companion | $db SQLite header confirmed"
      fi
      for fd in /proc/"$persistence_pid"/fd/*; do
        if [ "$(readlink "$fd")" = "$file" ]; then
          echo "Companion | $db open by PersistenceManager"
          break
        fi
      done
    fi
  done
  if grep -q "on='100' event='connection'.*destination='401' info='established'" /tmp/broker.log; then
    echo 'Companion | DSIBridge (401) connected to broker (100)'
  fi
  if grep -q '/dev/mib3-board/variant' /tmp/TunerManager.log; then
    echo 'Companion | tuner requested board variant'
  fi
  if grep -q '/dev/vsd/control' /tmp/DsiAsiWrapper.log; then
    echo 'Companion | wrapper requested VSD control'
  fi
  if [ -f /mmi_easylink.ko ]; then
    echo 'Companion | queues: maps opens sends pending_bytes receipts read_calls'
    # Java playback can finish before ECD first sends on both IPUs.
    if [ -f /app/tone.conf ]; then
      for _ in $(seq 1 45); do
        read -r _ _ _ _ first _ < /sys/class/misc/HiSIP_MPU_to_IPU1_Queue/state
        read -r _ _ _ _ second _ < /sys/class/misc/HiSIP_MPU_to_IPU2_Queue/state
        if [ "$first" -gt 0 ] && [ "$second" -gt 0 ]; then break; fi
        sleep 1
      done
    fi
    touch /tmp/mbx-sample
    for _ in $(seq 1 50); do
      [ ! -e /tmp/mbx-done ] || break
      kill -0 "$relay_pid" 2>/dev/null || break
      sleep 0.1
    done
    if [ ! -e /tmp/mbx-done ]; then echo 'Companion | mailbox relay incomplete'; fi
    grep -oE 'Ioctl [a-z ]+failed|MMap of queue memory failed|Retry EasyLink_openWriter|EasyLink_get[(][)]returned with Error' /tmp/ECD.log | sort -u | sed 's/^/Companion | /'
  fi
  if grep -q 'EasyLink-Connection not available' /tmp/ECD.log; then
    echo 'Companion | ECD reported EasyLink unavailable'
  fi
  if grep -q 'Failed to load generic settings' /tmp/TunerManager.log; then
    echo 'Companion | tuner settings load failed'
  fi
else
  sleep 13
fi

ok=yes
while read -r name pid; do
  if kill -0 "$pid" 2>/dev/null && ! grep -q '^State:.*Z ' "/proc/$pid/status"; then
    echo "Companion | $name running"
  else
    echo "Companion | $name stopped"
    if grep -q 'Error loading shared library\|error while loading shared libraries' "/tmp/$name.log"; then
      echo "Companion | $name missing runtime dependency"
    fi
    code=0
    wait "$pid" || code=$?
    echo "Companion | $name exit $code"
    if [ "$name" != StartupManager ] || [ "$code" != 0 ]; then ok=no; fi
  fi
done < /tmp/pids
if grep -q "on='100' event='connection'.*destination='400' info='established'" /tmp/broker.log &&
   grep -q "on='357' event='connection'.*destination='400' info='established'" /tmp/audioProc.log; then
  echo 'Companion | audioProc (357) connected to ASIBridge (400) via broker (100)'
  if grep -q 'updateActiveAudioRoutes - initial routes received' /tmp/audioProc.log; then
    echo 'Companion | initial routes received'
  fi
fi
grep -oE 'updateAudioRoutingAvailable=(true|false)' /tmp/audioProc.log | tail -1 | sed 's/^/Companion | /'
if grep -q 'valid amplifier(no update received)' /tmp/audioProc.log; then
  echo 'Companion | waiting for amplifier'
fi
if grep -q 'sent updateAMAvailable(true)' /tmp/audioProc.log; then
  echo 'Companion | audio manager reported available'
else
  echo 'Companion | audio manager availability unconfirmed'
fi
if [ "$ok" = no ]; then echo "Companion | process stopped"; fi
poweroff -f
