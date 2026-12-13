---
icon: lucide/calendar-clock
---

# Cron scheduling

Stack `@cron` on top of `@task` to run it on a schedule:

```python
from django.tasks import task
from django_dbos import cron


@cron('*/5 * * * *')  # every 5 minutes
@task
def cleanup_expired_sessions(): ...
```

The expression uses the standard 5-field crontab syntax. A 6-field form with a
leading seconds field is also accepted (DBOS supports sub-minute schedules).

Schedules are managed by DBOS, not by the Django process: the worker registers
them in the system database (idempotently, on `dbos worker` startup) and DBOS
fires them even across restarts and deployments. Each firing runs the task's
regular workflow (the one `.enqueue()` uses) as a child on the task's queue,
so scheduled and enqueued executions share a workflow name in the admin and
in `dbos status`, and every `@dbos_params` option — step retries,
`workflow_timeout`, `max_recovery_attempts` — applies to both:

```python
@cron('0 3 * * *')
@dbos_params(workflow_timeout=3600, step_retries_allowed=True)
@task
def nightly_report(): ...
```

!!! note
    Scheduled tasks must not require arguments. django-dbos validates this when
    the module loads. The context of `@task(takes_context=True)` doesn't count:
    Django injects it, so a scheduled task can still use it (see
    [Task context](tasks.md#task-context)).

There is no separate scheduler process to run: every `dbos worker` fires the
schedules. With several workers, each firing gets a deterministic ID (the
schedule name and the firing time), so it is enqueued once and executed by
exactly one of them.

The code is the source of truth for schedules: on startup the worker creates
the missing ones, re-creates those whose crontab, timezone or queue changed,
and deletes the django-dbos schedules whose task no longer carries `@cron`.
Re-creating a schedule resets a pause made from the admin.

A typical scheduled task is the purge of the workflow history: see
[Purging old workflows](deployment.md#purging-old-workflows).

## Timezone

The crontab is evaluated in Django's default timezone
([`TIME_ZONE`](https://docs.djangoproject.com/en/stable/ref/settings/#time-zone))
when `USE_TZ` is enabled, otherwise in UTC.

## Sentry monitoring

Nobody waits for the result of a scheduled task: if the workers are down or
the task keeps failing, nothing tells you. [Sentry](https://sentry.io), the
error-tracking service, closes that gap with [cron
monitors](https://docs.sentry.io/product/crons/): the worker checks in when a
scheduled execution starts and ends, and Sentry alerts you when one is
missed, fails or runs longer than expected.

django-dbos sends these check-ins once the `sentry` extra is installed:

```bash
uv add "django-dbos[sentry]"
# or
pip install "django-dbos[sentry]"
```

Scheduled tasks are then monitored automatically: the monitor is upserted by
Sentry on each check-in, so there is nothing to create in the UI. Its slug is
derived from the task's module path (`myapp.tasks.cleanup` →
`myapp-tasks-cleanup`; long paths are cut from the left to Sentry's 50
characters, keeping the function name). You can choose a slug using
`sentry_monitor_slug` (1 to 50 lowercase letters, digits, `-` or `_`):

```python
@cron('0 0 * * *', sentry_monitor_slug='nightly-cleanup')
@task
def cleanup(): ...
```

A slug of your own **survives moving or renaming the task**. A derived one
changes with the module path: the check-ins then go to a new monitor, while
the old one, left without check-ins, reports them as missed. Delete it in
Sentry, and mind your plan's monitor quota: Sentry creates a monitor over the
quota disabled, and drops its check-ins.

Two monitored cron tasks cannot share a slug, which would mix their
check-ins on one monitor: `@cron` raises `ImproperlyConfiguredDbos` at import
time, as it does for an invalid slug or for a module path made only of
non-ASCII characters, from which no slug can be derived.

Check-ins are sent by the worker around each *scheduled* firing, and whether
Sentry is active is looked up at that moment — initializing the SDK after
the task modules are imported, or only in the worker, is fine. An ad-hoc
`cleanup.enqueue()` of the same task is not a cron execution and sends no
check-in.

If a worker dies during a scheduled execution, its in-progress check-in is
never closed and Sentry reports it as timed out once the monitor's
`max_runtime` (30 minutes by default) has elapsed. DBOS then recovers the
workflow on a worker, which sends a new check-in for the resumed execution:
expect a timeout alert followed by a successful (or failed) check-in.

The monitor configuration is built in three layers, each overriding the
previous one key by key:

1. **Derived from the crontab**: the schedule and its timezone. Sentry
   crontabs have no seconds field: a single leading second (`30 0 3 * * *`)
   is dropped, the check-in arriving within Sentry's check-in margin.
   Sub-minute schedules (several firings per minute, such as
   `*/10 * * * * *`) cannot be represented as Sentry monitors and are not
   monitored, unless the task gives its own `schedule`.
2. **Project defaults**: the `SENTRY_MONITOR_DEFAULTS` option.
3. **The task's own settings**: the `sentry_monitor_config` of `@cron`.

Without the last two, Sentry applies its own defaults to the rest: a
check-in more than one minute late counts as missed, and a deployment that
restarts the workers at the scheduled time is enough to trigger a false
alert. Give every monitor some tolerance with `SENTRY_MONITOR_DEFAULTS`:

```python
TASKS = {
    'default': {
        'BACKEND': 'django_dbos.backends.DBOSBackend',
        'OPTIONS': {
            'SENTRY_MONITOR_DEFAULTS': {
                'checkin_margin': 5,  # minutes a check-in may be late
                'failure_issue_threshold': 1,  # consecutive failed check-ins before an issue
                'recovery_threshold': 1,  # consecutive good check-ins to resolve it
            },
        },
    },
}
```

Its keys are `checkin_margin`, `max_runtime` (both in minutes),
`failure_issue_threshold` and `recovery_threshold`, all positive integers;
`manage.py check` reports any other key or value (`django_dbos.E001`). Keep
the margin shorter than the interval between two firings, or a missed
check-in cannot be told apart from the next one.

A task overrides only what differs, the rest coming from the crontab and the
defaults:

```python
@cron('0 0 * * *', sentry_monitor_config={'checkin_margin': 2 * 60, 'max_runtime': 2 * 60})  # minutes
@task
def nightly_export(): ...


@cron('*/5 * * * *', sentry_monitor_config=None)  # not monitored
@task
def poll(): ...
```

Since the configuration is sent with every check-in, the code stays the
source of truth: a value changed in the Sentry UI may be overwritten.

To manage the monitor yourself in the Sentry UI, pass
`sentry_monitor_config={}`: check-ins are then sent without any
configuration, so Sentry neither creates the monitor nor overwrites its
schedule — the check-ins attach to the monitor of the same slug.

Without `sentry-sdk` installed, everything is a no-op.

See [`examples/cron_report`](https://github.com/lewoudar/django-dbos/tree/main/examples/cron_report)
for a runnable project built around `@cron`.
