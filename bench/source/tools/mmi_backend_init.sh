#!/bin/sh
[ "$$" = 1 ] || { echo "Guest init only" >&2; exit 1; }
set -e
export PATH=/bin:/usr/lib/jvm/java-8-openjdk-arm64/jre/bin
/bin/busybox --install -s /bin
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
mkdir -p /dev/shm
mount -t tmpfs -o nosuid,nodev tmpfs /dev/shm
mount -t tmpfs -o nosuid,nodev,size=128M tmpfs /tmp
chmod 1777 /tmp /var/tmp
hostname mmi
date -u -s "@${mmi_epoch:?Missing boot timestamp}" >/dev/null
probe_usb() {
  if [ "${mmi_profile:-}" = usb ] || [ "${mmi_profile:-}" = regional ]; then
    for module in xhci-pci-renesas xhci-pci usb-storage nls_iso8859-1; do
      insmod "$(find /modules -name "$module.ko")"
    done
    device=/dev/sda1
    if [ "$mmi_profile" = regional ]; then device=/dev/sda; fi
    mkdir -p /media/sda1
    attempts=0
    until [ -b "$device" ]; do
      attempts=$((attempts + 1))
      if [ "$attempts" -gt 12 ]; then echo 'USB partition not detected'; exit 1; fi
      sleep 1
    done
    if [ "$mmi_profile" = regional ]; then
      # The private read-only disk contains only the verified regular NavDB files.
      mount -t tmpfs -o size=3072M,nosuid,nodev,noexec,uid=1043,gid=20004,mode=0775 tmpfs /var/navdb/database
      if ! tar -xf /dev/sda -C /var/navdb/database; then
        echo 'NavDB regional extraction failed'
        poweroff -f
      fi
      chown -R 1043:20004 /var/navdb/database
      count=$(find /var/navdb/database -type f | wc -l)
      echo "NavDB regional files in RAM: $count"
      return
    fi
    mount -t vfat -o ro,nosuid,nodev,noexec,noatime /dev/sda1 /media/sda1
    if [ "${mmi_mode:-}" = MMI-Tone ]; then
      track=TRACK.WAV
      if [ "${mmi_usb_track:-}" = moon ]; then track=MOON.WAV; fi
      test -s "/media/sda1/$track"
      ln -s "/media/sda1/$track" /opt/audio/share/Wavefiles/lab-stereo.wav
    else
      cmp /media/sda1/TRACK.WAV /opt/audio/share/Wavefiles/01-Moon.wav
    fi
    echo 'USB WAV verified on read-only /dev/sda1'
  fi
}
if [ ! -x /sbin/device.s ] || [ "${mmi_profile:-}" = regional ]; then probe_usb; fi
main=de.eso.mw.Launcher
if [ "${mmi_mode:-}" = MMI-Tone ]; then
  for module in soundcore snd snd-timer snd-pcm snd-seq-device snd-rawmidi gameport snd-ens1370; do
    insmod "$(find /modules -name "$module.ko")"
  done
  chown 1070:1070 /dev/snd/pcmC0D0p /dev/snd/controlC0
  export ALSA_CONFIG_PATH=/app/tone.conf
  main=WaveProbe
elif [ "${mmi_mode:-}" = MMI-Radio ]; then
  main=WaveProbe
  export mmi_lab_station=0 mmi_tone=0
elif [ "${mmi_mode:-}" = MMI-Input ]; then
  main=InputProbe
else
  for module in failover net_failover virtio_net; do
    insmod "$(find /modules -name "$module.ko")" || exit 1
  done
  ip link set eth0 up
  ip addr add 10.0.2.15/24 dev eth0
fi
ip link set lo up
ip addr add 172.16.250.248/32 dev lo
ip addr add 172.16.250.1/32 dev lo
cd /app
echo 'MMI standalone Java VM'
java -version
echo 'Local interfaces:'
ls /sys/class/net
export HOME=/tmp
export IPL_CONFIG_DIR=/app/config
# A partially populated bench can serve RUDI while hardware-dependent goals wait.
# Keep the individual goal timeouts and bound the overall launch separately.
startup_ms=1800000
if [ "${mmi_mode:-}" = MMI-Diagnostics ]; then
  # Enable console events only in the disposable guest's RAM.
  sed -i '/"client":{/a\
    "audioProc":{"enabled":true,"levels":{"channel":{"*":"info"}},"backends":{"ConsoleBackend":{"enabled":true,"levels":{"channel":{"*":"info"}}}}},
  /"hmi":{/,/"core":{/ {
    /"backends": {/a\
      "ConsoleBackend":{"enabled":true,"levels":{"channel":{"*":"info"}}},
    s/"\*":"warning"/"*":"info"/
    s/"hmi":"error"/"hmi":"info"/
  }' config/tracing.json
fi
audio_runtime=no
if [ -f /app/framework-native.json ] && [ -f /app/native.sh ]; then
  cp /app/framework-native.json config/framework.json
elif [ -f /app/framework-local.json ] && [ ! -f /app/native.sh ]; then
  cp /app/framework-local.json config/framework.json
  ln -s /opt/audio/etc/audio.json /etc/eso/audio.json
  printf 'audioman:x:1070:1070:Audio process:/var/appdata/audio:/bin/false\n' >> /etc/passwd
  printf 'audioman:x:1070:\naudio:x:29:audioman\n' >> /etc/group
  mkdir -p /var/appdata/audio
  chown 1070:1070 /var/appdata/audio
  audio_runtime=yes
fi
echo "Java HMI startup deadline: ${startup_ms}ms"
start-stop-daemon -S -c broker:broker -x /usr/bin/broker >/tmp/broker.log 2>&1 &
broker=$!
if [ "$audio_runtime" = yes ] && [ -x /usr/bin/persistenceTNG_mibhigh ] && [ -s /etc/eso/persistence.json ]; then
  printf 'persist:x:1012:1012:Persistence:/var/appdata/persistence:/bin/false\n' >> /etc/passwd
  printf 'persist:x:1012:\n' >> /etc/group
  mkdir -p /var/appdata/persistence
  chown 1012:1012 /var/appdata/persistence
  ln -s /etc/eso/persistence.json /app/config/persistence.json
  IPL_CONFIG_DIR_PERSISTENCE=/etc/eso start-stop-daemon -S -c persist:persist \
    -x /usr/bin/persistenceTNG_mibhigh >/tmp/persist.log 2>&1 &
  echo "Native persistence PID $!"
fi
if [ "${mmi_mode:-}" = MMI-Radio ]; then
  exec 7</dev/ttyAMA0
  mkfifo /tmp/backend.log
else
  exec 7</dev/null
fi
set --
while IFS= read -r property; do set -- "$@" "$property"; done < /app/versions.args
start-stop-daemon -S -c mmi:mmi -x /usr/lib/jvm/java-8-openjdk-arm64/jre/bin/java -- "$@" \
  -Xmx768m -Xss512k -Djava.awt.headless=true -Djava.library.path=/app/lib \
  -Dstartup.choreograph.parallel.goals=48 -DHMI_START_TIMEOUT="$startup_ms" \
  -Dipl.config.myProcName=hmi -Dipl.config.dir=/app/config \
  -Dipl.config.dir.hmi_startup=/app/config -Dipl.config.dir.mwservices=/app/config \
  -Dfw.json.buffer=1024 -Drx2.buffer-size=16 -cp '/app/lib/*' "$main" \
  <&7 >/tmp/backend.log 2>&1 &
launcher=$!
exec 7<&-
if [ "${mmi_mode:-}" = MMI-Radio ]; then
  while IFS= read -r line; do
    case "$line" in
      'RadioLab ready'|'RadioLab selected '[123]) echo "$line" ;;
      'WaveProbe failed '*) echo 'RadioLab failed' ;;
    esac
  done </tmp/backend.log
  poweroff -f
fi
echo "Broker PID $broker, launcher PID $launcher"
if [ "$audio_runtime" = yes ]; then
  (
    cd /var/appdata/audio
    export IPL_CONFIG_DIR_AUDIO=/etc/eso
    export LD_LIBRARY_PATH=/gpl/lib
    exec start-stop-daemon -S -c audioman:audioman -x /usr/bin/audioProc
  ) >/tmp/audio.log 2>&1 &
  echo "Native audio PID $!"
fi
if [ -f /app/native.sh ]; then
  /bin/sh /app/native.sh start
  if [ -x /opt/hwr/bin/esohwr ]; then
    echo 'hwr:x:1050:20004:Handwriting:/var/appdata/hwr:/bin/false' >> /etc/passwd
    mkdir -p /mnt/misc1/hwrdb /var/persist/swup/filecopy /mnt/crashlogs/hwr /var/app/hwr
    chown 1050:20004 /mnt/misc1/hwrdb /var/persist/swup/filecopy /mnt/crashlogs/hwr /var/app/hwr
    ln -s /mnt/misc1/hwr /var/appdata/hwr
    ln -s /mnt/misc1/hwrdb /var/appdata/hwrdb
    # esohwr interprets EOF on stdin as an exit request. Keep its input
    # open inside the guest, independently of the QEMU serial console.
    mkfifo /tmp/hwr.input
    exec 8<>/tmp/hwr.input
    LD_LIBRARY_PATH=/opt/hwr/lib:/opt/audilib ICU_DATA=/opt/audilib OEM=AU \
      start-stop-daemon -S -c hwr:navdb -x /opt/hwr/bin/esohwr <&8 >/tmp/esohwr.log 2>&1 &
    echo "esohwr $!" >> /tmp/native.pids
    exec 8>&-
  fi
  if [ -x /sbin/device.s ] && [ "${mmi_profile:-}" = usb ]; then
    for _ in 1 2 3 4 5; do
      if [ -e /tmp/device-service-connected ]; then break; fi
      sleep 1
    done
    if [ -e /tmp/device-service-connected ]; then
      echo "USB device service ready before enumeration"
    else
      echo "USB device service readiness unconfirmed"
    fi
    probe_usb
  fi
fi
if [ "${mmi_mode:-}" = MMI-Input ]; then
  while kill -0 "$launcher" 2>/dev/null && [ ! -f /tmp/input.done ]; do
    read -r uptime _ </proc/uptime
    [ "${uptime%.*}" -lt 35 ] || break
    sleep 1
  done
  grep -E '^DSITextInput it_IT (prediction: buong -> buongiorno|handwriting: 25 points -> 1)$' /tmp/backend.log || true
  if [ ! -f /tmp/input.done ]; then echo 'InputProbe incomplete'; fi
  poweroff -f
fi
if [ "${mmi_mode:-}" = MMI-Tone ]; then
  while kill -0 "$launcher" 2>/dev/null && [ ! -f /tmp/tone.done ]; do
    read -r uptime _ </proc/uptime
    [ "${uptime%.*}" -lt 42 ] || break
    sleep 1
  done
  if [ -n "${mmi_lab_station:-}" ]; then
    grep -E '^RadioLab selected [123]$' /tmp/backend.log || true
  fi
  if [ -f /tmp/tone.done ]; then
    echo 'DSIWavePlayer PLAYONCE -> IDLE'
  else
    echo 'DSIWavePlayer playback incomplete'
    grep -E '^WaveProbe error [0-9]+$' /tmp/backend.log || true
  fi
  poweroff -f
fi
connected=no
while kill -0 "$launcher" 2>/dev/null && kill -0 "$broker" 2>/dev/null; do
  if [ "${mmi_mode:-}" = MMI-Diagnostics ]; then
    read -r uptime _ </proc/uptime
    if [ "${uptime%.*}" -ge 120 ]; then
      # Only service identifiers may leave the guest, never raw log messages.
      awk '
        /ProviderState changed/ && match($0, /DSI(AudioManagement|Sound|WavePlayer|Persistence2|TextInput),0\]/) {
          name=substr($0, RSTART, RLENGTH-3)
          if (match($0, /to=[A-Z_]+/)) state[name]=substr($0, RSTART+3, RLENGTH-3)
        }
        /Goal timedout .*goal\.(entertainment|media|nav|map)\.[a-zA-Z0-9._-]+$/ {
          if (!timeouts[$NF]++) print "Timeout:", $NF
        }
        /\[SDK\] Not started (DataExchangeServiceImpl|DataExporter|EarlyPersistenceImpl|PersistenceManager|PersistenceServiceImpl|PersistenceDsiServiceImpl|AudioManagementImpl|NamespaceEntertainmentImpl|EntertainmentControlImpl|TargetsResourceRudiImpl|GroupsResourceRudiImpl|SourcesResourceRudiImpl|MediaBaseSouthAdapterImpl|MediaPlayerSouthAdapterImpl|MediaBrowserSouthAdapterImpl|MediaLanguageServiceImpl|PlayerRouter|PlayerServiceImpl|DSIStartupAdapterImpl|DomainStarterService|NavDomainStarterService|NavDomainStateConditionService|RequestStartOfNavDomainService|AppStateResourceImpl|RendererRudiResourceImpl|ViewInfoResourceImpl)\(/ {
          sub(/^.*Not started /, "")
          service=$0
          sub(/\(.*/, "", service)
          while (match($0, />>> @Track\([^)]*\) (Dsi<)?[A-Za-z0-9._]+/)) {
            dep=substr($0, RSTART, RLENGTH)
            sub(/^.*[ .<]/, "", dep)
            if (!seen[service,dep]++) print "Waiting:", service, "->", dep
            $0=substr($0, RSTART+RLENGTH)
          }
        }
        END {
          for (name in state) print name ":", state[name]
          if (!NR || !service) print "No matching dependency events captured"
        }' /tmp/backend.log
      for log in /tmp/audio.log /tmp/audioProc.log; do
        [ -s "$log" ] || continue
        awk '
          /\[alive\] DSIWavePlayer is registered/ { wave=1 }
          /StateSettingUpRscAsis/ { rsc=1 }
          /sent updateAMAvailable\(true\)/ { ready=1 }
          END {
            if (wave) print "audioProc registered DSIWavePlayer"
            if (rsc) print "audioProc reached StateSettingUpRscAsis"
            if (ready) print "audioProc sent updateAMAvailable(true)"
          }' "$log"
      done
      if [ -f /app/native.sh ]; then /bin/sh /app/native.sh report; fi
      poweroff -f
    fi
  fi
  if [ "$connected" = no ]; then
    if [ "$audio_runtime" = yes ] || { [ -f /app/framework-native.json ] && [ -f /app/native.sh ]; }; then
      if awk '$6 == "03" && $8 == "@/tmp/broker" { peers++ } END { exit (peers < 2) }' /proc/net/unix; then
        echo 'Native broker connected through local Unix sockets'
        connected=yes
      fi
    elif netstat -nt | grep -q '172.16.250.248:21100 .*ESTABLISHED'; then
      echo 'Native broker connection established'
      connected=yes
    fi
  fi
  sleep 3
done
for pid in "$launcher" "$broker"; do
  if ! kill -0 "$pid" 2>/dev/null; then
    code=0
    wait "$pid" || code=$?
    role=broker
    if [ "$pid" = "$launcher" ]; then role=launcher; fi
    read -r uptime _ </proc/uptime
    echo "Process $role pid=$pid exited status=$code uptime=${uptime}s"
  fi
done
# Export only counts. The application log stays inside the VM.
awk '/HMIDumpError/ { dumps++ } /TimeoutException/ { timeouts++ }
     END { printf "Java log lines with HMIDumpError=%d TimeoutException=%d\n", dumps, timeouts }' /tmp/backend.log
poweroff -f
