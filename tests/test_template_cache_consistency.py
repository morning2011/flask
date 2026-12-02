"""Regression tests for template loader cache coherence with overlay
directories and application reload.

The combination of the Jinja template cache, a layered (overlay)
template directory, and reloading the application must not let a stale
cached template shadow a modified template. The mtime-based reload
rule of the underlying filesystem loaders and the propagation of
template decoding errors are preserved.
"""

from __future__ import annotations

import os
import time

import pytest
from jinja2 import ChoiceLoader
from jinja2 import FileSystemBytecodeCache
from jinja2 import FileSystemLoader

import flask
from flask.templating import DispatchingJinjaLoader


def _make_overlay_app(
    tmp_path,
    *,
    auto_reload: bool = True,
    explain: bool = False,
) -> tuple[flask.Flask, os.PathLike[str], os.PathLike[str]]:
    """Create an app whose global dispatcher routes through an overlay
    directory first and a base directory second.

    The overlay chain is installed as the app's ``jinja_loader``, so the
    normal :class:`~flask.templating.DispatchingJinjaLoader` remains the
    Jinja environment loader and performs the dispatch.
    """
    overlay = tmp_path / "overlay" / "templates"
    base = tmp_path / "base" / "templates"
    overlay.mkdir(parents=True, exist_ok=True)
    base.mkdir(parents=True, exist_ok=True)
    (base / "page.html").write_text("base v1", encoding="utf-8")

    app = flask.Flask(
        "template_cache_coherence", root_path=os.fspath(tmp_path / "base")
    )
    app.config["TEMPLATES_AUTO_RELOAD"] = auto_reload
    app.config["EXPLAIN_TEMPLATE_LOADING"] = explain
    app.jinja_loader = ChoiceLoader(
        [FileSystemLoader(os.fspath(overlay)), FileSystemLoader(os.fspath(base))]
    )
    return app, overlay, base


def _render(app: flask.Flask, name: str = "page.html") -> str:
    with app.app_context():
        return flask.render_template(name)


def _bump_mtime(path: os.PathLike[str]) -> None:
    future = time.time() + 3600
    os.utime(path, (future, future))


def test_dispatcher_keeps_loader_source_contract(tmp_path):
    app, overlay, base = _make_overlay_app(tmp_path)
    (overlay / "page.html").write_text("overlay v1", encoding="utf-8")

    env = app.jinja_env
    loader = env.loader
    assert isinstance(loader, DispatchingJinjaLoader)

    source, filename, uptodate = loader.get_source(env, "page.html")
    assert source == "overlay v1"
    assert filename == os.path.normpath(os.fspath(overlay / "page.html"))
    assert callable(uptodate)
    assert uptodate() is True


def test_overlay_added_after_cache_is_not_shadowed(tmp_path):
    app, overlay, base = _make_overlay_app(tmp_path)

    # Initially only the base layer has the template, so the cache is
    # bound to the base resolution.
    assert _render(app) == "base v1"

    # A modified template appears in the higher-priority overlay layer.
    (overlay / "page.html").write_text("overlay v2", encoding="utf-8")

    # The old cached base template must not shadow the new overlay one.
    assert _render(app) == "overlay v2"
    # The refreshed cache stays coherent on subsequent renders.
    assert _render(app) == "overlay v2"


def test_overlay_modified_in_place_uses_mtime(tmp_path):
    app, overlay, base = _make_overlay_app(tmp_path)
    page = overlay / "page.html"
    page.write_text("overlay v1", encoding="utf-8")

    assert _render(app) == "overlay v1"

    page.write_text("overlay v2", encoding="utf-8")
    _bump_mtime(page)

    # The filesystem loader's mtime rule is still the reload trigger.
    assert _render(app) == "overlay v2"


def test_overlay_removed_falls_back_to_base(tmp_path):
    app, overlay, base = _make_overlay_app(tmp_path)
    page = overlay / "page.html"
    page.write_text("overlay v1", encoding="utf-8")

    assert _render(app) == "overlay v1"

    page.unlink()

    # The cached overlay resolution is invalid and dispatch falls through
    # to the base layer instead of serving a missing/stale template.
    assert _render(app) == "base v1"


def test_explained_loading_uses_same_coherence(tmp_path):
    app, overlay, base = _make_overlay_app(tmp_path, explain=True)

    assert _render(app) == "base v1"

    (overlay / "page.html").write_text("overlay explained v2", encoding="utf-8")

    # The explained dispatch path wraps the same reload check as the
    # fast path and reports the fresh resolution.
    assert _render(app) == "overlay explained v2"


def test_client_request_chain_sees_overlay_update(tmp_path):
    app, overlay, base = _make_overlay_app(tmp_path)

    @app.route("/")
    def index():
        return flask.render_template("page.html")

    client = app.test_client()
    assert client.get("/").data == b"base v1"

    (overlay / "page.html").write_text("overlay client v2", encoding="utf-8")

    rv = client.get("/")
    assert rv.status_code == 200
    assert rv.data == b"overlay client v2"


def test_native_dispatch_layer_switch_app_over_blueprint(tmp_path):
    """Flask's own dispatch layers the application loader before each
    blueprint loader; an application template added later must take
    over from a blueprint template cached first.
    """
    app_dir = tmp_path / "app_templates"
    bp_dir = tmp_path / "bp_templates"
    app_dir.mkdir()
    bp_dir.mkdir()
    (bp_dir / "page.html").write_text("blueprint v1", encoding="utf-8")

    app = flask.Flask(
        __name__,
        template_folder=os.fspath(app_dir),
        root_path=os.fspath(tmp_path),
    )
    app.config["TEMPLATES_AUTO_RELOAD"] = True
    blueprint = flask.Blueprint("layer_bp", __name__, template_folder=os.fspath(bp_dir))
    app.register_blueprint(blueprint)

    with app.app_context():
        assert flask.render_template("page.html") == "blueprint v1"

        (app_dir / "page.html").write_text("app overlay v2", encoding="utf-8")

        assert flask.render_template("page.html") == "app overlay v2"


def test_bytecode_cache_coherent_with_overlay_and_app_reload(tmp_path):
    cache_dir = tmp_path / "bytecode"
    cache_dir.mkdir()

    app1, overlay, base = _make_overlay_app(tmp_path)
    page = overlay / "page.html"
    page.write_text("overlay bc v1", encoding="utf-8")
    app1.jinja_env.bytecode_cache = FileSystemBytecodeCache(
        os.fspath(cache_dir), "%s.cache"
    )

    assert _render(app1) == "overlay bc v1"
    assert any(cache_dir.glob("*.cache"))

    # Modify the overlay template while the bytecode cache is active.
    page.write_text("overlay bc v2", encoding="utf-8")
    _bump_mtime(page)
    assert _render(app1) == "overlay bc v2"

    # Simulate an application reload: a new application/environment with
    # a fresh bytecode cache wrapper pointing at the same cache directory.
    app2, _overlay2, _base2 = _make_overlay_app(tmp_path)
    app2.jinja_env.bytecode_cache = FileSystemBytecodeCache(
        os.fspath(cache_dir), "%s.cache"
    )
    page.write_text("overlay bc v3", encoding="utf-8")
    _bump_mtime(page)

    assert _render(app2) == "overlay bc v3"


def test_invalid_encoding_in_winning_overlay_propagates(tmp_path):
    app, overlay, base = _make_overlay_app(tmp_path)
    page = overlay / "page.html"
    page.write_text("overlay valid v1", encoding="utf-8")

    assert _render(app) == "overlay valid v1"

    # A decoding error in the modified winning template must surface with
    # the same UnicodeDecodeError as a cold load, not be hidden by the
    # cached source.
    page.write_bytes(b"overlay bad \xff\xfe v2")

    with pytest.raises(UnicodeDecodeError):
        _render(app)

    # Once the file is valid again, rendering recovers and serves it.
    page.write_text("overlay recovered v3", encoding="utf-8")
    _bump_mtime(page)
    assert _render(app) == "overlay recovered v3"


def test_stream_template_overlay_coherence(tmp_path):
    app, overlay, base = _make_overlay_app(tmp_path)

    with app.app_context():
        assert "".join(flask.stream_template("page.html")) == "base v1"

        (overlay / "page.html").write_text("overlay stream v2", encoding="utf-8")

        chunks = "".join(flask.stream_template("page.html"))

    assert chunks == "overlay stream v2"


def test_stream_cancellation_leaves_cache_coherent(tmp_path):
    app, overlay, base = _make_overlay_app(tmp_path)
    (base / "multi.html").write_text(
        "{% for i in range(50) %}line {{ i }}\n{% endfor %}",
        encoding="utf-8",
    )

    with app.app_context():
        stream = flask.stream_template("multi.html")
        first = next(stream)
        # The first chunk is the literal text before the loop variable.
        assert first == "line "
        # Simulate the client disconnecting / the WSGI server closing the
        # response iterator early.
        stream.close()

        # The cancellation boundary must not leave loader or cache state
        # broken: subsequent renders still resolve and reload correctly.
        assert flask.render_template("page.html") == "base v1"

        (overlay / "page.html").write_text("overlay after cancel", encoding="utf-8")
        assert flask.render_template("page.html") == "overlay after cancel"


def test_app_reload_fresh_environment_sees_modified_template(tmp_path):
    app1, overlay, base = _make_overlay_app(tmp_path, auto_reload=False)

    assert _render(app1) == "base v1"

    (overlay / "page.html").write_text("overlay reload v2", encoding="utf-8")

    # A reloaded application builds a new environment and loader cache;
    # it must observe the modified overlay even with auto_reload off.
    app2, _overlay2, _base2 = _make_overlay_app(tmp_path, auto_reload=False)
    assert _render(app2) == "overlay reload v2"
