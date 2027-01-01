"""Bound original display routines by instructions, not by the scheduling of this host.

The transferred compositor stops a routine after 100 ms of wall time. A pause of the
whole VM (L9864, 2.3 s) then ends a session although the routine itself was correct.
The instruction limit is unchanged and still ends a routine that does not return.
"""
import time

import bench  # noqa: F401  puts source/tools on the path
import mmi_j285_fpk as fpk
from unicorn import UC_QUERY_TIMEOUT, UcError

INSTRUCTIONS = 100_000
GUARD_US = 10_000_000


def execute(cpu, address, end, pc):
    start, thread = time.monotonic_ns(), time.thread_time_ns()
    try:
        cpu.emu_start(address, end, timeout=GUARD_US, count=INSTRUCTIONS)
    except UcError as error:
        raise ValueError(f"Display routine {address:#x} stopped at {cpu.reg_read(pc):#x}") from error
    actual = cpu.reg_read(pc)
    if actual != end:
        raise ValueError(
            f"Display routine {address:#x} did not finish, pc={actual:#x} start_us={start // 1000} "
            f"wall_us={(time.monotonic_ns() - start) // 1000} thread_us={(time.thread_time_ns() - thread) // 1000} "
            f"timer={cpu.query(UC_QUERY_TIMEOUT)}")


fpk.execute = execute
