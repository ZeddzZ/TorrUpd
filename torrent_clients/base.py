#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import logging
import re
from collections.abc import Iterable, Mapping
from typing import Any

from qbittorrentapi import Client as QBT_Client
from transmission_rpc import Client as TM_Client, Torrent as TM_Torrent
from qbittorrentapi.torrents import TorrentDictionary

from trackers.registry import TrackerDefinition, discover_trackers

TOPIC_PATTERN = r'^https?://([A-z-]*)\..*[d=](\d*)$'


def parse_topic(
    comment: str | None, pattern: str | re.Pattern[str] = TOPIC_PATTERN,
    registry: Mapping[str, TrackerDefinition] | None = None,
) -> tuple[str, str] | None:
    """
    (tracker, topic_id) out of a torrent comment, or None if the comment is
    not a topic URL we understand. The comment may carry an explicit port
    (https://booktracker.org:443/viewtopic.php?p=111111), hence the loose
    middle part of the pattern.
    """
    comment = comment or ''
    definitions = None
    if pattern == TOPIC_PATTERN:
        definitions = discover_trackers() if registry is None else registry
        for key, definition in definitions.items():
            if definition.topic_parser:
                try:
                    topic_id = definition.topic_parser(comment)
                except Exception as exc:
                    logging.error('[%s] topic parser failed (%s), comment ignored by this parser',
                                  key, type(exc).__name__)
                    continue
                if topic_id and isinstance(topic_id, str):
                    return key, topic_id
                if topic_id is not None and not isinstance(topic_id, str):
                    logging.error('[%s] topic parser returned an invalid ID type, comment ignored by this parser', key)
    match = re.match(pattern, comment)
    if not match:
        return None
    tracker_name = match.group(1).replace('-', '').lower()
    topic_id = match.group(2)
    if not tracker_name or not topic_id:
        return None
    definition = definitions.get(tracker_name) if definitions is not None else None
    if definition and definition.topic_parser:
        return None
    return tracker_name, topic_id


def topic_key(topic_id: str | dict[str, str] | None) -> str:
    """
    The plain id to match on. For TeamHD topic_id is the whole RSS entry
    (a dict), everywhere else it is already a string.
    """
    if isinstance(topic_id, dict):
        return topic_id.get('topic_id') or ''
    return topic_id or ''


class TorrentClient:
    """Base wrapper for qBittorrent and Transmission.

    Concrete clients implement RPC access and expose mapping-like records
    for snapshot and topic lookups. The snapshot excludes protected torrents
    and represents one run. Use the live lookup methods when a recent change
    must be visible immediately.
    """

    def __init__(self, auth: dict[str, Any], skip_tags: set[str] | None = None) -> None:
        self.auth = auth
        self.skip_tags = skip_tags or set()
        self.client = None
        self.force_state = None
        self.hash_key = 'hash'
        # One snapshot of the client per run (see build_snapshot): the list of
        # (torrent, comment) pairs every lookup works on, plus an index that
        # turns the common case into a dict access. Lives in memory, for the
        # length of the run, and that is all.
        self.entries = None
        self.index = {}
        self.registry = None

    def tracker_definitions(self) -> dict[str, TrackerDefinition]:
        """Return the run's tracker registry, discovering it on first use if needed."""
        if self.registry is None:
            self.registry = discover_trackers()
        return self.registry

    @staticmethod
    def torrent_tags(torrent: Mapping[str, Any]) -> list[str]:
        """Return the torrent's tags or labels as a list of strings."""
        return []

    def skipped(self, torrent: Mapping[str, Any]) -> bool:
        """
        A torrent carrying one of the skip_tags is left alone entirely: it is
        neither collected from the client nor checked on the tracker. Handy for
        hand-picked releases that must stay exactly as they are.
        """
        if not self.skip_tags:
            return False
        tags = {tag.lower() for tag in self.torrent_tags(torrent)}
        return bool(self.skip_tags & tags)

    def log_skipped(self, count: int) -> None:
        """Log how many torrents were excluded by tag when the count is nonzero."""
        if count:
            logging.info(
                f'[client] {count} torrent(s) excluded by tag '
                f'({", ".join(sorted(self.skip_tags))})'
            )

    def generate_client(self) -> QBT_Client | TM_Client | None:
        """Create the underlying RPC client using the configured connection settings."""
        pass

    def iter_torrents(self) -> Iterable[Mapping[str, Any]]:
        """Yield torrent records in the common mapping shape used by the updater."""
        return []

    def torrent_comment(self, torrent: Mapping[str, Any]) -> str:
        """Return the torrent comment, or an empty string if none is available."""
        return torrent.get('comment') or ''

    def refresh_torrent(self, torrent: Mapping[str, Any]) -> Mapping[str, Any]:
        """Re-read a single torrent or return the supplied record as a fallback."""
        return torrent

    def get_torrent_by_hash(self, torrent_hash: str) -> TorrentDictionary | TM_Torrent | None:
        """Look up an infohash in the live client and return its native record."""
        pass

    def remove_torrent(self, torrent_info: TorrentDictionary | str) -> None:
        """Remove a client entry by hash or qBittorrent record while preserving files."""
        pass

    def build_snapshot(self) -> None:
        """
        Walk the client once and keep what was read.

        Both the topic collection and the per-topic lookup need the same
        thing — every torrent together with its comment — so it is fetched
        once per run instead of once per topic. The index covers comments
        that parse as a topic URL; entries keeps the full list for the
        substring fallback, which costs nothing now that it runs in memory.

        The snapshot is built once and never refreshed: it describes the
        client as it was at the start of the run, and the next run starts
        from a fresh read. Nothing is stored between runs.
        """
        entries = []
        index = {}
        skipped = 0
        registry = self.tracker_definitions()
        for position, torrent in enumerate(self.iter_torrents(), start=1):
            try:
                # Filter protected torrents before fetching comments.
                if self.skipped(torrent):
                    skipped += 1
                    continue
                comment = self.torrent_comment(torrent)
                topic = parse_topic(comment, registry=registry)
                entries.append((torrent, comment.replace('-', '')))
                if topic is not None:
                    # First torrent wins, as with the old linear search.
                    index.setdefault(topic, torrent)
            except Exception as exc:
                logging.error('[client] could not read torrent entry #%s (%s), skipped',
                              position, type(exc).__name__)
        self.log_skipped(skipped)
        self.entries = entries
        self.index = index

    def snapshot(self) -> list[tuple[Mapping[str, Any], str]]:
        """Return the cached (torrent, comment) pairs, building them on first use."""
        if self.entries is None:
            self.build_snapshot()
        return self.entries

    def get_torrent_by_topic(
        self, tracker: str, topic_id: str | dict[str, str] | None,
    ) -> Mapping[str, Any] | None:
        """Find a torrent by tracker and topic ID in the snapshot, if present."""
        self.snapshot()
        key = topic_key(topic_id)
        if not key:
            return None
        torrent = self.index.get((tracker, key))
        if torrent is not None:
            return torrent
        definition = self.tracker_definitions().get(tracker)
        if definition and definition.topic_parser:
            return None
        # Fallback for comments the pattern does not parse (a www. prefix, an
        # unusual host layout): same substring test as before, now in memory.
        for torrent, comment in self.entries:
            if tracker in comment and key in comment:
                return torrent
        return None

    def search_torrent_by_topic(
        self, tracker: str, topic_id: str | dict[str, str] | None,
    ) -> Mapping[str, Any] | None:
        """
        Same search, but straight against the client instead of the snapshot.
        Only for the rare spot where the snapshot is knowingly out of date:
        right after a torrent has been added (see find_added_torrent).
        """
        key = topic_key(topic_id)
        if not key:
            return None
        definition = self.tracker_definitions().get(tracker)
        parser = definition.topic_parser if definition else None
        for position, torrent in enumerate(self.iter_torrents(), start=1):
            try:
                comment = self.torrent_comment(torrent)
                if parser:
                    if parser(comment) == key:
                        return torrent
                else:
                    legacy_comment = comment.replace('-', '')
                    if tracker in legacy_comment and key in legacy_comment:
                        return torrent
            except Exception as exc:
                logging.error('[%s] could not inspect torrent entry #%s (%s), skipped',
                              tracker, position, type(exc).__name__)
        return None

    def all_topics(self) -> dict[str, list[str]]:
        """Group the topic IDs indexed in the snapshot by tracker key."""
        self.snapshot()
        topics = {}
        for tracker_name, topic_id in self.index:
            topics.setdefault(tracker_name, []).append(topic_id)
        return topics
