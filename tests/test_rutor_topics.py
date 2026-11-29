"""Rutor topic discovery and configuration through the public entry points."""

import importlib
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from bencoder import bencode
import client
import config
import torrent_updater


class RutorTopicContracts(unittest.TestCase):
    def make_client(self, comments):
        inventory = client.TorrentClient({})
        torrents = [{'comment': comment, 'hash': str(index)}
                    for index, comment in enumerate(comments)]
        inventory.iter_torrents = Mock(return_value=torrents)
        return inventory, torrents

    def test_rutor_url_variants(self):
        for host in ('rutor.info', 'rutor.is', 'www.rutor.info', 'www.rutor.is'):
            for scheme in ('http', 'https'):
                for suffix in ('', '/', '/release-name', '/version-1.2/3.4-release', '/release/?a=1#comments'):
                    url = f'{scheme}://{host}/torrent/123{suffix}'
                    with self.subTest(url=url):
                        self.assertEqual(client.parse_topic(url), ('rutor', '123'))

    def test_rejects_malformed_and_unrelated_urls(self):
        urls = ('https://rutor.info.evil.test/torrent/123',
                'https://rutor.info.evil.test/details.php?id=123',
                'https://evil.test/rutor.info/torrent/123',
                'https://rutor.is/torrent/123abc', 'https://rutor.is/torrent/',
                'https://rutor.is/torrent/-123', 'https://rutor.is/download/123',
                'https://rutor.info/download/123?id=123',
                'https://rutor.info/torrent/\u0661\u0662\u0663',
                'https://user:password@rutor.is/torrent/123',
                'https://rutor.is:8080/torrent/123', 'https://d.rutor.is/torrent/123',
                'ftp://rutor.is/torrent/123', 'https://[invalid/torrent/123', '', None)
        for url in urls:
            with self.subTest(url=url):
                self.assertIsNone(client.parse_topic(url))

    def test_snapshot_collects_and_deduplicates_rutor_topics(self):
        inventory, _ = self.make_client(['http://rutor.is/torrent/123',
                                         'https://www.rutor.info/torrent/123/name',
                                         'https://rutor.info/torrent/1234', ''])
        self.assertEqual(inventory.all_topics(), {'rutor': ['123', '1234']})

    def test_both_lookups_use_exact_rutor_id_and_host(self):
        for method in ('get_torrent_by_topic', 'search_torrent_by_topic'):
            inventory, torrents = self.make_client([
                'https://rutor.info/torrent/1234',
                'https://evil.test/rutor/torrent/123',
                'https://rutor.info.evil.test/torrent/123',
                'https://www.rutor.is/torrent/123/correct-release',
            ])
            with self.subTest(method=method):
                self.assertIs(getattr(inventory, method)('rutor', '123'), torrents[3])
                self.assertIsNone(getattr(inventory, method)('rutor', '12'))

    def test_skip_tags_excludes_rutor_topic(self):
        inventory, _ = self.make_client(['https://rutor.is/torrent/123'])
        inventory.skip_tags = {'stasis'}
        inventory.torrent_tags = Mock(return_value=['STASIS'])
        self.assertEqual(inventory.all_topics(), {})
        self.assertIsNone(inventory.get_torrent_by_topic('rutor', '123'))

    def test_config_sources_use_discovered_section_and_packaged_default(self):
        for source in ('client', 'file'):
            for section in ('', '\n[Rutor]\nurl = https://rutor.is\npassword = ignored\n'):
                with self.subTest(source=source, section=section), TemporaryDirectory() as directory:
                    root = Path(directory)
                    (root / 'settings.conf').write_text(
                        f'[Settings]\nclient = qBittorrent\nsource = {source}\n' + section, encoding='utf-8')
                    (root / 'update.list').write_text('[Rutor]\n123\n123 # duplicate\n1234\n', encoding='utf-8')
                    inventory = Mock()
                    inventory.all_topics.return_value = {'rutor': ['123', '1234']}
                    with patch.object(config, 'work_dir', return_value=directory), \
                            patch.object(config, 'QBT', return_value=inventory):
                        conf = config.Conf()
                    self.assertEqual(conf.tracker_ids['rutor'], ['123', '1234'])
                    self.assertEqual(conf.auth['rutor']['url'],
                                     'https://rutor.is' if section else 'https://rutor.info')
                    self.assertNotIn('password', conf.auth['rutor'])
                    self.assertEqual(conf.registry['rutor'].access, 'public')

    def test_generated_templates_include_discovered_rutor(self):
        with TemporaryDirectory() as directory:
            with patch.object(config, 'work_dir', return_value=directory), \
                    patch.object(config, 'QBT', return_value=Mock(all_topics=Mock(return_value={}))):
                config.Conf()
            self.assertIn('[Rutor]', (Path(directory) / 'update.list').read_text())
            from configparser import ConfigParser
            settings = ConfigParser(interpolation=None)
            settings.read(Path(directory) / 'settings.conf')
            self.assertEqual(settings['Rutor']['url'], 'https://rutor.info')

    def test_main_uses_existing_qbittorrent_replacement_only_after_validation(self):
        adapter = importlib.import_module('trackers.adapters.rutor')
        payload = bencode({b'info': {b'name': b'release', b'length': 4,
                          b'piece length': 16384, b'pieces': b'a' * 20}})
        fingerprint = client.torrent_infohash(payload)
        page = (f'<div id="download"><a href="/download/123">file</a>'
                f'<a href="magnet:?xt=urn:btih:{fingerprint}">magnet</a></div>')
        for source, candidate in (('client', payload), ('file', payload), ('client', b'<html>blocked</html>')):
            with self.subTest(source=source, valid=candidate == payload), TemporaryDirectory() as directory:
                root = Path(directory)
                (root / 'settings.conf').write_text(
                    f'[Settings]\nclient = qBittorrent\nsource = {source}\n'
                    '[Rutor]\nurl = https://rutor.is\nattempts = 1\n', encoding='utf-8')
                (root / 'update.list').write_text('[Rutor]\n123\n', encoding='utf-8')
                inventory = client.QBT.__new__(client.QBT)
                client.TorrentClient.__init__(inventory, {})
                old = {'comment': 'https://rutor.info/torrent/123', 'hash': '0' * 40,
                       'name': 'release', 'save_path': '/downloads', 'tags': '',
                       'category': 'tv', 'state': 'pausedUP'}
                inventory.iter_torrents = Mock(return_value=[old])
                inventory.torrent_comment = lambda torrent: torrent['comment']
                inventory.refresh_torrent = Mock(return_value=old)
                inventory.replace_torrent = Mock(return_value=client.ReplacementResult.UPDATED)
                session = Mock()
                session.get.side_effect = [SimpleNamespace(status_code=200, text=page),
                                           SimpleNamespace(status_code=200, content=candidate)]
                with patch.object(config, 'work_dir', return_value=directory), \
                        patch.object(config, 'QBT', return_value=inventory), \
                        patch.object(torrent_updater, 'setup_logging'), \
                        patch.object(torrent_updater, 'log_file_path', return_value=str(root / 'run.log')), \
                        patch.object(torrent_updater.requests, 'get', return_value=Mock(status_code=200)), \
                        patch.object(adapter.requests, 'Session', return_value=session):
                    torrent_updater.main()
                if candidate == payload:
                    inventory.replace_torrent.assert_called_once()
                    self.assertEqual(inventory.replace_torrent.call_args.args[:2], (payload, old))
                else:
                    inventory.replace_torrent.assert_not_called()


if __name__ == '__main__':
    unittest.main()
