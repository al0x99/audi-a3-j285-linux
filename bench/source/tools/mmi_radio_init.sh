#!/bin/sh
# Runs only in the disposable radio guest. The RSC UART ends in a QEMU ring buffer.
set -eu
mkdir -p /var/persist/fec /ivi/mnt/ss /tmp/rstp
echo 'rstprsc:x:1090:1090:RSTP:/tmp:/bin/false' >>/etc/passwd
echo 'rstprsc:x:1090:fec' >>/etc/group
uart=/dev/ttyAMA1
set --
if [ "${mmi_mode:-}" = MMI-Paired ]; then
  # RSC and FPK have different channel lists, both named /etc/rstp.json.
  # Keep the RSC config and pid file separate inside the disposable guest.
  uart=/dev/ttyS0
  grep -q '^0: uart:16550A' /proc/tty/driver/serial || exit 1
  mkdir -p /rsc/etc /rsc/tmp/rstp
  chmod 1777 /rsc/tmp
  mount -o bind /tmp/rstp /rsc/tmp/rstp
  for dir in bin usr dev proc app opt lib; do
    mkdir "/rsc/$dir"
    mount -o bind "/$dir" "/rsc/$dir"
  done
  cp /etc/passwd /etc/group /rsc/etc/
  cp /app/rstp.json /rsc/etc/rstp.json
  set -- chroot /rsc
else
  cp /app/rstp.json /etc/rstp.json
fi
chown 1090:1090 /tmp/rstp "$uart"
LD_LIBRARY_PATH=/opt/audilib "$@" /bin/start-stop-daemon -S -c 1090:1090 -x /app/rstp -- -b 115200 -d "$uart" -f -k >/tmp/rstp.log 2>&1 &
for _ in $(seq 1 50); do
  if [ -S /tmp/rstp/isotp ]; then
    echo 'ISO-TP socket ready'
    break
  fi
  sleep 0.1
done
chmod 0750 /var/persist/fec
chown 1096:1096 /var/persist/fec
echo 'fec:x:1096:1096:Manager:/var/persist/fec:/bin/false' >>/etc/passwd
echo 'fec:x:1096:' >>/etc/group
sed -i '/"on_startup_normal" : [[]/{a\
  {"cmd":"init","app":"fecmanager","apprunmode":0,"ps_access":"PS_ACC_READ_WRITE","timeout":20000,"blocking":false},\
  {"cmd":"run","app":"fecmanager","timeout":20000,"blocking":false},
}' /etc/eso/dsistartup.json
