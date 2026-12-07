# 异步异常日志的上下文保留时点分析

> 分析对象：本仓库 structlog（当前分支 `task/283`，对应 26.1.0 之后的开发版本）。
> 分析方法：源码走读 + `asyncio` 实证脚本验证（Python 3.12）。实证脚本位于
> `/tmp/structlog-283-verify/`，结论均可复现。

## 1. 背景与问题定义

业务方的诉求是：异步接口在请求失败后，把异常审计交给 structlog，然后继续做请求收尾；
其中一部分调用方会立刻 `await` 日志协程，另一部分只把日志协程交给事件循环后续调度
（`asyncio.create_task(...)` 之类的"发射后不管"）。无论哪种调度方式，诊断信息中的
**异常本身、请求来源（request ID 等关联字段）、调用位置（callsite）** 都必须仍然指向
最初的失败现场。

structlog 的异步日志方法（`ainfo` / `aexception` / `alog` 等）并不是在另一个协程里
直接跑处理器链，而是把同步日志调用投递到线程池执行器：

- 原生过滤 logger：`src/structlog/_native.py:75`、`src/structlog/_native.py:194`、
  `src/structlog/_native.py:238`
- stdlib 集成 logger：`src/structlog/stdlib.py:468`（`BoundLogger._dispatch_to_sync`）
  以及已废弃的 `AsyncBoundLogger`：`src/structlog/stdlib.py:676`

三处实现的"跨线程桥"结构完全一致：

```python
# _native.py:68-78（aexception 的等价片段，普通 ameth 在 187-199 行）
thread_token = _ASYNC_CALLING_THREAD.set(
    (threading.get_ident(), threading.current_thread().name)
)
scs_token = _ASYNC_CALLING_STACK.set(sys._getframe().f_back)
ctx = contextvars.copy_context()
try:
    runner = await asyncio.get_running_loop().run_in_executor(
        None,
        lambda: ctx.run(lambda: self.error(event, *args, **kw)),
    )
finally:
    _ASYNC_CALLING_STACK.reset(scs_token)
    _ASYNC_CALLING_THREAD.reset(thread_token)
```

真正的处理器链（异常渲染、callsite 计算、JSON 渲染等）在**执行器工作线程**内、在
`ctx.run(...)` 复制出来的 contextvars 上下文中运行。因此"失败现场的信息能否保留"
取决于每类信息在**协程体开始执行、跨越 `run_in_executor` 之前**是否被冻结。

## 2. 三类诊断信息各自的捕获时点

### 2.1 异常信息（exc_info）：必须在协程体首次恢复执行时捕获

`aexception` 与同步 `exception` 的关键区别就在这里。同步版本只写一个惰性标记：

```python
# _native.py:47-52
def exception(self, event, *args, **kw):
    kw.setdefault("exc_info", True)
    return self.error(event, *args, **kw)
```

而异步版本在投递执行器**之前**就把 `True` 物化成真实的 `sys.exc_info()` 元组：

```python
# _native.py:62-65
# Exception info has to be extracted this early, because it is no longer
# available once control is passed to the executor.
if kw.get("exc_info", True) is True:
    kw["exc_info"] = sys.exc_info()
```

stdlib 版同理（`src/structlog/stdlib.py:530-535`），多一个 `exception is None` 的
兼容判断。CHANGELOG 23.1.0 明确记载了这一修复的原因（`CHANGELOG.md:417`）：

> `FilteringBoundLogger.aexception()` now extracts the exception info using
> `sys.exc_info()` before passing control to the asyncio executor (where
> original exception info is no longer available).

这里的"no longer available"是 Python 语言层面的约束：`sys.exc_info()` 返回的是
**当前执行线程的活动异常状态**，而该状态在解释器退出 `except` 块时即被清除。执行器
线程上根本不存在业务异常，所以惰性的 `exc_info=True` 留到工作线程再解析，只会拿到
`(None, None, None)`。下游 `_figure_out_exc_info`（`src/structlog/processors.py:614-637`）
对全 `None` 元组返回 `None`，`ExceptionRenderer` 随即**静默省略** `exception` 字段
（`src/structlog/processors.py:421-426`）——不会报错，但异常诊断直接消失。

**捕获时点结论**：异常信息的保留时点 = `aexception` 协程体第一次被事件循环恢复执行、
且业务 `except` 块尚未退出的那个时刻。它是三类信息中时点要求最苛刻的。

### 2.2 请求关联内容：在协程体首次恢复执行时快照，之后与原上下文隔离

请求来源通常有两条承载通道，两者都能跨执行器存活，但快照机制不同。

**(a) contextvars（推荐方式，`structlog.contextvars`）**
协程体在投递前执行 `ctx = contextvars.copy_context()`（`_native.py:72`），工作线程
通过 `ctx.run(...)` 在这份副本里运行处理器，`merge_contextvars` 处理器
（`src/structlog/contextvars.py:82-100`）从副本中读出 request ID 等字段。
快照时点是协程体首次恢复执行的时刻，副本与父协程此后的写入相互隔离。

**(b) bound logger 自身的 context（`log.bind(...)`）**
绑定值存在 logger 实例的 `self._context` 字典里（见 `_base.py:168`
`event_dict = self._context.copy()`），随 logger 对象闭包进入执行器，与线程和
contextvars 都无关，天然存活。

**(c) 已废弃的 threadlocal（`structlog.threadlocal`）不具备此能力。**
它基于 `threading.local`（`src/structlog/threadlocal.py:35-50`），数据绑定在线程上，
工作线程读到的是空存储。文档 `docs/contextvars.md:22-26` 也警告了线程/异步混合场景下
上下文互相不可见的问题。

**捕获时点结论**：请求关联内容的保留时点同样是协程体首次恢复执行的时刻（contextvars
在该点 `copy_context()`，bound context 随对象传递）。但与异常不同，它不依赖
"`except` 块是否还活着"——只依赖协程首次恢复时 contextvars 的内容。

### 2.3 调用位置（callsite）：帧指针与线程身份在协程体首次恢复执行时冻结

处理器链跑在工作线程里，若直接 `sys._getframe()` 或 `threading.get_ident()`，拿到的
会是 structlog 内部帧和线程池线程。structlog 用两个专用 ContextVar 解决：

```python
# src/structlog/contextvars.py:37-45
_ASYNC_CALLING_STACK: ContextVar[FrameType]      # 调用方帧
_ASYNC_CALLING_THREAD: ContextVar[tuple[int, str]]  # 调用方线程 (id, name)
```

- `_ASYNC_CALLING_STACK` 在协程体里被设为 `sys._getframe().f_back`
  （`_native.py:71`；stdlib 多一层包装所以是 `f_back.f_back`，`stdlib.py:464`）。
  处理器侧 `_find_first_app_frame_and_name` 优先读这个变量
  （`src/structlog/_frames.py:63`），再沿 `f_back` 跳过 `structlog` 前缀的帧，
  得到业务文件、函数名、行号。
- `_ASYNC_CALLING_THREAD` 在协程体里冻结 `(threading.get_ident(), current_thread().name)`
  （`_native.py:68-70`），`CallsiteParameterAdder` 的 thread/thread_name 处理器
  优先读它（`src/structlog/processors.py:811-824`）。这是 26.1.0 的修复
  （`CHANGELOG.md:73-75`）：此前异步日志报告的是执行器池线程而非请求线程。

两个变量都在 `copy_context()` 之前 `set`，因此随上下文副本进入工作线程；`finally`
里的 `reset` 只作用于调用方协程的上下文，不影响已经复制走的副本。

**捕获时点结论**：调用位置的保留时点也是协程体首次恢复执行的时刻。但要注意帧指针的
**语义**随调度方式变化（见第 4 节）：它冻结的是"协程体被恢复时的调用链"，不必然是
"创建协程对象的那一行业务代码"。

## 3. 三类信息是否具有相同的捕获时点？

**机制层面：是同一个冻结点，语义层面：不是同一种保证。**

三类信息全部在异步方法协程体**第一次被事件循环恢复执行**、同步执行到
`run_in_executor` 之前的那一小段同步序言里完成冻结，顺序为：

1. `aexception` 物化 `sys.exc_info()`（仅异常路径，`_native.py:64-65`）；
2. `_ASYNC_CALLING_THREAD.set(...)` 冻结线程身份（`_native.py:68-70`）；
3. `_ASYNC_CALLING_STACK.set(sys._getframe().f_back)` 冻结帧指针（`_native.py:71`）；
4. `contextvars.copy_context()` 快照请求上下文（`_native.py:72`）。

但它们对"冻结点所处的执行状态"依赖不同：

| 信息 | 冻结载体 | 对 `except` 块存活的依赖 | 对调用链形状的依赖 | 失败模式 |
|---|---|---|---|---|
| 异常 exc_info | `kw` 中的三元组 | **强依赖**：退出 except 后 `sys.exc_info()` 即全 None | 无 | `exception` 字段静默消失 |
| 请求关联（contextvars） | 复制的 Context | 不依赖 | 无 | 拿到快照时点的旧值（隔离特性） |
| 请求关联（bind） | logger 对象 `_context` | 不依赖 | 无 | 基本不会丢失 |
| 调用位置（文件/函数/行号） | 帧指针 ContextVar | 不依赖 | **强依赖**：见第 4 节 | 指向 asyncio 内部 `_run` |
| 调用位置（线程 id/name） | 线程 ContextVar | 不依赖 | 不依赖 | 无（26.1.0 已修复） |

换句话说：**冻结动作同时发生，但异常信息要求冻结点必须落在活动 `except` 块内，
callsite 要求冻结点的帧链仍挂在业务帧之下；请求上下文只要求冻结点存在即可。**

## 4. 两种调度方式下原有错误诊断是否仍然成立

### 4.1 方式一：调用方立刻 `await log.aexception(...)`（except 块内）

协程对象在 `except` 块内创建并立即被驱动，协程体的首次恢复发生在业务协程的挂起点上，
其 `f_back` 链直接连着业务帧。实证结果（`verify_async.py`、`verify_timing.py`）：

- `exc_info` 为真实三元组，traceback 非空，渲染出完整 `exception` 字段；
- callsite 的 `func_name`/`lineno` 精确指向 `await log.aexception(...)` 所在业务行；
- 线程 id/name 等于事件循环主线程（即请求线程），不是池线程；
- contextvars 中的 request ID 正常合并。

**结论：原有错误诊断完全成立。** 这也是 structlog 异步日志设计所针对的标准用法。

一个边界情况：协程对象在 `except` 内创建、但 `await` 延迟到 `except` 退出之后
（实证 `case_coro_inside_except_await_outside`）。此时协程体首次恢复时活动异常已被
清除，`sys.exc_info()` 返回全 None，渲染结果中 `exception` 字段消失；但帧指针仍指向
业务协程帧，callsite 依然正确。**决定异常能否保留的不是协程对象在哪创建，而是协程体
在哪一刻首次执行。**

### 4.2 方式二：把日志协程交给后续调度（`create_task` 发射后不管）

`asyncio.create_task(coro)` 只安排调度，协程体要等到事件循环下一次取得控制权、在
asyncio 自身的 `Task.__step`（实测帧名为 `_run`）中才首次恢复。实证
（`verify_async.py` 的 `scenario_detached_task`、`verify_frames.py`）：

- **异常信息丢失**：业务 `except` 块此时已经退出，`aexception` 序言里的
  `sys.exc_info()` 得到 `(None, None, None)`，最终日志没有 `exception` 字段；
- **callsite 指向内部**：序言捕获的帧是 asyncio 的 `_run` 帧，其 `f_back` 链是
  `_run_once → run_forever → ...`，业务帧根本不在链上。实测帧链：
  `_run -> _run_once -> run_forever -> run_until_complete -> run -> <module>`，
  `CallsiteParameterAdder` 产出的 `func_name="_run"`、行号落在 asyncio 源码上；
- **线程身份仍然正确**：任务体仍跑在事件循环线程上，冻结到的 id/name 就是请求线程；
- **请求关联仍然正确**：`copy_context()` 复制的是创建任务那一刻的上下文，request ID
  保留；实测在调度后再修改父上下文的 contextvar，日志里仍是调度时的旧值
  （`case_contextvar_mutated_after_schedule`，输出 `req-ORIGINAL` 而非
  `req-MUTATED`），这正是上下文隔离的预期行为；
- **bind 的上下文同样保留**：logger 对象随任务闭包存活，实测 `bound_key` 正常出现。

**结论：调度方式从"立即 await"改成"交给后续调度"后，原有错误诊断不再成立**——
异常内容与业务调用位置两项同时失效，剩下的只有请求关联和线程身份。值得强调的是这不是
structlog 的 bug：序言已经在语言允许的最早时点冻结信息，只是任务被驱动的时点本身已经
离开了失败现场。

## 5. 显式传递业务异常会改变哪些保证

调用方可以绕开对活动异常状态的依赖，自行把异常显式传入：

```python
try:
    await handler()
except SomeError:
    info = sys.exc_info()          # 或者直接传异常对象 exc
    asyncio.create_task(
        log.aexception("audit", exc_info=info)   # exc_info=exc 也可以
    )
```

`aexception` 只在 `exc_info` 缺失或为 `True` 时才调用 `sys.exc_info()`
（`_native.py:64`、`stdlib.py:532`）；一旦传入显式值，序言完全不碰活动异常状态，
值随 `kw` 进入执行器，由 `_figure_out_exc_info` 归一化：

- 传异常实例：包装成 `(type(e), e, e.__traceback__)`
  （`processors.py:621-622`）；
- 传三元组：校验后原样使用（`processors.py:624-629`）。

实证 `case_explicit_tuple_detached`：在分离任务模式下显式传 `sys.exc_info()` 快照，
日志成功渲染出完整 traceback；`verify_async.py` 的 `scenario_explicit_exception`
还证明在**没有任何活动异常**的帧里直接传异常对象同样可用。

显式传递改变的保证：

1. **异常信息与 `except` 块解耦**：这是它恢复的唯一一项保证。冻结时点从"协程体首次
   恢复"提前到"调用方执行 `sys.exc_info()` / 持有异常对象的时刻"，因此分离调度也能
   保留完整异常（含 traceback）。
2. **callsite 保证不变**：帧指针仍由序言在任务首次恢复时捕获，分离调度下依旧指向
   `_run`。显式异常无法修复调用位置；如需业务位置，只能由业务方自行把
   `func_name`/`lineno` 等作为普通 kwarg 显式记进日志。
3. **请求关联与线程身份保证不变**：本来就不依赖活动异常状态。
4. **生命周期责任转移给调用方**：异常对象与 traceback 帧被日志引用后，其 GC 生命周期
   延长到日志渲染完成；在"发射后不管"且任务可能被丢弃（事件循环关闭、任务取消）时，
   审计条目可能整条丢失，structlog 不提供持久化兜底。立即 `await` 模式则没有这个窗口。
5. **传值语义需自担**：传入非 `True` 的假值（如测试中的 `exc_info=42`）会被原样保留，
   下游无法识别时按各自规则处理；`aexception` 不会替调用方纠正
   （测试见 `tests/test_native.py:296-303`）。

## 6. 接入建议（针对本业务场景）

按可靠性从高到低：

1. **首选：在 `except` 块内立即 `await log.aexception(...)`，再做请求收尾。**
   三类信息全部精确归属失败现场，无需任何额外样板。await 的代价仅是一次线程池往返，
   不阻塞事件循环线程做 CPU 工作。
2. **若必须发射后不管（审计不能阻塞收尾）：在 `except` 块内显式冻结异常，并显式记录
   业务位置。** 即 `exc_info=sys.exc_info()`（或异常对象）+ 手工 kwarg 记录
   函数名/行号/请求阶段；请求 ID 继续走 `bind_contextvars` / `log.bind`，二者在分离
   任务下已验证可存活。同时应持有任务引用并在关停流程中统一 drain，避免任务静默丢失。
3. **不要依赖 threadlocal 承载请求关联**；跨执行器只有 contextvars 快照与 logger
   bind 两条可靠通道。
4. **配置侧确保异常渲染处理器在位**（`ExceptionRenderer`/`format_exc_info` 或
   `ConsoleRenderer`），否则即使 exc_info 正确捕获也不会出现在输出中。

## 7. 实证结果汇总

脚本：`/tmp/structlog-283-verify/verify_async.py`、`verify_timing.py`、
`verify_frames.py`（Python 3.12，PYTHONPATH 指向本仓库 `src/`）。

| 场景 | exc_info / exception | callsite | 线程身份 | 请求关联 |
|---|---|---|---|---|
| except 内立即 await | ✅ 真实三元组，完整 traceback | ✅ 业务函数与行号 | ✅ 请求线程 | ✅ |
| 协程 except 内创建、块外 await | ❌ 全 None，字段被省略 | ✅ 业务帧仍在链上 | ✅ | ✅ |
| `create_task` 分离调度（隐式异常） | ❌ 全 None，字段被省略 | ❌ 指向 asyncio `_run` | ✅ 请求线程 | ✅（快照隔离） |
| 分离调度 + 显式 `exc_info=sys.exc_info()` | ✅ 完整 traceback | ❌ 仍为 `_run` | ✅ | ✅ |
| 无活动异常 + 显式传异常对象 | ✅ 正常渲染 | ✅ 当前业务帧 | ✅ | ✅ |
| 调度后修改父 contextvar | — | — | — | ✅ 保留调度时旧值 |
| bound logger 上下文 + 分离调度 | — | — | — | ✅ 随对象存活 |

## 8. 关键源码索引

| 机制 | 位置 |
|---|---|
| 异步序言（exc_info 物化、线程/帧冻结、上下文快照） | `src/structlog/_native.py:55-83`、`179-202`、`218-248` |
| stdlib 异步分发 | `src/structlog/stdlib.py:450-474`、`524-535` |
| 已废弃 AsyncBoundLogger 的同名逻辑 | `src/structlog/stdlib.py:658-682` |
| 异步专用 ContextVar 定义 | `src/structlog/contextvars.py:37-45` |
| callsite 帧解析（优先读异步帧变量） | `src/structlog/_frames.py:39-80` |
| 线程参数的异步覆盖 | `src/structlog/processors.py:811-824` |
| exc_info 归一化与全 None 处理 | `src/structlog/processors.py:614-637` |
| ExceptionRenderer 静默省略逻辑 | `src/structlog/processors.py:421-426` |
| contextvars 合并处理器 | `src/structlog/contextvars.py:82-100` |
| 相关变更记录 | `CHANGELOG.md:73-75`（26.1 线程修复）、`340-341`（23.3 callsite）、`417-418`（23.1 exc_info 提前提取） |
