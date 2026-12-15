"""``Task.execute_remotely`` when the server does not accept the job for the queue: one clear message with the server's
reason, no traceback, a non-zero exit, and never the claim that the job is running remotely."""

import logging
from types import SimpleNamespace

import pytest

from cairnml import task as task_module
from cairnml.backend_interface.session import SendError
from cairnml.task import Task

REASON = "the GitHub App A is not installed on acme/proj"


class Left(BaseException):
    """What ``leave_process`` does to the real process: nothing after it runs."""


class FakeTask(Task):
    """A main task that talks to no server: only the calls ``execute_remotely`` makes are replaced."""

    id = "t1"
    status = "created"
    data = None

    def __new__(cls, *args, **kwargs):
        return object.__new__(cls)

    def __init__(self, failed_message=REASON):
        self.marked_failed = []
        self.failed_message = failed_message

    def is_main_task(self):
        return True

    def mark_stopped(self, *a, **k):
        pass

    def mark_failed(self, **kwargs):
        self.marked_failed.append(kwargs)

    def _find_queue_or_fail(self, queue_name):
        return "queue-id"

    def get_output_log_web_page(self):
        return "http://stub/log"

    def reload(self):
        self.data = SimpleNamespace(status="failed", status_reason="access refused", status_message=self.failed_message)


@pytest.fixture
def run(monkeypatch):
    """Run ``execute_remotely`` against an enqueue that ``enqueue`` decides; returns (exit status or None, messages)."""
    exits = []
    monkeypatch.setattr(task_module, "running_remotely", lambda: False)

    def leave(status=0):
        exits.append(status)
        raise Left()

    monkeypatch.setattr(task_module, "leave_process", leave)
    monkeypatch.setattr(task_module._progress, "hand_over", lambda: None)
    lines = []

    class Collect(logging.Handler):
        def emit(self, record):
            lines.append(f"{record.levelname}: {record.getMessage()}")

    logger = logging.getLogger("test-execute-remotely")
    logger.handlers[:] = [Collect()]
    logger.propagate = False
    monkeypatch.setattr(task_module.LoggerRoot, "get_base_logger", classmethod(lambda cls, *a, **k: logger))

    def go(enqueue, **kwargs):
        monkeypatch.setattr(Task, "enqueue", staticmethod(enqueue))
        fake = FakeTask()
        monkeypatch.setattr(Task, "clone", classmethod(lambda cls, *a, **k: fake))
        lines.clear()
        exits.clear()
        error = None
        try:
            fake.execute_remotely(queue_name="q", **{"clone": False, **kwargs})
        except Left:
            pass
        except Exception as ex:
            error = ex
        return SimpleNamespace(exits=list(exits), text="\n".join(lines), task=fake, error=error)

    return go


def refused(*a, **k):
    meta = SimpleNamespace(result_msg=f"Validation error ({REASON})")
    raise SendError(SimpleNamespace(meta=meta), "Action failed <400/12: tasks.enqueue>")


def failed_not_queued(*a, **k):
    return SimpleNamespace(queued=0, updated=0)


def accepted(*a, **k):
    return SimpleNamespace(queued=1, updated=1)


def test_a_refused_enqueue_prints_the_servers_reason_and_exits_non_zero_without_a_traceback(run):
    seen = run(refused)
    assert seen.error is None and seen.exits == [1]
    assert REASON in seen.text and "http://stub/log" in seen.text
    assert "Traceback" not in seen.text and "SendError" not in seen.text
    assert "Switching to remote execution" not in seen.text and "continuing execution remotely" not in seen.text
    assert seen.task.marked_failed, "the run that could not be enqueued must not stay aborted"


def test_a_task_the_server_lists_failed_prints_its_status_message_and_exits_non_zero(run):
    seen = run(failed_not_queued)
    assert seen.error is None and seen.exits == [1]
    assert REASON in seen.text and "http://stub/log" in seen.text
    assert "Switching to remote execution" not in seen.text and "continuing execution remotely" not in seen.text


def test_an_accepted_job_says_it_continues_remotely_and_exits_zero(run):
    seen = run(accepted)
    assert seen.error is None and seen.exits == [0]
    assert "Switching to remote execution" in seen.text and "continuing execution remotely" in seen.text


def test_a_caller_that_does_not_exit_gets_the_reason_in_an_exception(run):
    seen = run(failed_not_queued, clone=True, exit_process=False)
    assert isinstance(seen.error, RuntimeError) and REASON in str(seen.error)
    assert seen.exits == []
    seen = run(refused, clone=True, exit_process=False)
    assert isinstance(seen.error, SendError)


def test_a_cloned_run_that_is_refused_exits_with_the_reason_too(run):
    seen = run(refused, clone=True)
    assert seen.error is None and seen.exits == [1]
    assert REASON in seen.text and "Switching to remote execution" not in seen.text
    seen = run(failed_not_queued, clone=True)
    assert seen.error is None and seen.exits == [1] and REASON in seen.text
