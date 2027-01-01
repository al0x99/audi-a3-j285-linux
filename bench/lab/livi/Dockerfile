FROM ubuntu:24.04@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09
ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get -o Acquire::Retries=2 update && \
    apt-get install -y --no-install-recommends \
    xvfb xauth xdotool x11-utils x11-xserver-utils libx11-xcb1 libxcb-xkb1 libxkbcommon-x11-0 libxi6 libxrandr2 libxcursor1 libxcb-shape0 libxcb-xfixes0 \
    libgl1 libegl1 libgles2 libgl1-mesa-dri libegl-mesa0 mesa-utils fonts-dejavu-core fonts-liberation fontconfig libssl3t64 \
    weston wayland-utils libxkbcommon0 dbus-x11 libudev1 libinput10 libseat1 libgbm1 \
    alsa-utils pulseaudio pulseaudio-utils libasound2-plugins \
    libgstreamer1.0-0 libgstreamer-plugins-base1.0-0 gstreamer1.0-tools gstreamer1.0-plugins-base gstreamer1.0-plugins-good gstreamer1.0-libav \
    ffmpeg python3 python3-pil python3-numpy ca-certificates && \
    dpkg-query -W >/opt/ubuntu-packages.tsv && rm -rf /var/lib/apt/lists/*
ENV HOME=/tmp/user XDG_RUNTIME_DIR=/tmp/runtime LIBGL_ALWAYS_SOFTWARE=1 LP_NUM_THREADS=6 TZ=Europe/Rome
USER 1000:1000
WORKDIR /tmp
