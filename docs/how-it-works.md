# How it works

The bench runs two pieces of original car software side by side and simulates everything around them.

| Part | Unit | How it runs |
|---|---|---|
| Instrument cluster | J285, 8Y0 920 790, software SW0088 | x86 firmware in QEMU with an emulated Intel Gen9 GPU |
| Centre screen | MMI, MHI3_ER_AU_P3853 | ARM64 firmware in QEMU, with its Angular interface in a browser |
| Car | Simulated | Python model that sends speed, engine speed, gears, temperatures and lamps |
| Phone | Simulated | Generated map, music, call and video images |

The car this work is based on reports software 4398 for its centre unit. That version has not been tested here, so results from P3853 may not carry over.

Each result carries a label. **Original** means the firmware produced it. **Simulated** means the bench produced it. The clip in the README is a mix: original dials around simulated phone content.

## From a signal to a needle

1. The vehicle model publishes a new speed.
2. The bench delivers it over an emulated SPI link and waits for the acknowledgement.
3. The cluster software updates its state and animates the needle.
4. Its OpenGL calls reach the emulated GPU as Gen9 commands. The bench interprets the shader programs and rasterises them on the CPU.
5. At the next vertical blank the display switches to the new surface.

An acknowledgement only proves delivery. In one test the median acknowledgement took 455 ms, the first visible movement 992 ms and the final reading 7,523 ms.

## From the centre screen to the cluster

In the car, the centre unit sends its picture to the cluster over an LVDS cable. On the bench, the page is captured in the browser and enters through an emulated CSI-2 camera port. Two extra lines below the 720 visible ones carry control data. The cluster checks them before it shows the picture.

Menu changes use a separate serial link. Both sides must agree on who owns the middle of the display. A successful request on the centre unit does not mean the cluster has switched.

## How a frame is verified

A screenshot can come from the wrong place, so every displayed frame is traced back to GPU memory:

- The display plane covers 1,350 memory pages. All of them must be read.
- The checksum of the drawn surface must match the checksum of the scanned surface.
- Frame numbers and time must move forward, without gaps above the limit.
- Needle angles are measured from the pixels and compared with the value that was sent.

The tools are also tested with damaged data. A check that accepts a missing frame or a changed pixel is not used as evidence.

## Two ways to run the CPU

| Mode | Use | Limit |
|---|---|---|
| Pure emulation (TCG) | Reference runs and most verified results | About 4 images presented per second |
| Hardware virtualisation (KVM) | Speed experiments, 42 to 48 images presented per second on the fastest PC | Most images are repeats, and pauses above 100 ms remain |

Results from the two modes are never compared directly.
