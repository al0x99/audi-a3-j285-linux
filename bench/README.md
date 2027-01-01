# Bench code

This is the code behind the [results](../docs/results.md): QEMU device models for an Audi instrument cluster (J285), a partial centre unit (MMI), a simulated car and phone, and the scripts that start and measure a run.

**No firmware is included, and I cannot provide it or say where to get it.** Without your own copy of the exact versions below you can build QEMU and read the device models. You cannot start the cluster. To try something that runs as it is, use the [driving demo](https://al0x99.github.io/audi-mmi-cockpit/drive/).

This is a research bench, published as I use it. It expects Linux on x86-64. Comments are in English. Some messages and pages are in Italian.

## Build QEMU without firmware

You need a C toolchain, Ninja, Python 3.12 with pip, `patch`, `shasum` and the development files for GLib, Pixman and libfdt. The script downloads QEMU 11.1.3, checks its SHA-256 and applies the changes.

```sh
cd bench
JOBS=8 bash tools/mmi-j285-build
.local-mmi/j285/qemu-apl/qemu-system-x86_64 -device help | grep apollo
```

The last command lists the emulated Apollo Lake devices. Nothing is installed outside `bench/.local-mmi`.

This build has no table of translated shaders. The emulated GPU leaves a drawing command pending when it meets a program it does not know. The cluster's programs belong to its firmware, so I left the translated table out. [`mmi_j285_eu.py`](source/tools/mmi_j285_eu.py) generates it from your own files with Intel's IGA library.

## Where things are

| Path | Content |
|---|---|
| [`source/tools`](source/tools) | QEMU devices: GPU and display (`mmi_gfx.c`, `mmi_gen9*.inc`), camera input used for video (`mmi_ipu.c`), SPI, I2C and audio (`mmi_lpss.c`), two Arm boards (`mmi_samv71.c`, `mmi_kss.c`). Also the viewer and the centre unit's launchers. |
| [`tools`](tools) | The earlier revision that the launchers import and `lab/build` patches. Of the files also in `source/tools`, four differ. |
| [`lab`](lab) | Launchers (`run.py`, `start`, `quick`), input scenarios, and the readers that check images, timing and serial traffic |
| [`lab/patches`](lab/patches) | Ordered QEMU changes, applied by [`lab/build`](lab/build) |
| [`lab/cockpit-gpu.patch`](lab/cockpit-gpu.patch) | All changes of the CUDA build in one patch. Its generated kernel table is left out. |
| [`lab/phone`](lab/phone), [`lab/nav`](lab/nav) | Simulated phone and offline navigation on an OpenStreetMap extract |
| [`lab/units`](lab/units), [`lab/ui/road`](lab/ui/road) | Simulated control units and road |
| [`lab/livi`](lab/livi) | Connects the bench to [LIVI](https://github.com/f-io/LIVI), which you install separately |

## What a full run expects

The launchers check SHA-256 digests and stop on any other version. All private files go in `bench/.local-mmi`, which Git ignores.

| Input | Version | Where the digests are |
|---|---|---|
| Cluster | 8Y0 920 790, SW0088 | [`mmi_j285.py`](source/tools/mmi_j285.py), [`mmi_j285_board.py`](source/tools/mmi_j285_board.py) |
| Centre unit | MHI3_ER_AU_P3853 | [`lab/assets.py`](lab/assets.py), [`mmi_sources.py`](source/tools/mmi_sources.py) |
| Translated shaders | Generated from SW0088 | [`lab/build`](lab/build), [`lab/cache.py`](lab/cache.py) |

With those files in place, `lab/build` compiles the measured profiles and `lab/quick` starts the cluster alone. I have not written a tested setup guide for a new machine. Expect to read the scripts.

Some readers compare recordings that stay private. Set `BENCH_STORAGE` or `BENCH_VOLUMES` if your archives live outside `.local-mmi`.

## Limits

- The bench works offline with emulated hardware. It has no tool for changing or coding a car.
- It does not bypass signatures, activation or component protection.
- The `*_init.sh` scripts run inside disposable guests. Do not run them on your own system.
- Results come from one A3 8Y cluster version. They may not apply to other models.

## Licences

| Part | Licence |
|---|---|
| Everything in `bench`, unless listed below | [GPL-2.0-or-later](LICENSE) |
| `lab/livi` | [GPL-3.0](lab/livi/LICENSE), based on LIVI by Lasse Heitgres |
| QEMU code quoted in patches | The licence of each QEMU file |
| Three.js, Leaflet | [MIT](lab/ui/road/vendor/LICENSE), [BSD-2-Clause](source/tools/vendor/leaflet/LICENSE) |
| Barlow and Noto Sans fonts | [OFL 1.1](lab/phone/ui/fonts/OFL.txt), [OFL 1.1](lab/nav/navigation_map/OFL.txt) |
| Map of Lucca | © OpenStreetMap contributors, [ODbL 1.0](lab/nav/navigation_map/README.md) |
