## [v0.2.0] - 2026-12-13

### Breaking changes

- An explicit `sentry_monitor_config` given to `@cron` no longer replaces the monitor configuration derived from the crontab: its keys override it, so a task only gives the settings that differ (`{"checkin_margin": 60}`). `None` still disables monitoring and `{}` still sends no configuration.
- Two monitored cron tasks with the same Sentry monitor slug, or a module path from which no slug can be derived, now raise `ImproperlyConfiguredDbos` at import instead of sharing a monitor or sending check-ins Sentry rejects.

### Added

- `OPTIONS["SENTRY_MONITOR_DEFAULTS"]`: `checkin_margin`, `max_runtime`, `failure_issue_threshold` and `recovery_threshold` for every Sentry cron monitor, which a task can override. Invalid values are reported by `django_dbos.E001`.
- `@cron(..., sentry_monitor_slug=...)` to choose the Sentry monitor slug, so a monitor survives moving or renaming its task.

### Security

- Releases are published with PEP 740 attestations: PyPI shows where each file was built.

## [v0.1.0] - 2026-11-08

### Added

- `DBOSBackend`, a backend for Django's `django.tasks` framework: every task runs as a durable DBOS workflow that survives crashes and restarts, with configurable queues (concurrency, rate limits) and pluggable serializers.
- Access to DBOS durable primitives (steps, sleep, events, messages) from inside a task through `get_dbos_context()`.
- `@cron` scheduling of tasks, with optional Sentry cron monitors.
- A `dbos` management command: `dbos worker` to run tasks, `dbos migrate` to set up the system database (also applied by `manage.py migrate`), and `dbos status` for a worker-capacity report with pluggable advice.
- Admin pages, restricted to superusers, to browse, cancel, resume and fork workflows and to manage schedules.
- PostgreSQL, SQLite and CockroachDB support for the DBOS system database.
- A pytest plugin (`django-dbos[test]` extra) with `dbos_inline` and `dbos_system` fixtures, to run tasks inline or against a real system database.
