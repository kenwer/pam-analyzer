"""Activities: what the prompts list and what the tab lock follows."""

from pam_analyzer.app.services import Services
from pam_analyzer.runtime import TaskScope


def test_a_second_exclusive_activity_is_refused_whatever_its_scope(services: Services) -> None:
    tasks = services.tasks
    run = tasks.begin_activity("analysis", scope=TaskScope.PROJECT, exclusive=True)
    assert run is not None

    assert tasks.begin_activity("update", scope=TaskScope.APP, exclusive=True) is None
    install = tasks.begin_activity("model install", scope=TaskScope.APP, exclusive=False)
    assert install is not None

    run.end()
    assert tasks.begin_activity("SD-card watcher", scope=TaskScope.PROJECT, exclusive=True) is not None


def test_exclusive_activity_follows_begin_and_end(qtbot, services: Services) -> None:
    tasks = services.tasks
    assert tasks.exclusive_activity == ""
    with qtbot.waitSignal(tasks.activitiesChanged):
        run = tasks.begin_activity("analysis", scope=TaskScope.PROJECT, exclusive=True)
    assert run is not None
    assert tasks.exclusive_activity == "analysis"
    assert tasks.property("exclusive_activity") == "analysis"

    with qtbot.waitSignal(tasks.activitiesChanged):
        run.end()
    assert tasks.exclusive_activity == ""


def test_end_is_idempotent(services: Services) -> None:
    tasks = services.tasks
    changes: list[None] = []
    tasks.activitiesChanged.connect(lambda: changes.append(None))
    install = tasks.begin_activity("model install", scope=TaskScope.APP, exclusive=False)
    assert install is not None
    other = tasks.begin_activity("other install", scope=TaskScope.APP, exclusive=False)

    install.end()
    install.end()

    assert len(changes) == 3
    assert tasks.activity_labels() == ("other install",)
    assert other is not None
    other.end()


def test_activity_labels_filter_by_scope_in_begin_order(services: Services) -> None:
    tasks = services.tasks
    tasks.begin_activity("model install", scope=TaskScope.APP, exclusive=False)
    tasks.begin_activity("analysis", scope=TaskScope.PROJECT, exclusive=True)
    tasks.begin_activity("other install", scope=TaskScope.APP, exclusive=False)

    assert tasks.activity_labels() == ("model install", "analysis", "other install")
    assert tasks.activity_labels(TaskScope.PROJECT) == ("analysis",)
    assert tasks.activity_labels(TaskScope.APP) == ("model install", "other install")


def test_a_draining_scope_refuses_activities_until_resume(services: Services) -> None:
    tasks = services.tasks
    tasks.drain(TaskScope.PROJECT)
    assert tasks.begin_activity("analysis", scope=TaskScope.PROJECT, exclusive=True) is None
    assert tasks.begin_activity("model install", scope=TaskScope.APP, exclusive=False) is not None
    tasks.resume(TaskScope.PROJECT)
    assert tasks.begin_activity("analysis", scope=TaskScope.PROJECT, exclusive=True) is not None


def test_notifier_emits_what_services_post(qtbot, services: Services) -> None:
    with qtbot.waitSignal(services.notifier.message) as message:
        services.notifier.post_message("Opened alpha")
    assert message.args == ["Opened alpha"]
    with qtbot.waitSignal(services.notifier.info) as info:
        services.notifier.post_info("Run", "No campaigns to run.")
    assert info.args == ["Run", "No campaigns to run."]
    with qtbot.waitSignal(services.notifier.error) as error:
        services.notifier.post_error("Save failed", "disk full")
    assert error.args == ["Save failed", "disk full"]
