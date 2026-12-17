"""``Task.enqueue`` and the queue lookup of ``Task.execute_remotely`` in offline mode: there is no server to queue a task
on, and the user is told so, by the same error type as ``Task.create`` and before any server call or status change."""

import pytest

from cairnml import task as task_module
from cairnml.errors import UsageError
from cairnml.task import Task


class FakeTask(Task):
    """A main task that talks to no server: only the calls ``execute_remotely`` makes are replaced."""

    id = "t1"
    status = "created"
    data = None

    def __new__(cls, *args, **kwargs):
        return object.__new__(cls)

    def __init__(self):
        self.marked_failed = []

    def is_main_task(self):
        return True

    def mark_stopped(self, *a, **k):
        pass

    def mark_failed(self, **kwargs):
        self.marked_failed.append(kwargs)


@pytest.fixture
def offline(monkeypatch):
    """Offline mode, with every way to reach the server replaced by a stub that fails the test when it is called."""
    monkeypatch.setattr(Task, "is_offline", classmethod(lambda cls: True))
    monkeypatch.setattr(task_module, "running_remotely", lambda: False)
    monkeypatch.setattr(task_module._progress, "hand_over", lambda: None)

    def reached_the_server(*a, **k):
        raise AssertionError("a server call was made in offline mode")

    monkeypatch.setattr(Task, "_get_default_session", classmethod(reached_the_server))
    monkeypatch.setattr(Task, "_send", classmethod(reached_the_server))
    monkeypatch.setattr(task_module, "get_queue_id", reached_the_server)


def test_enqueue_by_queue_name_says_that_offline_mode_cannot_enqueue(offline):
    with pytest.raises(UsageError, match="offline"):
        Task.enqueue("t1", queue_name="default")


def test_enqueue_by_queue_id_says_that_offline_mode_cannot_enqueue(offline):
    with pytest.raises(UsageError, match="offline"):
        Task.enqueue("t1", queue_id="queue-id")


def test_execute_remotely_with_a_queue_says_that_offline_mode_cannot_enqueue_and_marks_nothing_failed(offline):
    task = FakeTask()
    with pytest.raises(UsageError, match="offline"):
        task.execute_remotely(queue_name="default", clone=True)
    assert task.marked_failed == []
