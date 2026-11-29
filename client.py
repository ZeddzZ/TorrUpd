#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import re
import time
import hashlib
import logging
import os
from collections.abc import Iterable, Mapping
from enum import Enum, auto
from tempfile import NamedTemporaryFile
from typing import Any
from qbittorrentapi import Client as QBT_Client
from transmission_rpc import Client as TM_Client, Torrent as TM_Torrent
from bencoder import bencode, bdecode, BTFailure
from qbittorrentapi.torrents import TorrentDictionary

from trackers.registry import TrackerDefinition, discover_trackers
from trackers.settings import (
    QBT_UPDATE_STATE_SECTION, configured_value, network_value, shared_defaults,
)


TOPIC_PATTERN = r'^https?://([A-z-]*)\..*[d=](\d*)$'


class ReplacementResult(Enum):
    """Outcome of replacing a qBittorrent entry.

    SKIPPED means the old entry was left alone. ROLLED_BACK means the old
    entry was restored. NEEDS_REVIEW means a destructive step was attempted
    but the final state could not be confirmed, so the backup was kept.
    """

    UPDATED = auto()
    SKIPPED = auto()
    ROLLED_BACK = auto()
    NEEDS_REVIEW = auto()


class TransmissionAddResult(Enum):
    """Outcome of Transmission RPC, including a successful retry without labels."""

    ADDED = auto()
    ADDED_WITHOUT_LABELS = auto()
    FAILED = auto()


class HashPresence(Enum):
    """Last observed state of an infohash in qBittorrent."""

    PRESENT = auto()
    ABSENT = auto()
    UNKNOWN = auto()


class UpdateStateAction(Enum):
    """Configured post-replacement action for the existing torrent state."""

    START = 'start'
    STOP = 'stop'
    FORCE_START = 'force_start'
    DEFER = 'defer'
    SKIP = 'skip'


_UPDATE_STATE_KEYS = frozenset({
    'downloading', 'seeding', 'completed', 'stopped', 'queued', 'stalled',
    'forced', 'checking', 'moving', 'allocating', 'fetching_metadata',
    'error', 'missing_files', 'unknown',
})
_ACTIVE_UPDATE_STATE_KEYS = frozenset({
    'downloading', 'seeding', 'completed', 'stopped', 'queued', 'stalled', 'forced',
})
_RAW_UPDATE_STATES = {
    'error': 'error',
    'missingfiles': 'missing_files',
    'uploading': 'seeding',
    'pausedup': 'stopped',
    'stoppedup': 'stopped',
    'pauseddl': 'stopped',
    'stoppeddl': 'stopped',
    'paused': 'stopped',
    'stopped': 'stopped',
    'queuedup': 'queued',
    'queueddl': 'queued',
    'stalledup': 'stalled',
    'stalleddl': 'stalled',
    'checkingup': 'checking',
    'checkingdl': 'checking',
    'checkingresumedata': 'checking',
    'forcedup': 'forced',
    'forceddl': 'forced',
    'allocating': 'allocating',
    'downloading': 'downloading',
    'metadl': 'fetching_metadata',
    'forcedmetadl': 'fetching_metadata',
    'moving': 'moving',
    'completed': 'completed',
    'seeding': 'seeding',
}


def _completed_progress(torrent: Mapping[str, Any]) -> bool:
    try:
        return float(torrent.get('progress') or 0) >= 1.0
    except (TypeError, ValueError, OverflowError):
        return False


def torrent_infohash(torrent: bytes) -> str:
    """
    The v1 infohash of a torrent file: sha1 of its bencoded info dict — the
    same id the client keys torrents by. Computed locally so that a
    just-added torrent can be looked up directly instead of scanning every
    torrent's comment field, which is both slow and racy right after adding.
    Returns '' if the data cannot be decoded, leaving the caller to fall
    back to the comment-based search.
    """
    try:
        info = bdecode(torrent)[b'info']
    except (BTFailure, KeyError, TypeError):
        return ''
    return hashlib.sha1(bencode(info)).hexdigest()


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


class QBT(TorrentClient):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._update_state_policy_cache = None
        self._update_state_policy()
        self.client = self.generate_client()
        self.force_state = 'forcedUP'
        # Whether torrents_info() carries the comment field: decided once, by
        # the presence of the key rather than by a version number.
        self.comment_in_info = None

    def _update_state_policy(self) -> dict[str, UpdateStateAction]:
        """Load and validate state actions, merging local values over defaults."""
        cached = getattr(self, '_update_state_policy_cache', None)
        if cached is not None:
            return cached

        defaults = shared_defaults()
        if not defaults.has_section(QBT_UPDATE_STATE_SECTION):
            raise ValueError('missing packaged qBittorrent update-state defaults')
        policy = {key.lower(): value.strip().casefold()
                  for key, value in defaults.items(QBT_UPDATE_STATE_SECTION)}
        local = getattr(self, 'auth', {}).get('update_state', {}) or {}
        if not isinstance(local, Mapping):
            raise ValueError('invalid configured qBittorrent update-state policy')
        for key, value in local.items():
            normalized_key = str(key).strip().lower()
            if normalized_key not in _UPDATE_STATE_KEYS:
                raise ValueError('unknown qBittorrent update-state setting')
            policy[normalized_key] = str(value).strip().casefold()

        actions = {action.value: action for action in UpdateStateAction}
        result = {}
        for key in _UPDATE_STATE_KEYS:
            action_name = policy.get(key, '')
            action = actions.get(action_name)
            allowed = ({'start', 'stop', 'force_start', 'defer', 'skip'}
                       if key in _ACTIVE_UPDATE_STATE_KEYS else {'defer', 'skip'})
            if action is None or action_name not in allowed:
                raise ValueError(f'invalid qBittorrent update-state action for {key}')
            result[key] = action
        self._update_state_policy_cache = result
        return result

    @staticmethod
    def _normalized_state_category(torrent: Mapping[str, Any]) -> str:
        """Map a qBittorrent raw state to a stable policy category."""
        raw_state = str(torrent.get('state') or '').strip().casefold()
        category = _RAW_UPDATE_STATES.get(raw_state, 'unknown')
        # Stopped states are deliberately classified before progress so a
        # stopped, fully downloaded torrent remains stopped.
        if category == 'downloading' and _completed_progress(torrent):
            return 'completed'
        if category == 'seeding' and _completed_progress(torrent):
            return 'completed'
        return category

    def update_state_action(self, torrent: Mapping[str, Any]) -> UpdateStateAction:
        """Return the configured post-replacement action for a live torrent."""
        category = self._normalized_state_category(torrent)
        return self._update_state_policy()[category]

    def _apply_update_state_action(
        self, torrent_hash: str, action: UpdateStateAction, label: str,
    ) -> bool:
        """Apply the configured state to a confirmed replacement hash."""
        try:
            if action is UpdateStateAction.STOP:
                # Replacement torrents are added paused, which already
                # satisfies Stop without another state-changing RPC.
                return True
            elif action is UpdateStateAction.START:
                self.client.torrents_start(torrent_hashes=torrent_hash)
            elif action is UpdateStateAction.FORCE_START:
                self.client.torrents_start(torrent_hashes=torrent_hash)
                self.client.torrents_set_force_start(enable=True, torrent_hashes=torrent_hash)
            else:
                logging.error(f'{label}: unsafe update-state action reached qBittorrent apply step')
                return False
        except Exception as exc:
            logging.error(f'{label}: failed to apply qBittorrent update-state action (%s)', type(exc).__name__)
            return False
        return True

    def generate_client(self) -> QBT_Client:
        rpc_timeout = configured_value(
            self.auth, 'qBittorrent', 'rpc_timeout', float, optional=True
        )
        rpc_options = {'REQUESTS_ARGS': {'timeout': rpc_timeout}} if rpc_timeout is not None else {}
        client = QBT_Client(
            host=self.auth['host'],
            username=self.auth['username'],
            password=self.auth['password'],
            VERIFY_WEBUI_CERTIFICATE=False,
            **rpc_options,
        )
        return client

    def get_torrent_by_hash(self, torrent_hash: str) -> TorrentDictionary:
        torrent = self.client.torrents_info(torrent_hashes=torrent_hash)[0]
        return torrent

    def iter_torrents(self):
        return self.client.torrents_info()

    def torrent_comment(self, torrent):
        """
        Newer WebAPI versions return comment right in torrents_info(), which
        makes the whole run a single request. Older ones keep it in
        /torrents/properties, and TorrentDictionary.properties is not cached
        by qbittorrent-api: every access is another HTTP request.
        """
        if self.comment_in_info is None:
            self.comment_in_info = 'comment' in torrent
            if not self.comment_in_info:
                logging.info(
                    '[client] qBittorrent does not return comment in torrents_info(), '
                    'reading it from properties instead (one request per torrent)'
                )
        if self.comment_in_info:
            return torrent.get('comment') or ''
        return torrent.properties.get('comment') or ''

    def refresh_torrent(self, torrent):
        """
        The snapshot is taken at the start of the run, so by the time a
        torrent is actually updated its state (and, in principle, its path or
        tags) may have moved on — force-start would not be restored for a
        torrent that was still checking back then. One targeted request right
        before the update, only for torrents that are really being updated.
        """
        torrent_hash = str(torrent.get('hash') or '').lower()
        if not torrent_hash:
            raise ValueError('cannot refresh qBittorrent record without an infohash')
        try:
            fresh = self.client.torrents_info(torrent_hashes=torrent_hash)
        except Exception as exc:
            raise RuntimeError(
                f'qBittorrent live torrent lookup failed ({type(exc).__name__})'
            ) from None
        for item in fresh or []:
            if str(item.get('hash') or '').lower() == torrent_hash:
                return item
        raise RuntimeError('qBittorrent live torrent lookup returned no matching record')

    def remove_torrent(self, torrent_info: TorrentDictionary | str) -> None:
        torrent_hash = ''
        if isinstance(torrent_info, TorrentDictionary):
            torrent_hash = torrent_info['hash']
        elif isinstance(torrent_info, str):
            torrent_hash = torrent_info
        self.client.torrents_delete(delete_files=False, torrent_hashes=torrent_hash)

    def add_torrent(self, torrent: bytes, data: Mapping[str, Any]) -> None:
        # For TeamHD data['topic_id'] is the whole RSS entry (dict) — it stays
        # raw because find_added_torrent() matches on it, but only the plain id
        # is ever put in a log line.
        topic_display = data.get('display_id', data['topic_id'])
        try:
            self.client.torrents_add(
                torrent_files=torrent,
                category=data['category'],
                tags=data['tags'],
                save_path=data['path'],
            )
        except Exception as exc:
            logging.error(
                f'[{data["tracker"]}] topic {topic_display}: failed to add torrent '
                f'to qBittorrent ({data["path"]}): {exc}'
            )
            return
        if data['state'] == self.force_state:
            found = self.find_added_torrent(torrent, data)
            if found is None:
                logging.warning(
                    f'[{data["tracker"]}] topic {topic_display}: added torrent not found '
                    f'right after adding, cannot restore force-start state'
                )
                return
            self.client.torrents.set_force_start(torrent_hashes=found['hash'])

    def replace_torrent(
        self, torrent: bytes, previous: Mapping[str, Any], data: Mapping[str, Any],
    ) -> ReplacementResult:
        """Replace a freshly-read qBittorrent entry; roll back if add is absent."""
        old_hash = (previous.get('hash') or '').lower()
        new_hash = torrent_infohash(torrent)
        topic = data.get('display_id', data['topic_id'])
        label = f'[{data["tracker"]}] topic {topic}'
        action = self.update_state_action(previous)
        if action in (UpdateStateAction.DEFER, UpdateStateAction.SKIP):
            state = str(previous.get('state') or 'unknown')
            logging.info(f'{label}: qBittorrent state {state} policy is {action.value}, left unchanged')
            return ReplacementResult.SKIPPED
        if not old_hash or not new_hash or old_hash == new_hash:
            logging.warning(f'{label}: replacement requires two distinct, valid infohashes')
            return ReplacementResult.SKIPPED
        preflight_attempts = configured_value(
            self.auth, 'qBittorrent', 'preflight_attempts', int
        )
        if self._wait_for_hash(
            new_hash, data, HashPresence.ABSENT, attempts=preflight_attempts
        ) is not HashPresence.ABSENT:
            logging.warning(f'{label}: replacement hash is already present or could not be checked')
            return ReplacementResult.SKIPPED

        saved = self._save_replacement_backup(old_hash, data, label)
        if saved is None:
            return ReplacementResult.SKIPPED
        backup, backup_path = saved

        try:
            self.remove_torrent(old_hash)
        except Exception as exc:
            logging.warning(f'{label}: removal returned an error, checking qBittorrent: {exc}')
        if self._wait_for_hash(old_hash, data, HashPresence.ABSENT) is not HashPresence.ABSENT:
            logging.error(f'{label}: removal could not be confirmed, backup retained at {backup_path}')
            return ReplacementResult.NEEDS_REVIEW

        added = self._add_for_replacement(torrent, new_hash, data, label)
        if added is HashPresence.UNKNOWN:
            logging.error(f'{label}: new torrent status is unknown, backup retained at {backup_path}')
            return ReplacementResult.NEEDS_REVIEW
        if added is HashPresence.PRESENT:
            if not self._apply_update_state_action(new_hash, action, label):
                logging.error(f'{label}: backup retained at {backup_path}')
                return ReplacementResult.NEEDS_REVIEW
        else:
            restored = self._add_for_replacement(backup, old_hash, data, label, name=previous.get('name'))
            if restored is not HashPresence.PRESENT or not self._restore_run_state(old_hash, previous.get('state'), label):
                logging.error(f'{label}: old torrent restoration could not be confirmed, backup retained at {backup_path}')
                return ReplacementResult.NEEDS_REVIEW
            logging.info(f'{label}: old torrent restored after failed replacement')

        self._remove_backup(backup_path)
        return ReplacementResult.UPDATED if added is HashPresence.PRESENT else ReplacementResult.ROLLED_BACK

    def _save_replacement_backup(
        self, old_hash: str, data: Mapping[str, Any], label: str,
    ) -> tuple[bytes, str] | None:
        """Persist verified metainfo and return its bytes and path, or None."""
        backup_path = None
        try:
            backup = self.client.torrents_export(torrent_hash=old_hash)
            if not isinstance(backup, bytes) or torrent_infohash(backup) != old_hash:
                raise ValueError('export does not match the existing infohash')
            with NamedTemporaryFile(
                mode='wb', prefix='torrupd-rollback-', suffix='.torrent',
                dir=data['backup_dir'], delete=False,
            ) as file:
                backup_path = file.name
                file.write(backup)
                file.flush()
                os.fsync(file.fileno())
        except Exception as exc:
            if backup_path:
                self._remove_backup(backup_path)
            logging.error(f'{label}: cannot save a verified backup, existing torrent kept: {exc}')
            return None
        return backup, backup_path

    def _add_for_replacement(
        self, torrent: bytes, torrent_hash: str, data: Mapping[str, Any], label: str,
        name: str | None = None,
    ) -> HashPresence:
        auto_tmm = data.get('auto_tmm', False)
        options = {
            'torrent_files': torrent,
            'category': data['category'],
            'tags': data['tags'],
            'save_path': data['path'],
            'use_auto_torrent_management': auto_tmm,
            'is_paused': True,
        }
        if auto_tmm:
            options.update(download_path=data['path'], use_download_path=True)
        if name:
            options['rename'] = name
        try:
            self.client.torrents_add(**options)
        except Exception as exc:
            logging.warning(f'{label}: add returned an error, checking qBittorrent: {exc}')
        return self._wait_for_hash(torrent_hash, data, HashPresence.PRESENT)

    def _restore_run_state(self, torrent_hash: str, state: str | None, label: str) -> bool:
        if (state or '').lower().startswith(('paused', 'stopped')):
            return True
        try:
            self.client.torrents_start(torrent_hashes=torrent_hash)
            if state in ('forcedUP', 'forcedDL'):
                self.client.torrents_set_force_start(enable=True, torrent_hashes=torrent_hash)
        except Exception as exc:
            logging.error(f'{label}: failed to restore qBittorrent run state: {exc}')
            return False
        return True

    def _wait_for_hash(
        self, torrent_hash: str, data: Mapping[str, Any], expected: HashPresence,
        attempts: int | None = None,
    ) -> HashPresence:
        """Wait for the expected state and return the last observation."""
        if attempts is None:
            attempts = network_value(data, 'attempts')
        delay = network_value(data, 'retry_delay')
        presence = HashPresence.UNKNOWN
        for attempt in range(attempts):
            try:
                found = self.client.torrents_info(torrent_hashes=torrent_hash)
                exists = any(item.get('hash', '').lower() == torrent_hash for item in found)
                presence = HashPresence.PRESENT if exists else HashPresence.ABSENT
            except Exception as exc:
                presence = HashPresence.UNKNOWN
                logging.warning(f'[client] could not verify torrent {torrent_hash}: {exc}')
            if presence is expected:
                break
            if attempt + 1 < attempts:
                time.sleep(delay)
        return presence

    @staticmethod
    def _remove_backup(backup_path: str) -> None:
        try:
            os.unlink(backup_path)
        except OSError as exc:
            logging.warning(f'[client] could not remove rollback backup {backup_path}: {exc}')


    def find_added_torrent(self, torrent, data, attempts=None, delay=None):
        """
        Locate the torrent that was just handed to qBittorrent.

        torrents_add() only queues the file: the torrent shows up in the API
        a moment later, so a single immediate lookup regularly comes back
        empty and the force-start state is lost for no good reason. Hence a
        few retries with a short pause.

        The lookup itself goes by infohash, computed from the torrent file
        we already have. That is exact, costs one small request per attempt,
        and — unlike matching on the comment field — does not depend on the
        tracker writing the same kind of topic link into the torrent as the
        one the client currently holds. The comment search stays as a
        fallback for the (unlikely) case the file cannot be decoded here —
        and it goes to the client directly, since the run's snapshot still
        holds the torrent that was just replaced.
        """
        if attempts is None:
            attempts = configured_value(
                self.auth, 'qBittorrent', 'post_add_attempts', int
            )
        if delay is None:
            delay = configured_value(
                self.auth, 'qBittorrent', 'post_add_retry_delay', float, allow_zero=True
            )
        torrent_hash = torrent_infohash(torrent)
        for attempt in range(attempts):
            if torrent_hash:
                try:
                    found = self.client.torrents_info(torrent_hashes=torrent_hash)
                except Exception as exc:
                    logging.warning(
                        f'[{data["tracker"]}] topic {data["topic_id"]}: lookup of the added '
                        f'torrent failed (attempt {attempt + 1}/{attempts}): {exc}'
                    )
                    found = []
                if found:
                    return found[0]
            else:
                found = self.search_torrent_by_topic(data['tracker'], data['topic_id'])
                if found is not None:
                    return found
            if attempt + 1 < attempts:
                time.sleep(delay)
        return None

    @staticmethod
    def torrent_tags(torrent):
        # qBittorrent keeps tags as a single comma-separated string; a tag
        # itself cannot contain a comma, so splitting is safe.
        raw = torrent.get('tags') or ''
        return [tag.strip() for tag in raw.split(',') if tag.strip()]


class TM(TorrentClient):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.client = self.generate_client()
        self.hash_key = 'hashString'

    def generate_client(self) -> TM_Client:
        client = TM_Client(
            protocol=self.auth['protocol'],
            host=self.auth['host'],
            port=self.auth['port'],
            username=self.auth['username'],
            password=self.auth['password'],
            timeout=configured_value(self.auth, 'Transmission', 'rpc_timeout', float),
        )
        return client

    def get_torrent_by_hash(self, torrent_hash: str) -> TM_Torrent:
        torrent = self.client.get_torrent(torrent_id=torrent_hash)
        return torrent

    @staticmethod
    def normalized(torrent_tm: TM_Torrent) -> dict[str, Any]:
        """Transmission fields plus the keys the rest of the code reads."""
        torrent = torrent_tm.fields
        torrent['hash'] = torrent['hashString']
        torrent['category'] = None
        torrent['tags'] = torrent.get('labels') or []
        torrent['save_path'] = torrent['downloadDir']
        torrent['state'] = None
        # Kinozal and TeamHD compare sizes, not hashes, and look the value up
        # under the qBittorrent spelling. Both report plain bytes, so the
        # numbers are directly comparable.
        torrent['total_size'] = torrent.get('totalSize')
        return torrent

    def iter_torrents(self):
        # get_torrents() already carries the comment in the fields, so the
        # whole list costs exactly one request.
        for position, torrent_tm in enumerate(self.client.get_torrents(), start=1):
            try:
                torrent = self.normalized(torrent_tm)
            except Exception as exc:
                logging.error('[transmission] could not normalize torrent entry #%s (%s), skipped',
                              position, type(exc).__name__)
                continue
            yield torrent

    def refresh_torrent(self, torrent):
        torrent_hash = torrent.get('hash')
        if not torrent_hash:
            return torrent
        try:
            fresh = self.client.get_torrent(torrent_id=torrent_hash)
        except Exception as exc:
            logging.warning(f'[client] failed to re-read torrent {torrent_hash}: {exc}')
            return torrent
        return self.normalized(fresh)

    def remove_torrent(self, torrent_info: TorrentDictionary | str) -> None:
        torrent_hash = ''
        if isinstance(torrent_info, TorrentDictionary):
            torrent_hash = torrent_info['hash']
        elif isinstance(torrent_info, str):
            torrent_hash = torrent_info
        self.client.remove_torrent(delete_data=False, ids=torrent_hash)

    def add_torrent(self, torrent: bytes, data: Mapping[str, Any]) -> TransmissionAddResult:
        """Add metainfo at the requested path and report the outcome for its labels."""
        labels = list(data['tags'] or [])
        try:
            self.client.add_torrent(
                torrent=torrent,
                download_dir=data['path'],
                labels=labels,
            )
        except Exception as exc:
            if not labels:
                logging.error(
                    f'[transmission] failed to add torrent to {data["path"]}: {exc}'
                )
                return TransmissionAddResult.FAILED
            # Labels need RPC 16+ (Transmission 3.0). On an older daemon the
            # call above fails, so retry without them rather than lose the
            # torrent entirely.
            logging.warning(
                f'[transmission] adding torrent with labels failed ({exc}), '
                f'retrying without them — labels {labels} will be lost'
            )
            try:
                self.client.add_torrent(
                    torrent=torrent,
                    download_dir=data['path'],
                )
            except Exception as retry_exc:
                logging.error(
                    f'[transmission] failed to add torrent to {data["path"]}: {retry_exc}'
                )
                return TransmissionAddResult.FAILED
            return TransmissionAddResult.ADDED_WITHOUT_LABELS
        return TransmissionAddResult.ADDED

    @staticmethod
    def torrent_tags(torrent):
        # Transmission calls them labels and exposes them as a list.
        return list(torrent.get('labels') or [])
