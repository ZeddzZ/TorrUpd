#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""Compatibility imports for callers of the original client module."""

# Keep legacy module attributes available while implementations live in
# torrent_clients. These are re-exports, not wrappers, so public type identity
# remains the same across both import paths.
import time

from qbittorrentapi import Client as QBT_Client
from transmission_rpc import Client as TM_Client

from torrent_clients import (
    TOPIC_PATTERN,
    HashPresence,
    QBT,
    ReplacementResult,
    TM,
    TorrentClient,
    TransmissionAddResult,
    UpdateStateAction,
    UpdateStatePolicy,
    parse_topic,
    topic_key,
    torrent_infohash,
)

__all__ = [
    'TOPIC_PATTERN', 'HashPresence', 'QBT', 'QBT_Client', 'ReplacementResult',
    'TM', 'TM_Client', 'TorrentClient', 'TransmissionAddResult',
    'UpdateStateAction', 'UpdateStatePolicy', 'parse_topic', 'topic_key',
    'torrent_infohash',
]
