#!/usr/bin/env python3
# -*- coding: utf-8 -*-

from collections.abc import Mapping
from enum import Enum, auto
from typing import Any

from trackers.settings import QBT_UPDATE_STATE_SECTION, shared_defaults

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


class UpdateStatePolicy:
    """Read, validate and classify qBittorrent replacement state policy."""

    def __init__(self, overrides: Any) -> None:
        self.overrides = overrides
        self._cache: dict[str, UpdateStateAction] | None = None

    def actions(self) -> dict[str, UpdateStateAction]:
        """Return configured actions, validating local overrides on first use."""
        if self._cache is not None:
            return self._cache

        defaults = shared_defaults()
        if not defaults.has_section(QBT_UPDATE_STATE_SECTION):
            raise ValueError('missing packaged qBittorrent update-state defaults')
        policy = {key.lower(): value.strip().casefold()
                  for key, value in defaults.items(QBT_UPDATE_STATE_SECTION)}
        local = self.overrides or {}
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
        self._cache = result
        return result

    @staticmethod
    def normalized_state_category(torrent: Mapping[str, Any]) -> str:
        """Map a qBittorrent raw state to a stable policy category."""
        raw_state = str(torrent.get('state') or '').strip().casefold()
        category = _RAW_UPDATE_STATES.get(raw_state, 'unknown')
        # Stopped states take priority over progress so completed data stays stopped.
        if category in ('downloading', 'seeding') and _completed_progress(torrent):
            return 'completed'
        return category

    def action(self, torrent: Mapping[str, Any]) -> UpdateStateAction:
        """Return the configured action for a qBittorrent record."""
        category = self.normalized_state_category(torrent)
        return self.actions()[category]
