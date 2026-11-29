"""Isolation boundaries for independent tracker and topic failures."""

from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import client
from torrent_clients import qbittorrent
import config
import torrent_updater as updater
from trackers.registry import discover_trackers

from _fixtures import ConfigFixture, metainfo


class TopicIsolationContracts(unittest.TestCase):
    def test_failed_topic_does_not_stop_the_next_topic_or_claim_success(self):
        for failure in ('lookup', 'constructor', 'download', 'remove', 'add'):
            with self.subTest(failure=failure):
                current = dict(hash='old', name='existing', save_path='/downloads',
                               category='tv', tags=[], state='stoppedUP')
                inventory = Mock()
                inventory.skipped.return_value = False
                inventory.get_torrent_by_topic.return_value = current
                inventory.refresh_torrent.return_value = current
                inventory.add_torrent.return_value = client.TransmissionAddResult.ADDED
                first = Mock(fingerprint='new', display_id='123', session=None)
                first.download_torrent.return_value = metainfo()
                second = Mock(fingerprint='new', display_id='456', session=None)
                second.download_torrent.return_value = metainfo()
                factory = Mock(side_effect=[first, second])
                injected = RuntimeError('private-secret-must-not-appear')
                if failure == 'lookup':
                    inventory.get_torrent_by_topic.side_effect = [injected, current]
                    factory.side_effect = [second]
                elif failure == 'constructor':
                    factory.side_effect = [injected, second]
                elif failure == 'download':
                    first.download_torrent.side_effect = injected
                elif failure == 'remove':
                    inventory.remove_torrent.side_effect = [injected, None]
                else:
                    inventory.add_torrent.side_effect = [injected, client.TransmissionAddResult.ADDED]
                conf = SimpleNamespace(client=inventory, dry_run=False,
                                       auth={'fixture': {'attempts': 2}},
                                       tracker_ids={'fixture': ['123', '456']})
                with patch.object(updater.UPDATE_HISTORY, 'info') as history, \
                        self.assertLogs(level='INFO') as log:
                    updater.run_through_tracker(conf, {'fixture': None}, 'fixture',
                                                {'fixture': {'incarnation': factory, 'fingerprint': 'hash'}})
                rendered = '\n'.join(log.output)
                self.assertIn('[fixture]', rendered)
                self.assertIn('123', rendered)
                self.assertIn('456: updated successfully', rendered)
                self.assertNotIn('123: updated successfully', rendered)
                self.assertNotIn('private-secret-must-not-appear', rendered)
                self.assertEqual(history.call_count, 1)
                second.download_torrent.assert_called_once()
                if failure == 'download':
                    first.download_torrent.assert_called_once()

    def test_unexpected_qbittorrent_replacement_failure_does_not_retry_or_stop_next_topic(self):
        current = dict(hash='old', name='existing', save_path='/downloads',
                       category='tv', tags='', state='stoppedUP')
        inventory = Mock(spec=client.QBT)
        inventory.get_torrent_by_topic.return_value = current
        inventory.skipped.return_value = False
        inventory.refresh_torrent.return_value = current
        inventory.replace_torrent.side_effect = [OSError('private-write-error'),
                                                 client.ReplacementResult.UPDATED]
        def adapter(*, auth, topic_id, session):
            return SimpleNamespace(
                fingerprint='new', display_id=topic_id, session=None,
                download_torrent=Mock(return_value=metainfo()))
        conf = SimpleNamespace(
            client=inventory, dry_run=False, network={}, work_dir='/tmp',
            auth={'fixture': {'attempts': 2}}, tracker_ids={'fixture': ['123', '456']})
        with patch.object(updater.UPDATE_HISTORY, 'info') as history, self.assertLogs(level='INFO') as log:
            updater.run_through_tracker(conf, {'fixture': None}, 'fixture',
                                        {'fixture': {'incarnation': adapter, 'fingerprint': 'hash'}})
        self.assertEqual(inventory.replace_torrent.call_count, 2)
        self.assertEqual(history.call_count, 1)
        self.assertIn('456: updated successfully', '\n'.join(log.output))
        self.assertNotIn('123: updated successfully', '\n'.join(log.output))
        self.assertNotIn('private-write-error', '\n'.join(log.output))

    def test_tracker_preparation_and_access_failure_allow_the_next_tracker(self):
        definitions = discover_trackers()
        definitions = {key: definitions[key] for key in ('rutracker', 'kinozal')}
        for stage in ('prepare', 'access'):
            with self.subTest(stage=stage):
                registry = dict(definitions)
                failure = RuntimeError('private-tracker-secret')
                if stage == 'prepare':
                    registry['rutracker'] = replace(registry['rutracker'], prepare_topics=Mock(side_effect=failure))
                conf = SimpleNamespace(
                    registry=registry, tracker_ids={'rutracker': ['123'], 'kinozal': ['456']},
                    auth={'rutracker': {}, 'kinozal': {}},
                )
                with patch.object(updater, 'prepare_tracker_access',
                                  side_effect=[failure, True] if stage == 'access' else None,
                                  return_value=True), \
                        patch.object(updater, 'run_through_tracker') as run, \
                        self.assertLogs(level='INFO') as log:
                    updater.run(conf)
                self.assertEqual([call.args[2] for call in run.call_args_list], ['kinozal'])
                self.assertIn('[rutracker]', '\n'.join(log.output))
                self.assertNotIn('private-tracker-secret', '\n'.join(log.output))


class InventoryIsolationContracts(unittest.TestCase):
    def test_bad_record_comment_or_metadata_does_not_hide_good_records(self):
        good = {'hash': 'good', 'comment': 'https://rutracker.org/forum/viewtopic.php?t=456'}
        for broken in (None, {'hash': 'bad', 'comment': 123}):
            with self.subTest(broken=broken):
                inventory = client.TorrentClient({})
                inventory.iter_torrents = Mock(return_value=[broken, good])
                with self.assertLogs(level='ERROR'):
                    self.assertEqual(inventory.all_topics(), {'rutracker': ['456']})
                self.assertIs(inventory.get_torrent_by_topic('rutracker', '456'), good)

    def test_bad_record_comment_request_does_not_stop_snapshot(self):
        inventory = client.TorrentClient({})
        good = {'hash': 'good'}
        inventory.iter_torrents = Mock(return_value=[{'hash': 'bad'}, good])
        inventory.torrent_comment = Mock(side_effect=[OSError('private-error'), 'https://rutracker.org/forum/viewtopic.php?t=456'])
        with self.assertLogs(level='ERROR') as log:
            self.assertEqual(inventory.all_topics(), {'rutracker': ['456']})
        self.assertNotIn('private-error', '\n'.join(log.output))

    def test_faulty_parser_does_not_prevent_another_tracker_from_recognizing_a_comment(self):
        definitions = discover_trackers()
        definitions = {
            'rutracker': replace(definitions['rutracker'], topic_parser=Mock(side_effect=ValueError('private-parser'))),
            'rutor': definitions['rutor'],
        }
        with self.assertLogs(level='ERROR') as log:
            result = client.parse_topic('https://rutor.is/torrent/456', registry=definitions)
        self.assertEqual(result, ('rutor', '456'))
        self.assertNotIn('private-parser', '\n'.join(log.output))

    def test_transmission_normalization_failure_skips_one_entry(self):
        inventory = client.TM.__new__(client.TM)
        client.TorrentClient.__init__(inventory, {})
        inventory.client = Mock()
        good = SimpleNamespace(fields={'hashString': 'good', 'downloadDir': '/downloads',
                                       'comment': 'https://rutracker.org/forum/viewtopic.php?t=456'})
        inventory.client.get_torrents.return_value = [SimpleNamespace(fields={}), good]
        with self.assertLogs(level='ERROR'):
            self.assertEqual(inventory.all_topics(), {'rutracker': ['456']})

    def test_bulk_client_inventory_failure_remains_a_global_error(self):
        inventory = client.TorrentClient({})
        inventory.iter_torrents = Mock(side_effect=OSError('client unavailable'))
        with self.assertRaises(OSError):
            inventory.all_topics()


class ConfigurationIsolationContracts(ConfigFixture, unittest.TestCase):
    def test_invalid_tracker_network_override_skips_only_that_tracker(self):
        self.create_settings()
        with self.settings.open('a', encoding='utf-8') as file:
            file.write('\n[Kinozal]\nurl = https://kinozal.invalid\ntimeout = -1\n')
        self.update.write_text('', encoding='utf-8')
        api = Mock(all_topics=Mock(return_value={'kinozal': ['123'], 'rutor': ['456']}))
        with patch.object(config, 'QBT', return_value=api), self.assertLogs(level='ERROR'):
            loaded = config.Conf()
        self.assertNotIn('kinozal', loaded.tracker_ids)
        self.assertEqual(loaded.tracker_ids['rutor'], ['456'])
        self.assertIsNotNone(loaded.log_filter())

    def test_invalid_tracker_sidecar_skips_only_that_tracker(self):
        self.create_settings()
        self.update.write_text('', encoding='utf-8')
        original = config.adapter_defaults
        def read(definition):
            if definition.key == 'kinozal':
                raise ValueError('private-sidecar-data')
            return original(definition)
        api = Mock(all_topics=Mock(return_value={'kinozal': ['123'], 'rutor': ['456']}))
        with patch.object(config, 'adapter_defaults', side_effect=read), \
                patch.object(config, 'QBT', return_value=api), self.assertLogs(level='ERROR') as log:
            loaded = config.Conf()
        self.assertNotIn('kinozal', loaded.tracker_ids)
        self.assertEqual(loaded.tracker_ids['rutor'], ['456'])
        self.assertNotIn('private-sidecar-data', '\n'.join(log.output))

    def test_failed_plugin_import_is_skipped_by_application_but_strict_discovery_reports_it(self):
        from test_registry_config import PUBLIC_PLUGIN, plugin_modules

        self.create_settings()
        self.update.write_text('', encoding='utf-8')
        with plugin_modules({
                'broken_import': ("raise RuntimeError('private-import-error')", None),
                'example': (PUBLIC_PLUGIN, '[Example]\nurl = https://example.invalid/\n')}):
            with self.assertRaises(RuntimeError):
                discover_trackers()
            with patch.object(config, 'QBT', return_value=Mock(all_topics=Mock(return_value={'example': ['123']}))), \
                    self.assertLogs(level='ERROR') as log:
                loaded = config.Conf()
        self.assertEqual(loaded.tracker_ids, {'example': ['123']})
        self.assertNotIn('private-import-error', '\n'.join(log.output))

    def test_invalid_optional_solver_setting_keeps_trackers_and_disables_solver(self):
        self.create_settings()
        self.settings.write_text(self.settings.read_text().replace(
            'url = http://solver.invalid', 'url = http://solver.invalid\nattempts = -1'), encoding='utf-8')
        self.update.write_text('', encoding='utf-8')
        api = Mock(all_topics=Mock(return_value={'rutracker': ['123'], 'rutor': ['456']}))
        with patch.object(config, 'QBT', return_value=api), self.assertLogs(level='ERROR'):
            loaded = config.Conf()
        self.assertEqual(loaded.tracker_ids, {'rutracker': ['123'], 'rutor': ['456']})
        self.assertEqual(loaded.auth['rutracker']['flaresolverr'], '')

    def test_file_source_bulk_client_failure_is_a_startup_error(self):
        self.create_settings(source='file')
        self.update.write_text('[Rutor]\n123\n', encoding='utf-8')
        api = Mock()
        api.torrents_info.side_effect = OSError('private-client-error')
        with patch.object(qbittorrent, 'QBT_Client', return_value=api), \
                patch.object(updater, 'setup_logging'), \
                patch.object(updater, 'log_file_path', return_value=str(self.work_dir / 'run.log')), \
                self.assertLogs(level='ERROR') as log:
            with self.assertRaises(SystemExit) as stopped:
                updater.main()
        self.assertEqual(stopped.exception.code, 1)
        api.torrents_info.assert_called_once_with()
        self.assertNotIn('private-client-error', '\n'.join(log.output))

    def test_shared_startup_failure_is_logged_and_returns_nonzero(self):
        with patch.object(updater, 'setup_logging'), \
                patch.object(updater, 'log_file_path', return_value=str(self.work_dir / 'run.log')), \
                patch.object(updater, 'Conf', side_effect=ValueError('private-global-config')), \
                self.assertLogs(level='ERROR') as log:
            with self.assertRaises(SystemExit) as stopped:
                updater.main()
        self.assertEqual(stopped.exception.code, 1)
        self.assertNotIn('private-global-config', '\n'.join(log.output))


if __name__ == '__main__':
    unittest.main()
