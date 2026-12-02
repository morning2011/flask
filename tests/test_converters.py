import pytest
from werkzeug.routing import BaseConverter
from werkzeug.routing import BuildError
from werkzeug.routing import ValidationError

from flask import request
from flask import session
from flask import url_for


def test_custom_converters(app, client):
    class ListConverter(BaseConverter):
        def to_python(self, value):
            return value.split(",")

        def to_url(self, value):
            base_to_url = super().to_url
            return ",".join(base_to_url(x) for x in value)

    app.url_map.converters["list"] = ListConverter

    @app.route("/<list:args>")
    def index(args):
        return "|".join(args)

    assert client.get("/1,2,3").data == b"1|2|3"

    with app.test_request_context():
        assert url_for("index", args=[4, 5, 6]) == "/4,5,6"


def test_context_available(app, client):
    class ContextConverter(BaseConverter):
        def to_python(self, value):
            assert request is not None
            assert session is not None
            return value

    app.url_map.converters["ctx"] = ContextConverter

    @app.get("/<ctx:name>")
    def index(name):
        return name

    assert client.get("/admin").data == b"admin"


def test_to_url_value_error_is_build_error(app, client):
    """A custom converter that raises ``ValueError`` from ``to_url`` to
    reject a value causes ``url_for`` to raise ``BuildError``, consistent
    with other build failures, rather than propagating the ``ValueError``.
    """

    class RejectingConverter(BaseConverter):
        def to_url(self, value):
            if value == "bad":
                raise ValueError("rejected value")
            return super().to_url(value)

    app.url_map.converters["rej"] = RejectingConverter

    @app.get("/<rej:value>")
    def index(value):
        return value

    with app.test_request_context():
        assert url_for("index", value="good") == "/good"

        with pytest.raises(BuildError) as exc_info:
            url_for("index", value="bad")

    assert isinstance(exc_info.value.__cause__, ValueError)
    assert exc_info.value.endpoint == "index"


def test_to_url_validation_error_is_build_error(app, client):
    """Werkzeug's ``ValidationError`` (a ``ValueError`` subclass) raised
    from ``to_url`` is also surfaced as ``BuildError``.
    """

    class ValidatingConverter(BaseConverter):
        def to_url(self, value):
            if value == "bad":
                raise ValidationError("rejected value")
            return super().to_url(value)

    app.url_map.converters["val"] = ValidatingConverter

    @app.get("/<val:value>")
    def index(value):
        return value

    with app.test_request_context():
        assert url_for("index", value="good") == "/good"

        with pytest.raises(BuildError):
            url_for("index", value="bad")


def test_to_url_error_calls_build_error_handler(app, client):
    """``handle_url_build_error`` handlers are called for converter
    ``to_url`` failures, with the same special values as other build
    errors, and may return a string result.
    """
    seen = []

    class RejectingConverter(BaseConverter):
        def to_url(self, value):
            raise ValueError("rejected value")

    app.url_map.converters["rej"] = RejectingConverter

    @app.get("/<rej:value>")
    def index(value):
        return value

    @app.url_build_error_handlers.append
    def handler(error, endpoint, values):
        seen.append((error, endpoint, values))
        return "handled"

    with app.test_request_context():
        assert url_for("index", value="bad") == "handled"

    error, endpoint, values = seen[0]
    assert isinstance(error, BuildError)
    assert isinstance(error.__cause__, ValueError)
    assert endpoint == "index"
    assert values["_external"] is False
    assert values["_anchor"] is None
    assert values["_method"] is None
    assert values["_scheme"] is None


def test_to_url_error_does_not_swallow_cancellation(app, client):
    """Only ``ValueError`` from converters is normalized. Other exception
    types, such as cancellation, still propagate unchanged.
    """

    class CancellingConverter(BaseConverter):
        def to_url(self, value):
            raise KeyboardInterrupt

    app.url_map.converters["cancel"] = CancellingConverter

    @app.get("/<cancel:value>")
    def index(value):
        return value

    with app.test_request_context():
        with pytest.raises(KeyboardInterrupt):
            url_for("index", value="x")
