# Dead ends

A reply, a matching image and a higher frame count can each make a failed experiment look successful. These results from my bench, an emulated A3 8Y cluster on SW0088, explain what I check before counting a change.

| A tempting shortcut | What to check instead |
|---|---|
| Count an accepted request as a menu change | Compare [both status readings and the image](#success-codes-without-a-visible-change) |
| Send a command when recent timing looks favourable | Check [when the new animation actually sampled](#predicting-a-menu-change-from-the-previous-five-intervals) |
| Time the needle by watching the digital speed | Measure [the final angle of both needles](#reading-numbers-instead-of-needles) |
| Count every display refresh as a new picture | [Compare visible pixels](#a-faster-gpu-that-did-not-help) |

## A visible picture from the wrong source

An early graphics replay coloured 343,327 pixels while the emulated display stayed black for 1,599 refreshes. I now [read the display plane](how-it-works.md#how-a-frame-is-verified) before counting an image as cluster output.

## Success codes without a visible change

The centre unit answered “created” to two menu requests while the cluster stayed on the same page. In a [later series of 27 selections](results.md#can-the-trip-computer-return-while-the-cluster-still-reports-audio), I also saw the opposite problem twice. The trip computer image returned while the cluster still reported Audio. I now compare the serial messages, both units’ state and the pixels for the same selection.

## Predicting a menu change from the previous five intervals

A rule based on the five animation intervals before a command fit four earlier starts. On the next set of recordings it would have rejected five changes that reached the target window and accepted one that missed it. The first Audio request in two sessions would have been lost. [Recalculate the counts](results.md#can-the-last-five-intervals-predict-a-menu-change) with the public CSV files.

## Turning off a timer to go faster

With the HPET timer disabled, only 3 of 8 starts passed the second boot stage. The order in which the CPUs came up decided the result. With the timer on, 8 of 8 passed.

## Delaying the serial link

Holding back the serial bridge for 40 seconds was meant to let the cluster finish starting. It left 73 connection attempts without an answer. The dials kept rendering normally, which hid the problem.

## An event that arrived too early

In some runs the cluster software stayed in its waiting state for good. The bench had sent the first event before the driver was ready to receive it. The original watchdog was left on, because hiding the symptom would have made the cause harder to find.

## Reading numbers instead of needles

In [14 Classic readings](results.md#do-the-digits-and-needles-agree-at-the-same-time), both needles settled 5.83 to 6.93 seconds after the digital speed changed. I now check the digits and each needle separately. A [missing READY label](results.md#which-area-changed-first) can also change the pixels around a stationary needle.

## A faster GPU that did not help

Keeping the graphics card at a high clock cut drawing time by about 41%. Displayed frames went up by only 0.5 per second. Drawing was not the bottleneck in that run, and the pauses are still unexplained. In a separate [KVM test](results.md#speed), the fastest ten seconds reached 58 presentations per second without a single change in the picture. [Try counting visible changes](results.md#try-the-frame-counter-check) on five sample frames.

## A perfect replay, then wrong pixels

The CUDA rasteriser matched the CPU version in every recorded scene. In a live run it differed in 5,474 pixels over 54 memory pages. Recorded scenes were not enough to make it the default.

## A verifier that accepted bad timing

One check accepted a needle movement that had ended 152 ms before the matching picture was taken. Removing samples on purpose exposed it. I use incomplete data as a negative control when checking timing.

[Read the results](results.md) · [See the bench layout](how-it-works.md) · [Back to the project](../README.md)
