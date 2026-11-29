"""Characterization tests for the upstream update flow."""

from bencoder import bencode
from configparser import ConfigParser
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

import config
import torrent_updater as updater
from client import TransmissionAddResult
from trackers import cloudflare, feed as feed_module
from trackers.registry import discover_trackers

from _fixtures import ConfigFixture, metainfo


class MainContracts(ConfigFixture, unittest.TestCase):
    def test_main_prepares_rss_refreshes_cookie_and_dry_run_skips_client_writes(self):
        self.create_settings()
        self.update.write_text('', encoding='utf-8')
        rss_match = {'topic_id': '456', 'size': '2000', 'download_url': 'https://teamhd.invalid/token',
                     'name': 'teamhd-new'}

        class FakeTracker:
            instances = []

            def __init__(self, *, auth, topic_id, session):
                self.display_id = topic_id['topic_id'] if isinstance(topic_id, dict) else topic_id
                self.session = session
                self.fingerprint = '2000' if isinstance(topic_id, dict) else 'new-fingerprint'
                self.downloads = 0
                self.instances.append(self)

            def download_torrent(self):
                self.downloads += 1
                return metainfo(b'updated-release')

        class FakeLoginTracker(FakeTracker):
            @staticmethod
            def login_url_and_params(auth):
                return 'https://rutracker.invalid/login', {'username': 'synthetic'}

        class FakeFeed(dict):
            status = 200

        rss_feed = FakeFeed(entries=[{
                'id': 'https://teamhd.invalid/details/456',
                'links': [{'length': '2000'}],
                'link': rss_match['download_url'],
                'title': 'teamhd-new',
            }])

        torrent_client = Mock()
        torrent_client.all_topics.return_value = {'teamhd': ['456', '789'], 'rutracker': ['123']}
        torrent_client.skip_tags = set()
        torrent_client.skipped.return_value = False
        current = {
            ('teamhd', '456'): {'hash': 'TEAM-OLD', 'total_size': 1000, 'name': 'teamhd-old',
                                'save_path': '/media/teamhd', 'category': 'tv', 'tags': '', 'state': 'paused'},
            ('rutracker', '123'): {'hash': 'old-fingerprint', 'name': 'rutracker-old',
                                   'save_path': '/media/rutracker', 'category': 'anime', 'tags': '',
                                   'state': 'paused'},
        }
        torrent_client.get_torrent_by_topic.side_effect = lambda tracker, topic: current.get(
            (tracker, topic['topic_id'] if isinstance(topic, dict) else topic)
        )
        definitions = discover_trackers()
        definitions['teamhd'] = replace(definitions['teamhd'], adapter=FakeTracker)
        definitions['rutracker'] = replace(definitions['rutracker'], adapter=FakeLoginTracker)

        with patch.object(config, 'work_dir', return_value=str(self.work_dir)), \
                patch.object(config, 'QBT', return_value=torrent_client), \
                patch.object(config, 'discover_trackers', return_value=definitions), \
                patch.object(updater, 'setup_logging'), \
                patch.object(updater, 'log_file_path', return_value=str(self.work_dir / 'run.log')), \
                patch.object(feed_module, 'feed_parse', return_value=rss_feed) as parse_feed, \
                patch.object(cloudflare.requests, 'get') as tracker_http, \
                patch.object(cloudflare, 'solve_login_via_flaresolverr',
                             return_value=('refreshed-synthetic-cookie', 'refreshed-synthetic-agent')) as solve_login, \
                patch.object(updater, 'requests') as http, \
                self.assertLogs(level='INFO') as captured:
            tracker_http.return_value.status_code = 403
            http.get.return_value.status_code = 200
            updater.main()

        parse_feed.assert_called_once_with('https://teamhd.org/rss.php?feed=dl&passkey=sample-passkey')
        tracker_http.assert_called_once()
        self.assertEqual(tracker_http.call_args.args[0], 'https://rutracker.org')
        solve_login.assert_called_once()
        saved = ConfigParser(interpolation=None)
        saved.read(self.settings)
        self.assertEqual((saved['RuTracker']['cookie'], saved['RuTracker']['useragent']),
                         ('refreshed-synthetic-cookie', 'refreshed-synthetic-agent'))
        self.assertEqual(torrent_client.get_torrent_by_topic.call_count, 2)
        torrent_client.get_torrent_by_topic.assert_has_calls(
            [call('rutracker', '123'), call('teamhd', rss_match)], any_order=True
        )
        self.assertCountEqual([instance.display_id for instance in FakeTracker.instances], ['123', '456'])
        self.assertEqual([instance.downloads for instance in FakeTracker.instances], [1, 1])
        dry_run_messages = [line for line in captured.output if 'DRY RUN — would remove' in line]
        self.assertEqual(len(dry_run_messages), 2)
        self.assertTrue(any('[rutracker] topic 123:' in line for line in dry_run_messages))
        self.assertTrue(any('[teamhd] topic 456:' in line for line in dry_run_messages))
        self.assertTrue(any('[teamhd] reachable, checking 1 topic(s)' in line for line in captured.output))
        torrent_client.refresh_torrent.assert_not_called()
        torrent_client.remove_torrent.assert_not_called()
        torrent_client.add_torrent.assert_not_called()


class DownloadContracts(unittest.TestCase):
    def test_none_then_valid_payload_uses_the_next_existing_attempt(self):
        torrent = metainfo()
        adapter = Mock()
        adapter.download_torrent.side_effect = [None, torrent]
        with self.assertLogs(level='WARNING'):
            result = updater.get_torrent(adapter, 'rutracker', '123', attempts=3)
        self.assertEqual(result, ('new-release', torrent))
        self.assertEqual(adapter.download_torrent.call_count, 2)

    def test_legacy_empty_bytes_then_valid_payload_are_still_supported(self):
        torrent = metainfo()
        adapter = Mock()
        adapter.download_torrent.side_effect = [b'', torrent]
        with self.assertLogs(level='WARNING'):
            result = updater.get_torrent(adapter, 'rutracker', '123', attempts=3)
        self.assertEqual(result, ('new-release', torrent))
        self.assertEqual(adapter.download_torrent.call_count, 2)

    def test_invalid_payloads_exhaust_exactly_the_requested_attempts(self):
        invalid = [
            None, b'', b'<html>unavailable</html>', bencode({}),
            bencode({b'info': []}), bencode({b'info': {}}),
            bencode({b'info': {b'name': 1}}), bencode({b'info': {b'name': b''}}),
            bencode({b'info': {b'name': b'\xff'}}),
        ]
        for payload in invalid:
            with self.subTest(payload=payload):
                adapter = Mock()
                adapter.download_torrent.return_value = payload
                with self.assertLogs(level='WARNING') as captured:
                    result = updater.get_torrent(adapter, 'rutracker', '123', attempts=2)
                self.assertEqual(result, (None, None))
                self.assertEqual(adapter.download_torrent.call_count, 2)
                self.assertTrue(any('after 2 attempts' in line for line in captured.output))



class UpdaterContracts(unittest.TestCase):
    def setUp(self):
        self.topic = '123'
        self.torrent = metainfo()
        self.current = {'hash': 'OLDHASH', 'name': 'old-release', 'save_path': '/old/path',
                        'tags': 'one', 'category': 'old', 'state': 'forcedUP', 'total_size': 1000}
        self.updated = {**self.current, 'save_path': '/fresh/path', 'tags': 'one,two', 'category': 'anime'}
        self.client = Mock(spec=['get_torrent_by_topic', 'skipped', 'skip_tags', 'refresh_torrent',
                                 'remove_torrent', 'add_torrent'])
        self.client.get_torrent_by_topic.return_value = self.current
        self.client.skipped.return_value = False
        self.client.refresh_torrent.return_value = self.updated
        self.client.add_torrent.return_value = TransmissionAddResult.ADDED
        self.tracker = Mock(fingerprint='newhash', display_id=self.topic, cf_blocked=False)
        self.tracker.download_torrent.return_value = self.torrent
        self.new_tracker = Mock(return_value=self.tracker)

    def run_update(self, *, name='rutracker', fingerprint='hash', dry_run=False, topics=None):
        conf = SimpleNamespace(tracker_ids={name: topics if topics is not None else [self.topic]},
                               client=self.client, auth={name: {'url': 'https://tracker.invalid'}},
                               dry_run=dry_run)
        sessions = {name: None}
        updater.run_through_tracker(conf, sessions, name,
                                    {name: {'incarnation': self.new_tracker, 'fingerprint': fingerprint}})
        return sessions

    def assert_no_write(self):
        self.client.remove_torrent.assert_not_called()
        self.client.add_torrent.assert_not_called()

    def test_content_fingerprint_unchanged_ignores_case_and_never_downloads(self):
        self.tracker.fingerprint = 'oldhash'
        with self.assertLogs(level='INFO') as captured:
            self.run_update()
        self.assertTrue(any('up to date' in line for line in captured.output))
        self.tracker.download_torrent.assert_not_called()
        self.assert_no_write()

    def test_missing_current_or_tracker_fingerprint_does_not_download(self):
        tests = [(None, 'upstream', 'client reported no'),
                 ('available', '', 'no fingerprint on tracker')]
        for original_hash, tracker_fingerprint, log in tests:
            with self.subTest(original_hash=original_hash, tracker_fingerprint=tracker_fingerprint):
                self.current['hash'] = original_hash
                self.tracker.fingerprint = tracker_fingerprint
                with self.assertLogs(level='WARNING') as captured:
                    self.run_update()
                self.assertTrue(any(log in line for line in captured.output))
        self.tracker.download_torrent.assert_not_called()
        self.assert_no_write()

    def test_protected_or_absent_client_topic_never_constructs_tracker(self):
        self.client.get_torrent_by_topic.side_effect = [None, self.current]
        self.client.skipped.return_value = True
        self.client.skip_tags = {'stasis'}
        with self.assertLogs(level='INFO') as captured:
            self.run_update(topics=['122', self.topic])
        self.assertTrue(any('no matching torrent' in line for line in captured.output))
        self.assertTrue(any('left as is' in line for line in captured.output))
        self.new_tracker.assert_not_called()
        self.assert_no_write()

    def test_changed_torrent_dry_run_validates_download_without_writing(self):
        self.tracker.download_torrent.side_effect = [b'<html>retry</html>', self.torrent]
        with self.assertLogs(level='INFO') as captured:
            self.run_update(dry_run=True)
        self.assertEqual(self.tracker.download_torrent.call_count, 2)
        dry_messages = [line for line in captured.output if 'DRY RUN — would remove' in line]
        self.assertEqual(len(dry_messages), 1)
        self.assertIn('/old/path', dry_messages[0])
        self.client.refresh_torrent.assert_not_called()
        self.assert_no_write()

    def test_invalid_downloads_exhaust_attempts_without_replacing(self):
        self.tracker.download_torrent.return_value = b'<html>unavailable</html>'
        with self.assertLogs(level='WARNING') as captured:
            self.run_update()
        self.assertEqual(self.tracker.download_torrent.call_count, 5)
        self.assertTrue(any('failed to download a valid torrent' in line for line in captured.output))
        self.assert_no_write()

    def test_exhausted_none_download_keeps_first_torrent_and_updates_the_next_topic(self):
        first = Mock(fingerprint='new-first', display_id='123', session=None)
        first.download_torrent.return_value = None
        second = Mock(fingerprint='new-second', display_id='124', session=None)
        second.download_torrent.return_value = self.torrent
        self.new_tracker.side_effect = [first, second]
        first_current = dict(self.current, hash='FIRST-OLD', name='first-release')
        second_current = dict(self.current, hash='SECOND-OLD', name='second-release')
        self.client.get_torrent_by_topic.side_effect = [first_current, second_current]
        self.client.refresh_torrent.return_value = second_current

        with patch.object(updater, 'UPDATE_HISTORY') as history, self.assertLogs(level='INFO') as captured:
            self.run_update(topics=['123', '124'])

        self.assertEqual(first.download_torrent.call_count, 5)
        second.download_torrent.assert_called_once_with()
        self.client.refresh_torrent.assert_called_once_with(second_current)
        self.client.remove_torrent.assert_called_once_with('SECOND-OLD')
        self.client.add_torrent.assert_called_once()
        self.assertEqual(self.client.add_torrent.call_args.kwargs['data']['topic_id'], '124')
        history.info.assert_called_once()
        success = [line for line in captured.output if 'updated successfully' in line]
        self.assertEqual(len(success), 1)
        self.assertIn('topic 124', success[0])


    def test_changed_torrent_refreshes_metadata_and_replaces_using_original_path(self):
        with self.assertLogs(level='INFO') as captured:
            self.run_update()
        self.client.refresh_torrent.assert_called_once_with(self.current)
        writes = [event for event in self.client.mock_calls if event[0] in ('remove_torrent', 'add_torrent')]
        self.assertEqual([event[0] for event in writes], ['remove_torrent', 'add_torrent'])
        self.client.remove_torrent.assert_called_once_with('OLDHASH')
        add = writes[1].kwargs
        expected = {'category': 'anime', 'tags': 'one,two', 'path': '/fresh/path',
                    'state': 'forcedUP', 'tracker': 'rutracker', 'topic_id': '123', 'display_id': '123'}
        self.assertEqual(add['torrent'], self.torrent)
        self.assertEqual({key: add['data'][key] for key in expected}, expected)
        self.assertTrue(any('updated successfully' in line for line in captured.output))

    def test_two_topics_reuse_session_from_first_tracker_instance(self):
        self.tracker.fingerprint = 'oldhash'
        session = object()
        self.tracker.session = session
        sessions = self.run_update(topics=['123', '124'])
        self.assertIs(sessions['rutracker'], session)
        self.assertEqual(self.new_tracker.call_args_list, [
            call(auth={'url': 'https://tracker.invalid'}, topic_id='123', session=None),
            call(auth={'url': 'https://tracker.invalid'}, topic_id='124', session=session),
        ])
        self.tracker.download_torrent.assert_not_called()
        self.assert_no_write()

    def test_teamhd_size_and_rss_placeholders_without_leaking_download_url(self):
        self.tracker.fingerprint = '1000'
        entry = {'topic_id': '123', 'size': '1000', 'download_url': 'https://teamhd.invalid/private-passkey'}
        with self.assertLogs(level='INFO') as captured:
            self.run_update(name='teamhd', fingerprint='total_size', topics=[{'topic_id': ''}, entry])
        self.client.get_torrent_by_topic.assert_called_once_with('teamhd', entry)
        self.assertTrue(any('topic 123: up to date' in line for line in captured.output))
        self.assertFalse(any('private-passkey' in line for line in captured.output))
        self.tracker.download_torrent.assert_not_called()
        self.assert_no_write()


if __name__ == '__main__':
    unittest.main()
