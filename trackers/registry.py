"""Discover tracker adapters without hard-coded application registries."""

from dataclasses import dataclass, field
import importlib
import logging
import pkgutil
from typing import Callable, Optional, Tuple, Type

from trackers.base import Tracker
from trackers import adapters
from trackers.settings import QBT_UPDATE_STATE_SECTION

RESERVED_SECTIONS = {
    'network', 'settings', 'flaresolverr', 'qbittorrent', 'transmission',
    QBT_UPDATE_STATE_SECTION.casefold(),
}
RESERVED_FIELDS = {
    'client', 'source', 'dry_run', 'skip_tags', 'host', 'protocol', 'port',
    'flaresolverr', 'timeout', 'attempts', 'authenticated_attempts', 'retry_delay',
}
RESERVED_KEYS = {'qbittorrent', 'transmission', 'settings', 'network', 'flaresolverr'}
PRIVATE_FIELDS = {'username', 'password', 'cookie', 'useragent', 'passkey', 'announcekey'}


@dataclass(frozen=True)
class TrackerDefinition:
    """Describe an adapter in the module's ``TRACKER`` export.

    ``key`` identifies the tracker and ``section`` names its .conf section.
    ``settings`` and ``secrets`` declare public and private configuration
    fields. ``requires_local_url`` requires the user to configure the URL
    explicitly. ``access`` selects public or login handling, ``fingerprint``
    selects the client field to compare, and ``order`` sets processing order.
    ``topic_parser`` may extract an exact ID from a client comment, and
    ``prepare_topics`` may resolve a list of IDs into adapter-specific inputs.
    """
    key: str
    section: str
    adapter: Type[Tracker]
    fingerprint: str = 'hash'
    access: str = 'public'
    order: int = 100
    settings: Tuple[str, ...] = ('url',)
    secrets: Tuple[str, ...] = field(default_factory=tuple)
    topic_parser: Optional[Callable[[str], Optional[str]]] = None
    prepare_topics: Optional[Callable[[dict, list], list]] = None
    requires_local_url: bool = False


def discover_trackers(*, skip_failed_imports: bool = False) -> dict[str, TrackerDefinition]:
    """Import adapter modules, validate their definitions, and sort by order.

    Importing an adapter must only load code and adjacent config; discovery
    deliberately does not make HTTP requests or initialize tracker sessions.
    Applications can skip a failed import. Conflicting definitions still fail validation.
    """
    found = {}
    sections = set()
    for item in pkgutil.iter_modules(adapters.__path__):
        if item.name.startswith('_'):
            continue
        try:
            module = importlib.import_module(f'{adapters.__name__}.{item.name}')
        except Exception as exc:
            if not skip_failed_imports:
                raise
            logging.error('[%s] could not import adapter (%s), tracker skipped', item.name, type(exc).__name__)
            continue
        definition = getattr(module, 'TRACKER', None)
        if definition is None:
            continue
        if not isinstance(definition, TrackerDefinition):
            raise TypeError(f'{module.__name__}.TRACKER must be a TrackerDefinition')
        if not isinstance(definition.key, str) or not definition.key or definition.key != definition.key.lower():
            raise ValueError(f'{module.__name__}.TRACKER.key must be a lowercase non-empty string')
        if definition.key in RESERVED_KEYS:
            raise ValueError(f'{module.__name__}.TRACKER.key is reserved')
        if not isinstance(definition.section, str) or not definition.section.strip():
            raise ValueError(f'{module.__name__}.TRACKER.section must be a non-empty string')
        if definition.key in found:
            raise ValueError(f'duplicate tracker key: {definition.key}')
        section_key = definition.section.casefold()
        if section_key in sections:
            raise ValueError(f'duplicate tracker section: {definition.section}')
        if section_key in RESERVED_SECTIONS:
            raise ValueError(f'{module.__name__}.TRACKER.section is reserved')
        if not issubclass(definition.adapter, Tracker):
            raise TypeError(f'{module.__name__}.TRACKER.adapter must inherit Tracker')
        if definition.access not in ('public', 'login'):
            raise ValueError(f'{module.__name__}.TRACKER.access must be public or login')
        if definition.fingerprint not in ('hash', 'total_size'):
            raise ValueError(f'{module.__name__}.TRACKER.fingerprint is unsupported')
        if not isinstance(definition.settings, tuple) or not isinstance(definition.secrets, tuple):
            raise ValueError(f'{module.__name__}.TRACKER settings and secrets must be tuples')
        if any(not isinstance(name, str) or not name for name in definition.settings + definition.secrets):
            raise ValueError(f'{module.__name__}.TRACKER fields must be non-empty strings')
        public_fields = {name.casefold() for name in definition.settings}
        secret_fields = {name.casefold() for name in definition.secrets}
        if public_fields & secret_fields:
            raise ValueError(f'{module.__name__}.TRACKER fields cannot be both settings and secrets')
        if (public_fields | secret_fields) & RESERVED_FIELDS:
            raise ValueError(f'{module.__name__}.TRACKER declares a reserved field')
        if public_fields & PRIVATE_FIELDS:
            raise ValueError(f'{module.__name__}.TRACKER declares a private field as public')
        if len(public_fields) != len(definition.settings) or len(secret_fields) != len(definition.secrets):
            raise ValueError(f'{module.__name__}.TRACKER fields must be unique strings')
        if definition.topic_parser is not None and not callable(definition.topic_parser):
            raise TypeError(f'{module.__name__}.TRACKER.topic_parser must be callable')
        if definition.prepare_topics is not None and not callable(definition.prepare_topics):
            raise TypeError(f'{module.__name__}.TRACKER.prepare_topics must be callable')
        if definition.access == 'public' and any(
            name in definition.secrets for name in ('username', 'password', 'cookie')
        ):
            raise ValueError(f'{module.__name__}.TRACKER public access cannot declare login secrets')
        found[definition.key] = definition
        sections.add(section_key)
    return dict(sorted(found.items(), key=lambda pair: (pair[1].order, pair[0])))
