from app.adapters.notifier_composite import CompositeNotifier, EventFilterNotifier
from app.domain.models import Task, TaskEvent
from app.ports.notifier import Notifier


class RecordingNotifier(Notifier):
    def __init__(self):
        self.calls = []

    def notify(self, event, task, detail=""):
        self.calls.append((event, task.id, detail))


class ExplodingNotifier(Notifier):
    def notify(self, event, task, detail=""):
        raise RuntimeError("boom")


def _task():
    return Task(hf_url="org/name", dest_path="/storage/x", repo_id="org/name")


def test_composite_isolates_failures():
    good1 = RecordingNotifier()
    good2 = RecordingNotifier()
    composite = CompositeNotifier([good1, ExplodingNotifier(), good2])
    t = _task()
    # must not raise even though middle channel explodes
    composite.notify(TaskEvent.COMPLETED, t, "done")
    assert good1.calls == [(TaskEvent.COMPLETED, t.id, "done")]
    assert good2.calls == [(TaskEvent.COMPLETED, t.id, "done")]


def test_event_filter_respects_switches():
    inner = RecordingNotifier()
    switches = {"on_completed": True, "on_started": False}
    f = EventFilterNotifier(inner, switches)
    t = _task()
    f.notify(TaskEvent.STARTED, t)       # disabled
    f.notify(TaskEvent.COMPLETED, t)     # enabled
    events = [c[0] for c in inner.calls]
    assert events == [TaskEvent.COMPLETED]


def test_event_filter_defaults():
    inner = RecordingNotifier()
    f = EventFilterNotifier(inner, {})
    t = _task()
    # defaults: STARTED off, FAILED on
    f.notify(TaskEvent.STARTED, t)
    f.notify(TaskEvent.FAILED, t)
    events = [c[0] for c in inner.calls]
    assert events == [TaskEvent.FAILED]
