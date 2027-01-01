"""Verify P3853 WavePlayer via its Java client and captured virtual PCM output."""
import io
import json
import math
import os
import re
import shutil
import struct
import sys
import subprocess
import tempfile
import time
import wave
import zipfile
from pathlib import Path

LOCAL = Path(__file__).resolve().parents[1] / ".local-mmi"
BACKEND = LOCAL / "backend"
BASE = BACKEND / "service.cpio"
BEEP = "opt/audio/share/Wavefiles/Spec_Memory-Quittierung_880Hz0_1s_100_.wav"
SOUNDS = {11: "camera", 12: "sms", 14: "beep", 16: "warning", 21: "navpoi",
          22: "welcome", 24: "leaving", **{i: f"ringtone-{i + 1:02d}" for i in range(10)}}
RATE = 44100
PCM = b"{ type plug; slave { rate 44100; format S16_LE; pcm { type hw; card 0; device 0 } } }\n"


def stereo_signal():
    buf = io.BytesIO()
    with wave.open(buf, "wb") as target:
        target.setparams((2, 2, 48000, 0, "NONE", ""))
        for i in range(28800):
            phase = 2 * math.pi * i / 48000
            target.writeframesraw(struct.pack("<hh", int(3000 * math.sin(440 * phase)),
                                              int(3000 * math.sin(660 * phase))))
        # Leave 100 ms for the virtual sound card to drain after the tone.
        target.writeframesraw(bytes(4800 * 4))
    return buf.getvalue()


def overlay(work, *members):
    # The calling script uses umask 077. The unprivileged guest must read these files.
    for member in members:
        (work / member).chmod(0o644)
    with (work / "tone.cpio").open("ab") as out:
        subprocess.run(["cpio", "-o", "--format", "newc", "-R", "0:0"], cwd=work, check=True,
                       input=("\n".join(members) + "\n").encode(), stdout=out, stderr=subprocess.PIPE)


def prepare(work):
    shutil.copyfile(BASE, work / "tone.cpio")
    subprocess.run(["bsdtar", "-xf", "tone.cpio", "./app/lib/product-all.jar",
                    "./app/lib/fw_combined.jar", "./opt/audio/etc/audio.json"], cwd=work, check=True)
    result = subprocess.run(["bsdtar", "-xf", "tone.cpio", "./" + BEEP], cwd=work, stderr=subprocess.PIPE)
    if result.returncode:
        raise SystemExit("Missing P3853 tones. Rebuild .local-mmi/ivi.cpio with tools/mmi_ramdisk.py.")
    subprocess.run(["javac", "--release", "8", "-proc:none", "-cp", "app/lib/*", "-d", ".",
                    Path(__file__).with_name("WaveProbe.java").resolve(),
                    Path(__file__).with_name("RadioLab.java").resolve()], cwd=work, check=True)
    with zipfile.ZipFile(work / "app/lib/probe.jar", "w") as archive:
        archive.write(work / "WaveProbe.class", "WaveProbe.class")
        archive.write(work / "RadioLab.class", "RadioLab.class")
    (work / "app/tone.conf").write_bytes(b"pcm.WAV_ST " + PCM + b"pcm.WAV_RT " + PCM)
    overlay(work, "app/lib/probe.jar", "app/tone.conf")


def add_stereo(work, *, source="signal", recording=None):
    # ES1370 accepts PCM only. The ringer normally also writes vehicle-specific
    # format metadata via a mixer control. Change only the disposable guest.
    config = json.loads(re.sub(r'\s+#.*', '', (work / "opt/audio/etc/audio.json").read_text()))
    player = config["waveplayer"]
    pcm = player["ringer"]["sink"]["alsa"]
    if pcm["device"] != "WAV_RT" or pcm["generateSAD"] is not True:
        raise ValueError("Unexpected P3853 ringer configuration")
    pcm["generateSAD"] = False
    if source != "stock":
        player["oemdata"]["au"]["files"]["0"] = "lab-stereo.wav"
    (work / "opt/audio/etc/audio.json").write_text(json.dumps(config, indent=2))
    if source != "signal":
        # In USB mode the guest creates a link after mounting the stick.
        overlay(work, "opt/audio/etc/audio.json")
        return
    path = work / "opt/audio/share/Wavefiles/lab-stereo.wav"
    if recording is None:
        path.write_bytes(stereo_signal())
    else:
        with wave.open(str(path), "wb") as target:
            target.setparams((2, 2, 48000, 0, "NONE", ""))
            target.writeframes(recording + bytes(4800 * 4))
    overlay(work, "opt/audio/etc/audio.json", "opt/audio/share/Wavefiles/lab-stereo.wav")


def measure(samples, rate):
    active = [i for i, sample in enumerate(samples) if abs(sample) > 100]
    if len(active) < rate // 20:
        raise ValueError("Missing or short PCM signal")
    crossings = [i for i in range(active[0] + 1, active[-1] + 1) if samples[i - 1] < 0 <= samples[i]]
    if len(crossings) < 2:
        raise ValueError("No measurable PCM frequency")
    return (len(crossings) - 1) * rate / (crossings[-1] - crossings[0]), (active[-1] - active[0] + 1) / rate


def envelope(samples, rate):
    # Align on the first audible frame. The guest resamples 48 kHz to 44.1 kHz.
    start = next((i for i, sample in enumerate(samples) if abs(sample) > 100), None)
    if start is None:
        raise ValueError("Silent recording")
    step = rate // 50
    # Zero-pad the last partial window so a 100 ms alert keeps its last peak.
    return [math.sqrt(sum(v * v for v in samples[i:i + step]) / step)
            for i in range(start, len(samples), step)]


def capture(work, tone, name, frequencies, seconds, usb=None, reference=None, station=None):
    raw = work / (name + ".raw.wav")
    boot = f"console=ttyAMA0 rdinit=/init quiet panic=1 mmi_epoch={int(time.time())} mmi_mode=MMI-Tone mmi_tone={tone}"
    if station is not None:
        boot += f" mmi_lab_station={station}"
    devices = []
    if usb is not None:
        if not usb.is_file() or usb.is_symlink() or usb.parent != BACKEND or usb.suffix != ".img":
            raise ValueError("Expected a disposable USB image in the backend directory")
        boot += " mmi_profile=usb"
        if reference is not None:
            boot += " mmi_usb_track=moon"
        devices = ["-device", "qemu-xhci,id=xhci", "-drive", f"if=none,id=stick,format=raw,readonly=on,file={usb}"]
        if os.environ.get("MMI_USB_HUB") == "1":
            devices += ["-device", "usb-hub,bus=xhci.0,port=1",
                        "-device", "usb-storage,bus=xhci.0,port=1.1,drive=stick"]
        else:
            devices += ["-device", "usb-storage,bus=xhci.0,drive=stick"]
    vm = subprocess.run([
        "qemu-system-aarch64", "-name", "MMI-Tone", "-machine", "virt,accel=hvf", "-cpu", "host",
        "-smp", "2", "-m", "2560", "-nodefaults", "-serial", "stdio", "-monitor", "none",
        "-display", "none", "-nic", "none", "-no-reboot", "-kernel", LOCAL / "linux-jammy",
        "-initrd", "tone.cpio", "-append", boot, *devices, "-device", "ES1370,audiodev=pcm",
        "-audiodev", f"wav,id=pcm,path={raw.name},out.frequency={RATE},out.channels=2,out.format=s16",
    ], cwd=work, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=50)
    if station is not None:
        expected = f"RadioLab selected {station}"
        if expected.encode() not in vm.stdout.splitlines():
            raise RuntimeError(f"DSI station selection not confirmed for Rai {station}")
        print(f"Virtual DSIUnifiedTuner | 3 stations | Rai Radio {station} selected", flush=True)
    if usb is not None and b"USB WAV verified on read-only /dev/sda1" not in vm.stdout.splitlines():
        raise RuntimeError("The guest did not confirm the USB mount")
    if vm.returncode or b"DSIWavePlayer PLAYONCE -> IDLE" not in vm.stdout.splitlines():
        errors = [line.decode() for line in vm.stdout.splitlines() if re.fullmatch(rb"WaveProbe error \d+", line)]
        raise RuntimeError(f"{name}: no confirmed DSI playback (QEMU {vm.returncode}, {errors})")
    verify_recording(work, raw, tone, name, frequencies, seconds, reference)


def verify_recording(work, raw, tone, name, frequencies, seconds, reference=None):
    # QEMU can leave both RIFF length fields at zero after guest poweroff.
    data = raw.read_bytes()
    fmt = struct.pack("<4sIHHIIHH4s", b"fmt ", 16, 1, 2, RATE, RATE * 4, 4, 16, b"data")
    if data[:4] != b"RIFF" or data[8:40] != b"WAVE" + fmt or len(data) % 4:
        raise ValueError("Invalid QEMU WAV capture")
    frames = data[44:]
    results = []
    for channel in range(2):
        samples = [pair[channel] for pair in struct.iter_unpack("<hh", frames)]
        hz, duration = measure(samples, RATE)
        if reference is not None:
            source = [pair[channel] for pair in struct.iter_unpack("<hh", reference)]
            expected = envelope(source, 48000)
            actual = envelope(samples, RATE)
            similarity = sum(a * b for a, b in zip(expected, actual)) / math.sqrt(
                sum(a * a for a in expected) * sum(b * b for b in actual))
            if similarity < 0.95 or abs(duration - measure(source, 48000)[1]) > 0.15:
                raise ValueError(f"{name} channel {channel}: mismatch {similarity:.3f}, {duration:.3f} s")
            results.append(f"envelope match {similarity:.3f} ({duration:.3f} s)")
            continue
        expected = frequencies[channel]
        tolerance = seconds * 0.1
        if tone == 0:
            tolerance = 0.001
            if any(abs(x) > 100 for x in samples[-RATE // 50:]):
                raise ValueError(f"{name} channel {channel}: missing 20 ms of trailing silence")
        if abs(hz - expected) > 2 or abs(duration - seconds) > tolerance:
            raise ValueError(f"{name} channel {channel}: unexpected {hz:.2f} Hz, {duration:.3f} s")
        results.append(f"{hz:.2f} Hz ({duration:.3f} s)")
    with wave.open(str(work / name), "wb") as target:
        target.setparams((2, 2, RATE, 0, "NONE", ""))
        if tone == 14:
            # The stock beep reaches full scale. Attenuate only the listening copy.
            frames = b"".join(struct.pack("<h", round(value / 10)) for value, in struct.iter_unpack("<h", frames))
        target.writeframes(frames)
    print(f"DSIWavePlayer {tone} PLAYONCE -> IDLE | {name} | " + " / ".join(results), flush=True)


def stock_sounds(work, ids):
    catalog = json.loads(re.sub(r'\s+#.*', '', (work / "opt/audio/etc/audio.json").read_text()))
    files = catalog["waveplayer"]["oemdata"]["au"]["files"]
    if set(files) != set(map(str, SOUNDS)) or any(i not in files for i in ids):
        raise SystemExit("Expected P3853 tone IDs: " + ", ".join(map(str, sorted(SOUNDS))))
    subprocess.run(["bsdtar", "-xf", "tone.cpio", "./opt/audio/share/Wavefiles"], cwd=work, check=True)
    add_stereo(work, source="stock")
    for tone in dict.fromkeys(map(int, ids)) if ids else SOUNDS:
        filename = files[str(tone)]
        if Path(filename).name != filename or not filename.endswith(".wav"):
            raise ValueError("Invalid WavePlayer file")
        with wave.open(str(work / Path(BEEP).parent / filename)) as source:
            if source.getparams()[:3] not in ((1, 2, 48000), (2, 2, 48000)):
                raise ValueError(f"Unexpected format for tone {tone}")
            reference = source.readframes(source.getnframes())
            if source.getnchannels() == 1:
                reference = b"".join(struct.pack("<hh", x, x) for x, in struct.iter_unpack("<h", reference))
        name = f"sound-{tone:02d}-{SOUNDS[tone]}.wav"
        capture(work, tone, name, None, None, reference=reference)
        if tone != 14:
            # Match the beep's -20 dB listening level after validating the raw signal.
            with wave.open(str(work / name)) as recording:
                frames = recording.readframes(recording.getnframes())
            with wave.open(str(work / name), "wb") as target:
                target.setparams((2, 2, RATE, 0, "NONE", ""))
                target.writeframes(b"".join(struct.pack("<h", round(x / 10)) for x, in struct.iter_unpack("<h", frames)))
        (work / name).replace(BACKEND / name)


def main():
    if sys.argv[1:] == ["--signal"]:
        sys.stdout.buffer.write(stereo_signal())
        return
    with tempfile.TemporaryDirectory(prefix="tone.", dir=BACKEND) as folder:
        work = Path(folder)
        prepare(work)
        if len(sys.argv) == 3 and sys.argv[1] == "--webradio":
            url = sys.argv[2]
            if not re.fullmatch(r"https://icestreaming[.]rai[.]it/[123][.]mp3", url):
                raise SystemExit("Invalid Rai station")
            try:
                recording = subprocess.check_output([
                    "ffmpeg", "-nostdin", "-v", "error", "-rw_timeout", "8000000", "-i", url,
                    "-map", "0:a:0", "-t", "4", "-ar", "48000", "-ac", "2", "-f", "s16le", "pipe:1",
                ], timeout=20)
            except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
                raise SystemExit("Rai stream unavailable") from exc
            if len(recording) != 4 * 48000 * 4:
                raise SystemExit("Incomplete Rai stream sample")
            add_stereo(work, recording=recording)
            capture(work, 0, "rai-" + Path(url).stem + ".wav", None, None, reference=recording, station=Path(url).stem)
            return
        if sys.argv[1:2] == ["--sounds"]:
            stock_sounds(work, sys.argv[2:])
            return
        if len(sys.argv) == 3 and sys.argv[1] == "--usb":
            add_stereo(work, source="usb")
            capture(work, 0, "usb-stereo.wav", (440, 660), 0.6, usb=Path(sys.argv[2]))
            original = subprocess.check_output(["bsdtar", "-xOf", BASE, "./opt/audio/share/Wavefiles/01-Moon.wav"])
            with wave.open(io.BytesIO(original)) as source:
                if source.getparams()[:3] != (2, 2, 48000):
                    raise ValueError("Unexpected Audi ringtone format")
                capture(work, 0, "usb-moon.wav", None, None, usb=Path(sys.argv[2]),
                        reference=source.readframes(source.getnframes()))
            for name in ("usb-stereo.wav", "usb-moon.wav"):
                (work / name).replace(BACKEND / name)
            return
        with wave.open(str(work / BEEP)) as source:
            if source.getparams()[:3] != (1, 2, 48000):
                raise ValueError("Unexpected P3853 beep format")
            samples = [x for x, in struct.iter_unpack("<h", source.readframes(source.getnframes()))]
            hz, seconds = measure(samples, source.getframerate())
        capture(work, 14, "tone-system.wav", (hz, hz), seconds)
        add_stereo(work)
        capture(work, 0, "tone-stereo.wav", (440, 660), 0.6)
        for name in ("tone-system.wav", "tone-stereo.wav"):
            (work / name).replace(BACKEND / name)


if __name__ == "__main__":
    main()
