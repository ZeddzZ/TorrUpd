"""Regressions for failed tracker requests and invalid metainfo responses."""

from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from bencoder import bencode

import torrent_updater
from trackers import base, cloudflare
from trackers.adapters.kinozal import Kinozal
from trackers.adapters.rutracker import RuTracker


def reply(html='', status=200):
    return SimpleNamespace(text=html, status_code=status,
                           headers={'Content-Type': 'text/html'},
                           url='https://kinozal.test/details.php?id=123')


class DownloadFailureContracts(unittest.TestCase):
    def test_missing_download_is_retried_without_aborting_update_run(self):
        tracker = Mock()
        tracker.download_torrent.side_effect = [None, bencode({b'info': {b'name': b'release'}})]
        name, payload = torrent_updater.get_torrent(tracker, 'kinozal', '123', attempts=2)
        self.assertEqual(name, 'release')
        self.assertEqual(payload, bencode({b'info': {b'name': b'release'}}))
        self.assertEqual(tracker.download_torrent.call_count, 2)

    def test_invalid_metainfo_shape_or_name_is_retried_and_exhausts_cleanly(self):
        invalid = [
            bencode({}),
            bencode({b'info': []}),
            bencode({b'info': {}}),
            bencode({b'info': {b'name': 123}}),
            bencode({b'info': {b'name': b'\xff'}}),
            bencode({b'info': {b'name': b''}}),
        ]
        for payload in invalid:
            with self.subTest(payload=payload):
                tracker = Mock()
                tracker.download_torrent.return_value = payload
                name, candidate = torrent_updater.get_torrent(tracker, 'kinozal', '123', attempts=2)
                self.assertFalse(name)
                self.assertFalse(candidate)
                self.assertEqual(tracker.download_torrent.call_count, 2)

    def test_existing_minimal_metainfo_name_contract_is_preserved(self):
        payload = bencode({b'info': {b'name': 'Релиз'.encode()}})
        tracker = Mock()
        tracker.download_torrent.return_value = payload
        self.assertEqual(torrent_updater.get_torrent(tracker, 'kinozal', '123', attempts=1),
                         ('Релиз', payload))


class PersistentChallengeContracts(unittest.TestCase):
    def test_persistent_challenge_does_not_repeat_solver_but_reachable_topics_still_work(self):
        auth = dict(url='https://kinozal.test/', username='fixture', password='fixture',
                    cookie='session=original', useragent='fixture-agent',
                    flaresolverr='http://solver.invalid/v1')
        challenge = reply('Just a moment...', status=403)
        page = reply('<span class="floatright green n">1 GB (1,234)</span>')
        with patch.object(base.requests, 'get', side_effect=[challenge, challenge, challenge, page]) as get, \
                patch.object(base, 'solve_challenge_via_flaresolverr',
                             return_value=('cf_clearance=fresh', 'fresh-agent')) as solve:
            first = Kinozal(auth, '123')
            self.assertEqual(first.fingerprint, '')
            self.assertTrue(first.cf_blocked)
            second = Kinozal(auth, '124')
            self.assertEqual(second.fingerprint, '')
            self.assertTrue(second.cf_blocked)
            reachable = Kinozal(auth, '125')
            self.assertEqual(reachable.fingerprint, '1234')
        self.assertEqual(solve.call_count, 1)
        self.assertEqual(get.call_count, 4)


class PreflightStatusContracts(unittest.TestCase):
    def test_origin_error_responses_exhaust_budget_without_challenge_solver(self):
        auth = dict(url='https://rutracker.test/', cookie='session=fixture',
                    useragent='fixture-agent', username='fixture', password='fixture',
                    flaresolverr='http://solver.invalid/v1')
        with patch.object(cloudflare.requests, 'get',
                          side_effect=[reply(status=520), reply(status=521), reply(status=521)]) as get, \
                patch.object(cloudflare, 'solve_login_via_flaresolverr') as solve:
            self.assertEqual(cloudflare.resolve_tracker_access('rutracker', auth, RuTracker, attempts=3),
                             (False, False))
        self.assertEqual(get.call_count, 3)
        solve.assert_not_called()
