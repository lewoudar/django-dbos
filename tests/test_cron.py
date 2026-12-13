"""Tests for the @cron decorator and DBOS schedule creation."""

from __future__ import annotations

import importlib
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from dbos import DBOS

import django_dbos.scheduling as cron_module
from django_dbos.exceptions import ImproperlyConfiguredDbos
from django_dbos.scheduling import _register_scheduled_workflow, normalize_crontab, schedule_name_for_task
from django_dbos.workflow_names import workflow_name_for_task
from tests.tasks import async_cron_body, cron_task, durable_context_task


@pytest.fixture(autouse=True)
def _clean_cron_registry():
    saved = dict(cron_module._registry)
    cron_module._registry.clear()
    yield
    cron_module._registry.clear()
    cron_module._registry.update(saved)


class TestNormalizeCrontab:
    @pytest.mark.parametrize(
        ('crontab', 'expected'),
        [
            pytest.param('*/5 * * * *', '0 */5 * * * *', id='five-fields-get-zero-seconds'),
            pytest.param('0 */5 * * * *', '0 */5 * * * *', id='six-fields-unchanged'),
            pytest.param('30 4 1,15 * *', '0 30 4 1,15 * *', id='five-fields-with-dom-list'),
        ],
    )
    def test_normalized(self, crontab, expected):
        assert normalize_crontab(crontab) == expected

    def test_invalid_field_count(self):
        with pytest.raises(ImproperlyConfiguredDbos, match=r"^Invalid crontab '\* \* \*': expected 5 fields"):
            normalize_crontab('* * *')


class TestCronDecorator:
    @pytest.mark.parametrize(
        ('crontab', 'message'),
        [
            pytest.param(
                'not a crontab', r"^Invalid crontab 'not a crontab': expected 5 fields", id='wrong-field-count'
            ),
            pytest.param('99 * * * *', r"^Invalid crontab '99 \* \* \* \*'\.$", id='out-of-range-minute'),
        ],
    )
    def test_invalid_crontab_rejected(self, crontab, message):
        with pytest.raises(ImproperlyConfiguredDbos, match=message):
            cron_module.cron(crontab)

    def test_parameters_with_defaults_are_allowed(self):
        def func(retries: int = 3, *args: object, verbose: bool = False, **kwargs: object) -> None: ...

        cron_module._validate_cron_task(SimpleNamespace(func=func, takes_context=False, name='defaults'))

    def test_required_args_rejected_at_decoration(self):
        with pytest.raises(
            ImproperlyConfiguredDbos,
            match=r"^Task 'cron_task_with_args' scheduled with @cron must not require arguments \(found required "
            r"parameter 'user_id'\)\.$",
        ):
            importlib.import_module('tests.tasks_invalid_cron')

    def test_valid_cron_task_registers(self):
        # The registry is cleared between tests; re-apply the decorator to a
        # module-level task.
        cron_module.cron('*/5 * * * *')(cron_task)

        assert cron_task.module_path in cron_module._registry
        registration = cron_module._registry[cron_task.module_path]
        assert registration.crontab == '0 */5 * * * *'
        assert schedule_name_for_task(cron_task) == (f'django_dbos.schedules.{cron_task.module_path}')

    def test_context_and_durable_operations_task_registers(self):
        # takes_context's injected first arg is skipped regardless of
        # durable_operations; the function otherwise takes no arguments.
        cron_module.cron('*/5 * * * *')(durable_context_task)

        assert durable_context_task.module_path in cron_module._registry


class TestSentryMonitorSlug:
    def test_derived_slug_by_default(self):
        cron_module.cron('*/5 * * * *')(cron_task)
        assert cron_module._registry[cron_task.module_path].monitor_slug == 'tests-tasks-cron_task'

    def test_given_slug_is_registered(self):
        cron_module.cron('*/5 * * * *', sentry_monitor_slug='purge_old_tasks')(cron_task)
        assert cron_module._registry[cron_task.module_path].monitor_slug == 'purge_old_tasks'

    def test_unmonitored_task_has_no_slug(self):
        cron_module.cron('*/30 * * * * *')(cron_task)  # sub-minute: no monitor representation
        assert cron_module._registry[cron_task.module_path].monitor_slug is None

    def test_invalid_slug_raises_at_decoration(self):
        with pytest.raises(ImproperlyConfiguredDbos, match='Invalid sentry_monitor_slug'):
            cron_module.cron('*/5 * * * *', sentry_monitor_slug='Not Valid')(cron_task)

    def test_slug_with_monitoring_disabled_raises(self):
        with pytest.raises(
            ImproperlyConfiguredDbos,
            match=r'^sentry_monitor_slug has no effect with sentry_monitor_config=None \(the task is not monitored\)\.$',
        ):
            cron_module.cron('*/5 * * * *', sentry_monitor_config=None, sentry_monitor_slug='cleanup')

    def test_slug_taken_by_another_task_raises(self):
        cron_module.cron('*/5 * * * *', sentry_monitor_slug='cleanup')(cron_task)
        with pytest.raises(ImproperlyConfiguredDbos) as excinfo:
            cron_module.cron('0 * * * *', sentry_monitor_slug='cleanup')(durable_context_task)
        assert str(excinfo.value) == (
            f'Cron tasks {cron_task.module_path!r} and {durable_context_task.module_path!r} would check in with the '
            "same Sentry monitor slug 'cleanup': give one of them another sentry_monitor_slug."
        )

    def test_derived_slug_taken_by_another_task_raises(self):
        cron_module.cron('*/5 * * * *', sentry_monitor_slug='tests-tasks-cron_task')(durable_context_task)
        with pytest.raises(ImproperlyConfiguredDbos, match="same Sentry monitor slug 'tests-tasks-cron_task'"):
            cron_module.cron('*/5 * * * *')(cron_task)

    def test_same_slug_free_once_unmonitored(self):
        cron_module.cron('*/5 * * * *', sentry_monitor_config=None)(cron_task)
        cron_module.cron('*/5 * * * *', sentry_monitor_slug='tests-tasks-cron_task')(durable_context_task)
        assert cron_module._registry[durable_context_task.module_path].monitor_slug == 'tests-tasks-cron_task'

    def test_reimported_task_is_not_a_slug_conflict(self):
        # A module executed twice (importlib.reload, a shell's autoreload) decorates the
        # same task again: its new registration replaces the old one, not a second task.
        cron_module.cron('*/5 * * * *', sentry_monitor_slug='cleanup')(cron_task)
        cron_module.cron('0 * * * *', sentry_monitor_slug='cleanup')(cron_task)
        registration = cron_module._registry[cron_task.module_path]
        assert (registration.crontab, registration.monitor_slug) == ('0 0 * * * *', 'cleanup')


def test_register_cron_workflows_registers_every_cron_task(mocker):
    register = mocker.patch.object(cron_module, '_register_scheduled_workflow')
    cron_module.cron('*/5 * * * *', sentry_monitor_config=None)(cron_task)

    cron_module.register_cron_workflows()

    register.assert_called_once_with(cron_task, None, None)


@pytest.mark.integration
class TestRegisterCronSchedules:
    @pytest.fixture
    def stale_schedule(self, dbos_environment):
        """Create the cron_task schedule with values that differ from the code, return a factory."""
        name = schedule_name_for_task(cron_task)
        scheduled_workflow = _register_scheduled_workflow(cron_task)

        def create(**overrides):
            if DBOS.get_schedule(name) is not None:  # may exist from other tests
                DBOS.delete_schedule(name)
            values = {'schedule': '0 */5 * * * *', 'cron_timezone': 'UTC', 'queue_name': 'default', **overrides}
            DBOS.create_schedule(schedule_name=name, workflow_fn=scheduled_workflow, **values)
            return name

        return create

    @pytest.mark.parametrize(
        'stale',
        [
            pytest.param({'schedule': '0 0 1 1 *'}, id='crontab'),
            pytest.param({'cron_timezone': 'Europe/Paris'}, id='timezone'),
            pytest.param({'queue_name': 'emails'}, id='queue'),
        ],
    )
    def test_recreates_a_schedule_whose_definition_changed(self, stale_schedule, stale):
        name = stale_schedule(**stale)

        cron_module.cron('*/5 * * * *')(cron_task)
        cron_module.register_cron_schedules()

        schedule = DBOS.get_schedule(name)
        assert schedule is not None
        assert schedule['schedule'] == '0 */5 * * * *'
        assert schedule['cron_timezone'] == 'UTC'
        assert schedule['queue_name'] == 'default'

    def test_leaves_an_up_to_date_schedule_alone(self, stale_schedule, mocker):
        stale_schedule()
        delete = mocker.spy(cron_module.DBOS, 'delete_schedule')

        cron_module.cron('*/5 * * * *')(cron_task)
        cron_module.register_cron_schedules()

        delete.assert_not_called()

    def test_deletes_orphan_schedules(self, stale_schedule):
        name = stale_schedule()  # cron_task is scheduled in the database...
        cron_module.register_cron_schedules()  # ...but no task carries @cron in this process

        assert DBOS.get_schedule(name) is None

    def test_ignores_schedules_of_other_applications(self, dbos_environment, mocker):
        foreign = 'someone_else.nightly'
        if DBOS.get_schedule(foreign) is None:
            DBOS.create_schedule(
                schedule_name=foreign,
                workflow_fn=_register_scheduled_workflow(cron_task),
                schedule='0 0 1 1 *',
                queue_name='default',
            )
        try:
            cron_module.register_cron_schedules()
            assert DBOS.get_schedule(foreign) is not None
        finally:
            DBOS.delete_schedule(foreign)


@pytest.mark.integration
def test_async_parent_workflow_runs_the_task_as_a_child(dbos_environment):
    # Not a real firing: the parent is started by hand, with the arguments
    # DBOS' scheduler passes it.
    parent = _register_scheduled_workflow(async_cron_body)

    handle = DBOS.start_workflow(parent, datetime.now(tz=UTC), None)

    assert handle.get_result() == 'async cron ran'
    children = DBOS.list_workflows(parent_workflow_id=handle.workflow_id, load_input=False, load_output=False)
    assert [child.name for child in children] == [workflow_name_for_task(async_cron_body)]
