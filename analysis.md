# Flask CLI 应用工厂发现与环境变量优先级 —— 源码级技术分析

> 分析对象：本仓库 `src/flask/`（Flask 3.2 开发线，含 `versionchanged:: 3.2` 标注）
> 关联组件：Click 8.1.6（`/usr/lib/python3/dist-packages/click/`）、Werkzeug 3.1.x（`serving.py`、`_reloader.py`、`debug/`）
> 所有引用均为可定位的 `文件:行号`；行为结论另附实证记录（第 7 节）。

---

## 1. 全链路总览：对象与状态如何沿调用链变化

`flask` 命令从启动到服务就绪，经历 **CLI 解析 → 应用发现 → 上下文挂载 → 服务器装配 → （可选）重载子进程** 五个阶段。每个阶段都有明确的对象创建和状态突变点：

| # | 阶段 | 入口（源码位置） | 关键对象 | 状态突变 |
|---|------|------------------|----------|----------|
| 1 | 进程入口 | `src/flask/__main__.py` → `cli.main()`（`cli.py:1121-1126`） | `FlaskGroup` 单例（`cli.py:1109`） | — |
| 2 | 建上下文 | `FlaskGroup.make_context`（`cli.py:657-676`） | 新建 `ScriptInfo`（`cli.py:670-674`） | `os.environ["FLASK_RUN_FROM_CLI"]="true"`（`cli.py:667`） |
| 3 | 急参解析 | 参数顺序 `_env_file_option, _app_option, _debug_option`（`cli.py:577`） | 三个 eager `click.Option` | dotenv 写入 `os.environ`；`ScriptInfo.app_import_path` 被赋值；`FLASK_DEBUG` 可能被改写 |
| 4 | 应用加载 | `ScriptInfo.load_app`（`cli.py:333-372`） | 模块对象入 `sys.modules`；工厂被调用，**Flask 实例诞生** | `sys.path[0]` 被插入路径（`cli.py:223-224`）；`app.config["DEBUG"]` 被覆盖；Jinja `auto_reload` 联动；结果缓存进 `_loaded_app` |
| 5 | 上下文挂载 | `FlaskGroup.get_command`（`cli.py:609-634`）/ `with_appcontext`（`cli.py:380-402`） | `AppContext` 压入 `_cv_app`（`ctx.py:416-433`） | click `ExitStack` 托管上下文生命周期（`cli.py:632`、`cli.py:398`） |
| 6 | 服务器装配 | `run_command`（`cli.py:934-992`）→ `run_simple` | `DebuggedApplication` 包装器（条件性） | `WERKZEUG_SERVER_FD` 写入环境（werkzeug `serving.py:1109`） |
| 7 | 重载分叉 | `run_with_reloader`（werkzeug `_reloader.py:436-465`） | 父进程监控器 / 子进程服务器 | 子进程 `WERKZEUG_RUN_MAIN=true`（`_reloader.py:274`）；**第 1-6 步在子进程内完整重放一遍** |

三条贯穿全链路的状态线索：

1. **环境变量是跨阶段、跨进程的主要状态载体**：`FLASK_RUN_FROM_CLI`、dotenv 变量、`FLASK_DEBUG`、`WERKZEUG_RUN_MAIN`、`WERKZEUG_SERVER_FD` 全部经 `os.environ` 传递；重载子进程只继承环境副本（`_reloader.py:273` `new_environ = os.environ.copy()`），不继承任何 Python 内存态。
2. **`ScriptInfo` 是单进程内的应用缓存**：`load_app` 首段即 `if self._loaded_app is not None: return self._loaded_app`（`cli.py:338-339`），同一进程内 `get_command`、`run_command`、`with_appcontext` 多次取用拿到的是同一个 Flask 实例。
3. **Flask 实例在加载后仍被反向修改**：工厂返回的 app 并非终态，`load_app` 尾部通过描述符 `app.debug = get_debug_flag()`（`cli.py:366-369`）改写配置，这是"发现"与"配置"两个职责的耦合点。

---

## 2. 应用发现的两条处理路径：语义与代价

`ScriptInfo.load_app` 在拿到导入路径后，用正则 `re.split(r":(?![\\/])", self.app_import_path, maxsplit=1)`（`cli.py:345-347`）把它切成 **模块路径 `path`** 与 **可选名称 `name`**（负向先行断言保证 Windows 盘符 `C:` 和 URL 形式的冒号不被切分；`+ [None])[:2]` 保证缺省 name 时为 `None`）。随后按 `name` 是否为 `None` 分叉为两条语义截然不同的路径。

### 2.1 主路径：显式 `module:name` / `module:factory(args)` —— `find_app_by_string`

调用链：`locate_app`（`cli.py:241-264`）→ `find_app_by_string`（`cli.py:120-197`）。

处理步骤与对象变化：

1. **AST 解析**（`cli.py:128-165`）：`ast.parse(app_name.strip(), mode="eval")` 只接受两种表达式——
   - `ast.Name`：纯属性名，`args=[]、kwargs={}`；
   - `ast.Call`：函数名必须是简单 `ast.Name`（`cli.py:141-144`，拒绝 `a.b()` 这类属性引用），实参经 `ast.literal_eval` 逐字量化（`cli.py:149-155`），即只支持字面量，不支持变量或表达式。
2. **属性解析**：`getattr(module, name)`，缺失即 `NoAppException`（`cli.py:167-172`）。
3. **条件调用**：`inspect.isfunction(attr)` 为真才调用 `attr(*args, **kwargs)`（`cli.py:176-178`）；普通实例直接取用（`cli.py:188-189`）。
4. **类型验收**：返回值必须 `isinstance(app, Flask)`，否则 `NoAppException`（`cli.py:191-197`）。
5. **参数错误分类**：调用抛 `TypeError` 时，`_called_with_wrong_args`（`cli.py:94-117`）回溯 traceback 帧——若帧链从未进入工厂自身的 `f.__code__`，判定为"调用签名不匹配"并给出带修复建议的 `NoAppException`（`cli.py:183-187`）；若 `TypeError` 源自工厂内部，则原样上抛（测试佐证：`tests/test_cli.py:126-131`，工厂内部 `raise TypeError("bad bad factory!")` 断言抛出的是裸 `TypeError` 而非 `NoAppException`）。

### 2.2 边界路径：无名称启发式发现 —— `find_best_app` 与默认文件扫描

**分支 A：给了模块但没给 name**（`locate_app` 中 `app_name is None`，`cli.py:261-262`）→ `find_best_app`（`cli.py:41-91`），按四级优先级逐级试探：

1. 具名实例：依次 `getattr(module, "app")`、`getattr(module, "application")`，命中 Flask 实例即返回（`cli.py:48-52`）；
2. 唯一实例：扫描整个 `module.__dict__.values()` 构造 Flask 实例列表（`cli.py:55`）——恰好 1 个返回；多于 1 个直接报"多应用"歧义错误（`cli.py:57-64`），**此时工厂根本不会被尝试**；
3. 工厂兜底：依次找 `create_app`、`make_app`，必须是 `inspect.isfunction`，**无参调用**（`cli.py:67-72`）；需要必传参数的工厂会落入 `_called_with_wrong_args` 分支，提示改用 `:name(args)` 语法（`cli.py:76-85`）；
4. 全部失败：`NoAppException`（`cli.py:87-91`）。

**分支 B：连导入路径都没有**（`load_app` 的 else，`cli.py:350-356`）：依次对 `"wsgi.py"`、`"app.py"` 调 `prepare_import` + `locate_app(..., raise_if_not_found=False)`，第一个返回非 None 即停止；两者都落空才在 `cli.py:358-364` 抛出带三种修复建议（`--app` / `FLASK_APP` / 默认文件）的 `NoAppException`。

### 2.3 两条路径的语义与代价对比

| 维度 | 主路径 `find_app_by_string` | 边界路径 `find_best_app` + 默认扫描 |
|------|------------------------------|--------------------------------------|
| 语义性质 | 显式契约：用户指定目标，函数只做解析与验收 | 约定优于配置：靠命名约定和进程内反射猜测 |
| 确定性 | 完全确定，同名对象无歧义 | 依赖模块内对象布局；多实例即歧义失败（`cli.py:59-64`） |
| 工厂传参 | 支持字面量位置/关键字参数（AST + `literal_eval`） | 只能无参调用；需参工厂直接报错（`cli.py:80-85`） |
| 反射开销 | 1 次 `ast.parse` + 每参数 1 次 `literal_eval` + 1 次 `getattr` + 至多 1 次调用 | 2 次具名 `getattr` + **一次全量 `__dict__` 遍历并分配列表**（`cli.py:55`）+ 至多 2 次工厂试探调用 |
| 异常机制开销 | 签名错误时回溯帧链分类（`cli.py:102-113`） | 同样依赖帧链分类；默认文件扫描还把 `ImportError` 当作正常控制流（`locate_app` 的 `raise_if_not_found=False`，`cli.py:254-257`），最多触发 2 次导入异常 |
| 全局副作用 | `prepare_import` 改 `sys.path`（`cli.py:223-224`）、`__import__` 写 `sys.modules` | 相同，且默认扫描可能对两个路径各做一次 |
| 错误信息精度 | 精确到属性名/参数/返回类型（`cli.py:170-196`） | 歧义与未找到两类粗粒度提示，修复建议导向主路径语法 |

结论：**主路径用一次性的 AST 解析成本换取确定性和可传参能力；边界路径省去用户输入，代价是全模块扫描、试探性工厂调用和基于异常的控制流**，且启发式永远不会向带参工厂传参——这正是文档 `docs/cli.rst:58-65` 描述的行为。测试矩阵 `tests/test_cli.py:47-131` 对该层级顺序（具名实例 > 唯一实例 > 工厂；多实例拦截；内部 TypeError 透传）提供了完整覆盖。

---

## 3. 模块/工厂参数与环境变量的优先级

Flask CLI 存在三组相互独立的优先级关系，分别对应 **app 定位、debug 标志、dotenv 装载**。

### 3.1 App 定位：命令行 `--app` > `FLASK_APP` > 默认文件扫描

Flask 并不手写 `FLASK_APP` 的读取逻辑，而是委托 Click 的自动环境变量机制：

- `FlaskGroup.__init__` 设置 `context_settings["auto_envvar_prefix"] = "FLASK"`（`cli.py:585`）；
- Click `Option.resolve_envvar_value` 在未显式声明 envvar 时，按 `f"{ctx.auto_envvar_prefix}_{self.name.upper()}"` 拼名（click `core.py:2896-2908`），`--app` 选项名 `app` 即映射为 `FLASK_APP`；
- Click 的取值顺序在 `Parameter.consume_value` 中写死（click `core.py:2275-2293`）：

```python
value = opts.get(self.name)              # 1. COMMANDLINE
if value is None:
    value = self.value_from_envvar(ctx)  # 2. ENVIRONMENT
if value is None:
    value = ctx.lookup_default(...)      # 3. DEFAULT_MAP
if value is None:
    value = self.get_default(ctx)        # 4. DEFAULT
```

两个来源汇入同一个回调 `_set_app`（`cli.py:440-446`），它只做一件事：`info.app_import_path = value`。因此二者不是叠加关系而是 **同一字段的写入竞争，命令行先被消费即胜出**；两者都缺省时该字段保持 `None`，才落入第 2.2 节的默认文件扫描。`--app` 被标记 `is_eager=True`（`cli.py:462`），保证 `--help` 等急参处理前 app 已就位；`no_args_is_help` 旁路场景下还会在 `parse_args` 中手动补跑一次该选项（`cli.py:678-688`，注释明确提到要确保 `FLASK_APP` 被拾取）。

### 3.2 Debug 标志：显式 `--debug/--no-debug` > `FLASK_DEBUG` > 工厂内 `app.debug`

这是全链路最精巧的一段，分三个时间点生效：

**(a) 选项解析期 —— 用参数来源决定是否触碰环境变量。** `_set_debug`（`cli.py:468-482`）：

```python
source = ctx.get_parameter_source(param.name)
if source is not None and source in (
    ParameterSource.DEFAULT, ParameterSource.DEFAULT_MAP,
):
    return None                          # 缺省值不算数，留给环境变量
os.environ["FLASK_DEBUG"] = "1" if value else "0"
```

即：用户没在命令行/环境里表达意图时，Click 给出的默认 `False` 被主动忽略，**不污染** `FLASK_DEBUG`；一旦来自 COMMANDLINE 或 ENVIRONMENT，就反向写回 `os.environ`，注释说明这样工厂函数内部也能提前读到（`cli.py:479-480`）。

**(b) 应用构造期。** `Flask.make_config` 把配置默认值 `DEBUG=None`（`app.py:206`）覆盖为 `get_debug_flag()`（`sansio/app.py:492-493`）。`get_debug_flag`（`helpers.py:28-33`）的解析规则：未设置/空串为 False；`0`、`false`、`no`（小写比较）为 False；其余任意非空值（包括 `"2"`、`"true"`）均为 True。

**(c) 加载收尾期。** `ScriptInfo.load_app` 尾部：`if self.set_debug_flag: app.debug = get_debug_flag()`（`cli.py:366-369`）。`debug` 是映射 `config["DEBUG"]` 的描述符（`sansio/app.py:550-565`），setter 还有连带效应——`TEMPLATES_AUTO_RELOAD` 为 None 时同步翻转 `jinja_env.auto_reload`（`sansio/app.py:567-568`）。这意味着**工厂里手工设置的 `app.debug = True` 在默认配置下会被环境变量结论强制覆盖**；只有构造 `FlaskGroup(set_debug_flag=False)` 才能保留工厂设置。测试 `tests/test_cli.py:364-381` 锁定了该行为：工厂内设 `debug=True` 时，`set_debug_flag=True` 输出 `False`（环境缺省覆盖），`set_debug_flag=False` 输出 `True`（保留工厂值）。

**(d) `Flask.run()` 直跑路径的另一条优先级链**（`app.py:718-727`）：先 `load_dotenv()`，若 `FLASK_DEBUG` 存在则覆盖 `self.debug`，最后显式 `debug=` 参数再覆盖一切（注释原文 "debug passed to method overrides all other sources"，`app.py:725`）。但 CLI 场景下该方法整体是 no-op——第 4.4 节详述。

### 3.3 Dotenv 装载：shell 环境 > `-e/--env-file` > `.env` > `.flaskenv`

`_env_file_option` 排在参数表第一位（`cli.py:577`，注释："must come first so that it is eagerly evaluated before --app"），回调 `_env_file_callback`（`cli.py:493-512`）在 python-dotenv 缺失时仅对显式传值报错，否则调用 `load_dotenv`。

`load_dotenv`（`cli.py:698-763`）的合并算法决定了文件间优先级：

```python
data: dict[str, str | None] = {}
if load_defaults:
    for default_name in (".flaskenv", ".env"):          # 先 flaskenv
        ...
        data |= dotenv.dotenv_values(default_path, ...) # 后 .env，同键覆盖
if path is not None and os.path.isfile(path):
    data |= dotenv.dotenv_values(path, ...)             # -e 文件最后合并，优先级最高
for key, value in data.items():
    if key in os.environ or value is None:              # 已存在于环境则跳过
        continue
    os.environ[key] = value
```

因此形成四级优先级：**直接存在于 shell 的环境变量永不被文件覆盖**（`cli.py:757-761`）；文件之间按合并顺序 `-e` > `.env` > `.flaskenv`。仓库自带 fixture（`tests/test_apps/.env` 与 `.flaskenv` 同设 `FOO`/`EGGS`）和测试 `test_load_dotenv`（`tests/test_cli.py:536-555`，断言 `.flaskenv` 不覆盖 `.env`、手工环境变量不被覆盖）锁定了该语义。`FLASK_SKIP_DOTENV`（取值 `0/false/no` 视为关闭跳过，`helpers.py:36-48`）是总开关；python-dotenv 未安装时整个函数降级为 no-op 并打印黄色提示（`cli.py:732-743`）。

### 3.4 优先级总表

| 配置面 | 高 → 低 | 关键证据 |
|--------|---------|----------|
| 应用位置 | 命令行 `--app` → `FLASK_APP`（含 dotenv 注入）→ `wsgi.py`/`app.py` 扫描 → 报错 | click `core.py:2275-2293`；`cli.py:440-446`、`350-364` |
| Debug | `--debug/--no-debug`（写 `FLASK_DEBUG`）→ 既有 `FLASK_DEBUG` → 工厂内 `app.debug`（可被 `set_debug_flag=False` 保住） | `cli.py:468-482`、`366-369`；`sansio/app.py:493,563-568` |
| 环境变量来源 | shell 现有变量 → `--env-file` → `.env` → `.flaskenv` | `cli.py:745-761` |
| 直跑 `Flask.run(debug=...)` | 显式 `debug` 参数 → `FLASK_DEBUG` → 实例现值 | `app.py:718-727` |

---

## 4. 调试重载与错误显示如何相互影响

### 4.1 从一个布尔值到两个正交开关

`run_command` 在拿到 app 后读取 `debug = get_debug_flag()`（`cli.py:972`，注意横幅也直接读环境而非 `app.debug`，`cli.py:980`），随后：

```python
if reload is None:
    reload = debug          # cli.py:974-975
if debugger is None:
    debugger = debug        # cli.py:977-978
```

`--reload/--no-reload`、`--debugger/--no-debugger` 的默认值都是 `None`（`cli.py:897-908`），所以 **debug 只在用户未显式表态时充当两者的共同默认值**；两个开关彼此独立，可任意拆分。装配发生在 Werkzeug 侧 `run_simple`（`serving.py:964-1129`），且包装顺序固定：

```python
if use_debugger:
    application = DebuggedApplication(application, evalex=use_evalex)  # serving.py:1084-1087
...
if use_reloader:
    run_with_reloader(srv.serve_forever, ...)                          # serving.py:1115-1127
else:
    srv.serve_forever()
```

调试器是 **WSGI 中间件包装**（作用于请求期异常），重载器是 **进程外监督者**（作用于文件变化与进程生命周期），二者位于不同层次，这是它们能独立开关、又相互作用的结构原因。

### 4.2 重载的两进程模型与状态边界

`run_with_reloader`（`_reloader.py:436-465`）以 `WERKZEUG_RUN_MAIN` 环境变量区分身份：

- **父进程（监控者）**：`restart_with_reloader` 进入 `while True` 循环，用 `_get_args_for_reloading()`（基于 `sys.orig_argv`，`_reloader.py:169-176`）重建命令行，`subprocess.call(args, env=os.environ.copy() + WERKZEUG_RUN_MAIN=true)` 拉起子进程（`_reloader.py:270-275`）；子进程退出码为 3 表示"请求重载"（`trigger_reload` 调 `sys.exit(3)`，`_reloader.py:280-282`），其他退出码才结束循环。
- **子进程（真正的服务器）**：CLI 从入口开始 **完整重放**——重新解析参数、重新 dotenv、重新导入模块、**重新调用工厂生成一个全新的 Flask 实例**、重新包装 DebuggedApplication。父进程中的 app 对象、调试器帧缓存、Jinja 环境等内存态一概不跨进程；环境变量副本是唯一继承物。
- `is_running_from_reloader()` 就是对该环境变量的单点判断（`serving.py:955-961`），Flask 侧 `show_server_banner` 用它抑制子进程重复横幅（`cli.py:770-771`）。

### 4.3 错误显示的三个层面及与重载器的耦合

**层面一：应用导入/工厂期异常** —— `run_command` 的 try/except（`cli.py:953-970`）按进程身份分叉，这是重载与错误显示最直接的相互作用点：

```python
try:
    app = info.load_app()
except Exception as e:
    if is_running_from_reloader():
        traceback.print_exc()          # 子进程：立即打印堆栈
        err = e
        def app(environ, start_response):
            raise err from None        # 占位 WSGI app，把异常延迟到请求期
    else:
        raise e from None              # 父进程/无重载：命令立即失败
```

- **无重载（或父进程）**：异常上抛，Click 以退出码 1 终止，服务器根本不启动（实证 case4：`exit_code=1, exception=RuntimeError`）。
- **重载子进程**：进程不死，返回一个闭包占位 app；它随后照样被 `DebuggedApplication` 包装（第 4.1 节的包装顺序对占位 app 同样生效）。首个请求进来时占位 app 重新抛出原异常，调试器随即渲染交互式错误页；在收到请求前，监控器仍在盯文件——**修好文件保存即触发重载，无需手动重启**。实证 case5/6 确认：子进程分支退出码 0、`run_simple` 收到的是 function 占位对象、请求时原样 re-raise。

**层面二：请求期未捕获异常，debug 开启。** 异常沿 `wsgi_app`（`app.py:1653-1665`）→ `full_dispatch_request`（`app.py:1047-1053`）→ `handle_exception`（`app.py:916-971`）传播。关键判定：

```python
propagate = self.config["PROPAGATE_EXCEPTIONS"]      # 默认 None（app.py:208）
if propagate is None:
    propagate = self.testing or self.debug           # app.py:952-953
if propagate:
    raise ...                                        # app.py:955-961，重新抛出
```

debug 下异常被重新抛给外层 WSGI 栈：若 `use_debugger=True`，`DebuggedApplication.debug_application` 捕获并生成带帧控制台的 500 HTML（werkzeug `debug/__init__.py:351-382`）；若调试器被 `--no-debugger` 关闭，则由 `WSGIRequestHandler.run_wsgi` 的兜底分支接住（`passthrough_errors` 默认为 False，`serving.py:377-397`），退化为控制台文本堆栈 + 普通 500。

**层面三：debug 关闭。** `handle_exception` 不再 re-raise，而是记日志（`app.py:963`、`973-991`）并走 500 错误处理器/通用错误页（`app.py:964-971`），用户看不到 traceback 细节。这与 `Flask.run` docstring 的告诫一致：不开 debug 而单独开调试器"捕获不到任何异常，因为根本没有异常抛出来"（`app.py:669-675`）。

### 4.4 交互矩阵与另一条跨模块契约

| debug | reload | debugger | 行为结果 |
|-------|--------|----------|----------|
| off | off | off | 工厂失败即退出码 1；请求错误走通用 500 页 |
| on | on（默认） | on（默认） | 父进程监控、子进程服务；工厂失败可热修复；请求错误出交互式调试器；每次重载使调试器 PIN/帧缓存重置 |
| on | off（`--no-reload`） | on | 单进程；工厂失败立即致命；调试器照常工作（实证 case8：`reload=False, debugger=True`） |
| on | on | off（`--no-debugger`） | 保留热重载；请求异常 re-raise 后由服务器兜底打印文本堆栈（实证 case9：`reload=True, debugger=False`） |

另有一条 CLI 与 `Flask.run` 之间的跨模块契约：`make_context` 设置的 `FLASK_RUN_FROM_CLI=true`（`cli.py:667`）被 `Flask.run` 读取——若模块未加 `if __name__ == "__main__"` 守卫导致导入即 `app.run()`，CLI 下该调用直接变成打印红色警告并 return 的 no-op（`app.py:706-716`），避免第二个服务器阻塞命令。

---

## 5. 关键源码证据索引

| 主题 | 位置 |
|------|------|
| 启发式发现四级顺序 | `src/flask/cli.py:41-91` |
| TypeError 帧链分类 | `src/flask/cli.py:94-117` |
| 显式名称/工厂调用的 AST 解析 | `src/flask/cli.py:120-197` |
| 文件路径→模块名与 `sys.path` 注入 | `src/flask/cli.py:200-226` |
| 导入与 `ImportError` 深度判定 | `src/flask/cli.py:241-264` |
| `ScriptInfo` 缓存、路径切分、默认扫描、debug 回写 | `src/flask/cli.py:305-372` |
| `--app` / `--debug` / `--env-file` 选项与回调 | `src/flask/cli.py:440-528` |
| eager 参数顺序与 `FLASK` 前缀 | `src/flask/cli.py:572-587` |
| dotenv 合并与"环境优先"跳过 | `src/flask/cli.py:698-763` |
| run 期异常双分支、reload/debugger 默认耦合 | `src/flask/cli.py:953-992` |
| debug 标志解析 / dotenv 开关 | `src/flask/helpers.py:28-48` |
| `DEBUG` 配置默认值与描述符联动 | `src/flask/sansio/app.py:492-493,550-568` |
| `Flask.run` 优先级链与 CLI no-op 契约 | `src/flask/app.py:706-727,750-751` |
| 异常传播判定 | `src/flask/app.py:916-971` |
| Click 参数来源四级顺序 | `click/core.py:2275-2293`；自动 envvar 命名 `2896-2908` |
| 调试器包装 / 服务器兜底 | werkzeug `serving.py:1084-1090,377-397`；`debug/__init__.py:336-382` |
| 重载父子进程 | werkzeug `_reloader.py:169-176,266-282,436-465`；`serving.py:955-961` |

---

## 6. 边界结论

### 6.1 主路径结果（显式 `模块:工厂(参数)`）

- 解析严格确定：名称只接受 `ast.Name`/`ast.Call`，参数只接受 `literal_eval` 字面量（`cli.py:135-161`）；命令行 `--app` 经 Click 来源优先级压过 `FLASK_APP`，二者写入同一 `ScriptInfo.app_import_path`，无合并语义。
- 工厂按给定参数精确调用一次；签名不匹配抛带修复建议的 `NoAppException`，工厂内部异常透传；返回值非 Flask 实例同样报错（`cli.py:176-197`）。
- 加载完成后 debug 结论由 `FLASK_DEBUG`（含 `--debug` 回写）经描述符统一覆盖工厂内设置，除非 `set_debug_flag=False`；debug 同时联动 Jinja 自动重载。

### 6.2 边界路径结果（无名称/无路径的发现与失败模式）

- 无名称时严格按 **具名 `app`/`application` → 唯一 Flask 实例 → `create_app`/`make_app` 无参工厂** 降级；存在多个实例时直接歧义报错且不尝试工厂（`cli.py:55-64`）；带参工厂无法被启发式调用，只会得到改用 `:name(args)` 的提示。
- 完全无导入路径时按 `wsgi.py` → `app.py` 顺序以"异常即控制流"方式试探，全部落空才抛出含三种修复手段的 `NoAppException`（`cli.py:350-364`）。
- debug 边界：`FLASK_DEBUG` 缺省即 False；未显式提供的 `--debug` 默认值被来源检测主动丢弃，不会反向污染环境（`cli.py:471-477`）。
- 重载边界：父进程中的导入错误立即致命；重载子进程中的同类错误被降级为占位 app + 即时堆栈，进程存活并等待文件修复后自动重启；重载会重置全部内存态（含调试器帧/PIN），只有环境变量跨进程继承。

**优先级定论**：应用发现遵循 `--app` 命令行 > `FLASK_APP` 环境变量（dotenv 文件只能向环境注入、且永不覆盖 shell 已有值，文件间 `-e` > `.env` > `.flaskenv`）> 当前目录 `wsgi.py`/`app.py` 启发式扫描；debug 遵循显式 `--debug/--no-debug`（回写 `FLASK_DEBUG`）> `FLASK_DEBUG` 现状 > 工厂内 `app.debug`。重载器与错误显示分处进程层与 WSGI 中间件层，debug 仅在两个开关均未显式表态时充当共同默认值，二者可独立拆分，并通过"子进程占位 app + DebuggedApplication 包装"在导入失败场景下形成热修复闭环。

### 6.3 一项跨模块兼容条件

**重载子进程的"可重新导入"兼容条件**：Werkzeug 重载器不序列化任何 Python 对象，而是用 `sys.orig_argv` 重建命令行（`_reloader.py:169-176`）并仅以 `os.environ.copy()` 继承环境（`_reloader.py:273-275`），在全新解释器里重放整条 Flask CLI 发现链。因此兼容条件是：**目标模块与工厂必须能从磁盘按原导入路径被独立重新导入，且工厂所需的全部输入只能来自环境变量、磁盘文件或重放的命令行参数**。以编程方式传给 `FlaskGroup(create_app=...)` 的内存回调（`cli.py:563-591`）只有在入口脚本本身被重新执行、重新构造该 group 时才能在子进程存活；任何仅存在于父进程内存中的状态（闭包变量、已注册插件、运行时改过的 `sys.path`）都不会进入子进程。同理，`prepare_import` 对 `sys.path` 的注入（`cli.py:223-224`）也必须在子进程重放时重新成立，依赖父进程一次性 `sys.path` 操作的发现方式在重载后会失效。

---

## 7. 实证记录（补充证据）

分析过程中在工作区外的 `/tmp/task66_verify/` 用独立脚本驱动真实代码路径，结果与源码结论一致：

1. `FLASK_APP=envmod:envfactory` 经 resilient parsing 后 `ScriptInfo.app_import_path` 即为该值；同场景加 `--app climod:clifactory` 时命令行值胜出；两者皆无时为 `None`。
2. `_set_debug`：DEFAULT 来源返回 None 且不碰环境；COMMANDLINE/ENVIRONMENT 来源分别把 `FLASK_DEBUG` 置为 `1`/`0`；`get_debug_flag` 对 `0/false/no` 返回 False、对 `true/2` 返回 True、未设置返回 False。
3. 真实包 `mypkg:create_app('prod')` 走主路径得到带参工厂实例且二次 `load_app()` 命中同一缓存对象；仅给模块名时启发式命中 `create_app`；`FLASK_DEBUG=1` 加载后 `app.debug`、`config["DEBUG"]`、`jinja_env.auto_reload` 三者同步为 True。
4. `run_command` 异常分支：非重载身份下工厂异常以退出码 1 透传；重载身份下降级为占位函数（退出码 0），请求时原样 re-raise。
5. 开关耦合：`FLASK_DEBUG=1` 默认 `use_reloader=use_debugger=True`；`--no-reload` 得 `(False, True)`；`--no-debugger` 得 `(True, False)`。
6. dotenv（安装 python-dotenv 后）：`.env` 的 `FOO=env` 压过 `.flaskenv` 的 `FOO=flaskenv`；shell 预置 `FOO=shell-wins` 不被任何文件覆盖。

---

CLI应用工厂发现与环境变量优先级，标记丁。
