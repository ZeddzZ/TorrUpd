# Adding a tracker to TorrUpd

Each adapter lives in its own module under `trackers/adapters/`. The current version also registers adapters in the updater and configuration. The existing modules provide examples for [topic infohash](adapters/rutracker.py), [size from a topic](adapters/kinozal.py), [RSS](adapters/teamhd.py), and [topics with multiple attachments](adapters/booktracker.py).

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
- Implement `download_torrent()` to return metainfo bytes. Verify the HTTP result and metainfo. If a hash identified the update, also compare the downloaded infohash with that fingerprint. In the current updater, return `b''` on download failure so it follows the existing invalid-download retry path.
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
            return b''

        payload = response.content
        try:
            data = bdecode(payload)
            name = data[b'info'][b'name'].decode('utf-8')
            if name and bencode(data) == payload and torrent_infohash(payload) == self.fingerprint:
                return payload
        except (BTFailure, KeyError, TypeError, AttributeError, UnicodeDecodeError):
            pass
        return b''
```

The authenticated path uses `Tracker.authenticated_get()`. Set the login URL and form parameters and implement `login_url_and_params(auth)` when using the existing Cloudflare preflight and login flow. See [RuTracker](adapters/rutracker.py) for the session and cookie pattern. Use the tracker's declared encoding or set `default_encoding` for pages that omit it. A public adapter can make anonymous requests and leave the login hook absent. For a tracker with an RSS feed, check the current [TeamHD parser](feed.py) before reusing it. Its field layout and passkey URL handling are specific to that feed.

## Register and configure it

1. Import the class in [`torrent_updater.py`](../torrent_updater.py) and add an entry to `trackers` inside `main()`. For the scaffold, the key is `example` and the entry is `{'incarnation': Example, 'fingerprint': 'hash', 'dl_from': 'topic'}`. Size-based trackers use `total_size` as the client field. Add a re-export in [`tracker.py`](../tracker.py) if the adapter should also be available through the old import path.
2. Add the same lowercase key to `Conf.auth` and the initial ID mapping in `Conf.get_ids()` in [`config.py`](../config.py). Read the fields from `[Example]` in `settings.conf`, and update `Conf.create_config()`, `Conf.create_update_file()`, and the [example files](../examples/) together. If FlareSolverr can refresh a login cookie for the new tracker, add the section to `CF_BYPASS_SECTIONS`.
3. Test recognition of the actual torrent comment through [`parse_topic()`](../client.py). The existing parser expects a tracker name in the hostname and a numeric ID at the end of a legacy URL. Add an exact host and ID rule if the site's URLs use a different shape. In `source = file`, add a topic ID under `[Example]` in `update.list`. The updater still needs the corresponding torrent in the client.

A local `settings.conf` section for the scaffold would look like this.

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
