"""Offline Rutor adapter and replacement acceptance tests with real parsers."""

import base64
import hashlib
import importlib
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import torrent_updater
from client import TransmissionAddResult


class RutorAdapterTests(unittest.TestCase):
    def setUp(self):
        self.tracker = importlib.import_module('trackers.adapters.rutor')
        self.updater = torrent_updater
        from bencoder import bencode
        self.bencode = bencode
        self.info = {b'name': b'release', b'length': 4,
                     b'piece length': 16384, b'pieces': b'a' * 20}
        self.hash = hashlib.sha1(bencode(self.info)).hexdigest()
        self.data = bencode({b'comment': b'http://rutor.is/torrent/123', b'info': self.info})
        self.session = Mock()
        self.session.get.return_value = self.response(self.page(), self.data)

    @staticmethod
    def response(html='', data=b'', status=200):
        return SimpleNamespace(status_code=status, text=html, content=data,
                               headers={'Content-Type': 'text/html'},
                               url='https://rutor.info/torrent/123')

    def page(self, magnet=None, download='//d.rutor.info/download/123', extra=''):
        magnet = magnet or self.hash
        return (f'<div id="download"><a href="{download}">Download</a>'
                f'<a href="magnet:?xt=urn:btih:{magnet}&amp;dn=release">Magnet</a>'
                f'{extra}</div><a href="magnet:?xt=urn:btih:{"b" * 40}">Related</a>')

    def adapter(self, html=None, response=None):
        self.session.get.return_value = response or self.response(html or self.page(), self.data)
        return self.tracker.Rutor(auth={'url': 'https://rutor.info'},
                                  topic_id='123', session=self.session)

    def config(self, current_hash=None, dry_run=False):
        old = dict(name='release', hash=current_hash or '0' * 40,
                   category='TV', tags='keep', save_path='/downloads', state='stalledUP')
        client = Mock(spec=['get_torrent_by_topic', 'skipped', 'refresh_torrent',
                            'remove_torrent', 'add_torrent'])
        client.get_torrent_by_topic.return_value = old
        client.skipped.return_value = False
        client.refresh_torrent.return_value = old
        return SimpleNamespace(client=client, tracker_ids={'rutor': ['123']},
                               auth={'rutor': {'url': 'https://rutor.info'}}, dry_run=dry_run)

    def run_updates(self, config):
        self.updater.run_through_tracker(
            config, {'rutor': self.session}, 'rutor',
            {'rutor': {'incarnation': self.tracker.Rutor, 'fingerprint': 'hash'}})

    def test_hash_and_download_come_from_download_block(self):
        adapter = self.adapter()
        self.assertEqual(adapter.fingerprint, self.hash)
        self.assertEqual(adapter.download_torrent(), self.data)
        self.assertEqual(self.session.get.call_args.args[0], 'https://d.rutor.info/download/123')
        self.assertIs(self.session.get.call_args.kwargs['allow_redirects'], False)
        self.session.post.assert_not_called()

    def test_magnet_hex_case_and_base32_normalize(self):
        tokens = [self.hash.upper(), base64.b32encode(bytes.fromhex(self.hash)).decode()]
        for token in tokens:
            with self.subTest(token=token):
                self.assertEqual(self.adapter(self.page(magnet=token)).fingerprint, self.hash)

    def test_missing_ambiguous_or_wrong_download_block_is_skipped(self):
        pages = [
            '<div id="other"><a href="magnet:?xt=urn:btih:' + self.hash + '">m</a></div>',
            '<div id="download"><a href="/download/123">d</a></div>',
            self.page(magnet='xyz'),
            self.page(magnet=self.hash + '&amp;xt=urn:btih:' + self.hash),
            self.page() + self.page(),
            self.page(extra='<a href="/download/123">second download</a>'),
            self.page(download='//d.rutor.info/download/1234'),
            self.page(download='https://unrelated.test/download/123'),
            self.page(extra=f'<a href="magnet:?xt=urn:btih:{"b" * 40}">ambiguous</a>'),
        ]
        for page in pages:
            with self.subTest(page=page):
                self.assertFalse(self.adapter(page).fingerprint)

    def test_http_failure_and_timeout_are_safe(self):
        for status in (302, 403, 404, 503):
            with self.subTest(status=status):
                self.assertFalse(self.adapter(response=self.response(self.page(), status=status)).fingerprint)
        self.session.get.side_effect = self.tracker.RequestException('timeout')
        adapter = self.tracker.Rutor(auth={'url': 'https://rutor.info'},
                                     topic_id='123', session=self.session)
        self.assertFalse(adapter.fingerprint)

    def test_download_http_failure_redirect_and_timeout_are_safe(self):
        adapter = self.adapter()
        for status in (302, 403, 404, 503):
            with self.subTest(status=status):
                self.session.get.return_value = self.response(data=self.data, status=status)
                self.assertFalse(adapter.download_torrent())
        self.session.get.side_effect = self.tracker.RequestException('download timeout')
        self.assertFalse(adapter.download_torrent())

    def test_valid_changed_torrent_replaced_after_validation(self):
        config = self.config()
        events = []

        def fetch(url, **kwargs):
            if '/download/' in url:
                events.append('download')
                return self.response(data=self.data)
            events.append('topic')
            return self.response(self.page())

        self.session.get.side_effect = fetch
        config.client.remove_torrent.side_effect = lambda *args: events.append('remove')
        def added(**kwargs):
            events.append('add')
            return TransmissionAddResult.ADDED

        config.client.add_torrent.side_effect = added
        self.run_updates(config)
        self.assertEqual(events, ['topic', 'download', 'remove', 'add'])
        config.client.remove_torrent.assert_called_once_with('0' * 40)
        config.client.add_torrent.assert_called_once()
        self.assertEqual(config.client.add_torrent.call_args.kwargs['torrent'], self.data)
        saved = config.client.add_torrent.call_args.kwargs['data']
        self.assertEqual((saved['path'], saved['category'], saved['tags']), ('/downloads', 'TV', 'keep'))

    def test_unchanged_hash_does_not_download_or_replace(self):
        config = self.config(current_hash=self.hash.upper())
        self.run_updates(config)
        self.assertEqual(self.session.get.call_count, 1)
        config.client.remove_torrent.assert_not_called()
        config.client.add_torrent.assert_not_called()

    def test_dry_run_downloads_and_checks_without_mutation(self):
        config = self.config(dry_run=True)
        self.run_updates(config)
        self.assertGreaterEqual(self.session.get.call_count, 2)
        config.client.remove_torrent.assert_not_called()
        config.client.add_torrent.assert_not_called()

    def test_bad_or_wrong_hash_torrent_never_reaches_replacement(self):
        wrong_info = dict(self.info)
        wrong_info[b'name'] = b'other'
        bad_inputs = [b'<html>blocked</html>', b'de', b'd4:infoi1ee', self.data + b'garbage',
                      self.bencode({b'info': wrong_info}), None]
        for payload in bad_inputs:
            with self.subTest(payload=payload):
                self.session.get.side_effect = None
                self.session.get.return_value = self.response(self.page(), data=payload)
                config = self.config()
                self.run_updates(config)
                config.client.remove_torrent.assert_not_called()
                config.client.add_torrent.assert_not_called()

    def test_multifile_v1_metainfo_can_be_downloaded(self):
        info = {b'name': b'release', b'files': [{b'length': 4, b'path': [b'episode.mkv']}],
                b'piece length': 16384, b'pieces': b'a' * 20}
        hash_value = hashlib.sha1(self.bencode(info)).hexdigest()
        data = self.bencode({b'info': info})
        adapter = self.adapter(self.page(magnet=hash_value))
        self.session.get.return_value = self.response(data=data)
        self.assertEqual(adapter.download_torrent(), data)

    def test_existing_tracker_download_contract_is_preserved(self):
        adapter = Mock()
        adapter.download_torrent.return_value = self.data
        self.assertEqual(self.updater.get_torrent(adapter, 'rutracker', '123'),
                         ('release', self.data))

    def test_invalid_metainfo_is_rejected_even_with_matching_hash(self):
        invalid_infos = [{b'name': b'release'},
                         {b'name': b'release', b'length': 4,
                          b'piece length': 16384, b'pieces': b'bad'},
                         {b'name': b'release', b'files': [1],
                          b'piece length': 16384, b'pieces': b'a' * 20}]
        for component in (b'', b'.', b'..', b'dir/file', b'dir\\file', b'file\x00name'):
            invalid_infos.append(dict(self.info))
            invalid_infos[-1][b'name'] = component
            invalid_infos.append({b'name': b'release',
                                  b'files': [{b'length': 4, b'path': [component]}],
                                  b'piece length': 16384, b'pieces': b'a' * 20})
        for invalid in invalid_infos:
            with self.subTest(info=invalid):
                hash_value = hashlib.sha1(self.bencode(invalid)).hexdigest()
                data = self.bencode({b'info': invalid})
                self.session.get.return_value = self.response(self.page(magnet=hash_value), data)
                config = self.config()
                self.run_updates(config)
                config.client.remove_torrent.assert_not_called()
                config.client.add_torrent.assert_not_called()


if __name__ == '__main__':
    unittest.main()
