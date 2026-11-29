"""RuTracker tracker adapter."""

import logging
from bencoder import bencode, bdecode, BTFailure
from urllib.parse import urljoin
from trackers.base import Tracker
from trackers.cloudflare import LOGIN_FAILURE_MARKERS
from trackers.settings import module_defaults, value_for
from trackers.registry import TrackerDefinition

default_encoding = module_defaults(__import__(__name__, fromlist=['']), 'RuTracker').get('encoding', 'utf-8')

class RuTracker(Tracker):

    default_encoding = default_encoding
    login_failure_markers = LOGIN_FAILURE_MARKERS + ('name="login_username"',)

    @staticmethod
    def login_url_and_params(auth):
        base_url = urljoin(value_for(RuTracker, auth, 'url'), value_for(RuTracker, auth, 'forum_path'))
        login_url = urljoin(base_url, value_for(RuTracker, auth, 'login_path'))
        post_params = {
            'login': 'Вход',
            'login_username': auth['username'].encode('Windows-1251'),
            'login_password': auth.get('password', ''),
        }
        return login_url, post_params

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.login_url, login_params = self.login_url_and_params(self.auth)
        self.post_params.update(login_params)
        self.announce_key = str(self.auth.get('announcekey', '')).encode('UTF-8')
        self.base_url = urljoin(self.setting('url'), self.setting('forum_path'))
        topic_path = self.setting('topic_path')
        download_path = self.setting('download_path')
        self.topic_url = urljoin(self.base_url, topic_path.format(topic_id=self.topic_id))
        self.download_url = urljoin(self.base_url, download_path.format(topic_id=self.topic_id))
        self.magnet_find = {'class': 'magnet-link'}
        self.fingerprint = self.get_actual_hash()

    def download_torrent(self) -> bytes | None:
        response = self.authenticated_get(self.download_url)
        if response is None:
            return None
        torrent_fix = self.fix_announcers(response.content)
        return torrent_fix

    def fix_announcers(self, torrent):
        try:
            torrent_decode = bdecode(torrent)
        except BTFailure:
            logging.warning(
                '[rutracker] downloaded data is not a valid torrent '
                '(Cloudflare challenge page or expired/invalid cookie?)'
            )
            return torrent
        announce_piece = bytes('?pk=', 'UTF-8')
        if announce_piece not in torrent_decode[b'announce'] and self.announce_key:
            torrent_decode[b'announce'] = torrent_decode[b'announce'] + announce_piece + self.announce_key
            try:
                announcers = torrent_decode[b'announce-list']
            except KeyError:
                logging.info('[rutracker] torrent has no announce-list, patched primary announce only')
            else:
                for ann_id, ann in enumerate(announcers):
                    if bytes('.t-ru.org', 'UTF-8') in ann[0]:
                        announce_fix = [ann[0] + bytes(f'?pk={self.announce_key}', 'UTF-8')]
                        announcers[ann_id] = announce_fix
            torrent_encode = bencode(torrent_decode)
            return torrent_encode
        return torrent


TRACKER = TrackerDefinition(
    key='rutracker', section='RuTracker', adapter=RuTracker, fingerprint='hash',
    access='login', order=10, requires_local_url=True,
    settings=('url', 'encoding', 'forum_path', 'login_path', 'topic_path', 'download_path'),
    secrets=('username', 'password', 'announcekey', 'cookie', 'useragent'),
)
