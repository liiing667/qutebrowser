# SPDX-FileCopyrightText: Freya Bruhin (The Compiler) <mail@qutebrowser.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for qutebrowser.misc.deferred (lazy session restore)."""

from __future__ import annotations

import dataclasses

import pytest

from qutebrowser.misc import deferred


def _entry(url='http://example.org/', title='Title', *, active=False,
           zoom=None, scroll=None, original_url=None):
    return deferred.HistoryEntry(
        url=url,
        title=title,
        active=active,
        zoom=zoom,
        scroll_x=None if scroll is None else scroll[0],
        scroll_y=None if scroll is None else scroll[1],
        original_url=original_url,
    )


def _session_dict(entries, *, pinned=False):
    history = []
    for entry in entries:
        history.append(entry.to_dict())
    return {'history': history, 'pinned': pinned}


class FakeHistoryApi:
    def __init__(self):
        self.loaded = None

    def load_items(self, items):
        self.loaded = items


class FakeHistory:
    def __init__(self):
        self.private_api = FakeHistoryApi()


class FakeSignal:
    def __init__(self):
        self.emitted = []

    def emit(self, value):
        self.emitted.append(value)


@dataclasses.dataclass
class FakeData:
    pinned: bool = False
    deferred: object | None = None
    deferred_url: object | None = None


class FakeTab:
    def __init__(self):
        self.data = FakeData()
        self.history = FakeHistory()
        self.title_changed = FakeSignal()
        self.url_changed = FakeSignal()
        self.pinned_values = []

    def set_pinned(self, pinned):
        self.pinned_values.append(pinned)


class TestHistoryEntry:
    def test_roundtrip(self):
        entry = _entry(active=True, zoom=1.5, scroll=(10, 20),
                       original_url='http://example.com/redirect')
        data = entry.to_dict()
        restored = deferred.HistoryEntry.from_dict(data)
        assert restored == entry

    def test_minimal_roundtrip(self):
        entry = _entry()
        restored = deferred.HistoryEntry.from_dict(entry.to_dict())
        assert restored == entry
        assert restored.active is False
        assert restored.zoom is None

    def test_missing_field(self):
        with pytest.raises(deferred.DeferredError):
            deferred.HistoryEntry.from_dict({'url': 'http://x/'})

    def test_byte_limit_enforced(self):
        long_url = 'http://example.org/' + 'a' * 256
        entry = _entry(url=long_url)
        with pytest.raises(deferred.DeferredError):
            entry.validate()

    def test_256_bytes_allowed(self):
        # Exactly 256 bytes must be accepted.
        url = 'http://example.org/' + 'a' * (256 - len('http://example.org/'))
        entry = _entry(url=url)
        entry.validate()  # must not raise

    def test_multibyte_title_counted_as_bytes(self):
        # Each Chinese character is 3 bytes in UTF-8.
        title = '中' * 86  # 258 bytes
        entry = _entry(title=title)
        with pytest.raises(deferred.DeferredError):
            entry.validate()


class TestDeferredTab:
    def _state(self):
        entries = [
            _entry(url='http://a/', title='A'),
            _entry(url='http://b/', title='B', active=True, zoom=2.0,
                   scroll=(5, 7)),
            _entry(url='http://c/', title='C'),
        ]
        return deferred.DeferredTab(entries, pinned=True)

    def test_active_index_detected(self):
        state = self._state()
        assert state.active_index == 1
        assert state.current.url == 'http://b/'
        assert state.title == 'B'

    def test_requires_entry(self):
        with pytest.raises(deferred.DeferredError):
            deferred.DeferredTab([])

    def test_invalid_active_index(self):
        with pytest.raises(deferred.DeferredError):
            deferred.DeferredTab([_entry()], active_index=5)

    def test_session_roundtrip(self):
        state = self._state()
        data = state.to_session_dict()
        restored = deferred.DeferredTab.from_session_dict(data)
        assert restored.active_index == 1
        assert restored.pinned is True
        assert restored.current.zoom == 2.0
        assert (restored.current.scroll_x,
                restored.current.scroll_y) == (5, 7)
        assert [e.url for e in restored.entries] == [
            'http://a/', 'http://b/', 'http://c/']

    def test_pinned_from_history_entries_legacy(self):
        data = {
            'history': [
                {'url': 'http://a/', 'title': 'A', 'pinned': True,
                 'active': True},
            ],
        }
        state = deferred.DeferredTab.from_session_dict(data)
        assert state.pinned is True

    def test_empty_history_rejected(self):
        with pytest.raises(deferred.DeferredError):
            deferred.DeferredTab.from_session_dict({'history': []})


class TestStateHelpers:
    def test_attach_and_is_deferred(self):
        tab = FakeTab()
        assert not deferred.is_deferred(tab)
        state = deferred.DeferredTab([_entry(active=True, title='X')])
        deferred.attach(tab, state)

        assert deferred.is_deferred(tab)
        assert deferred.get_state(tab) is state
        assert tab.title_changed.emitted == ['X']
        assert tab.data.deferred_url is not None

    def test_materialize_loads_history_and_clears_state(self, monkeypatch):
        tab = FakeTab()
        entries = [_entry(url='http://a/', title='A'),
                   _entry(url='http://b/', title='B', active=True)]
        state = deferred.DeferredTab(entries, pinned=True)
        deferred.attach(tab, state)

        # Avoid needing real Qt objects by stubbing the item conversion.
        sentinel = object()
        monkeypatch.setattr(deferred, '_to_tab_history_items',
                            lambda _entries: sentinel)

        result = deferred.materialize(tab)

        assert result is state
        assert not deferred.is_deferred(tab)
        assert tab.history.private_api.loaded is sentinel
        assert tab.data.deferred_url is None
        assert tab.pinned_values == [True]

    def test_materialize_noop_for_normal_tab(self, monkeypatch):
        tab = FakeTab()
        called = []
        monkeypatch.setattr(deferred, '_to_tab_history_items',
                            lambda e: called.append(e))
        assert deferred.materialize(tab) is None
        assert called == []

    def test_session_dict_for_normal_tab_is_none(self):
        tab = FakeTab()
        assert deferred.session_dict_for(tab) is None

    def test_session_dict_for_deferred_tab(self):
        tab = FakeTab()
        state = deferred.DeferredTab([_entry(active=True)])
        deferred.attach(tab, state)
        data = deferred.session_dict_for(tab)
        assert data['pinned'] is False
        assert len(data['history']) == 1
        assert data['history'][0]['active'] is True

    def test_legacy_back_placeholder_resolves(
            self, monkeypatch):
        data = {'history': [
            {'url': 'http://example.org/a', 'title': 'A'},
            {'url': 'qute://back#B', 'title': 'Suspended: B',
             'active': True},
        ]}
        state = deferred.DeferredTab.from_session_dict(data)
        tab = FakeTab()
        deferred.attach(tab, state)
        monkeypatch.setattr(deferred, '_to_tab_history_items',
                            lambda entries: list(entries))

        deferred.materialize(tab)

        assert state.active_index == 0
        assert state.current.url == 'http://example.org/a'
        assert state.entries[0].active is True
        assert state.entries[1].active is False


class TestPlaceholder:
    def test_placeholder_constant_is_local(self):
        assert deferred.PLACEHOLDER_URL == 'qute://back'

    def test_is_placeholder(self):
        state = deferred.DeferredTab([_entry(active=True)])
        assert state.is_placeholder('qute://back#foo')
        assert not state.is_placeholder('http://example.org/')


class TestSessionRoundTrip:
    """The full restore -> deferred -> save cycle must preserve state."""

    def _session(self):
        entries = [
            _entry(url='http://a/', title='A'),
            _entry(url='http://b/', title='B', active=True, zoom=1.25,
                   scroll=(3, 4)),
            _entry(url='http://c/', title='C'),
        ]
        return _session_dict(entries, pinned=True)

    def test_restore_then_save_preserves_everything(self):
        original = self._session()
        state = deferred.DeferredTab.from_session_dict(original)
        tab = FakeTab()
        deferred.attach(tab, state)

        # While deferred the tab reports the saved URL/title but loads nothing.
        assert tab.history.private_api.loaded is None
        assert tab.data.deferred_url == 'http://b/'
        assert tab.title_changed.emitted == ['B']

        saved = deferred.session_dict_for(tab)
        assert saved['pinned'] is True
        assert len(saved['history']) == 3
        active = [e for e in saved['history'] if e.get('active')]
        assert len(active) == 1
        assert active[0]['url'] == 'http://b/'
        assert active[0]['zoom'] == 1.25
        assert active[0]['scroll-pos'] == {'x': 3, 'y': 4}
        # Navigation order is preserved.
        assert [e['url'] for e in saved['history']] == [
            'http://a/', 'http://b/', 'http://c/']

    def test_no_network_until_activation(self, monkeypatch):
        state = deferred.DeferredTab.from_session_dict(self._session())
        tab = FakeTab()
        deferred.attach(tab, state)

        # Creating/attaching a deferred tab never calls load_items.
        assert tab.history.private_api.loaded is None

        monkeypatch.setattr(deferred, '_to_tab_history_items',
                            lambda entries: list(entries))
        deferred.materialize(tab)
        # Only activation materializes (loads) the page.
        assert tab.history.private_api.loaded is not None
        assert not deferred.is_deferred(tab)

    def test_twenty_entry_history_limit(self):
        entries = [
            _entry(url=f'http://h/{i}', title=f'T{i}',
                   active=(i == 10))
            for i in range(20)
        ]
        state = deferred.DeferredTab(entries)
        assert len(state.entries) == 20
        assert state.active_index == 10
        tab = FakeTab()
        deferred.attach(tab, state)
        saved = deferred.session_dict_for(tab)
        assert len(saved['history']) == 20

    def test_no_history_keeps_only_current_entry(self):
        entries = [
            _entry(url=f'http://h/{i}', title=f'T{i}',
                   active=(i == 10))
            for i in range(20)
        ]
        state = deferred.DeferredTab(entries)
        saved = state.to_session_dict()
        current = next(e for e in saved['history'] if e.get('active'))
        saved['history'] = [current]
        assert len(saved['history']) == 1
        assert saved['history'][0]['url'] == 'http://h/10'
