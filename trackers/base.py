"""Common tracker behavior and URL helpers."""

import re
import time
import logging
from typing import Any
from bs4 import BeautifulSoup
from curl_cffi import requests
from curl_cffi.requests.exceptions import RequestException
from urllib.parse import urlsplit, urlunsplit, urlparse
from .cloudflare import (
    LOGIN_FAILURE_MARKERS,
    _looks_like_cf_challenge,
    _merge_cookie_strings,
    solve_challenge_via_flaresolverr,
)
from .settings import module_defaults, network_value

def extract_base_url(url: str) -> str:
    split_url = urlsplit(url)
    base_url = urlunsplit((split_url.scheme, split_url.netloc, '', '', ''))
    return str(base_url)

def add_subdomain(url: str, subdomain: str) -> str:
    scheme = urlparse(url).scheme
    netloc = urlparse(url).netloc
    url_sub = urlunsplit((scheme, f'{subdomain}.{netloc}', '', '', ''))
    return url_sub

class Tracker:
    """Base adapter for one tracker topic or prepared feed entry.

    Concrete adapters set ``fingerprint`` to the current hash or size as a
    string, using an empty string when comparison is unavailable. They implement
    ``download_torrent`` to supply metainfo to the updater. The ``auth``
    dictionary is shared across topics and may receive refreshed credentials.
    """

    # Fallback used to decode page text when the server does not declare a
    # charset in its Content-Type header. A declared charset always wins, so
    # this only matters for trackers/mirrors that omit it — with curl_cffi
    # the built-in default is utf-8, which mangles cp1251 pages into U+FFFD
    # and breaks parsing (e.g. Kinozal's size field).
    default_encoding = 'utf-8'

    # Extended per tracker with that tracker's own login-form field names.
    login_failure_markers = LOGIN_FAILURE_MARKERS

    def __init__(
        self, auth: dict[str, Any], topic_id: str | int | dict[str, str],
        session: requests.Session | None = None,
    ) -> None:
        self.auth = auth
        self.settings = module_defaults(self.__class__, self.__class__.__name__)
        self.default_encoding = self.setting('encoding', self.default_encoding)
        self.topic_id = topic_id
        self.display_id = str(topic_id)
        self.login_url = ''
        self.topic_url = ''
        self.magnet_find = ''
        self.post_params = {
            'login': 'Вход',
        }
        self.session = session
        self.hash_pattern = r'urn:btih:([A-z0-9]*)'
        self.last_topic_response = None
        # Set when a page came back as a live Cloudflare challenge that could
        # not be recovered from, so the caller can say why the topic was
        # skipped instead of blaming the topic itself.
        self.cf_blocked = False
        self.request_headers = {}
        if self.auth.get('cookie'):
            self.request_headers['Cookie'] = self.auth['cookie']
        if self.auth.get('useragent'):
            self.request_headers['User-Agent'] = self.auth['useragent']

    def setting(self, name: str, fallback: str = '') -> Any:
        """Resolve caller/legacy values before the adapter's public defaults."""
        if name == 'url' and name in self.auth:
            return self.auth[name]
        value = self.auth.get(name)
        if value not in (None, ''):
            return value
        return self.settings.get(name, fallback)

    def get_actual_hash(self) -> str:
        """Fetch the topic and return its magnet hash, or an empty string."""
        response = self.authenticated_get(self.topic_url)
        self.last_topic_response = response
        if response is None:
            return ''
        topic = BeautifulSoup(response.text, features='html.parser')
        try:
            magnet = topic.find('a', self.magnet_find).get('href')
            torrent_hash = re.search(self.hash_pattern, magnet).group(1)
        except AttributeError:
            logging.debug(f'magnet link / hash not found on {self.topic_url}')
            torrent_hash = ''
        return torrent_hash

    def _build_display_id(self) -> str:
        """
        For trackers addressed by post id (the `p=` query param — nnmclub,
        booktracker), self.topic_id is that post id: it's what actually came
        from the torrent's comment field in the client, and what topic_url
        and the hash check are built from, so it stays the primary,
        first-shown number here regardless of anything else. The
        human-recognizable topic number (`t=`) isn't something we request
        directly, but it's normally present somewhere in the topic page's
        own links (breadcrumbs, pagination, "reply" button, etc.) even
        though we reached the page via `p=` — so pull it from the page we
        already fetched, purely as auxiliary info in parentheses, without
        requesting anything extra. Falls back to just the post id if no such
        link is found.
        """
        html = getattr(self.last_topic_response, 'text', '') if self.last_topic_response else ''
        match = re.search(r'viewtopic\.php\?t=(\d+)', html)
        if match and match.group(1) != str(self.topic_id):
            return f'{self.topic_id} ({match.group(1)})'
        return str(self.topic_id)

    def create_session(self) -> None:
        """Create the HTTP session and attempt login with the adapter's form."""
        self.session = requests.Session(
            impersonate='chrome', default_encoding=self.default_encoding
        )
        try:
            self.session.post(
                self.login_url, data=self.post_params,
                timeout=network_value(self.auth, 'timeout'),
            )
        except RequestException as exc:
            logging.error(f'login request to {self.login_url} failed: {exc}')

    def authenticated_get(self, url: str, attempts: int | None = None) -> requests.Response | None:
        """
        Return the response, or None if request attempts are exhausted.

        Fetch `url` the way this run resolved for the tracker: if a cookie is
        present (manual override, or one obtained via FlareSolverr for a
        Cloudflare-blocked tracker), use it directly — no login step needed,
        the cookie already carries a logged-in session. Otherwise fall back
        to the original username/password requests.Session login.

        Both paths impersonate a real browser's TLS fingerprint (via
        curl_cffi) rather than using a plain HTTP client — Cloudflare's bot
        management can tell them apart even with an otherwise valid cookie
        and User-Agent, and does so for these trackers in practice.

        A couple of retries guard against occasional transient connection
        errors (observed in practice as a one-off curl_cffi/OpenSSL hiccup
        that clears up on the very next call) without masking a genuine,
        persistent failure — the URL is simply skipped once attempts run out.

        Separately, if a request in cookie mode comes back as a live
        Cloudflare challenge (not an app-level "not logged in" response, but
        an active "Just a moment..." interstitial — observed in practice
        mid-run, on a request that was working moments earlier, likely
        triggered by hitting many different topic pages back to back), one
        recovery attempt is made: solve the challenge via FlareSolverr (a
        plain GET, no login) and merge the resulting Cloudflare cookies into
        the existing cookie string, preserving whatever login session cookie
        (e.g. bb_session) was already there rather than replacing it.
        """
        if attempts is None:
            attempts = network_value(self.auth, 'authenticated_attempts')
        timeout = network_value(self.auth, 'timeout')
        retry_delay = network_value(self.auth, 'retry_delay')
        use_cookie = bool(self.request_headers.get('Cookie'))
        if not use_cookie and not self.session:
            self.create_session()

        def fetch() -> requests.Response:
            if use_cookie:
                return requests.get(
                    url, headers=self.request_headers, impersonate='chrome',
                    default_encoding=self.default_encoding, timeout=timeout,
                )
            return self.session.get(url, timeout=timeout)

        cf_retried = False
        for attempt in range(attempts):
            try:
                response = fetch()
            except RequestException as exc:
                logging.warning(f'request to {url} failed (attempt {attempt + 1}/{attempts}): {exc}')
                if attempt + 1 < attempts:
                    time.sleep(retry_delay)
                continue
            if use_cookie and not cf_retried and _looks_like_cf_challenge(response):
                cf_retried = True
                logging.warning(
                    f'Cloudflare re-challenged mid-run on {url}, attempting a one-off '
                    f'cookie refresh via FlareSolverr'
                )
                if self._refresh_cf_cookie_merged(url):
                    continue
                logging.error(f'could not refresh Cloudflare cookie for {url}')
            if use_cookie and _looks_like_cf_challenge(response):
                self.cf_blocked = True
            return response
        logging.error(f'request to {url} failed after {attempts} attempts')
        return None

    def _refresh_cf_cookie_merged(self, target_url: str | None = None) -> bool:
        fs_url = self.auth.get('flaresolverr')
        if not fs_url:
            return False
        # Once the solver has failed to get past Cloudflare, it will keep
        # failing for the rest of the run: the block is on Cloudflare's side,
        # not something a fresh attempt changes. Asking again for every
        # remaining topic would add a full solver timeout each — minutes of
        # waiting per topic — so the flag is kept on the shared auth dict and
        # every later topic is skipped immediately instead. Topics that are
        # not challenged still go through normally.
        if self.auth.get('cf_solve_failed'):
            return False
        # Solve for the exact URL being fetched, not the site root: Cloudflare
        # can apply different rules per path on these trackers, and clearance
        # obtained on the root does not necessarily cover /forum/ pages.
        solver_options = {
            name: self.auth[key]
            for key, name in (
                ('solver_max_timeout', 'max_timeout'),
                ('solver_request_timeout', 'request_timeout'),
                ('solver_attempts', 'attempts'),
                ('solver_retry_delay', 'retry_delay'),
            )
            if self.auth.get(key) not in (None, '')
        }
        if solver_options:
            new_cookie, useragent = solve_challenge_via_flaresolverr(
                fs_url, target_url or self.auth['url'], solver_options
            )
        else:
            new_cookie, useragent = solve_challenge_via_flaresolverr(
                fs_url, target_url or self.auth['url']
            )
        if not new_cookie:
            self.auth['cf_solve_failed'] = True
            logging.error(
                'FlareSolverr could not get past Cloudflare — not asking it again this '
                'run, any further challenged topic is skipped straight away'
            )
            return False
        # Merge, don't replace — a plain-GET solve only ever yields
        # Cloudflare's own cookies, never a real login session cookie, so
        # replacing outright would silently log the tracker back out.
        # Mutates the shared auth dict too, so any other topic processed
        # later in this same run also benefits immediately. Deliberately not
        # persisted to settings.conf from here — the next run's own
        # reachability ping will re-solve and persist normally if needed.
        merged_cookie = _merge_cookie_strings(self.auth.get('cookie', ''), new_cookie)
        self.auth['cookie'] = merged_cookie
        self.request_headers['Cookie'] = merged_cookie
        if useragent:
            self.auth['useragent'] = useragent
            self.request_headers['User-Agent'] = useragent
        logging.info(
            'Cloudflare cookie refreshed mid-run via FlareSolverr — merged into the '
            'existing cookie, any login session (e.g. bb_session) preserved as-is'
        )
        return True

    def download_torrent(self) -> bytes | None:
        """Return metainfo bytes, or None if unavailable. Empty bytes also signal failure."""
        pass
