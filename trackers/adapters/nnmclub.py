"""NNMClub tracker adapter."""

import logging
from bs4 import BeautifulSoup
from urllib.parse import urljoin
from trackers.base import Tracker
from trackers.cloudflare import LOGIN_FAILURE_MARKERS

class NNMClub(Tracker):

    default_encoding = 'windows-1251'
    login_failure_markers = LOGIN_FAILURE_MARKERS + ('name="username"',)

    @staticmethod
    def login_url_and_params(auth):
        base_url = urljoin(auth['url'], 'forum/')
        login_url = urljoin(base_url, 'login.php')
        post_params = {
            'login': 'Вход',
            'username': auth['username'].encode('Windows-1251'),
            'password': auth['password'],
        }
        return login_url, post_params

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.login_url, login_params = self.login_url_and_params(self.auth)
        self.post_params.update(login_params)
        self.base_url = urljoin(self.auth['url'], 'forum/')
        self.topic_url = urljoin(self.base_url, f'viewtopic.php?p={self.topic_id}')
        self.download_url = ''
        self.magnet_find = {'title': 'Примагнититься'}
        self.fingerprint = self.get_actual_hash()
        self.display_id = self._build_display_id()

    def download_torrent(self):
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
