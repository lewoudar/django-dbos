"""Unit tests for the Sentry cron monitor integration."""

from typing import ClassVar

import pytest

from django_dbos import sentry
from django_dbos.exceptions import ImproperlyConfiguredDbos
from django_dbos.sentry import crontab_to_monitor_config, monitor_slug
from tests.helpers import MemoryTransport, make_dbos_task, set_dbos_options

SLUG = 'tests-helpers-noop'


class TestMonitorSlug:
    @pytest.mark.parametrize(
        ('crontab_task_name', 'expected'),
        [
            pytest.param('cleanup', 'cleanup', id='simple'),
            pytest.param('myapp.tasks.cleanup', 'myapp-tasks-cleanup', id='dots-become-dashes'),
        ],
    )
    def test_slug(self, crontab_task_name, expected):
        assert monitor_slug(crontab_task_name) == expected

    def test_sanitizes_and_truncates(self):
        slug = monitor_slug('Weird Task!!' + 'x' * 100)
        assert len(slug) <= 50
        assert all(c in 'abcdefghijklmnopqrstuvwxyz0123456789-_' for c in slug)

    def test_long_paths_keep_the_function_name(self):
        slug = monitor_slug('myproject.apps.notifications.digests.tasks.send_weekly_digest_to_active_users')
        assert len(slug) == 50
        assert slug.endswith('send_weekly_digest_to_active_users')
        assert not slug.startswith('-')


class TestResolveMonitorSlug:
    def test_derived_from_the_module_path_by_default(self):
        assert sentry.resolve_monitor_slug(make_dbos_task()) == 'tests-helpers-noop'

    @pytest.mark.parametrize('slug', ['purge_old_tasks', 'a', 'x' * 50, 'nightly-export-2'])
    def test_valid_slug_is_used(self, slug):
        assert sentry.resolve_monitor_slug(make_dbos_task(), slug) == slug

    @pytest.mark.parametrize(
        'slug',
        [
            pytest.param('', id='empty'),
            pytest.param('x' * 51, id='too-long'),
            pytest.param('Purge', id='uppercase'),
            pytest.param('purge old', id='space'),
            pytest.param('purge.old', id='dot'),
            pytest.param(42, id='not-a-string'),
        ],
    )
    def test_invalid_slug_raises(self, slug):
        with pytest.raises(ImproperlyConfiguredDbos) as excinfo:
            sentry.resolve_monitor_slug(make_dbos_task(), slug)
        assert str(excinfo.value) == (
            f"Invalid sentry_monitor_slug {slug!r} for 'tests.helpers.noop': use 1 to 50 "
            "lowercase letters, digits, '-' or '_'."
        )

    def test_module_path_without_slug_raises(self, mocker):
        task = mocker.Mock(module_path='é.à')
        with pytest.raises(ImproperlyConfiguredDbos) as excinfo:
            sentry.resolve_monitor_slug(task)
        assert str(excinfo.value) == (
            "No Sentry monitor slug can be derived from the module path 'é.à': pass sentry_monitor_slug "
            'to @cron, or sentry_monitor_config=None to leave the task unmonitored.'
        )


class TestCrontabToMonitorConfig:
    @pytest.mark.parametrize(
        ('crontab', 'expected'),
        [
            pytest.param('*/5 * * * *', '*/5 * * * *', id='five-fields'),
            pytest.param('0 0 5 * * *', '0 5 * * *', id='six-fields-with-zero-seconds'),
            pytest.param('30 0 3 * * *', '0 3 * * *', id='six-fields-with-single-second'),
            pytest.param('00 */5 * * * *', '*/5 * * * *', id='six-fields-with-padded-zero-seconds'),
            pytest.param('*/30 * * * * *', None, id='sub-minute-step'),
            pytest.param('* * * * * *', None, id='sub-minute-wildcard'),
            pytest.param('0,30 * * * * *', None, id='sub-minute-list'),
            pytest.param('0-10 * * * * *', None, id='sub-minute-range'),
            pytest.param('* * *', None, id='invalid-field-count'),
        ],
    )
    def test_monitor_config(self, settings, crontab, expected):
        settings.TIME_ZONE = 'UTC'
        config = crontab_to_monitor_config(crontab)
        if expected is None:
            assert config is None
        else:
            assert config == {'schedule': {'type': 'crontab', 'value': expected}, 'timezone': 'UTC'}


class TestResolveMonitorConfig:
    def test_derived_from_crontab_by_default(self, settings):
        settings.TIME_ZONE = 'UTC'
        config = sentry.resolve_monitor_config(make_dbos_task(), '*/5 * * * *')
        assert config == {'schedule': {'type': 'crontab', 'value': '*/5 * * * *'}, 'timezone': 'UTC'}

    def test_derived_config_receives_the_defaults(self, settings):
        settings.TIME_ZONE = 'UTC'
        set_dbos_options(settings, {'SENTRY_MONITOR_DEFAULTS': {'checkin_margin': 5, 'recovery_threshold': 2}})
        config = sentry.resolve_monitor_config(make_dbos_task(), '0 0 * * *')
        assert config == {
            'schedule': {'type': 'crontab', 'value': '0 0 * * *'},
            'timezone': 'UTC',
            'checkin_margin': 5,
            'recovery_threshold': 2,
        }

    def test_invalid_defaults_are_left_out_without_raising(self, settings):
        # The task module must still import: django_dbos.E001 reports the option.
        settings.TIME_ZONE = 'UTC'
        set_dbos_options(settings, {'SENTRY_MONITOR_DEFAULTS': {'checkin_margin': 0}})
        config = sentry.resolve_monitor_config(make_dbos_task(), '0 0 * * *')
        assert config == {'schedule': {'type': 'crontab', 'value': '0 0 * * *'}, 'timezone': 'UTC'}

    def test_task_config_overrides_the_defaults_key_by_key(self, settings):
        settings.TIME_ZONE = 'UTC'
        set_dbos_options(settings, {'SENTRY_MONITOR_DEFAULTS': {'checkin_margin': 5, 'recovery_threshold': 2}})
        config = sentry.resolve_monitor_config(
            make_dbos_task(), '0 0 * * *', sentry_monitor_config={'checkin_margin': 60, 'max_runtime': 10}
        )
        assert config == {
            'schedule': {'type': 'crontab', 'value': '0 0 * * *'},
            'timezone': 'UTC',
            'checkin_margin': 60,
            'recovery_threshold': 2,
            'max_runtime': 10,
        }

    def test_task_config_overrides_the_derived_schedule(self, settings):
        settings.TIME_ZONE = 'UTC'
        custom = {'schedule': {'type': 'interval', 'value': 1, 'unit': 'hour'}, 'timezone': 'Europe/Paris'}
        config = sentry.resolve_monitor_config(make_dbos_task(), '0 * * * *', sentry_monitor_config=custom)
        assert config == custom

    def test_empty_config_does_not_receive_the_defaults(self, settings):
        set_dbos_options(settings, {'SENTRY_MONITOR_DEFAULTS': {'checkin_margin': 5}})
        empty = {}
        assert sentry.resolve_monitor_config(make_dbos_task(), '0 0 * * *', sentry_monitor_config=empty) is empty

    def test_unrepresentable_crontab_ignores_the_defaults(self, settings):
        set_dbos_options(settings, {'SENTRY_MONITOR_DEFAULTS': {'checkin_margin': 5}})
        assert sentry.resolve_monitor_config(make_dbos_task(), '*/30 * * * * *') is None

    def test_unrepresentable_crontab_without_task_schedule_is_not_monitored(self):
        config = sentry.resolve_monitor_config(
            make_dbos_task(), '*/30 * * * * *', sentry_monitor_config={'checkin_margin': 5}
        )
        assert config is None

    def test_unrepresentable_crontab_monitored_with_the_task_schedule(self):
        schedule = {'type': 'interval', 'value': 1, 'unit': 'minute'}
        config = sentry.resolve_monitor_config(
            make_dbos_task(), '*/30 * * * * *', sentry_monitor_config={'schedule': schedule}
        )
        assert config == {'schedule': schedule}

    def test_explicit_none_disables_monitoring(self):
        assert sentry.resolve_monitor_config(make_dbos_task(), '*/5 * * * *', sentry_monitor_config=None) is None

    def test_unrepresentable_crontab_is_not_monitored(self):
        assert sentry.resolve_monitor_config(make_dbos_task(), '*/30 * * * * *') is None  # sub-minute

    def test_empty_config_is_passed_through(self):
        # {} sends check-ins without configuration, for a monitor managed in the Sentry UI.
        empty = {}
        assert sentry.resolve_monitor_config(make_dbos_task(), '*/5 * * * *', sentry_monitor_config=empty) is empty


class TestMonitorCronExecution:
    CONFIG: ClassVar[dict] = {'schedule': {'type': 'crontab', 'value': '*/5 * * * *'}, 'timezone': 'UTC'}

    def test_noop_without_sentry(self, mocker):
        mocker.patch.object(sentry, 'is_sentry_enabled', return_value=False)
        monitor = mocker.patch('sentry_sdk.crons.monitor')
        with sentry.monitor_cron_execution(SLUG, self.CONFIG):
            pass
        monitor.assert_not_called()

    def test_noop_without_slug(self, mocker):
        mocker.patch.object(sentry, 'is_sentry_enabled', return_value=True)
        monitor = mocker.patch('sentry_sdk.crons.monitor')
        with sentry.monitor_cron_execution(None, self.CONFIG):
            pass
        monitor.assert_not_called()

    def test_noop_without_monitor_config(self, mocker):
        mocker.patch.object(sentry, 'is_sentry_enabled', return_value=True)
        monitor = mocker.patch('sentry_sdk.crons.monitor')
        with sentry.monitor_cron_execution(SLUG, None):
            pass
        monitor.assert_not_called()

    def test_sends_check_ins_with_active_sentry(self):
        sentry_sdk = pytest.importorskip('sentry_sdk')

        transport = MemoryTransport()
        sentry_sdk.init(transport=transport)
        try:
            with sentry.monitor_cron_execution(SLUG, self.CONFIG):
                pass
            sentry_sdk.get_client().flush()
        finally:
            sentry_sdk.get_client().close()
            # A closed client still reports itself active: restore a non-recording one.
            sentry_sdk.get_global_scope().set_client(None)

        check_ins = [item.payload.json for envelope in transport.envelopes for item in envelope.items]
        assert [(check_in['monitor_slug'], check_in['status']) for check_in in check_ins] == [
            ('tests-helpers-noop', 'in_progress'),
            ('tests-helpers-noop', 'ok'),
        ]
        assert all(check_in['monitor_config'] == self.CONFIG for check_in in check_ins)
        assert not sentry.is_sentry_enabled()

    def test_decided_at_execution_time_not_at_import(self, mocker):
        # Sentry initialized after the task module was imported still monitors.
        enabled = mocker.patch.object(sentry, 'is_sentry_enabled', return_value=False)
        monitor = mocker.patch('sentry_sdk.crons.monitor')
        with sentry.monitor_cron_execution(SLUG, self.CONFIG):
            pass
        monitor.assert_not_called()

        enabled.return_value = True
        with sentry.monitor_cron_execution(SLUG, self.CONFIG):
            pass
        monitor.assert_called_once_with('tests-helpers-noop', monitor_config=self.CONFIG)

    def test_is_sentry_enabled_without_sdk(self, mocker):
        # A missing module import raises ImportError: sys.modules[...] = None.
        mocker.patch.dict('sys.modules', {'sentry_sdk': None})
        assert sentry.is_sentry_enabled() is False

    def test_is_sentry_enabled_swallows_client_errors(self, mocker):
        sentry_sdk = pytest.importorskip('sentry_sdk')
        mocker.patch.object(sentry_sdk, 'get_client', side_effect=RuntimeError('boom'))
        assert sentry.is_sentry_enabled() is False


class TestCronDecoratorLeavesTheTaskAlone:
    def test_task_function_is_not_wrapped(self, mocker):
        # The monitor lives in the scheduled parent workflow, not on the task
        # function: an ad-hoc enqueue of a cron task is not a cron execution.
        import django_dbos.scheduling as cron_module

        mocker.patch.object(sentry, 'is_sentry_enabled', return_value=True)
        task = make_dbos_task()
        assert cron_module.cron('*/5 * * * *')(task) is task
        assert cron_module._registry[task.module_path].monitor_config == {
            'schedule': {'type': 'crontab', 'value': '*/5 * * * *'},
            'timezone': 'UTC',
        }
