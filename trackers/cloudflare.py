"""Cloudflare and FlareSolverr access helpers."""

import time
import logging
from curl_cffi import requests
from curl_cffi.requests.exceptions import RequestException
from urllib.parse import urlencode
from .settings import network_value, shared_defaults

# Markers that mean "this page is still the login form / a CAPTCHA prompt",
# checked against the response FlareSolverr got back from the login POST.
# CAPTCHA wording is common to every tracker; the form-field names are not,
# and must stay per-tracker (see Tracker.login_failure_markers): Kinozal's
# own login field is literally name="username", so applying NNMClub's marker
# to it would throw away a perfectly good session cookie as a false "login
# rejected".
LOGIN_FAILURE_MARKERS = (
    'cap_sid',                    # rutracker/nnmclub CAPTCHA field
    'капч',                       # "капча"/"капчи" etc.
    'код подтверждения',          # CAPTCHA prompt wording
)

# FlareSolverr timings. maxTimeout is the solver's own budget for getting
# past the challenge: a healthy container clears one in about ten seconds,
# so a minute is already generous, and raising it only makes a hopeless
# attempt cost longer. The HTTP timeout is the loose one instead — it has to
# cover that budget plus the browser startup, and the first solve after the
# container comes up regularly needs a minute or more just to bring Chrome
# online. The retry is aimed at exactly that case: by the second attempt the
# browser is warm and the same solve typically takes seconds.
_DEFAULTS = shared_defaults()
FS_MAX_TIMEOUT = _DEFAULTS.getint('FlareSolverr', 'max_timeout')
FS_REQUEST_TIMEOUT = _DEFAULTS.getfloat('FlareSolverr', 'request_timeout')
FS_ATTEMPTS = _DEFAULTS.getint('FlareSolverr', 'attempts')
FS_RETRY_DELAY = _DEFAULTS.getfloat('FlareSolverr', 'retry_delay')


def _solver_options(auth):
    """Read validated values supplied from local [FlareSolverr] config."""
    names = {
        'solver_max_timeout': 'max_timeout',
        'solver_request_timeout': 'request_timeout',
        'solver_attempts': 'attempts',
        'solver_retry_delay': 'retry_delay',
    }
    return {key: auth[name] for name, key in names.items() if auth.get(name) not in (None, '')}


def _solver_value(options, key, default):
    if not options or key not in options:
        return default
    try:
        value = float(options[key]) if key in ('request_timeout', 'retry_delay') else int(options[key])
    except (TypeError, ValueError, OverflowError):
        return default
    if key in ('request_timeout', 'retry_delay') and not __import__('math').isfinite(value):
        return default
    if value < 0 or (key != 'retry_delay' and value == 0):
        return default
    return value

def _login_response_looks_unauthenticated(html, markers=None):
    """
    Heuristic check on the page FlareSolverr got back after submitting the
    login POST. A genuinely successful login redirects away from the login
    form; if the response still shows a CAPTCHA prompt or the login form
    itself, the credentials were not actually accepted — most likely a
    CAPTCHA requirement, which neither FlareSolverr nor any scripted client
    can satisfy — even though the HTTP request itself "succeeded" and cookies
    were set (typically just an anonymous session).
    """
    if not html:
        return False
    lowered = html.lower()
    if markers is None:
        markers = LOGIN_FAILURE_MARKERS
    return any(marker in lowered for marker in markers)

def flaresolverr_request(flaresolverr_url, payload, what, options=None):
    """
    POST to FlareSolverr and return the parsed response, or None.

    No impersonate=: this call goes to our own FlareSolverr instance, not to
    the tracker's Cloudflare-fronted domain — nothing here needs a
    browser-like TLS fingerprint. FlareSolverr's headless browser handles
    that on the request it makes on our behalf.
    """
    attempts = _solver_value(options, 'attempts', FS_ATTEMPTS)
    request_timeout = _solver_value(options, 'request_timeout', FS_REQUEST_TIMEOUT)
    retry_delay = _solver_value(options, 'retry_delay', FS_RETRY_DELAY)
    for attempt in range(attempts):
        started = time.monotonic()
        try:
            response = requests.post(flaresolverr_url, json=payload, timeout=request_timeout)
            data = response.json()
        except (RequestException, ValueError) as exc:
            logging.error(
                f'[flaresolverr] {what} request failed after {time.monotonic() - started:.0f}s '
                f'(attempt {attempt + 1}/{attempts}): {exc}'
            )
            data = None
        else:
            if data.get('status') == 'ok':
                logging.info(
                    f'[flaresolverr] {what} solved in {time.monotonic() - started:.0f}s'
                )
                return data
            # Worth retrying even though the solver answered: a cold start
            # shows up both as a dropped connection and as the solver's own
            # "Timeout after 60.0 seconds" (bringing the browser up eats the
            # maxTimeout budget). Observed in practice: attempt one times out
            # at 60s, attempt two solves the same challenge in 12s.
            logging.error(
                f'[flaresolverr] {what} failed after {time.monotonic() - started:.0f}s '
                f'(attempt {attempt + 1}/{attempts}), '
                f'status={data.get("status")}: {data.get("message")}'
            )
            data = None
        if attempt + 1 < attempts:
            time.sleep(retry_delay)
    return None

def solve_login_via_flaresolverr(flaresolverr_url, login_url, post_params, markers=None, options=None):
    """
    Perform the tracker's own login POST *through* FlareSolverr instead of a
    plain GET. This way the browser solves the Cloudflare challenge and logs
    into the tracker account in one shot, so the returned cookies contain
    both the Cloudflare clearance and the tracker's session cookie together —
    which is what's actually needed to reach pages gated behind a login
    (e.g. a torrent download link), not just to get past Cloudflare itself.

    post_params is the same dict the tracker would otherwise hand to
    requests.Session().post(login_url, data=post_params); it's serialized
    here the same way requests would (urlencode handles str/bytes values
    identically), so the credentials reach the site byte-for-byte the same.

    Returns (cookie_header_string, user_agent) or (None, None) on failure —
    including the case where FlareSolverr reports success but the resulting
    page shows the login was actually rejected (see
    _login_response_looks_unauthenticated). A cookie is only ever returned
    here if it looks like a genuine, logged-in session; the caller persists
    it to settings.conf on the strength of that, so a false "success" here
    would silently clobber a working cookie with a useless one.
    """
    body = urlencode(post_params)
    payload = {
        'cmd': 'request.post',
        'url': login_url,
        'postData': body,
        'maxTimeout': _solver_value(options, 'max_timeout', FS_MAX_TIMEOUT),
    }
    data = (
        flaresolverr_request(flaresolverr_url, payload, 'login', options)
        if options else flaresolverr_request(flaresolverr_url, payload, 'login')
    )
    if data is None:
        return None, None
    solution = data.get('solution', {})
    if _login_response_looks_unauthenticated(solution.get('response', ''), markers):
        logging.error(
            '[flaresolverr] login was not accepted — the response still shows a login '
            'form or CAPTCHA prompt (most likely the site requires solving a CAPTCHA, '
            'which cannot be automated here). Not treating this as a successful login; '
            'any existing cookie in settings.conf is left untouched.'
        )
        return None, None
    cookies = solution.get('cookies', [])
    if not cookies:
        logging.error('[flaresolverr] solver returned no cookies')
        return None, None
    cookie_header = '; '.join(f'{c["name"]}={c["value"]}' for c in cookies)
    user_agent = solution.get('userAgent', '')
    return cookie_header, user_agent

def _merge_cookie_strings(old_cookie_str, new_cookie_str):
    """
    Merge two 'name=value; name2=value2' cookie header strings. Values from
    new_cookie_str win for any name it defines; everything else from
    old_cookie_str is preserved untouched. This matters specifically because
    a fresh anonymous FlareSolverr solve only ever returns Cloudflare's own
    cookies (e.g. cf_clearance) — never a real login session cookie like
    RuTracker's bb_session — so blindly replacing the whole cookie string
    with the new one would silently drop an existing login.
    """
    def parse(cookie_str):
        pairs = {}
        for part in (cookie_str or '').split(';'):
            part = part.strip()
            if not part or '=' not in part:
                continue
            name, _, value = part.partition('=')
            pairs[name.strip()] = value.strip()
        return pairs

    merged = parse(old_cookie_str)
    merged.update(parse(new_cookie_str))
    return '; '.join(f'{name}={value}' for name, value in merged.items())

def solve_challenge_via_flaresolverr(flaresolverr_url, target_url, options=None):
    """
    Ask FlareSolverr to pass a Cloudflare challenge for target_url via a
    plain GET — no login involved. Used to recover mid-run when Cloudflare
    re-challenges a request that was working moments ago (observed in
    practice: a bulk run hitting many different topic pages in quick
    succession can trigger this even though the initial reachability ping
    passed fine). A plain GET only yields Cloudflare's own cookies — the
    caller must merge them into any existing, already-authenticated cookie
    rather than replacing it outright (see _merge_cookie_strings); this
    function is not a substitute for solve_login_via_flaresolverr where a
    genuinely authenticated cookie is needed from scratch.

    Returns (cookie_header_string, user_agent) or (None, None) on failure.
    """
    payload = {
        'cmd': 'request.get', 'url': target_url,
        'maxTimeout': _solver_value(options, 'max_timeout', FS_MAX_TIMEOUT),
    }
    data = (
        flaresolverr_request(flaresolverr_url, payload, 'challenge-solve', options)
        if options else flaresolverr_request(flaresolverr_url, payload, 'challenge-solve')
    )
    if data is None:
        return None, None
    solution = data.get('solution', {})
    cookies = solution.get('cookies', [])
    if not cookies:
        logging.error('[flaresolverr] solver returned no cookies')
        return None, None
    cookie_header = '; '.join(f'{c["name"]}={c["value"]}' for c in cookies)
    user_agent = solution.get('userAgent', '')
    return cookie_header, user_agent

def _looks_like_cf_challenge(response):
    """
    Detects a live Cloudflare JS-challenge response (the "Just a moment..."
    interstitial), as opposed to a tracker-level "you're not logged in"
    response (e.g. RuTracker's 302-to-login.php) — only the former can be
    recovered from by re-solving via FlareSolverr; the latter needs a real
    login instead, which this deliberately does not attempt.
    """
    if response.status_code not in (403, 503):
        return False
    if 'html' not in response.headers.get('Content-Type', '').lower():
        return False
    return 'Just a moment' in response.text[:2000]

def resolve_tracker_access(tracker_name, auth, tracker_class, attempts=None):
    """
    Decide, once per run, whether a tracker needs Cloudflare bypassing —
    and if so, establish it — before any topic is processed.

    Model: ping the tracker's plain URL with whatever cookie is already in
    `auth` (loaded from settings.conf — either left there manually, or
    written back by a previous run's successful FlareSolverr login; see
    Conf.persist_cookie). If that gets a normal 200, we're done — the
    tracker's usual username/password session login is used downstream
    exactly as before, no cookie involved at all. If it comes back 403,
    treat that as Cloudflare and, if a FlareSolverr instance is configured,
    log in *through* it — a single request that yields a cookie good for
    both reading topic pages and downloading torrents.

    Without a cookie, a 200 on the root alone is not trusted, though: some
    mirrors serve an anonymous root without any challenge while still
    challenging every other page — seen on kinozal.me, whose root answers
    200 while details.php and takelogin.php answer 403 "Just a moment...".
    The plain session login then fails silently against Cloudflare, and
    session mode has no challenge recovery of its own. So in that case the
    login page is probed as well, and a Cloudflare block there is treated
    like a 403 on the root. Only a block counts: any other answer from the
    login page (or a failed request to it) leaves the root's verdict as is.

    With a cookie this extra probe is deliberately skipped: cookie mode
    already recovers from a challenge mid-run (authenticated_get) by merging
    fresh clearance into the existing cookie, keeping the login session. A
    full FlareSolverr login here instead would replace a working session
    and, on trackers with a CAPTCHA on the login form, fail outright and
    skip the whole tracker for the run.

    Mutates `auth` in place (sets/overwrites 'cookie' and 'useragent') only
    when a *new* cookie is obtained via FlareSolverr this call.

    Returns (reachable, refreshed):
      reachable — True if the tracker can be reached one way or another.
      refreshed — True if a new cookie was just solved and needs to be
                  persisted to settings.conf by the caller.
    """
    if attempts is None:
        attempts = network_value(auth, 'attempts')
    timeout = network_value(auth, 'timeout')
    solver_options = _solver_options(auth)
    headers = {}
    if auth.get('cookie'):
        headers['Cookie'] = auth['cookie']
    if auth.get('useragent'):
        headers['User-Agent'] = auth['useragent']

    def is_cf_block(response):
        return response.status_code == 403 or _looks_like_cf_challenge(response)

    blocked_at = None
    for attempt in range(attempts):
        try:
            response = requests.get(auth['url'], headers=headers, impersonate='chrome', timeout=timeout)
        except RequestException as exc:
            logging.error(f'[{tracker_name}] reachability check failed (attempt {attempt + 1}/{attempts}): {exc}')
            continue
        if response.status_code == 403:
            blocked_at = 'site root'
            break  # retrying against a live Cloudflare challenge won't help
        if response.status_code == 200:
            if auth.get('cookie'):
                return True, False
            login_url, _ = tracker_class.login_url_and_params(auth)
            try:
                login_response = requests.get(
                    login_url, headers=headers, impersonate='chrome', timeout=timeout
                )
            except RequestException as exc:
                logging.warning(f'[{tracker_name}] login page check failed, relying on the root: {exc}')
                return True, False
            if not is_cf_block(login_response):
                return True, False
            response = login_response
            blocked_at = 'login page (site root is open)'
            break
        logging.warning(
            f'[{tracker_name}] HTTP {response.status_code} on reachability check '
            f'(attempt {attempt + 1}/{attempts})'
        )

    if not blocked_at:
        return False, False

    logging.info(
        f'[{tracker_name}] HTTP {response.status_code} on the {blocked_at} — looks Cloudflare-blocked'
    )
    fs_url = auth.get('flaresolverr')
    if not fs_url:
        logging.error(f'[{tracker_name}] blocked by Cloudflare and no flaresolverr configured, skipping')
        return False, False

    login_url, post_params = tracker_class.login_url_and_params(auth)
    logging.info(f'[{tracker_name}] logging in via FlareSolverr to obtain a Cloudflare + session cookie')
    login_args = (
        fs_url, login_url, post_params,
        getattr(tracker_class, 'login_failure_markers', None),
    )
    cookie, useragent = (
        solve_login_via_flaresolverr(*login_args, options=solver_options)
        if solver_options else solve_login_via_flaresolverr(*login_args)
    )
    if not cookie:
        logging.error(f'[{tracker_name}] FlareSolverr login failed, skipping this run')
        return False, False
    auth['cookie'] = cookie
    auth['useragent'] = useragent
    logging.info(f'[{tracker_name}] Cloudflare bypass established via FlareSolverr')
    return True, True
