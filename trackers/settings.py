"""Shared, local-only configuration helpers for tracker adapters."""

from configparser import ConfigParser, Error as ConfigError
import math
import sys
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
QBT_UPDATE_STATE_SECTION = 'qBittorrent.UpdateState'


def read_conf(path):
    """Read a .conf file without interpolation (passwords may contain `%`)."""
    parser = ConfigParser(interpolation=None)
    try:
        with open(path, encoding='utf-8') as source:
            parser.read_file(source, source=str(path))
    except FileNotFoundError:
        return parser
    except (ConfigError, OSError, UnicodeError):
        # ConfigParser's diagnostics can echo a complete input line, which
        # could include a credential from a private configuration file.
        raise ValueError(f'invalid or unreadable configuration file: {path}') from None
    return parser


def shared_defaults():
    """Return a fresh parser so callers cannot mutate shared process state."""
    return read_conf(PACKAGE_DIR / 'defaults.conf')


def module_defaults(module, section=None):
    """Read public defaults from the .conf adjacent to an adapter module."""
    if isinstance(module, str):
        module = sys.modules[module]
    elif not hasattr(module, '__file__'):
        module = sys.modules[module.__module__]
    config_path = Path(module.__file__).with_suffix('.conf')
    parser = read_conf(config_path)
    if section is None:
        sections = parser.sections()
        section = sections[0] if sections else None
    if section and parser.has_section(section):
        return dict(parser.items(section))
    return {}


def adapter_defaults(definition):
    """Load the sidecar settings declared by a tracker definition."""
    return module_defaults(definition.adapter.__module__, definition.section)


def value_for(adapter, auth, name, fallback=''):
    """Resolve explicit/legacy auth values before packaged adapter defaults."""
    if name == 'url' and name in auth:
        # Legacy settings may intentionally be blank; preserve that state for
        # migrated built-ins instead of silently redirecting to a site URL.
        return auth[name]
    value = auth.get(name)
    if value not in (None, ''):
        return value
    defaults = module_defaults(adapter, adapter.__name__)
    return defaults.get(name, fallback)


def network_value(auth, key):
    """Return a validated numeric network setting or its packaged default."""
    raw = auth.get(key)
    def parse(candidate):
        try:
            value = float(candidate) if key in ('timeout', 'retry_delay') else int(candidate)
        except (TypeError, ValueError, OverflowError):
            return None
        if key in ('timeout', 'retry_delay') and not math.isfinite(value):
            return None
        if value < 0 or (key == 'timeout' and value == 0) or (key not in ('timeout', 'retry_delay') and value == 0):
            return None
        return value

    value = parse(raw)
    if value is not None:
        return value
    defaults = shared_defaults()
    fallback = defaults.get('Network', key, fallback='')
    value = parse(fallback)
    if value is None:
        raise ValueError(f'invalid packaged network default: {key}')
    return value


def _parse_numeric(raw, key, cast, allow_zero=False):
    try:
        value = cast(raw)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f'invalid configured value: {key}') from None
    if cast is float and not math.isfinite(value):
        raise ValueError(f'invalid configured value: {key}')
    if value < 0 or (value == 0 and not allow_zero):
        raise ValueError(f'invalid configured value: {key}')
    return value


def configured_value(auth, section, key, cast, allow_zero=False, optional=False):
    """Return a validated configured value, using its packaged default if absent."""
    raw = auth.get(key)
    if raw in (None, ''):
        raw = shared_defaults().get(section, key, fallback='')
    if raw in (None, '') and optional:
        return None
    return _parse_numeric(raw, key, cast, allow_zero)


def optional_timeout(raw):
    """Parse an optional positive timeout, or return None when it is unset."""
    if raw is None or not str(raw).strip():
        return None
    return _parse_numeric(raw, 'timeout', float)
