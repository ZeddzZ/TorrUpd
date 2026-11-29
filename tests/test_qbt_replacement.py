"""Replacement acceptance tests with a stateful qBittorrent API boundary."""

import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import client
from torrent_clients import qbittorrent
from client import HashPresence, ReplacementResult
import torrent_updater as updater
from bencoder import bencode


class QBTReplacementTests(unittest.TestCase):
    def setUp(self):
        self.module = client
        self.bencode = bencode
        self.old = self.metainfo(b'old payload')
        self.new = self.metainfo(b'new payload')
        self.old_hash = self.module.torrent_infohash(self.old)
        self.new_hash = self.module.torrent_infohash(self.new)
        self.previous = dict(hash=self.old_hash, name='release', save_path='/downloads',
                             category='TV', tags='keep, custom', state='stoppedUP')
        self.data = dict(path='/downloads', category='TV', tags='keep, custom',
                         state='stoppedUP', tracker='rutracker', topic_id='123', display_id='123')
        self.present = {self.old_hash: dict(self.previous)}
        self.events = []
        self.mode = 'ok'
        self.backup_dir = TemporaryDirectory()
        self.addCleanup(self.backup_dir.cleanup)
        self.data['backup_dir'] = self.backup_dir.name
        self.api = Mock()
        self.api.torrents_export.side_effect = self.export
        self.api.torrents_info.side_effect = self.info
        self.api.torrents_delete.side_effect = self.delete
        self.api.torrents_add.side_effect = self.add
        self.api.torrents_start.side_effect = self.start
        self.api.torrents_resume.side_effect = self.start
        self.api.torrents.set_force_start.side_effect = self.force_start
        self.api.torrents_set_force_start.side_effect = self.force_start
        self.client = self.module.QBT.__new__(self.module.QBT)
        self.module.TorrentClient.__init__(self.client, {})
        self.client.client = self.api
        self.client.force_state = 'forcedUP'
        self.sleep = patch.object(qbittorrent.time, 'sleep')
        self.wait = self.sleep.start()
        self.addCleanup(self.sleep.stop)

    def metainfo(self, payload):
        info = {b'name': b'release', b'length': len(payload), b'piece length': 16384,
                b'pieces': hashlib.sha1(payload).digest()}
        return self.bencode({b'info': info})

    def export(self, *args, **kwargs):
        self.events.append('export')
        return self.old

    def info(self, *args, **kwargs):
        selected = kwargs.get('torrent_hashes')
        if selected is None and args:
            selected = args[0]
        if not selected:
            return list(self.present.values())
        return [self.present[selected]] if selected in self.present else []

    def delete(self, *args, **kwargs):
        self.assertIs(kwargs.get('delete_files'), False)
        key = kwargs.get('torrent_hashes')
        self.events.append(('delete', key))
        self.present.pop(key, None)

    def add(self, *args, **kwargs):
        payload = kwargs['torrent_files']
        key = self.module.torrent_infohash(payload)
        self.events.append(('add', key))
        if key == self.new_hash:
            if self.mode == 'raise':
                raise RuntimeError('injected add failure')
            if self.mode in ('silent', 'both-fail', 'rollback-lost-response'):
                return 'Fails.'
        elif self.mode == 'both-fail':
            raise RuntimeError('injected rollback failure')
        stopped = kwargs.get('is_stopped', kwargs.get('is_paused', False))
        self.present[key] = dict(hash=key, name=kwargs.get('rename') or 'release', save_path=kwargs['save_path'],
                                 category=kwargs.get('category', ''), tags=kwargs.get('tags', ''),
                                 state='stoppedUP' if stopped else 'stalledUP')
        if key == self.new_hash and self.mode == 'accepted-then-error':
            raise RuntimeError('response lost after acceptance')
        if key == self.old_hash and self.mode == 'rollback-lost-response':
            raise RuntimeError('response lost after rollback acceptance')
        return 'Ok.'

    def start(self, *args, **kwargs):
        key = kwargs.get('torrent_hashes')
        self.present[key]['state'] = 'stalledUP'

    def force_start(self, *args, **kwargs):
        key = kwargs.get('torrent_hashes')
        self.present[key]['state'] = 'forcedUP'

    def replace(self, torrent=None):
        return self.client.replace_torrent(
            torrent=self.new if torrent is None else torrent,
            previous=self.previous, data=self.data)

    def test_confirmed_replacement_preserves_metadata(self):
        self.assertIs(self.replace(), ReplacementResult.UPDATED)
        self.assertNotIn(self.old_hash, self.present)
        self.assertIn(self.new_hash, self.present)
        restored = self.present[self.new_hash]
        self.assertEqual((restored['save_path'], restored['category'], restored['tags']),
                         ('/downloads', 'TV', 'keep, custom'))
        self.assertEqual(self.events[0], 'export')
        self.assertEqual(self.events[1], ('delete', self.old_hash))
        added = self.api.torrents_add.call_args.kwargs
        self.assertTrue(added.get('is_paused') or added.get('is_stopped'))
        self.assertEqual(list(Path(self.backup_dir.name).rglob('*.torrent')), [])

    def test_add_failures_restore_old_torrent_and_stopped_state(self):
        for mode in ('raise', 'silent'):
            with self.subTest(mode=mode):
                self.mode = mode
                self.previous['name'] = 'custom release title'
                self.present = {self.old_hash: dict(self.previous)}
                self.assertIs(self.replace(), ReplacementResult.ROLLED_BACK)
                self.assertNotIn(self.new_hash, self.present)
                self.assertIn(self.old_hash, self.present)
                restored = self.present[self.old_hash]
                self.assertEqual((restored['save_path'], restored['category'], restored['tags']),
                                 ('/downloads', 'TV', 'keep, custom'))
                self.assertIn(restored['state'], ('stoppedUP', 'pausedUP'))
                self.assertEqual(restored['name'], 'custom release title')
                self.assertEqual(list(Path(self.backup_dir.name).rglob('*.torrent')), [])

    def test_accepted_add_with_lost_response_is_confirmed_without_rollback(self):
        self.mode = 'accepted-then-error'
        self.assertIs(self.replace(), ReplacementResult.UPDATED)
        self.assertIn(self.new_hash, self.present)
        self.assertNotIn(self.old_hash, self.present)
        self.assertNotIn(('add', self.old_hash), self.events)

    def test_export_failure_keeps_original_before_any_delete(self):
        self.api.torrents_export.side_effect = RuntimeError('export unavailable')
        self.assertIs(self.replace(), ReplacementResult.SKIPPED)
        self.assertIn(self.old_hash, self.present)
        self.api.torrents_delete.assert_not_called()
        self.api.torrents_add.assert_not_called()

    def test_exported_hash_mismatch_keeps_original(self):
        self.api.torrents_export.side_effect = None
        self.api.torrents_export.return_value = self.new
        self.assertIs(self.replace(), ReplacementResult.SKIPPED)
        self.assertIn(self.old_hash, self.present)
        self.api.torrents_delete.assert_not_called()

    def test_failed_rollback_reports_failure_and_never_claims_success(self):
        self.mode = 'both-fail'
        with self.assertLogs(level='ERROR') as captured:
            self.assertIs(self.replace(), ReplacementResult.NEEDS_REVIEW)
        self.assertNotIn(self.old_hash, self.present)
        self.assertNotIn(self.new_hash, self.present)
        self.assertTrue(any('restor' in line.lower() or 'rollback' in line.lower()
                            for line in captured.output))
        backups = list(Path(self.backup_dir.name).rglob('*.torrent'))
        self.assertTrue(backups)
        self.assertTrue(any(file.read_bytes() == self.old for file in backups))

    def test_same_hash_never_removes_existing_torrent(self):
        self.assertIs(self.replace(self.old), ReplacementResult.SKIPPED)
        self.assertIn(self.old_hash, self.present)
        self.api.torrents_delete.assert_not_called()
        self.api.torrents_add.assert_not_called()

    def test_invalid_metainfo_and_unavailable_backup_directory_keep_original(self):
        self.assertIs(self.replace(b'not a torrent'), ReplacementResult.SKIPPED)
        self.data['backup_dir'] = str(Path(self.backup_dir.name) / 'missing')
        self.assertIs(self.replace(), ReplacementResult.SKIPPED)
        self.assertIn(self.old_hash, self.present)
        self.api.torrents_delete.assert_not_called()
        self.api.torrents_add.assert_not_called()

    def test_preexisting_new_hash_is_not_overwritten(self):
        self.present[self.new_hash] = dict(self.previous, hash=self.new_hash)
        self.assertIs(self.replace(), ReplacementResult.SKIPPED)
        self.assertIn(self.old_hash, self.present)
        self.assertIn(self.new_hash, self.present)
        self.api.torrents_delete.assert_not_called()
        self.api.torrents_add.assert_not_called()

    def test_unknown_state_after_add_retains_backup_without_blind_restore(self):
        original_info = self.info

        def observed(*args, **kwargs):
            if any(isinstance(event, tuple) and event[0] == 'add' for event in self.events):
                raise RuntimeError('connection unavailable after add')
            return original_info(*args, **kwargs)

        self.api.torrents_info.side_effect = observed
        self.assertIs(self.replace(), ReplacementResult.NEEDS_REVIEW)
        self.assertNotIn(('add', self.old_hash), self.events)
        backups = list(Path(self.backup_dir.name).rglob('*.torrent'))
        self.assertTrue(backups)
        self.assertTrue(any(file.read_bytes() == self.old for file in backups))

    def test_ambiguous_delete_retains_backup_without_adding_either_torrent(self):
        original_info = self.info

        def uncertain_delete(*args, **kwargs):
            self.delete(*args, **kwargs)
            raise RuntimeError('delete response lost')

        def observed(*args, **kwargs):
            if any(isinstance(event, tuple) and event[0] == 'delete' for event in self.events):
                raise RuntimeError('state unavailable after deletion')
            return original_info(*args, **kwargs)

        self.api.torrents_delete.side_effect = uncertain_delete
        self.api.torrents_info.side_effect = observed
        self.assertIs(self.replace(), ReplacementResult.NEEDS_REVIEW)
        self.api.torrents_add.assert_not_called()
        self.assertTrue(list(Path(self.backup_dir.name).rglob('*.torrent')))

    def test_unconfirmed_delete_retains_backup_for_a_late_completion(self):
        self.api.torrents_delete.side_effect = None
        self.assertIs(self.replace(), ReplacementResult.NEEDS_REVIEW)
        self.api.torrents_add.assert_not_called()
        self.assertIn(self.old_hash, self.present)
        self.assertTrue(list(Path(self.backup_dir.name).rglob('*.torrent')))

    def test_restore_accepted_with_lost_response_is_confirmed(self):
        self.mode = 'rollback-lost-response'
        self.assertIs(self.replace(), ReplacementResult.ROLLED_BACK)
        self.assertIn(self.old_hash, self.present)
        self.assertNotIn(self.new_hash, self.present)
        self.assertEqual(list(Path(self.backup_dir.name).rglob('*.torrent')), [])

    def test_force_start_is_restored_after_rollback(self):
        for state in ('forcedUP', 'forcedDL'):
            with self.subTest(state=state):
                self.data['state'] = self.previous['state'] = state
                self.present = {self.old_hash: dict(self.previous)}
                self.mode = 'raise'
                self.assertIs(self.replace(), ReplacementResult.ROLLED_BACK)
                self.assertEqual(self.present[self.old_hash]['state'], 'forcedUP')

    def test_unconfirmed_running_state_retains_backup(self):
        self.data['state'] = self.previous['state'] = 'downloading'
        self.present[self.old_hash]['state'] = 'downloading'
        self.api.torrents_start.side_effect = RuntimeError('start unavailable')
        self.assertIs(self.replace(), ReplacementResult.NEEDS_REVIEW)
        self.assertIn(self.new_hash, self.present)
        self.assertTrue(list(Path(self.backup_dir.name).rglob('*.torrent')))

    def test_automatic_management_keeps_the_explicit_save_path(self):
        self.previous['auto_tmm'] = self.data['auto_tmm'] = True
        self.assertIs(self.replace(), ReplacementResult.UPDATED)
        options = self.api.torrents_add.call_args.kwargs
        self.assertTrue(options['use_auto_torrent_management'])
        self.assertEqual(options['save_path'], self.previous['save_path'])
        self.assertEqual(options['download_path'], self.previous['save_path'])
        self.assertTrue(options['use_download_path'])

    def test_polling_uses_configured_attempts_and_retry_delay(self):
        self.data.update(attempts=2, retry_delay=0.25)
        self.mode = 'silent'
        self.assertIs(self.replace(), ReplacementResult.ROLLED_BACK)
        self.wait.assert_called_once_with(0.25)
        self.assertIn(self.old_hash, self.present)

    def test_hash_polling_reports_presence_and_absence_after_one_observation(self):
        for key, expected in ((self.old_hash, HashPresence.PRESENT),
                              (self.new_hash, HashPresence.ABSENT)):
            with self.subTest(expected=expected):
                self.api.torrents_info.reset_mock()
                result = self.client._wait_for_hash(key, self.data, expected, attempts=1)
                self.assertIs(result, expected)
                self.api.torrents_info.assert_called_once_with(torrent_hashes=key)
        self.wait.assert_not_called()

    def test_hash_polling_returns_last_observation_when_expected_state_never_arrives(self):
        self.data.update(attempts=2, retry_delay=0.25)
        result = self.client._wait_for_hash(self.old_hash, self.data, HashPresence.ABSENT)
        self.assertIs(result, HashPresence.PRESENT)
        self.assertEqual(self.api.torrents_info.call_count, 2)
        self.wait.assert_called_once_with(0.25)

    def test_hash_polling_distinguishes_unknown_from_absent(self):
        self.data.update(attempts=2, retry_delay=0.25)
        self.api.torrents_info.side_effect = RuntimeError('lookup unavailable')
        result = self.client._wait_for_hash(self.new_hash, self.data, HashPresence.PRESENT)
        self.assertIs(result, HashPresence.UNKNOWN)
        self.assertEqual(self.api.torrents_info.call_count, 2)
        self.wait.assert_called_once_with(0.25)


    def test_preflight_attempts_can_confirm_a_transient_lookup_before_replacement(self):
        with patch.object(qbittorrent, 'QBT_Client', return_value=self.api):
            self.client = client.QBT({'host': 'http://qbittorrent.invalid',
                                      'username': '', 'password': '', 'preflight_attempts': 2})
        self.data.update(attempts=2, retry_delay=0.125)
        original_info = self.info
        first_new_lookup = True

        def observed(*args, **kwargs):
            nonlocal first_new_lookup
            if kwargs.get('torrent_hashes') == self.new_hash and first_new_lookup:
                first_new_lookup = False
                raise RuntimeError('transient preflight connection error')
            return original_info(*args, **kwargs)

        self.api.torrents_info.side_effect = observed
        self.assertIs(self.replace(), ReplacementResult.UPDATED)
        self.assertIn(self.new_hash, self.present)
        self.wait.assert_called_once_with(0.125)

    def run_updates(self, dry_run=False, refreshed=None):
        config = SimpleNamespace(client=self.client, tracker_ids={'rutracker': ['123']},
                                 auth={'rutracker': {'url': 'https://rutracker.invalid'}},
                                 dry_run=dry_run, work_dir=self.backup_dir.name,
                                 network={'attempts': 2, 'retry_delay': 0.25})
        self.client.get_torrent_by_topic = Mock(return_value=self.previous)
        self.client.refresh_torrent = Mock(return_value=refreshed or self.previous)
        fresh = SimpleNamespace(fingerprint=self.new_hash, display_id='123', session=None,
                                download_torrent=Mock(return_value=self.new))
        updater.run_through_tracker(config, {'rutracker': None}, 'rutracker',
                                    {'rutracker': {'incarnation': Mock(return_value=fresh),
                                               'fingerprint': 'hash'}})

    def test_updater_uses_rollback_boundary_and_reports_failed_replacement(self):
        refreshed = dict(self.previous, save_path='/changed/path', tags='fresh', auto_tmm=True)
        with patch.object(self.client, 'replace_torrent', return_value=ReplacementResult.ROLLED_BACK, create=True) as replace, \
                self.assertLogs(level='INFO') as captured:
            self.run_updates(refreshed=refreshed)
        replace.assert_called_once()
        self.assertIs(replace.call_args.args[1], refreshed)
        options = replace.call_args.args[2]
        self.assertEqual((options['path'], options['tags'], options['auto_tmm']),
                         ('/changed/path', 'fresh', True))
        self.assertEqual((options['attempts'], options['retry_delay']), (2, 0.25))
        self.api.torrents_delete.assert_not_called()
        self.assertFalse(any('updated successfully' in line for line in captured.output))

    def test_updater_dry_run_does_not_call_replacement_or_export(self):
        with patch.object(self.client, 'replace_torrent', create=True) as replace:
            self.run_updates(dry_run=True)
        replace.assert_not_called()
        self.api.torrents_export.assert_not_called()
        self.api.torrents_delete.assert_not_called()


if __name__ == '__main__':
    unittest.main()
