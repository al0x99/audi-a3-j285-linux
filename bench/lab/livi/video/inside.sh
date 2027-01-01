#!/bin/bash
# No privileged services or host IPC. The default LIVI API credentials live only in tmpfs.
set -euo pipefail
umask 077
[[ -e /.dockerenv && $EUID = 1000 && $(ls /sys/class/net) = lo ]]
[[ -z ${DISPLAY:-} && -z ${WAYLAND_DISPLAY:-} && -z ${WAYLAND_SOCKET:-} ]]
[[ ! -e /dev/snd && ! -e /dev/dri && ! -e /dev/bus/usb && ! -e /dev/input && ! -e /dev/video0 ]]
export TZ=Europe/Rome LC_ALL=C.UTF-8 HOME=/tmp/user XDG_CONFIG_HOME=/tmp/user/.config
export XDG_RUNTIME_DIR=/tmp/runtime XDG_MUSIC_DIR=/tmp/audio/Music XDG_VIDEOS_DIR=/tmp/audio/Videos
export PULSE_RUNTIME_PATH=/tmp/pulse PULSE_SINK=a06 PULSE_SERVER=unix:/tmp/pulse/native
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 LP_NUM_THREADS=4 LIBGL_ALWAYS_SOFTWARE=1
export PYTHONPATH=/opt/lab TOKIO_WORKER_THREADS=2 PYTHONDONTWRITEBYTECODE=1
mkdir -p "$XDG_RUNTIME_DIR" "$XDG_CONFIG_HOME/LIVI" "$XDG_CONFIG_HOME/pulse" "$PULSE_RUNTIME_PATH" \
    "$XDG_MUSIC_DIR" "$XDG_VIDEOS_DIR"
python3 -B /opt/test/movie.py
env -u PULSE_SERVER pulseaudio -n --daemonize=yes --exit-idle-time=-1 \
    --log-target=file:/tmp/pulse.log --load=module-native-protocol-unix \
    --load='module-null-sink sink_name=a06 format=s16le rate=48000 channels=2'
[[ $(pactl get-default-sink) = a06 ]]
export DBUS_SESSION_BUS_ADDRESS
DBUS_SESSION_BUS_ADDRESS=$(dbus-daemon --session --fork --print-address)
export LIVI_ROOT=/opt/native LD_LIBRARY_PATH=/opt/native/out/lib
export SLINT_BACKEND=winit-femtovg SLINT_SCALE_FACTOR=1 LIVI_UI_PAGE=media LIVI_GST_SWDEC=1
xvfb-run -n 77 -s '-screen 0 3456x984x24 -dpi 96 -nolisten tcp -noreset' \
    python3 -B /opt/test/session.py
unset LD_LIBRARY_PATH
trap 'if [[ -d /tmp/frames ]]; then cp -a /tmp/frames /evidence/recovery; fi' ERR
python3 -B /opt/test/export.py
trap - ERR
python3 -B /opt/test/verify.py | tee /evidence/result.json
cd /evidence
sha256sum -- *.json *.jsonl *.mp4 *.wav *.png *.log image.txt *.sha256 >SHA256SUMS
