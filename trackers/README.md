# Adding a tracker to TorrUpd

Each adapter lives in its own module under `trackers/adapters/`. TorrUpd discovers its `TRACKER` definition at startup. The existing modules provide examples for [topic infohash](adapters/rutracker.py), [size from a topic](adapters/kinozal.py), [RSS](adapters/teamhd.py), and [topics with multiple attachments](adapters/booktracker.py).

## Inspect a real release

Use a release you can access and a matching metainfo file already added to a test torrent client.

| Data | Where to find it | What to verify |
| --- | --- | --- |
| Topic ID | The client's torrent comment and the release URL | Determine which number identifies the release. Some sites use a post ID in comments and a separate attachment ID for downloads. |
| Current fingerprint | The release page or its RSS entry | For hash-based updates, inspect the release's own magnet link and extract `xt=urn:btih:…`. For size-based updates, find the unrounded size in bytes. |
| Download request | The release page or RSS and the browser's Network panel | Identify the link for this release. Check whether it returns a bencoded `.torrent`, redirects to login, or returns an error page. |
| Access requirements | A signed-out request and the tracker's normal sign-in flow | Check whether public access works. For authenticated sites, identify the login fields, response encoding, and signs of expired authentication. |

Compare the site fingerprint with the value the client actually reports. For v1 metainfo, the infohash is the SHA-1 of the original bencoded `info` dictionary. A page can also show magnets for related releases, so scope selection to the current release. Check where the same topic ID appears in the replacement file's comment. Use synthetic or sanitized copies of any responses added to tests. Keep account credentials, cookies, and passkeys in the installation's configuration.

## Implement the adapter

Subclass [`Tracker`](base.py) in a new file such as `trackers/adapters/example.py`.

- Implement `__init__(self, auth, topic_id, session=None)` and call `super().__init__(auth, topic_id, session)`. Set `self.fingerprint` to a string containing the current hash or byte count. Use an empty string if the current version cannot be determined. The updater skips that topic.
- Implement `download_torrent()` to return metainfo bytes. Verify the HTTP result and metainfo. If a hash identified the update, also compare the downloaded infohash with that fingerprint. Return `None` when no usable metainfo is available. The updater also accepts `b''` as a failure result for existing adapters. Both use the configured retry budget.
- Keep `display_id` suitable for logs. The base implementation uses the topic ID. Override it when the input contains extra metadata, as TeamHD does for RSS entries. An authenticated adapter can reuse the optional `session` between topics.

The following scaffold expects a public page with one 40-character hex v1 magnet in `#download` and a download URL constructed from its topic ID. Replace the selector and configured paths with values verified on the actual site.

```python
import re
from urllib.parse import parse_qs, urljoin, urlsplit

from bencoder import BTFailure, bdecode, bencode
from bs4 import BeautifulSoup
from curl_cffi import requests
from curl_cffi.requests.exceptions import RequestException

from client import torrent_infohash
from trackers.base import Tracker
from trackers.registry import TrackerDefinition


class Example(Tracker):
    def __init__(self, auth, topic_id, session=None):
        super().__init__(auth, topic_id, session)
        self.timeout = float(auth['timeout'])
        self.fingerprint = ''
        self.topic_url = urljoin(auth['url'], auth['topic_path'].format(id=topic_id))
        self.download_url = urljoin(auth['url'], auth['download_path'].format(id=topic_id))
        page = self.get_public(self.topic_url)
        if page is None:
            return

        links = BeautifulSoup(page.text, 'html.parser').select('#download a[href^="magnet:"]')
        if len(links) == 1:
            values = parse_qs(urlsplit(links[0]['href']).query).get('xt', [])
            if len(values) == 1:
                match = re.fullmatch(r'urn:btih:([0-9a-fA-F]{40})', values[0])
                if match:
                    self.fingerprint = match[1].lower()

    def get_public(self, url):
        try:
            response = requests.get(url, timeout=self.timeout, allow_redirects=False)
        except RequestException:
            return None
        return response if response.status_code == 200 else None

    def download_torrent(self):
        response = self.get_public(self.download_url)
        if response is None:
            return None

        payload = response.content
        try:
            data = bdecode(payload)
            name = data[b'info'][b'name'].decode('utf-8')
            if name and bencode(data) == payload and torrent_infohash(payload) == self.fingerprint:
                return payload
        except (BTFailure, KeyError, TypeError, AttributeError, UnicodeDecodeError):
            pass
        return None


TRACKER = TrackerDefinition(
    key='example',
    section='Example',
    adapter=Example,
    fingerprint='hash',
    access='public',
    settings=('url', 'topic_path', 'download_path'),
)
```

The authenticated path uses `Tracker.authenticated_get()`. Set `access='login'` and implement `login_url_and_params(auth)` for the existing login flow. See [RuTracker](adapters/rutracker.py) for the session and cookie pattern. Declare the credential fields the adapter uses in `secrets`. For an RSS adapter, provide a `prepare_topics(auth, ids)` callback. See [TeamHD](adapters/teamhd.py) for preparation and its feed-specific parser.

## Provide defaults and test topic discovery

1. Export one `TRACKER` definition with a unique lowercase key and a unique configuration section. Set `fingerprint='hash'` for infohash or `fingerprint='total_size'` for the size in bytes.
2. Put public defaults in `example.conf` beside `example.py`. Use the declared section name. Existing installations can override those values in the local `[Example]` section of `settings.conf`. Put any credentials in the local `secrets.conf`. The migrated built-in adapters still require a local URL in existing configurations. A generated settings file includes their shipped URLs.
3. Test the torrent comment through [`parse_topic()`](../torrent_clients/base.py). The legacy pattern recognizes tracker names followed by a numeric ID at the end of the URL. For a different URL format, set `topic_parser` to a function that checks the exact host and path and returns the topic ID or `None`. In `source = file`, add that ID under `[Example]` in `update.list`. The updater still needs the corresponding torrent in the client.

The scaffold's `example.conf` contains the following public settings.

```ini
[Example]
url = https://example.invalid/
topic_path = /viewtopic.php?t={id}
download_path = /download.php?id={id}
timeout = 30
```

## Verify the integration

Add offline tests for topic discovery, an unchanged fingerprint, a changed fingerprint with a valid download, and missing or invalid data. Include a wrong topic ID and a timeout or login page where applicable. Run the suite with Python 3.10 and the project's dependencies.

```shell
python -m unittest discover -s tests -v
```

Build the Docker image and verify the new adapter imports from the image. Then use a test client with `dry_run = true` and one known topic in `update.list`. Confirm the expected topic, comparison result and target path in the log. Repeat with `source = client` to verify discovery from the torrent comment.
