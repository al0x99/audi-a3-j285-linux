#!/bin/bash
# This script only runs in the isolated container started by audi-lab.
set -euo pipefail
umask 077
exec 2>/evidence/startup.log
[[ -e /.dockerenv && $EUID = 1000 && ! -e /dev/snd && ! -e /dev/bus/usb && $(ls /sys/class/net) = lo ]]
export DISPLAY=:77 HOME=/tmp/user XDG_RUNTIME_DIR=/tmp/runtime XDG_CONFIG_HOME=/tmp/user/.config
export XDG_MUSIC_DIR=/tmp/audio/Music XDG_VIDEOS_DIR=/tmp/audio/no-videos
export PULSE_RUNTIME_PATH=/tmp/audio/pulse PULSE_SINK=audi PULSE_SERVER=unix:/tmp/audio/pulse/native
export PYTHONDONTWRITEBYTECODE=1 OPENBLAS_NUM_THREADS=1
mkdir -m 700 -p "$HOME/.config/pulse" "$XDG_RUNTIME_DIR" "$PULSE_RUNTIME_PATH"
# Only the loopback VISS server uses this identity. All TLS material stays in /tmp.
tls="$XDG_CONFIG_HOME/LIVI/api/tls"
mkdir -m 700 -p "$tls"
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -noenc \
    -keyout "$tls/key.pem" -out "$tls/cert.pem" -days 1 -subj '/CN=localhost' \
    -addext 'subjectAltName=IP:127.0.0.1' </dev/null >/dev/null 2>&1
python3 -B -m lab.livi.sound
if [[ ${A3_WAYLAND_VIDEO:-0} == 1 ]]; then
    [[ -z ${WAYLAND_DISPLAY:-} && -z ${WAYLAND_SOCKET:-} && ! -e /dev/dri && ! -e /dev/input && ! -e /dev/video0 ]]
    export XDG_VIDEOS_DIR=/tmp/audio/Videos OMP_NUM_THREADS=1 LIBGL_ALWAYS_SOFTWARE=1
    mkdir -m 700 "$XDG_VIDEOS_DIR" /tmp/placeholder
    # Keep the standalone fixture's placeholder out of the two real lab tracks.
    XDG_MUSIC_DIR=/tmp/placeholder python3 -B /opt/bench/lab/livi/video/movie.py
fi
env -u PULSE_SERVER pulseaudio -n --daemonize=yes --exit-idle-time=-1 \
    --log-target=file:/tmp/audio/pulse.log --load=module-native-protocol-unix \
    --load="module-null-sink sink_name=audi format=s16le rate=48000 channels=2"
[[ $(pactl get-default-sink) = audi ]]
export DBUS_SESSION_BUS_ADDRESS
DBUS_SESSION_BUS_ADDRESS=$(dbus-daemon --session --fork --print-address)
export LIVI_ROOT=/opt/native LD_LIBRARY_PATH=/opt/native/out/lib LIVI_NO_COMPOSITOR=1
export SLINT_BACKEND=winit-femtovg LIVI_UI_PAGE=media LP_NUM_THREADS=4
if [[ ${A3_WAYLAND_VIDEO:-0} == 1 ]]; then
    unset LIVI_NO_COMPOSITOR
    export LIVI_GST_SWDEC=1 SLINT_SCALE_FACTOR=1 TOKIO_WORKER_THREADS=2
    export PYTHONPATH=/opt/bench/lab/livi/video:/opt/bench/lab/livi
fi
exec python3 -B -m lab.livi.engine
