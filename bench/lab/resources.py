"""Linux bench telemetry. CPU 100% is one logical CPU. host_us uses CLOCK_MONOTONIC.

resources.jsonl has one row per pass. Thread CPU and run-queue wait are deltas
since the previous pass, null until two consecutive readings share an identity.
The deadline is the first outstanding tick. Missed ticks are never replayed.
resources.json aggregates only those measured intervals, including idle ones.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
from subprocess import TimeoutExpired
from threading import Event
import time
from typing import NamedTuple


_PERIOD_NS = 1_000_000_000
_QEMU = {"qemu-system-x86_64", "qemu-system-arm", "qemu-system-aarch64"}
_GONE = (FileNotFoundError, ProcessLookupError, PermissionError)


class _Thread(NamedTuple):
    name: str
    state: str
    cpu: int
    wait: int


class _Process(NamedTuple):
    exe: str
    rss: int
    swap: int | None
    threads: dict[tuple[int, int], _Thread]


@contextmanager
def _directory(name, parent=None):
    # Pin the procfs directory so an exit cannot redirect reads to a reused ID.
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _read(directory, name):
    with os.fdopen(os.open(name, os.O_RDONLY, dir_fd=directory), "rb") as stream:
        return stream.read()


def _stat(directory):
    # comm can contain spaces, newlines and closing parentheses.
    prefix, _, tail = _read(directory, "stat").rpartition(b") ")
    fields = tail.split()
    return (prefix.partition(b"(")[2].decode(errors="replace"), fields[0].decode(),
            int(fields[1]), int(fields[19]))  # state, PPID, starttime in ticks


def _kib(data, *keys):
    values = {}
    for line in data.splitlines():
        key, _, value = line.partition(b":")
        if key in keys:
            values[key] = int(value.split()[0])
    return [values.get(key) for key in keys]


def _threads(process):
    with _directory("task", process) as tasks:
        for tid in sorted(os.listdir(tasks), key=int):
            try:
                with _directory(tid, tasks) as task:
                    name, state, _, start = _stat(task)
                    cpu, wait, _ = map(int, _read(task, "schedstat").split())
                yield (int(tid), start), _Thread(name, state, cpu, wait)
            except _GONE:
                continue


def _bench_exe(proc, root):
    if os.path.samestat(root, os.stat("cwd", dir_fd=proc)):
        exe = os.path.basename(os.readlink("exe", dir_fd=proc))
        if exe in _QEMU:
            return exe
    return None


def _processes(root):
    # Each runner thread has its own list of direct children. Never scan /proc.
    for owner in Path("/proc/self/task").iterdir():
        children = owner / "children"
        try:
            candidates = children.read_bytes().split()
        except _GONE:
            continue
        for pid in candidates:
            try:
                with _directory(b"/proc/" + pid) as proc:
                    if pid not in children.read_bytes().split():
                        continue
                    exe = _bench_exe(proc, root)
                    if exe is None:
                        continue
                    _, state, parent, start = _stat(proc)
                    if parent != os.getpid() or state in ("X", "Z"):
                        continue
                    rss, swap = _kib(_read(proc, "status"), b"VmRSS", b"VmSwap")
                    threads = dict(_threads(proc))
                    if rss is not None and threads and exe == _bench_exe(proc, root):
                        yield (int(pid), start), _Process(exe, rss, swap, threads)
            except _GONE:
                continue


def _usage(**identity):
    return dict(identity, samples=0, measured_ns=0, cpu_ns=0, wait_ns=0, cpu_pct=None)


def _add(total, elapsed, cpu, wait):
    total["measured_ns"] += elapsed
    total["cpu_ns"] += cpu
    total["wait_ns"] += wait
    total["cpu_pct"] = round(100 * total["cpu_ns"] / total["measured_ns"], 3)
    return round(100 * cpu / elapsed, 3)


def _process(key, current, previous, total, elapsed):
    pid, start = key
    exe, rss, swap, threads = current
    total["samples"] += 1
    total["peak_rss_kib"] = max(total["peak_rss_kib"], rss)
    if swap is not None:
        total["peak_swap_kib"] = max(total.get("peak_swap_kib", 0), swap)
    row = dict(pid=pid, start_ticks=start, exe=exe, rss_kib=rss, swap_kib=swap,
               cpu_pct=None, wait_ns=None, threads=[])
    gone = sorted(previous.keys() - threads.keys())
    if gone:
        row["gone_threads"] = [dict(tid=tid, start_ticks=birth) for tid, birth in gone]
    cpu_sum = wait_sum = 0
    measured = False
    for identity, (name, state, cpu, wait) in threads.items():
        tid, birth = identity
        stats = total["threads"].setdefault(identity, _usage(tid=tid, start_ticks=birth, name=name))
        stats["samples"] += 1
        item = dict(tid=tid, start_ticks=birth, name=name, state=state, cpu_pct=None, wait_ns=None)
        old = previous.get(identity)
        if old and elapsed > 0 and cpu >= old.cpu and wait >= old.wait:
            delta_cpu, delta_wait = cpu - old.cpu, wait - old.wait
            item["cpu_pct"] = _add(stats, elapsed, delta_cpu, delta_wait)
            item["wait_ns"] = delta_wait
            cpu_sum += delta_cpu
            wait_sum += delta_wait
            measured = True
        row["threads"].append(item)
    if measured:
        row["cpu_pct"] = _add(total, elapsed, cpu_sum, wait_sum)
        row["wait_ns"] = wait_sum
    return row


class _Sampler:
    def __init__(self, output, root, log):
        self.output = output
        self.root = root.stat()
        self.log = log
        self.last = 0
        self.previous = {}
        self.totals = {}
        self.summary = dict(samples=0, period_us=_PERIOD_NS // 1000, missed=0, max_late_us=0,
                            max_sample_us=0, sampler_cpu_ns=0, peak_rss_kib=0)

    def sample(self, event):
        cpu_start = time.thread_time_ns()
        now = time.monotonic_ns()
        utc = datetime.now(timezone.utc).isoformat()
        summary = self.summary
        if event == "start":
            summary.update(start_us=now // 1000, start_utc=utc)
            self.deadline = now + _PERIOD_NS
        deadline = self.deadline if event == "sample" or now >= self.deadline else None
        late = max(0, now - self.deadline)
        missed = late // _PERIOD_NS
        if deadline is not None:
            self.deadline += (1 + missed) * _PERIOD_NS
            if event == "close":
                missed += 1  # No scheduled sample was taken for this tick.
        memory, free, swap = _kib(Path("/proc/meminfo").read_bytes(),
                                  b"MemAvailable", b"SwapFree", b"SwapTotal")
        host = dict(mem_available_kib=memory, swap_free_kib=free,
                    disk_free_bytes=shutil.disk_usage(self.output).free)
        for key, value in host.items():
            if value is not None:
                summary["min_" + key] = min(summary.get("min_" + key, value), value)
        if swap is not None and free is not None:
            host["swap_used_kib"] = swap - free
            summary["peak_swap_used_kib"] = max(summary.get("peak_swap_used_kib", 0), swap - free)
        current = dict(_processes(self.root))
        rows = []
        for key, data in current.items():
            total = self.totals.setdefault(key, _usage(pid=key[0], start_ticks=key[1], exe=data.exe,
                                                      first_us=now // 1000, peak_rss_kib=0, threads={}))
            total["last_us"] = now // 1000
            old = self.previous.get(key)
            rows.append(_process(key, data, old.threads if old else {}, total, now - self.last))
        gone = sorted(self.previous.keys() - current.keys())
        rss = sum(row["rss_kib"] for row in rows)
        record = dict(event=event, host_us=now // 1000, utc=utc,
                      deadline_us=deadline // 1000 if deadline is not None else None,
                      late_us=late // 1000, missed=missed, **host, swap_total_kib=swap, rss_kib=rss,
                      processes=rows, gone=[dict(pid=pid, start_ticks=start) for pid, start in gone])
        self.log.write(json.dumps(record, separators=(",", ":")) + "\n")
        summary["samples"] += 1
        summary["missed"] += record["missed"]
        summary["max_late_us"] = max(summary["max_late_us"], record["late_us"])
        summary["max_sample_us"] = max(summary["max_sample_us"], (time.monotonic_ns() - now) // 1000)
        summary["sampler_cpu_ns"] += time.thread_time_ns() - cpu_start
        summary["peak_rss_kib"] = max(summary["peak_rss_kib"], rss)
        summary.update(end_us=now // 1000, end_utc=utc)
        self.previous = current
        self.last = now

    def run(self, stop):
        while not stop.wait((self.deadline - time.monotonic_ns()) / 1e9):
            self.sample("sample")

    def finish(self, result):
        self.sample("close")
        for key, total in self.totals.items():
            total["present_at_close"] = key in self.previous
            total["threads"] = list(total["threads"].values())
        processes = list(self.totals.values())
        self.summary.update(result=result, processes=processes,
                            cpu_ns=sum(p["cpu_ns"] for p in processes),
                            wait_ns=sum(p["wait_ns"] for p in processes))
        with _private(self.output / "resources.json") as stream:
            stream.write(json.dumps(self.summary, indent=2) + "\n")


def _private(path):
    return open(path, "x", buffering=1, encoding="utf-8",
                opener=lambda name, flags: os.open(name, flags, 0o600))


@contextmanager
def monitor(output: Path, root: Path):
    """Record only direct QEMU children running in the experiment's VM directory."""
    with _private(output / "resources.jsonl") as log, ThreadPoolExecutor(1, "lab-resources") as pool:
        sampler = _Sampler(output, root, log)
        sampler.sample("start")
        stop = Event()
        worker = pool.submit(sampler.run, stop)
        result = "closed"
        failure = None
        try:
            yield
        except BaseException as exc:
            failure = exc
            result = "timeout" if isinstance(exc, (TimeoutError, TimeoutExpired)) else "error"
            raise
        finally:
            stop.set()
            try:
                worker.result()
                sampler.finish(result)
            except Exception as exc:
                if failure is None:
                    raise
                failure.add_note(f"Resource monitor failed: {type(exc).__name__}")
