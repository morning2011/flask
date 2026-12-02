"""本地 WSGI 调用验证：流式响应生成器的客户端断开 / 生成器异常语义。

本脚本不依赖 pytest，直接以 PEP 3333 WSGI 服务器的身份驱动 Flask 应用：
  * 调用 app(environ, start_response) 取得 app_iter（此时 start_response 已记录状态码/头）；
  * 逐块迭代；
  * 在正常结束、写失败（模拟客户端断开）或迭代抛异常后，于 finally 中调用
    app_iter.close() —— 与 werkzeug.serving.WSGIRequestHandler.execute 的契约一致
    （.venv/.../werkzeug/serving.py:331-368）。

另含一个真实 loopback WSGI 服务器 + 裸 socket 早断开的实验，证明真实服务器在
客户端断开时同样会走到 close 链并释放生成器资源。

运行：.venv/bin/python analysis_verify/verify_stream_wsgi.py
"""

from __future__ import annotations

import logging
import socket
import threading
import time
from dataclasses import dataclass, field

import flask
from flask import Flask, Response, stream_with_context
from werkzeug.test import EnvironBuilder

# 静默分发期 500 的预期 ERROR 日志（信号 got_request_exception 仍会记录）。
logging.getLogger("flask.app").setLevel(logging.CRITICAL)


def exc_name(exc: BaseException | None) -> str:
    return type(exc).__name__ if exc is not None else "None"


@dataclass
class Resource:
    """模拟需要确定性释放的资源（数据库连接 / 文件 / 上游流）。"""

    name: str
    trace: "Trace"
    closed: bool = False

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.trace.event(f"resource.close({self.name})")


@dataclass
class Trace:
    events: list[str] = field(default_factory=list)
    resources: dict[str, Resource] = field(default_factory=dict)
    signals: list[str] = field(default_factory=list)
    released: threading.Event = field(default_factory=threading.Event)

    def event(self, msg: str) -> None:
        self.events.append(msg)

    def log(self, title: str) -> None:
        print(f"    {' | '.join(self.events) if self.events else '(no events)'}")


def tracked_generator(
    trace: Trace,
    res: Resource,
    n: int = 5,
    *,
    boom_at: int | None = None,
    boom_message: str = "generator-boom",
    touch_request: bool = False,
    slow: float = 0.0,
) -> object:
    """带 try/except GeneratorExit/finally 埋点的流式生成器。"""
    trace.event("gen:enter")
    try:
        if touch_request:
            try:
                path = flask.request.path
                trace.event(f"gen:request-access=ok:{path}")
            except BaseException as e:  # noqa: BLE001 - 记录代理失效
                trace.event(f"gen:request-access=FAIL:{type(e).__name__}")
        for i in range(n):
            if slow:
                time.sleep(slow)
            trace.event(f"gen:yield-{i}")
            yield f"chunk-{i}\n".encode()
            if boom_at is not None and i == boom_at:
                trace.event(f"gen:raise-RuntimeError({boom_message})")
                raise RuntimeError(boom_message)
        trace.event("gen:loop-done")
    except GeneratorExit:
        trace.event("gen:except-GeneratorExit")
        raise
    finally:
        res.close()
        trace.event("gen:finally")
        trace.released.set()


def create_app(trace: Trace, *, socket_mode: bool = False) -> Flask:
    app = Flask(__name__)
    app.config["DEBUG"] = False
    app.config["TESTING"] = False
    app.config["PROPAGATE_EXCEPTIONS"] = False

    @app.teardown_request
    def _teardown_request(exc: BaseException | None) -> None:
        suffix = f" {exc}" if exc is not None and str(exc) else ""
        trace.event(f"teardown_request[exc={exc_name(exc)}]{suffix}")

    @app.teardown_appcontext
    def _teardown_appcontext(exc: BaseException | None) -> None:
        suffix = f" {exc}" if exc is not None and str(exc) else ""
        trace.event(f"teardown_appcontext[exc={exc_name(exc)}]{suffix}")

    @flask.got_request_exception.connect_via(app)
    def _on_got_exc(sender: Flask, exception: BaseException, **_: object) -> None:
        trace.signals.append(f"got_request_exception:{type(exception).__name__}:{exception}")
        trace.event(f"signal:got_request_exception[{type(exception).__name__}] {exception}")

    def new_resource(name: str) -> Resource:
        r = Resource(name, trace)
        trace.resources[name] = r
        return r

    @app.get("/ctx/ok")
    def ctx_ok() -> Response:
        res = new_resource("ctx-ok")
        body = stream_with_context(tracked_generator(trace, res))
        resp = Response(body)
        resp.call_on_close(lambda: trace.event("Response.call_on_close"))
        return resp

    @app.get("/ctx/disconnect")
    def ctx_disconnect() -> Response:
        res = new_resource("ctx-disconnect")
        body = stream_with_context(tracked_generator(trace, res, n=20))
        resp = Response(body)
        resp.call_on_close(lambda: trace.event("Response.call_on_close"))
        return resp

    @app.get("/ctx/boom")
    def ctx_boom() -> Response:
        res = new_resource("ctx-boom")
        body = stream_with_context(
            tracked_generator(trace, res, n=3, boom_at=0)
        )
        resp = Response(body)
        resp.call_on_close(lambda: trace.event("Response.call_on_close"))
        return resp

    @app.get("/bare/ok")
    def bare_ok() -> Response:
        res = new_resource("bare-ok")
        # 注意：故意不使用 stream_with_context。
        return Response(tracked_generator(trace, res, touch_request=True))

    @app.get("/bare/boom")
    def bare_boom() -> Response:
        res = new_resource("bare-boom")
        return Response(
            tracked_generator(trace, res, n=3, boom_at=0, boom_message="bare-boom")
        )

    @app.get("/dispatch/boom")
    def dispatch_boom() -> Response:
        raise RuntimeError("dispatch-boom")

    if socket_mode:

        @app.get("/sse")
        def sse() -> Response:
            res = new_resource("sse")
            body = stream_with_context(
                tracked_generator(trace, res, n=200, slow=0.02)
            )
            return Response(body)

    return app


@dataclass
class ServeResult:
    status: str | None
    headers: list[tuple[str, str]]
    chunks: list[bytes]
    server_exc: BaseException | None
    close_exc: BaseException | None
    ctx_active_after_app_return: bool
    ctx_active_after_close: bool
    write_calls: int


def serve_like_wsgi_server(
    app: Flask,
    path: str,
    *,
    fail_write_on_chunk: int | None = None,
) -> ServeResult:
    """按 WSGI 服务器契约驱动一次调用；fail_write_on_chunk 模拟写 socket 时断开。"""
    environ = EnvironBuilder(path=path).get_environ()
    state: dict[str, object] = {"status": None, "headers": [], "write": None, "write_calls": 0}

    def start_response(status: str, headers: list[tuple[str, str]], exc_info=None):  # noqa: ANN001
        state["status"] = status
        state["headers"] = list(headers)

        def write(data: bytes) -> None:
            idx = int(state["write_calls"])
            state["write_calls"] = idx + 1
            if fail_write_on_chunk is not None and idx == fail_write_on_chunk:
                raise BrokenPipeError("[harness] simulated client disconnect on write")

        state["write"] = write
        return write

    app_iter = app(environ, start_response)  # type: ignore[arg-type]
    active_after_return = flask.has_app_context()

    chunks: list[bytes] = []
    server_exc: BaseException | None = None
    close_exc: BaseException | None = None
    try:
        for data in app_iter:
            chunks.append(bytes(data))
            assert state["write"] is not None
            state["write"](data)  # type: ignore[call-arg]
    except BaseException as e:  # noqa: BLE001 - 记录迭代/写入侧任何异常
        server_exc = e
    finally:
        close = getattr(app_iter, "close", None)
        if close is not None:
            try:
                close()
            except BaseException as e:  # noqa: BLE001
                close_exc = e

    return ServeResult(
        status=state["status"],  # type: ignore[arg-type]
        headers=state["headers"],  # type: ignore[arg-type]
        chunks=chunks,
        server_exc=server_exc,
        close_exc=close_exc,
        ctx_active_after_app_return=active_after_return,
        ctx_active_after_close=flask.has_app_context(),
        write_calls=int(state["write_calls"]),
    )


PASS: list[str] = []
FAIL: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    mark = "PASS" if cond else "FAIL"
    print(f"    [{mark}] {name}" + (f" -- {detail}" if detail and not cond else ""))
    if detail and cond:
        print(f"           {detail}")


def section(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def run_matrix() -> None:
    # ---------- S1 主路径：stream_with_context + 正常耗尽 ----------
    section("S1 主路径：/ctx/ok 正常迭代耗尽，服务器最后调用 close()")
    trace = Trace()
    app = create_app(trace)
    r = serve_like_wsgi_server(app, "/ctx/ok")
    print(f"  status={r.status!r}  chunks={[c.decode().strip() for c in r.chunks]}")
    print(f"  server_exc={r.server_exc!r}  close_exc={r.close_exc!r}")
    print(f"  ctx after app() return={r.ctx_active_after_app_return}  "
          f"after close={r.ctx_active_after_close}")
    print("  event trace:")
    for e in trace.events:
        print(f"      {e}")
    check("S1 状态码在迭代前已固定为 200", r.status == "200 OK", r.status)
    check("S1 五块全部送达", r.chunks == [f"chunk-{i}\n".encode() for i in range(5)])
    check("S1 迭代与 close 均无异常", r.server_exc is None and r.close_exc is None,
          f"server={r.server_exc!r} close={r.close_exc!r}")
    check("S1 生成器资源在 finally 中释放", trace.resources["ctx-ok"].closed)
    check("S1 app() 返回后 ctx 仍被嵌套 push 保留", r.ctx_active_after_app_return is True)
    check("S1 close/耗尽后 ctx 已重置", r.ctx_active_after_close is False)
    check("S1 teardown_request 以 exc=None 恰好执行一次",
          trace.events.count("teardown_request[exc=None]") == 1,
          str([e for e in trace.events if e.startswith("teardown_request")]))
    i_fin = trace.events.index("gen:finally")
    i_td = trace.events.index("teardown_request[exc=None]")
    i_tdapp = trace.events.index("teardown_appcontext[exc=None]")
    i_oclose = trace.events.index("Response.call_on_close")
    check("S1 顺序: 生成器 finally(资源释放) -> teardown_request -> teardown_appcontext -> Response.on_close",
          i_fin < i_td < i_tdapp < i_oclose, f"{i_fin}<{i_td}<{i_tdapp}<{i_oclose}")

    # ---------- S2 边界路径 A：客户端断开（写第 2 块时 BrokenPipe）→ close ----------
    section("S2 边界路径A：/ctx/disconnect 写中途 BrokenPipe（客户端断开），finally 调 close()")
    trace = Trace()
    app = create_app(trace)
    r = serve_like_wsgi_server(app, "/ctx/disconnect", fail_write_on_chunk=1)
    print(f"  status={r.status!r}  produced chunks={len(r.chunks)}  write_calls={r.write_calls}")
    print(f"  server_exc={type(r.server_exc).__name__}: {r.server_exc}")
    print(f"  close_exc={r.close_exc!r}")
    print(f"  ctx after app() return={r.ctx_active_after_app_return}  "
          f"after close={r.ctx_active_after_close}")
    print("  event trace (前 12 条 + 清理段):")
    for e in trace.events[:12]:
        print(f"      {e}")
    print("      ...")
    for e in trace.events:
        if "GeneratorExit" in e or "resource.close" in e or e.startswith("teardown") or "call_on_close" in e:
            print(f"      {e}")
    check("S2 start_response 仍记录 200（断开发生在头已发出之后）", r.status == "200 OK", r.status)
    check("S2 服务器侧观察到 BrokenPipeError",
          isinstance(r.server_exc, BrokenPipeError), repr(r.server_exc))
    check("S2 close() 本身不抛异常（teardown 全部成功）", r.close_exc is None, repr(r.close_exc))
    check("S2 断开后生成器资源被确定性释放", trace.resources["ctx-disconnect"].closed)
    check("S2 生成器收到 GeneratorExit", "gen:except-GeneratorExit" in trace.events)
    check("S2 teardown_request 收到 GeneratorExit",
          "teardown_request[exc=GeneratorExit]" in trace.events,
          str([e for e in trace.events if e.startswith("teardown")]))
    check("S2 teardown_appcontext 收到 GeneratorExit",
          "teardown_appcontext[exc=GeneratorExit]" in trace.events)
    check("S2 close 后 contextvar 已复位", r.ctx_active_after_close is False)
    i_ge = trace.events.index("gen:except-GeneratorExit")
    i_rc = trace.events.index("resource.close(ctx-disconnect)")
    i_td = trace.events.index("teardown_request[exc=GeneratorExit]")
    check("S2 顺序: GeneratorExit 注入 -> 资源 close -> teardown(GeneratorExit)",
          i_ge < i_rc < i_td, f"{i_ge}<{i_rc}<{i_td}")

    # ---------- S3 边界路径 B：流式生成器自身抛异常 ----------
    section("S3 边界路径B：/ctx/boom 生成器产出首块后抛 RuntimeError")
    trace = Trace()
    app = create_app(trace)
    r = serve_like_wsgi_server(app, "/ctx/boom")
    print(f"  status={r.status!r}  chunks={[c.decode().strip() for c in r.chunks]}")
    print(f"  server_exc={type(r.server_exc).__name__}: {r.server_exc}")
    print(f"  close_exc={r.close_exc!r}")
    print("  event trace:")
    for e in trace.events:
        print(f"      {e}")
    check("S3 状态码仍是 200（start_response 先于迭代，流内异常无法改状态行）",
          r.status == "200 OK", r.status)
    check("S3 迭代侧收到原始 RuntimeError（未被包装）",
          isinstance(r.server_exc, RuntimeError) and str(r.server_exc) == "generator-boom",
          repr(r.server_exc))
    check("S3 生成器资源在异常展开中释放", trace.resources["ctx-boom"].closed)
    check("S3 teardown_request 收到流内 RuntimeError",
          any(e.startswith("teardown_request[exc=RuntimeError]") and "generator-boom" in e
              for e in trace.events),
          str([e for e in trace.events if e.startswith("teardown_request")]))
    check("S3 异常后 close() 幂等无异常", r.close_exc is None, repr(r.close_exc))

    # ---------- S4 对照：裸生成器（无 stream_with_context）正常耗尽 ----------
    section("S4 对照路径：/bare/ok 裸生成器（无 stream_with_context）")
    trace = Trace()
    app = create_app(trace)
    r = serve_like_wsgi_server(app, "/bare/ok")
    print(f"  status={r.status!r}  chunks={[c.decode().strip() for c in r.chunks]}")
    print(f"  ctx after app() return={r.ctx_active_after_app_return}  "
          f"after close={r.ctx_active_after_close}")
    print("  event trace:")
    for e in trace.events:
        print(f"      {e}")
    check("S4 app() 返回时请求上下文已完整 pop（teardown 已执行）",
          r.ctx_active_after_app_return is False)
    check("S4 生成器内访问 flask.request 得到 RuntimeError（代理已失效）",
          "gen:request-access=FAIL:RuntimeError" in trace.events)
    check("S4 teardown_request(None) 先于生成器任何代码执行",
          trace.events.index("teardown_request[exc=None]")
          < trace.events.index("gen:enter"),
          f"td={trace.events.index('teardown_request[exc=None]')} "
          f"gen={trace.events.index('gen:enter')}")
    check("S4 资源仍在生成器 finally 中释放", trace.resources["bare-ok"].closed)
    check("S4 teardown 只执行一次且 exc=None",
          trace.events.count("teardown_request[exc=None]") == 1)

    # ---------- S4b 对照：裸生成器流内异常 ----------
    section("S4b 对照路径：/bare/boom 裸生成器流内抛异常（teardown 早已以 None 执行）")
    trace = Trace()
    app = create_app(trace)
    r = serve_like_wsgi_server(app, "/bare/boom")
    print(f"  status={r.status!r}  chunks={[c.decode().strip() for c in r.chunks]}")
    print(f"  server_exc={type(r.server_exc).__name__}: {r.server_exc}")
    print("  event trace:")
    for e in trace.events:
        print(f"      {e}")
    td_events = [e for e in trace.events if e.startswith("teardown_request")]
    check("S4b 状态码仍为 200", r.status == "200 OK", r.status)
    check("S4b 迭代侧收到 bare-boom",
          isinstance(r.server_exc, RuntimeError) and str(r.server_exc) == "bare-boom",
          repr(r.server_exc))
    check("S4b 资源释放", trace.resources["bare-boom"].closed)
    check("S4b teardown_request 仅以 exc=None 执行一次，流内异常不会回传 teardown",
          td_events == ["teardown_request[exc=None]"], str(td_events))

    # ---------- S5 主路径的错误分支：分发期异常 → 500 ----------
    section("S5 分发期异常：/dispatch/boom（响应尚未开始，错误处理接管状态码）")
    trace = Trace()
    app = create_app(trace)
    r = serve_like_wsgi_server(app, "/dispatch/boom")
    print(f"  status={r.status!r}")
    print(f"  chunks={[c[:60] for c in r.chunks]}")
    print(f"  server_exc={r.server_exc!r}  close_exc={r.close_exc!r}")
    print("  signals:", trace.signals)
    print("  event trace:")
    for e in trace.events:
        print(f"      {e}")
    check("S5 分发期异常经 handle_exception 成为 500",
          r.status == "500 INTERNAL SERVER ERROR", r.status)
    check("S5 发送 got_request_exception 信号",
          any("dispatch-boom" in s for s in trace.signals), str(trace.signals))
    check("S5 wsgi_app 的 finally 以原始异常调用 teardown_request",
          any(e.startswith("teardown_request[exc=RuntimeError]") and "dispatch-boom" in e
              for e in trace.events),
          str([e for e in trace.events if e.startswith("teardown_request")]))
    check("S5 500 响应体正常迭代、close 无异常",
          r.server_exc is None and r.close_exc is None,
          f"{r.server_exc!r}/{r.close_exc!r}")


def run_socket_disconnect() -> None:
    section("S6 真实 loopback WSGI 服务器：裸 socket 读取首段后断开（真实客户端断开）")
    trace = Trace()
    app = create_app(trace, socket_mode=True)

    from werkzeug.serving import make_server

    server = make_server("127.0.0.1", 0, app, threaded=True)
    port = server.server_port
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    client_exc: BaseException | None = None
    got = b""
    try:
        deadline = time.time() + 5
        sock = None
        while time.time() < deadline and sock is None:
            try:
                sock = socket.create_connection(("127.0.0.1", port), timeout=1)
            except OSError:
                time.sleep(0.05)
        assert sock is not None
        sock.settimeout(2)
        sock.sendall(
            f"GET /sse HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n".encode()
        )
        try:
            while b"\r\n\r\n" not in got and len(got) < 8192:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                got += chunk
            try:
                got += sock.recv(4096)
            except (socket.timeout, OSError):
                pass
        finally:
            # 客户端主动断开（不读完响应体）。
            sock.close()
    except BaseException as e:  # noqa: BLE001
        client_exc = e
    finally:
        released = trace.released.wait(10)
        server.shutdown()
        server.server_close()
        t.join(timeout=5)

    first_line = got.split(b"\r\n", 1)[0] if got else b"(none)"
    print(f"  client side exception: {client_exc!r}")
    print(f"  client received {len(got)} bytes; status line: {first_line!r}")
    print(f"  generator resource released event: {released}")
    print("  关键服务端事件:")
    for e in trace.events:
        if (
            e.startswith("gen:yield-0")
            or "GeneratorExit" in e
            or "resource.close" in e
            or e.startswith("gen:finally")
            or e.startswith("teardown")
        ):
            print(f"      {e}")
    check("S6 裸 socket 客户端无异常退出", client_exc is None, repr(client_exc))
    check("S6 客户端确实收到了响应头/首批数据", b"HTTP/1.1 200" in got[:200], got[:120])
    check("S6 真实服务器在客户端断开后经 close 链释放生成器资源", released)
    check("S6 真实断开路径中 teardown 收到 GeneratorExit",
          any(e.startswith("teardown_request[exc=GeneratorExit]") for e in trace.events),
          str([e for e in trace.events if e.startswith("teardown_request")]))


def main() -> int:
    run_matrix()
    run_socket_disconnect()

    print("\n" + "#" * 78)
    print(f"ASSERT SUMMARY: {len(PASS)} passed, {len(FAIL)} failed")
    for n in FAIL:
        print(f"  FAILED: {n}")
    print("#" * 78)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
