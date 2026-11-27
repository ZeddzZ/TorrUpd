"""Shared fixtures for the upstream characterization tests."""

from hashlib import sha1
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from bencoder import bencode

import config


def metainfo(name=b'new-release'):
    return bencode({b'info': {b'name': name, b'length': 3,
                             b'piece length': 16384, b'pieces': sha1(b'abc').digest()}})


class ConfigFixture:
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.work_dir = Path(directory.name)
        work_dir = patch.object(config, 'work_dir', return_value=directory.name)
        work_dir.start()
        self.addCleanup(work_dir.stop)
        self.settings = self.work_dir / 'settings.conf'
        self.update = self.work_dir / 'update.list'

    def create_settings(self, source='client', torrent_client='qBittorrent'):
        self.settings.write_text(f'''[Settings]
client = {torrent_client}
source = {source}
dry_run = YeS
skip_tags = Keep, stasis, KEEP,

[RuTracker]
url = https://rutracker.org
username = example
password = sample%password
cookie = old-cookie
useragent = old-agent

[TeamHD]
url = https://teamhd.org
passkey = sample-passkey

[qBittorrent]
host = http://qbittorrent.invalid:8080
username = sample-user
password = sample-password

[Transmission]
protocol = http
host = transmission.invalid
port = 9091
username = sample-user
password = sample-password

[FlareSolverr]
url = http://solver.invalid
''', encoding='utf-8')
