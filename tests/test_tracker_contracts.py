"""Offline contracts for the trackers supported by the upstream release."""

from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from bencoder import bdecode, bencode
from feedparser import FeedParserDict

import tracker
from trackers import base, cloudflare, feed as feed_module


HASH = '0123456789abcdef0123456789abcdef01234567'
OTHER_HASH = 'f' * 40


def response(html='', content=b'torrent', status=200, url='https://tracker.test/topic'):
    return SimpleNamespace(text=html, content=content, status_code=status, url=url,
                           headers={'Content-Type': 'text/html; charset=utf-8'})


def auth(url='https://tracker.test/'):
    return dict(url=url, username='Тест', password='test-password', cookie='',
                useragent='', flaresolverr='', announcekey='')


class OfflineTrackerTests(unittest.TestCase):
    def setUp(self):
        # Any unplanned network access fails immediately, even without Docker's
        # network isolation. Each test supplies the boundary it exercises.
        for name in ('get', 'post', 'Session'):
            boundary = patch.object(tracker.requests, name,
                                    side_effect=AssertionError('unexpected network access'))
            boundary.start()
            self.addCleanup(boundary.stop)
        sleep = patch.object(tracker.time, 'sleep')
        sleep.start()
        self.addCleanup(sleep.stop)


class TrackerPageContracts(OfflineTrackerTests):
    def test_rutracker_reads_topic_hash_and_builds_download_url(self):
        page = response(f'<a class="magnet-link" href="magnet:?xt=urn:btih:{HASH}">m</a>')
        session = Mock()
        session.get.side_effect = [page, response(content=b'<html>not a torrent</html>')]
        item = tracker.RuTracker(auth('https://rutracker.test/'), '123', session)
        self.assertEqual(item.fingerprint, HASH)
        self.assertEqual(item.topic_url, 'https://rutracker.test/forum/viewtopic.php?t=123')
        self.assertEqual(item.download_url, 'https://rutracker.test/forum/dl.php?t=123')
        self.assertEqual(item.download_torrent(), b'<html>not a torrent</html>')
        session.post.assert_not_called()

    def test_rutracker_patches_missing_primary_announce_key(self):
        item = tracker.RuTracker.__new__(tracker.RuTracker)
        item.announce_key = b'fixture-key'
        torrent = bencode({b'announce': b'https://tracker.test/announce',
                           b'info': {b'name': b'fixture'}})
        patched = bdecode(item.fix_announcers(torrent))
        self.assertEqual(patched[b'announce'], b'https://tracker.test/announce?pk=fixture-key')
        self.assertEqual(patched[b'info'], {b'name': b'fixture'})

    def test_rutracker_keeps_existing_announce_key(self):
        item = tracker.RuTracker.__new__(tracker.RuTracker)
        item.announce_key = b'replacement'
        torrent = bencode({b'announce': b'https://tracker.test/announce?pk=original',
                           b'info': {b'name': b'fixture'}})
        self.assertEqual(item.fix_announcers(torrent), torrent)

    def test_nnmclub_uses_post_id_and_resolves_download_link(self):
        page = response(f'<a title="Примагнититься" href="magnet:?xt=urn:btih:{HASH}">m</a>'
                        '<a href="viewtopic.php?t=456">topic</a>'
                        '<a href="download.php?id=789">Скачать</a>')
        session = Mock()
        session.get.side_effect = [page, page, response(content=b'nnm-torrent')]
        item = tracker.NNMClub(auth('https://nnm.test/'), '123', session)
        self.assertEqual(item.fingerprint, HASH)
        self.assertEqual(item.display_id, '123 (456)')
        self.assertEqual(item.topic_url, 'https://nnm.test/forum/viewtopic.php?p=123')
        self.assertEqual(item.download_torrent(), b'nnm-torrent')
        self.assertEqual(session.get.call_args.args[0], 'https://nnm.test/forum/download.php?id=789')

    def test_nnmclub_missing_download_link_returns_none(self):
        page = response(f'<a title="Примагнититься" href="magnet:?xt=urn:btih:{HASH}">m</a>')
        session = Mock()
        session.get.return_value = page
        item = tracker.NNMClub(auth(), '123', session)
        self.assertIsNone(item.download_torrent())
        self.assertEqual(session.get.call_count, 2)

    def test_kinozal_reads_byte_size_and_uses_authenticated_download_subdomain(self):
        session = Mock()
        session.get.side_effect = [response('<span class="floatright green n">1 GB (1,234,567)</span>'),
                                   response(content=b'kinozal-torrent')]
        item = tracker.Kinozal(auth('https://kinozal.test/'), '123', session)
        self.assertEqual(item.fingerprint, '1234567')
        self.assertEqual(item.topic_url, 'https://kinozal.test/details.php?id=123')
        self.assertEqual(item.download_torrent(), b'kinozal-torrent')
        self.assertEqual(session.get.call_args.args[0], 'https://dl.kinozal.test/download.php?id=123')

    def test_kinozal_retries_login_redirect_before_reading_size(self):
        session = Mock()
        session.get.side_effect = [response(url='https://kinozal.test/login.php'),
                                   response('<span class="floatright green n">4 MB (4096)</span>')]
        item = tracker.Kinozal(auth('https://kinozal.test/'), '123', session)
        self.assertEqual(item.fingerprint, '4096')
        self.assertEqual(session.get.call_count, 2)

    def test_kinozal_missing_size_exhausts_bounded_attempts(self):
        session = Mock()
        session.get.return_value = response('<html>unavailable</html>')
        item = tracker.Kinozal(auth(), '123', session)
        self.assertEqual(item.fingerprint, '')
        self.assertEqual(session.get.call_count, 5)

    def test_booktracker_matches_attachment_hash_and_uses_topic_number_from_magnet(self):
        page = response('<a href="viewtopic.php?t=1">rules</a>'
                        f'<a class="magnet-link" data-topic_id="456" href="magnet:?xt=urn:btih:{HASH}">m</a>'
                        f'<table class="attach"><span id="tor-hash">{OTHER_HASH}</span>'
                        '<a href="download.php?id=111">other</a></table>'
                        f'<table class="attach"><span id="tor-hash">{HASH}</span>'
                        '<a href="download.php?id=789">wanted</a></table>')
        session = Mock()
        session.get.side_effect = [page, response(content=b'book-torrent')]
        item = tracker.BookTracker(auth('https://booktracker.test/'), '123', session)
        self.assertEqual(item.fingerprint, HASH)
        self.assertEqual(item.display_id, '123 (456)')
        self.assertEqual(item.topic_url, 'https://booktracker.test/viewtopic.php?p=123')
        self.assertEqual(item.download_torrent(), b'book-torrent')
        self.assertEqual(session.get.call_args.args[0], 'https://booktracker.test/download.php?id=789')
        self.assertEqual(session.get.call_count, 2)

    def test_booktracker_falls_back_to_hash_span_without_magnet(self):
        session = Mock()
        session.get.return_value = response(f'<span id="tor-hash"> {HASH} </span>'
                                           '<a href="download.php?id=789">download</a>')
        item = tracker.BookTracker(auth('https://booktracker.test/'), '123', session)
        self.assertEqual(item.fingerprint, HASH)
        self.assertEqual(item.display_id, '123')
        self.assertEqual(item.download_url, 'https://booktracker.test/download.php?id=789')

    def test_missing_magnet_or_failed_request_has_no_hash(self):
        for reply in (response('<html>no magnet</html>'), None):
            with self.subTest(reply=reply):
                item = tracker.Tracker(auth(), '123', Mock())
                item.topic_url = 'https://tracker.test/topic'
                item.magnet_find = {'class': 'magnet-link'}
                with patch.object(item, 'authenticated_get', return_value=reply):
                    self.assertEqual(item.get_actual_hash(), '')

    def test_login_forms_preserve_tracker_field_names_and_encoding(self):
        cases = [(tracker.RuTracker, 'https://tracker.test/forum/login.php', 'login_username', True),
                 (tracker.NNMClub, 'https://tracker.test/forum/login.php', 'username', True),
                 (tracker.Kinozal, 'https://tracker.test/takelogin.php', 'username', True),
                 (tracker.BookTracker, 'https://tracker.test/login.php', 'login_username', False)]
        for cls, expected_url, field, encoded in cases:
            with self.subTest(tracker=cls.__name__):
                url, fields = cls.login_url_and_params(auth())
                self.assertEqual(url, expected_url)
                self.assertEqual(fields[field], 'Тест'.encode('cp1251') if encoded else 'Тест')
                self.assertIn('test-password', fields.values())
                self.assertEqual(cls.default_encoding, 'windows-1251' if encoded else 'utf-8')


class TeamHDContracts(OfflineTrackerTests):
    def test_feed_matches_requested_ids_and_keeps_placeholders_for_absent_topics(self):
        entries = [dict(id='https://team.test/details/id123/123', title='release',
                        link='https://team.test/download/123?passkey=fixture',
                        links=[{'length': '4096'}]),
                   dict(id='invalid', title='ignored')]
        feed = FeedParserDict(status=200, entries=entries)
        with patch.object(feed_module, 'feed_parse', return_value=feed):
            result = tracker.rss_parser('https://team.test/rss', ['123', '456'])
        self.assertEqual(result[0]['topic_id'], '123')
        self.assertEqual(result[0]['size'], '4096')
        self.assertEqual(result[1]['topic_id'], '')

    def test_failed_feed_returns_uncheckable_entries(self):
        for reply in (FeedParserDict(status=403, entries=[]), FeedParserDict(status=200, entries=[])):
            with self.subTest(status=reply.status), patch.object(feed_module, 'feed_parse', return_value=reply):
                self.assertEqual(tracker.rss_parser('https://team.test/rss', ['123'])[0]['topic_id'], '')
        with patch.object(feed_module, 'feed_parse', side_effect=ValueError('bad feed')):
            self.assertEqual(tracker.rss_parser('https://team.test/rss', ['123'])[0]['topic_id'], '')

    def test_feed_entry_is_the_topic_and_download_uses_passkey(self):
        entry = dict(topic_id='123', size='4096', name='release',
                     download_url='https://team.test/download/123?passkey=fixture')
        item = tracker.TeamHD(auth('https://team.test/'), entry)
        self.assertEqual(item.display_id, '123')
        self.assertEqual(item.fingerprint, '4096')
        self.assertEqual(item.topic_url, 'https://team.test/details/id123')
        with patch.object(tracker.requests, 'get', return_value=response(content=b'team-torrent')) as get:
            self.assertEqual(item.download_torrent(), b'team-torrent')
        self.assertEqual(get.call_args.args[0], entry['download_url'])

    def test_download_failure_does_not_log_passkey_url(self):
        entry = dict(topic_id='123', size='4096', name='release',
                     download_url='https://team.test/download/123?passkey=fixture-secret')
        item = tracker.TeamHD(auth(), entry)
        with patch.object(tracker.requests, 'get', side_effect=tracker.RequestException('offline')), \
                self.assertLogs(level='ERROR') as log:
            self.assertIsNone(item.download_torrent())
        self.assertIn('topic 123', '\n'.join(log.output))
        self.assertNotIn('fixture-secret', '\n'.join(log.output))


    def test_rss_timeout_reaches_only_its_urllib_request(self):
        import socket
        import urllib.error
        import urllib.request
        from trackers.adapters.teamhd import prepare_topics

        original_default = socket.getdefaulttimeout()
        for timeout in (None, 4.5):
            with self.subTest(timeout=timeout):
                settings = auth('https://team.test/')
                if timeout is not None:
                    settings['rss_timeout'] = timeout
                observed = []

                def stop_before_network(handler, connection_class, request, **kwargs):
                    observed.append(request.timeout)
                    raise urllib.error.URLError('offline probe')

                with patch.object(urllib.request.HTTPSHandler, 'do_open',
                                  autospec=True, side_effect=stop_before_network):
                    prepare_topics(settings, ['123'])
                self.assertEqual(len(observed), 1)
                self.assertEqual(observed[0], socket._GLOBAL_DEFAULT_TIMEOUT if timeout is None else timeout)
                self.assertEqual(socket.getdefaulttimeout(), original_default)


class AccessContracts(OfflineTrackerTests):
    def test_provided_session_is_reused_without_login(self):
        session = Mock()
        page = response()
        session.get.return_value = page
        item = tracker.Tracker(auth(), '123', session)
        self.assertIs(item.authenticated_get('https://tracker.test/topic'), page)
        session.post.assert_not_called()

    def test_missing_session_logs_in_once_and_reuses_it(self):
        session = Mock()
        session.get.return_value = response()
        item = tracker.Tracker(auth(), '123')
        item.login_url = 'https://tracker.test/login'
        item.post_params = {'username': 'fixture'}
        with patch.object(tracker.requests, 'Session', return_value=session):
            item.authenticated_get('https://tracker.test/a')
            item.authenticated_get('https://tracker.test/b')
        session.post.assert_called_once_with(item.login_url, data=item.post_params, timeout=30)
        self.assertEqual(session.get.call_count, 2)

    def test_cookie_path_skips_session_login_and_sends_browser_headers(self):
        credentials = auth()
        credentials.update(cookie='session=fixture', useragent='fixture-agent')
        item = tracker.Tracker(credentials, '123')
        page = response()
        with patch.object(tracker.requests, 'get', return_value=page) as get:
            self.assertIs(item.authenticated_get('https://tracker.test/topic'), page)
        self.assertEqual(get.call_args.kwargs['headers'],
                         {'Cookie': 'session=fixture', 'User-Agent': 'fixture-agent'})
        self.assertEqual(get.call_args.kwargs['impersonate'], 'chrome')
        tracker.requests.Session.assert_not_called()

    def test_transient_network_error_retries_and_exhaustion_returns_none(self):
        item = tracker.Tracker(auth(), '123', Mock())
        page = response()
        item.session.get.side_effect = [tracker.RequestException('transient'), page]
        self.assertIs(item.authenticated_get('https://tracker.test/topic'), page)
        self.assertEqual(item.session.get.call_count, 2)
        item.session.get.reset_mock()
        item.session.get.side_effect = tracker.RequestException('offline')
        self.assertIsNone(item.authenticated_get('https://tracker.test/topic', attempts=2))
        self.assertEqual(item.session.get.call_count, 2)

    def test_challenge_cookie_refresh_preserves_login_and_updates_shared_auth(self):
        credentials = auth()
        credentials.update(cookie='session=keep; cf_clearance=old', flaresolverr='http://solver/v1')
        item = tracker.Tracker(credentials, '123')
        challenge = response('Just a moment...', status=403)
        page = response('ready')
        with patch.object(tracker.requests, 'get', side_effect=[challenge, page]), \
                patch.object(base, 'solve_challenge_via_flaresolverr',
                             return_value=('cf_clearance=new', 'updated-agent')) as solve:
            self.assertIs(item.authenticated_get('https://tracker.test/exact-topic'), page)
        solve.assert_called_once_with('http://solver/v1', 'https://tracker.test/exact-topic')
        self.assertEqual(credentials['cookie'], 'session=keep; cf_clearance=new')
        self.assertEqual(credentials['useragent'], 'updated-agent')

    def test_failed_challenge_is_cached_for_remaining_topics(self):
        credentials = auth()
        credentials.update(cookie='session=keep', flaresolverr='http://solver/v1')
        first = tracker.Tracker(credentials, '123')
        second = tracker.Tracker(credentials, '456')
        with patch.object(tracker.requests, 'get', return_value=response('Just a moment...', status=503)), \
                patch.object(base, 'solve_challenge_via_flaresolverr', return_value=(None, None)) as solve:
            first.authenticated_get('https://tracker.test/first')
            second.authenticated_get('https://tracker.test/second')
        self.assertTrue(first.cf_blocked)
        self.assertTrue(second.cf_blocked)
        self.assertTrue(credentials['cf_solve_failed'])
        solve.assert_called_once()

    def test_open_root_with_cookie_avoids_login_probe(self):
        credentials = auth()
        credentials['cookie'] = 'session=fixture'
        with patch.object(tracker.requests, 'get', return_value=response()) as get:
            self.assertEqual(tracker.resolve_tracker_access('rutracker', credentials, tracker.RuTracker),
                             (True, False))
        self.assertEqual(get.call_count, 1)

    def test_anonymous_root_checks_login_page_and_solves_only_when_blocked(self):
        credentials = auth()
        credentials['flaresolverr'] = 'http://solver/v1'
        with patch.object(tracker.requests, 'get', side_effect=[response(), response('Just a moment...', status=403)]), \
                patch.object(cloudflare, 'solve_login_via_flaresolverr',
                             return_value=('session=new', 'new-agent')) as solve:
            self.assertEqual(tracker.resolve_tracker_access('rutracker', credentials, tracker.RuTracker),
                             (True, True))
        self.assertEqual(credentials['cookie'], 'session=new')
        self.assertEqual(credentials['useragent'], 'new-agent')
        self.assertEqual(solve.call_args.args[1], 'https://tracker.test/forum/login.php')

    def test_blocked_tracker_without_solver_is_unreachable(self):
        credentials = auth()
        with patch.object(tracker.requests, 'get', return_value=response('Just a moment...', status=403)):
            self.assertEqual(tracker.resolve_tracker_access('rutracker', credentials, tracker.RuTracker),
                             (False, False))
        self.assertEqual(credentials['cookie'], '')

    def test_solver_login_rejects_captcha_and_accepts_authenticated_cookies(self):
        solution = {'status': 'ok', 'solution': {'response': 'CAP_SID form',
                    'cookies': [{'name': 'session', 'value': 'fixture'}], 'userAgent': 'agent'}}
        with patch.object(cloudflare, 'flaresolverr_request', return_value=solution):
            self.assertEqual(tracker.solve_login_via_flaresolverr('http://solver', 'https://tracker/login', {}),
                             (None, None))
        solution['solution']['response'] = 'Welcome'
        with patch.object(cloudflare, 'flaresolverr_request', return_value=solution) as request:
            self.assertEqual(tracker.solve_login_via_flaresolverr('http://solver', 'https://tracker/login',
                             {'username': b'fixture'}), ('session=fixture', 'agent'))
        self.assertEqual(request.call_args.args[1]['postData'], 'username=fixture')

    def test_solver_retries_failure_then_returns_solution(self):
        failed = Mock()
        failed.json.return_value = {'status': 'error', 'message': 'cold start'}
        success = Mock()
        success.json.return_value = {'status': 'ok', 'solution': {'response': 'ready'}}
        with patch.object(tracker.requests, 'post', side_effect=[failed, success]) as post:
            self.assertEqual(tracker.flaresolverr_request('http://solver', {'cmd': 'request.get'}, 'test'),
                             success.json.return_value)
        self.assertEqual(post.call_count, 2)

    def test_login_failure_markers_stay_tracker_specific(self):
        html = '<input name="username">'
        self.assertTrue(tracker._login_response_looks_unauthenticated(html, tracker.NNMClub.login_failure_markers))
        self.assertFalse(tracker._login_response_looks_unauthenticated(html, tracker.Kinozal.login_failure_markers))


if __name__ == '__main__':
    unittest.main()
