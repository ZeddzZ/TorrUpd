#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import hashlib
import logging
import os
import time
from collections.abc import Mapping
from enum import Enum, auto
from tempfile import NamedTemporaryFile
from typing import Any

from bencoder import bencode, bdecode, BTFailure
from qbittorrentapi import Client as QBT_Client
from qbittorrentapi.torrents import TorrentDictionary

from trackers.settings import configured_value, network_value
from .base import TOPIC_PATTERN, TorrentClient, parse_topic, topic_key
from .update_state import UpdateStateAction, UpdateStatePolicy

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


class HashPresence(Enum):
    """Last observed state of an infohash in qBittorrent."""

    PRESENT = auto()
    ABSENT = auto()
    UNKNOWN = auto()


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


class QBT(TorrentClient):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._state_policy = UpdateStatePolicy(self.auth.get('update_state', {}))
        self._update_state_policy()
        self.client = self.generate_client()
        self.force_state = 'forcedUP'
        # Whether torrents_info() carries the comment field: decided once, by
        # the presence of the key rather than by a version number.
        self.comment_in_info = None

    def _update_state_policy(self) -> dict[str, UpdateStateAction]:
        """Return validated state actions from the dedicated policy component."""
        if not hasattr(self, '_state_policy'):
            auth = getattr(self, 'auth', {})
            self._state_policy = UpdateStatePolicy(auth.get('update_state', {}))
        return self._state_policy.actions()

    @staticmethod
    def _normalized_state_category(torrent: Mapping[str, Any]) -> str:
        """Map a qBittorrent raw state to a stable policy category."""
        return UpdateStatePolicy.normalized_state_category(torrent)

    def update_state_action(self, torrent: Mapping[str, Any]) -> UpdateStateAction:
        """Return the configured post-replacement action for a live torrent."""
        self._update_state_policy()
        return self._state_policy.action(torrent)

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
