"""Cross-layer regression tests for request body size limits and the error
responses they produce.

The matrix exercised here spans every stage a request body passes through:

1.  The WSGI entry point builds the request and its safety-wrapped stream
    (``EnvironBuilder``/``get_input_stream``).
2.  The request lazily parses the body in the view or a ``before_request``
    callback (``request.get_data``/``request.form``/``request.get_json``).
3.  Exceptions raised while parsing are converted by Werkzeug into
    :class:`~werkzeug.exceptions.RequestEntityTooLarge` (413) or
    :class:`~werkzeug.exceptions.BadRequest` (400), then routed through
    Flask's error handling machinery.
4.  The request context is popped, teardown callbacks run and the request's
    file resources are closed.

Each test asserts the observable outcome (status, response body, context
state and resource state) rather than a single status code, so a change that
only patches one of the stages breaks a specific assertion.
"""

from __future__ import annotations

import gc
import io
import tempfile
import typing as t

import pytest
from werkzeug.exceptions import BadRequest
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.formparser import FormDataParser
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request as WerkzeugRequest

import flask
from flask import Flask
from flask import has_app_context
from flask import has_request_context
from flask import Request
from flask import request
from flask.testing import FlaskClient

LIMIT = 100


# ---------------------------------------------------------------------------
# Shared test infrastructure
# ---------------------------------------------------------------------------


class TrackedFile:
    """A temporary file wrapper that records whether it was created and
    closed.

    It wraps a real binary temp file (not an in-memory ``BytesIO``), so an
    unclosed instance corresponds to an operating system handle that the
    request cleanup phase was responsible for releasing. All file-like
    behavior is delegated; only ``close`` is intercepted.
    """

    def __init__(self) -> None:
        self._file = tempfile.TemporaryFile("rb+")
        self.closed = False

    def close(self) -> None:
        if not self._file.closed:
            self.closed = True

        self._file.close()

    def __getattr__(self, name: str) -> object:
        return getattr(self._file, name)


def close_remaining(created: list[TrackedFile]) -> None:
    """Release any handles the framework failed to close.

    Tests that document a cleanup defect keep the leaking handles alive on
    purpose; this avoids turning the expected leak into a process-wide
    ``ResourceWarning`` while the assertions still prove the framework did
    not perform the cleanup itself.
    """
    for tracked in created:
        if not tracked.closed:
            tracked.close()

    # Deterministically finalize the closed descriptors so the warning does
    # not surface later during pytest's own teardown phase.
    gc.collect()


def make_tracking_request_class(
    created: list[TrackedFile], *, silent: bool = True
) -> type[Request]:
    """Build a ``Request`` subclass whose form parser records every file
    stream it creates through ``created``.

    ``silent`` mirrors :class:`~werkzeug.formparser.FormDataParser`: with the
    default of ``True`` a corrupt multipart body is swallowed into an empty
    form; with ``False`` the parser's underlying ``ValueError`` propagates.
    """

    def stream_factory(
        total_content_length: int | None,
        content_type: str | None,
        filename: str | None,
        content_length: int | None = None,
    ) -> TrackedFile:
        tracked = TrackedFile()
        created.append(tracked)
        return tracked

    class TrackingRequest(Request):
        def _get_file_stream(
            self,
            total_content_length: int | None,
            content_type: str | None,
            filename: str | None,
            content_length: int | None = None,
        ) -> TrackedFile:
            return stream_factory(
                total_content_length, content_type, filename, content_length
            )

    if not silent:

        class StrictFormParser(FormDataParser):
            def __init__(self, *args: object, **kwargs: object) -> None:
                super().__init__(*args, **kwargs)  # type: ignore[arg-type]
                self.silent = False

        TrackingRequest.form_data_parser_class = StrictFormParser

    return TrackingRequest


def environ(
    path: str = "/",
    *,
    body: bytes = b"",
    content_type: str | None = None,
    content_length: int | None = None,
    terminated: bool = False,
    declared_length: int | None = None,
) -> dict:
    """Build a raw WSGI environ.

    Unlike ``client.post(data=...)`` this does not force
    ``Content-Length`` to equal the body size, so mismatched headers and
    header-less streaming requests can be exercised. The returned environ is
    passed as a :class:`~werkzeug.wrappers.Request` so Flask's test client
    does not rebuild it.
    """
    overrides: dict[str, object] = {}

    if declared_length is not None:
        overrides["CONTENT_LENGTH"] = str(declared_length)

    if terminated:
        overrides["wsgi.input_terminated"] = "1"

    builder = EnvironBuilder(
        path=path,
        method="POST",
        input_stream=io.BytesIO(body),
        content_type=content_type,
        content_length=len(body) if content_length is None else content_length,
        environ_overrides=overrides,
    )
    result = builder.get_environ()

    if declared_length is None and content_length is None:
        # A genuinely header-less request: the server terminates the stream.
        result.pop("CONTENT_LENGTH", None)

    return result


def open_environ(client: FlaskClient, env: dict) -> flask.Response:
    return client.open(WerkzeugRequest(env))


def multipart_body(
    fields: dict[str, str] | None = None,
    files: dict[str, tuple[str, bytes]] | None = None,
    *,
    boundary: str = "flask-test-boundary",
    truncated: bool = False,
) -> tuple[bytes, str]:
    """Encode a ``multipart/form-data`` body.

    ``truncated`` omits the closing boundary so the parser sees a corrupt
    body in the middle of a part.
    """
    parts: list[bytes] = []

    for name, value in (fields or {}).items():
        parts.append(f"--{boundary}\r\n".encode())
        parts.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        parts.append(value.encode())
        parts.append(b"\r\n")

    for name, (filename, payload) in (files or {}).items():
        parts.append(f"--{boundary}\r\n".encode())
        parts.append(
            f'Content-Disposition: form-data; name="{name}"; '
            f'filename="{filename}"\r\n'.encode()
        )
        parts.append(b"Content-Type: application/octet-stream\r\n\r\n")
        parts.append(payload)
        parts.append(b"\r\n")

    if not truncated:
        parts.append(f"--{boundary}--\r\n".encode())

    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


# ---------------------------------------------------------------------------
# 1. Size limit enforcement: where each failure is detected
# ---------------------------------------------------------------------------


class TestMaxContentLengthEnforcement:
    """The four ways reading a body can fail relative to the limit."""

    def test_content_length_preemptively_over_limit(
        self, app: Flask, client: FlaskClient
    ) -> None:
        """A ``Content-Length`` header over the limit is rejected before any
        body byte is read (``get_input_stream`` pre-check)."""
        app.config["MAX_CONTENT_LENGTH"] = LIMIT

        @app.post("/raw")
        def raw() -> str:
            request.get_data()
            raise AssertionError("view must not parse an over-limit body")

        response = client.post("/raw", data=b"x" * (LIMIT + 1))

        assert response.status_code == 413
        assert b"413 Request Entity Too Large" in response.data
        # The request context finished cleanly even though parsing failed.
        assert not has_request_context()
        assert not has_app_context()

    def test_over_limit_detected_while_reading_stream(
        self, app: Flask, client: FlaskClient
    ) -> None:
        """Without a usable ``Content-Length`` the wrapped stream enforces
        the limit while reading. Reading past the limit raises 413
        mid-request; the view is entered because the safety stream is
        created lazily, but the body read never completes."""
        app.config["MAX_CONTENT_LENGTH"] = LIMIT

        @app.post("/raw")
        def raw() -> bytes:
            stream = request.stream
            chunks = []

            while True:
                # Chunked reads force a read attempt after the limit is
                # reached, unlike a single ``get_data`` call.
                chunk = stream.read(16)

                if not chunk:
                    break

                chunks.append(chunk)

            return b"".join(chunks)

        env = environ(
            "/raw",
            body=b"x" * (LIMIT * 3),
            terminated=True,
        )
        assert "CONTENT_LENGTH" not in env
        response = open_environ(client, env)

        assert response.status_code == 413
        assert b"413 Request Entity Too Large" in response.data
        assert not has_request_context()

    def test_content_length_smaller_than_body_is_capped(
        self, app: Flask, client: FlaskClient
    ) -> None:
        """A header lying *smaller* than the real body cannot bypass the
        limit: the stream stops at the declared length and the view only
        sees the declared bytes."""
        app.config["MAX_CONTENT_LENGTH"] = LIMIT

        seen: dict[str, int] = {}

        @app.post("/raw")
        def raw() -> str:
            seen["bytes"] = len(request.get_data())
            return "ok"

        env = environ(
            "/raw",
            body=b"x" * (LIMIT * 2),
            declared_length=LIMIT // 2,
        )
        response = open_environ(client, env)

        assert response.status_code == 200
        assert seen["bytes"] == LIMIT // 2

    def test_content_length_larger_than_body_disconnects(
        self, app: Flask, client: FlaskClient
    ) -> None:
        """A header lying *larger* than the real body ends the stream early;
        Werkzeug reports the truncation as a 400 client disconnect rather
        than silently treating the body as complete."""
        app.config["MAX_CONTENT_LENGTH"] = LIMIT

        @app.post("/raw")
        def raw() -> str:
            request.get_data()
            return "ok"

        env = environ("/raw", body=b"x" * 3, declared_length=LIMIT)
        response = open_environ(client, env)

        assert response.status_code == 400
        assert b"400 Bad Request" in response.data

    def test_declared_length_over_limit_preempts_stream(
        self, app: Flask, client: FlaskClient
    ) -> None:
        """Even when the actual body is small, a declared
        ``Content-Length`` over the limit triggers the preemptive 413 as
        soon as the safety stream is created -- before any byte is read.
        The view may still be entered since the stream is lazy."""
        app.config["MAX_CONTENT_LENGTH"] = LIMIT
        stream_accessed = False

        @app.post("/raw")
        def raw() -> str:
            nonlocal stream_accessed
            # The cached property performs the preemptive header check
            # while wrapping ``wsgi.input`` and raises before returning, so
            # no body byte can be read.
            stream_accessed = True
            request.stream.read()
            return "ok"

        env = environ("/raw", body=b"x" * 3, declared_length=LIMIT + 1)
        response = open_environ(client, env)

        assert response.status_code == 413
        assert stream_accessed is True
        assert b"413 Request Entity Too Large" in response.data

    def test_corrupt_json_body_reports_bad_request(
        self, app: Flask, client: FlaskClient
    ) -> None:
        """The JSON parser actively reports a corrupt body as a 400; this is
        a parser-level failure, distinct from the size-limit 413."""
        app.config["MAX_CONTENT_LENGTH"] = 1000

        @app.post("/json")
        def json_view() -> t.Any:
            return request.get_json(force=True)

        response = client.post(
            "/json", data=b"{not valid json", content_type="application/json"
        )

        assert response.status_code == 400
        assert b"400 Bad Request" in response.data
        assert not has_request_context()

    def test_silent_corrupt_multipart_returns_empty_form(
        self, app: Flask, client: FlaskClient
    ) -> None:
        """The default parser is silent: a truncated multipart body does not
        raise but yields empty form/files, and the request still completes
        with a finalized context."""
        app.config["MAX_CONTENT_LENGTH"] = 1000

        parsed: dict[str, object] = {}

        @app.post("/form")
        def form_view() -> str:
            parsed["form"] = request.form.to_dict()
            parsed["files"] = list(request.files)
            return "ok"

        body, content_type = multipart_body(fields={"a": "value"}, truncated=True)
        response = client.post("/form", data=body, content_type=content_type)

        assert response.status_code == 200
        assert parsed["form"] == {}
        assert parsed["files"] == []
        assert not has_request_context()

    def test_strict_corrupt_multipart_propagates_value_error(
        self, app: Flask, client: FlaskClient
    ) -> None:
        """With a non-silent parser a corrupt body raised during request
        parsing is a genuine server error (500), proving the 400/413
        contracts are not applied to arbitrary parser exceptions."""
        app.request_class = make_tracking_request_class([], silent=False)
        # TESTING would re-raise; exercise the production error boundary.
        app.config.update(TESTING=False, MAX_CONTENT_LENGTH=1000)

        @app.errorhandler(500)
        def handle_500(error: Exception) -> tuple[str, int]:
            assert type(error.original_exception) is ValueError
            return "parser-failure", 500

        @app.post("/form")
        def form_view() -> str:
            _ = request.form  # trigger parsing, which raises
            return "ok"

        body, content_type = multipart_body(fields={"a": "value"}, truncated=True)
        response = client.post("/form", data=body, content_type=content_type)

        assert response.status_code == 500
        assert response.data == b"parser-failure"
        assert not has_request_context()


# ---------------------------------------------------------------------------
# 2. Custom error handlers: 400 stays user-handled, 413 keeps its boundary
# ---------------------------------------------------------------------------


class TestErrorHandlerBoundaries:
    def _build_app(self, app: Flask) -> dict[str, list[str]]:
        app.config["MAX_CONTENT_LENGTH"] = LIMIT
        calls: dict[str, list[str]] = {"400": [], "413": [], "view": [], "before": []}

        @app.errorhandler(400)
        def handle_400(error: BadRequest) -> tuple[str, int]:
            calls["400"].append(type(error).__name__)
            return "custom-400", 400

        @app.errorhandler(413)
        def handle_413(error: RequestEntityTooLarge) -> tuple[str, int]:
            calls["413"].append(type(error).__name__)
            return "custom-413", 413

        @app.before_request
        def parse_in_before() -> None:
            calls["before"].append(request.path)
            if request.path == "/parse":
                # Force parsing in the preprocessing stage, before dispatch.
                request.get_data()

        @app.post("/parse")
        def parse_stage() -> str:
            calls["view"].append("parse")
            return "unreachable"

        @app.post("/view")
        def view_stage() -> str:
            calls["view"].append("view")
            request.get_data()
            return "unreachable"

        @app.post("/abort")
        def abort_stage() -> str:
            calls["view"].append("abort")
            flask.abort(400)
            return "unreachable"

        return calls

    def test_size_error_in_parse_stage_uses_413_handler(
        self, app: Flask, client: FlaskClient
    ) -> None:
        calls = self._build_app(app)

        response = client.post("/parse", data=b"x" * (LIMIT * 2))

        assert response.status_code == 413
        assert response.data == b"custom-413"
        # The exception happened before routing reached the view function.
        assert calls["before"] == ["/parse"]
        assert calls["view"] == []
        assert calls["413"] == ["RequestEntityTooLarge"]
        assert calls["400"] == []

    def test_size_error_in_view_stage_uses_413_handler(
        self, app: Flask, client: FlaskClient
    ) -> None:
        calls = self._build_app(app)

        response = client.post("/view", data=b"x" * (LIMIT * 2))

        assert response.status_code == 413
        assert response.data == b"custom-413"
        # Same response, but this time the view was actually entered.
        assert calls["view"] == ["view"]
        assert calls["413"] == ["RequestEntityTooLarge"]
        assert calls["400"] == []

    def test_real_400_goes_to_custom_400_handler(
        self, app: Flask, client: FlaskClient
    ) -> None:
        calls = self._build_app(app)

        response = client.post("/abort")

        assert response.status_code == 400
        assert response.data == b"custom-400"
        assert calls["400"] == ["BadRequest"]
        assert calls["413"] == []

    def test_malformed_json_uses_400_handler_not_413(
        self, app: Flask, client: FlaskClient
    ) -> None:
        calls = self._build_app(app)

        @app.post("/json")
        def json_view() -> t.Any:
            calls["view"].append("json")
            return request.get_json(force=True)

        response = client.post("/json", data=b"{bad", content_type="application/json")

        assert response.status_code == 400
        assert response.data == b"custom-400"
        assert calls["400"] == ["BadRequest"]
        assert calls["413"] == []

    def test_handled_http_errors_skip_exception_signal(
        self, app: Flask, client: FlaskClient
    ) -> None:
        """Handled 4xx errors are normal responses: the exception signal is
        not sent, but the finished signal and after-request hooks still run,
        regardless of whether parsing failed before or inside the view."""
        self._build_app(app)
        exceptions: list[object] = []
        finished: list[int] = []
        after: list[int] = []

        def record_exception(sender: object, exception: Exception) -> None:
            exceptions.append(exception)

        def record_finished(sender: object, response: flask.Response) -> None:
            finished.append(response.status_code)

        @app.after_request
        def record_after(response: flask.Response) -> flask.Response:
            after.append(response.status_code)
            return response

        flask.got_request_exception.connect(record_exception, app)
        flask.request_finished.connect(record_finished, app)
        try:
            client.post("/parse", data=b"x" * (LIMIT * 2))
            client.post("/abort")
        finally:
            flask.got_request_exception.disconnect(record_exception, app)
            flask.request_finished.disconnect(record_finished, app)

        assert exceptions == []
        assert finished == [413, 400]
        assert after == [413, 400]

    def test_default_boundary_without_custom_handler(
        self, app: Flask, client: FlaskClient
    ) -> None:
        """Without a registered handler the framework owns the response
        boundary for both 413 and 400."""
        app.config["MAX_CONTENT_LENGTH"] = LIMIT

        @app.post("/raw")
        def raw() -> str:
            request.get_data()
            return "ok"

        @app.post("/json")
        def json_view() -> t.Any:
            return request.get_json(force=True)

        too_large = client.post("/raw", data=b"x" * (LIMIT * 2))
        assert too_large.status_code == 413
        assert too_large.content_type == "text/html; charset=utf-8"
        assert b"413 Request Entity Too Large" in too_large.data

        bad_json = client.post("/json", data=b"{", content_type="application/json")
        assert bad_json.status_code == 400
        assert b"400 Bad Request" in bad_json.data


# ---------------------------------------------------------------------------
# 3. Temporary-file cleanup for multipart/streaming requests
# ---------------------------------------------------------------------------


class TestRequestBodyCleanup:
    def test_successful_upload_closes_temp_file(
        self, app: Flask, client: FlaskClient
    ) -> None:
        created: list[TrackedFile] = []
        app.request_class = make_tracking_request_class(created)
        app.config["MAX_CONTENT_LENGTH"] = 10_000

        @app.post("/upload")
        def upload() -> str:
            return ",".join(request.files)

        body, content_type = multipart_body(files={"file": ("t.bin", b"x" * 500)})
        response = client.post("/upload", data=body, content_type=content_type)

        assert response.status_code == 200
        assert response.data == b"file"
        assert len(created) == 1
        assert created[0].closed is True

    def test_preemptive_limit_creates_no_temp_file(
        self, app: Flask, client: FlaskClient
    ) -> None:
        """When the limit is known up front the parser is never entered, so
        no half-built file resource exists to clean up."""
        created: list[TrackedFile] = []
        app.request_class = make_tracking_request_class(created)
        app.config["MAX_CONTENT_LENGTH"] = 200

        @app.post("/upload")
        def upload() -> str:
            return ",".join(request.files)

        body, content_type = multipart_body(files={"file": ("t.bin", b"x" * 2000)})
        response = client.post("/upload", data=body, content_type=content_type)

        assert response.status_code == 413
        assert created == []

    def test_subsequent_request_unaffected_after_failure(
        self, app: Flask, client: FlaskClient
    ) -> None:
        """A failed request must not carry form data or files into the next
        request: each request gets a fresh parser and fresh resources."""
        created: list[TrackedFile] = []
        app.request_class = make_tracking_request_class(created)
        app.config["MAX_CONTENT_LENGTH"] = 10_000

        seen: list[tuple[dict, list]] = []

        @app.post("/upload")
        def upload() -> str:
            seen.append((request.form.to_dict(), list(request.files)))
            return "ok"

        try:
            good_body, content_type = multipart_body(
                fields={"note": "first"}, files={"file": ("a.bin", b"aaaa")}
            )
            assert (
                client.post(
                    "/upload", data=good_body, content_type=content_type
                ).status_code
                == 200
            )

            broken_body, broken_type = multipart_body(
                fields={"note": "broken"},
                files={"file": ("b.bin", b"bbbb")},
                truncated=True,
            )
            assert (
                client.post(
                    "/upload", data=broken_body, content_type=broken_type
                ).status_code
                == 200
            )

            next_body, next_type = multipart_body(
                fields={"note": "second"},
                files={"file": ("c.bin", b"cccc")},
            )
            response = client.post("/upload", data=next_body, content_type=next_type)

            assert response.status_code == 200
            assert seen[0] == ({"note": "first"}, ["file"])
            # The corrupt request exposes no half-parsed state.
            assert seen[1] == ({}, [])
            assert seen[2] == ({"note": "second"}, ["file"])
        finally:
            close_remaining(created)

    @pytest.mark.xfail(
        strict=True,
        reason=(
            "Werkzeug's silent multipart parser drops a file stream opened "
            "before the corrupt part; Request.close only closes request.files"
        ),
    )
    def test_corrupt_multipart_closes_opened_temp_file(
        self, app: Flask, client: FlaskClient
    ) -> None:
        """A parser failure after a file stream opened must not leak that
        stream when the request context is torn down."""
        created: list[TrackedFile] = []
        app.request_class = make_tracking_request_class(created)
        app.config["MAX_CONTENT_LENGTH"] = 10_000

        @app.post("/upload")
        def upload() -> str:
            return ",".join(request.files)

        body, content_type = multipart_body(
            files={"file": ("t.bin", b"x" * 500)}, truncated=True
        )
        try:
            client.post("/upload", data=body, content_type=content_type)

            assert len(created) == 1
            assert created[0].closed is True
        finally:
            close_remaining(created)

    @pytest.mark.xfail(
        strict=True,
        reason=(
            "A 413 raised mid-parse after streaming to a temp file leaves "
            "that stream outside request.files, so teardown cannot close it"
        ),
    )
    def test_mid_parse_limit_failure_closes_temp_file(
        self, app: Flask, client: FlaskClient
    ) -> None:
        """When the total size limit is reached while writing an upload to a
        temp file, teardown must still close the file."""
        created: list[TrackedFile] = []
        app.request_class = make_tracking_request_class(created)
        app.config["MAX_CONTENT_LENGTH"] = 300

        @app.post("/upload")
        def upload() -> str:
            return ",".join(request.files)

        body, content_type = multipart_body(files={"file": ("t.bin", b"x" * 2000)})
        env = environ(
            "/upload",
            body=body,
            content_type=content_type,
            terminated=True,
        )
        try:
            response = open_environ(client, env)

            assert response.status_code == 413
            assert len(created) == 1
            assert created[0].closed is True
        finally:
            close_remaining(created)

    def test_request_context_teardown_runs_after_every_failure(
        self, app: Flask, client: FlaskClient
    ) -> None:
        """Teardown callbacks are the final cleanup stage and must run once
        per request for every failure mode, with no context left pushed."""
        app.config["MAX_CONTENT_LENGTH"] = LIMIT
        torn_down: list[object] = []

        @app.teardown_request
        def teardown(exc: BaseException | None) -> None:
            torn_down.append(exc)

        @app.post("/raw")
        def raw() -> str:
            request.get_data()
            return "ok"

        @app.post("/json")
        def json_view() -> t.Any:
            return request.get_json(force=True)

        client.post("/raw", data=b"x" * (LIMIT * 2))
        client.post("/json", data=b"{bad", content_type="application/json")
        client.post("/raw", data=b"small")

        # HTTP exceptions handled inside dispatch reach teardown as None;
        # the contract is that teardown always runs and contexts always pop.
        assert len(torn_down) == 3
        assert not has_request_context()
        assert not has_app_context()


# ---------------------------------------------------------------------------
# 4. Backwards-compatible behavior that must keep working
# ---------------------------------------------------------------------------


class TestCompatibilityBehavior:
    def test_small_request_under_limit_succeeds(
        self, app: Flask, client: FlaskClient
    ) -> None:
        app.config["MAX_CONTENT_LENGTH"] = LIMIT

        @app.post("/raw")
        def raw() -> str:
            return request.get_data(as_text=True)

        response = client.post("/raw", data=b"small")

        assert response.status_code == 200
        assert response.data == b"small"

    def test_small_form_under_limit_parses(
        self, app: Flask, client: FlaskClient
    ) -> None:
        app.config["MAX_CONTENT_LENGTH"] = LIMIT

        @app.post("/form")
        def form_view() -> str:
            return f"{request.form['a']}-{request.form['b']}"

        response = client.post("/form", data={"a": "1", "b": "2"})

        assert response.status_code == 200
        assert response.data == b"1-2"

    def test_no_content_length_without_termination_reads_nothing(
        self, app: Flask, client: FlaskClient
    ) -> None:
        """A header-less request on a server that does not terminate the
        stream gets the safe empty-stream fallback: no infinite read, and
        the limit cannot be bypassed by omitting the header."""
        app.config["MAX_CONTENT_LENGTH"] = LIMIT
        seen: dict[str, int] = {}

        @app.post("/raw")
        def raw() -> str:
            seen["bytes"] = len(request.get_data())
            return "ok"

        env = environ("/raw", body=b"x" * 10)
        assert "CONTENT_LENGTH" not in env
        assert "wsgi.input_terminated" not in env

        response = open_environ(client, env)

        assert response.status_code == 200
        assert seen["bytes"] == 0

    def test_terminated_request_without_length_still_limited(
        self, app: Flask, client: FlaskClient
    ) -> None:
        """On a server that terminates the stream, header-less bodies are
        readable but still bounded by ``MAX_CONTENT_LENGTH``. The bound is
        visible when the reader attempts to consume past it."""
        app.config["MAX_CONTENT_LENGTH"] = LIMIT

        @app.post("/raw")
        def raw() -> bytes:
            stream = request.stream
            chunks = []

            while True:
                chunk = stream.read(16)

                if not chunk:
                    break

                chunks.append(chunk)

            return b"".join(chunks)

        ok_env = environ("/raw", body=b"x" * 10, terminated=True)
        assert open_environ(client, ok_env).status_code == 200

        bad_env = environ("/raw", body=b"x" * (LIMIT * 2), terminated=True)
        assert open_environ(client, bad_env).status_code == 413

    def test_body_can_be_read_repeatedly(self, app: Flask, client: FlaskClient) -> None:
        """``get_data`` caches the body so repeated reads return the same
        bytes; the limit check happens on the first read only."""
        app.config["MAX_CONTENT_LENGTH"] = LIMIT
        lengths: list[int] = []

        @app.post("/raw")
        def raw() -> str:
            first = request.get_data()
            second = request.get_data()
            third = request.data
            lengths.extend((len(first), len(second), len(third)))
            assert first == second == third
            return "ok"

        response = client.post("/raw", data=b"repeat")

        assert response.status_code == 200
        assert lengths == [6, 6, 6]

    def test_no_limit_configured_allows_any_size(
        self, app: Flask, client: FlaskClient
    ) -> None:
        assert app.config["MAX_CONTENT_LENGTH"] is None

        @app.post("/raw")
        def raw() -> str:
            return str(len(request.get_data()))

        response = client.post("/raw", data=b"x" * 5000)

        assert response.status_code == 200
        assert response.data == b"5000"

    def test_per_request_limit_override(self, app: Flask, client: FlaskClient) -> None:
        """A view-specific limit tighter than the app config is honored."""
        app.config["MAX_CONTENT_LENGTH"] = 10_000

        @app.before_request
        def tighten() -> None:
            request.max_content_length = 10

        @app.post("/raw")
        def raw() -> str:
            request.get_data()
            return "ok"

        response = client.post("/raw", data=b"x" * 50)

        assert response.status_code == 413
