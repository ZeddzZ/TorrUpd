"""Characterization tests for the upstream configuration."""

from configparser import ConfigParser
import unittest
from unittest.mock import Mock, patch

import config

from _fixtures import ConfigFixture


class ConfigContracts(ConfigFixture, unittest.TestCase):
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
             'username': 'sample-user', 'password': 'sample-password', 'rpc_timeout': 30.0},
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
             'password': 'sample-password', 'preflight_attempts': 1, 'post_add_attempts': 5,
             'post_add_retry_delay': 2.0}, skip_tags={'keep', 'stasis'},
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


if __name__ == '__main__':
    unittest.main()
