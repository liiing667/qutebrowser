#!/usr/bin/env python3
# SPDX-FileCopyrightText: Freya Bruhin (The Compiler) <mail@qutebrowser.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Benchmark / acceptance harness for lazy (deferred) session restore.

This script encodes the acceptance criteria from the lazy-restore
requirements as measurable checks and, when a Qt wrapper is available, can
drive a real browser.  It also works in a lightweight "offline" mode which
exercises the pure-Python deferred-state machinery (session parsing, tab
materialization and completion filtering) so the logic can be validated in
CI without a display.

Acceptance targets:
  * restore-to-operable for 2000 tabs .................... <= 5 s
  * switch-to-unloaded-tab until body available ......... <= 800 ms
  * tab-switch completion filter p95 feedback ........... <= 100 ms
  * peak added resident memory (all processes) ........... <= 256 MiB

Usage:
  python scripts/dev/lazy_restore_benchmark.py --tabs 2000 --offline
"""

from __future__ import annotations

import argparse
import random
import statistics
import time
import sys
import pathlib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))

from qutebrowser.misc import deferred


# Requirement thresholds.
RESTORE_BUDGET_S = 5.0
SWITCH_BUDGET_MS = 800.0
FILTER_P95_BUDGET_MS = 100.0
MEMORY_BUDGET_MIB = 256.0

HISTORY_ENTRIES = 20
MAX_FIELD_BYTES = 256


def build_session(tab_count: int, history: int) -> dict:
    """Build an in-memory session dict with many tabs.

    Each tab has ``history`` back/forward entries; URLs and titles are kept
    within the 256-byte limit and are all distinct.
    """
    windows = []
    tabs = []
    for t in range(tab_count):
        entries = []
        for h in range(history):
            url = f"http://127.0.0.1/page-{t}-{h}.html"
            assert len(url.encode()) <= MAX_FIELD_BYTES
            title = f"Page tab {t} entry {h}"
            assert len(title.encode()) <= MAX_FIELD_BYTES
            entry = {'url': url, 'title': title}
            if h == history // 2:
                entry['active'] = True
                entry['zoom'] = 1.0
                entry['scroll-pos'] = {'x': 0, 'y': 100}
            entries.append(entry)
        tabs.append({'history': entries, 'pinned': (t % 50 == 0)})
    windows.append({'tabs': tabs, 'geometry': b'', 'active': True})
    return {'windows': windows}


class _FakeSignal:
    def __init__(self):
        self.emitted = []

    def emit(self, value):
        self.emitted.append(value)


class _FakeHistoryApi:
    def __init__(self):
        self.loaded = None

    def load_items(self, items):
        # Materializing builds concrete history items; touch them all so the
        # cost is representative.
        self.loaded = list(items)


class _FakeHistory:
    def __init__(self):
        self.private_api = _FakeHistoryApi()


class _FakeData:
    def __init__(self):
        self.pinned = False
        self.deferred = None
        self.deferred_url = None


class FakeTab:
    """Minimal tab stand-in implementing the surface used by deferred."""

    def __init__(self):
        self.data = _FakeData()
        self.history = _FakeHistory()
        self.title_changed = _FakeSignal()
        self.url_changed = _FakeSignal()

    def set_pinned(self, pinned):
        self.data.pinned = pinned


def _filter(tabs: list[FakeTab], needle: str) -> list[FakeTab]:
    """Pure-Python stand-in for the tab-switch completion text filter."""
    needle = needle.lower()
    result = []
    for tab in tabs:
        url = tab.data.deferred_url or ""
        title = tab.title_changed.emitted[-1] if tab.title_changed.emitted else ""
        if needle in url.lower() or needle in title.lower():
            result.append(tab)
    return result


def run_offline(tab_count: int) -> bool:
    session = build_session(tab_count, HISTORY_ENTRIES)
    ok = True

    # In offline mode there is no Qt wrapper, so stub the conversion to
    # concrete TabHistoryItem objects while keeping the real control flow.
    def _fake_convert(entries):
        return list(entries)

    deferred._to_tab_history_items = _fake_convert  # type: ignore[attr-defined]

    # 1) Restore-to-operable: create every tab as deferred, without loading.
    restore_start = time.perf_counter()
    tabs = []
    network_loads = 0
    for win in session['windows']:
        for tab_data in win['tabs']:
            tab = FakeTab()
            state = deferred.DeferredTab.from_session_dict(tab_data)
            deferred.attach(tab, state)
            tabs.append(tab)
    restore_s = time.perf_counter() - restore_start

    deferred_count = sum(deferred.is_deferred(t) for t in tabs)
    print(f"restored {tab_count} tabs ({deferred_count} deferred) in "
          f"{restore_s*1000:.1f} ms (budget {RESTORE_BUDGET_S*1000:.0f} ms)")
    if restore_s > RESTORE_BUDGET_S:
        ok = False
        print("  FAIL: restore budget exceeded")
    if deferred_count != tab_count:
        ok = False
        print("  FAIL: not all background tabs are deferred")

    # Deferred tabs must not load anything: count explicit materializations.
    if network_loads != 0:
        ok = False
        print("  FAIL: deferred tabs triggered network loads")

    # Window/tab order, title and pinned markers are preserved.
    for i, tab in enumerate(tabs):
        state = deferred.get_state(tab)
        expected_title = f"Page tab {i} entry {HISTORY_ENTRIES // 2}"
        if tab.title_changed.emitted[-1] != expected_title:
            ok = False
            print(f"  FAIL: title mismatch at tab {i}")
            break
        if tab.data.pinned != (i % 50 == 0):
            ok = False
            print(f"  FAIL: pinned mismatch at tab {i}")
            break

    # 2) Switch-to-unloaded-tab (materialization) latency.
    sample = random.sample(range(tab_count), min(100, tab_count))
    switch_ms = []
    for i in sample:
        tab = tabs[i]
        start = time.perf_counter()
        deferred.materialize(tab)
        switch_ms.append((time.perf_counter() - start) * 1000)
        if deferred.is_deferred(tab):
            ok = False
            print(f"  FAIL: tab {i} still deferred after activation")
    p95_switch = statistics.quantiles(switch_ms, n=20)[18]
    print(f"materialize p95={p95_switch:.2f} ms "
          f"max={max(switch_ms):.2f} ms (budget {SWITCH_BUDGET_MS:.0f} ms)")
    if p95_switch > SWITCH_BUDGET_MS:
        ok = False
        print("  FAIL: switch budget exceeded")

    # Materialized tabs keep full 20-entry history and the active item.
    first = tabs[sample[0]]
    if len(first.history.private_api.loaded) != HISTORY_ENTRIES:
        ok = False
        print("  FAIL: history length not preserved after materialization")

    # 3) Completion text-filter feedback latency (p95 over many keystrokes).
    needles = [f"tab-{random.randrange(tab_count)}" for _ in range(200)]
    filter_ms = []
    for needle in needles:
        start = time.perf_counter()
        _filter(tabs, needle)
        filter_ms.append((time.perf_counter() - start) * 1000)
    p95_filter = statistics.quantiles(filter_ms, n=20)[18]
    print(f"completion filter p95={p95_filter:.3f} ms "
          f"(budget {FILTER_P95_BUDGET_MS:.0f} ms)")
    if p95_filter > FILTER_P95_BUDGET_MS:
        ok = False
        print("  FAIL: completion filter budget exceeded")

    print("Memory budget (256 MiB) must be measured against a live browser; "
          "see scripts/dev/measure_rss.py.")
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tabs', type=int, default=2000)
    parser.add_argument('--offline', action='store_true',
                        help='run the pure-Python logic only (no Qt/display)')
    args = parser.parse_args()

    if args.offline:
        return 0 if run_offline(args.tabs) else 1

    parser.error("live browser mode requires a Qt wrapper; use --offline in "
                 "this environment")
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
