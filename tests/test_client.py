"""Characterization tests for the upstream torrent clients."""

from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

import client

from _fixtures import metainfo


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
            result = torrent_client.add_torrent(torrent, {'path': '/media/anime', 'tags': ['archive']})
        self.assertIs(result, client.TransmissionAddResult.ADDED_WITHOUT_LABELS)
        self.assertIn('retrying without them', captured.output[0])
        self.assertEqual(api.add_torrent.call_args_list, [
            call(torrent=torrent, download_dir='/media/anime', labels=['archive']),
            call(torrent=torrent, download_dir='/media/anime'),
        ])
        torrent_client.remove_torrent('previous-hash')
        api.remove_torrent.assert_called_once_with(delete_data=False, ids='previous-hash')

    def test_transmission_reports_success_with_labels(self):
        api = Mock()
        torrent_client = self.transmission(api)
        result = torrent_client.add_torrent(metainfo(), {'path': '/media/anime', 'tags': ['archive']})
        self.assertIs(result, client.TransmissionAddResult.ADDED)
        self.assertEqual(api.add_torrent.call_count, 1)

    def test_transmission_reports_failure_after_the_existing_add_budget(self):
        for tags, expected_calls in (([], 1), (['archive'], 2)):
            with self.subTest(tags=tags):
                api = Mock()
                api.add_torrent.side_effect = RuntimeError('unavailable')
                torrent_client = self.transmission(api)
                with self.assertLogs(level='ERROR'):
                    result = torrent_client.add_torrent(metainfo(), {'path': '/media/anime', 'tags': tags})
                self.assertIs(result, client.TransmissionAddResult.FAILED)
                self.assertEqual(api.add_torrent.call_count, expected_calls)


if __name__ == '__main__':
    unittest.main()
