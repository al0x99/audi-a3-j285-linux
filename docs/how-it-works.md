# How it works

The bench runs two pieces of original car software side by side and simulates everything around them.

| Part | Unit | How it runs |
|---|---|---|
| Instrument cluster | J285, 8Y0 920 790, software SW0088 | x86 firmware in QEMU with an emulated Intel Gen9 GPU |
| Centre screen | MMI, MHI3_ER_AU_P3853 | ARM64 services in QEMU. The browser runs the P3853 or P4398 interface. |
| Car | Simulated | Python model that sends speed, engine speed, gears, temperatures and lamps |
| Phone | Simulated | Generated map, music, call and video images |

The A3 that started this project reports **4398** for its centre unit. Those four digits leave the full software identifier open. For the [paired radio tests](results.md#what-kept-running-after-the-last-radio-frame), I kept the cluster and P3853 services fixed and changed only the browser interface. I also tested [settings and selected services from the European P4398 package](firmware.md#navigation-settings) separately.

Each result carries a label. **Original** means the firmware produced it. **Simulated** means the bench produced it. The clip in the README is a mix: original dials around simulated phone content.

## From a signal to a needle

1. The vehicle model publishes a new speed.
2. The bench delivers it over an emulated SPI link and waits for the acknowledgement.
3. The cluster software updates its state and animates the needle.
4. Its OpenGL calls reach the emulated GPU as Gen9 commands. The bench interprets the shader programs and rasterises them on the CPU.
5. At the next vertical blank the display switches to the new surface.

An acknowledgement only proves delivery. In one test the median acknowledgement took 455 ms, the first visible movement 992 ms and the final reading 7,523 ms.

## From the centre screen to the cluster

On the A3 bench, the browser captures the centre unit's cluster view. An emulated UB940-type FPD-Link receiver feeds **1920 × 722 RGB888** to the cluster over CSI-2. The last two lines carry control data. The visible image is **1920 × 720**. These are measurements in emulation. I have not identified the chip in a physical car.

Menu changes use a separate serial link. Both sides must agree on who owns the middle of the display. I time the [reply to an Audio request and the first matching radio image](results.md#how-long-after-the-audio-reply-did-the-radio-appear) separately.

## Can the cluster show a CarPlay map?

I have yet to see a map from a real iPhone on this bench. The [navigation clip](media/hero.webp) uses a simulated source. An arrow and a distance show that turn instructions reached the cluster. A map that stays visible during CarPlay could still be Audi's own map. [Apple documents a separate instrument cluster scene](https://developer.apple.com/documentation/carplay/navigation-apps) for navigation apps.

On the [TT RS](https://www.audi.com/en/audi-tt-rs-coupe-and-tt-rs-roadster-until-2023-the-sporty-vanguard-of-the-model-series-6673/infotainment-and-audi-connect-6686), Audi describes sending selected phone apps, including navigation, to the cluster over USB. That answers where the phone app appears. On the A3 I am looking for a map in the cluster while CarPlay also runs on the centre screen. [Compare the TT, TT RS and R8 layouts](firmware.md#tt-tt-rs-and-r8-phone-displays).

Two cars with MIB3 can send the factory map from the head unit (J794) to the cluster (J285) in different ways.

| Car | What Audi documents | Source |
|---|---|---|
| A3 8Y | LVDS carries navigation images to J285. | [Audi eSSP 970893, p. 36](https://static.nhtsa.gov/odi/tsbs/2021/MC-10189329-0001.pdf#page=36) |
| Q4 e-tron F4 | Ethernet carries navigation images to J285. | [Audi SSP 685, p. 172, French edition](https://www.vag-technique.fr/ext_files/ssp/audi/SSP%20685%20Audi%20Q4%20E-Tron%20%28type%20F4%29.pdf#page=172) |

Neither link establishes whether the head unit can receive a second map from the phone. For example, a [Q4 owner running P3812](https://github.com/aslaniar/mib3-carplay-cluster/issues/7#issuecomment-8196491707) could still zoom Audi's map while Apple Maps was navigating. The [P3853 bench results](results.md#audis-own-smartphone-software) leave the second CarPlay display unconfirmed.

The [model index](https://al0x99.github.io/audi-a3-j285-linux/models/) distinguishes full software identifiers (such as `MHI3_ER_AU_P3853`), four-digit versions and [combined software versions](firmware.md#versions-with-dots-and-an-optional-suffix). A model name alone can also be ambiguous. [Audi's 2021 A6/A7 table](https://static.nhtsa.gov/odi/tsbs/2021/MC-10189329-0001.pdf#page=43) lists MIB3 Basic, High and Premium depending on equipment and market.

To compare your car, look up [turn symbols on 4397](firmware.md#do-turn-arrows-require-mmi-4420) or [reports of a phone map](https://al0x99.github.io/audi-a3-j285-linux/navigation/#map=phone). Check the next turn on the windscreen and the source of the map between the dials separately.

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
