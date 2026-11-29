"""NNMClub tracker adapter."""

import logging
from bs4 import BeautifulSoup
from urllib.parse import urljoin
from trackers.base import Tracker
from trackers.cloudflare import LOGIN_FAILURE_MARKERS
from trackers.settings import module_defaults, value_for
from trackers.registry import TrackerDefinition

default_encoding = module_defaults(__import__(__name__, fromlist=['']), 'NNMClub').get('encoding', 'utf-8')

class NNMClub(Tracker):

    default_encoding = default_encoding
    login_failure_markers = LOGIN_FAILURE_MARKERS + ('name="username"',)

    @staticmethod
    def login_url_and_params(auth):
        base_url = urljoin(value_for(NNMClub, auth, 'url'), value_for(NNMClub, auth, 'forum_path'))
        login_url = urljoin(base_url, value_for(NNMClub, auth, 'login_path'))
        post_params = {
            'login': 'Вход',
            'username': auth['username'].encode('Windows-1251'),
            'password': auth.get('password', ''),
        }
        return login_url, post_params

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.login_url, login_params = self.login_url_and_params(self.auth)
        self.post_params.update(login_params)
        self.base_url = urljoin(self.setting('url'), self.setting('forum_path'))
        topic_path = self.setting('topic_path')
        self.topic_url = urljoin(self.base_url, topic_path.format(topic_id=self.topic_id))
        self.download_url = ''
        self.magnet_find = {'title': 'Примагнититься'}
        self.fingerprint = self.get_actual_hash()
        self.display_id = self._build_display_id()

    def download_torrent(self) -> bytes | None:
        response = self.authenticated_get(self.topic_url)
        if response is None:
            return None
        self.get_download_url(response)
        if not self.download_url:
            return None
        response = self.authenticated_get(self.download_url)
        return response.content if response is not None else None
    def get_download_url(self, response):
        topic = BeautifulSoup(response.text, features='html.parser')
        try:
            href = topic.find(lambda tag: tag.name == 'a' and 'Скачать' in tag.text).get('href')
        except AttributeError:
            logging.warning(
                f'[nnmclub] download link not found on {self.topic_url} '
                f'(not logged in or cookie expired?)'
            )
            self.download_url = ''
            return
        self.download_url = urljoin(self.base_url, href)


TRACKER = TrackerDefinition(
    key='nnmclub', section='NNMClub', adapter=NNMClub, fingerprint='hash',
    access='login', order=20, requires_local_url=True,
    settings=('url', 'encoding', 'forum_path', 'login_path', 'topic_path'),
    secrets=('username', 'password', 'cookie', 'useragent'),
)
