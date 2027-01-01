"""Interactive virtual DSI receiver. Only the Mac plays network streams."""
import os
from pathlib import Path
import select
import subprocess
import tempfile
import time

from mmi_tone import BACKEND, LOCAL, prepare


def confirm(vm, expected, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not select.select([vm.stdout], [], [], max(0, deadline - time.monotonic()))[0]:
            break
        line = vm.stdout.readline()
        if not line or line.strip() == b"RadioLab failed":
            break
        if line.strip() == expected:
            return
    raise SystemExit("Missing DSI confirmation: " + expected.decode())


def stop(process):
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def main():
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="radio.", dir=BACKEND) as folder:
        work = Path(folder)
        prepare(work)
        command = [
            "qemu-system-aarch64", "-name", "RadioLab", "-machine", "virt,accel=hvf", "-cpu", "host",
            "-smp", "2", "-m", "2560", "-nodefaults", "-serial", "stdio", "-monitor", "none",
            "-display", "none", "-nic", "none", "-no-reboot", "-kernel", LOCAL / "linux-jammy",
            "-initrd", "tone.cpio", "-append",
            f"console=ttyAMA0 rdinit=/init quiet panic=1 mmi_epoch={int(time.time())} mmi_mode=MMI-Radio",
        ]
        player = None
        with subprocess.Popen(command, cwd=work, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0) as vm:
            try:
                confirm(vm, b"RadioLab ready", 35)
                while True:
                    choice = input("Rai Radio 1, 2, 3 · q per uscire > ").strip()
                    if choice == "q":
                        break
                    if choice not in ("1", "2", "3"):
                        continue
                    vm.stdin.write(choice.encode() + b"\n")
                    confirm(vm, b"RadioLab selected " + choice.encode(), 12)
                    stop(player)
                    player = subprocess.Popen([
                        "ffplay", "-nodisp", "-loglevel", "error", "-volume", "20",
                        f"https://icestreaming.rai.it/{choice}.mp3",
                    ], stdin=subprocess.DEVNULL)
                    print(f"DSI virtuale · Rai Radio {choice} selezionata")
            except (EOFError, KeyboardInterrupt):
                pass
            finally:
                stop(player)
                stop(vm)


if __name__ == "__main__":
    main()
