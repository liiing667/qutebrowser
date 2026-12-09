# SPDX-FileCopyrightText: Freya Bruhin (The Compiler) <mail@qutebrowser.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Deferred (lazy) loading of restored session tabs.

When ``session.lazy_restore`` is enabled, most restored tabs are created as
"deferred" tabs: they show their saved title/URL/pinned state in the tab bar
but do **not** load any web content and therefore do not access the network
until the user first activates them.  This keeps the resident-memory footprint
of a large restored session small and makes the browser operable quickly.

The data needed to materialize a deferred tab (its full back/forward history,
including zoom and scroll position) is kept as plain, JSON/YAML-compatible
Python data so that this module does not depend on Qt and can be unit tested
with lightweight fakes.
"""

from __future__ import annotations

import dataclasses
from typing import Any
from collections.abc import MutableMapping, Sequence

from qutebrowser.utils import log


# Attribute name used to stash a :class:`DeferredTab` on a tab's ``data``
# object (see ``browsertab.TabData``).  A tab which has this attribute set to
# a non-``None`` value is currently deferred and has not loaded its page.
DATA_ATTR = 'deferred'

#: Sentinel URL shown by a deferred tab.  It is an internal, fully local
#: ``qute:`` page, so loading it never touches the network.
PLACEHOLDER_URL = 'qute://back'

#: Maximum number of bytes allowed for a single history entry URL/title,
#: matching the session format limits in the requirements.
MAX_ENTRY_BYTES = 256


class DeferredError(Exception):
    """Raised when deferred tab data is malformed."""


@dataclasses.dataclass
class HistoryEntry:
    """A single back/forward history entry of a deferred tab.

    Attributes:
        url: The encoded URL string of the entry.
        title: The page title of the entry.
        original_url: The originally requested URL, or None.
        active: Whether this is the entry the tab was on when saved.
        zoom: Per-entry zoom factor, or None.
        scroll_x: Horizontal scroll position, or None.
        scroll_y: Vertical scroll position, or None.
        last_visited: ISO-8601 string of the last visit, or None.
    """

    url: str
    title: str
    original_url: str | None = None
    active: bool = False
    zoom: float | None = None
    scroll_x: int | None = None
    scroll_y: int | None = None
    last_visited: str | None = None

    def validate(self) -> None:
        """Validate the size limits of the entry.

        Raises:
            DeferredError: If a URL or title exceeds the byte limit.
        """
        for field_name, value in (('url', self.url), ('title', self.title)):
            if value is None:
                continue
            size = len(value.encode('utf-8', errors='replace'))
            if size > MAX_ENTRY_BYTES:
                raise DeferredError(
                    f"History entry {field_name} is {size} bytes, exceeding "
                    f"the {MAX_ENTRY_BYTES}-byte limit")

    def to_dict(self) -> MutableMapping[str, Any]:
        """Serialize the entry to a JSON/YAML-compatible dict."""
        data: MutableMapping[str, Any] = {
            'url': self.url,
            'title': self.title,
        }
        if self.original_url is not None:
            data['original-url'] = self.original_url
        if self.active:
            data['active'] = True
        if self.zoom is not None:
            data['zoom'] = self.zoom
        if self.scroll_x is not None and self.scroll_y is not None:
            data['scroll-pos'] = {'x': self.scroll_x, 'y': self.scroll_y}
        if self.last_visited is not None:
            data['last_visited'] = self.last_visited
        return data

    @classmethod
    def from_dict(cls, data: MutableMapping[str, Any]) -> 'HistoryEntry':
        """Build an entry from a serialized session history dict.

        Args:
            data: The dict as stored in a session file.
        """
        try:
            url = data['url']
            title = data['title']
        except KeyError as e:
            raise DeferredError(f"Missing required field {e}") from e

        pos = data.get('scroll-pos')
        entry = cls(
            url=url,
            title=title,
            original_url=data.get('original-url'),
            active=bool(data.get('active', False)),
            zoom=data.get('zoom'),
            scroll_x=pos['x'] if pos is not None else None,
            scroll_y=pos['y'] if pos is not None else None,
            last_visited=data.get('last_visited'),
        )
        return entry


@dataclasses.dataclass
class DeferredTab:
    """The saved state of a tab which has not been loaded yet.

    Instances live on ``tab.data.deferred`` until the tab is first activated,
    at which point :meth:`materialize` is used to restore the full history.

    Attributes:
        entries: The full ordered back/forward history.
        pinned: Whether the tab was pinned when saved.
        active_index: The index of the currently active history entry.
        title: The title to display in the tab bar while deferred.
        url: The (encoded) URL to display while deferred.
    """

    entries: list[HistoryEntry]
    pinned: bool = False
    active_index: int = -1

    def __post_init__(self) -> None:
        if self.active_index == -1:
            for i, entry in enumerate(self.entries):
                if entry.active:
                    self.active_index = i
                    break
        if not self.entries:
            raise DeferredError("A deferred tab needs at least one entry")
        if not 0 <= self.active_index < len(self.entries):
            raise DeferredError(
                f"Invalid active index {self.active_index} for "
                f"{len(self.entries)} entries")
        for entry in self.entries:
            entry.validate()

    @property
    def current(self) -> HistoryEntry:
        """The history entry that should be shown on first activation."""
        return self.entries[self.active_index]

    @property
    def title(self) -> str:
        return self.current.title

    @property
    def url(self) -> str:
        return self.current.url

    def is_placeholder(self, url: str) -> bool:
        """Check whether the given URL is the internal placeholder page."""
        return url.startswith(PLACEHOLDER_URL)

    def to_session_dict(self) -> MutableMapping[str, Any]:
        """Serialize back to the session file's per-tab dict format."""
        return {
            'history': [entry.to_dict() for entry in self.entries],
            'pinned': self.pinned,
        }

    @classmethod
    def from_session_dict(
        cls,
        data: MutableMapping[str, Any],
    ) -> 'DeferredTab':
        """Build deferred state from a session file's per-tab dict.

        The ``active`` marker is read directly from the history entries; the
        caller does not need to normalize it beforehand.

        Args:
            data: The per-tab dict as stored in a session file.
        """
        raw_history = data.get('history')
        if not raw_history:
            raise DeferredError("Session tab has no history")

        entries = [HistoryEntry.from_dict(item) for item in raw_history]
        pinned = _entry_pinned(data)
        return cls(entries=entries, pinned=pinned)


def _entry_pinned(data: MutableMapping[str, Any]) -> bool:
    """Extract the pinned flag from session tab data.

    Newer session files store it per tab, older ones repeated it on every
    history entry; support both.
    """
    if 'pinned' in data:
        return bool(data['pinned'])
    for entry in data.get('history', []):
        if 'pinned' in entry:
            return bool(entry['pinned'])
    return False


def is_deferred(tab: Any) -> bool:
    """Return whether the given tab is currently deferred.

    Args:
        tab: A tab object exposing a ``data`` attribute.
    """
    return get_state(tab) is not None


def session_dict_for(tab: Any) -> MutableMapping[str, Any] | None:
    """Return a session dict for a deferred tab, or None if not deferred.

    This lets session saving persist the full saved history (including zoom
    and scroll position) even though the tab never loaded its page.
    """
    state = get_state(tab)
    if state is None:
        return None
    return state.to_session_dict()


def get_state(tab: Any) -> DeferredTab | None:
    """Return the deferred state of a tab, or None if it is not deferred."""
    data = getattr(tab, 'data', None)
    if data is None:
        return None
    return getattr(data, DATA_ATTR, None)


def set_state(tab: Any, state: DeferredTab | None) -> None:
    """Attach or clear deferred state on a tab."""
    tab.data.deferred = state


def attach(tab: Any, state: 'DeferredTab') -> None:
    """Attach deferred state to a freshly created, empty tab.

    Used when restoring a closed tab via :undo so that it comes back as a
    deferred tab without triggering a network load.
    """
    set_state(tab, state)
    tab.data.pinned = state.pinned
    tab.data.deferred_url = state.url
    tab.title_changed.emit(state.title)
    tab.url_changed.emit(state.url)


def materialize(tab: Any) -> DeferredTab | None:
    """Restore a deferred tab's full history, clearing its deferred state.

    This is the only point at which a deferred tab accesses the web.  The
    tab's private history API is fed the complete back/forward list, so the
    current item, navigation order, zoom and scroll position are restored.

    Args:
        tab: The tab being activated.

    Return:
        The :class:`DeferredTab` that was materialized, or None if the tab
        was not deferred.
    """
    state = get_state(tab)
    if state is None:
        return None

    log.sessions.debug(
        f"Materializing deferred tab with {len(state.entries)} history "
        f"entries")
    _normalize_legacy_placeholder(state)
    items = _to_tab_history_items(state.entries)
    # Restoring the full history also loads the active entry's page.
    tab.history.private_api.load_items(items)
    if state.pinned:
        tab.set_pinned(True)
    tab.data.deferred_url = None
    set_state(tab, None)
    return state


def _normalize_legacy_placeholder(state: 'DeferredTab') -> None:
    """Resolve a legacy qute://back active entry to its real predecessor.

    Older session formats inserted a ``qute://back`` placeholder as the active
    entry.  On materialization we restore the preceding real entry instead,
    matching the previous lazy-restore behavior.
    """
    current = state.current
    if not current.url.startswith(PLACEHOLDER_URL):
        return
    idx = state.active_index
    if idx == 0:
        return
    current.active = False
    state.entries[idx - 1].active = True
    state.active_index = idx - 1


def _to_tab_history_items(entries: Sequence[HistoryEntry]) -> list[Any]:
    """Convert deferred entries into ``sessions.TabHistoryItem`` objects.

    Imported lazily to avoid an import cycle and to keep this module usable
    without a fully initialized Qt backend.
    """
    from qutebrowser.qt.core import QUrl, QPoint, QDateTime, Qt
    from qutebrowser.misc.sessions import TabHistoryItem

    items = []
    for entry in entries:
        user_data: MutableMapping[str, Any] = {}
        if entry.zoom is not None:
            user_data['zoom'] = entry.zoom
        if entry.scroll_x is not None and entry.scroll_y is not None:
            user_data['scroll-pos'] = QPoint(entry.scroll_x, entry.scroll_y)

        url = QUrl.fromEncoded(entry.url.encode('ascii'))
        if entry.original_url is not None:
            original_url = QUrl.fromEncoded(
                entry.original_url.encode('ascii'))
        else:
            original_url = url

        last_visited = None
        if entry.last_visited is not None:
            last_visited = QDateTime.fromString(
                entry.last_visited, Qt.DateFormat.ISODate)

        items.append(TabHistoryItem(
            url=url,
            title=entry.title,
            original_url=original_url,
            active=entry.active,
            user_data=user_data,
            last_visited=last_visited,
        ))
    return items
