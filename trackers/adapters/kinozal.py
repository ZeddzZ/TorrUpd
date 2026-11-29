"""Kinozal tracker adapter."""

import logging
import re
from bs4 import BeautifulSoup
from urllib.parse import urljoin
from trackers.base import Tracker, add_subdomain
from trackers.settings import module_defaults, value_for
from trackers.registry import TrackerDefinition

default_encoding = module_defaults(__import__(__name__, fromlist=['']), 'Kinozal').get('encoding', 'utf-8')

class Kinozal(Tracker):

    default_encoding = default_encoding
    # Deliberately just the base markers: Kinozal's own login field is
    # name="username", so NNMClub's marker would flag every successful login
    # here as rejected.

    @staticmethod
    def login_url_and_params(auth):
        """
        Presence of this method is what torrent_updater.main() checks with
        hasattr() to route a tracker through the Cloudflare-aware path
        (resolve_tracker_access). Without it Kinozal fell through to the
        fallback branch — a plain requests.get with no impersonation, no
        cookie and no FlareSolverr — which against Cloudflare can only ever
        produce five 403s and "unreachable, skipped".

        Kinozal's form posts straight to takelogin.php and has no submit
        field, hence no 'login' key here.
        """
        login_url = urljoin(value_for(Kinozal, auth, 'url'), value_for(Kinozal, auth, 'login_path'))
        post_params = {
            'username': auth['username'].encode('Windows-1251'),
            'password': auth.get('password', ''),
        }
        return login_url, post_params

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.base_url = self.setting('url')
        self.login_url, login_params = self.login_url_and_params(self.auth)
        self.post_params.pop('login', None)
        self.post_params.update(login_params)
        self.topic_url = urljoin(self.base_url, self.setting('topic_path').format(topic_id=self.topic_id))
        self.download_url = urljoin(
            add_subdomain(self.base_url, self.setting('download_host_prefix')),
            self.setting('download_path').format(topic_id=self.topic_id),
        )
        self.fingerprint = self.get_actual_weight()

    def download_torrent(self):
        # Was self.session.get(), bypassing the cookie entirely: in cookie
        # mode the session is empty, so create_session() would POST to
        # takelogin.php on the main domain — the one behind Cloudflare — and
        # the client would receive an HTML page instead of a torrent. The
        # cf_clearance is issued for the whole registrable domain, so it
        # covers the dl.* subdomain as well; dl.* itself is not challenged
        # (it answers anonymous requests with a 302 to login.php), so the
        # session cookie is what actually matters there.
        response = self.authenticated_get(self.download_url)
        return response.content if response is not None else None

    def get_actual_weight(self):
        weight = ''
        try:
            attempts = int(self.setting('size_attempts'))
        except (TypeError, ValueError):
            raise ValueError('invalid Kinozal size_attempts setting') from None
        if attempts < 1:
            raise ValueError('Kinozal size_attempts must be positive')
        for attempt in range(attempts):
            # Must be authenticated: the tracker redirects anonymous requests
            # for topic pages to login.php, so a plain GET never sees the size.
            response = self.authenticated_get(self.topic_url)
            if self.cf_blocked:
                return ''
            if response is None:
                logging.error(
                    f'[kinozal] failed to fetch {self.topic_url} '
                    f'(attempt {attempt + 1}/{attempts})'
                )
                continue
            # An expired or missing session lands here as the login page
            # rather than an error, which would otherwise be reported as a
            # layout change and send you looking in the wrong place.
            if 'login.php' in str(getattr(response, 'url', '')):
                logging.warning(
                    f'[kinozal] redirected to the login page from {self.topic_url} '
                    f'(attempt {attempt + 1}/{attempts}, session cookie missing or expired)'
                )
                continue
            topic = BeautifulSoup(response.text, features='html.parser')
            try:
                weight_field = topic.find('span', {'class': 'floatright green n'}).get_text()
            except AttributeError:
                logging.warning(
                    f'[kinozal] size field not found on {self.topic_url} '
                    f'(attempt {attempt + 1}/{attempts}, not logged in or layout changed?)'
                )
            else:
                pattern = r'^[\s\./d\w]*\(([\d\,]*)\)$'
                match = re.match(pattern, weight_field)
                if match:
                    weight = match.group(1).replace(',', '')
                else:
                    logging.warning(
                        f'[kinozal] could not parse size from {weight_field!r} on '
                        f'{self.topic_url} (attempt {attempt + 1}/{attempts}, unexpected format '
                        f'or wrong page encoding?)'
                    )
            if weight:
                break
        if not weight:
            logging.error(f'[kinozal] could not read size from {self.topic_url} after {attempts} attempts')
        return weight


TRACKER = TrackerDefinition(
    key='kinozal', section='Kinozal', adapter=Kinozal, fingerprint='total_size',
    access='login', order=40, requires_local_url=True,
    settings=('url', 'encoding', 'login_path', 'topic_path', 'download_path', 'download_host_prefix', 'size_attempts'),
    secrets=('username', 'password', 'cookie', 'useragent'),
)
