#!/usr/bin/env python3
# -*- coding: utf-8 -*-

from configparser import ConfigParser, NoOptionError, NoSectionError
from contextlib import suppress
import logging
from math import isfinite
from os import getenv, mkdir, path, replace, unlink
import re
from tempfile import NamedTemporaryFile
from urllib.parse import quote, quote_plus

from client import QBT, TM, TorrentClient
from trackers.registry import discover_trackers
from trackers.settings import QBT_UPDATE_STATE_SECTION, adapter_defaults, read_conf, shared_defaults


CLIENT_SECTIONS = {
    'qbittorrent': ('qBittorrent', ('host',)),
    'transmission': ('Transmission', ('protocol', 'host', 'port')),
}
CLIENT_SECRETS = ('username', 'password')
CLIENT_TIMING_FIELDS = {
    'qbittorrent': {
        'preflight_attempts': (int, False),
        'post_add_attempts': (int, False),
        'post_add_retry_delay': (float, True),
        'rpc_timeout': (float, False),
    },
    'transmission': {'rpc_timeout': (float, False)},
}
NETWORK_FIELDS = {
    'timeout': (float, False),
    'attempts': (int, False),
    'authenticated_attempts': (int, False),
    'retry_delay': (float, True),
}
SOLVER_FIELDS = {
    'max_timeout': (int, False),
    'request_timeout': (float, False),
    'attempts': (int, False),
    'retry_delay': (float, True),
}


def work_dir():
    return path.join(getenv('HOME'), '.config', 'TorrUpd')


def log_file_path():
    directory = work_dir()
    if not path.isdir(directory):
        mkdir(directory)
    return path.join(directory, 'torrent_updater.log')


def get_ids_from_file(update_file, tracker_ids, sections=None):
    tracker = None
    names = {key.casefold(): key for key in tracker_ids}
    names.update(sections or {})
    with open(update_file, encoding='utf-8') as file:
        for line in file:
            line = line.strip()
            if line.startswith('[') and line.endswith(']'):
                tracker = names.get(line[1:-1].casefold())
            elif tracker:
                topic_id = re.match(r'^\d+', line)
                if topic_id and topic_id[0] not in tracker_ids[tracker]:
                    tracker_ids[tracker].append(topic_id[0])
    return tracker_ids


def parse_skip_tags(raw):
    if not raw:
        return set()
    return {tag.strip().lower() for tag in raw.split(',') if tag.strip()}


def get_ids_from_client(client, tracker_ids):
    return {key: ids for key, ids in client.all_topics().items() if key in tracker_ids}


def typed_values(section, values, fields):
    result = {}
    for key, (cast, allow_zero) in fields.items():
        if key not in values:
            continue
        try:
            value = cast(values[key])
            if (cast is float and not isfinite(value)) or value < 0 or (not allow_zero and value == 0):
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f'Invalid [{section}] {key}') from None
        result[key] = value
    return result


def secret_env_key(key, field):
    return f'TORRUPD_{key.upper()}_{field.upper()}'


class SecretFilter(logging.Filter):
    """Hide resolved credentials from both the console and the run log."""

    def __init__(self, secrets):
        super().__init__()
        variants = set()
        for secret in filter(None, secrets):
            variants.update((secret, quote(secret, safe=''), quote_plus(secret)))
        self.values = sorted(variants, key=len, reverse=True)

    def filter(self, record):
        original = record.getMessage()
        message = original
        # urlsplit does not normalize arbitrary strings from nested HTTP errors.
        message = re.sub(r'(?i)([a-z][a-z0-9+.-]*://)[^\s/@]+:[^\s/@]+@', r'\1[redacted]@', message)
        for value in self.values:
            if len(value) < 4:
                message = re.sub(r'(?<![\w])' + re.escape(value) + r'(?![\w])', '[redacted]', message)
            else:
                message = message.replace(value, '[redacted]')
        if message != original:
            record.msg, record.args = message, ()
        return True


class Conf:
    def __init__(self):
        self.work_dir = work_dir()
        self.config_file = path.join(self.work_dir, 'settings.conf')
        self.secrets_file = path.join(self.work_dir, 'secrets.conf')
        self.update_file = path.join(self.work_dir, 'update.list')
        self.log_file = path.join(self.work_dir, 'torrent_updater.log')
        self.registry = dict(discover_trackers(skip_failed_imports=True))
        self.defaults = shared_defaults()
        self.adapter_defaults = {}
        for key, definition in tuple(self.registry.items()):
            try:
                self.adapter_defaults[key] = adapter_defaults(definition)
            except (OSError, ValueError) as exc:
                logging.error('[%s] could not load adapter settings (%s), tracker skipped',
                              key, type(exc).__name__)
                del self.registry[key]
        self.exist()
        self.config = read_conf(self.config_file)
        self.secrets = read_conf(self.secrets_file)
        self.source = self.read_config('Settings', 'source')
        self.dry_run = self.read_config('Settings', 'dry_run').strip().lower() in ('1', 'true', 'yes', 'on')
        self.skip_tags = parse_skip_tags(self.read_config('Settings', 'skip_tags'))
        self.network = typed_values('Network', self.options('Network'), NETWORK_FIELDS)
        solver = self.options('FlareSolverr')
        try:
            solver_options = typed_values('FlareSolverr', solver, SOLVER_FIELDS)
        except ValueError as exc:
            logging.error('%s, FlareSolverr disabled for this run', exc)
            solver = solver_options = {}
        self.auth = {}
        for key, definition in tuple(self.registry.items()):
            values = self.options(definition.section, self.adapter_defaults[key])
            try:
                overrides = typed_values(definition.section, values, NETWORK_FIELDS)
            except ValueError as exc:
                logging.error('[%s] %s, tracker skipped', key, exc)
                del self.registry[key]
                continue
            public = {field: values.get(field, '') for field in definition.settings}
            if definition.requires_local_url and 'url' in public:
                # A missing tracker URL in an existing file still leaves that tracker unconfigured.
                public['url'] = self.read_config(definition.section, 'url')
            tracker_auth = {**public, **self.network, **overrides}
            tracker_auth.update(self.secret_values(key, definition.section, definition.secrets))
            if definition.access == 'login':
                tracker_auth['flaresolverr'] = solver.get('url', '')
                tracker_auth.update({f'solver_{field}': value for field, value in solver_options.items()})
            self.auth[key] = tracker_auth

        selected_client = self.read_config('Settings', 'client').lower()
        for key, (section, fields) in CLIENT_SECTIONS.items():
            values = self.options(section)
            self.auth[key] = {field: self.read_config(section, field) for field in fields}
            selected = key == selected_client
            timing_values = values if selected else dict(self.defaults.items(section))
            timing_fields = CLIENT_TIMING_FIELDS[key]
            timing_values = {
                field: value for field, value in timing_values.items()
                if field != 'rpc_timeout' or value.strip()
            }
            self.auth[key].update(typed_values(section, timing_values, timing_fields))
            self.auth[key].update(self.secret_values(key, section, CLIENT_SECRETS))

        if selected_client == 'qbittorrent' and self.config.has_section(QBT_UPDATE_STATE_SECTION):
            self.auth['qbittorrent']['update_state'] = dict(self.config.items(QBT_UPDATE_STATE_SECTION))

        self.client = self.generate_client()
        if isinstance(self.client, TorrentClient):
            self.client.registry = self.registry
        self.tracker_ids = self.get_ids()
        if (self.source == 'file' and any(self.tracker_ids.values())
                and isinstance(self.client, TorrentClient)):
            # A bulk client failure is shared by every file-listed topic.
            self.client.snapshot()

    def options(self, section, defaults=None):
        values = dict(defaults if defaults is not None else self.defaults[section])
        if self.config.has_section(section):
            values.update(self.config.items(section))
        return values

    def secret_values(self, key, section, fields):
        values = {}
        for field in fields:
            value = self.read_config(section, field)
            if self.secrets.has_section(section):
                value = self.secrets.get(section, field, fallback=value)
            values[field] = getenv(secret_env_key(key, field), value)
        return values

    def log_filter(self):
        secrets = []
        for key, definition in self.registry.items():
            secrets.extend(self.auth[key][field] for field in definition.secrets if field != 'useragent')
        for key in CLIENT_SECTIONS:
            secrets.extend(self.auth[key][field] for field in CLIENT_SECRETS)
        return SecretFilter(secrets)

    def generate_client(self):
        clients = {'qbittorrent': QBT, 'transmission': TM}
        client_name = self.read_config('Settings', 'client').lower()
        return clients[client_name](self.auth[client_name], skip_tags=self.skip_tags)

    def exist(self):
        if not path.isdir(self.work_dir):
            mkdir(self.work_dir)
        if not path.exists(self.config_file):
            try:
                self.create_config()
            except FileNotFoundError as exc:
                print(exc)
        if not path.exists(self.update_file):
            try:
                self.create_update_file()
            except FileNotFoundError as exc:
                print(exc)

    def create_config(self):
        config = ConfigParser(interpolation=None)
        for key, definition in self.registry.items():
            fields = {field: self.adapter_defaults[key].get(field, '') for field in definition.settings}
            fields.update({field: '' for field in definition.secrets})
            config[definition.section] = fields
        for section in self.defaults.sections():
            config[section] = dict(self.defaults.items(section))
        with open(self.config_file, 'w', encoding='utf-8') as file:
            config.write(file)
        raise FileNotFoundError(f'Required to fill data in config: {self.config_file}')

    def create_update_file(self):
        with open(self.update_file, 'w', encoding='utf-8') as file:
            file.write('\n\n'.join(f'[{definition.section}]' for definition in self.registry.values()) + '\n')
        raise FileNotFoundError(f'Required to fill list of topics id in: {self.update_file}')

    def read_config(self, section, setting):
        try:
            return self.config.get(section, setting)
        except (NoSectionError, NoOptionError):
            return ''

    def persist_cookie(self, tracker_name, cookie, useragent):
        definition = self.registry.get(tracker_name)
        if not definition or definition.access != 'login' or 'cookie' not in definition.secrets:
            return
        refreshed = {field: value for field, value in (('cookie', cookie), ('useragent', useragent))
                     if field in definition.secrets}
        if any(getenv(secret_env_key(tracker_name, field)) is not None for field in refreshed):
            return

        private = path.isfile(self.secrets_file)
        filename = self.secrets_file if private else self.config_file
        section = definition.section
        temporary = None
        try:
            config = read_conf(filename)
            if not config.has_section(section):
                config.add_section(section)
            for field, value in refreshed.items():
                config.set(section, field, value or '')
            with NamedTemporaryFile(dir=self.work_dir, mode='w', encoding='utf-8', delete=False) as file:
                temporary = file.name
                config.write(file)
            replace(temporary, filename)
        except (OSError, ValueError):
            if temporary:
                with suppress(OSError):
                    unlink(temporary)
            logging.error(f'[{tracker_name}] failed to persist cookie to {filename}')
        else:
            if private:
                self.secrets = config
            else:
                self.config = config
            logging.info(f'[{tracker_name}] refreshed Cloudflare cookie saved to {filename}')

    def get_ids(self):
        tracker_ids = {key: [] for key in self.registry}
        if self.source == 'file':
            sections = {definition.section.casefold(): key for key, definition in self.registry.items()}
            return get_ids_from_file(self.update_file, tracker_ids, sections)
        return get_ids_from_client(self.client, tracker_ids)
