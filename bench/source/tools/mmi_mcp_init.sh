#!/bin/sh
# Runs inside the media guest after the broker starts. The chroot shares
# only guest device nodes, shared memory and the local abstract COMM bus.
set -eu
for module in drm rc-core cec fb_sys_fops syscopyarea sysfillrect sysimgblt drm_kms_helper virtio_dma_buf virtio-gpu; do
  insmod "/mcp/k/$module.ko"
done
for dir in dev sys proc; do mount -o bind "/$dir" "/mcp/$dir"; done
mount -o bind /dev/shm /mcp/dev/shm
chgrp 44 /dev/dri/card0 /dev/dri/renderD128
chmod 660 /dev/dri/card0 /dev/dri/renderD128
export HOME=/tmp LANG=C IPL_CONFIG_DIR=/etc/eso IPL_CONFIG_DIR_RUDI=/etc/eso
export IPL_CONFIG_DIR_PERSISTENCE=/etc/eso
export OEM=AU PROJECT=MIB3H REGION=ER HMI_TYPE=G4x CHIP_VENDOR=SAMSUNG BUILD_MODE=production
export EGL_PLATFORM=gbm GBM_BACKENDS_PATH=/mesa GALLIUM_DRIVER=llvmpipe LP_NUM_THREADS=2
export LIBGL_ALWAYS_SOFTWARE=true MESA_LOADER_DRIVER_OVERRIDE=kms_swrast
export LIBGL_DRIVERS_PATH=/mesa __EGL_VENDOR_LIBRARY_FILENAMES=/mesa/mesa.json
export MESA_SHADER_CACHE_DISABLE=true LD_LIBRARY_PATH=/mesa:/lib
chroot /mcp /bin/busybox start-stop-daemon -S -c popupmgr -x /usr/bin/mcp_popupmanager &
chroot /mcp /bin/busybox start-stop-daemon -S -c inputmgr -x /usr/bin/mcp_inputmanager &
exec chroot /mcp /bin/busybox env LD_PRELOAD=/lib/card.so:/mesa/libEGL.so.1:/mesa/libGLESv2.so.2 \
  /bin/busybox start-stop-daemon -S -c displaymgr -x /usr/bin/mcp_displaymanager

