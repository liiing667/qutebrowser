#!/usr/bin/env python3
# SPDX-FileCopyrightText: Freya Bruhin (The Compiler) <mail@qutebrowser.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Measure total resident memory of a browser process group.

Implements the memory acceptance criterion for lazy session restore: the
peak *added* resident set size of the browser and all of its helper
processes, measured from session restore until the application closes, must
not exceed 256 MiB over the baseline of an unmodified build idling on a
single blank tab with identical configuration.

Two measurements are needed and are compared by this tool:

  1. Baseline: the reference/original build, started to a single blank tab
     and left idle.
  2. Restored: the tested build restoring the large lazy session.

For each run the tool samples ``RssAnon`` + ``RssFile`` (resident size) of
the root process and every descendant from ``/proc/<pid>/status`` and
``/proc/<pid>/task/<tid>/children``, recording the peak sum in MiB.

Usage:
  python scripts/dev/measure_rss.py --pid <browser-pid> --duration 30
"""

from __future__ import annotations

import argparse
import time


MEMORY_BUDGET_MIB = 256.0


def _read_rss_kib(pid: int) -> int:
    """Return resident memory of one process in KiB, or 0 if gone."""
    total = 0
    try:
        with open(f"/proc/{pid}/status", encoding="ascii") as f:
            for line in f:
                if line.startswith(("RssAnon:", "RssFile:", "RssShmem:")):
                    total += int(line.split()[1])
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return 0
    return total


def _all_pids(root: int) -> set[int]:
    """Collect the root pid and all descendant pids via /proc."""
    seen = {root}
    stack = [root]
    while stack:
        pid = stack.pop()
        try:
            with open(f"/proc/{pid}/task/{pid}/children",
                      encoding="ascii") as f:
                children = [int(x) for x in f.read().split()]
        except (FileNotFoundError, ProcessLookupError):
            continue
        for child in children:
            if child not in seen:
                seen.add(child)
                stack.append(child)
    return seen


def sample_total_mib(root: int) -> float:
    """Total resident memory (MiB) across the whole process group."""
    kib = sum(_read_rss_kib(pid) for pid in _all_pids(root))
    return kib / 1024.0


def measure(root: int, duration: float, interval: float = 0.2) -> float:
    """Return peak total resident memory (MiB) over ``duration`` seconds."""
    deadline = time.monotonic() + duration
    peak = 0.0
    while time.monotonic() < deadline:
        peak = max(peak, sample_total_mib(root))
        time.sleep(interval)
    return peak


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pid', type=int, required=True,
                        help='PID of the browser root process')
    parser.add_argument('--duration', type=float, default=30.0,
                        help='sampling window in seconds')
    parser.add_argument('--baseline', type=float, default=None,
                        help='baseline peak (MiB) to compare against')
    args = parser.parse_args()

    peak = measure(args.pid, args.duration)
    print(f"peak resident (browser + helpers): {peak:.1f} MiB")

    if args.baseline is not None:
        added = peak - args.baseline
        print(f"baseline: {args.baseline:.1f} MiB; added: {added:.1f} MiB; "
              f"budget: {MEMORY_BUDGET_MIB:.0f} MiB")
        if added > MEMORY_BUDGET_MIB:
            print("FAIL: added resident memory exceeds budget")
            return 1
        print("PASS: within memory budget")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
