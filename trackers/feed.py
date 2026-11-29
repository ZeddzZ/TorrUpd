"""RSS parsing shared by feed based trackers."""

import re
import logging
import urllib.request
from feedparser import parse as feed_parse


class _RequestTimeoutHandler(urllib.request.BaseHandler):
    """Apply an optional timeout to each urllib feed request."""

    def __init__(self, timeout):
        self.timeout = timeout

    def http_request(self, request):
        request.timeout = self.timeout
        return request

    https_request = http_request


def rss_parser(rss_url, ids, timeout=None):
    null_entry_data = {
        'topic_id': '',
        'size': '',
        'download_url': '',
        'name': '',
    }
    result_entries = {guid: null_entry_data for guid in ids}
    guid_pattern = r'\/(\d*)$'
    try:
        if timeout is None:
            feed = feed_parse(rss_url)
        else:
            feed = feed_parse(rss_url, handlers=[_RequestTimeoutHandler(timeout)])
    except Exception as exc:
        logging.error(f'[teamhd] RSS fetch/parse failed ({type(exc).__name__})')
        return list(result_entries.values())
    feed_status = getattr(feed, 'status', None)
    if feed_status != 200:
        logging.warning(f'[teamhd] RSS returned status {feed_status} (expected 200)')
        return list(result_entries.values())
    entries = list(feed['entries'])
    matched = 0
    for entry in reversed(entries):
        try:
            entry_id = re.search(guid_pattern, entry['id']).group(1)
        except (AttributeError, KeyError):
            logging.warning('[teamhd] RSS entry without a parsable id, skipped')
            continue
        if entry_id in ids:
            matched += 1
            result_entries[entry_id] = {
                'topic_id': entry_id,
                'size': entry['links'][-1]['length'],
                'download_url': entry['link'],
                'name': entry['title'],
            }
    # The feed is a window onto the tracker's recent releases, not a lookup
    # of everything tracked here: a topic that is not in it simply has no
    # size to compare against this run. That is the normal case and not a
    # failure — only a feed with no entries at all points at a real problem
    # (bad passkey, login gone), so that is what gets the warning.
    if not entries:
        logging.warning('[teamhd] RSS feed came back empty (passkey/login issue?)')
    else:
        absent = len(ids) - matched
        message = (
            f'[teamhd] RSS feed: {len(entries)} entry(ies), '
            f'{matched} of {len(ids)} tracked topic(s) present'
        )
        if absent:
            message += f', {absent} not in the feed (not checked this run)'
        logging.info(message)
    return list(result_entries.values())
