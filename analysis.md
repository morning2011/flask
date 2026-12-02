# 流式响应生成器的客户端断开语义 —— close / teardown / 状态码责任边界技术分析

| 项 | 内容 |
|---|---|
| 工作区 | `/srv/fb2/morning2011/0050-flask-3-bd91d3f1`（分支 `task/50`，基线提交 `49943b5`） |
| 框架版本 | Flask `3.2.0.dev0`（以 editable 方式安装，源码即 `src/flask/`） |
| WSGI 组件 | Werkzeug `3.1.8`（`uv.lock:1635-1636` 锁定，安装于 `.venv/lib/python3.12/site-packages/werkzeug/`） |
| 运行时 | Python 3.12.3（`.venv`） |
| 验证产物 | `analysis_verify/verify_stream_wsgi.py`、`analysis_verify/run_output.txt`（39 项断言全过）、`analysis_verify/run_stderr.txt` |
| 交叉验证 | 上游 `tests/test_helpers.py::TestStreaming` 5 项全过；`tests/test_appctx.py` + `tests/test_reqctx.py` 25 项全过 |

---

## 0. 边界结论（先给答案）

流式响应的生命周期被 WSGI 协议切成两段，责任边界随之三分：

1. **`close`（迭代器关闭）的责任主体是 WSGI 服务器/驱动方，不是 Flask。** 按 PEP 3333，服务器必须在请求正常结束、迭代中应用出错、浏览器提前断开三种情况下，都调用返回迭代器的 `close()`（PEP 3333 原文见 §7）。Flask/Werkzeug 把资源释放挂在一条关闭链上：`ClosingIterator.close()`（`werkzeug/wsgi.py:272-274`）→ 编码生成器关闭 → `Response.close()`（`werkzeug/wrappers/response.py:395-405`）→ 流式包装生成器/用户生成器收到 `GeneratorExit` → 用户 `finally` 释放资源。**用户生成器自己的 `finally` 是资源释放的第一责任点，`close()` 是它的确定性触发源。**

2. **`teardown`（Flask 上下文清理）的责任主体是 `AppContext.pop()`（`src/flask/ctx.py:446-504`），但触发时点取决于视图是否使用 `stream_with_context`。** 本基线是 Flask 3.2 新合并的 `AppContext` + 引用计数 push 语义（`src/flask/ctx.py:286-298` 的 `versionchanged` 标注，基线 HEAD `49943b5` 正是该签名变更的文档提交）：
   - **裸生成器**：`Flask.wsgi_app` 的 `finally` 在 `return response(...)` 之后、服务器开始迭代之前就执行 `ctx.pop(error)`，计数 1→0，`teardown_request`/`teardown_appcontext`/`request.close()` 全部立即跑完（实测 S4：teardown 事件早于生成器 `gen:enter`）。此时传给 teardown 的 `exc` 是分发期异常（成功则 `None`）；**流中途的断开 `GeneratorExit` 或生成器异常不会回传 teardown**（实测 S4b）。
   - **`stream_with_context` 包装路径**：包装器在视图内被预驱动到哨兵 `yield None`，期间 `with ctx:` 对同一上下文二次 `push()`（计数 2）；`wsgi_app` 的 pop 只把计数降到 1 并提前返回（`src/flask/ctx.py:481-484`）。真正的 pop/teardown 被延迟到包装生成器耗尽或被 `close()` 时，在 `with ctx:` 的 `__exit__` 中发生（`src/flask/helpers.py:133-141` + `src/flask/ctx.py:510-516`），因此 teardown 能收到流的真实终止原因：正常结束 `None`（S1）、客户端断开 `GeneratorExit`（S2、S6）、生成器异常（S3）。

3. **状态码的责任边界在 `start_response` 提交点之前，与迭代/close/teardown 无关。** 状态码由分发与定型阶段决定：视图返回值经 `Flask.make_response`（`src/flask/app.py:1267`、`src/flask/app.py:1078`）或分发期异常经 `handle_exception` 变成 500（`src/flask/app.py:916-971`）；Werkzeug `Response.__call__` 在**返回迭代器之前**调用 `start_response(status, headers)`（`werkzeug/wrappers/response.py:576-578`）。此后无论客户端断开还是生成器抛异常，状态行都已是 `200 OK`，没有任何合法通道改写它（官方文档明示 “Headers cannot be changed after the streaming response starts”，`docs/patterns/streaming.rst:14-23`）。只有 `start_response` 之前的分发期异常能产生 `500`（实测 S5）。

本地 WSGI 调用实测（脚本以服务器身份驱动，39/39 断言通过；另加真实 loopback socket 断开实验 S6）证明：**两条边界路径上，生成器资源都经由 close 链确定性释放；包装路径下 teardown 携带正确的终止异常；状态码在所有流内终止场景下均保持 200。**

---

## 1. 调用链与对象状态总览

### 1.1 完整调用链（含本基线的关键分叉）

```
WSGI 服务器（wsgiref / werkzeug.serving / gunicorn / uWSGI / waitress …）
│
├─ app(environ, start_response)                         Flask.__call__        src/flask/app.py:1679-1686
│  └─ Flask.wsgi_app                                    src/flask/app.py:1627
│     ├─ ctx = self.request_context(environ)            src/flask/app.py:1653 → :1562-1576
│     │     └─ AppContext.from_environ(...)             src/flask/ctx.py:339-348
│     │        （一个合并的 AppContext/RequestContext；_push_count=0，_cv_token=None）
│     ├─ ctx.push()                                     src/flask/app.py:1657
│     │     └─ count=1；_cv_app.set(ctx) 得 token       src/flask/ctx.py:428-433
│     │        （打开 session、match_request 路由、发 appcontext_pushed）
│     ├─ response = self.full_dispatch_request(ctx)     src/flask/app.py:1658 / :1023-1054
│     │     ├─ request_started 信号；preprocess_request（before_request）
│     │     ├─ dispatch_request(ctx) → 视图函数         src/flask/app.py:1007-1021
│     │     │     └─ 视图内：Response(generator)        src/flask/app.py:1267 make_response
│     │     │           Flask.Response 仅继承 Werkzeug   src/flask/wrappers.py:222-242
│     │     │     └─ 若使用 stream_with_context(gen)：   src/flask/helpers.py:63-148
│     │     │           wrapped_g = generator(); next(wrapped_g)   helpers.py:146-147
│     │     │           （预驱动到 `with ctx:` 内的哨兵 yield None，helpers.py:133-134）
│     │     │           → ctx.push() 计数 1→2（token 已存在，直接返回，ctx.py:430-431）
│     │     └─ finalize_request → process_response（after_request）
│     │            + request_finished 信号              src/flask/app.py:1078-1083
│     ├─ return response(environ, start_response)        src/flask/app.py:1665
│     │     └─ Werkzeug Response.__call__               werkzeug/wrappers/response.py:566-578
│     │           ├─ app_iter = get_app_iter(environ)    response.py:563 / :520-545
│     │           │     ├─ iter_encoded() = _iter_encoded(self.response)
│     │           │     │                              response.py:358-367 / :31-36
│     │           │     └─ ClosingIterator(iterable, self.close)
│     │           │                              response.py:545；wsgi.py:247-264
│     │           │     回调表 = [编码生成器.close, Response.close]
│     │           └─ start_response(status, headers)  ← 状态码/头在此提交  response.py:577
│     └─ finally: ctx.pop(error)                        src/flask/app.py:1666-1677
│           ├─ 包装路径：count 2→1，count>0 提前返回      src/flask/ctx.py:481-484
│           │           （teardown 未执行，_cv_app 仍指向 ctx）
│           └─ 裸生成器：count 1→0 → 完整清理            src/flask/ctx.py:486-504
│                 do_teardown_request(ctx, error)        src/flask/app.py:1471-1507
│                 self._request.close()                 src/flask/ctx.py:492-493
│                 do_teardown_appcontext(ctx, error)     src/flask/app.py:1509-1540
│                 _cv_app.reset(token)                   src/flask/ctx.py:498
│
│  ↓ 此刻 Flask.wsgi_app 栈帧已返回；服务器拿到 app_iter，开始/继续迭代
│
└─ 服务器驱动阶段（以 Werkzeug 开发服务器为例）        werkzeug/serving.py:331-368
      for data in application_iter: write(data)         serving.py:334-335
      （首次 write 才真正把状态行/头写入 socket；无 Content-Length 时用 chunked）
      finally:
          排空读侧；application_iter.close()  ← 所有终止路径的统一收尾  serving.py:340-368
              └─ ClosingIterator.close() 顺序执行回调   werkzeug/wsgi.py:272-274
                   ├─ _iter_encoded 生成器关闭（GeneratorExit 注入编码层）
                   └─ Response.close()                   response.py:395-405
                        ├─ self.response.close()
                        │     └─ wrapped_g.close() → GeneratorExit 到达 `yield from gen`
                        │           ├─ 用户生成器：except GeneratorExit / finally → 资源释放
                        │           └─ 包装器 finally: gen.close()（helpers.py:138-141）
                        │                 + `with ctx:` __exit__ → ctx.pop(exc)
                        │                   → teardown_request/appcontext 收到终止异常
                        └─ 执行 Response._on_close（call_on_close 注册的回调）
```

### 1.2 关键对象的身份与持有关系

- **`AppContext`（即旧 `RequestContext` 别名，Flask 4.0 移除别名，`src/flask/ctx.py:286-288`）**：每个 WSGI 请求新建一个（`app.py:1653` → `ctx.py:340-348`），持有 `app`、`Request`、懒加载 `session`、`g`、URL adapter，以及两个状态字段：`_cv_token`（首次 `push` 时 `_cv_app.set(self)` 返回的 ContextVar token，`ctx.py:331`）和 `_push_count`（嵌套 push 计数，`ctx.py:334`）。`flask.request`/`flask.g`/`flask.current_app` 都是指向 `_cv_app` 这个 `ContextVar` 的 `LocalProxy`（`src/flask/globals.py:40-58`）。
- **`Response`（Flask 子类，`src/flask/wrappers.py:222`）**：视图返回的生成器存于 `Response.response`；它本身是 WSGI 可调用对象，被 `ClosingIterator` 的回调 `self.close`（bound method）持有，因此在迭代期间存活。
- **`ClosingIterator`（`werkzeug/wsgi.py:225`）**：服务器实际拿到的 `app_iter`。构造时 `iterator = iter(iterable)`（对生成器而言即其自身），并把“内层可迭代对象的 `close`”插到回调列表最前，再追加传入的 `Response.close`（`wsgi.py:253-264`）。`close()` 只是依次调用回调，**不捕获异常、不去重**（`wsgi.py:272-274`）。
- **生成器链（四层）**：服务器 → `ClosingIterator._next`（`partial(next, _iter_encoded_gen)`，`wsgi.py:254`）→ `_iter_encoded` 编码生成器（`response.py:31-36`）→ `stream_with_context` 包装生成器 `wrapped_g`（`helpers.py:126-148`，仅包装路径）→ 用户生成器 `gen`。裸生成器路径少一层 `wrapped_g`。

---

## 2. 对象与状态如何沿调用链变化

### 2.1 进入：上下文对象创建并首次压栈

`wsgi_app` 第一行创建上下文（`app.py:1653`），`ctx.push()` 时（`ctx.py:416-444`）：

- `_push_count` 从 0 变 1（`ctx.py:428`）；
- `_cv_token is None`，于是 `_cv_app.set(self)` 并保存 token（`ctx.py:433`）——此后同一线程内 `flask.request` 等代理解析到该 ctx；
- 发送 `appcontext_pushed`、初始化 session、执行 `match_request()` 路由（`ctx.py:434-444`）。

### 2.2 视图执行：响应定型与 `stream_with_context` 的“预驱动 + 二次压栈”

视图正常返回生成器对象（生成器函数被调用时函数体尚未执行）。`Flask.make_response` 把它包成 `Response`（`app.py:1267` 起；生成器不是 bytes/str，保留为流式 `response`），`process_response` 运行 `after_request`，随后 `request_finished` 信号发出（`app.py:1078-1083`）。**注意：这些都发生在任何一个数据块被迭代之前。**

若视图使用 `stream_with_context(gen)`（`helpers.py:63`），调用瞬间：

1. `gen = iter(generator_or_function)` 取得用户迭代器（`helpers.py:117`）；
2. 定义包装生成器 `generator()`，其闭包内从 `_cv_app.get(None)` 捕获**当前活动 ctx**（`helpers.py:126-130`，取不到则抛 `RuntimeError`——所以该包装只能在请求上下文内调用）；
3. 关键 trick：`wrapped_g = generator(); next(wrapped_g)`（`helpers.py:146-147`）。第一次 `next` 让包装器执行到 `with ctx:` 块内的 `yield None` 哨兵（`helpers.py:133-134`）并挂起。此时：
   - `with ctx:` 已调用 `ctx.push()`，计数 1→2；由于 `_cv_token` 已存在，第二次 push 在 `ctx.py:430-431` 直接返回——**不重复路由、不重复发信号**；
   - `wrapped_g` 的栈帧停在哨兵 `yield` 上，但逻辑上仍位于 `with` 块内，`__exit__` 尚未执行。

这正是本基线（3.2 合并上下文 + push-count）让“teardown 延迟到流结束”得以成立的机制：外层 `wsgi_app` 的 pop 与包装器 `with` 的退出针对**同一个 ctx 对象**计数，只有计数归零才做一次真实清理（`ctx.py:454-457` 的 docstring 明确描述 “the context may have been pushed multiple times … only trigger cleanup once it has been popped as many times as it was pushed”）。

### 2.3 `start_response`：状态码与响应头的提交点

`wsgi_app` 执行 `return response(environ, start_response)`（`app.py:1665`），进入 Werkzeug `Response.__call__`（`response.py:566-578`）：

```python
app_iter, status, headers = self.get_wsgi_response(environ)  # :576
start_response(status, headers)                              # :577  ← 状态码提交
return app_iter                                               # :578
```

`get_wsgi_response` 先构造迭代器（`response.py:562-563` → `get_app_iter`，`response.py:520-545`），但**`start_response` 在 `return app_iter` 之前被调用**。也就是说，当 `Flask.wsgi_app` 的 `finally` 执行 `ctx.pop` 时，WSGI 层已经拿到了 `200 OK` 与全部响应头；服务器侧（如 Werkzeug dev server 的 `start_response` 闭包，`serving.py:317-329`）只是先存下 `status_set/headers_set`，真正写 socket 推迟到首次 `write()`（`serving.py:264-301`），但 WSGI 语义上提交已经发生。

### 2.4 `wsgi_app` 返回点：pop 的两条分叉

`finally: ctx.pop(error)`（`app.py:1677`）中 `error` 是分发阶段捕获的异常（成功为 `None`）。`AppContext.pop`（`ctx.py:446-504`）先校验当前活动上下文就是自己（`ctx.py:468-479`），然后 `_push_count -= 1`（`ctx.py:481`）：

- **包装路径（计数 2→1）**：`if self._push_count > 0: return`（`ctx.py:483-484`）。teardown 不运行、`_cv_app` 不 reset、代理仍可用。`wsgi_app` 返回 `app_iter`，控制交给服务器。实测 S1 在 `app()` 返回后 `flask.has_app_context()` 为 `True`，close 完成后为 `False`。
- **裸生成器路径（计数 1→0）**：执行完整清理（`ctx.py:486-504`）：
  1. `app.do_teardown_request(self, exc)`（`ctx.py:488-490`）→ 逆序调用 `teardown_request` 回调与蓝图级回调、发 `request_tearing_down`（`app.py:1496-1507`）；3.2 起所有回调都会被调用，错误由 `_CollectErrors` 收集后聚合为 `BaseExceptionGroup` 抛出（`src/flask/helpers.py:654-679`，`app.py:1507`）；
  2. `self._request.close()`（`ctx.py:492-493`）；
  3. `app.do_teardown_appcontext(self, exc)` + `appcontext_tearing_down`（`ctx.py:495-496`，`app.py:1531-1540`）；
  4. `_cv_app.reset(self._cv_token)` 并清空 token（`ctx.py:498-499`）——此后 `flask.request` 代理解析 `_cv_app` 得到 `None`，抛 “Working outside of request context.”（`src/flask/globals.py:51-58`）；
  5. 发 `appcontext_popped`，若 teardown 有错误则 `raise_any`（`ctx.py:501-504`）。

  实测 S4 的事件顺序为 `teardown_request[exc=None] → teardown_appcontext[exc=None] → gen:enter → gen:request-access=FAIL:RuntimeError`，与上述完全一致。

> 测试/调试器特例：若 environ 含 `werkzeug.debug.preserve_context`，`wsgi_app` 的 finally 会先把 ctx 交给该钩子保存（`app.py:1667-1668`）；Flask 测试客户端在 `with client:` 期间注入该钩子并在请求后重新压入保留的 ctx（`src/flask/testing.py:188-189, 233, 242-246`）。这解释了 `src/flask/ctx.py:275-279`（`AppContext` docstring）所说“调试器/测试客户端会恢复上下文；teardown 可能已经关闭数据库连接等资源，恢复的上下文再次 pop 时 teardown 会再运行一次”。

### 2.5 服务器迭代阶段：正常耗尽 / 断开 / 异常

服务器拿到 `app_iter` 后按 PEP 3333 驱动。Werkzeug dev server 的 `execute`（`serving.py:331-368`）是最直接的参照实现：

- 正常：`for data in application_iter: write(data)`（`serving.py:334-335`）；首次 `write` 发送状态行与头，无 `Content-Length` 时启用 chunked 并加 `Connection: close`（`serving.py:284-301`）；循环结束后写 chunked 终止帧（`serving.py:336-339`）；`finally` 中排空读侧并 `application_iter.close()`（`serving.py:340-368`）。
- 客户端断开：`write()` 内 `self.wfile.write/flush` 抛出 `ConnectionError` 族（`BrokenPipeError`/`ConnectionResetError` 都是其子类；错误元组见 `serving.py:42-57`），跳出循环进入同一 `finally` → **close 仍被调用**；异常随后被 `except connection_dropped_errors` 捕获，`connection_dropped()` 默认空实现（`serving.py:372-373, 408-413`），不产生错误响应。
- 生成器异常：异常从 `next` 穿透 `for` 循环进入 `finally`（close 照常），再被 `except Exception` 捕获记录 traceback（`serving.py:374-394`）。若异常发生在**首次 `write` 之前**（dev server 尚未把状态行写进 socket，`status_sent is None`），它会清空 `status_set/headers_set` 并尝试 `execute(InternalServerError())` 补发 500（`serving.py:381-389`）；一旦已有数据发出（`status_sent is not None`），只能置 `close_connection=True` 并记录日志（`serving.py:378-394`）。**这是服务器层的容错窗口，不是 Flask 的状态码路径**——在 WSGI 契约层面 Flask 已调用过 `start_response`（`response.py:577`），生产服务器通常即视为状态已提交。

close 链内部的状态变化（以包装路径断开为例，实测 S2 事件序）：

```
gen:except-GeneratorExit          # GeneratorExit 在用户生成器的 yield 处注入
resource.close(ctx-disconnect)    # 用户 finally 调用资源 close（第一责任点）
gen:finally
teardown_request[exc=GeneratorExit]
teardown_appcontext[exc=GeneratorExit]
Response.call_on_close            # Response._on_close 回调最后执行
```

机制上：`ClosingIterator.close()` 先调编码生成器的 close（`wsgi.py:261-263, 272-274`），再调 `Response.close()`（`response.py:395-405`）；后者调 `self.response.close()` 即 `wrapped_g.close()`，把 `GeneratorExit` 经 `yield from gen`（`helpers.py:137`）委托给用户生成器；用户生成器的 `finally` 释放资源后，包装器自己的 `finally` 再调一次 `gen.close()`（`helpers.py:138-141`，对普通生成器是幂等 no-op，对自定义 WSGI 迭代器则是必需的，仓库测试 `tests/test_helpers.py:256-285` 断言该自定义 close 恰好被调用一次）；随后 `with ctx:` 的 `__exit__` 以 `GeneratorExit` 调用 `ctx.pop`（`ctx.py:510-516`），计数归零，teardown 收到的 `exc` 就是这个 `GeneratorExit` 实例。

---

## 3. `close` / `teardown` / 状态码的责任边界

| 职责 | 责任主体 | 源码锚点 | 触发时机 | 关键边界 |
|---|---|---|---|---|
| **迭代器关闭（资源释放触发）** | WSGI 服务器/驱动方履行 PEP 3333 `close()` 义务；应用侧提供关闭链 | PEP 3333（§7 引文）；`werkzeug/serving.py:367-368`；`werkzeug/wsgi.py:272-274`；`werkzeug/wrappers/response.py:395-405`；`src/flask/helpers.py:138-141` | 正常耗尽、迭代异常、写失败/客户端断开的**所有终止路径**，在服务器 `finally` 中 | Flask 不在 `wsgi_app` 内主动 close 流；用户资源的确定性释放依赖生成器 `finally` 与这条 close 链；`ClosingIterator.close` 不吞异常 |
| **生成器自身资源** | 视图/生成器作者（`try/finally`、上下文管理器） | 实测 `analysis_verify/run_output.txt` S2/S3/S6 的 `resource.close(...)` 事件 | `GeneratorExit`（断开/提前 close）或异常展开/正常结束时 | `finally` 是第一责任点；在 `GeneratorExit` 路径中不得再 `yield`（否则 `RuntimeError: generator ignored GeneratorExit`） |
| **Flask teardown（请求/应用上下文清理）** | `AppContext.pop` → `do_teardown_request` / `do_teardown_appcontext` | `src/flask/ctx.py:446-504`；`src/flask/app.py:1471-1540`；调用点 `src/flask/app.py:1677` 与 `src/flask/ctx.py:516` | 裸路径：`wsgi_app` 返回前（计数归零）；包装路径：包装生成器耗尽/close 时 `with ctx` 退出；分发异常：`wsgi_app` finally 带原始 error | 裸路径的 teardown 先于流执行且 `exc=None`，收不到流内异常；包装路径能收到 `None`/`GeneratorExit`/流异常；teardown 错误聚合为 `BaseExceptionGroup`（`helpers.py:676-679`） |
| **状态码/响应头** | Flask 分发定型（`make_response`/`handle_exception`）+ Werkzeug `start_response` 提交 | `src/flask/app.py:1078,1267`；`src/flask/app.py:916-971`；`werkzeug/wrappers/response.py:577`；文档 `docs/patterns/streaming.rst:14-23` | `Response.__call__` 内、首次迭代之前 | 提交后迭代/close/teardown 均不能改状态码；流内异常的可见后果是截断的 200 体、连接中断与服务器日志；仅 `start_response` 前的异常可成为 500（S5），或服务器在首字节未发窗口自行补发 500（`serving.py:381-389`，服务器层行为） |
| **错误处理/信号（分发期）** | `Flask.handle_exception` + `got_request_exception` | `src/flask/app.py:1659-1661, 916-971` | 仅 dispatch/finalize 阶段、`Response` 返回之前抛出的异常 | 流迭代发生在 `wsgi_app` 返回之后，已脱离该 try；**流内异常不经过 `handle_exception`、不发 `got_request_exception`、不产生 Flask 错误页**（S3 事件轨迹中无该信号） |

一个容易混淆的点：`teardown_request` 的 `exc` 参数语义在三条路径上不同——它不是“整个请求生命周期中最后一个异常”，而只是“本次 `ctx.pop(exc)` 调用时传入的异常”。裸路径的 pop 发生在流之前，所以流的生死与它无关；包装路径借嵌套计数把 pop 挪到流终止点，才让 teardown 成为流清理的一部分。

---

## 4. 主路径与边界路径的结果（交付要求 1）

验证脚本 `analysis_verify/verify_stream_wsgi.py` 以 PEP 3333 服务器身份直接调用 WSGI 应用（`EnvironBuilder` 构造 environ，自定义 `start_response` 记录状态/头，逐块迭代并在 `finally` 中 `close()`），六个场景共 39 项断言全部通过（完整输出见 `analysis_verify/run_output.txt`）。

### 4.1 主路径：流式正常耗尽（S1，`/ctx/ok`，`stream_with_context`）

- **结果**：`status='200 OK'`；5 个块 `chunk-0 … chunk-4` 全部送达；迭代无异常、`close()` 无异常；资源 `ctx-ok.closed=True`。
- **事件轨迹（实测原文）**：

  ```
  gen:enter → gen:yield-0 … gen:yield-4 → gen:loop-done
  → resource.close(ctx-ok) → gen:finally
  → teardown_request[exc=None] → teardown_appcontext[exc=None]
  → Response.call_on_close
  ```

- **状态变化**：`app()` 返回后 `has_app_context()=True`（嵌套 push 保活）；流在最后一次 `next` 中自然结束，用户 `finally` 先释放资源，随后包装器 `with ctx` 退出触发唯一一次 teardown（`exc=None`）与 contextvar reset；服务器收尾调用的 `close()` 只走幂等 no-op 链与 `call_on_close` 回调。断言验证顺序 `gen:finally(8) < teardown_request(9) < teardown_appcontext(10) < Response.call_on_close(11)`。
- **分发期错误主分支（S5，`/dispatch/boom`）**：视图在响应前 `raise RuntimeError("dispatch-boom")`，结果为 `status='500 INTERNAL SERVER ERROR'`，发出 `got_request_exception:RuntimeError:dispatch-boom` 信号，`wsgi_app` finally 以原始异常执行 `teardown_request[exc=RuntimeError] dispatch-boom`；500 默认错误页正常迭代、close 无异常。stderr 中留有 Flask `log_exception` 的完整 traceback（`analysis_verify/run_stderr.txt:1-17`）。**这是“状态码承载异常”的主路径，但它属于分发阶段，不属于流式迭代阶段。**

### 4.2 边界路径 A：客户端断开（S2 本地 WSGI 模拟 + S6 真实 socket）

**S2（确定性 WSGI 驱动，`/ctx/disconnect`）**：服务器在写第 2 个块时让 `write` 抛 `BrokenPipeError`（精确模拟 `serving.py:310/315` 写 socket 失败），随后 `finally` 调 `app_iter.close()`。

- **结果**：`status='200 OK'`（头早已提交）；已产出 2 块、`write_calls=2`；服务器侧捕获 `BrokenPipeError`；`close_exc=None`；资源 `ctx-disconnect.closed=True`。
- **清理轨迹**：`gen:except-GeneratorExit → resource.close(ctx-disconnect) → gen:finally → teardown_request[exc=GeneratorExit] → teardown_appcontext[exc=GeneratorExit] → Response.call_on_close`；close 后 `has_app_context()=False`。
- 断言确认顺序 `GeneratorExit 注入(3) < 资源 close(4) < teardown(6)`，且 teardown 收到的异常类型正是 `GeneratorExit`。

**S6（真实 loopback 服务器 + 裸 socket）**：用 `werkzeug.serving.make_server("127.0.0.1", 0, app, threaded=True)` 起真实 HTTP 服务，裸 socket 发送 `GET /sse`、读到 `b'HTTP/1.1 200 OK'` 响应头后立即 `sock.close()` 不读响应体；生成器每块 4KB、块间 sleep 20ms。

- **结果**：客户端无异常；收到 184 字节（状态行 `HTTP/1.1 200 OK` + Werkzeug 响应头）；10 秒内 `released=True`；服务端事件出现 `gen:except-GeneratorExit → resource.close(sse) → gen:finally → teardown_request[exc=GeneratorExit] → teardown_appcontext[exc=GeneratorExit]`。
- 服务端访问日志（`run_stderr.txt:18`）记录 `"GET /sse HTTP/1.1" 200 -`——服务器访问日志仍记 200，与“状态码不可变”一致；断开由 `connection_dropped_errors` 路径静默处理（`serving.py:372-373, 408-413`）。

### 4.3 边界路径 B：流式生成器自身异常（S3，包装路径）

`/ctx/boom` 产出首块 `chunk-0` 后 `raise RuntimeError("generator-boom")`：

- **结果**：`status='200 OK'`；harness 从迭代收到**原始** `RuntimeError('generator-boom')`（未被包装成异常组——teardown 全部成功）；`close_exc=None`；资源 `ctx-boom.closed=True`。
- **轨迹**：`gen:raise-RuntimeError → resource.close → gen:finally → teardown_request[exc=RuntimeError] generator-boom → teardown_appcontext[exc=RuntimeError] … → Response.call_on_close`。
- 即：异常展开与 close 共同完成资源释放；包装路径下 Flask teardown **能看到流内异常**；但该异常不进入 `wsgi_app` 的 `except`（该帧已返回），所以没有 `got_request_exception`、没有 Flask 500 响应——异常的下游处理者是 WSGI 服务器（dev server 记录 traceback，`serving.py:391-394`；生产服务器各自记录并断开连接）。

### 4.4 对照路径：裸生成器的时序错位（S4 / S4b）

- **S4（`/bare/ok`，不使用 `stream_with_context`）**：`app()` 返回后上下文已不活跃（`False`）；生成器内访问 `flask.request.path` 捕获到 `RuntimeError`（代理失效）；`teardown_request[exc=None]` 的位置（事件下标 0）早于 `gen:enter`（下标 2）；资源仍在生成器 `finally` 中释放。
- **S4b（`/bare/boom`，裸生成器流内抛 `bare-boom`）**：状态仍 200；迭代收到 `RuntimeError: bare-boom`；资源释放；但 teardown 事件只有 `['teardown_request[exc=None]']` 一条——**流内异常不会回传早已执行完毕的 teardown**。

### 4.5 六场景结果汇总

| 场景 | 路径 | 状态码 | 迭代侧异常 | close 异常 | 资源释放 | teardown 收到的 exc | 上下文何时 pop |
|---|---|---|---|---|---|---|---|
| S1 `/ctx/ok` | 主路径·正常耗尽（包装） | 200 | 无 | 无 | 是（gen finally） | `None`，1 次 | 流耗尽时（包装器 `__exit__`） |
| S2 `/ctx/disconnect` | 边界·客户端断开（包装） | **200** | `BrokenPipeError`（write 侧） | 无 | 是（GeneratorExit→finally） | `GeneratorExit` | close 链中（包装器 `__exit__`） |
| S3 `/ctx/boom` | 边界·生成器异常（包装） | **200** | `RuntimeError: generator-boom` | 无 | 是（异常展开→finally） | `RuntimeError: generator-boom` | 异常展开中（包装器 `__exit__`） |
| S4 `/bare/ok` | 对照·裸生成器正常 | 200 | 生成器内自捕获 request 代理 `RuntimeError` | 无 | 是 | `None`，1 次 | **`app()` 返回前**（wsgi_app finally） |
| S4b `/bare/boom` | 对照·裸生成器流内异常 | **200** | `RuntimeError: bare-boom` | 无 | 是 | 仅 `None`（流异常不可达 teardown） | **`app()` 返回前** |
| S5 `/dispatch/boom` | 主路径·分发期异常 | **500** | 无（错误响应正常迭代） | 无 | 无流资源 | `RuntimeError: dispatch-boom`（原始异常） | `wsgi_app` finally |
| S6 `/sse` 真实 socket | 边界·真实客户端断开（包装） | 200（访问日志同） | 服务器内部走 dropped 路径 | — | 是（事件确认） | `GeneratorExit` | 服务器 close 链中 |

---

## 5. 两条处理路径的语义与代价比较

### 5.1 主路径（正常耗尽） vs 边界路径（断开 / 生成器异常触发 close）

| 维度 | 主路径：迭代正常耗尽（S1） | 边界路径：客户端断开（S2/S6） | 边界路径：生成器异常（S3） |
|---|---|---|---|
| 终止信号 | 最后一次 `next` 抛 `StopIteration`，生成器自然走完 | 写失败/服务器决定停止 → `close()` 注入 `GeneratorExit` | 生成器内 `raise`，异常沿 `next` 穿透 |
| `close()` 角色 | 服务器收尾时仍调用；链上生成器均已结束，多为幂等 no-op + `on_close` | **清理的主驱动**：没有 close 就没有确定性的 `GeneratorExit`/finally | 异常展开已执行用户 finally；close 负责幂等收尾与 `Response._on_close` |
| 资源释放时机 | 流末尾（最后一块消费后的额外一次 `next`） | 断开被检测到后的 close 同步展开 | 异常展开的栈回溯中 |
| teardown 的 exc（包装路径） | `None` | `GeneratorExit` | 生成器抛出的原始异常 |
| 状态码/头 | 200，完整 body | 200 已提交；body 截断，连接关闭 | 200 已提交（首块已发时）；body 截断 |
| Flask 错误管线 | 不涉及 | 不涉及（`wsgi_app` 已返回） | 不涉及 `handle_exception`/信号；由服务器记录 |
| 客户端可见结果 | 完整响应 | 连接中断/重置（可能已收到部分 chunk） | 截断的 200 流 + 连接异常终止 |
| 主要代价/风险 | 上下文与 teardown 资源（如请求级 DB 会话）的持有时间延长到整个传输结束；慢客户端会拉长资源占用 | 依赖服务器/中间件履行 close；`GeneratorExit` 中不能 yield；半开连接可能在 write 阻塞至 TCP 超时；teardown 回调抛错会经 `BaseExceptionGroup` 穿透 close，且 `finally` 中 close 抛出的异常可能覆盖原始断开异常 | 异常可能被 close 链上的二次错误掩盖；若生成器未写 finally，资源靠 GC；服务器日志噪声（traceback） |

共同的代价底座：流上有四层生成器调度（`ClosingIterator` → `_iter_encoded` → `wrapped_g` → 用户 gen），每次 `next`/`close` 都有一次生成器帧切换；`stream_with_context` 还额外支付一次 priming `next`、一次嵌套 push/pop 与 ContextVar set/reset。对 SSE/大 CSV 这类长流，这是可忽略的常数开销；真正的代价是**生命周期语义变复杂**：清理分散在生成器 finally、`Response.call_on_close`、Flask teardown 三层，且触发时点依赖服务器契约。

### 5.2 用户代码的两条实现路径：裸生成器 vs `stream_with_context` 包装

| 维度 | 裸 `Response(gen())`（S4/S4b） | `Response(stream_with_context(gen()))`（S1/S2/S3/S6） |
|---|---|---|
| 请求代理可用性 | 迭代时上下文已 pop，`request/session/g/current_app` 访问即 `RuntimeError`（S4 实测） | 迭代期间上下文保持活跃，代理可用（`helpers.py:66-69` docstring 与 `docs/patterns/streaming.rst:67-73`） |
| teardown 时点 | `wsgi_app` 返回前，先于任何块 | 延迟到流耗尽/close，且与流终止异常绑定 |
| teardown 收到流异常 | 否（固定为分发期 exc 或 None，S4b） | 是（`None`/`GeneratorExit`/流异常，S1-S3） |
| 资源/上下文持有 | teardown 资源在流开始前即释放（含 `request.close()`，`ctx.py:493`） | 上下文与 teardown 资源持有到流结束（慢客户端代价） |
| 包装开销 | 无 | 一个包装生成器 + 一次 priming + 一次计数 push/pop |
| 必备约束 | 视图内先取出所需数据作为参数/闭包 | 必须在活动请求上下文内调用（`helpers.py:127-130`）；session/`Set-Cookie`/`Vary` 必须在视图内完成（`helpers.py:77-81`；`docs/patterns/streaming.rst:21-23`）；服务器必须 close，否则 teardown 只能等 GC |
| 适用场景 | 纯数据流、数据已在视图内准备好（CSV 导出、模板流之外的无请求依赖流） | SSE、需要 `request.args`/`session`/`g` 的流、希望 teardown 感知流终止原因 |

仓库自身的测试为这两条路径的契约兜底：`tests/test_helpers.py:229-254` 覆盖包装后 `request.args` 可用及装饰器用法；`:256-285` 覆盖自定义 WSGI 迭代器的 `close` 恰好一次；`:287-299` 覆盖 session 在流中可用；`:301-324` 的 `test_async_view` 明确注释 “response is closed without reading stream”，分别用 `client.get().close()`、`with client.get() as rv`、`with client:` 三种方式验证“不读流直接关闭”时清理仍然正确（本次在补装 `asgiref` 后 5 项全部通过）。

---

## 6. 本地 WSGI 资源释放验证（可复现）

### 6.1 方法

不经过网络栈的矩阵实验直接扮演 WSGI 服务器：用 `werkzeug.test.EnvironBuilder` 生成合规 environ，自定义 `start_response` 捕获状态码与头并返回 `write`（可配置在第 N 块抛 `BrokenPipeError`），调用 `app(environ, start_response)` 取得 `app_iter`，按 `for data in app_iter: write(data)` 驱动，并在 `finally` 中调用 `app_iter.close()`——与 `werkzeug/serving.py:331-368` 的 `execute` 同构。所有生成器与 teardown 都向同一个 `Trace` 记录有序事件，资源对象 `Resource.close()` 带幂等保护与 `closed` 标志。

另有 S6 真实 TCP 实验：`werkzeug.serving.make_server(..., threaded=True)` 绑定 `127.0.0.1:0`，后台线程 `serve_forever`；裸 socket 发送请求、读取响应头后立即关闭；用 `threading.Event` 等待生成器 finally 置位，再 `shutdown()`。

复现命令（在项目根目录）：

```bash
.venv/bin/python -I -u analysis_verify/verify_stream_wsgi.py
# 期望末行：ASSERT SUMMARY: 39 passed, 0 failed（退出码 0）
```

### 6.2 结果

- 矩阵 + socket 共 **39 项断言全部通过**（`analysis_verify/run_output.txt`），覆盖：状态码提交时点、块完整性、异常类型不被包装、资源 `closed`、`GeneratorExit` 注入、teardown 的 exc 类型与次数、关键事件顺序、contextvar 在 `app()` 返回后/close 后的活跃状态、真实 socket 断开后的释放事件。
- stderr 留存两类预期日志（`analysis_verify/run_stderr.txt`）：S5 分发异常的 Flask ERROR traceback（引用真实 `src/flask/app.py` 行号），以及 S6 真实服务器的 `"GET /sse HTTP/1.1" 200 -` 访问日志。
- 上游测试交叉验证：

  ```bash
  .venv/bin/python -m pytest tests/test_helpers.py::TestStreaming -q
  # 5 passed
  .venv/bin/python -m pytest tests/test_appctx.py tests/test_reqctx.py -q
  # 25 passed
  ```

  （`test_async_view` 依赖 `asgiref` extra；验证环境补装 `asgiref` 后通过。）

---

## 7. 跨模块兼容条件（交付要求 2）

**核心跨模块兼容条件是 PEP 3333 规定的 WSGI 迭代器 `close()` 契约——它是 Flask（应用框架）、Werkzeug（WSGI 响应封装与开发服务器）、任意第三方 WSGI 服务器（gunicorn、uWSGI、mod_wsgi、waitress、wsgiref）以及 WSGI 中间件之间的共同接口。** PEP 3333 原文（本次从 `https://peps.python.org/pep-3333/` 提取）：

> “If the iterable returned by the application has a `close()` method, the server or gateway must call that method upon completion of the current request, whether the request was completed normally, or terminated early due to an application error during iteration or an early disconnect of the browser.”

即三种终止情形（正常完成、迭代中应用错误、浏览器提前断开）下服务器都必须调用 `close()`。这条条件在本工作区的落实点构成一条跨模块责任链：

1. **服务器侧必须履约**：Werkzeug 开发服务器在 `execute` 的 `finally` 中无条件 `if hasattr(application_iter, "close"): application_iter.close()`（`werkzeug/serving.py:367-368`），且断开异常走 `connection_dropped_errors` 分支不影响 finally；Werkzeug 测试工具同样捕获 `close_func` 并在 buffered 模式提前调用（`werkzeug/test.py:1265, 1270-1275`）、在非 buffered 模式用 `ClosingIterator(app_iter, close_func)` 保留关闭能力（`werkzeug/test.py:1291-1292`）。
2. **框架侧必须把清理挂在 close 上且 close 语义可靠**：Werkzeug 用 `ClosingIterator` 把内层迭代器 close 与 `Response.close`（含 `call_on_close` 回调）组成回调链（`werkzeug/wsgi.py:247-274`；`response.py:395-405`）；Flask 的 `stream_with_context` 在包装生成器的 `finally` 中关闭被包装迭代器（`src/flask/helpers.py:138-141`），并借 `with ctx:` 把 teardown 挂到生成器关闭路径。
3. **中间件必须透传 close**：任何包裹 `app.wsgi_app` 的中间件（Flask 文档建议的中间件挂法见 `src/flask/app.py:1630-1641`；`ProxyFix`、调试器、自定义 middleware）若返回新迭代器，必须保留/转发原迭代器的 `close`（Werkzeug `ClosingIterator` 与 `run_wsgi_app` 的 `close_func` 保留都是范例）。一旦某层中间件吞掉迭代器或不转发 close，Flask 包装路径的 teardown 与用户 `finally` 就失去规范保证的确定性触发，只能依赖 CPython 引用计数下的生成器析构（其他实现或存在引用环/被持有引用时会延迟）。
4. **应用/测试侧的对应义务**：生成器应把资源释放放在 `finally` 而非依赖“读完”；测试中对不读完的响应要显式 `response.close()`（仓库 `tests/test_helpers.py:312-324` 即覆盖此用法）。

**一项次要的跨模块边界条件**：Flask 3.2 的上下文基于 `contextvars`（`src/flask/globals.py:40`），上下文 “unique to each thread (or other worker type) … The proxies cannot be passed to another worker, which has a different context space”（`docs/appcontext.rst:129-130`）。因此 `stream_with_context` 保活的上下文只在驱动同一 WSGI 迭代的同一执行上下文中有效；把生成器或 `request` 代理移交到其他线程/asyncio task（不经 `copy_current_request_context`/context 复制）会丢失上下文。这与 close 契约共同构成流式语义的两个跨模块支点：**close 决定清理何时发生，contextvar 作用域决定清理时上下文是否还在。**

---

## 8. 边界结论（最终陈述）

**流式响应迭代器遇到客户端断开或生成器异常时，三者的责任边界是：`close` 是 WSGI 服务器依 PEP 3333 在一切终止路径上履行的迭代器关闭义务，Werkzeug `ClosingIterator`→`Response.close`→`stream_with_context` 包装生成器→用户生成器把 `GeneratorExit`/异常展开传导到用户 `finally`，资源释放的第一责任在生成器自身的 `finally`；`teardown` 是 Flask `AppContext.pop` 的职责，裸生成器路径下它在 `wsgi_app` 返回前即以 `exc=None` 执行完毕、先于流且收不到流内终止原因，而 `stream_with_context` 通过同对象二次 push 与哨兵预驱动把计数维持到流结束，使 teardown 在耗尽/close/异常时分别收到 `None`/`GeneratorExit`/流异常；状态码由分发定型与 `start_response` 提交点（`werkzeug/wrappers/response.py:577`）定格，流式迭代开始后（实测所有边界场景均为 `200 OK`）断开或生成器异常只能造成 body 截断、连接中断与日志记录，不能改写状态码，唯有 `start_response` 之前的分发期异常（实测 S5 的 500）才由 Flask 错误管线决定状态码。** 本地 WSGI 调用（`analysis_verify/verify_stream_wsgi.py`，39/39 断言通过，并含真实 loopback socket 断开复现）验证了上述对象与状态变化：两条边界路径上资源均经 close 链确定性释放，包装路径 teardown 携带正确异常，状态码边界与源码锚点一致；上游 5 项流式测试与 25 项上下文测试亦全部通过。

---

*交付尾注：流式响应生成器的客户端断开语义，标记癸。*
