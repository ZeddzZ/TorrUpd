"""Torrent client implementations and shared client interfaces."""

from .base import TOPIC_PATTERN, TorrentClient, parse_topic, topic_key
from .qbittorrent import HashPresence, QBT, ReplacementResult, torrent_infohash
from .transmission import TM, TransmissionAddResult
from .update_state import UpdateStateAction, UpdateStatePolicy

__all__ = [
    'TOPIC_PATTERN', 'TorrentClient', 'parse_topic', 'topic_key',
    'HashPresence', 'QBT', 'ReplacementResult', 'torrent_infohash',
    'TM', 'TransmissionAddResult', 'UpdateStateAction', 'UpdateStatePolicy',
]
