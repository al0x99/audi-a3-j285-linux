# Dead ends

These attempts failed, or looked successful for the wrong reason. They saved more time than most of the successful ones.

## A visible picture from the wrong source

An early graphics replay coloured 343,327 pixels while the emulated display stayed black for 1,599 refreshes. The replay worked, the display did not. Since then, only pixels read from the display plane count as cluster output.

## Success codes without a visible change

The centre unit answered "created" to a menu request twice, and the cluster did not move. A response proves that one side accepted the request. The test now needs three confirmations: both sides of the serial link and the pixels.

## Turning off a timer to go faster

With the HPET timer disabled, only 3 of 8 starts passed the second boot stage. The order in which the CPUs came up decided the result. With the timer on, 8 of 8 passed.

## Delaying the serial link

Holding back the serial bridge for 40 seconds was meant to let the cluster finish starting. It left 73 connection attempts without an answer. The dials kept rendering normally, which hid the problem.

## An event that arrived too early

In some runs the cluster software stayed in its waiting state for good. The bench had sent the first event before the driver was ready to receive it. The original watchdog was left on, because hiding the symptom would have made the cause harder to find.

## Reading numbers instead of needles

The digital speed changes before the needle arrives. A test that reads the digits reports a response that is several seconds too fast. Needle angles are now measured separately.

## A faster GPU that did not help

Keeping the graphics card at a high clock cut drawing time by about 41%. Displayed frames went up by only 0.5 per second. Drawing was not the bottleneck in that run, and the pauses are still unexplained.

## A perfect replay, then wrong pixels

The CUDA rasteriser matched the CPU version in every recorded scene. In a live run it differed in 5,474 pixels over 54 memory pages. Recorded scenes were not enough to make it the default.

## A verifier that accepted bad timing

One check accepted a needle movement that had ended 152 ms before the matching picture was taken. Removing samples on purpose exposed it. Every check now has negative tests that must fail.
