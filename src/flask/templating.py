from __future__ import annotations

import typing as t

from jinja2 import BaseLoader
from jinja2 import Environment as BaseEnvironment
from jinja2 import Template
from jinja2 import TemplateNotFound

from .ctx import AppContext
from .globals import app_ctx
from .helpers import stream_with_context
from .signals import before_render_template
from .signals import template_rendered

if t.TYPE_CHECKING:  # pragma: no cover
    from .sansio.app import App
    from .sansio.scaffold import Scaffold

#: The ``(source, filename, uptodate)`` triple returned by a Jinja loader's
#: :meth:`~jinja2.BaseLoader.get_source`.
SourceTuple = tuple[str, str | None, t.Callable[[], bool] | None]


def _default_template_ctx_processor() -> dict[str, t.Any]:
    """Default template context processor.  Replaces the ``request`` and ``g``
    proxies with their concrete objects for faster access.
    """
    ctx = app_ctx._get_current_object()
    rv: dict[str, t.Any] = {"g": ctx.g}

    if ctx.has_request:
        rv["request"] = ctx.request
        # The session proxy cannot be replaced, accessing it gets
        # RequestContext.session, which sets session.accessed.

    return rv


class Environment(BaseEnvironment):
    """Works like a regular Jinja environment but has some additional
    knowledge of how Flask's blueprint works so that it can prepend the
    name of the blueprint to referenced templates if necessary.
    """

    def __init__(self, app: App, **options: t.Any) -> None:
        if "loader" not in options:
            options["loader"] = app.create_global_jinja_loader()
        BaseEnvironment.__init__(self, **options)
        self.app = app


class DispatchingJinjaLoader(BaseLoader):
    """A loader that looks for templates in the application and all
    the blueprint folders.

    The returned ``uptodate`` callable does not only check the mtime of
    the file that was resolved when the template was compiled. It also
    re-runs the dispatch chain, so a layered (for example overlay)
    loader that gains, loses, or replaces the winning template cannot
    keep serving the previously cached template. The loader's own
    mtime rule and any decoding error it raises are preserved.

    .. versionchanged:: 3.2
        The reload check re-resolves the template through the whole
        dispatch chain. A template that moved to a higher-priority
        layer, such as an overlay directory, is no longer shadowed by
        the cached template after the application or its loaders are
        reloaded.
    """

    def __init__(self, app: App) -> None:
        self.app = app

    def get_source(self, environment: BaseEnvironment, template: str) -> SourceTuple:
        if self.app.config["EXPLAIN_TEMPLATE_LOADING"]:
            return self._get_source_explained(environment, template)
        return self._get_source_fast(environment, template)

    def _get_source_explained(
        self, environment: BaseEnvironment, template: str
    ) -> SourceTuple:
        attempts = []
        trv: SourceTuple | None = None
        tr_loader: BaseLoader | None = None

        for srcobj, loader in self._iter_loaders(template):
            try:
                rv = loader.get_source(environment, template)
                if trv is None:
                    trv = rv
                    tr_loader = loader
            except TemplateNotFound:
                rv = None
            attempts.append((loader, srcobj, rv))

        from .debughelpers import explain_template_loading_attempts

        explain_template_loading_attempts(self.app, template, attempts)

        if trv is not None and tr_loader is not None:
            return self._with_reload_check(environment, template, tr_loader, trv)
        raise TemplateNotFound(template)

    def _get_source_fast(
        self, environment: BaseEnvironment, template: str
    ) -> SourceTuple:
        for _srcobj, loader in self._iter_loaders(template):
            try:
                rv = loader.get_source(environment, template)
            except TemplateNotFound:
                continue
            return self._with_reload_check(environment, template, loader, rv)
        raise TemplateNotFound(template)

    def _resolve_source(
        self, environment: BaseEnvironment, template: str
    ) -> tuple[BaseLoader, SourceTuple]:
        """Resolve ``template`` with the same fast dispatch used by
        :meth:`_get_source_fast`, returning the winning loader and its
        source triple.

        Unlike :meth:`get_source` this never enables loading
        explanation, so the reload check does not log or recurse.
        """
        for _srcobj, loader in self._iter_loaders(template):
            try:
                rv = loader.get_source(environment, template)
            except TemplateNotFound:
                continue
            return loader, rv
        raise TemplateNotFound(template)

    def _with_reload_check(
        self,
        environment: BaseEnvironment,
        template: str,
        loader: BaseLoader,
        rv: SourceTuple,
    ) -> SourceTuple:
        """Return a source triple whose ``uptodate`` also validates the
        dispatch resolution captured from ``loader``/``rv``.

        The original ``uptodate`` (typically an mtime comparison) is
        consulted first and keeps its exact semantics, including
        ``OSError`` meaning the file disappeared. The dispatch is then
        re-resolved; a different winning loader or filename means the
        cached template belongs to a stale layer. Exceptions other than
        :class:`TemplateNotFound` from a re-resolved loader (such as a
        decoding error) propagate, matching a fresh load.
        """
        source, filename, uptodate = rv

        def is_up_to_date() -> bool:
            if uptodate is not None and not uptodate():
                return False

            try:
                current_loader, current = self._resolve_source(environment, template)
            except TemplateNotFound:
                # The template is no longer provided by any layer; force
                # a reload so the next load raises TemplateNotFound or
                # resolves another layer.
                return False

            if current_loader is not loader or current[1] != filename:
                return False

            return True

        return source, filename, is_up_to_date

    def _iter_loaders(self, template: str) -> t.Iterator[tuple[Scaffold, BaseLoader]]:
        loader = self.app.jinja_loader
        if loader is not None:
            yield self.app, loader

        for blueprint in self.app.iter_blueprints():
            loader = blueprint.jinja_loader
            if loader is not None:
                yield blueprint, loader

    def list_templates(self) -> list[str]:
        result = set()
        loader = self.app.jinja_loader
        if loader is not None:
            result.update(loader.list_templates())

        for blueprint in self.app.iter_blueprints():
            loader = blueprint.jinja_loader
            if loader is not None:
                for template in loader.list_templates():
                    result.add(template)

        return list(result)


def _render(ctx: AppContext, template: Template, context: dict[str, t.Any]) -> str:
    app = ctx.app
    app.update_template_context(ctx, context)
    before_render_template.send(
        app, _async_wrapper=app.ensure_sync, template=template, context=context
    )
    rv = template.render(context)
    template_rendered.send(
        app, _async_wrapper=app.ensure_sync, template=template, context=context
    )
    return rv


def render_template(
    template_name_or_list: str | Template | list[str | Template],
    **context: t.Any,
) -> str:
    """Render a template by name with the given context.

    :param template_name_or_list: The name of the template to render. If
        a list is given, the first name to exist will be rendered.
    :param context: The variables to make available in the template.
    """
    ctx = app_ctx._get_current_object()
    template = ctx.app.jinja_env.get_or_select_template(template_name_or_list)
    return _render(ctx, template, context)


def render_template_string(source: str, **context: t.Any) -> str:
    """Render a template from the given source string with the given
    context.

    :param source: The source code of the template to render.
    :param context: The variables to make available in the template.
    """
    ctx = app_ctx._get_current_object()
    template = ctx.app.jinja_env.from_string(source)
    return _render(ctx, template, context)


def _stream(
    ctx: AppContext, template: Template, context: dict[str, t.Any]
) -> t.Iterator[str]:
    app = ctx.app
    app.update_template_context(ctx, context)
    before_render_template.send(
        app, _async_wrapper=app.ensure_sync, template=template, context=context
    )

    def generate() -> t.Iterator[str]:
        yield from template.generate(context)
        template_rendered.send(
            app, _async_wrapper=app.ensure_sync, template=template, context=context
        )

    return stream_with_context(generate())


def stream_template(
    template_name_or_list: str | Template | list[str | Template],
    **context: t.Any,
) -> t.Iterator[str]:
    """Render a template by name with the given context as a stream.
    This returns an iterator of strings, which can be used as a
    streaming response from a view.

    :param template_name_or_list: The name of the template to render. If
        a list is given, the first name to exist will be rendered.
    :param context: The variables to make available in the template.

    .. versionadded:: 2.2
    """
    ctx = app_ctx._get_current_object()
    template = ctx.app.jinja_env.get_or_select_template(template_name_or_list)
    return _stream(ctx, template, context)


def stream_template_string(source: str, **context: t.Any) -> t.Iterator[str]:
    """Render a template from the given source string with the given
    context as a stream. This returns an iterator of strings, which can
    be used as a streaming response from a view.

    :param source: The source code of the template to render.
    :param context: The variables to make available in the template.

    .. versionadded:: 2.2
    """
    ctx = app_ctx._get_current_object()
    template = ctx.app.jinja_env.from_string(source)
    return _stream(ctx, template, context)
