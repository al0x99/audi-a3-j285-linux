# Results

State of the bench on 29 December 2026. Of 60 goals, **10 pass, 30 are partial, 8 fail and 12 are untested**. A pass covers only what the row says.

## Cluster

| Goal | State | Evidence and limit |
|---|---|---|
| Firmware start | Pass | 8 of 8 starts with the HPET timer on, 3 of 8 with it off |
| Full image on the display plane | Pass | Dials, scales and memory checks |
| Speed and engine speed | Pass | Five changes confirmed in the displayed frames |
| 30 minutes without a stop | Pass | 7,650 of 7,650 frames verified over 1,901 s, no GPU reset |
| Date, time and language | Pass | Nine independent readings match to the minute |
| Gears while driving | Partial | D3, D4 and back to D3, 492 of 493 frames agree |
| Range | Partial | 257, 84 and 257 km shown. The values were imposed, not computed from fuel use |
| Steering wheel buttons | Partial | VIEW resizes the dials. Up, down and OK reach the software without a visible effect on the tested page |
| Oil temperature on the display | Fail | The value reaches the software, but the page that shows it was not found |
| Ten complete cold starts in a row | Untested | |
| Two hours without a stop | Untested | The longest verified cluster run is about 32 minutes |

## Cluster and centre screen together

| Goal | State | Evidence and limit |
|---|---|---|
| Two way link | Pass | 65 and 84 heartbeat pairs in two runs |
| Music and radio on the cluster | Pass | Two USB titles. Three simulated FM stations with zero differences over 206,976 pixels each |
| Both displays respond together | Pass | Three track changes while both needles moved, in one session |
| Switching between menus | Partial | 5 of 6 returns to the dials were exact. The first switch to Audio sometimes fails |

## Speed

| Measure | Result | Goal |
|---|---|---|
| Average frame rate, pure emulation, 32 minutes | 4.0 per second | 5 or more |
| Worst 10 seconds of that run | 2.2 per second | 5 or more |
| First needle movement, median of 5 commands | 992 ms | |
| Correct reading, median of 5 commands | 7,523 ms | Under 500 ms |

Later tests with KVM on a PC with an RTX 5090 displayed between 41.8 and 47.9 frames per second, counting repeated images. In a 60 second run there were still 43 to 55 pauses above 100 ms.

Moving the rasteriser to CUDA cut the replay of recorded scenes from 33 to 46 ms per frame to about 2 ms. Across 3.6 million memory page comparisons there were no differences. Live runs did show a few wrong pixels, so the CPU version remains the default.

## Phone and navigation

These tests combine the cluster with [LIVI](https://github.com/f-io/LIVI), an open source CarPlay and Android Auto head unit by Lasse Heitgres. No LIVI code is included here. Of 20 scenarios, **10 pass, 7 are partial and 3 are blocked** because they need a real iPhone.

| Scenario | State | Evidence and limit |
|---|---|---|
| Navigation with turns | Pass | 13 of 13 checks in six sessions, simulated map |
| Incoming call | Pass | Three calls, with music resuming afterwards |
| Climate, doors and lights | Pass | Simulated values read back correctly |
| 30 minutes with all three systems | Pass | 1,910 s of common run time. The centre picture was lost for the last 1,022 s |
| Day and night | Partial | The model changes, the cluster theme does not |
| CarPlay from a real iPhone | Blocked | No image received |
