<h1 align="center">Audi MMI and virtual cockpit</h1>

<p align="center">I run an Audi A3 (8Y) instrument cluster in QEMU on Linux and compare MMI software and driver reports across Audi models.</p>

<p align="center"><img src="docs/media/hero.webp" width="960" alt="The emulated cluster goes from the music page to navigation, pulls away to 48 km/h and shows an incoming call"></p>

<p align="center">
<a href="https://al0x99.github.io/audi-a3-j285-linux/drive/"><b>Drive the simulated car in your browser</b></a><br>
<a href="https://al0x99.github.io/audi-a3-j285-linux/"><b>Find your Audi by model and year</b></a> | <a href="https://al0x99.github.io/audi-a3-j285-linux/navigation/">Compare cluster views</a> | <a href="docs/how-it-works.md">How it works</a> | <a href="docs/results.md">Results</a> | <a href="docs/dead-ends.md">Dead ends</a>
</p>

The dials, needles and menus above are drawn by the cluster's own x86 software. The bench reads the finished image from the display plane of an emulated Intel Gen9 GPU. Nothing is redrawn on top. The map, music and call in the middle come from a simulated phone.

The A3 bench runs offline. No car was connected. The [model index](https://al0x99.github.io/audi-a3-j285-linux/models/) identifies the source of each finding. A car appearing there does not mean I have run its cluster.

**Which version is in my car?** Choose your model and year. On the [2026 A6](https://al0x99.github.io/audi-a3-j285-linux/models/#model=A6&year=2026), Audi lists [two software families](docs/firmware.md#can-i-identify-the-software-by-model-year). Two [Q3 drivers](docs/firmware.md#why-do-q3-drivers-see-0203-and-0213) found different versions in myAudi. For a [2022 S5 on 3696](docs/firmware.md#which-bulletin-lists-the-2022-s5), two similar US bulletins cover different cars.

**Whose map is between the dials?** Compare a [phone map](https://al0x99.github.io/audi-a3-j285-linux/navigation/#map=phone), an [Audi map](https://al0x99.github.io/audi-a3-j285-linux/navigation/#map=audi) and [turns without a map](https://al0x99.github.io/audi-a3-j285-linux/navigation/#cluster=shown&map=none). [On 4398](docs/firmware.md#what-if-i-can-see-directions-but-no-phone-map), one RS4 driver ruled out the Apple map. A3 and RS3 drivers saw no map at all.

**Which screen shows the next turn?** Compare reports with [turns in the cluster but no HUD guidance](https://al0x99.github.io/audi-a3-j285-linux/navigation/#cluster=shown&hud=none) and [the opposite result](https://al0x99.github.io/audi-a3-j285-linux/navigation/#cluster=none&hud=shown). [Two A6 drivers on 4397](docs/firmware.md#why-ask-about-the-dials-on-an-a6) reported a [turn symbol](https://al0x99.github.io/audi-a3-j285-linux/navigation/#q=A6+4397&hud=symbol) in one car and [no turn symbol](https://al0x99.github.io/audi-a3-j285-linux/navigation/#q=A6+4397&hud=no-arrow) in the other. On an [S6 C8](https://al0x99.github.io/audi-a3-j285-linux/navigation/#q=S6&cluster=shown&hud=street) the windscreen showed only the next street name.

**Can the app version matter?** [One A3 on 4853](https://al0x99.github.io/audi-a3-j285-linux/navigation/#q=A3+4853) lost Google Maps turns with 26.x and showed them again with 25.x in February 2026. Another driver [tried Google Maps, Waze and TomTom GO on one RS3](docs/firmware.md#three-apps-on-one-rs3). Compare [reports on 4398](https://al0x99.github.io/audi-a3-j285-linux/models/#evidence=owner&version=4398) across models or [check whether the phone connects over USB](docs/firmware.md#does-it-work-over-usb).

**What changed in MMI 4398?** The [P4398 settings](docs/firmware.md#navigation-settings) enable CarPlay turn guidance and disable the alternate screen. P3853 leaves both unspecified. I also found [278 changed files under the same interface version](docs/firmware.md#which-components-changed-in-4398). The phone video surface and a virtual HUD output [both have ID 93](docs/firmware.md#does-93-send-the-phone-map-to-the-head-up-display). You can [compare two packages locally](docs/firmware.md#compare-two-packages) without sharing your files.

**Does the MMI number predict what appears?** [Four reports on 4803](docs/firmware.md#four-reports-on-4803) cover two A5s and two Q8 e-trons. One A5 driver saw directions on both displays. Another saw an empty turn area with Google Maps 26.11.

**Have a number from the instrument cluster?** Search for [J285](https://al0x99.github.io/audi-a3-j285-linux/models/#compare-J285) or try [J285 0253](https://al0x99.github.io/audi-a3-j285-linux/models/#compare-J285-0253). Audi lists different cluster software for the [2017 R8 and TT](docs/firmware.md#do-the-r8-and-tt-share-a-cluster-version).

**Looking up an older MMI?**

- Two Q2 owners reported [MU 1325 with different software trains](docs/firmware.md#can-two-q2s-show-mu-1325-with-different-software-trains). Check the full MMI train to tell P5088 from P5154.
- On MHI2Q, [look up the train and MU number together](docs/firmware.md#can-the-train-number-rise-while-the-mu-number-falls). You can paste [both numbers on one line](docs/firmware.md#what-if-the-train-and-mu-appear-on-one-line), as in `MHI2Q_CN_AUG22_K1004_MU1003` from an S4.
- On MH2p, [compare eight full trains](docs/firmware.md#which-mh2p-train-ends-in-p2711-or-p2873) ending in `P2711` or `P2873`.
- On [MIB2+ in the Q3 and Q7](docs/firmware.md#mib2-on-the-q3-and-q7), Audi lists [2718](https://al0x99.github.io/audi-a3-j285-linux/models/#compare-2718) as a starting version only for the Q3. [2873](https://al0x99.github.io/audi-a3-j285-linux/models/#compare-2873) is the update target for both.
- [TT, TT RS and R8](docs/firmware.md#tt-tt-rs-and-r8-phone-displays) owners can compare a blank phone view between the dials with Audi's example.

**Can the A3 cluster display the P4398 music player?** [On the bench](https://al0x99.github.io/audi-a3-j285-linux/models/#model=A3&evidence=bench&version=P4398) I saw USB titles, elapsed time and a progress bar between the dials. I ran the P4398 interface with P3853 services. I checked [the player pixels](docs/firmware.md#the-p4398-player-on-an-a3-cluster) and [the time between a menu reply and the FM image](docs/results.md#how-long-after-the-audio-reply-did-the-radio-appear).

## What works

| | Measured result |
|---|---|
| **Full cluster image** | 1920 × 720, with speed and engine speed needles following simulated input |
| **100 cold starts in a row** | The cluster on its own reached a verified image every time, in about 20 seconds |
| **30 minutes of rendering** | 7,650 of 7,650 displayed frames matched their GPU memory, with no GPU reset |
| **Centre screen software** | The MMI firmware (ARM64, Java and Angular) runs next to the cluster and exchanges menu state with it |
| **Video into the cluster** | Three radio station pages arrived with zero differences over 206,976 pixels each |
| **Navigation, music, calls** | A scripted drive passed 13 of 13 checks in six sessions |
| **Gear changes** | D3 to D4 and back on the display, 492 of 493 frames in agreement with the model |

## What does not

- **Speed.** Under pure emulation the cluster presents about 4 images per second. KVM on a faster PC presents 42 to 48, but nearly all of them repeat the previous image. In one 54 second run the picture changed only 47 times.
- **Response.** Under pure emulation the needle starts moving about 1 second after a command and settles in about 7.5 seconds. In [14 Classic readings](docs/results.md#do-the-digits-and-needles-agree-at-the-same-time), the digits changed 5.83 to 6.93 seconds before both needles settled.
- **Starting both units together.** Only [2 of 10 cold starts](docs/results.md#ten-cold-starts-with-the-centre-screen) reached both dials. On the other eight attempts the bench timed out waiting for the display service or the media players.
- **Switching menus.** Twice the trip computer came back on screen while the cluster still reported Audio. I recorded [the reply, status and image for each selection](docs/results.md#can-the-trip-computer-return-while-the-cluster-still-reports-audio).
- **A real phone.** No image from an iPhone has reached the bench. CarPlay tests use synthetic sources.

Of 60 goals, 10 pass, 32 are partial, 11 fail and 7 are untested. In [six two-hour attempts](docs/results.md#did-the-cluster-run-for-two-hours), no run met every check. In one, the cluster kept drawing the dials for [34 minutes after the last radio frame](docs/results.md#what-kept-running-after-the-last-radio-frame).

## Gallery

| | |
|---|---|
| <img src="docs/media/navigation.webp" alt="Turn instruction and route between the dials at 48 km/h"><br>Turn by turn navigation | <img src="docs/media/music.webp" alt="Album cover and track title between the dials at 50 km/h"><br>Music from the simulated phone |
| <img src="docs/media/video-parked.webp" alt="Video of a road between the dials with the car at a standstill"><br>Video while stationary | <img src="docs/media/stock-page.webp" alt="Date and time page in German with the car at 118 km/h"><br>A page drawn entirely by the firmware |

## Try the vehicle model

[![Driving demo with road, instrument cluster and controls](docs/media/drive-demo.webp)](https://al0x99.github.io/audi-a3-j285-linux/drive/)

The [driving demo](https://al0x99.github.io/audi-a3-j285-linux/drive/) runs the Python model that feeds the bench: engine, seven gears, fuel, temperatures, gradient, wind, traffic and traffic lights. It runs entirely in your browser with a keyboard, mouse, gamepad or touch. Its instrument cluster is an original drawing, not Audi software.

To run it from a clone:

```sh
python3 -m http.server 3000 --directory docs
```

Then open <http://localhost:3000/drive/>. The page downloads the [Pyodide](https://pyodide.org) runtime, about 10 MB, from a CDN.

## How it fits together

```mermaid
flowchart LR
  model["Vehicle model<br>speed, gears, fuel"] -->|"signals over SPI"| cluster
  phone["Simulated phone<br>map, music, calls"] --> video
  mmi["Centre screen firmware<br>ARM64, Java, Angular"] --> video["Video link<br>LVDS, CSI-2"]
  mmi <-->|"menu state over UART"| cluster
  video --> cluster["Cluster firmware<br>x86, original"]
  cluster -->|"OpenGL draw calls"| gpu["Emulated<br>Intel Gen9 GPU"]
  gpu --> plane["Display plane<br>1920 × 720"]
```

Read [how it works](docs/how-it-works.md) for the path of a signal, the video link and the way each frame is verified.

## What is in this repository

| Path | Content |
|---|---|
| [`docs/drive`](docs/drive) | Driving demo: vehicle model in Python, road in Three.js, cluster in Canvas |
| [`docs/models`](docs/models) | [Public records in JSON](docs/models/records.json), indexed by model, software and type of evidence |
| [`docs/navigation`](docs/navigation) | Illustrated guide to turn arrows, built-in maps and phone maps, with sources for each report |
| [`tools`](tools) | [Compare MMI components and settings](docs/firmware.md#compare-two-packages), [count pixel changes](docs/results.md#try-the-frame-counter-check), [locate recurring differences](docs/results.md#do-the-same-pixels-differ-in-every-pair), [match two recordings](docs/results.md#how-can-i-compare-recordings-that-start-at-different-times), [compare two screen areas](docs/results.md#which-area-changed-first), [time changes](docs/results.md#how-much-time-passed-between-changes), [find a reference frame](docs/results.md#when-does-a-recording-match-a-reference-frame) and [check a source against two captures](docs/results.md#which-pixels-match-a-source-for-the-first-time) |
| [`docs`](docs) | Architecture, results and dead ends |

Firmware, memory dumps and the bench code tied to them are not included, and I cannot provide them. You can run the demo from this repository, but not the original cluster.

## Questions and contributions

**Know your MMI version?** [Share the current reading](https://github.com/al0x99/audi-a3-j285-linux/issues/new?template=version.yml) from your car or myAudi. Include the model and year if known. A [TT and a TT RS](docs/firmware.md#which-tt-version-goes-with-mu-1339) show why the full train helps even when the MU number is the same.

**What does your cluster show during a phone route?** [Share a CarPlay or Android Auto observation](https://github.com/al0x99/audi-a3-j285-linux/issues/new?template=navigation.yml). Include the [installed MMI version](docs/firmware.md#which-number-should-i-report) and what each screen showed during the turn. [How to tell turn arrows, Audi maps and phone maps apart](docs/how-it-works.md#can-the-cluster-show-a-carplay-map).

For other questions or corrections, [open an issue](https://github.com/al0x99/audi-a3-j285-linux/issues). Please leave out firmware, keys, logs and vehicle identifiers.

To contribute a sourced record, edit [`records.json`](docs/models/records.json) and run `python3 tools/build_reports.py` from the repository root. This refreshes the [model and year picker](https://al0x99.github.io/audi-a3-j285-linux/) and both tables. Run it again with `--check` to verify all three. Keep the four-digit `version` if that is all the source gives. Use `train` for a full identifier. Add `muVersion` only when the source lists a separate MU number. Use `release` for a [combined software version such as 06.02.01/C](docs/firmware.md#versions-with-dots-and-an-optional-suffix). See [how to read the index](docs/firmware.md#reading-the-model-index).

## Credits and licence

The code is under the [MIT licence](LICENSE). The text in `docs` is under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). The demo includes [Three.js](https://threejs.org) under its own [MIT licence](docs/drive/vendor/LICENSE).

Screenshots and the clip show Audi's user interface and document the research. They are not covered by these licences. Audi, Apple and CarPlay are trademarks of their owners. This project is independent and has no connection with them.
