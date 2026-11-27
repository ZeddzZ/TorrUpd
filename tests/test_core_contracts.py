"""Characterization tests for the upstream config, clients and updater."""

from configparser import ConfigParser
from hashlib import sha1
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from bencoder import bencode

import client
import config
import tracker as tracker_module
import torrent_updater as updater


def metainfo(name=b'new-release'):
    return bencode({b'info': {b'name': name, b'length': 3,
                             b'piece length': 16384, b'pieces': sha1(b'abc').digest()}})


class ConfigContracts(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.work_dir = Path(directory.name)
        work_dir = patch.object(config, 'work_dir', return_value=directory.name)
        work_dir.start()
        self.addCleanup(work_dir.stop)
        self.settings = self.work_dir / 'settings.conf'
        self.update = self.work_dir / 'update.list'

    def create_settings(self, source='client', torrent_client='qBittorrent'):
        self.settings.write_text(f'''[Settings]
client = {torrent_client}
source = {source}
dry_run = YeS
skip_tags = Keep, stasis, KEEP,

[RuTracker]
url = https://rutracker.org
username = example
password = sample%password
cookie = old-cookie
useragent = old-agent

[TeamHD]
url = https://teamhd.org
passkey = sample-passkey

[qBittorrent]
host = http://qbittorrent.invalid:8080
username = sample-user
password = sample-password

[Transmission]
protocol = http
host = transmission.invalid
port = 9091
username = sample-user
password = sample-password

[FlareSolverr]
url = http://solver.invalid
''', encoding='utf-8')

    def test_file_source_accepts_comments_deduplicates_within_each_section(self):
        self.create_settings(source='file', torrent_client='Transmission')
        self.update.write_text('''# retained trackers
[RuTracker]
123 first
123 # duplicate
1234
[NNMClub]
123 own post IDs
[TeamHD]
  456 description
[BookTracker]
# 789 disabled
''', encoding='utf-8')
        with patch.object(config, 'TM', return_value=Mock()) as fake_client:
            conf = config.Conf()
        expected_ids = {
            'rutracker': ['123', '1234'], 'nnmclub': ['123'], 'teamhd': ['456'],
            'kinozal': [], 'booktracker': [],
        }
        self.assertEqual({tracker: conf.tracker_ids[tracker] for tracker in expected_ids}, expected_ids)
        self.assertTrue(conf.dry_run)
        self.assertEqual(conf.auth['rutracker']['password'], 'sample%password')
        fake_client.assert_called_once_with(
            {'host': 'transmission.invalid', 'protocol': 'http', 'port': '9091',
             'username': 'sample-user', 'password': 'sample-password'},
            skip_tags={'keep', 'stasis'},
        )
        conf.client.all_topics.assert_not_called()

    def test_client_source_uses_inventory_filters_unknown_trackers_and_ignores_file(self):
        self.create_settings()
        self.update.write_text('[RuTracker]\n999\n', encoding='utf-8')
        inventory = Mock()
        inventory.all_topics.return_value = {'rutracker': ['123'], 'booktracker': ['456'],
                                             'unknown': ['789']}
        with patch.object(config, 'QBT', return_value=inventory) as fake_client:
            conf = config.Conf()
        self.assertEqual(conf.tracker_ids, {'rutracker': ['123'], 'booktracker': ['456']})
        self.assertEqual(conf.auth['teamhd']['passkey'], 'sample-passkey')
        self.assertEqual(conf.auth['rutracker']['flaresolverr'], 'http://solver.invalid')
        self.assertEqual(conf.auth['booktracker']['url'], '')
        fake_client.assert_called_once_with(
            {'host': 'http://qbittorrent.invalid:8080', 'username': 'sample-user',
             'password': 'sample-password'}, skip_tags={'keep', 'stasis'},
        )

    def test_first_run_generates_existing_tracker_and_client_sections(self):
        with patch.object(config, 'QBT', return_value=Mock(all_topics=Mock(return_value={}))), \
                patch('builtins.print'):
            conf = config.Conf()
        parsed = ConfigParser()
        parsed.read(self.settings)
        self.assertEqual(parsed['Settings']['source'], 'client')
        self.assertFalse(conf.dry_run)
        self.assertTrue({'RuTracker', 'NNMClub', 'TeamHD', 'Kinozal', 'BookTracker',
                         'qBittorrent', 'Transmission', 'FlareSolverr'} <= set(parsed.sections()))
        legacy = ['[RuTracker]', '[NNMClub]', '[TeamHD]', '[Kinozal]', '[BookTracker]']
        sections = [line for line in self.update.read_text().splitlines() if line in legacy]
        self.assertEqual(sections, legacy)

    def test_cookie_persistence_updates_only_supported_tracker_fields(self):
        self.create_settings()
        self.update.write_text('', encoding='utf-8')
        with patch.object(config, 'QBT', return_value=Mock(all_topics=Mock(return_value={}))):
            conf = config.Conf()
        conf.persist_cookie('rutracker', 'updated-cookie', 'updated-agent')
        updated_bytes = self.settings.read_bytes()
        conf.persist_cookie('teamhd', 'unused-cookie', 'unused-agent')
        self.assertEqual(self.settings.read_bytes(), updated_bytes)
        saved = ConfigParser(interpolation=None)
        saved.read(self.settings)
        self.assertEqual((saved['RuTracker']['cookie'], saved['RuTracker']['useragent']),
                         ('updated-cookie', 'updated-agent'))
        self.assertEqual(saved['RuTracker']['password'], 'sample%password')
        self.assertNotIn('cookie', saved['TeamHD'])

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

        with patch.object(config, 'work_dir', return_value=str(self.work_dir)), \
                patch.object(config, 'QBT', return_value=torrent_client), \
                patch.object(updater, 'setup_logging'), \
                patch.object(updater, 'log_file_path', return_value=str(self.work_dir / 'run.log')), \
                patch.object(tracker_module, 'feed_parse', return_value=rss_feed) as parse_feed, \
                patch.object(tracker_module.requests, 'get') as tracker_http, \
                patch.object(tracker_module, 'solve_login_via_flaresolverr',
                             return_value=('refreshed-synthetic-cookie', 'refreshed-synthetic-agent')) as solve_login, \
                patch.object(updater, 'requests') as http, \
                patch.object(updater, 'TeamHD', FakeTracker), \
                patch.object(updater, 'RuTracker', FakeLoginTracker), \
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


class ClientContracts(unittest.TestCase):
    def qbittorrent(self, api, skip_tags=None):
        with patch.object(client, 'QBT_Client', return_value=api):
            return client.QBT({'host': 'http://qbittorrent.invalid', 'username': '', 'password': ''},
                              skip_tags=skip_tags)

    def transmission(self, api, skip_tags=None):
        with patch.object(client, 'TM_Client', return_value=api):
            return client.TM({'protocol': 'http', 'host': 'transmission.invalid', 'port': '9091',
                              'username': '', 'password': ''}, skip_tags=skip_tags)

    def test_comment_parser_handles_legacy_domains_and_explicit_ports(self):
        examples = {
            'https://rutracker.org/forum/viewtopic.php?t=123': ('rutracker', '123'),
            'https://nnm-club.me/forum/viewtopic.php?p=123': ('nnmclub', '123'),
            'https://booktracker.org:443/viewtopic.php?p=456': ('booktracker', '456'),
            'https://teamhd.org/details.php?id=789': ('teamhd', '789'),
            'https://kinozal.guru/details.php?id=1234': ('kinozal', '1234'),
            'not a tracker URL': None,
        }
        for comment, expected in examples.items():
            with self.subTest(comment=comment):
                self.assertEqual(client.parse_topic(comment), expected)

    def test_qbittorrent_snapshot_reuses_inventory_and_prefers_exact_topic(self):
        api = Mock()
        longer = {'hash': 'long', 'comment': 'https://rutracker.org/viewtopic.php?t=1234'}
        exact = {'hash': 'exact', 'comment': 'https://rutracker.org/viewtopic.php?t=123'}
        duplicate = {**exact, 'hash': 'duplicate'}
        protected = {'hash': 'protected', 'comment': 'https://rutracker.org/viewtopic.php?t=125',
                     'tags': 'unrelated, StAsIs'}
        api.torrents_info.return_value = [longer, exact, duplicate, protected]
        torrent_client = self.qbittorrent(api, {'stasis'})

        self.assertEqual(torrent_client.all_topics(), {'rutracker': ['1234', '123']})
        self.assertIs(torrent_client.get_torrent_by_topic('rutracker', '123'), exact)
        self.assertIsNone(torrent_client.get_torrent_by_topic('rutracker', '125'))
        api.torrents_info.assert_called_once_with()

    def test_qbittorrent_older_api_uses_properties_but_never_reads_protected_comments(self):
        class Record(dict):
            def __init__(self, tags, properties):
                super().__init__(tags=tags)
                self._properties = properties

            @property
            def properties(self):
                return self._properties()

        allowed = Mock(return_value={'comment': 'https://teamhd.org/details.php?id=456'})
        excluded = Mock(side_effect=AssertionError('Excluded comments should not be requested'))
        api = Mock()
        api.torrents_info.return_value = [Record('STASIS', excluded), Record('', allowed)]
        torrent_client = self.qbittorrent(api, {'stasis'})
        entry = {'topic_id': '456', 'size': '1000', 'download_url': 'passkey-redacted'}
        self.assertEqual(torrent_client.all_topics(), {'teamhd': ['456']})
        self.assertIs(torrent_client.get_torrent_by_topic('teamhd', entry), api.torrents_info.return_value[1])
        allowed.assert_called_once_with()
        excluded.assert_not_called()

    def test_qbittorrent_restores_force_start_after_exact_hash_appears(self):
        api = Mock()
        torrent_client = self.qbittorrent(api)
        new_data = metainfo()
        expected_hash = client.torrent_infohash(new_data)
        api.torrents_info.side_effect = [[], [{'hash': expected_hash}]]
        data = {'tracker': 'rutracker', 'topic_id': '123', 'category': 'anime',
                'tags': 'archive, keep', 'path': '/media/anime', 'state': 'forcedUP'}

        with patch.object(client.time, 'sleep') as wait:
            torrent_client.add_torrent(new_data, data)
        api.torrents_add.assert_called_once_with(torrent_files=new_data, category='anime',
                                                 tags='archive, keep', save_path='/media/anime')
        self.assertEqual(api.torrents_info.call_args_list, [call(torrent_hashes=expected_hash)] * 2)
        api.torrents.set_force_start.assert_called_once_with(torrent_hashes=expected_hash)
        wait.assert_called_once()
        torrent_client.remove_torrent('previous-hash')
        api.torrents_delete.assert_called_once_with(delete_files=False, torrent_hashes='previous-hash')

    def test_transmission_normalizes_size_labels_and_directory_and_skips_tags(self):
        api = Mock()
        included = SimpleNamespace(fields={'hashString': 'example-hash', 'totalSize': 2000,
                                             'downloadDir': '/media/anime', 'labels': ['anime'],
                                             'comment': 'https://kinozal.guru/details.php?id=123'})
        excluded = SimpleNamespace(fields={'hashString': 'excluded-hash', 'totalSize': 2000,
                                             'downloadDir': '/media/anime', 'labels': ['Stasis'],
                                             'comment': 'https://kinozal.guru/details.php?id=456'})
        api.get_torrents.return_value = [included, excluded]
        torrent_client = self.transmission(api, {'stasis'})
        self.assertEqual(torrent_client.all_topics(), {'kinozal': ['123']})
        record = torrent_client.get_torrent_by_topic('kinozal', '123')
        self.assertEqual({k: record[k] for k in ('hash', 'category', 'tags', 'save_path', 'state', 'total_size')},
                         {'hash': 'example-hash', 'category': None, 'tags': ['anime'],
                          'save_path': '/media/anime', 'state': None, 'total_size': 2000})
        api.get_torrents.assert_called_once_with()

    def test_transmission_retries_with_same_directory_without_unsupported_labels(self):
        api = Mock()
        api.add_torrent.side_effect = [RuntimeError('labels unsupported'), None]
        torrent_client = self.transmission(api)
        torrent = metainfo()
        with self.assertLogs(level='WARNING') as captured:
            torrent_client.add_torrent(torrent, {'path': '/media/anime', 'tags': ['archive']})
        self.assertIn('retrying without them', captured.output[0])
        self.assertEqual(api.add_torrent.call_args_list, [
            call(torrent=torrent, download_dir='/media/anime', labels=['archive']),
            call(torrent=torrent, download_dir='/media/anime'),
        ])
        torrent_client.remove_torrent('previous-hash')
        api.remove_torrent.assert_called_once_with(delete_data=False, ids='previous-hash')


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
