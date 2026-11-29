"""TeamHD tracker adapter."""

import logging
from curl_cffi import requests
from curl_cffi.requests.exceptions import RequestException
from urllib.parse import urljoin
from trackers.base import Tracker, extract_base_url
from trackers.feed import rss_parser
from trackers.settings import module_defaults, optional_timeout, value_for, network_value
from trackers.registry import TrackerDefinition

default_encoding = module_defaults(__import__(__name__, fromlist=['']), 'TeamHD').get('encoding', 'utf-8')


def prepare_topics(auth, ids):
    """Resolve requested TeamHD IDs from its passkey-protected RSS feed."""
    base_url = value_for(TeamHD, auth, 'url')
    rss_path = value_for(TeamHD, auth, 'rss_path')
    rss_timeout = value_for(TeamHD, auth, 'rss_timeout')
    rss_url = urljoin(base_url, rss_path.format(passkey=auth.get('passkey', '')))
    return rss_parser(rss_url, ids, timeout=optional_timeout(rss_timeout))

class TeamHD(Tracker):

    default_encoding = default_encoding

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Unlike every other tracker, topic_id here is the whole RSS entry
        # (dict), so the inherited str(topic_id) would dump the entire record
        # into every log line — including the passkey inside download_url. The
        # entry's own id is the same number details/id<N> is built from, which
        # is exactly what the other trackers show.
        self.display_id = self.topic_id['topic_id']
        self.download_url = self.topic_id['download_url']
        self.fingerprint = self.topic_id['size']
        self.base_url = extract_base_url(self.download_url)
        self.topic_url = urljoin(self.base_url, self.setting('topic_path').format(topic_id=self.topic_id['topic_id']))

    def download_torrent(self) -> bytes | None:
        try:
            response = requests.get(self.download_url, timeout=network_value(self.auth, 'timeout'))
        except RequestException as exc:
            # Deliberately not logging the URL: it carries the account passkey
            # as a query param, and logs get pasted around.
            logging.error(
                f'[teamhd] topic {self.display_id}: download failed '
                f'({type(exc).__name__})'
            )
            return None
        torrent = response.content
        return torrent


TRACKER = TrackerDefinition(
    key='teamhd', section='TeamHD', adapter=TeamHD, fingerprint='total_size',
    access='public', order=30, requires_local_url=True,
    settings=('url', 'encoding', 'rss_path', 'topic_path', 'rss_timeout'), secrets=('passkey',),
    prepare_topics=prepare_topics,
)
