# How it works

On the bench I run an Audi instrument cluster (J285) alongside the infotainment unit (MMI, J794). The cluster draws the dials. The MMI or a simulated phone can supply a picture for the area between them. The bench reads the final display to see which pixels actually appeared.

| Part | Unit | How it runs |
|---|---|---|
| Instrument cluster | J285 from an A3 8Y, 8Y0 920 790, software SW0088 | x86 firmware in QEMU with an emulated Intel Gen9 GPU |
| Centre screen | MMI, MHI3_ER_AU_P3853 | ARM64 services in QEMU. The browser runs the P3853 or P4398 interface. |
| Car | Simulated | Python model that sends speed, engine speed, gears, temperatures and lamps |
| Phone | Simulated | Generated map, music, call and video images |

The A3 that started this project reports **4398** for its centre unit. Those four digits leave the full software identifier open. For the [paired radio tests](results.md#what-kept-running-after-the-last-radio-frame), I kept the cluster and P3853 services fixed and changed only the browser interface. I also tested [settings and selected services from the European P4398 package](firmware.md#navigation-settings) separately.

## What you can run

| Source | What you see | How to check it |
|---|---|---|
| [Bench recording](media/hero.webp) | The cluster software draws the needles and menus around a simulated map, music and call. | [Read the measurements](results.md#cluster). The [bench code](../bench/README.md) is public. The firmware is not. |
| [Browser demo](https://al0x99.github.io/audi-mmi-cockpit/drive/) | A dashboard drawn in Canvas responds to the Python vehicle model. | [Drive it locally](../README.md#try-the-vehicle-model) or inspect the [model](drive/model). |
| [Synthetic PNGs](results.md#try-the-frame-counter-check) | A square moves while extra rows of control data change. | [Run the counter](../README.md#try-a-pixel-check) and compare the full frame with the visible area. |
| [Owner reports](https://al0x99.github.io/audi-mmi-cockpit/navigation/) | Drivers describe the screens in their own cars. | [Read a report](firmware.md#reading-a-phone-report) and follow its source. |

## From a signal to a needle

1. The vehicle model publishes a new speed.
2. The bench delivers it over an emulated SPI link and waits for the acknowledgement.
3. The cluster software updates its state and animates the needle.
4. Its OpenGL calls reach the emulated GPU as Gen9 commands. The bench interprets the shader programs and rasterises them on the CPU.
5. At the next vertical blank the display switches to the new surface.

An acknowledgement proves delivery. In [one set of commands](results.md#speed) the median acknowledgement took 455 ms, the first visible movement 992 ms and the final reading 7,523 ms. In a separate [Classic dial test](results.md#do-the-digits-and-needles-agree-at-the-same-time), the speed digits arrived 5.83 to 6.93 seconds before both needles settled.

## From the centre screen to the cluster

On the bench, the browser captures the centre unit's cluster view. An emulated UB940-type FPD-Link receiver feeds **1920 × 722 RGB888** to the cluster over CSI-2. The last two lines carry control data. The visible image is **1920 × 720**. These are measurements in emulation. I have not identified the chip in a physical car.

Menu changes use a separate serial link. Both sides must agree on who owns the middle of the display. I time the [reply to an Audio request and the first matching radio image](results.md#how-long-after-the-audio-reply-did-the-radio-appear) separately.

### What counts as a menu change?

I keep three observations separate. A reply tells me the centre unit answered. A status sample tells me which menu each unit claims. A saved image tells me what the cluster displayed. For a full sequence I also check the serial messages, input focus and uninterrupted video.

In [one return to the trip computer](results.md#can-the-trip-computer-return-while-the-cluster-still-reports-audio), the MMI replied after 0.857 seconds. The image matched after 9.694 seconds. The cluster still reported Audio through the following 19,297 samples. Counting the image alone would have hidden the disagreement.

**Two clocks are involved.** The host measures delays from the request in microseconds. The cluster uses a virtual clock for its animation, in milliseconds. The [menu data](results.md#check-the-measurements) keeps the two clocks separate. The first virtual interval can already be in progress when the animation starts.

## Can the cluster show a CarPlay map?

I have yet to see a map from a real iPhone on this bench. The [navigation clip](media/hero.webp) uses a simulated source. An arrow and a distance show that turn instructions reached the cluster. A map that stays visible during CarPlay could still be Audi's own map. [Apple documents a separate instrument cluster scene](https://developer.apple.com/documentation/carplay/navigation-apps) for navigation apps.

On the [TT RS](https://www.audi.com/en/audi-tt-rs-coupe-and-tt-rs-roadster-until-2023-the-sporty-vanguard-of-the-model-series-6673/infotainment-and-audi-connect-6686), Audi describes sending selected phone apps, including navigation, to the cluster over USB. That answers where the phone app appears. On the A3 I am looking for a map in the cluster while CarPlay also runs on the centre screen. [Compare the TT, TT RS and R8 layouts](firmware.md#tt-tt-rs-and-r8-phone-displays).

Two cars with MIB3 can send the factory map from the head unit (J794) to the cluster (J285) in different ways.

| Car | What Audi documents | Source |
|---|---|---|
| A3 8Y | LVDS carries navigation images to J285. | [Audi eSSP 970893, p. 36](https://static.nhtsa.gov/odi/tsbs/2021/MC-10189329-0001.pdf#page=36) |
| Q4 e-tron F4 | Ethernet carries navigation images to J285. | [Audi SSP 685, p. 172, French edition](https://www.vag-technique.fr/ext_files/ssp/audi/SSP%20685%20Audi%20Q4%20E-Tron%20%28type%20F4%29.pdf#page=172) |

Neither link establishes whether the head unit can receive a second map from the phone. For example, a [Q4 owner running P3812](https://github.com/aslaniar/mib3-carplay-cluster/issues/7#issuecomment-8196491707) could still zoom Audi's map while Apple Maps was navigating. The [P3853 bench results](results.md#audis-own-smartphone-software) leave the second CarPlay display unconfirmed, and in the European [P4398 package](firmware.md#navigation-settings) `altScreen` is disabled with `addAltDisplay` unreachable in `dio_manager`.

The [model index](https://al0x99.github.io/audi-mmi-cockpit/models/) distinguishes full software identifiers (such as `MHI3_ER_AU_P3853`), four-digit versions and [combined software versions](firmware.md#versions-with-dots-and-an-optional-suffix). A model name alone can also be ambiguous. [Audi's 2021 A6/A7 table](https://static.nhtsa.gov/odi/tsbs/2021/MC-10189329-0001.pdf#page=43) lists MIB3 Basic, High and Premium depending on equipment and market.

To compare your car, look up [turn symbols on 4397](firmware.md#do-turn-arrows-require-mmi-4420) or [reports of a phone map](https://al0x99.github.io/audi-mmi-cockpit/navigation/#map=phone). Check the next turn on the windscreen and the source of the map between the dials separately.

For an observation you already have, describe the same moment on each display. On the centre screen, name the app giving directions. Between the dials, distinguish the next turn, lane arrows and the map. On the head-up display, note whether you saw an arrow, text alone or no guidance. If you could not identify the map, use **Map of uncertain origin** in the [route form](https://github.com/al0x99/audi-mmi-cockpit/issues/new?template=navigation.yml).

## How a frame is verified

An [early replay](dead-ends.md#a-visible-picture-from-the-wrong-source) produced a picture while the emulated display remained black. To verify cluster output I trace the displayed frame back to GPU memory.

- The display plane covers 1,350 memory pages. All of them must be read.
- The checksum of the drawn surface must match the checksum of the scanned surface.
- Frame numbers and time must move forward, without gaps above the limit.
- In a needle test, I also measure the angles from the pixels and compare them with the values sent to the cluster.

I also check damaged recordings. For instance, [removing samples](dead-ends.md#a-verifier-that-accepted-bad-timing) exposed a timing error in the needle check. The public [PNG counter](results.md#choose-a-frame-comparison) compares saved pixels. Establishing their source requires the bench traces.

## Two ways to run the CPU

| Mode | Use | Limit |
|---|---|---|
| Pure emulation (TCG) | Reference runs and most verified results | About 4 images presented per second |
| Hardware virtualisation (KVM) | Speed experiments, 42 to 48 images presented per second on the fastest PC | Most images are repeats, and pauses above 100 ms remain |

The machines and workloads differ. I report presentation rates separately from visible changes. In one [54-second KVM recording](results.md#speed) the picture changed 47 times, even though the display presented dozens of frames per second.
