![Torrent updater](/.github/img/TorrUpd.jpg)

Tool for automatically keeping seeded torrents up to date. When a topic on a tracker gets a newer version of a release (a new episode, a better quality, a re-upload), TorrUpd detects the change and replaces the torrent in your client — so you keep seeding the current version without checking trackers by hand.

It runs once per launch: start it, it does its job and exits. Scheduling is up to you (cron, a systemd timer, a Docker container started on a timer — whatever fits).

Supported trackers: RuTracker, NNM-Club and BookTracker (compared by topic hash), Kinozal (compared by torrent size in topics), TeamHD (compared by torrent size in RSS), and Rutor (compared by the topic magnet infohash).

Supported clients: qBittorrent, Transmission.

> **Note on TeamHD:** login may fail due to reCaptcha on the tracker side. TeamHD is also checked via its RSS feed, which only lists recent releases — older tracked topics are picked up again once they reappear in the feed (e.g. when re-uploaded).

#### Host/venv run:

**Python 3.10** required.

```shell
git clone https://github.com/konkere/TorrUpd.git
cd TorrUpd
python -m venv venv
source ./venv/bin/activate
pip install -r requirements.txt
python torrent_updater.py
```

``torrent_updater.py`` — main script.

``config.py`` loads settings. The client implementations live in ``torrent_clients/`` and are still available through ``client.py``. The trackers live in ``trackers/adapters/`` and are still available through ``tracker.py``.

See [Adding a tracker](trackers/README.md) for the adapter contract, registration and tests.

#### Run in Docker:

```shell
docker run -d --rm \
            --name=torrupd \
            -e TZ=Europe/Moscow \
            -v /PATH/TO/HOST/DIR:/config \
            ghcr.io/konkere/torrupd:latest
```

Set ``-e TZ=`` to your own timezone (e.g. ``Europe/Berlin``). Without it the container runs in UTC.

#### Run with Docker Compose (TorrUpd + FlareSolverr):

To let TorrUpd solve Cloudflare challenges on its own (see [below](#cloudflare-and-flaresolverr)), run it alongside FlareSolverr on a shared network. Grab [`docker-compose.yml`](docker-compose.yml), set ``/PATH/TO/HOST/DIR`` and ``TZ`` in it, then:

```shell
docker compose run --rm torrupd; docker compose down
```

Step by step: FlareSolverr is started, TorrUpd waits until it actually accepts requests (the compose file declares a healthcheck for it), runs once, and its container is removed; then ``down`` stops the solver and removes the network. Nothing is left behind between runs — a fresh solver every time avoids the leaks and stuck browser processes a long-lived headless Chromium tends to accumulate. Note the ``;`` rather than ``&&``: the solver is shut down even if the run fails.

From cron, with a lock so that a long run is never torn down by the next one:

```shell
0 * * * * flock -n /tmp/torrupd.lock -c 'cd /path/to/compose/dir && docker compose run --rm torrupd; docker compose down'
```

If you run TorrUpd often (every few minutes), consider keeping the solver up instead — drop the ``docker compose down`` and it stays in the background, saving a few seconds of startup per run.

Note that ``docker compose up`` is not a good fit here: it is meant for long-living services and would leave the finished TorrUpd container behind in an ``Exited`` state.

With this setup put ``url = http://flaresolverr:8191/v1`` in the ``[FlareSolverr]`` section of ``settings.conf`` — inside the compose network the solver is reachable by its service name.

#### Preserve proxy settings when replacing a container

If the existing TorrUpd container uses a proxy, carry its `http_proxy`, `https_proxy`, `all_proxy` and `no_proxy` environment variables to the replacement, preserving their names and values. These are Docker runtime settings and are separate from `settings.conf` and `secrets.conf`. Check both the application files and the container environment during a migration. The `no_proxy` entries should preserve direct access to local services such as qBittorrent and FlareSolverr.

For Compose, put the existing variables in a private `.env.proxy` file and reference it from the TorrUpd service. Keep the file outside the build context and restrict it to the deployment account. The raw format preserves values literally.

```yaml
services:
  torrupd:
    env_file:
      - path: /path/to/private/.env.proxy
        format: raw
```

Run one `dry_run` with the new container before switching the schedule. Compare the number of reachable trackers and checked topics with the previous run.

#### After first run:

The first run creates config files in ``$HOME/.config/TorrUpd/`` (or the host directory mounted at ``/config`` in Docker). Fill them in, then run again. TorrUpd ships [shared defaults](trackers/defaults.conf) and per-tracker defaults alongside the adapters. Local settings override the shipped values.

**1. ``settings.conf``**

Minimum to get started:

- ``url`` for each tracker you use, and its credentials if required. Public trackers use their declared settings. TeamHD uses a passkey for RSS.
- ``host`` in the client section, plus client credentials as required. For Transmission also set ``protocol`` and ``port``.
- in ``[Settings]``: ``client`` name, and ``source`` for IDs — ``client`` to check all torrents in the client, ``file`` to check only the list from ``update.list``.

Optional:

- ``announcekey`` in ``[RuTracker]`` — workaround for broken announcers.
- ``passkey`` in ``[TeamHD]``.
- ``cookie`` and ``useragent`` in ``[RuTracker]``, ``[NNMClub]``, ``[Kinozal]`` and ``[BookTracker]`` — see [instructions for obtaining them](README_get_cookie.md). Filled in automatically when FlareSolverr logs in for you.
- ``url`` in ``[FlareSolverr]`` — see [Cloudflare and FlareSolverr](#cloudflare-and-flaresolverr).
- ``dry_run`` in ``[Settings]`` — see [Dry run](#dry-run).
- ``skip_tags`` in ``[Settings]`` — see [Keeping a torrent as is](#keeping-a-torrent-as-is).
- ``url`` in tracker sections — if a tracker URL changes or you want to use a mirror (Kinozal, for one, is routinely reachable on one mirror while another is down for maintenance).
- ``[Network]`` settings cover tracker requests and ordinary qBittorrent replacement polling. Trackers can override their request settings in their own sections.

The following optional values belong in ``settings.conf``. Missing keys use the shipped defaults, so existing configurations need no changes.

| Section | Key | Default | Applies to |
| --- | --- | --- | --- |
| ``[qBittorrent]`` | ``preflight_attempts`` | ``1`` | Checks that the new hash is absent before replacing the old entry |
| ``[qBittorrent]`` | ``post_add_attempts`` | ``5`` | Looks up a newly added torrent when restoring force-start in the direct add path |
| ``[qBittorrent]`` | ``post_add_retry_delay`` | ``2`` | Seconds between those post-add lookups |
| ``[qBittorrent]`` | ``rpc_timeout`` | blank | Optional timeout in seconds for Web API requests. Blank keeps the library default |
| ``[Transmission]`` | ``rpc_timeout`` | ``30`` | Timeout in seconds for RPC requests |
| ``[TeamHD]`` | ``rss_timeout`` | blank | Optional timeout in seconds for fetching the RSS feed. Blank keeps the library default |

Attempt counts must be positive integers. Timeouts must be positive and retry delays can be zero. If preflight needs another check, it waits for the configured ``[Network] retry_delay``.

##### qBittorrent state after an update

The optional `[qBittorrent.UpdateState]` section in `settings.conf` controls replacement. Add only the keys you want to override. Missing keys use the packaged defaults.

| Key | Default | Old torrent state |
| --- | --- | --- |
| `downloading`, `seeding`, `completed` | `start` | Normal downloading or seeding. At 100%, completed takes precedence over these two normal states. |
| `stopped` | `stop` | Stopped or paused, including at 100%. |
| `queued`, `stalled` | `start` | Waiting for a queue slot or peers. Normal start respects the queue. |
| `forced` | `force_start` | Forced downloading or seeding. |
| `checking`, `moving`, `allocating`, `fetching_metadata` | `defer` | Checking data, moving files, allocating disk space, or fetching metadata. |
| `error`, `missing_files`, `unknown` | `skip` | Client error, missing data, or an unrecognized state. |

Actions are `start`, `stop`, `force_start`, `defer` and `skip`. Transient, error, missing-file and unknown states accept `defer` or `skip`. Both leave the original entry in place and log the reason. A later run evaluates the state again. The policy also appears in dry-run output. If a replacement is rolled back, TorrUpd uses the original run state for the restored entry.

**2. ``update.list``**

Topic IDs under the matching tracker sections, one ID per line (a comment may be added). Only needed when ``source`` is set to ``file``.

With Rutor, ``source = client`` recognizes exact topic IDs in torrent comments on ``rutor.info``, ``rutor.is`` and their ``www`` hosts. With ``source = file``, put the IDs under ``[Rutor]`` in ``update.list``. Rutor uses ``https://rutor.info`` by default. To select the other supported mirror, set ``url = https://rutor.is`` in ``[Rutor]`` in ``settings.conf``. The adapter compares the v1 magnet infohash in the topic's ``#download`` block and validates the linked metainfo against that hash before replacement.

**3. Optional local ``secrets.conf``**

Put credentials in ``secrets.conf`` next to ``settings.conf``. Both files use the same section and key syntax. A declared secret is read first from the legacy ``settings.conf`` value, then overridden by ``secrets.conf``, and finally by its supported environment variable. Examples include ``TORRUPD_QBITTORRENT_PASSWORD``, ``TORRUPD_RUTRACKER_COOKIE``, and ``TORRUPD_TEAMHD_PASSKEY``. Existing installations can continue to keep credentials in their local ``settings.conf``. See the [template](examples/secrets.conf-dist).

Keep populated configuration files and secret environment values outside Git. In Docker, mount the installation's config directory and supply any environment overrides at runtime.

#### Cloudflare and FlareSolverr:

RuTracker, NNM-Club, Kinozal and BookTracker are behind Cloudflare. TorrUpd impersonates a real browser's TLS fingerprint, which alone is not enough — Cloudflare also issues a clearance cookie that has to be obtained by a browser.

There are two ways to supply it, and they work together:

**1. A cookie from your browser (recommended).** Copy ``cookie`` and ``useragent`` into the tracker's section as described in [README_get_cookie.md](README_get_cookie.md). This covers both the Cloudflare clearance and the tracker login in one go, and typically keeps working for months.

**2. FlareSolverr (optional, automates the rest).** Set ``url`` in the ``[FlareSolverr]`` section, e.g.:

```ini
[FlareSolverr]
url = http://flaresolverr:8191/v1
```

TorrUpd then uses it in two situations:

- If a tracker answers with HTTP 403 at the start of a run (or, while no cookie is set, its login page does — some mirrors leave the main page open and challenge everything else), TorrUpd asks FlareSolverr to log in through it and saves the resulting cookie in the local configuration.
- If Cloudflare raises a challenge in the middle of a run, TorrUpd asks FlareSolverr to solve it for that exact URL and merges the fresh clearance into the cookie it already has, keeping the existing login session intact.

> **Note:** FlareSolverr cannot solve image CAPTCHAs. If a tracker shows one on its login form (RuTracker does), the automatic login will not go through — that case still needs a cookie copied from your browser. Challenge solving mid-run works regardless, since it needs no login.

Where the login form itself carries no CAPTCHA (Kinozal, for one), FlareSolverr can establish a working session automatically. TorrUpd saves the cookie in the local ``secrets.conf`` when that file exists, or in the existing ``settings.conf`` layout otherwise. An explicit environment override takes precedence on later runs.

> **Note:** saving the cookie rewrites its destination configuration file, and comments in that file are not preserved.

Without a configured FlareSolverr, TorrUpd relies on the configured cookie and skips a tracker if Cloudflare blocks it.

#### Dry run:

To see what TorrUpd would do without touching your client, set in ``[Settings]``:

```ini
dry_run = true
```

Trackers are still checked and torrent files are still downloaded, but nothing is removed from or added to the client — every change is only reported in the log:

```
[rutracker] topic 4742818: DRY RUN — would remove "..." (hash ...) and add new torrent "..." at /torrent/manga; no changes made in the torrent client
```

Handy after changing the configuration, or on the very first run against a large list of torrents.

#### Keeping a torrent as is:

Sometimes a release should stay exactly as it is — a hand-picked version, a re-encode you like better than the current one, anything you do not want silently replaced. Tag it in the client and TorrUpd will leave it alone: such a torrent is neither collected from the client nor requested from the tracker.

The tag is set in ``[Settings]``, several may be listed separated by commas (matching is case-insensitive):

```ini
skip_tags = stasis
```

An empty value disables the feature.

> **Note for Transmission:** the mechanism works for both clients, but Transmission only supports labels over RPC — none of its interfaces (GTK, Qt, web) can set them. Use ``transmission-remote HOST:PORT -n user:pass -t <id> -L stasis``, keeping in mind that ``-L`` replaces the whole set of labels rather than adding to it. In qBittorrent, tags are set from the right-click menu as usual.

#### qBittorrent replacement recovery

Before removing the old entry, TorrUpd saves a verified ``torrupd-rollback-*.torrent`` in the local configuration directory. The removal keeps the downloaded files. If the new entry fails to appear, TorrUpd re-adds the old torrent with its save path, category, tags and run state. If the export fails, TorrUpd skips the update. If the result cannot be confirmed, the backup stays in the configuration directory and its path is logged. Check the client before using the backup to restore the old entry manually.


#### Logs:

Each run writes a log to ``torrent_updater.log`` in the config directory (``$HOME/.config/TorrUpd/`` or ``/PATH/TO/HOST/DIR`` for Docker) and to stdout, so for the Docker container the same output is available via ``docker logs torrupd``. The log covers what was checked, what was updated, and any tracker or client errors. Timestamps follow the system timezone (for Docker, set it via ``-e TZ=``, otherwise UTC is used).

The log file is rotated by size: once it reaches 10 MB it is renamed to ``torrent_updater.log.1`` (older ones shift to ``.2`` … ``.5``, the oldest is deleted), so at most ~60 MB of logs are kept. With 1000 topics a normal run adds roughly 70 KB, so a single file covers about 150 runs.

Successful replacements are appended to ``torrent_updates.log`` in the same directory. The file is created on the first successful update and uses the same rotation and timezone as the main log. Each line includes the new torrent name, topic ID and category if present.

    2026-11-28 04:15:00 [rutor] Example Release updated (topic 123456, category tv)

Common messages:

- ``topic <id>: up to date`` — nothing to do.
- ``[client] N torrent(s) excluded by tag (stasis)`` — skipped by ``skip_tags``, reported once per run when ``source = client``.
- ``topic <id>: tagged "stasis", left as is`` — the same thing when ``source = file``, where topics are checked one by one.
- ``topic <id>: change detected (hash differs), updating "..."`` — a new version was found.
- ``topic <id>: no fingerprint on tracker`` — the topic page could not be read: the topic is gone or closed, or the cookie/login has expired.
- ``redirected to the login page`` — the tracker answered with its login form instead of the topic: the session cookie is missing or has expired.
- ``downloaded data is not a valid torrent`` — a page was returned instead of a torrent file, usually an expired cookie or a Cloudflare challenge.
- ``[flaresolverr] login was not accepted`` — the automatic login hit a CAPTCHA; supply a cookie manually.

For NNM-Club and BookTracker, topics are logged as ``<post id> (<topic id>)``: the first number is what TorrUpd works with (it comes from the torrent's comment field), the second is the human-facing topic number on the site.

## License

MIT — see [LICENSE](LICENSE).
