# Results

As of 1 January 2027 (Europe/Rome), **10 of 60 goals pass, 32 are partial, 11 fail and 7 are untested**. The first two goal tables show 18 selected results. A pass applies only to the check described in that row. The [20 phone and navigation scenarios](#phone-and-navigation) have a separate tally.

Every cluster measurement here uses the same emulated unit, a J285 from an A3 8Y running SW0088. The paired tests run it with P3853 services. A P4398 label in a paired test names the browser interface.

[Cluster starts](#cluster) · [Paired menu tests](#can-the-trip-computer-return-while-the-cluster-still-reports-audio) · [Speed and latency](#speed) · [Measurement files](#check-the-measurements) · [PNG comparisons](#choose-a-frame-comparison) · [Phone services](#audis-own-smartphone-software)

The [P3853 and P4398 comparison](firmware.md#what-changed-between-p3853-and-p4398) remains partial. I checked the navigation settings, ran selected services in both releases and tested the P4398 player with P3853 services. A full P4398 session with the cluster is still open.

## Cluster

| Goal | State | Evidence and limit |
|---|---|---|
| Firmware start | Pass | 8 of 8 starts with the HPET timer on, 3 of 8 with it off |
| 100 cold starts in a row, cluster alone | Pass | 139 of 139 starts reached a verified image. In one of them a service failed, and the 100 after it were clean. Median time to the first image about 20 s |
| Full image on the display plane | Pass | Dials, scales and memory checks |
| Speed and engine speed | Pass | Five changes confirmed in the displayed frames |
| 30 minutes without a stop | Pass | 7,650 of 7,650 frames verified over 1,901 s with two control rows and no GPU reset |
| Date, time and language | Pass | Nine independent readings match to the minute |
| Gears while driving | Partial | D3, D4 and back to D3, 492 of 493 frames agree |
| Range | Partial | 257, 84 and 257 km shown. The values were imposed, not computed from fuel use |
| Steering wheel buttons | Partial | VIEW resizes the dials. Up, down and OK reach the software without a visible effect on the tested page |
| Oil temperature on the display | Fail | The value reaches the software, but the page that shows it was not found |
| [Two hours without a stop](#did-the-cluster-run-for-two-hours) | Fail | Three of six recordings reached the end. In the last run the cluster kept drawing with a blank radio panel. |

### Did the cluster run for two hours?

**None of six runs met every check.** I allowed no more than 2.5 seconds between display updates. All seven supervision checks, two-way serial traffic and display status messages had to continue for the same two hours. I allowed five extra minutes for startup. Times below come from the host. The simulated clock ran at about half that rate.

The **interface** column identifies the centre screen software. All attempts used cluster software SW0088 and P3853 services on the offline bench. The instrument tests sent two control rows. For the radio tests I also requested the whole 1920 × 720 image.

| Interface | Input | Time observed, including startup | What happened |
|---|---|---:|---|
| P4398 | Radio with video | 22 min 18 s | A supervision reply arrived late. The guest requested a reset before a screen read timed out. |
| P3853 | Instruments | 41 min 17 s | The first simulated command never reached the cluster. A screen read timed out. The recorder lost part of the evidence on exit. |
| P4398 | Instruments | 76 min 27 s | I confirmed images for nine commands before the next screen read timed out. |
| P3853 | Instruments | 125 min 4 s | All 14 commands reached the simulator. The last three had no new image from the cluster. |
| P4398 | Radio with video | 125 min 4 s | A supervision reply missed its deadline by 79 ms. The cluster stopped drawing at 90 min 26 s. |
| P3853 | Radio with video | 125 min 4 s | All 21,068 display updates passed the pixel integrity check. The longest gap was 2.602 s. The radio disappeared. |

I fixed the command port and the recorder’s file size limit before the third attempt. That run kept all 34,273 display confirmations. The last request took 2.545 s to prepare and timed out before the sender could see it.

On the fourth attempt, the last confirmed image arrived at **90 min 31 s**. About 11 seconds later the emulated GPU reset. The cluster then missed one of seven supervision checks and requested a restart. The GPU reset again. The cause of the stall remains open.

I counted 15,353 copies of the same image after the last GPU update and a 2.5 s allowance. The frame number kept increasing. That’s why I [compare the pixels](#did-the-same-command-produce-the-same-image) as well as counting frames.

### What kept running after the last radio frame?

I tuned both interfaces to 88.3 MHz on the same emulated cluster. After the last full video transfer in each run, I allowed 2.5 seconds for the cluster to finish displaying it. I then counted activity through the end of the recording. One scan can account for several saved copies. A scan can also show the same pixels as its predecessor.

| Interface | Last full video from startup | Time counted | Cluster heartbeats acknowledged | Saved copies | New cluster scans |
|---|---:|---:|---:|---:|---:|
| P4398 | 90 min 26.019 s | 34 min 35.621 s | 259 of 259 | 15,563 | 0 |
| P3853 | 90 min 47.503 s | 34 min 14.255 s | 254 of 254 | 15,844 | 5,736 |

**P4398.** The recorder kept copying the last image. I also found an earlier gap between uploads and new content. The video receiver restarted at 12 min 19 s. All 37,329 successful image uploads after that restart used a picture captured at 1 min 28 s.

**P3853.** The cluster continued drawing the dials. The first saved image with an empty radio panel arrived 5.551 seconds after the last full video transfer. The centre screen software reported the player again about 11 seconds later. All 15,734 screen copies I saved after that report still showed the empty panel.

I compared two P3853 images saved at 2 min 28 s and 123 min 44 s. Both units reported Audio, and each image matched a fresh cluster scan. All 5,085 changed pixels turned black. Of those, 4,282 were inside the [player rectangle](#how-long-after-the-audio-reply-did-the-radio-appear) (`--box 691 206 1230 590`). The remaining 803 formed the FM heading. Neither needle changed.

These are two failure patterns on the offline bench. One run per interface with these settings cannot establish which firmware is more reliable in a car.

## Cluster and centre screen together

| Goal | State | Evidence and limit |
|---|---|---|
| Two way link | Pass | 65 and 84 heartbeat pairs in two runs |
| Music and radio on the cluster | Pass | Two USB titles. Three simulated FM stations with zero differences over 206,976 pixels each |
| Full MMI video for 30 minutes | Partial | [Four of six runs](#thirty-minutes-of-full-video) crossed 30 minutes of full-frame transfer. All completed runs had display errors. |
| Both displays respond together | Pass | Three track changes while both needles moved, in one session |
| Switching between menus | Partial | The two units agreed on the requested menu after 24 of 27 selections across three sessions. |
| 30 consecutive menu changes | Fail | [The longest attempt stopped at selection 20](#can-the-trip-computer-return-while-the-cluster-still-reports-audio). The two units disagreed on the last selection. |
| Ten cold starts in a row with the centre screen | Fail | [2 of 10 reached both dials](#ten-cold-starts-with-the-centre-screen). The longest streak was one. |

In a [separate test of the P4398 interface](firmware.md#the-p4398-player-on-an-a3-cluster), I matched the player on the cluster to the image sent by the MMI. I also saw the MMI acknowledge Audio while the cluster stayed on the trip computer. An acknowledgement alone would have counted that as a successful switch.

### Can the trip computer return while the cluster still reports Audio?

Yes. On the fourth attempt the MMI replied after **0.857 s**. The first saved image that matched the trip computer arrived after **9.694 s**. The cluster still reported Audio in every one of the next 19,297 status samples. The MMI reported the trip computer throughout those samples.

I asked the bench to alternate between Audio and the trip computer 15 times in each direction. I kept SW0088 and the P3853 services fixed and changed the MMI interface. Each new selection required a fresh, consistent reading and a matching image from the previous step.

| Attempt | Interface | Selections sent | Both units reached the requested menu | What stopped the sequence |
|---|---|---:|---:|---|
| 1 | P4398 | 20 | 19 | The trip computer image returned after 9.039 s. The cluster still reported Audio. |
| 2 | P3853 | 0 | 0 | The first reading expired before I could send a selection. |
| 3 | P3853 | 5 | 4 | The MMI reported Audio. The cluster stayed on the trip computer. No matching Audio image arrived. |
| 4 | P4398 | 2 | 1 | The same disagreement as in attempt 1 appeared on the first return. |

After attempt 2 I loaded the display reader before starting the timer. The 1.5 s freshness limit stayed the same. Attempt 3 also lost the last 27 seconds of display data. None of the four attempts met the full requirement of 30 consecutive changes with matching messages, focus and images in a single healthy session.

The [27 selections in CSV](menu-steps.csv) record three host times in microseconds from each menu request. I observed 27 replies, 24 matching status readings and 26 matching images. A blank time means that I saw no match before the next request or the end of observation. Attempt 2 has no rows.

* `observed_reply_us` records the successful reply for the requested menu in that interval. In attempt 1 the last five replies carried `sessionId` values 1–5 for requests 16–20. I marked those rows `same_session_id=no`.
* `paired_status_us` is the first fresh sample where both units reported the target menu and the recorded messages supported the reading.
* `first_matching_copy_us` is the first saved copy matching all 1920 × 720 pixels of the reference for that menu. To [find repeated matches in your own frames](#when-does-the-same-screen-come-back), use the same reference for the entire recording.

The last three columns use the cluster's virtual clock. They give cumulative animation times in milliseconds. A blank third time means that the trace here covers two samples. In all 24 changes with matching status, the cluster sampled an active interval (4–146 or 254–396 ms) and wrote the new mode and context. In the three changes that stopped a sequence, it sampled at 224 and 461 ms, 215 and 418 ms, or 237 and 438 ms. Each pair missed both intervals. I have yet to isolate what delayed those samples.

Could the previous five intervals predict a miss? [Replaying the rule](#check-the-measurements) would have rejected five changes that reached a window and accepted one that missed both.

These are timings on one emulated bench. The two P4398 attempts used P3853 services. They cannot establish how either release behaves in a car.

### Thirty minutes of full video

The earlier 30-minute stability run carried two control rows. For this test I sent all **1920 × 720 visible pixels** as well. I restored the same P3853 services and ran the cluster on SW0088. I changed the MMI interface between P3853 and P4398.

I ran six sessions. In four, full frames passed through capture, transfer, decoding and texture upload for more than 30 minutes while the cluster kept presenting images. I required a gap of at most 2.5 seconds at each stage. The first two sessions stayed on 88.3 MHz, so the same radio image travelled through repeatedly. Among the four player sessions, one had a 6.86-second gap in decoding and another stopped when a display read timed out.

I checked the player separately in the three completed recordings. Each row covers the same 30 minutes, starting two minutes after the interface launched. I matched the source by timing before [checking the player pixels](firmware.md#the-p4398-player-on-an-a3-cluster).

| MMI interface | Player changes matched / checked | Minutes with a match | Longest gap between matches or a window edge |
|---|---:|---:|---:|
| P4398, first run | 1,853 / 1,856 | 30 / 30 | 19.47 s |
| P3853 | 1,887 / 1,887 | 30 / 30 | 2.03 s |
| P4398, second run | 1,779 / 1,783 | 29 / 30 | 87.13 s |

The first P4398 window includes a switch to FM. In the second, the cluster stayed on the trip computer until I selected Audio again. In the completed P3853 run the first skip could also have been a natural track change, so I stopped that command sequence and let the player run. The three rows measure different screen activity. They cannot rank the firmware versions.

Every completed run logged at least one display commit error. I kept the result **partial**, even when every player change in the window matched.

### How long after the Audio reply did the radio appear?

In the first P4398 radio run, the menu replied after **230 ms**. The first frame that matched the settled FM panel arrived **12.751 s later**. The table measures each event from the recorded Audio request on the host. A driver could recognise part of the panel sooner.

I checked the first Audio selection in each of the six sessions above. I used the same reference for both interfaces, a steady 88.3 MHz image from the two radio runs. Each match required all 206,976 RGB pixels in the panel to agree. The previous frame still differed.

| Session | Menu reply | First sample with both units on Audio | Previous different frame | First exact FM frame |
|---|---:|---:|---:|---:|
| P4398 radio | 0.230 s | 3.158 s | 12.647 s | 12.981 s |
| P3853 radio | 0.362 s | 1.869 s | 12.351 s | 12.680 s |
| P4398 player, first run | 0.404 s | 2.412 s | 12.337 s | 12.671 s |
| P3853 player, interrupted | Unverified | Unverified | Unverified | Unverified |
| P3853 player, completed | 0.334 s | 3.817 s | 12.157 s | 12.456 s |
| P4398 player, second run | 0.450 s | No agreement | No match | No match |

In all four matching cases, the cluster sent another display request before it reported Audio. I can measure the order of events, but cannot attribute the final image to the initial selection alone. In the last run I kept the first attempt separate from the retry. A later selection reached the player.

These are elapsed times on the emulated bench with P3853 services. [Find a reference frame in your own recording](#when-does-a-recording-match-a-reference-frame).

### Did the cluster display a new image?

The browser can receive a successful response even when the cluster gets only the two control rows. I ran the same menu sequence with each interface, using P3853 services and the SW0088 cluster. In two runs I sent the full image. In two more I sent only the control rows.

| Interface | What I sent to the cluster | Full video transfers received by the cluster |
|---|---|---:|
| P3853 | Control rows and image | 251 |
| P4398 | Control rows and image | 219 |
| P3853 | Control rows only | 0 |
| P4398 | Control rows only | 0 |

In each control run the browser received **33 HTTP 204 responses**. Three requests carried full images and 30 were empty refreshes. Counting responses would give the wrong answer for both runs.

I checked for repeats on the display in a separate P4398 run. Over 647.48 seconds at 88.3 MHz, the cluster presented the same radio image 1,750 times. In the 539 × 384 player area, 206,527 pixels matched the scaled source exactly. The other 449 differed by at most one level per colour channel.

Timing matters too. During the earlier station list, one image was already on screen at 92.540 seconds. The upload I was checking finished at 94.064 seconds. I excluded that match because it could not explain the first appearance. I could still verify [two different list frames in another recording](firmware.md#two-fm-list-frames).

### Ten cold starts with the centre screen

I started P3853 from scratch ten times in QEMU, without restoring a saved session. The launcher waits up to 600 seconds for the MMI services before it starts the cluster. I counted every attempt, including the eight that stopped at this step.

| Attempts in order of launch | What happened |
|---|---|
| 1, 2, 3, 5, 6 | The media players appeared, but the display service (KombiSync) never registered. |
| 4 and 8 | Both dials appeared after 337.2 s and 353.5 s respectively. Each run confirmed 28 heartbeat pairs in both directions. |
| 7, 9, 10 | The display service responded, but the MMI never listed any media players. |

All eight failed attempts returned station lists, tuners and sources. A readiness check based on the station list alone would have passed all eight.

Attempts 4 and 8 passed the functional check. The longest gaps between forwarded P3853 display updates were 1.3 s and 1.9 s. When I counted only updates with an explicit acknowledgement, the gaps grew to 6.0 s and 4.9 s, over the 4 s limit. Preparation also took 294.8 s and 312.2 s against a 60 s limit. Neither run met both timing targets.

These are timings on one emulated bench. The 139 starts in the [cluster-only test](#cluster) skipped the MMI preparation step.

## Speed

| Measure | Result | Goal |
|---|---|---|
| Average images presented, pure emulation, 32 minutes | 4.0 per second | 5 or more |
| Worst 10 seconds of that run | 2.2 per second | 5 or more |
| Acknowledgement, median of 5 commands | 455 ms | |
| First needle movement, median of 5 commands | 992 ms | |
| Correct reading, median of 5 commands | 7,523 ms | Under 500 ms |

Later tests with KVM on a PC with an RTX 5090 presented between 41.8 and 47.9 images per second. This is not the frame rate a driver would see. In the fastest run the picture changed only 47 times in 54 seconds, and the longest pause was 950 ms. The best 10 second window reached 58 per second with no change in the picture at all.

Moving the rasteriser to CUDA cut the replay of recorded scenes from 33 to 46 ms per frame to about 2 ms. Across 3.6 million memory page comparisons there were no differences. Live runs did show a few wrong pixels, so the CPU version remains the default.

### Do the digits and needles agree at the same time?

At the 280 km/h step, the P4398 run showed **280** after 1.13 seconds. Both needles reached their final positions at 8.02 seconds. The digital reading came first in all 14 steps across the two runs.

I sent seven independent speed and rpm pairs to the cluster in Classic view, 40 seconds apart. These are simulated inputs, including the ends of both scales and a return to zero. I changed the MMI interface between runs and kept the P3853 services and SW0088 cluster software.

The first time in each cell is when the new digits appear. The second is when both needles settle. I measured both from the command to the publication of the image on the host. These timings apply only to this emulator.

| km/h | rpm | P4398 (s) | P3853 (s) | Whole movement readable in both? |
|---:|---:|---:|---:|:---:|
| 20 | 1,000 | 1.40 → 7.86 | 2.64 → 9.03 | No |
| 80 | 1,500 | 1.33 → 8.26 | 1.54 → 8.00 | Yes |
| 130 | 3,000 | 2.36 → 8.50 | 1.70 → 7.68 | No |
| 200 | 4,000 | 2.02 → 8.56 | 1.73 → 7.83 | No |
| 240 | 5,000 | 1.36 → 8.26 | 1.29 → 7.94 | Yes |
| 280 | 8,000 | 1.13 → 8.02 | 2.02 → 8.02 | Yes |
| 0 | 0 | 1.89 → 7.72 | 1.29 → 8.16 | Yes |

**How I checked the readings.** I matched the digits against individual characters, then read the original 249 × 81 pixel rectangles by eye. I used the complete numbers from each run to check the other. The two methods agreed on all 14 changes. Both needles had to stay within 0.5° of their target angles through the end of the step. The shortest final stretch lasted 30.67 seconds.

**Why three rows say no.** In both runs I lost sight of a scale mark in one image on the way to 20, one on the way to 130 and two on the way to 200. I could verify the end positions in all seven rows and follow four movements throughout. The P4398 recording ended 34 ms after the final supervision request, with six of the seven expected writes recorded. That separate check failed.

The [14 measurements in CSV](classic-steps.csv) give both times in host microseconds. Subtract `digits_us` from `both_needles_us` to get the gap for a step. It ranged from 5.83 to 6.93 seconds. `stable_frames` counts presentations, including repeats. One run per interface is too little to rank their speed.

I also [paired the final images by step](#did-the-same-command-produce-the-same-image). All seven full 1920 × 720 images matched exactly. As a control, I paired each step with the next one in the same run. Both dials changed in all six pairs on each run.

## Check the measurements

You can check the menu counts and the gap between the speed digits and the needles from three CSV files. The original software and recordings are unnecessary for these calculations.

| File | One row per | Time reference |
|---|---|---|
| [Menu selections](menu-steps.csv) | Request sent, keyed by `attempt` and `step` | Host delays in µs from the request. The `elapsed_*` columns give cumulative virtual milliseconds during the animation. |
| [Prior intervals](menu-intervals.csv) | Same request, using the same two keys | Five individual virtual intervals in ms, oldest first, recorded before the request |
| [Classic dial readings](classic-steps.csv) | Instrument command, keyed by `interface` and `step` | Host delays in µs. [Subtract the digit time from the needle time](#do-the-digits-and-needles-agree-at-the-same-time). |

### Can the last five intervals predict a menu change?

I tried a rule from four earlier starts. Take the five intervals before the request. In each adjacent pair `(a, b)`, check whether `a` or `a + b` falls within 4–146 or 254–396 ms, inclusive. Predict that the animation will reach a window only if all four pairs qualify.

| Prediction | Reached a window | Missed both windows |
|---|---:|---:|
| Will reach a window | 19 | 1 |
| Will miss both windows | 5 | 2 |

In attempt 1, step 20, the previous intervals were 166, 161, 156, 165 and 170 ms. All four sums qualified. The actual samples came at 224 and 461 ms. The cluster still reported Audio after the trip computer image returned. Conversely, the first Audio selection in attempts 1 and 3 succeeded despite a prediction of failure.

Run this example from the repository root with Python 3.8 or later. Each output row gives the prediction (`True` means the rule expected a window), then how many changes reached a window and how many missed both. The second row therefore shows five wrong predictions and two right ones.

```sh
python3 - <<'PY'
import csv
from collections import Counter

def read_rows(name):
    with open("docs/" + name, encoding="utf-8", newline="") as stream:
        return {(r["attempt"], r["step"]): r for r in csv.DictReader(stream)}

def in_window(ms):
    return 4 <= ms <= 146 or 254 <= ms <= 396

steps = read_rows("menu-steps.csv")
intervals = read_rows("menu-intervals.csv")
assert steps.keys() == intervals.keys() and len(steps) == 27
counts = Counter()
for key, row in intervals.items():
    times = [int(row[f"prior_{i}_ms"]) for i in range(1, 6)]
    predicted = all(in_window(a) or in_window(a + b)
                    for a, b in zip(times, times[1:]))
    observed = steps[key]["window_seen"] == "yes"
    counts[predicted, observed] += 1
for predicted in (True, False):
    print(predicted, counts[predicted, True], counts[predicted, False])
PY
```

The two lines should read `True 19 1` and `False 5 2`. These 27 requests came from three sessions. Twenty came from one session, so I would not use this rule to decide when to send a command.

## Choose a frame comparison

| Question | Tool option and example |
|---|---|
| Did anything visible change? | [Count consecutive pairs](#try-the-frame-counter-check) and restrict the area with `--box` |
| Did the same command give the same picture? | [Pair files by name](#did-the-same-command-produce-the-same-image) or [locate recurring differences](#do-the-same-pixels-differ-in-every-pair) |
| Do two recordings show the same state at different times? | [Match a title or timer](#how-can-i-compare-recordings-that-start-at-different-times) with `--match-box` |
| Did one part of the screen change first? | Compare [two areas in frames](#which-area-changed-first) or [use capture times](#how-much-time-passed-between-changes) |
| When was a picture visible? | [Find a reference](#when-does-a-recording-match-a-reference-frame), [count its returns](#when-does-the-same-screen-come-back) or [look for new matches to a source](#which-pixels-match-a-source-for-the-first-time) |

### Try the frame counter check

From the repository root, run `python3 tools/generate_frames.py samples` once. The [generator](../tools/generate_frames.py) uses the Python standard library. It creates a new directory and stops if the name already exists. If you ran the [README example](../README.md#try-a-pixel-check), reuse those files.

There are five PNGs per folder. Load one folder at a time in filename order, from `000.png` to `004.png`, and compare decoded pixels in consecutive pairs.

The square starts on the left, stays there for two frames, moves to the right for two frames and returns to the left. Only the second and fourth pairs change visibly.

| Folder | Raster | Whole image changes | Visible changes |
|---|---|---|---|
| `alt` | 1440 × 540 | 2 of 4 | 2 of 4 |
| `visible` | 1920 × 720 | 2 of 4 | 2 of 4 |
| `transport` | 1920 × 722 | 4 of 4 | 2 of 4 |

In `transport`, the bottom two rows alternate colour on every frame. They stand in for the two control lines on this particular bench. Compare the first 720 rows with `visible` and every corresponding pixel should match. The rows contain no valid control data. This test measures change counts only. Timing and CarPlay support remain separate questions.

The [counter](../tools/count_changes.py) needs Python and Pillow. The examples below use [uv](https://docs.astral.sh/uv/) to supply Pillow. The first run may download it. If you already have Pillow installed, replace `uv run --with pillow` with `python3`.

```sh
uv run --with pillow tools/count_changes.py samples/transport
uv run --with pillow tools/count_changes.py --box 0 0 1920 720 samples/transport
```

The counter reads one directory in filename order or individual PNGs in the order supplied. Use zero-padded names and a fixed resolution. It counts any difference in decoded 8-bit RGB after compositing over black. The box takes left, top, right and bottom coordinates, excluding the right and bottom edges. A clock, cursor or compression artefact can change a pixel. Pick the area that answers your question.

To ignore one level of rounding in each channel, add `--tolerance 1`. A pixel counts once if any channel changes by **more than** the threshold (0–255, default 0). The [USB player comparison](firmware.md#the-p4398-player-on-an-a3-cluster) shows how much this changes a title count.

### Did the same command produce the same image?

Use two distinct directories, one per recording. Save one PNG per command and give corresponding images the same name in both directories. With names starting at `000.png`, the fifth sample is `004.png`. Use `--pair-by-name` to keep every step, including a return to a previous speed. The [sample folders](#try-the-frame-counter-check) already use matching names.

```sh
uv run --with pillow tools/count_changes.py --pair-by-name \
  --box 0 0 1920 720 samples/visible samples/transport
```

The counter reports `Changed pairs: 0 of 5` for the visible area. The two extra rows in `transport` fall outside the box. For a whole-frame comparison, omit `--box` and use the same resolution on both sides.

Names must match exactly, including case. One missing PNG stops the comparison. The counter prints pair numbers in filename order. It reads no timestamps in this mode. If the names are just frame numbers from separate clocks, [match a visible state instead](#how-can-i-compare-recordings-that-start-at-different-times).

For the [two instrument runs with recorded commands](#did-the-cluster-run-for-two-hours), I kept one 1920 × 720 image per confirmed command in the compact view. I compared the rev counter on the left with its counterpart in the other run and did the same for the speedometer on the right.

The next command needs **your own recordings**. Replace `first-run` and `second-run` with folders of 1920 × 720 PNGs that share the same filenames.

```sh
uv run --with pillow tools/count_changes.py --pair-by-name \
  --box 160 347 482 665 --box 1438 347 1760 665 \
  first-run second-run
```

With the P4398 and P3853 interfaces, the result was `Changed pairs: 0 of 8` across both dials. The eight matches included two zero readings and speeds up to 130 km/h. Each dial covers 102,396 pixels. These are individual samples. I didn’t compare the motion between them.

Without the boxes, all eight pairs differed at the [same 458 positions](#do-the-same-pixels-differ-in-every-pair). In these recordings P4398 showed a crossed-out speaker and P3853 showed a musical note. I also saw both icons with P4398 alone.

As a check, I paired each image with the **next** command within each run. Six of seven pairs changed in both runs. The only match was the repeated zero reading. Here are three examples.

| Simulated change | Left dial, changed pixels | Right dial, changed pixels |
|---|---:|---:|
| 0 to 72 km/h at 0 rpm | 414 | 5,177 |
| 0 to 2,200 rpm at 72 km/h | 2,716 | 0 |
| 118 to 120 km/h at 3,300 rpm | 0 | 4,321 |

Only the `READY` label disappeared on the left in the first row. The needle stayed at zero. A count for the whole dial includes the text inside it.

### Do the same pixels differ in every pair?

Equal counts can hide a moving difference. Try this with the [sample folders](#try-the-frame-counter-check).

```sh
uv run --with pillow tools/count_changes.py --pair-by-name --locate \
  --box 300 240 1200 300 samples/alt samples/visible
```

Each of the five pairs differs at **576 pixels**. The box contains the small recording's marker on the left or the right. The larger recording's marker sits below the box. Across the five pairs, the differences move between two separate squares.

```text
Different in every pair: 0 pixels
Different in at least one pair: 1152 pixels (--box 348 258 1092 282)
```

The first count includes only positions that differ every time. The second counts each position once, even if it differs repeatedly. The rectangle uses the original image coordinates and can include unchanged pixels. Copy it into another comparison to inspect the area. With two boxes each gets its own summary. Both counts respect `--tolerance`.

On the eight matched commands, both counts were **458**, with the same bounds, `--box 922 93 959 133`. The two counts together establish that the differing positions stayed fixed. The colours at those positions can still vary.

I then ran three sessions on one boot with the same 17 P4398 interface files and P3853 services. The first showed a musical note. The other two showed a crossed-out speaker. For each of the five commands, the final image in the second session matched the one in the third exactly. Compared with the first session, the same 458 positions differed in every pair. The icon alone cannot identify the firmware. I didn’t measure audio output.

The third session had a 2.534 s gap between presentations before the first command. It failed the 2.5 s continuity check, so I stopped the four-run speed comparison after three runs.

### How can I compare recordings that start at different times?

In two bench recordings the track *Moon* reached 0:01 at different frame numbers. The player matched exactly. A muted speaker in one header and a music note in the other accounted for all **458 changed pixels** on the full display.

Use `--match-box` to identify a state by exact pixels. Then use `--box` to check a different area. The two directories can contain different numbers of PNGs. Try it with the [sample folders](#try-the-frame-counter-check).

```sh
uv run --with pillow tools/count_changes.py --match-box 464 344 496 376 --box 1424 344 1456 376 samples/visible samples/transport
```

The left box identifies two states, a square or an empty space. The right box matches in **2 of 2** states. Each directory has five frames. Repeated images count once per state.

For the [P4398 player](firmware.md#the-p4398-player-on-an-a3-cluster) I used two match boxes, the title and the timer. Both must match. This example compares the progress bar on local 1920 × 720 captures. Replace `run-a` and `run-b` with your own capture folders.

```sh
uv run --with pillow tools/count_changes.py \
  --match-box 725 240 1110 302 --match-box 970 508 1182 558 \
  --box 726 560 1195 579 run-a run-b
```

I compared 65 and 76 verified player captures from two runs of the P4398 interface with P3853 services. They shared 62 title and timer combinations across ten tracks. For **61**, each recording had a single bar image and both sides agreed. The remaining combination had multiple bar images with only a partial overlap. The counter keeps that case separate. Across all 61 single matches the same 458 header pixels differed.

- **Only A or B** counts states missing from the other recording.
- **Multiple views** means at least one recording has different images for the same state. The sets can be identical, overlap partly or have no image in common.
- Omit `--box` to check the whole image at the same resolution. With different frame sizes, specify a rectangle that fits both. Keep a fixed resolution within each folder.

This mode compares exact RGB after compositing over black. It ignores order, duration and filenames. It cannot measure delay or read the text. Leave out `--source` and `--tolerance`.

### Which area changed first?

To compare a gauge with a map, start with a still frame before the view changes. Use two fixed rectangles in the same sequence of PNGs. The first `--box` is A and the second is B. Keep clocks and unrelated labels outside both boxes.

Try this on the [sample sequence](#try-the-frame-counter-check). A covers the two extra rows. B covers the square’s destination.

```sh
uv run --with pillow tools/count_changes.py --box 0 720 1920 722 --box 1424 344 1456 376 samples/transport
```

A changes in all four pairs. B first changes one frame later and changes in two pairs overall. The counter reports **+1 frame** for B minus A. Swap the boxes for **−1 frame**. Zero means both first changed in the same pair. If either area stays still, the offset is unavailable.

In two bench runs I compared ten snapshots of the dials. At the first speed change, 414 pixels also changed near the rev counter. The `READY` label had disappeared while the needle stayed at zero. Excluding that label gave the same counts in both runs. The speedometer alone changed in six pairs, the rev counter alone in two and both in one.

The offset counts input frames. In a clip with dropped frames or uneven sampling, use the original timestamps to measure elapsed time. A blur or a fade can change pixels before the new map is readable.

### How much time passed between changes?

If you have the capture times, pass `--frame-times` with a UTF-8 CSV. Use the header below and one row per PNG. Match the filename, including case, in the same order as the images. Give strictly increasing times in microseconds on a single clock. Each time is a nonnegative integer of up to 20 digits. The first can be zero. The counter subtracts it before printing times.

Try these example times with the five [sample frames](#try-the-frame-counter-check). Save the following as `times.csv`.

```csv
file,time_us
000.png,1000000
001.png,1040000
002.png,1140000
003.png,1180000
004.png,1260000
```

```sh
uv run --with pillow tools/count_changes.py --frame-times times.csv \
  --box 0 720 1920 722 --box 1424 344 1456 376 samples/transport
```

A first changes at frame 2, B at frame 3. The first offset is **+100,000 µs** (100 ms). Both last change at frame 5, so the last offset is zero. Frame numbers in the output start at 1. The files in this example start at `000.png`.

For one region, supply one `--box` or leave it out for the whole frame. The counter reports the longest span of adjacent pairs without a counted change. The span ends at the last matching sample. When another change follows, the counter also measures to that first different sample. For one [return to USB](firmware.md#why-does-the-usb-timer-start-at-010), I saw the same list in 28 frames spanning 9.37 s. The next frame was different at 9.77 s from the start of the list.

The largest gap tells you how far apart two samples were. Changes can happen between them. With `--tolerance`, small differences can accumulate across pairs. Use the original capture times, since export and file modification times can change. Leave out `--source` and `--match-box` for this check.

### When does a recording match a reference frame?

Use `--find-frame` with a reference PNG and a recording. This example uses the [sample images](#try-the-frame-counter-check) and [times.csv](#how-much-time-passed-between-changes) above. The box leaves out the two extra rows in the reference.

```sh
uv run --with pillow tools/count_changes.py --find-frame samples/transport/002.png \
  --box 0 0 1920 720 --frame-times times.csv samples/visible
```

```text
Matching frames: 2 of 5. Matching runs: 1.
Previous sample: frame 2 (+40000 us).
First match: frame 3 (+140000 us). Last match in that run: frame 4 (+180000 us).
```

The preceding sample still differed at 40 ms. The first match at 140 ms tells you when the recording caught it. With `000.png` as the reference, the first two frames and the last frame match. The counter reports two runs and no previous sample.

Use the whole image for matching resolutions or one shared `--box` for a smaller area. Every pixel counts, including black. With `--tolerance 1`, each colour channel may differ by one level from the fixed reference. Without a CSV the output gives frame numbers only. Time offsets start at the first sample. For the [Audio measurement](#how-long-after-the-audio-reply-did-the-radio-appear), I also subtracted the time from the first sample to the menu request.

### When does the same screen come back?

Add `--runs-csv` to `--find-frame` for one row per group of consecutive matches. This example uses the [five sample images](#try-the-frame-counter-check) and [times.csv](#how-much-time-passed-between-changes).

```sh
uv run --with pillow tools/count_changes.py --find-frame samples/visible/000.png \
  --runs-csv --frame-times times.csv samples/visible
```

```csv
first_frame,last_frame,samples,previous_us,first_us,last_us,next_us
1,2,2,,0,40000,140000
5,5,1,180000,260000,260000,
```

The first two samples match the reference. At 140 and 180 ms the square is on the other side. At 260 ms it is back. That puts the return within an 80 ms window. A single matching sample cannot tell you how long the square stayed there.

Frame numbers start at 1. Both ends of a run count. Times are in microseconds from the first sample. `previous_us` and `next_us` give the neighbouring samples that differ. A blank means there is no sample on that side. Without `--frame-times` the CSV has only the first three columns. If nothing matches you get just the header.

### Which pixels match a source for the first time?

Use three PNGs at the same resolution. Take a source image, a display capture from before the change and one from after it. The counter ignores black source pixels, then checks each remaining position. A new match needs the exact source colour in the second capture and a different colour in the first. Pixels that already matched count separately.

Try the [sample sequence](#try-the-frame-counter-check) above. Keep the two captures fixed and swap the source.

```sh
uv run --with pillow tools/count_changes.py --source samples/visible/003.png samples/visible/001.png samples/visible/002.png
uv run --with pillow tools/count_changes.py --source samples/visible/000.png samples/visible/001.png samples/visible/002.png
```

Both runs count 2,048 changed pixels. The first finds 2,048 new matches to the square on the right, including the background where the square used to be. The second finds zero new matches to the square on the left. Add `--box 1424 344 1456 376` to check only the new square. The counts become 1,024 and zero.

Use `--source` with exactly two display frames and without `--tolerance`. Shared graphics can match by coincidence. The [FM list check](firmware.md#two-fm-list-frames) also used timing and alternative sources.

### Did the album cover change?

Compare titles and artwork separately. In two P3853 USB captures, a track change altered **1,446 of 22,950** pixels in the centre screen title and **0 of 43,442** in the artwork area. As a cross-check, switching from USB to radio changed 31,093 of 50,600 pixels in a slightly larger area. Both USB tracks used the same placeholder.

The [music image in the gallery](media/music.webp) uses simulated phone artwork. In [an A3 8Y owner’s comparison on MMI 4398](https://community.spotify.com/forum/en/discussion/comment/7563610), Spotify 9.1.90.2269 artwork appeared on the centre display only with iOS 27.0.1. The owner saw the same problem with wired and wireless CarPlay, while SoundCloud showed covers on the cluster. An iPhone running iOS 26 also showed covers there in a later test. The report leaves the cause open. I have not reproduced it on the bench.

## Audi's own smartphone software

| Part | State | Evidence and limit |
|---|---|---|
| CarPlay service (`dio_manager`) | Starts | Ran for at least 119 seconds in the emulated centre unit, without a phone |
| iPhone accessory service (`iap2connectionmanager`) | Starts | Running with its local broker, no USB link to a phone |
| Android Auto service (`gal`) | Partial | Starts, then stops after 5 seconds waiting for one module |
| A second CarPlay picture for the cluster | Unknown | The P3853 configuration sends CarPlay to the centre display and has no `altScreen` setting |

On P4398, [`altScreen` is explicitly disabled](firmware.md#navigation-settings). The same file enables CarPlay route guidance for the cluster and head-up display.

## Simulated control units

Thirteen control units, including body, climate, lights and energy, run as one offline model and pass 219 of 219 checks. Only part of these signals has been shown on the original cluster.

## Phone and navigation

These tests combine the cluster with [LIVI](https://github.com/f-io/LIVI), an open source CarPlay and Android Auto head unit by Lasse Heitgres. LIVI is not included here. The [adapters](../bench/lab/livi) that connect it to the bench are. Of 20 scenarios, **10 pass, 7 are partial and 3 are blocked** because they need a real iPhone. The six rows below are examples. A session can meet the duration check and still lose the centre image.

| Scenario | State | Evidence and limit |
|---|---|---|
| Navigation with turns | Pass | 13 of 13 checks in six sessions, simulated map |
| Incoming call | Pass | Three calls, with music resuming afterwards |
| Climate, doors and lights | Pass | Simulated values read back correctly |
| 30 minutes with all three systems | Pass | 1,910 s of common run time. The centre picture was lost for the last 1,022 s |
| Day and night | Partial | The model changes, the cluster theme does not |
| CarPlay from a real iPhone | Blocked | No image received |
