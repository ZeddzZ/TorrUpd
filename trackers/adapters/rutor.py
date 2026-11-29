"""Rutor's public topic pages and v1 torrent downloads."""

import base64
from hashlib import sha1
import logging
import re
from urllib.parse import parse_qs, urljoin, urlsplit

from bencoder import BTFailure, bdecode, bencode
from bs4 import BeautifulSoup
from curl_cffi import requests
from curl_cffi.requests.exceptions import RequestException

from trackers.base import Tracker
from trackers.registry import TrackerDefinition
from trackers.settings import module_defaults, network_value


_DEFAULTS = module_defaults(__name__, 'Rutor')
_TOPIC_HOSTS = frozenset(_DEFAULTS['topic_hosts'].split())
_DOWNLOAD_HOSTS = _TOPIC_HOSTS | frozenset(_DEFAULTS['download_hosts'].split())
_TOPIC_PATH = re.compile(r'/torrent/([0-9]+)(?:/.*)?')
_BTIH = re.compile(r'urn:btih:([0-9a-f]{40}|[a-z2-7]{32})', re.IGNORECASE | re.ASCII)


def _allowed_url(url, hosts):
    try:
        parsed = urlsplit(url)
        if (parsed.scheme in ('http', 'https') and parsed.hostname in hosts
                and parsed.username is None and parsed.password is None
                and parsed.port in (None, 80, 443)):
            return parsed
    except (TypeError, ValueError):
        pass
    return None


def parse_topic_id(comment):
    url = _allowed_url(comment, _TOPIC_HOSTS)
    if url is not None:
        match = _TOPIC_PATH.fullmatch(url.path)
        if match:
            return match[1]
    return None


def _magnet_hash(magnet):
    matches = [match[1] for value in parse_qs(urlsplit(magnet).query).get('xt', [])
               if (match := _BTIH.fullmatch(value))]
    if len(matches) != 1:
        return ''
    token = matches[0]
    return token.lower() if len(token) == 40 else base64.b32decode(token.upper()).hex()


def _safe_component(value):
    return (isinstance(value, bytes) and value and value not in (b'.', b'..')
            and not any(separator in value for separator in (b'/', b'\\', b'\0')))


def _content_length(info):
    if b'length' in info:
        length = info[b'length']
        if b'files' not in info and isinstance(length, int) and length >= 0:
            return length
    else:
        files = info.get(b'files')
        if isinstance(files, list) and files:
            length = 0
            for entry in files:
                size = entry.get(b'length')
                path = entry.get(b'path')
                if (not isinstance(size, int) or size < 0 or not isinstance(path, list)
                        or not path or not all(_safe_component(part) for part in path)):
                    break
                length += size
            else:
                return length
    raise ValueError('invalid file list or length')


def _verified_infohash(payload):
    metainfo = bdecode(payload)
    info = metainfo[b'info']
    if not isinstance(info, dict) or bencode(metainfo) != payload:
        raise ValueError('invalid or non-canonical metainfo')
    name, piece_length, pieces = (info.get(field) for field in (b'name', b'piece length', b'pieces'))
    if not _safe_component(name) or not isinstance(piece_length, int) or piece_length <= 0:
        raise ValueError('invalid torrent name or piece length')
    name.decode('utf-8')
    total = _content_length(info)
    expected_bytes = ((total + piece_length - 1) // piece_length) * 20
    if not isinstance(pieces, bytes) or len(pieces) != expected_bytes:
        raise ValueError('invalid piece hashes')
    return sha1(bencode(info)).hexdigest()


class Rutor(Tracker):
    def __init__(self, auth, topic_id, session=None):
        super().__init__(auth, topic_id, session)
        self.fingerprint = ''
        self.download_url = ''
        base_url = self.setting('url')
        if not re.fullmatch(r'[0-9]+', self.display_id) or _allowed_url(base_url, _TOPIC_HOSTS) is None:
            logging.warning('[rutor] invalid topic ID or configured URL, skipped')
            return

        self.topic_url = urljoin(base_url, f'/torrent/{self.display_id}')
        self.timeout = network_value(auth, 'timeout')
        self.session = session if session is not None else requests.Session(
            impersonate='chrome', default_encoding=self.default_encoding,
        )
        response = self._get(self.topic_url, 'topic')
        if response is None:
            return

        try:
            blocks = BeautifulSoup(response.text, 'html.parser').find_all(id='download')
            if len(blocks) != 1:
                raise ValueError('missing or ambiguous #download block')
            links = [link['href'] for link in blocks[0].find_all('a', href=True)]
            magnets = [href for href in links if href.lower().startswith('magnet:')]
            downloads = []
            for href in links:
                url = urljoin(self.topic_url, href)
                parsed = _allowed_url(url, _DOWNLOAD_HOSTS)
                if parsed is not None and parsed.path == f'/download/{self.display_id}':
                    downloads.append(url)
            if len(magnets) != 1 or len(downloads) != 1:
                raise ValueError('missing or ambiguous magnet/download link')
            fingerprint = _magnet_hash(magnets[0])
            if not fingerprint:
                raise ValueError('magnet has no unambiguous v1 infohash')
            self.fingerprint, self.download_url = fingerprint, downloads[0]
        except (TypeError, ValueError) as exc:
            logging.warning(f'[rutor] topic {self.display_id}: {exc}')

    def _get(self, url, resource):
        try:
            response = self.session.get(url, timeout=self.timeout, allow_redirects=False)
            if response is not None and response.status_code == 200:
                return response
            status = response.status_code if response is not None else 'no response'
            logging.warning(f'[rutor] topic {self.display_id}: {resource} returned {status}')
        except RequestException as exc:
            logging.warning(f'[rutor] topic {self.display_id}: {resource} request failed ({type(exc).__name__})')
        return None

    def download_torrent(self) -> bytes:
        if not self.download_url:
            return b''
        response = self._get(self.download_url, 'download')
        if response is None:
            return b''

        try:
            if _verified_infohash(response.content) != self.fingerprint:
                raise ValueError('downloaded infohash differs from the topic magnet')
        except (AttributeError, BTFailure, KeyError, RecursionError, TypeError, ValueError) as exc:
            logging.warning(f'[rutor] topic {self.display_id}: invalid torrent ({exc})')
            return b''
        return response.content


TRACKER = TrackerDefinition(
    key='rutor', section='Rutor', adapter=Rutor, topic_parser=parse_topic_id,
)
