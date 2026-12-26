#!/usr/bin/env python3
"""Runs a command on CPUs of its own, so several measurements can share a machine.

Each CPU is a slot: a lock file in the slot directory, held for as long as the
command runs. The least busy CPUs are claimed once the machine has the requested
memory available, and the command starts when they are idle: compilers started
in Mata's development shells stay off claimed CPUs, so builds move away. If
other processes keep them busy, other CPUs are tried. The command is pinned
(scripts/bench.py pins its workers within them), so concurrent measurements
never share a CPU, while the rest of the machine stays usable by others.

usage: cpu_slots.py [--cpus N] [--memory GB] -- COMMAND [ARGUMENT]...

The claimed CPUs are also in the environment, as ALB_CPUS (comma-separated).
Pure Python standard library, Linux only.
"""

import argparse
import fcntl
import os
import random
import subprocess
import sys
import time
from pathlib import Path


def cpu_times():
    """Busy and total jiffies per CPU, from /proc/stat."""
    times = {}
    for line in Path("/proc/stat").read_text().splitlines():
        name, *fields = line.split()
        if name.startswith("cpu") and name != "cpu":
            values = [int(v) for v in fields]
            idle = values[3] + values[4]  # idle + iowait
            times[int(name[3:])] = (sum(values) - idle, sum(values))
    return times


def busy_fractions(interval):
    before = cpu_times()
    time.sleep(interval)
    after = cpu_times()
    return {
        cpu: (after[cpu][0] - before[cpu][0]) / max(1, after[cpu][1] - before[cpu][1])
        for cpu in before.keys() & after.keys()
    }


def available_gb():
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) / 2**20
    raise RuntimeError("no MemAvailable in /proc/meminfo")


def claimed_gb(slot_dir):
    """Memory claimed by running commands, written into their CPUs' lock files. Counted in full even
    when partly allocated already, so concurrent admissions err on the safe side."""
    total = 0.0
    for path in slot_dir.glob("cpu*.lock"):
        fd = os.open(path, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            total += float(os.read(fd, 64).decode() or 0)  # held: its claim is live
        finally:
            os.close(fd)
    return total


def try_claim(slot_dir, cpus, count, busy):
    """Locks @count unclaimed CPUs, least busy first; returns {cpu: fd} or releases everything and returns None."""
    held = {}
    for cpu in sorted(cpus, key=lambda c: busy.get(c, 1.0)):
        if len(held) == count:
            break
        fd = os.open(slot_dir / f"cpu{cpu}.lock", os.O_RDWR | os.O_CREAT, 0o666)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            continue
        held[cpu] = fd
    if len(held) == count:
        return held
    release(held)
    return None


def release(held):
    for fd in held.values():
        os.close(fd)


def drained(held, busy, threshold, seconds):
    """Whether the claimed CPUs, last seen as @busy, get idle within @seconds."""
    deadline = time.monotonic() + seconds
    while any(busy.get(cpu, 1.0) > threshold for cpu in held):
        if time.monotonic() >= deadline:
            return False
        busy = busy_fractions(0.5)
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cpus", type=int, default=1, help="CPUs to claim [1]")
    parser.add_argument("--memory", type=float, default=0, help="GB of available memory to wait for [0]")
    parser.add_argument(
        "--reserve",
        type=int,
        default=1,
        help="lowest CPUs never claimed, left to the system and interactive use [1]",
    )
    parser.add_argument(
        "--busy",
        type=float,
        default=0.3,
        help="a CPU busier than this fraction is not idle enough to start on [0.3]",
    )
    parser.add_argument(
        "--drain",
        type=float,
        default=60,
        help="seconds to wait for claimed CPUs to get idle before trying others [60]",
    )
    parser.add_argument(
        "--slot-dir",
        type=Path,
        default=Path(os.environ.get("ALB_SLOT_DIR", "/tmp/alb-cpu-slots")),
        help="directory of the slot lock files, shared by everyone measuring on this machine [$ALB_SLOT_DIR or /tmp/alb-cpu-slots]",
    )
    parser.add_argument("command", nargs=argparse.REMAINDER, help="command to run, after --")
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("no command given")
    cpus = sorted(c for c in os.sched_getaffinity(0) if c >= args.reserve)
    if not 1 <= args.cpus <= len(cpus):
        parser.error(f"--cpus must be between 1 and the {len(cpus)} CPUs above --reserve")
    args.slot_dir.mkdir(mode=0o1777, parents=True, exist_ok=True)

    waiting_since = None
    while True:
        busy = busy_fractions(0.5)
        # One admission at a time, so two commands do not count the same free memory.
        admission = os.open(args.slot_dir / "admission.lock", os.O_RDWR | os.O_CREAT, 0o666)
        fcntl.flock(admission, fcntl.LOCK_EX)
        try:
            enough_memory = available_gb() - claimed_gb(args.slot_dir) >= args.memory
            held = try_claim(args.slot_dir, cpus, args.cpus, busy) if enough_memory else None
            if held:
                # The first CPU's lock file carries the claim; the others claim nothing.
                for i, fd in enumerate(held.values()):
                    os.ftruncate(fd, 0)
                    os.pwrite(fd, f"{args.memory if i == 0 else 0:g}".encode(), 0)
        finally:
            os.close(admission)
        if held and drained(held, busy, args.busy, 0):
            break
        if waiting_since is None:
            waiting_since = time.monotonic()
            reason = f"{args.cpus} idle CPUs" if enough_memory else f"{args.memory:g} GB of memory"
            print(f"cpu_slots: waiting for {reason}", file=sys.stderr, flush=True)
        if held:
            if drained(held, busy, args.busy, args.drain):
                break
            release(held)
        time.sleep(2 + random.random() * 3)
    claimed = sorted(held)
    if waiting_since is not None:
        print(
            f"cpu_slots: waited {time.monotonic() - waiting_since:.0f} s",
            file=sys.stderr,
            flush=True,
        )
    print(
        f"cpu_slots: running on CPUs {','.join(map(str, claimed))}",
        file=sys.stderr,
        flush=True,
    )
    # The child inherits the locks, so the CPUs stay claimed even if this process is killed first.
    child = subprocess.Popen(
        command,
        env={**os.environ, "ALB_CPUS": ",".join(map(str, claimed))},
        pass_fds=tuple(held.values()),
        preexec_fn=lambda: os.sched_setaffinity(0, claimed),
    )
    while True:
        try:
            sys.exit(child.wait())
        except KeyboardInterrupt:
            child.send_signal(2)


if __name__ == "__main__":
    main()
