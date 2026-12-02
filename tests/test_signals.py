import asyncio
import gc
import threading
import weakref

import pytest

import flask
from flask.globals import app_ctx


def _active_g():
    """Describe the currently active ``g`` (and request), if any.

    Returns ``None`` when no app context is pushed, otherwise a tuple of the
    ``g`` object's id, a copy of its data, and the current request path (or
    ``None`` outside a request). Listeners use this to assert which context
    they can actually observe, rather than what Flask did internally.
    """
    if not flask.has_app_context():
        return None

    g = flask.g._get_current_object()
    path = flask.request.path if flask.has_request_context() else None
    return id(g), dict(vars(g)), path


def _record(events, name):
    """Make a listener that appends ``(name, _active_g(), extra)`` to events."""

    def listener(sender, **extra):
        events.append((name, _active_g(), extra))

    return listener


def _connect(events, app, *names):
    """Connect one recording listener per signal name, returning them so they
    can be disconnected with the same receiver object."""
    listeners = []

    for name in names:
        signal = getattr(flask, name)
        listener = _record(events, name)
        signal.connect(listener, app, weak=False)
        listeners.append((name, signal, listener))

    return listeners


def _disconnect(app, listeners):
    for _name, signal, listener in listeners:
        signal.disconnect(listener, app)


def _snapshots(events, name):
    return [snapshot for event_name, snapshot, _ in events if event_name == name]


def test_signal_listeners_observe_request_g_in_lifecycle_order(app):
    """Each lifecycle signal can see the request's own ``g``.

    The request context is pushed before ``appcontext_pushed`` is sent,
    so the listener can put data on ``g`` for the view. ``appcontext_popped``
    is sent after the context is reset, so it must not see that context.
    """
    events = []
    names = [
        "appcontext_pushed",
        "request_started",
        "request_finished",
        "request_tearing_down",
        "appcontext_tearing_down",
        "appcontext_popped",
    ]
    listeners = _connect(events, app, *names)

    @app.get("/")
    def index():
        flask.g.marker = "view"
        return "ok"

    try:
        rv = app.test_client().get("/")
        assert rv.status_code == 200
        assert rv.text == "ok"
    finally:
        _disconnect(app, listeners)

    assert not flask.has_app_context()
    assert not flask.has_request_context()

    assert [event_name for event_name, _, _ in events] == names

    snapshots = {event_name: snapshot for event_name, snapshot, _ in events}
    pushed_id, pushed_data, pushed_path = snapshots["appcontext_pushed"]
    assert pushed_data == {}
    assert pushed_path == "/"

    # Every signal sent while the request context is active sees that same
    # ``g`` object and request, regardless of who else is listening.
    for name in names[1:-1]:
        assert snapshots[name] is not None
        assert snapshots[name][0] == pushed_id
        assert snapshots[name][2] == "/"

    # Data appears only once the view (and its before handlers) have run.
    assert snapshots["request_started"][1] == {}
    assert snapshots["request_finished"][1] == {"marker": "view"}
    assert snapshots["request_tearing_down"][1] == {"marker": "view"}
    assert snapshots["appcontext_tearing_down"][1] == {"marker": "view"}

    # Popped is sent after the context is reset, so nothing is visible.
    assert snapshots["appcontext_popped"] is None


def test_appcontext_pushed_listener_can_populate_g(app):
    """The pushed listener writes to the ``g`` that the request will use."""

    def set_user(sender, **extra):
        flask.g.user = "from-signal"

    ctx = app.app_context()
    flask.appcontext_pushed.connect(set_user, app, weak=False)

    try:
        ctx.push()
        assert flask.g.user == "from-signal"
        assert flask.current_app._get_current_object() is app
    finally:
        flask.appcontext_pushed.disconnect(set_user, app)

        if flask.has_app_context():
            ctx.pop()
    assert not flask.has_app_context()


def test_nested_test_request_context_signals_see_own_g(app):
    """A nested ``test_request_context`` reports its own ``g`` to listeners,
    and popping it restores the outer ``g`` without exposing the inner one."""
    events = []
    listeners = _connect(
        events,
        app,
        "appcontext_pushed",
        "request_started",
        "request_finished",
        "appcontext_popped",
    )

    @app.get("/inner")
    def inner():
        flask.g.marker = "inner-view"
        return "inner"

    outer = app.test_request_context("/outer")
    inner_ctx = app.test_request_context("/inner")

    try:
        with outer:
            outer_g = flask.g._get_current_object()
            outer_g_id = id(outer_g)
            flask.g.marker = "outer"

            with inner_ctx:
                inner_g = flask.g._get_current_object()
                inner_g_id = id(inner_g)
                assert inner_g_id != outer_g_id

                rv = app.full_dispatch_request(inner_ctx)
                assert rv.status_code == 200
                assert rv.get_data(as_text=True) == "inner"

                # Dispatching the inner context did not switch ``g``.
                assert flask.g._get_current_object() is inner_g
                assert flask.g.marker == "inner-view"

            # Popping the inner context restored the outer context.
            assert flask.g._get_current_object() is outer_g
            assert flask.g.marker == "outer"

        assert not flask.has_app_context()
    finally:
        _disconnect(app, listeners)

    # Two contexts were pushed, in order, each with a fresh empty ``g``.
    pushed = _snapshots(events, "appcontext_pushed")
    assert len(pushed) == 2
    assert pushed[0][0] == outer_g_id
    assert pushed[0][1] == {}
    assert pushed[0][2] == "/outer"
    assert pushed[1][0] == inner_g_id
    assert pushed[1][1] == {}
    assert pushed[1][2] == "/inner"

    # Request signals sent while dispatching the inner context see inner ``g``.
    inside = _snapshots(events, "request_started") + _snapshots(
        events, "request_finished"
    )
    assert len(inside) == 2

    for snapshot in inside:
        assert snapshot[0] == inner_g_id
        assert snapshot[2] == "/inner"

    # Started runs before the view sets its marker; finished sees it.
    assert [snapshot[1] for snapshot in inside] == [{}, {"marker": "inner-view"}]

    # The inner pop is observed from the restored outer context, not from the
    # context being popped.
    pops = _snapshots(events, "appcontext_popped")
    assert len(pops) == 2
    assert pops[0] is not None
    assert pops[0][0] == outer_g_id
    assert pops[0][1] == {"marker": "outer"}
    assert pops[0][2] == "/outer"

    # The final pop has no context left to observe.
    assert pops[1] is None


def test_nested_context_exception_teardown_sees_own_g(app):
    """An exception in a nested context goes to that context's teardown
    listeners with its own ``g``; the outer context stays untouched."""
    events = []
    listeners = _connect(
        events,
        app,
        "request_tearing_down",
        "appcontext_tearing_down",
        "appcontext_popped",
    )

    outer = app.test_request_context("/outer")
    inner_ctx = app.test_request_context("/inner")

    try:
        with outer:
            outer_g_id = id(flask.g._get_current_object())
            flask.g.marker = "outer"

            try:
                with inner_ctx:
                    inner_g_id = id(flask.g._get_current_object())
                    assert inner_g_id != outer_g_id
                    flask.g.marker = "inner"
                    raise ValueError("inner failure")
            except ValueError as e:
                failure = e

            assert failure.args == ("inner failure",)
            assert id(flask.g._get_current_object()) == outer_g_id
            assert flask.g.marker == "outer"

        assert not flask.has_app_context()
    finally:
        _disconnect(app, listeners)

    teardowns = [
        (event_name, snapshot)
        for event_name, snapshot, _ in events
        if event_name in ("request_tearing_down", "appcontext_tearing_down")
    ]
    assert len(teardowns) == 4

    # The inner failure ran both teardown signals while its ``g`` was active.
    inner_events, outer_events = teardowns[:2], teardowns[2:]
    assert [name for name, _ in inner_events] == [
        "request_tearing_down",
        "appcontext_tearing_down",
    ]

    for _name, snapshot in inner_events:
        assert snapshot[0] == inner_g_id
        assert snapshot[1] == {"marker": "inner"}
        assert snapshot[2] == "/inner"

    # Then the outer context tears down normally with the outer ``g``.
    assert [name for name, _ in outer_events] == [
        "request_tearing_down",
        "appcontext_tearing_down",
    ]

    for _name, snapshot in outer_events:
        assert snapshot[0] == outer_g_id
        assert snapshot[1] == {"marker": "outer"}
        assert snapshot[2] == "/outer"

    # Only the inner teardown receives the failure.
    exc_values = [
        extra["exc"]
        for event_name, _, extra in events
        if event_name == "request_tearing_down"
    ]
    assert len(exc_values) == 2
    assert exc_values[0] is failure
    assert exc_values[1] is None

    # Inner pop is observed from the outer context, final pop from nowhere.
    pops = _snapshots(events, "appcontext_popped")
    assert len(pops) == 2
    assert pops[0][0] == outer_g_id
    assert pops[0][1] == {"marker": "outer"}
    assert pops[1] is None


def test_nested_request_error_signal_sees_request_g(app):
    """``got_request_exception`` sent for an inner request sees that request's
    ``g``, not the ``g`` of the surrounding test request context."""
    app.testing = False
    events = []
    listeners = _connect(events, app, "got_request_exception")

    @app.get("/boom")
    def boom():
        flask.g.marker = "boom"
        raise ZeroDivisionError("boom")

    outer = app.test_request_context("/outer")

    try:
        with outer:
            outer_g_id = id(flask.g._get_current_object())
            flask.g.marker = "outer"

            rv = app.test_client().get("/boom")

            # The outer context is untouched by the inner request.
            assert id(flask.g._get_current_object()) == outer_g_id
            assert flask.g.marker == "outer"

        assert rv.status_code == 500
    finally:
        _disconnect(app, listeners)

    assert not flask.has_app_context()
    snapshot, extra = events[0][1], events[0][2]
    assert snapshot is not None
    assert snapshot[0] != outer_g_id
    assert snapshot[1] == {"marker": "boom"}
    assert snapshot[2] == "/boom"
    assert extra["exception"] is not None
    assert extra["exception"].args == ("boom",)


def test_async_signal_receivers_see_request_g(app):
    """Async listeners run in the request's context and see its ``g``."""
    pytest.importorskip("asgiref")
    app.testing = False
    events = []

    async def started(sender, **extra):
        await asyncio.sleep(0)
        events.append(("started", _active_g(), extra))

    async def failed(sender, exception, **extra):
        await asyncio.sleep(0)
        events.append(("exception", _active_g(), extra))

    async def finished(sender, response, **extra):
        await asyncio.sleep(0)
        events.append(("finished", _active_g(), extra))

    @app.get("/boom")
    async def boom():
        await asyncio.sleep(0)
        flask.g.marker = "boom"
        raise ZeroDivisionError("async boom")

    flask.request_started.connect(started, app, weak=False)
    flask.got_request_exception.connect(failed, app, weak=False)
    flask.request_finished.connect(finished, app, weak=False)

    try:
        rv = app.test_client().get("/boom")
        assert rv.status_code == 500
    finally:
        flask.request_started.disconnect(started, app)
        flask.got_request_exception.disconnect(failed, app)
        flask.request_finished.disconnect(finished, app)

    assert not flask.has_app_context()
    assert [event_name for event_name, _, _ in events] == [
        "started",
        "exception",
        "finished",
    ]

    # All three listeners observed the same request ``g``, never the parent.
    ids = {snapshot[0] for _, snapshot, _ in events}
    assert len(ids) == 1
    assert events[0][1][1] == {}
    assert events[1][1][1] == {"marker": "boom"}
    assert events[2][1][1] == {"marker": "boom"}

    for _, snapshot, _ in events:
        assert snapshot[2] == "/boom"


def test_async_task_copied_context_does_not_leak_g(app):
    """A task running with ``ctx.copy()`` sees its own ``g``; listeners sent
    inside it never observe the parent request's ``g``, and vice versa."""
    pytest.importorskip("asgiref")
    events = []

    def pushed(sender, **extra):
        events.append(("pushed", _active_g(), extra))

    def popped(sender, **extra):
        events.append(("popped", _active_g(), extra))

    flask.appcontext_pushed.connect(pushed, app, weak=False)
    flask.appcontext_popped.connect(popped, app, weak=False)
    observed = {}

    @app.get("/")
    async def index():
        flask.g.marker = "parent"
        parent_ctx = app_ctx._get_current_object()
        parent_g_id = id(flask.g._get_current_object())

        async def work():
            with parent_ctx.copy() as ctx:
                task_g_id = id(flask.g._get_current_object())
                assert task_g_id == id(ctx.g)
                assert task_g_id != parent_g_id
                flask.g.marker = "task"
                await asyncio.sleep(0)

                # Still the task's own context after the await.
                task_g = flask.g._get_current_object()
                observed["task"] = (id(task_g), dict(vars(task_g)))
                return flask.g.marker

        result = await asyncio.create_task(work())
        observed["parent"] = (
            id(flask.g._get_current_object()),
            dict(vars(flask.g._get_current_object())),
        )
        assert result == "task"
        assert flask.g.marker == "parent"
        return "ok"

    try:
        rv = app.test_client().get("/")
        assert rv.status_code == 200
    finally:
        flask.appcontext_pushed.disconnect(pushed, app)
        flask.appcontext_popped.disconnect(popped, app)

    assert not flask.has_app_context()
    parent_id, parent_data = observed["parent"]
    task_id, task_data = observed["task"]
    assert parent_data == {"marker": "parent"}
    assert task_data == {"marker": "task"}
    assert parent_id != task_id

    # The parent request and the task's copied context push distinct ``g``s.
    pushed_snapshots = _snapshots(events, "pushed")
    assert len(pushed_snapshots) == 2
    assert pushed_snapshots[0][0] == parent_id
    assert pushed_snapshots[1][0] == task_id
    assert all(snapshot[1] == {} for snapshot in pushed_snapshots)

    # The task's pop is observed from the parent request context it inherited,
    # and the request's own pop sees nothing.
    pops = _snapshots(events, "popped")
    assert len(pops) == 2
    assert pops[0][0] == parent_id
    assert pops[0][1] == {"marker": "parent"}
    assert pops[1] is None


def test_thread_copied_context_does_not_leak_g(app):
    """A thread using ``copy_current_request_context`` keeps its own ``g``;
    a nested context inside it does not leak into the request's ``g``."""
    events = []
    listeners = _connect(events, app, "appcontext_pushed", "appcontext_popped")
    observed = {}

    @app.get("/")
    def index():
        flask.g.marker = "parent"
        parent_g_id = id(flask.g._get_current_object())

        @flask.copy_current_request_context
        def work():
            thread_g_id = id(flask.g._get_current_object())
            assert thread_g_id != parent_g_id
            flask.g.marker = "thread"

            with app.test_request_context("/worker"):
                worker_g_id = id(flask.g._get_current_object())
                assert worker_g_id != thread_g_id
                flask.g.marker = "worker"
                observed["worker"] = (
                    worker_g_id,
                    dict(vars(flask.g._get_current_object())),
                )

            thread_g = flask.g._get_current_object()
            observed["thread"] = (
                id(thread_g),
                dict(vars(thread_g)),
                flask.request.path,
            )
            observed["parent_g_id"] = parent_g_id
            observed["thread_g_id"] = thread_g_id

        t = threading.Thread(target=work)
        t.start()
        t.join()

        # The request's ``g`` was never replaced by the thread's.
        assert id(flask.g._get_current_object()) == parent_g_id
        assert flask.g.marker == "parent"
        return "ok"

    try:
        rv = app.test_client().get("/")
        assert rv.status_code == 200
    finally:
        _disconnect(app, listeners)

    assert not flask.has_app_context()
    thread_id, thread_data, thread_path = observed["thread"]
    assert thread_id == observed["thread_g_id"]
    assert thread_data == {"marker": "thread"}
    assert thread_path == "/"
    assert observed["worker"][0] != observed["thread_g_id"]
    assert observed["worker"][1] == {"marker": "worker"}

    # Parent request, the thread's copied context, and the worker context,
    # each pushing a distinct ``g``.
    pushed = _snapshots(events, "appcontext_pushed")
    assert len(pushed) == 3
    assert pushed[0][0] == observed["parent_g_id"]
    assert pushed[1][0] == observed["thread_g_id"]
    assert pushed[2][0] == observed["worker"][0]
    assert all(snapshot[1] == {} for snapshot in pushed)

    # Leaving the worker context exposes the thread's ``g``; leaving the
    # thread exposes nothing, and so does the request.
    pops = _snapshots(events, "appcontext_popped")
    assert len(pops) == 3
    assert pops[0][0] == observed["thread_g_id"]
    assert pops[0][1] == {"marker": "thread"}
    assert pops[1] is None
    assert pops[2] is None


def test_duplicate_push_does_not_duplicate_signals(app):
    """Pushing the same context twice sends ``appcontext_pushed`` once, and
    ``appcontext_popped`` only after the last matching pop."""
    events = []
    listeners = _connect(events, app, "appcontext_pushed", "appcontext_popped")
    ctx = app.test_request_context("/dup")

    try:
        ctx.push()
        flask.g.marker = "once"
        ctx.push()

        assert flask.has_app_context()
        assert flask.g._get_current_object() is ctx.g
        assert len(events) == 1

        ctx.pop()
        # Still active, and the pop signal has not been sent yet.
        assert flask.has_app_context()
        assert flask.g._get_current_object() is ctx.g
        assert [event_name for event_name, _, _ in events] == ["appcontext_pushed"]

        ctx.pop()
        assert not flask.has_app_context()
    finally:
        _disconnect(app, listeners)

        while flask.has_app_context():
            app_ctx._get_current_object().pop()

    assert [event_name for event_name, _, _ in events] == [
        "appcontext_pushed",
        "appcontext_popped",
    ]
    assert events[0][1][0] == id(ctx.g)
    assert events[0][1][1] == {}
    assert events[1][1] is None


def test_disconnect_stops_calls_and_releases_receiver(app):
    """After disconnecting, a listener is not called and can be collected."""

    class Receiver:
        def __init__(self):
            self.calls = []

        def __call__(self, sender, **extra):
            self.calls.append(_active_g())

    receiver = Receiver()
    flask.appcontext_pushed.connect(receiver, app)
    ref = weakref.ref(receiver)

    try:
        with app.app_context():
            pass
        assert len(receiver.calls) == 1
        assert receiver.calls[0][0] is not None
        assert receiver.calls[0][1] == {}

        flask.appcontext_pushed.disconnect(receiver, app)
    finally:
        flask.appcontext_pushed.disconnect(receiver, app)

    with app.app_context():
        pass
    assert len(receiver.calls) == 1
    assert list(flask.appcontext_pushed.receivers_for(app)) == []

    del receiver
    gc.collect()
    assert ref() is None


def test_template_rendered(app, client):
    @app.route("/")
    def index():
        return flask.render_template("simple_template.html", whiskey=42)

    recorded = []

    def record(sender, template, context):
        recorded.append((template, context))

    flask.template_rendered.connect(record, app)
    try:
        client.get("/")
        assert len(recorded) == 1
        template, context = recorded[0]
        assert template.name == "simple_template.html"
        assert context["whiskey"] == 42
    finally:
        flask.template_rendered.disconnect(record, app)


def test_before_render_template():
    app = flask.Flask(__name__)

    @app.route("/")
    def index():
        return flask.render_template("simple_template.html", whiskey=42)

    recorded = []

    def record(sender, template, context):
        context["whiskey"] = 43
        recorded.append((template, context))

    flask.before_render_template.connect(record, app)
    try:
        rv = app.test_client().get("/")
        assert len(recorded) == 1
        template, context = recorded[0]
        assert template.name == "simple_template.html"
        assert context["whiskey"] == 43
        assert rv.data == b"<h1>43</h1>"
    finally:
        flask.before_render_template.disconnect(record, app)


def test_request_signals():
    app = flask.Flask(__name__)
    calls = []

    def before_request_signal(sender):
        calls.append("before-signal")

    def after_request_signal(sender, response):
        assert response.data == b"stuff"
        calls.append("after-signal")

    @app.before_request
    def before_request_handler():
        calls.append("before-handler")

    @app.after_request
    def after_request_handler(response):
        calls.append("after-handler")
        response.data = "stuff"
        return response

    @app.route("/")
    def index():
        calls.append("handler")
        return "ignored anyway"

    flask.request_started.connect(before_request_signal, app)
    flask.request_finished.connect(after_request_signal, app)

    try:
        rv = app.test_client().get("/")
        assert rv.data == b"stuff"

        assert calls == [
            "before-signal",
            "before-handler",
            "handler",
            "after-handler",
            "after-signal",
        ]
    finally:
        flask.request_started.disconnect(before_request_signal, app)
        flask.request_finished.disconnect(after_request_signal, app)


def test_request_exception_signal():
    app = flask.Flask(__name__)
    recorded = []

    @app.route("/")
    def index():
        raise ZeroDivisionError

    def record(sender, exception):
        recorded.append(exception)

    flask.got_request_exception.connect(record, app)
    try:
        assert app.test_client().get("/").status_code == 500
        assert len(recorded) == 1
        assert isinstance(recorded[0], ZeroDivisionError)
    finally:
        flask.got_request_exception.disconnect(record, app)


def test_appcontext_signals(app, client):
    recorded = []

    def record_push(sender, **kwargs):
        recorded.append("push")

    def record_pop(sender, **kwargs):
        recorded.append("pop")

    @app.route("/")
    def index():
        return "Hello"

    flask.appcontext_pushed.connect(record_push, app)
    flask.appcontext_popped.connect(record_pop, app)
    try:
        rv = client.get("/")
        assert rv.data == b"Hello"
        assert recorded == ["push", "pop"]
    finally:
        flask.appcontext_pushed.disconnect(record_push, app)
        flask.appcontext_popped.disconnect(record_pop, app)


def test_flash_signal(app):
    @app.route("/")
    def index():
        flask.flash("This is a flash message", category="notice")
        return flask.redirect("/other")

    recorded = []

    def record(sender, message, category):
        recorded.append((message, category))

    flask.message_flashed.connect(record, app)
    try:
        client = app.test_client()
        with client.session_transaction():
            client.get("/")
            assert len(recorded) == 1
            message, category = recorded[0]
            assert message == "This is a flash message"
            assert category == "notice"
    finally:
        flask.message_flashed.disconnect(record, app)


def test_appcontext_tearing_down_signal(app, client):
    app.testing = False
    recorded = []

    def record_teardown(sender, exc):
        recorded.append(exc)

    @app.route("/")
    def index():
        raise ZeroDivisionError

    flask.appcontext_tearing_down.connect(record_teardown, app)
    try:
        rv = client.get("/")
        assert rv.status_code == 500
        assert len(recorded) == 1
        assert isinstance(recorded[0], ZeroDivisionError)
    finally:
        flask.appcontext_tearing_down.disconnect(record_teardown, app)
