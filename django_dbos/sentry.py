"""Optional Sentry cron monitor support for scheduled tasks.

Tasks scheduled with ``@cron`` can be monitored by `Sentry cron monitors
<https://docs.sentry.io/product/crons/>`_. The monitor configuration is
upserted by Sentry on each check-in, so there is nothing to create in the
Sentry UI beforehand.

Install the extra to enable it:

    uv add django-dbos[sentry]

Without ``sentry-sdk`` installed everything here is a no-op.
"""

from __future__ import annotations

import contextlib
import re
import string
from collections.abc import Iterator
from typing import Any

from .exceptions import ImproperlyConfiguredDbos
from .logging import logger
from .settings import resolve_cron_timezone, resolve_sentry_monitor_defaults
from .tasks import DBOSTask

# Sentry monitor config: {"schedule": {"type": ..., "value": ...}, "timezone": ...}
SentryMonitorConfig = dict[str, Any]

UNSET: Any = object()

_SLUG_ALLOWED = set(string.ascii_lowercase + string.digits + '-_')
_MAX_SLUG_LENGTH = 50


def is_sentry_enabled() -> bool:
    """Whether sentry-sdk is installed and a client is currently active.

    Returns:
        ``True`` when check-ins can be sent; ``False`` without ``sentry-sdk``,
        without an initialized client, or when the SDK fails to answer.
    """
    try:
        import sentry_sdk
    except ImportError:
        return False
    try:
        return sentry_sdk.get_client().is_active()
    except Exception:  # noqa: BLE001 - any SDK failure means "not monitored", never a crash
        return False


def monitor_slug(task_path: str) -> str:
    """Derive a valid Sentry monitor slug from a task's module path.

    ``myapp.tasks.cleanup`` becomes ``myapp-tasks-cleanup``. Slugs are capped
    at 50 characters; a long path is cut from the left so the function name
    (its most distinctive part) survives.

    Args:
        task_path: The task's dotted module path.

    Returns:
        The slug: lowercase letters, digits, ``-`` and ``_`` only.
    """
    slug = task_path.lower().replace('.', '-')
    slug = ''.join(char if char in _SLUG_ALLOWED else '-' for char in slug)
    slug = re.sub(r'-{2,}', '-', slug).strip('-')
    return slug[-_MAX_SLUG_LENGTH:].lstrip('-')


def resolve_monitor_slug(task: DBOSTask, slug: str | None = None) -> str:
    """The Sentry monitor slug a cron task checks in with.

    Args:
        task: The cron task, whose module path gives the slug by default.
        slug: The ``sentry_monitor_slug`` given to ``@cron``, or ``None`` to
            derive it from the module path (see ``monitor_slug``).

    Returns:
        The slug.

    Raises:
        ImproperlyConfiguredDbos: The given slug does not follow Sentry's
            rules (1 to 50 lowercase letters, digits, ``-`` or ``_``), or the
            module path yields no slug at all.
    """
    if slug is None:
        derived = monitor_slug(task.module_path)
        if not derived:
            raise ImproperlyConfiguredDbos(
                f'No Sentry monitor slug can be derived from the module path {task.module_path!r}: '
                'pass sentry_monitor_slug to @cron, or sentry_monitor_config=None to leave the task unmonitored.'
            )
        return derived

    if not isinstance(slug, str) or not slug or len(slug) > _MAX_SLUG_LENGTH or set(slug) - _SLUG_ALLOWED:
        raise ImproperlyConfiguredDbos(
            f'Invalid sentry_monitor_slug {slug!r} for {task.module_path!r}: use 1 to {_MAX_SLUG_LENGTH} '
            "lowercase letters, digits, '-' or '_'."
        )
    return slug


def crontab_to_monitor_config(crontab: str) -> SentryMonitorConfig | None:
    """Build a Sentry monitor config for a crontab expression.

    DBOS supports a leading seconds field, Sentry does not: a single second
    (``30 0 3 * * *``, daily at 03:00:30) is dropped, the check-in arriving
    within Sentry's check-in margin. The monitor uses the timezone the DBOS
    schedules are evaluated in.

    Args:
        crontab: A 5-field crontab, or a 6-field one with leading seconds.

    Returns:
        The monitor config, or ``None`` when the schedule cannot be
        represented as a Sentry monitor, i.e. sub-minute schedules (several
        firings per minute, such as ``*/10 * * * * *``).
    """
    fields = crontab.split()
    if len(fields) == 6:
        if not fields[0].isdigit():
            return None  # sub-minute schedule
        fields = fields[1:]
    elif len(fields) != 5:
        return None

    return {
        'schedule': {'type': 'crontab', 'value': ' '.join(fields)},
        'timezone': resolve_cron_timezone(),
    }


def resolve_monitor_config(
    task: DBOSTask,
    crontab: str,
    sentry_monitor_config: SentryMonitorConfig | None = UNSET,
) -> SentryMonitorConfig | None:
    """The monitor configuration to use for a cron task, or None to not monitor it.

    Built in three layers, each overriding the previous one key by key: the
    config derived from ``crontab`` (schedule and timezone), then
    ``OPTIONS["SENTRY_MONITOR_DEFAULTS"]``, then the task's own
    ``sentry_monitor_config``.

    Args:
        task: The cron task, named in the debug log of an unmonitored crontab.
        crontab: The task's crontab, from which the schedule is derived.
        sentry_monitor_config: The ``sentry_monitor_config`` given to
            ``@cron``: a dict of settings overriding the derived ones and the
            defaults (``{"checkin_margin": 60}`` is enough); ``None``
            disables monitoring; ``{}`` sends check-ins without any
            configuration, for a monitor managed in the Sentry UI.

    Returns:
        The monitor config, or ``None`` when the caller passed
        ``sentry_monitor_config=None`` or when there is no schedule to send:
        a sub-minute crontab has no monitor representation, unless the task's
        config gives its own ``schedule``.
    """
    if sentry_monitor_config is None or sentry_monitor_config == {}:
        return sentry_monitor_config
    task_config = {} if sentry_monitor_config is UNSET else sentry_monitor_config

    derived = crontab_to_monitor_config(crontab) or {}
    monitor_config = {**derived, **_monitor_defaults(), **task_config}
    if 'schedule' not in monitor_config:
        logger.debug(
            'crontab cannot be represented as a Sentry monitor, skipping',
            task_name=task.name,
            crontab=crontab,
        )
        return None
    return monitor_config


def _monitor_defaults() -> dict[str, int]:
    """``OPTIONS["SENTRY_MONITOR_DEFAULTS"]``, empty when invalid."""
    try:
        return resolve_sentry_monitor_defaults()
    except ImproperlyConfiguredDbos:
        # @cron calls this while the task module is imported: raising would break that
        # import, and with it every manage.py command, check included, so the error
        # would never be reported clearly. The defaults are left out instead: the check
        # django_dbos.E001 reports the option, and the worker refuses to start, so no
        # check-in is ever sent with this incomplete config.
        return {}


@contextlib.contextmanager
def monitor_cron_execution(slug: str | None, monitor_config: SentryMonitorConfig | None) -> Iterator[None]:
    """Report one scheduled execution of a cron task as a Sentry cron check-in.

    Decided at execution time: Sentry is looked up when the schedule fires,
    in the worker, so it does not matter when or in which process the SDK was
    initialized. A no-op without a monitor config or without an active
    Sentry client. Only scheduled firings go through here — an ad-hoc
    ``task.enqueue()`` of the same task is not a cron execution.

    Args:
        slug: The task's monitor slug (see ``resolve_monitor_slug``);
            ``None`` sends nothing.
        monitor_config: The resolved monitor config (see
            ``resolve_monitor_config``); ``None`` sends nothing.

    Yields:
        Nothing: the execution runs in the ``with`` block, an exception
        raised there being reported as a failed check-in.
    """
    if slug is None or monitor_config is None or not is_sentry_enabled():
        yield
        return

    import sentry_sdk.crons

    with sentry_sdk.crons.monitor(slug, monitor_config=monitor_config):
        yield
