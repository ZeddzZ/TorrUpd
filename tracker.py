#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import re
import time
import logging
from bs4 import BeautifulSoup
from curl_cffi import requests
from feedparser import parse as feed_parse
from bencoder import bencode, bdecode, BTFailure
from curl_cffi.requests.exceptions import RequestException
from urllib.parse import urljoin, urlsplit, urlunsplit, urlparse, urlencode

# Compatibility facade: keep the legacy tracker module import surface.
from trackers.feed import rss_parser
from trackers.cloudflare import (
    LOGIN_FAILURE_MARKERS, FS_MAX_TIMEOUT, FS_REQUEST_TIMEOUT, FS_ATTEMPTS, FS_RETRY_DELAY,
    _login_response_looks_unauthenticated, flaresolverr_request, solve_login_via_flaresolverr,
    _merge_cookie_strings, solve_challenge_via_flaresolverr, _looks_like_cf_challenge,
    resolve_tracker_access,
)
from trackers.base import extract_base_url, add_subdomain, Tracker
from trackers.adapters.rutracker import RuTracker
from trackers.adapters.nnmclub import NNMClub
from trackers.adapters.teamhd import TeamHD
from trackers.adapters.kinozal import Kinozal
from trackers.adapters.booktracker import BookTracker
