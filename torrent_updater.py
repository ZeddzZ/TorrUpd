#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import logging
import requests
from config import Conf, log_file_path
from client import QBT, ReplacementResult, TransmissionAddResult
from client import UpdateStateAction
from bencoder import bdecode, BTFailure
from logging.handlers import RotatingFileHandler
from pathlib import Path
from trackers.cloudflare import resolve_tracker_access
from trackers.settings import shared_defaults


# Log rotation: torrent_updater.log is capped at LOG_MAX_BYTES, then renamed
# to .log.1 (older ones shift to .2 … .5; the oldest is dropped). The size is
# checked on every write, so this works across separate short-lived runs
# too, not only within one long process. At ~70 bytes per topic line one
# file holds ~150 runs of 1000 topics; a run full of warnings is much bigger.
LOG_MAX_BYTES = 10 * 1024 * 1024
LOG_BACKUP_COUNT = 5
UPDATE_HISTORY = logging.getLogger('torrupd.updates')
UPDATE_HISTORY.setLevel(logging.INFO)
UPDATE_HISTORY.propagate = False


def setup_logging(log_file):
    formatter = logging.Formatter(
        fmt='%(asctime)s\t\t%(levelname)s\t\t%(message)s',
        datefmt='%Y-%m-%d %H:%M:%S',
    )
    root = logging.getLogger()
    # Drop anything a library (or logging's own basicConfig fallback) may
    # have attached before us, otherwise every record is emitted twice.
    root.handlers.clear()
    root.setLevel(logging.INFO)
    file_handler = RotatingFileHandler(
        log_file, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT, encoding='utf-8'
    )
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    root.addHandler(stream_handler)


def get_torrent(tracker, tracker_name, topic_id, attempts=None):
    if attempts is None:
        attempts = shared_defaults().getint('Network', 'attempts')
    for attempt in range(attempts):
        torrent = tracker.download_torrent()
        try:
            if not isinstance(torrent, bytes):
                raise TypeError('expected torrent bytes')
            name = bdecode(torrent)[b'info'][b'name']
            if not isinstance(name, bytes) or not name:
                raise ValueError('invalid torrent name')
            torrent_name = name.decode('UTF-8')
        except (BTFailure, TypeError, ValueError, KeyError, RecursionError):
            logging.warning(
                f'[{tracker_name}] topic {topic_id}: downloaded data is not a valid torrent '
                f'(attempt {attempt + 1}/{attempts})'
            )
        else:
            return torrent_name, torrent

    logging.error(
        f'[{tracker_name}] topic {topic_id}: failed to download a valid torrent after {attempts} attempts'
    )
    return None, None


def _tracker_has_fingerprint(tracker, fresh_tracker) -> bool:
    """Report whether a tracker fingerprint exists, logging why it does not."""
    if fresh_tracker.fingerprint:
        return True
    if getattr(fresh_tracker, 'cf_blocked', False):
        # The page never actually loaded, so nothing can be said about the
        # topic itself — commonly the first FlareSolverr solve of the run,
        # which has to start a browser and can outlast the timeout. Later
        # topics usually go through on the warm solver.
        logging.warning(
            f'[{tracker}] topic {fresh_tracker.display_id}: still behind a Cloudflare '
            f'challenge after a cookie refresh attempt, skipped — the topic itself '
            f'was not checked'
        )
    else:
        logging.warning(
            f'[{tracker}] topic {fresh_tracker.display_id}: no fingerprint on tracker '
            f'(topic removed/closed, or login/layout issue), skipped'
        )
    return False


def _torrent_needs_update(tracker, fresh_tracker, current_torrent, fingerprint_key) -> bool:
    """Compare fingerprints and log either an unchanged or update-needed topic."""
    # A missing value is not a difference: without it there is nothing to
    # compare against, and updating anyway would replace a torrent that may
    # well be up to date. Happens when the client does not report the field
    # at all (e.g. Transmission asked for a narrowed set of fields).
    current_value = current_torrent.get(fingerprint_key)
    if current_value is None or current_value == '':
        logging.warning(
            f'[{tracker}] topic {fresh_tracker.display_id}: client reported no '
            f'"{fingerprint_key}" for "{current_torrent["name"]}", nothing to compare '
            f'against, skipped'
        )
        return False
    current_fingerprint = str(current_value).lower()
    if current_fingerprint == fresh_tracker.fingerprint.lower():
        logging.info(f'[{tracker}] topic {fresh_tracker.display_id}: up to date')
        return False
    logging.info(
        f'[{tracker}] topic {fresh_tracker.display_id}: change detected '
        f'({fingerprint_key} differs), updating "{current_torrent["name"]}"'
    )
    return True


def _log_dry_run(
    tracker, fresh_tracker, current_torrent, new_torrent_name,
    update_action: UpdateStateAction | None = None,
) -> None:
    """Log the replacement that would be made without writing to the client."""
    proposed_state = f'; would apply qBittorrent state action {update_action.value}' if update_action else ''
    logging.info(
        f'[{tracker}] topic {fresh_tracker.display_id}: DRY RUN — would remove '
        f'"{current_torrent["name"]}" (hash {current_torrent["hash"]}) and add new '
        f'torrent "{new_torrent_name}" at {current_torrent["save_path"]}{proposed_state}; '
        f'no changes made in the torrent client'
    )
    if new_torrent_name != current_torrent['name']:
        logging.warning(
            f'[{tracker}] topic {fresh_tracker.display_id}: DRY RUN — torrent name would change '
            f'"{current_torrent["name"]}" -> "{new_torrent_name}"'
        )


def _replace_client_torrent(config, tracker, fresh_tracker, current_torrent, new_torrent, data) -> bool:
    """Replace through the selected client and report whether it succeeded."""
    if isinstance(config.client, QBT):
        data.update(
            backup_dir=config.work_dir, auto_tmm=current_torrent.get('auto_tmm', False),
            **config.network,
        )
        result = config.client.replace_torrent(new_torrent, current_torrent, data)
        return result is ReplacementResult.UPDATED

    config.client.remove_torrent(current_torrent['hash'])
    logging.info(
        f'[{tracker}] topic {fresh_tracker.display_id}: removed old torrent from client, '
        f'adding new one at {current_torrent["save_path"]}'
    )
    result = config.client.add_torrent(torrent=new_torrent, data=data)
    return result in (TransmissionAddResult.ADDED, TransmissionAddResult.ADDED_WITHOUT_LABELS)


def _record_successful_update(tracker, fresh_tracker, new_torrent_name, current_torrent, data) -> None:
    """Record a confirmed update and report a changed torrent name."""
    details = f'topic {fresh_tracker.display_id}'
    if data['category']:
        details += f', category {data["category"]}'
    message = f'[{tracker}] {new_torrent_name} updated ({details})'
    UPDATE_HISTORY.info('%s', ' '.join(message.replace('\t', ' ').splitlines()))
    logging.info(
        f'[{tracker}] topic {fresh_tracker.display_id}: updated successfully — "{new_torrent_name}"'
    )
    if new_torrent_name != current_torrent['name']:
        logging.warning(
            f'[{tracker}] topic {fresh_tracker.display_id}: torrent name changed '
            f'"{current_torrent["name"]}" -> "{new_torrent_name}". Duplicate files may appear.'
        )


def run_through_tracker(config, sessions, tracker, trackers):
    for topic_id in config.tracker_ids[tracker]:
        if isinstance(topic_id, dict) and not topic_id.get('topic_id'):
            continue
        # Log-safe id for the messages emitted before the tracker object (and
        # its display_id) exists: for TeamHD topic_id is the whole RSS entry,
        # whose download_url carries the passkey.
        topic_display = topic_id['topic_id'] if isinstance(topic_id, dict) else topic_id
        stage = 'reading client entry'
        try:
            current_torrent = config.client.get_torrent_by_topic(tracker, topic_id)
            if current_torrent is None:
                logging.warning(
                    f'[{tracker}] topic {topic_display}: no matching torrent found in client, skipped'
                )
                continue
            # Checked here rather than inside get_torrent_by_topic() so that the
            # log says why the torrent was left alone, and so that it works for
            # source = file too, where IDs never pass through all_topics().
            if config.client.skipped(current_torrent):
                logging.info(
                    f'[{tracker}] topic {topic_display}: tagged '
                    f'"{", ".join(sorted(config.client.skip_tags))}", left as is'
                )
                continue
            stage = 'reading tracker topic'
            fresh_tracker = trackers[tracker]['incarnation'](
                auth=config.auth[tracker],
                topic_id=topic_id,
                session=sessions[tracker]
            )
            # Reuse the login session across topics: creating the tracker may have
            # logged in (e.g. Kinozal reads topic pages authenticated), and logging
            # in once per topic would hammer the tracker's login form.
            if not sessions[tracker] and fresh_tracker.session:
                sessions[tracker] = fresh_tracker.session
            if not _tracker_has_fingerprint(tracker, fresh_tracker):
                continue
            fingerprint_key = trackers[tracker]['fingerprint']
            if not _torrent_needs_update(tracker, fresh_tracker, current_torrent, fingerprint_key):
                continue

            stage = 'downloading torrent'
            new_torrent_name, new_torrent = get_torrent(
                fresh_tracker, tracker, fresh_tracker.display_id, config.auth[tracker].get('attempts')
            )
            if not (new_torrent_name and new_torrent):
                continue

            update_action = None
            if isinstance(config.client, QBT):
                # Read the live state after the network download so the policy
                # decision does not age while waiting for tracker data.
                stage = 'refreshing client metadata'
                current_torrent = config.client.refresh_torrent(current_torrent)
                update_action = config.client.update_state_action(current_torrent)
                if update_action in (UpdateStateAction.DEFER, UpdateStateAction.SKIP):
                    status = str(current_torrent.get('state') or 'unknown')
                    logging.info(
                        f'[{tracker}] topic {fresh_tracker.display_id}: qBittorrent state '
                        f'{status} policy is {update_action.value}, left unchanged'
                    )
                    continue

            if config.dry_run:
                _log_dry_run(
                    tracker, fresh_tracker, current_torrent, new_torrent_name, update_action
                )
                continue

            # qBittorrent already has fresh metadata from policy evaluation.
            # Transmission retains its targeted refresh on real update only.
            if not isinstance(config.client, QBT):
                stage = 'refreshing client metadata'
                current_torrent = config.client.refresh_torrent(current_torrent)
            data = {
                'category': current_torrent['category'],
                'tags': current_torrent['tags'],
                'path': current_torrent['save_path'],
                'state': current_torrent['state'],
                'tracker': tracker,
                'topic_id': topic_id,  # raw internal id — must match what topic_url is built from
                'display_id': fresh_tracker.display_id,  # log-safe id (see TeamHD)
            }
            stage = 'replacing torrent'
            if not _replace_client_torrent(
                config, tracker, fresh_tracker, current_torrent, new_torrent, data
            ):
                continue

            stage = 'recording successful update'
            _record_successful_update(
                tracker, fresh_tracker, new_torrent_name, current_torrent, data
            )
        except Exception as exc:
            logging.error('[%s] topic %s: failed while %s (%s), continuing',
                          tracker, topic_display, stage, type(exc).__name__)


def prepare_tracker_access(tracker, definition, auth, config):
    if definition.access == 'login':
        reachable, refreshed = resolve_tracker_access(tracker, auth, definition.adapter)
        if refreshed:
            config.persist_cookie(tracker, auth['cookie'], auth['useragent'])
        return reachable

    attempts = auth['attempts']
    for attempt in range(attempts):
        try:
            response = requests.get(auth['url'], timeout=auth['timeout'])
        except requests.RequestException as exc:
            logging.error(f'[{tracker}] request failed (attempt {attempt + 1}/{attempts}): {exc}')
        else:
            if response.status_code == 200:
                return True
            logging.warning(f'[{tracker}] HTTP {response.status_code} (attempt {attempt + 1}/{attempts})')
    return False


def main():
    # Conf() already reaches out to the torrent client during initialization.
    try:
        log_path = Path(log_file_path())
        setup_logging(log_path)
        logging.info('TorrUpd run started')
        config = Conf()
    except Exception as exc:
        logging.error('Could not initialize shared configuration or torrent client (%s)', type(exc).__name__)
        raise SystemExit(1) from None
    redactor = config.log_filter()
    handlers = tuple(logging.getLogger().handlers)
    for handler in handlers:
        handler.addFilter(redactor)
    history = RotatingFileHandler(
        log_path.with_name('torrent_updates.log'), maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT, encoding='utf-8', delay=True,
    )
    history.setFormatter(logging.Formatter('%(asctime)s %(message)s', datefmt='%Y-%m-%d %H:%M:%S'))
    history.addFilter(redactor)
    UPDATE_HISTORY.addHandler(history)
    try:
        run(config)
    finally:
        UPDATE_HISTORY.removeHandler(history)
        history.close()
        for handler in handlers:
            handler.removeFilter(redactor)
    logging.info('TorrUpd run finished')


def run(config):
    sessions = dict.fromkeys(config.tracker_ids)
    trackers = {key: {'incarnation': definition.adapter, 'fingerprint': definition.fingerprint}
                for key, definition in config.registry.items()}

    # Prepare feed data before the reachability checks, as in the original run.
    failed_preparation = set()
    for key, ids in config.tracker_ids.items():
        try:
            prepare = config.registry[key].prepare_topics
            if ids and prepare:
                logging.info(f'[{key}] preparing tracker data for {len(ids)} topic(s)')
                config.tracker_ids[key] = prepare(config.auth[key], ids)
        except Exception as exc:
            failed_preparation.add(key)
            logging.error('[%s] failed while preparing topics (%s), tracker skipped', key, type(exc).__name__)

    for key, ids in config.tracker_ids.items():
        if key in failed_preparation:
            continue
        if not ids:
            logging.info(f'[{key}] no topics configured, skipped')
            continue
        stage = 'checking tracker access'
        try:
            if not prepare_tracker_access(key, config.registry[key], config.auth[key], config):
                logging.error(f'[{key}] unreachable, skipped')
                continue
            stage = 'processing topics'
            checkable = sum(1 for topic_id in ids if not isinstance(topic_id, dict) or topic_id.get('topic_id'))
            logging.info(f'[{key}] reachable, checking {checkable} topic(s)')
            run_through_tracker(config, sessions, key, trackers)
        except Exception as exc:
            logging.error('[%s] failed while %s (%s), tracker skipped', key, stage, type(exc).__name__)

if __name__ == '__main__':
    main()
