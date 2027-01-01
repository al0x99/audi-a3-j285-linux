#!/bin/sh
# Runs in the full and diagnostic guests. No access to the host filesystem.
set -eu
# The guest uses BusyBox ash, which supports the core dump limit.
# shellcheck disable=SC3045
ulimit -c 0
report_fpk() {
  [ -c /dev/ttyFPK ] || return 0
  awk '$6 == "03" && $8 == "/tmp/rstpfpk/kombisync" { connected=1 }
       END {print "KombiSync local RSTP socket", connected ? "connected" : "disconnected"}' /proc/net/unix
  awk '/^1:/ {for (i=1;i<=NF;i++) if ($i ~ /^(tx|rx):[0-9]+$/) print "FPK virtual UART", $i}' /proc/tty/driver/ttyAMA
  for app in mibkombisync2service esoposprovider; do
    if pidof "$app" >/dev/null; then echo "Process $app running"; else echo "Process $app stopped"; fi
  done
  if [ -f /tmp/servicemgrmibhigh.log ]; then
    awk '
      /event=.app-state-report./ && /app=.(mibkombisync2serverApp|EsoPosProvider)./ {
        app = /mibkombisync2serverApp/ ? "KombiSync" : "Positioning"
        if (match($0, /state=.AS_[A-Z_]+/)) state[app] = substr($0, RSTART+7, RLENGTH-7)
      }
      /Bad GNSS device retrieved/ {gnss=1}
      /Platform persistence call timed out/ {timeout=1}
      /timerRings.*EsoPosProvider.*not responding/ {missed++}
      END {
        for (app in state) print "IVI", app, state[app]
        if (gnss) print "IVI positioning reported invalid GNSS device"
        if (timeout) print "IVI positioning persistence timeout"
        if (missed) print "IVI positioning missed watchdog responses", missed
      }' /tmp/servicemgrmibhigh.log
  fi
}
if [ "$1" = report ]; then
  report_fpk
  while read -r name pid; do
    if kill -0 "$pid" 2>/dev/null && ! grep -q '^State:.*Z ' "/proc/$pid/status"; then
      echo "Process $name running"
    else
      echo "Process $name stopped"
    fi
  done < /tmp/native.pids
  if [ -f /tmp/usb-services ]; then
    for name in device.s devicebinder.s automount.s mediaconnector media; do
      log=/tmp/$name.log
      for event in 'descriptor failed' 'sda1' 'DeviceMounted' 'UsbMountServiceAvailable' 'permission denied'; do
        if grep -qi "$event" "$log"; then echo "USB $name observed $event"; fi
      done
    done
    if [ -d /sys/bus/usb/devices/1-1.1 ] || [ -d /sys/bus/usb/devices/2-1.1 ]; then echo 'USB hub port 1.1 detected'; fi
    grep -oE 'tier=[0-9]+, connected to media connector port=[0-9]+/[0-9]+' /tmp/mediaconnector.log | head -3
    if [ -e /var/tmp/media-con-ctrl ]; then echo "USB connector control present"; fi
    if [ -e /tmp/device-service-connected ]; then echo "USB device service connected"; fi
    awk '/[aA]utomount|[mM]ediaconnector|device[.]s/ { count++ } END {print "USB related Unix sockets",count+0}' /proc/net/unix
  fi
  # Only emit known service states and generic failure categories.
  awk '/ProviderState changed/ && match($0, /DSI(KombiSync|Startup|Persistence2|DataExchangeService|MediaBase|MediaBrowser|MediaPlayer|UnifiedTuner|HybridRadio|AudioManagement|Navigation|NavSystem|MapViewerControl),[0-9]+/) {
    service=substr($0,RSTART,RLENGTH)
    if (match($0, /to=[A-Z_]+/)) state[service]=substr($0,RSTART+3,RLENGTH-3)
  } END {for (item in state) print "DSI", item, state[item]}' /tmp/backend.log
  if [ -s /tmp/navdb.atime ]; then
    before=$(cat /tmp/navdb.atime)
    after=$(stat -c %X /var/navdb/database/ROOT.NDS)
    if [ "$after" -gt "$before" ]; then
      echo 'NavDB ROOT access time advanced'
    else
      echo 'NavDB ROOT access not confirmed'
    fi
  fi
  # Preserve event order without exposing vehicle or map data.
  awk '
    /^HERE (opened |termination signal |normal exit |config watches |launch failed)/ {print}
    /Map path is wrong/ {print "HERE rejected the map path"}
    /PersistenceProxyHandler::.*(not finished in time|before some t)/ {
      if (!timeouts++) print "HERE first persistence timeout at line", NR
    }
    /read_from_coding[(][)].*error .*reading variant string/ && !variant++ {print "HERE could not read vehicle variant at line", NR}
    /parse_variant_info_from_version_file.*using (variant|brand|country) override from version/ {
      if (match($0, /using (variant|brand|country) override/))
        print "HERE version file supplied", substr($0, RSTART + 6, RLENGTH - 15), "at line", NR
    }
    /startApp: navigation Failed to start/ && !fatal++ {print "HERE startup failed at line", NR}
    /PD init failed/ && !position++ {print "HERE positioning initialization failed at line", NR}
    /Navi App FEC not valid/ && !fec++ {print "HERE navigation FEC invalid in guest at line", NR}
    /Navigation not allowed/ && !denied++ {print "HERE navigation not allowed at line", NR}
    /Failed to stop render thread/ && !render++ {print "HERE renderer shutdown failed at line", NR}
    /NavDB[.]map].*No such file/ && !missing++ {print "HERE missing NavDB.map at line", NR}
    /ROOT package is in inconsistent state/ && !bad++ {print "HERE reported an inconsistent ROOT installation"}
    /Failed to set_state FULLY_INITIALIZED/ && !failed++ {print "HERE failed to reach FULLY_INITIALIZED at line", NR}
    END {print "HERE persistence timeouts", timeouts + 0}
  ' /tmp/navStartup.log
  if grep -q 'gracenote.json' /tmp/media.log; then echo 'Check Gracenote configuration'; fi
  if grep -q 'error on parsing config file .*rudi.json' /tmp/media.log; then echo 'Media RUDI parse error'; fi
  exit 0
fi
[ "$1" = start ] || exit 2
cat >> /etc/passwd <<'USERS'
persist:x:1012:1012:Persistence:/var/appdata/persistence:/bin/false
kombisync:x:1013:1013:KombiSync:/nonexistent:/bin/false
rstpfpk:x:1091:1091:FPK serial:/nonexistent:/bin/false
media:x:1031:1031:Media:/var/appdata/media:/bin/false
nav:x:1043:20004:Navigation:/var/navdb/navcache:/bin/false
audioman:x:1070:1070:Audio:/var/appdata/audio:/bin/false
langmaster:x:1086:1086:Language:/tmp:/bin/false
natbl:x:1140:1140:Native BL:/nonexistent:/bin/false
USERS
cat >> /etc/group <<'GROUPS'
persist:x:1012:
kombisync:x:1013:
rstpfpk:x:1091:
media:x:1031:
nav:x:1043:nav
audioman:x:1070:
langmaster:x:1086:
natbl:x:1140:
navdb:x:20004:nav
GROUPS
mkdir -p /var/appdata/media /var/cache/mediadb /var/appdata/audio /var/navdb/navcache /var/appdata/persistence
mkdir -p /var/appdata/media/icab/tmp /var/appdata/media/icab/persistent /var/appdata/media/mediadb_backup /tmp/media
chown -R 1031:1031 /var/appdata/media /var/cache/mediadb /tmp/media
for lib in libsqlite3.so.0 libgnsdk_storage_sqlite.so; do
  if [ -f "/opt/audilib/$lib" ] && [ ! -e "/usr/lib/$lib" ]; then
    ln -s "/opt/audilib/$lib" "/usr/lib/$lib"
  fi
done
chown 1070:1070 /var/appdata/audio
chown 1043:20004 /var/navdb/navcache
chown 1012:1012 /var/appdata/persistence
for item in layerconfig displaymanager servicemgr servicemgr_restart persistence dsistartup; do
  ln -s "/etc/eso/$item.json" "/app/config/$item.json"
done
ln -s /opt/media/etc/media-versions.json /app/config/media-versions.json
ln -s /opt/audio/etc/audio.json /etc/eso/audio.json
export OEM=AU PROJECT=MIB3H REGION=ER HMI_TYPE=G4x CHIP_VENDOR=SAMSUNG BUILD_MODE=production
export NAVIGATION_ROOT=/opt/navigation NAVIGATION_CONFIGURATION=/opt/navigation/etc
export NAVIGATION_RESOURCES=/opt/navigation/share NAVIGATION_MAP_PATH=/var/navdb/database/ROOT.NDS
export IPL_CONFIG_DIR_MEDIA=/opt/media/etc IPL_CONFIG_DIR_EXTDEVCONFIG=/opt/iap2/etc
export IPL_CONFIG_DIR_PERSISTENCE=/etc/eso IPL_CONFIG_DIR_AUDIO=/etc/eso IPL_CONFIG_DIR_RUDI=/etc/eso
export ICU_DATA=/opt/audilib
libs=/opt/audilib:/opt/navigation/lib:/opt/cinemo/lib:/opt/iap2/lib
start_application() {
  name=${1##*/}
  LD_LIBRARY_PATH=$libs start-stop-daemon -S -c "$2" -x "$1" > "/tmp/$name.log" 2>&1 &
  echo "$name $!" >> /tmp/native.pids
}
if [ -s "$NAVIGATION_MAP_PATH" ]; then
  echo 'NavDB ROOT present'
  # Only the disposable RAM copy is observed. Access does not imply acceptance.
  stat -c %X "$NAVIGATION_MAP_PATH" > /tmp/navdb.atime
else
  echo 'NavDB ROOT missing'
fi
start_application /usr/bin/persistenceTNG_mibhigh persist:persist
if [ "${mmi_profile:-}" = full ] || [ "${mmi_profile:-}" = native ]; then
  # Match the IVI startup profile on the guest's second PL011 only.
  if [ -c /dev/ttyAMA1 ]; then
    ln -s /etc/eso/fpk2mib.json /app/config/fpk2mib.json
    mkdir /tmp/rstpfpk
    chown 1091:1091 /tmp/rstpfpk /dev/ttyAMA1
    ln -s /dev/ttyAMA1 /dev/ttyFPK
    LD_LIBRARY_PATH=$libs start-stop-daemon -S -c rstpfpk:rstpfpk -x /usr/bin/rstp_fpk \
      -- -d /dev/ttyFPK -b 115200 -r 1.6 -k >/tmp/rstp_fpk.log 2>&1 &
    echo "rstp_fpk $!" >> /tmp/native.pids
    for _ in 1 2 3 4 5 6 7 8 9 10; do
      [ -S /tmp/rstpfpk/kombisync ] && break
      sleep 0.1
    done
    if [ -S /tmp/rstpfpk/kombisync ]; then
      chgrp 1013 /tmp/rstpfpk/kombisync
      (
        sleep 8
        report_fpk
        for _ in $(seq 1 32); do
          if grep -q "DSIKombiSync: connecting agent 'hmi'" /tmp/servicemgrmibhigh.log; then
            echo 'IVI KombiSync accepted HMI client'
            break
          fi
          sleep 1
        done
      ) &
    else
      echo 'KombiSync socket unavailable'
    fi
  else
    echo 'FPK virtual UART unavailable'
  fi
fi
start_application /usr/bin/native_bl natbl:natbl
start_application /usr/bin/mcp_languagemaster langmaster:langmaster
start_application /opt/audio/bin/audioProc audioman:audioman
if [ "${mmi_mode:-}" = MMI-Diagnostics ] && [ "${mmi_profile:-}" = usb ] && [ -x /sbin/device.s ]; then
  # Keep the probe unprivileged. Never grant mount or device capabilities.
  touch /tmp/usb-services
  echo 'mediacon:x:1030:1030:Media connector:/nonexistent:/bin/false' >> /etc/passwd
  echo 'mediacon:x:1030:' >> /etc/group
  usb_service() {
    name=$1
    shift
    LD_LIBRARY_PATH=$libs start-stop-daemon -S -c mediacon:mediacon -x "/sbin/$name" -- "$@" > "/tmp/$name.log" 2>&1 &
    echo "$name $!" >> /tmp/native.pids
  }
  usb_service device.s
  usb_service devicebinder.s -v
  usb_service automount.s -v
  usb_service mediaconnector -v3 -usbverbose
fi
start_application /opt/media/bin/media media:media
case "${mmi_profile:-}" in
  full|native|regional)
    mkdir -p /var/flags /var/persist/swup/filecopy/versions
    touch /var/flags/HERE_read_variant_info_from_version_info ;;
esac
if [ "${mmi_mode:-}" = MMI-Diagnostics ]; then
  (
    read -r started _ </proc/uptime
    mkdir -p /tmp/navi
    chown 1043:1046 /tmp/navi
    chmod 0750 /tmp/navi
    if [ -x /app/nav-watch ]; then
      LD_LIBRARY_PATH=$libs start-stop-daemon -S -c nav:navdb -x /app/nav-watch > /tmp/navStartup.log 2>&1 &
      echo "navStartup $!" >> /tmp/native.pids
    else
      start_application /opt/navigation/bin/navStartup nav:navdb
    fi
    pid=$!
    code=0
    wait "$pid" || code=$?
    read -r stopped _ </proc/uptime
    echo "HERE navStartup start=${started}s stop=${stopped}s exit=$code"
  ) &
else
  start_application /opt/navigation/bin/navStartup nav:navdb
fi
if [ "${mmi_profile:-}" = full ] || [ "${mmi_profile:-}" = native ]; then
  # Direct invocation registers as testservice. Let the original manager
  # assign the process IDs and start the apps under their IVI profiles.
  mkdir -p /var/log/crashlogs/sm /var/appdata/esoposprovider
  echo 'epp:x:1041:1041:ESO pos provider:/var/appdata/esoposprovider:/bin/false' >> /etc/passwd
  echo 'epp:x:1041:' >> /etc/group
  chown 1041:1041 /var/appdata/esoposprovider
  mount -t securityfs securityfs /sys/kernel/security
  for dir in proc dev sys sys/kernel/security tmp var opt/esoposprovider; do
    mkdir -p "/ivi/$dir"
    mount --bind "/$dir" "/ivi/$dir"
  done
  cp /etc/passwd /etc/group /etc/hosts /ivi/etc/
  cp -L /app/config/*.json /ivi/etc/eso/
  cp /etc/eso/rudi.json /etc/eso/viwibridge_whitelist.json /etc/eso/rudi_dos.json /etc/eso/scopes.json /ivi/etc/eso/
  cp /opt/esoposprovider/etc/esoposprovider.json /ivi/etc/eso/
  sed -i '/"client":{/a\
      "mibkombisync2server":{"enabled":true,"levels":{"channel":{"*":"info"}},"backends":{"ConsoleBackend":{"enabled":true,"levels":{"channel":{"*":"info"}}}}},
    /"servicemgr": {/a\
      "enabled":true, "levels":{"channel":{"*":"info"}},
    /"servicemgr": {/,/"RemoteConnectBackend": {/ {
      /"backends": {/a\
        "ConsoleBackend":{"enabled":true,"levels":{"channel":{"*":"info"}}},
    }' /ivi/etc/eso/tracing.json
  IPL_CONFIG_DIR=/etc/eso chroot /ivi /usr/bin/servicemgrmibhigh --startup-mode on_startup_normal >/tmp/servicemgrmibhigh.log 2>&1 &
  echo "servicemgrmibhigh $!" >> /tmp/native.pids
elif [ "${mmi_mode:-}" = MMI-Diagnostics ]; then
  mkdir -p /var/log/crashlogs/sm
  /usr/bin/servicemgrmibhigh --startup-mode on_startup_normal >/tmp/servicemgrmibhigh.log 2>&1 &
  echo "servicemgrmibhigh $!" >> /tmp/native.pids
fi
