"""Acceptance tests for configurable qBittorrent replacement actions."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import client
from torrent_clients import qbittorrent
import config
import torrent_updater as updater
from _fixtures import ConfigFixture, metainfo


class UpdateStateContracts(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        waits = patch.object(qbittorrent.time, 'sleep')
        waits.start()
        self.addCleanup(waits.stop)
        self.old = metainfo(b'old')
        self.new = metainfo(b'new')
        self.old_hash = client.torrent_infohash(self.old)
        self.new_hash = client.torrent_infohash(self.new)
        self.api = Mock()
        self.previous = dict(hash=self.old_hash, name='old', state='downloading',
                             progress=0.5, category='tv', tags='', save_path='/downloads')
        self.present = {self.old_hash: self.previous}
        self.forced = set()
        self.api.torrents_info.side_effect = self.info
        self.api.torrents_export.return_value = self.old
        self.api.torrents_delete.side_effect = self.delete
        self.api.torrents_add.side_effect = self.add
        self.api.torrents_start.side_effect = self.start
        self.api.torrents_stop.side_effect = self.stop
        self.api.torrents_set_force_start.side_effect = self.force_start
        self.data = dict(tracker='rutor', topic_id='123', path='/downloads',
                         state='downloading', category='tv', tags='',
                         backup_dir=self.directory.name, attempts=1, retry_delay=0)
        self.wrapper = self.make_client()

    def make_client(self, overrides=None):
        auth = dict(host='http://qbittorrent.invalid', username='', password='')
        if overrides is not None:
            auth['update_state'] = overrides
        with patch.object(qbittorrent, 'QBT_Client', return_value=self.api):
            return client.QBT(auth)

    def info(self, *, torrent_hashes=None):
        if torrent_hashes is None:
            return list(self.present.values())
        return [self.present[torrent_hashes]] if torrent_hashes in self.present else []

    def delete(self, *, torrent_hashes, delete_files):
        self.assertFalse(delete_files)
        self.present.pop(torrent_hashes, None)

    def add(self, **options):
        torrent_hash = client.torrent_infohash(options['torrent_files'])
        self.present[torrent_hash] = dict(self.previous, hash=torrent_hash, state='stoppedDL')

    def start(self, *, torrent_hashes):
        self.present[torrent_hashes]['state'] = 'forcedDL' if torrent_hashes in self.forced else 'downloading'

    def stop(self, *, torrent_hashes):
        self.present[torrent_hashes]['state'] = 'stoppedDL'

    def force_start(self, *, torrent_hashes, enable=True):
        if enable:
            self.forced.add(torrent_hashes)
            self.present[torrent_hashes]['state'] = 'forcedDL'
        else:
            self.forced.discard(torrent_hashes)

    def state(self, state, progress=0.5):
        self.previous.update(state=state, progress=progress)
        self.data['state'] = state

    def replace(self):
        return self.wrapper.replace_torrent(self.new, self.previous, self.data)

    def test_legacy_config_starts_running_queued_stalled_and_completed_torrents(self):
        for state, progress in [('downloading', .5), ('uploading', 1),
                                ('stalledUP', 1), ('stalledDL', .5),
                                ('queuedUP', 1), ('queuedDL', .5)]:
            with self.subTest(state=state):
                self.state(state, progress)
                self.present = {self.old_hash: self.previous}
                self.assertIs(self.replace(), client.ReplacementResult.UPDATED)
                self.assertEqual(self.present[self.new_hash]['state'], 'downloading')

    def test_stopped_and_paused_take_priority_over_completed_progress(self):
        for state in ('stoppedUP', 'stoppedDL', 'pausedUP', 'pausedDL'):
            with self.subTest(state=state):
                self.state(state, 1)
                self.present = {self.old_hash: self.previous}
                self.api.torrents_start.reset_mock()
                self.api.torrents_stop.reset_mock()
                self.api.torrents_set_force_start.reset_mock()
                self.assertIs(self.replace(), client.ReplacementResult.UPDATED)
                self.api.torrents_start.assert_not_called()
                self.api.torrents_stop.assert_not_called()
                self.api.torrents_set_force_start.assert_not_called()
                self.assertEqual(self.present[self.new_hash]['state'], 'stoppedDL')

    def test_forced_states_preserve_forced_start(self):
        for state in ('forcedUP', 'forcedDL'):
            with self.subTest(state=state):
                self.state(state)
                self.present = {self.old_hash: self.previous}
                self.assertIs(self.replace(), client.ReplacementResult.UPDATED)
                self.assertEqual(self.present[self.new_hash]['state'], 'forcedDL')

    def test_unstable_or_unsafe_states_keep_original_without_backup_or_mutation(self):
        for state in ('checkingUP', 'checkingDL', 'checkingResumeData', 'moving',
                      'allocating', 'metaDL', 'forcedMetaDL', 'error', 'missingFiles',
                      'unknown', 'futureState'):
            with self.subTest(state=state):
                self.state(state)
                self.present = {self.old_hash: self.previous}
                self.api.reset_mock()
                with self.assertLogs(level='INFO') as logs:
                    result = self.replace()
                self.assertIsNot(result, client.ReplacementResult.UPDATED)
                self.assertIn(self.old_hash, self.present)
                self.api.torrents_export.assert_not_called()
                self.api.torrents_delete.assert_not_called()
                self.api.torrents_add.assert_not_called()
                self.assertFalse(list(Path(self.directory.name).glob('*.torrent')))
                self.assertTrue(any('defer' in line.lower() or 'skip' in line.lower() for line in logs.output))

    def test_local_actions_override_only_the_selected_group(self):
        self.wrapper = self.make_client({'downloading': 'STOP', 'completed': 'stop'})
        self.state('downloading')
        self.assertIs(self.replace(), client.ReplacementResult.UPDATED)
        self.assertEqual(self.present[self.new_hash]['state'], 'stoppedDL')
        self.present = {self.old_hash: self.previous}
        self.state('uploading', 1)
        self.assertIs(self.replace(), client.ReplacementResult.UPDATED)
        self.assertEqual(self.present[self.new_hash]['state'], 'stoppedDL')

    def test_active_states_can_be_configured_to_defer_or_skip(self):
        for action in ('defer', 'skip'):
            with self.subTest(action=action):
                self.wrapper = self.make_client({'downloading': action})
                self.state('downloading')
                with self.assertLogs(level='INFO') as logs:
                    result = self.replace()
                self.assertIsNot(result, client.ReplacementResult.UPDATED)
                self.assertIn(self.old_hash, self.present)
                self.api.torrents_export.assert_not_called()
                self.api.torrents_delete.assert_not_called()
                self.api.torrents_add.assert_not_called()
                self.assertTrue(any(action in line.lower() for line in logs.output))

    def test_rollback_restores_original_state_even_when_new_action_is_stop(self):
        for state, group, expected in [('downloading', 'downloading', 'downloading'),
                                       ('forcedUP', 'forced', 'forcedDL')]:
            with self.subTest(state=state):
                self.wrapper = self.make_client({group: 'stop'})
                self.state(state)
                self.present = {self.old_hash: self.previous}

                def reject_new(**options):
                    if client.torrent_infohash(options['torrent_files']) == self.old_hash:
                        self.add(**options)

                self.api.torrents_add.side_effect = reject_new
                self.assertIs(self.replace(), client.ReplacementResult.ROLLED_BACK)
                self.assertEqual(self.present[self.old_hash]['state'], expected)

    def test_invalid_policy_is_rejected_before_constructing_rpc_client(self):
        for overrides in ({'downloading': 'fixture-secret'}, {'typo': 'start'},
                          {'checking': 'start'}, {'missing_files': 'force_start'}):
            with self.subTest(overrides=overrides), patch.object(qbittorrent, 'QBT_Client') as api:
                with self.assertRaises(ValueError) as caught:
                    client.QBT(dict(host='http://qbittorrent.invalid', username='', password='',
                                    update_state=overrides))
                self.assertNotIn('fixture-secret', str(caught.exception))
                api.assert_not_called()

    def run_updater(self, dry_run=True):
        fresh = SimpleNamespace(fingerprint=self.new_hash, display_id='123', session=None,
                                download_torrent=Mock(return_value=self.new))
        self.wrapper.get_torrent_by_topic = Mock(return_value=dict(self.previous, state='downloading'))
        conf = SimpleNamespace(client=self.wrapper, tracker_ids={'rutor': ['123']},
                               auth={'rutor': {'attempts': 1}}, dry_run=dry_run,
                               work_dir=self.directory.name, network={})
        updater.run_through_tracker(conf, {'rutor': None}, 'rutor',
                                    {'rutor': {'incarnation': Mock(return_value=fresh),
                                               'fingerprint': 'hash'}})

    def test_dry_run_uses_live_stopped_state_and_reports_stop_without_writes(self):
        self.state('stoppedUP', 1)
        with self.assertLogs(level='INFO') as logs:
            self.run_updater()
        self.api.torrents_info.assert_called()
        self.assertTrue(any('stop' in line.lower() for line in logs.output))
        self.api.torrents_export.assert_not_called()
        self.api.torrents_delete.assert_not_called()
        self.api.torrents_add.assert_not_called()
        self.api.torrents_start.assert_not_called()

    def test_dry_run_defers_a_live_moving_torrent_without_proposing_replacement(self):
        self.state('moving')
        with self.assertLogs(level='INFO') as logs:
            self.run_updater()
        self.assertTrue(any('defer' in line.lower() for line in logs.output))
        self.assertFalse(any('would remove' in line for line in logs.output))
        self.api.torrents_export.assert_not_called()
        self.api.torrents_delete.assert_not_called()

    def test_refresh_failure_does_not_fall_back_to_stale_state(self):
        for dry_run in (True, False):
            for failure in (RuntimeError('fixture-secret'), []):
                with self.subTest(dry_run=dry_run, failure=type(failure).__name__):
                    self.api.torrents_info.side_effect = None
                    if isinstance(failure, Exception):
                        self.api.torrents_info.side_effect = failure
                    else:
                        self.api.torrents_info.return_value = failure
                    with self.assertLogs(level='ERROR') as logs:
                        self.run_updater(dry_run=dry_run)
                    self.api.torrents_export.assert_not_called()
                    self.api.torrents_delete.assert_not_called()
                    self.assertFalse(any('would remove' in line for line in logs.output))


class UpdateStateConfigurationContracts(ConfigFixture, unittest.TestCase):
    def test_local_conf_overrides_reach_qbittorrent_and_preserve_legacy_loading(self):
        self.create_settings()
        self.update.write_text('', encoding='utf-8')
        with self.settings.open('a', encoding='utf-8') as stream:
            stream.write('\n[qBittorrent.UpdateState]\ndownloading = stop\n')
        api = Mock()
        api.torrents_info.return_value = []
        with patch.object(qbittorrent, 'QBT_Client', return_value=api):
            loaded = config.Conf()
        self.assertEqual(loaded.client.auth['update_state']['downloading'], 'stop')

    def test_inactive_qbittorrent_policy_does_not_block_transmission(self):
        self.create_settings(torrent_client='Transmission')
        self.update.write_text('', encoding='utf-8')
        with self.settings.open('a', encoding='utf-8') as stream:
            stream.write('\n[qBittorrent.UpdateState]\ndownloading = fixture-secret\n')
        with patch.object(config, 'TM', return_value=Mock(all_topics=Mock(return_value={}))):
            loaded = config.Conf()
        self.assertEqual(loaded.source, 'client')


if __name__ == '__main__':
    unittest.main()
