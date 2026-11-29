"""Acceptance tests for discovered trackers and layered .conf settings."""

from configparser import ConfigParser
from contextlib import contextmanager
import importlib
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import textwrap
import unittest
from unittest.mock import Mock, patch

import config

from _fixtures import ConfigFixture


@contextmanager
def plugin_modules(modules):
    import trackers.adapters

    with TemporaryDirectory() as directory:
        package = Path(directory)
        for name, (source, conf) in modules.items():
            (package / (name + '.py')).write_text(textwrap.dedent(source), encoding='utf-8')
            if conf is not None:
                (package / (name + '.conf')).write_text(conf, encoding='utf-8')
        prefix = trackers.adapters.__name__ + '.'
        before = set(sys.modules)
        try:
            with patch.object(trackers.adapters, '__path__', [str(package)]):
                importlib.invalidate_caches()
                yield
        finally:
            for name in set(sys.modules) - before:
                if name.startswith(prefix):
                    sys.modules.pop(name, None)
            importlib.invalidate_caches()


PUBLIC_PLUGIN = '''
from urllib.parse import urlsplit
from bencoder import bencode
from trackers.base import Tracker
from trackers.registry import TrackerDefinition

class Example(Tracker):
    seen = []

    def __init__(self, auth, topic_id, session=None):
        super().__init__(auth, topic_id, session)
        self.fingerprint = 'new-fingerprint'
        self.seen.append((dict(auth), topic_id))

    def download_torrent(self):
        return bencode({b'info': {b'name': b'example', b'length': 1,
                        b'piece length': 16384, b'pieces': b'x' * 20}})

def topic_parser(comment):
    url = urlsplit(comment)
    if url.hostname == 'example.invalid' and url.path.startswith('/torrent/'):
        return url.path.split('/')[2]

TRACKER = TrackerDefinition(key='example', section='Example', adapter=Example,
            access='public', settings=('url',), secrets=(), topic_parser=topic_parser)
'''


class RegistryContracts(unittest.TestCase):
    def test_per_tracker_timeout_and_encoding_reach_the_http_boundary(self):
        from trackers import base

        adapter = base.Tracker({'cookie': 'synthetic-cookie', 'encoding': 'latin-1', 'timeout': 9.5}, '123')
        response = Mock(status_code=200)
        with patch.object(base.requests, 'get', return_value=response) as get:
            self.assertIs(adapter.authenticated_get('https://example.invalid/topic/123'), response)
        self.assertEqual(get.call_args.kwargs['timeout'], 9.5)
        self.assertEqual(get.call_args.kwargs['default_encoding'], 'latin-1')

    def test_discovers_built_in_trackers_in_legacy_order(self):
        from trackers.registry import discover_trackers

        definitions = discover_trackers()
        self.assertEqual(list(definitions), ['rutracker', 'nnmclub', 'teamhd', 'kinozal', 'booktracker', 'rutor'])
        self.assertEqual(definitions['rutracker'].section, 'RuTracker')
        self.assertEqual(definitions['teamhd'].fingerprint, 'total_size')
        self.assertEqual(definitions['rutracker'].access, 'login')

    def test_duplicate_tracker_key_or_section_is_rejected(self):
        from trackers.registry import discover_trackers

        for duplicate in (PUBLIC_PLUGIN, PUBLIC_PLUGIN.replace("key='example'", "key='another'"),
                          PUBLIC_PLUGIN.replace("key='example'", "key='another'").replace("section='Example'", "section='example'")):
            with self.subTest(duplicate=duplicate[-170:]), plugin_modules({
                    'first': (PUBLIC_PLUGIN, None), 'second': (duplicate, None)}):
                with self.assertRaises(ValueError):
                    discover_trackers()

    def test_tracker_key_cannot_overwrite_torrent_client_credentials(self):
        from trackers.registry import discover_trackers

        source = PUBLIC_PLUGIN.replace("key='example'", "key='qbittorrent'")
        with plugin_modules({'reserved': (source, None)}):
            with self.assertRaises(ValueError):
                discover_trackers()

    def test_new_module_supports_file_source_and_local_public_overrides(self):
        with TemporaryDirectory() as directory, plugin_modules({
                'example': (PUBLIC_PLUGIN, '[Example]\nurl = https://example.invalid/\ntimeout = 11\n')}):
            root = Path(directory)
            settings = root / 'settings.conf'
            settings.write_text(
                '[Settings]\nclient = qBittorrent\nsource = file\ndry_run = true\n'
                '[Example]\nurl = https://mirror.invalid/\npassword = ignored\n', encoding='utf-8')
            (root / 'update.list').write_text('[Example]\n123\n123 # same topic\n1234\n', encoding='utf-8')
            original = settings.read_bytes()
            with patch.object(config, 'work_dir', return_value=directory), \
                    patch.object(config, 'QBT', return_value=Mock()):
                conf = config.Conf()
            self.assertEqual(conf.tracker_ids['example'], ['123', '1234'])
            self.assertEqual(conf.auth['example']['url'], 'https://mirror.invalid/')
            self.assertEqual(conf.auth['example']['timeout'], 11)
            self.assertNotIn('password', conf.auth['example'])
            self.assertEqual(settings.read_bytes(), original)

    def test_new_public_module_is_discovered_configured_and_run_without_core_registration(self):
        import client
        import torrent_updater as updater

        with TemporaryDirectory() as directory, plugin_modules({
                'example': (PUBLIC_PLUGIN, '[Example]\nurl = https://example.invalid/\n')}):
            root = Path(directory)
            (root / 'settings.conf').write_text(
                '[Settings]\nclient = qBittorrent\nsource = client\ndry_run = true\n'
                '[Example]\nusername = ignored\npassword = ignored-secret\n', encoding='utf-8')
            (root / 'update.list').write_text('', encoding='utf-8')
            inventory = client.TorrentClient({})
            inventory.iter_torrents = Mock(return_value=[{
                'comment': 'https://example.invalid/torrent/123', 'hash': 'old', 'name': 'existing',
                'save_path': '/downloads', 'category': 'tv', 'tags': '', 'state': 'pausedUP'}])
            inventory.remove_torrent = Mock()
            inventory.add_torrent = Mock()
            with patch.object(config, 'work_dir', return_value=directory), \
                    patch.object(config, 'QBT', return_value=inventory), \
                    patch.object(updater, 'setup_logging'), \
                    patch.object(updater, 'log_file_path', return_value=str(root / 'run.log')), \
                    patch.object(updater.requests, 'get', return_value=Mock(status_code=200)), \
                    patch.dict('os.environ', {'TORRUPD_EXAMPLE_PASSWORD': 'ignored-environment-secret'}), \
                    self.assertLogs(level='INFO') as captured:
                updater.main()
            module = importlib.import_module('trackers.adapters.example')
            self.assertEqual(len(module.Example.seen), 1)
            auth, topic_id = module.Example.seen[0]
            self.assertEqual(topic_id, '123')
            self.assertEqual(auth['url'], 'https://example.invalid/')
            self.assertNotIn('username', auth)
            self.assertNotIn('password', auth)
            self.assertTrue(any('[example] topic 123: DRY RUN' in line for line in captured.output))
            self.assertFalse(any('ignored-secret' in line for line in captured.output))
            inventory.remove_torrent.assert_not_called()
            inventory.add_torrent.assert_not_called()


class PrivateConfigurationContracts(ConfigFixture, unittest.TestCase):
    def test_solver_configuration_reaches_the_actual_solver_request(self):
        from trackers import cloudflare
        from trackers.adapters.rutracker import RuTracker

        self.create_settings()
        parsed = ConfigParser(interpolation=None)
        parsed.read(self.settings)
        parsed['FlareSolverr'].update(max_timeout='4000', request_timeout='7.5', attempts='1', retry_delay='0')
        with self.settings.open('w', encoding='utf-8') as stream:
            parsed.write(stream)
        self.update.write_text('', encoding='utf-8')
        with patch.object(config, 'QBT', return_value=Mock(all_topics=Mock(return_value={}))):
            conf = config.Conf()
        solution = {'status': 'ok', 'solution': {'response': 'Welcome', 'userAgent': 'agent',
                    'cookies': [{'name': 'session', 'value': 'fresh'}]}}
        reply = Mock()
        reply.json.return_value = solution
        with patch.object(cloudflare.requests, 'get', return_value=Mock(status_code=403)), \
                patch.object(cloudflare.requests, 'post', return_value=reply) as post:
            reachable, refreshed = cloudflare.resolve_tracker_access('rutracker', conf.auth['rutracker'], RuTracker)
        self.assertTrue(reachable)
        self.assertTrue(refreshed)
        post.assert_called_once()
        self.assertEqual(post.call_args.kwargs['timeout'], 7.5)
        self.assertEqual(post.call_args.kwargs['json']['maxTimeout'], 4000)

    def test_main_masks_credentials_in_http_errors(self):
        import torrent_updater as updater
        from trackers import cloudflare

        self.create_settings(source='file')
        self.update.write_text('[RuTracker]\n123\n', encoding='utf-8')
        client = Mock()
        client.skipped.return_value = False
        private = 'http://example:sample%password@tracker.invalid/?cookie=old-cookie'
        with patch.object(config, 'QBT', return_value=client), \
                patch.object(updater, 'setup_logging'), \
                patch.object(updater, 'log_file_path', return_value=str(self.work_dir / 'run.log')), \
                patch.object(cloudflare.requests, 'get', side_effect=cloudflare.RequestException(private)), \
                self.assertLogs(level='INFO') as captured:
            updater.main()
        rendered = '\n'.join(captured.output)
        self.assertNotIn('sample%password', rendered)
        self.assertNotIn('old-cookie', rendered)
        self.assertIn('[redacted]', rendered)
        client.remove_torrent.assert_not_called()
        client.add_torrent.assert_not_called()

    def test_malformed_private_file_error_omits_the_secret_line(self):
        self.create_settings()
        self.update.write_text('', encoding='utf-8')
        (self.work_dir / 'secrets.conf').write_text('private-token-that-must-not-appear\n', encoding='utf-8')
        with patch.object(config, 'QBT', return_value=Mock(all_topics=Mock(return_value={}))):
            with self.assertRaises(ValueError) as caught:
                config.Conf()
        self.assertIn('secrets.conf', str(caught.exception))
        self.assertNotIn('private-token-that-must-not-appear', str(caught.exception))

    def test_local_network_and_tracker_values_override_packaged_defaults(self):
        self.create_settings()
        with self.settings.open('a', encoding='utf-8') as stream:
            stream.write('\n[Network]\ntimeout = 17\nattempts = 4\n')
        current = ConfigParser(interpolation=None)
        current.read(self.settings)
        current['RuTracker']['timeout'] = '9.5'
        with self.settings.open('w', encoding='utf-8') as stream:
            current.write(stream)
        self.update.write_text('', encoding='utf-8')
        with patch.object(config, 'QBT', return_value=Mock(all_topics=Mock(return_value={}))):
            conf = config.Conf()
        self.assertEqual(conf.auth['rutracker']['timeout'], 9.5)
        self.assertEqual(conf.auth['teamhd']['timeout'], 17)
        self.assertEqual(conf.auth['rutracker']['attempts'], 4)

    def test_invalid_network_values_are_reported_without_environment_credentials(self):
        for field, value in [('timeout', '0'), ('attempts', '-1'), ('retry_delay', '-1')]:
            with self.subTest(field=field):
                self.create_settings()
                with self.settings.open('a', encoding='utf-8') as stream:
                    stream.write(f'\n[Network]\n{field} = {value}\n')
                self.update.write_text('', encoding='utf-8')
                with patch.object(config, 'QBT', return_value=Mock(all_topics=Mock(return_value={}))), \
                        patch.dict('os.environ', {'TORRUPD_RUTRACKER_PASSWORD': 'private-value'}):
                    with self.assertRaises(ValueError) as caught:
                        config.Conf()
                self.assertNotIn('private-value', str(caught.exception))

    def test_secrets_file_and_environment_override_legacy_credentials_without_rewriting_settings(self):
        self.create_settings()
        self.update.write_text('', encoding='utf-8')
        original = self.settings.read_bytes()
        (self.work_dir / 'secrets.conf').write_text(
            '[RuTracker]\nusername = file-user\npassword = file%password\ncookie = file-cookie\n',
            encoding='utf-8',
        )
        with patch.object(config, 'QBT', return_value=Mock(all_topics=Mock(return_value={}))), \
                patch.dict('os.environ', {'TORRUPD_RUTRACKER_PASSWORD': 'environment%password'}):
            conf = config.Conf()
        self.assertEqual(conf.auth['rutracker']['username'], 'file-user')
        self.assertEqual(conf.auth['rutracker']['password'], 'environment%password')
        self.assertEqual(conf.auth['rutracker']['cookie'], 'file-cookie')
        self.assertEqual(self.settings.read_bytes(), original)

    def test_environment_only_cookie_is_not_written_to_settings(self):
        self.create_settings()
        self.update.write_text('', encoding='utf-8')
        original = self.settings.read_bytes()
        with patch.object(config, 'QBT', return_value=Mock(all_topics=Mock(return_value={}))), \
                patch.dict('os.environ', {'TORRUPD_RUTRACKER_COOKIE': 'environment-cookie'}):
            conf = config.Conf()
            conf.persist_cookie('rutracker', 'environment-cookie', 'changed-agent')
        self.assertEqual(self.settings.read_bytes(), original)

    def test_cookie_refresh_uses_private_file_and_preserves_other_credentials(self):
        self.create_settings()
        self.update.write_text('', encoding='utf-8')
        original = self.settings.read_bytes()
        secrets = self.work_dir / 'secrets.conf'
        secrets.write_text('[RuTracker]\npassword = retained%password\n', encoding='utf-8')
        with patch.object(config, 'QBT', return_value=Mock(all_topics=Mock(return_value={}))):
            conf = config.Conf()
        conf.persist_cookie('rutracker', 'new-private-cookie', 'new-agent')
        saved = ConfigParser(interpolation=None)
        saved.read(secrets)
        self.assertEqual(saved['RuTracker']['cookie'], 'new-private-cookie')
        self.assertEqual(saved['RuTracker']['useragent'], 'new-agent')
        self.assertEqual(saved['RuTracker']['password'], 'retained%password')
        self.assertEqual(self.settings.read_bytes(), original)


    def test_client_timing_settings_use_packaged_defaults_for_legacy_files(self):
        self.create_settings()
        self.update.write_text('', encoding='utf-8')
        with patch.object(config, 'QBT', return_value=Mock(all_topics=Mock(return_value={}))):
            conf = config.Conf()
        self.assertEqual(conf.auth['qbittorrent']['preflight_attempts'], 1)
        self.assertEqual(conf.auth['qbittorrent']['post_add_attempts'], 5)
        self.assertEqual(conf.auth['qbittorrent']['post_add_retry_delay'], 2)
        self.assertFalse(conf.auth['qbittorrent'].get('rpc_timeout'))
        self.assertEqual(conf.auth['transmission']['rpc_timeout'], 30)

    def test_client_timing_overrides_reach_the_selected_client_as_numbers(self):
        self.create_settings()
        current = ConfigParser(interpolation=None)
        current.read(self.settings)
        current['qBittorrent'].update(preflight_attempts='3', post_add_attempts='7',
                                     post_add_retry_delay='0', rpc_timeout='6.5')
        with self.settings.open('w', encoding='utf-8') as stream:
            current.write(stream)
        self.update.write_text('', encoding='utf-8')
        with patch.object(config, 'QBT', return_value=Mock(all_topics=Mock(return_value={}))) as factory:
            config.Conf()
        settings = factory.call_args.args[0]
        self.assertEqual((settings['preflight_attempts'], settings['post_add_attempts'],
                          settings['post_add_retry_delay'], settings['rpc_timeout']),
                         (3, 7, 0.0, 6.5))

    def test_invalid_client_timing_values_are_rejected_without_echoing_credentials(self):
        invalid = (
            ('qBittorrent', 'preflight_attempts', '0'),
            ('qBittorrent', 'post_add_attempts', '1.5'),
            ('qBittorrent', 'post_add_retry_delay', '-1'),
            ('qBittorrent', 'post_add_retry_delay', 'nan'),
            ('qBittorrent', 'rpc_timeout', '0'),
            ('qBittorrent', 'rpc_timeout', 'inf'),
            ('Transmission', 'rpc_timeout', '-2'),
        )
        for section, field, value in invalid:
            with self.subTest(section=section, field=field, value=value):
                self.create_settings(torrent_client=section)
                current = ConfigParser(interpolation=None)
                current.read(self.settings)
                current[section][field] = value
                with self.settings.open('w', encoding='utf-8') as stream:
                    current.write(stream)
                self.update.write_text('', encoding='utf-8')
                with patch.object(config, 'QBT', return_value=Mock(all_topics=Mock(return_value={}))), \
                        patch.object(config, 'TM', return_value=Mock(all_topics=Mock(return_value={}))):
                    with self.assertRaises(ValueError) as caught:
                        config.Conf()
                self.assertIn(field, str(caught.exception))
                self.assertNotIn('sample-password', str(caught.exception))


    def test_invalid_unused_client_settings_do_not_stop_the_selected_client(self):
        self.create_settings()
        current = ConfigParser(interpolation=None)
        current.read(self.settings)
        current['Transmission']['rpc_timeout'] = 'invalid'
        with self.settings.open('w', encoding='utf-8') as stream:
            current.write(stream)
        self.update.write_text('', encoding='utf-8')
        with patch.object(config, 'QBT', return_value=Mock(all_topics=Mock(return_value={}))) as factory:
            config.Conf()
        factory.assert_called_once()


if __name__ == '__main__':
    unittest.main()
