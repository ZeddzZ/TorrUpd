#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import logging
from collections.abc import Mapping
from enum import Enum, auto
from typing import Any

from transmission_rpc import Client as TM_Client, Torrent as TM_Torrent
from qbittorrentapi.torrents import TorrentDictionary

from trackers.settings import configured_value
from .base import TorrentClient

class TransmissionAddResult(Enum):
    """Outcome of Transmission RPC, including a successful retry without labels."""

    ADDED = auto()
    ADDED_WITHOUT_LABELS = auto()
    FAILED = auto()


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
