# disabled-log-cost.md — 关闭调试日志的成本边界与运行时提级策略

> 问题：高频接口希望在关闭 DEBUG 后消除相关请求开销，同时保留运维在运行时临时提高日志详细度的手段；拟使用 structlog 的级别过滤日志器，且接口中存在异步日志调用。
>
> 代码基线：当前工作区的 structlog 源码（git HEAD `8f13009`，26.1.0 发布之后的 Unreleased 主线；运行环境 Python 3.12.3 / Linux / 12 CPU）。文中 `路径:行号` 均可直接回到本检出核对；性能数字来自本次分析在本机运行的临时探针，方法与解读见第 7 节。

---

## 1. 结论先行：两个目标能否由同一种过滤策略同时满足？

**能，但不能直接指望 structlog 出厂的某一个“级别过滤日志器”同时拿到两种最优特性。** structlog 恰好把这两个目标拆在了两套实现里：

| 过滤实现 | 截断发生的位置 | 关闭 DEBUG 的成本（本机实测中位数） | 运行时改级后，业务组件**已持有**的日志入口 |
|---|---|---|---|
| 原生过滤日志器 `structlog.make_filtering_bound_logger(INFO)` | 日志方法本身在类生成时被替换成 `_nop` / `_anop`（`src/structlog/_native.py:169-170`），**最早截断** | 同步 ≈ **72 ns/次**；`await log.adebug()` ≈ **0.11 µs/次** | **不响应**。阈值是生成类中的闭包常量（`src/structlog/_native.py:264`），官方 docstring 明确写明“configured 之后不能改级别，需要动态能力请用 standard-library 方案”（`src/structlog/_native.py:102-109`）。已持有实例、缓存的绑定方法都被固化 |
| stdlib 动态栈：`structlog.stdlib.BoundLogger` + 链首 `filter_by_level` | 处理器链内部，**事件字典已经构建之后**（`src/structlog/stdlib.py:837-845`） | 同步丢弃 ≈ **1.06 µs/次**；异步 `await log.adebug()` 即使被过滤仍要走线程池，≈ **51.5 µs/次** | **立即响应**。每次事件都实时读取共享 `logging.Logger` 的 `disabled` 与 `getEffectiveLevel()`；`logger.setLevel(DEBUG)` 后，同一个 BoundLogger、`bind()` 派生入口、甚至缓存的 `log.debug` 绑定方法，下一次调用即按新级别裁决（已实测，见 5.2） |
| **统一策略（推荐）：可变级别源 + 方法入口早期闸门** | 日志方法入口：同步在构建 event_dict 之前；异步在提交 executor 之前 | 子类原型实测：同步 ≈ **140 ns/次**；异步关闭 ≈ **0.18 µs/次** | **立即响应**：级别源就是共享的 stdlib logger（或项目内可变级别对象），所有持有入口共享同一来源（已实测，见 6.2） |

也就是说：

1. **“关得干净、省得彻底”** 由原生静态过滤提供——低于阈值的方法字面量就是 `return None`，连事件字典和处理器链都不进入；异步关闭路径连线程池都不碰。
2. **“运行时临时提级、存量入口立即响应”** 由 stdlib 动态过滤提供——级别状态住在共享的 `logging.Logger` 上，structlog 每次调用重新裁决。
3. 两者并不矛盾，可以合并为**同一种策略：级别过滤，但是把裁决点前移到日志方法入口，并让级别阈值来自每次调用读取的可变来源**。这仍然是 structlog 的级别过滤（同样的级别数值、同样的 `isEnabledFor`/`filter_by_level` 语义、启用时仍走完整处理器链），只是不再把阈值固化进类。第 6 节给出两种可落地形态（零自定义类的“stdlib 动态栈 + 调用点守卫”，以及闸门内建的 `DynamicGateBoundLogger` 子类，代码均已在本机验证）。

若团队不接受任何自定义 wrapper，则选 **stdlib 动态方案 + 高频调用点 `isEnabledFor` 守卫**：链内 `filter_by_level` 负责覆盖所有调用点的兜底，调用点守卫负责把昂贵的参数准备和异步 executor 交接一并跳过。这同样是“一种过滤策略”（按实时级别裁决），只是设了两道闸门。

---

## 2. 一次日志调用的三个阶段：准备事件、事件处理、交给接收端

讨论“关闭输出能省什么”之前，必须把一次 `log.debug(...)` 的生命周期切成三段。过滤器只能在它所在的位置之后省钱；它之前的工作（尤其是调用方求值）无论如何都已经发生。

### 阶段 A —— 调用方准备事件（进入 structlog 之前）

业务代码写出的一次调用，例如：

```python
log.debug("order %s snapshot", order_id, payload=serialize_order(req))
```

在 structlog 的任何代码运行之前，Python 调用约定已经完成：

- 求值第一个位置参数 `event`（可能是字面量，也可能是 `f"order {order_id}"` 之类的表达式）；
- 求值位置参数元组 `(order_id,)`（用于 `%` 插值）；
- 构造关键字参数字典，并**逐个求值所有值表达式**——`serialize_order(req)`、大对象的 `repr`、拼接字符串、查询结果等都在此刻执行；
- 若 `log` 是 `structlog.get_logger()` 直接返回的 `BoundLoggerLazyProxy`，首次属性访问还会触发代理装配：调用 logger factory、实例化 wrapper（`src/structlog/_config.py:419-429`）。装配后代理仍可能每次调用都重新组装 BoundLogger，除非开启 `cache_logger_on_first_use=True`（`src/structlog/_config.py:389-395`；性能文档 `docs/performance.md:8-29` 明确建议高频路径持有本地 logger）。
- 另外，`log.bind(**ctx)` 会创建新 BoundLogger 并复制上下文 dict（`src/structlog/_base.py:74-82`）；请求级 `bind` 是一次性成本，不属于每条 debug，但“每条日志都重新 bind”会把它带进热路径。

**关键边界：阶段 A 的工作不在任何日志过滤器的节省范围内。** 即使原生过滤把 `debug` 替换成了 `_nop`，Python 仍会先把 `serialize_order(req)` 算完、把 kwargs dict 建好。本次探针实测：

- 原生 INFO logger 上调用 `nlog.debug("evt", payload=prepare_payload())`（`prepare_payload` 内部计数），过滤生效但 `prepare_payload()` 仍被调用 **1 次**；
- 改成 `if nlog.is_enabled_for(logging.DEBUG): nlog.debug(...)` 守卫后，关闭态下 `prepare_payload()` 调用 **0 次**。

因此高频接口里最贵的 debug 开销往往不是 structlog，而是**为 debug 准备的参数**；这部分只能靠调用点守卫或惰性构造消除。

### 阶段 B —— structlog 事件处理（构建 event_dict 与跑处理器链）

进入 BoundLogger 后，同步路径是 `BoundLoggerBase._proxy_to_logger`（`src/structlog/_base.py:193-226`）→ `_process_event`（`src/structlog/_base.py:123-191`），顺序为：

1. `event_dict = self._context.copy()`（`src/structlog/_base.py:168`）——把 `bind()` 累积的上下文复制成事件字典；
2. `event_dict.update(event_kw)`（`src/structlog/_base.py:169`）——装入阶段 A 已求值的关键字参数；stdlib wrapper 还会把位置参数收进 `event_kw["positional_args"]`（`src/structlog/stdlib.py:286-287`）；
3. 写入 `event_dict["event"] = event`（`src/structlog/_base.py:171-172`）；
4. 按配置顺序执行处理器链（`src/structlog/_base.py:173-174`）。典型生产链为：
   `merge_contextvars` → `add_log_level` → **`filter_by_level`** → `TimeStamper` → `CallsiteParameterAdder` → `StackInfoRenderer` / `format_exc_info` / `dict_tracebacks` → `JSONRenderer` / `ConsoleRenderer`；
5. 末处理器返回 `str/bytes/bytearray/tuple/dict`，归一化为传给接收端的 `(args, kw)`（`src/structlog/_base.py:176-191`）。

链中处理器可以通过抛 `structlog.DropEvent` 中止事件；该异常继承 `BaseException`（`src/structlog/exceptions.py:13-18`，刻意不是 `Exception`，因为它不是错误），由 `_proxy_to_logger` 捕获后返回 `None`（`src/structlog/_base.py:222-226`），对业务调用完全透明。

### 阶段 C —— 交给接收端（sink / 输出）

`_process_event` 返回后，`_proxy_to_logger` 执行最后一步（`src/structlog/_base.py:224`）：

```python
return getattr(self._logger, method_name)(*args, **kw)
```

接收端有两种形态，成本边界不同：

- **stdlib 接收端**（`logger_factory=LoggerFactory()`，wrapper 为 `structlog.stdlib.BoundLogger`）：调用 `logging.Logger.debug(...)`。CPython 先在 `Logger.debug` 内做一次 `isEnabledFor`（检查 `self.disabled`、每级别缓存 `self._cache`、`manager.disable`、`level >= getEffectiveLevel()`）；通过后进入 `_log`：`findCaller` 沿栈查找调用文件名/行号（callsite 成本）→ `makeRecord` 构造 `LogRecord` → `handle` → `callHandlers` → 每个 handler 加锁、过滤、格式化、`emit`（stdout/stderr、文件、socket、`QueueHandler` 等真实 I/O 与锁竞争）。
- **structlog 原生接收端**（`PrintLoggerFactory` / `WriteLoggerFactory` / `BytesLoggerFactory`）：直接调用包装 logger 的同名方法，没有 `LogRecord`/handler 层。例如默认 `PrintLogger.msg` 在文件锁内执行 `print(message, file=..., flush=True)`（`src/structlog/_output.py:110-119`）——**每个事件都 `flush=True`**，是不可忽视的接收端成本；`WriteLogger`/`BytesLogger` 面向文件/字节序列化场景，性能文档推荐在自有日志中使用（`docs/performance.md:37-40, 71-86`）。

> 异步 `a*` 调用在阶段 B/C 之间还插入一个“线程池交接”步骤，见第 4 节。

### 三阶段时序与各过滤策略的省略范围

```
业务代码                structlog BoundLogger                          接收端
──────────────────────────────────────────────────────────────────────────────────────
求值 event/args/kw  ──►  方法入口闸门  ──►  context.copy + event_dict  ──►  处理器链
(阶段 A；过滤器管不到)    截断点 0：nop / 动态gate   (阶段 B 开头)            时间戳/callsite/
                                                         │                   栈/异常/JSON 渲染
                                                         └─ 调 wrapped logger 方法 ──► 阶段 C
                                                                                          LogRecord+handler+IO
                                                                                          或 Print/Write 写盘
异步 a*：在“方法入口闸门”之后、处理器链之前，可能插入 run_in_executor 线程交接
```

| 工作项 | 原生静态 `_nop` | 动态早期闸门（推荐） | stdlib 链首 `filter_by_level` | 无 structlog 过滤、靠 stdlib 兜底 |
|---|---|---|---|---|
| A：调用方参数/kwargs 表达式求值 | **仍付**（守卫可免） | **仍付**（守卫可免） | **仍付** | **仍付** |
| 方法调用 / 协程对象开销 | 付，极小（72 ns / 0.11 µs） | 付，极小（140 ns / 0.18 µs） | 付 | 付 |
| `context.copy()` + event_dict 分配 | **省去** | **省去**（闸门在其前） | 付（约 1 µs 内的主要部分） | 付 |
| 链上位于过滤器之前的处理器 | 省去 | 省去 | 付（因此文档要求 filter 尽量放第一） | 付 |
| 级别裁决 | 无裁决（方法已被替换） | 一次实时级别比较 | 一次比较 + 构造/抛出/捕获 `DropEvent` | 无 structlog 裁决 |
| 时间戳、callsite、栈/异常格式化、JSON 序列化 | **省去** | **省去** | **省去**（DropEvent 终止链） | **仍付**（实测 ≈ 5.9 µs 才在 stdlib 入口被丢） |
| C：LogRecord、栈遍历、handler 锁/格式化/IO | 省去（根本不进入接收端方法） | 省去 | 省去（`_base.py:224` 不会执行） | **省去**（stdlib `Logger.debug` 入口丢弃） |
| 异步 executor 线程交接 | 关闭时**省去**（`_anop`） | 关闭时**省去**（提交前返回） | **仍付**：过滤在 worker 线程内发生（≈ 51.5 µs） | **仍付**，且 worker 内跑完整条链 |

**一句话边界：关闭输出能省去的是“裁决点之后”的全部工作（处理器后半段、渲染序列化、LogRecord/handler/I/O、异步线程交接）；裁决点越靠前，省得越多。裁决点之前的调用方参数准备，任何日志过滤器都省不掉，需要 `isEnabledFor` 守卫或惰性参数。**

---

## 3. 级别过滤在源码中的三个截断位置

### 3.1 截断点 0：原生过滤类把低级别方法直接换成 nop（最早，但阈值固化）

`make_filtering_bound_logger(min_level)` 接受整数或级别字符串，归一化后返回六个**预建类之一**（`src/structlog/_native.py:132-135, 275-289`：`BoundLoggerFilteringAtNotset/Debug/Info/Warning/Error/Critical`）。类生成器 `_make_filtering_bound_logger` 中：

```python
def make_method(level):
    if level < min_level:
        return _nop, _anop          # src/structlog/_native.py:169-170
    ...
```

而 `_nop` / `_anop` 的全部实现就是：

```python
def _nop(self, event, *args, **kw): return None          # _native.py:39-40
async def _anop(self, event, *args, **kw): return None   # _native.py:43-44
```

所以 INFO 阈值下，`log.debug` 在**类字典层面**就是 `_nop`，`await log.adebug(...)` 就是驱动 `_anop` 协程；调用不会进入 `_proxy_to_logger`，阶段 B/C 全部不存在。阈值同时被固化在 `log()`/`alog()` 的内联判断（`src/structlog/_native.py:209-226`）和自省方法里：

```python
meths["is_enabled_for"] = lambda self, level: level >= min_level   # _native.py:264
meths["get_effective_level"] = lambda self: min_level               # _native.py:265
```

官方对取舍的原文说明（`src/structlog/_native.py:102-109`）：

> Compared to using structlog's standard library integration and the `filter_by_level` processor:
> - It's faster because once the logger is built at program start; it's a static class.
> - **For the same reason you can't change the log level once configured. Use the dynamic approach of standard-library instead, if you need this feature.**

另注意：structlog 的**内置默认** wrapper 正是 `make_filtering_bound_logger(0)`（NOTSET，所有级别都通过的原生类），默认 factory 是 `PrintLoggerFactory()`，默认链以 `ConsoleRenderer` 结尾（`src/structlog/_config.py:40-63`）。也就是说裸用 `structlog.get_logger()` 时没有任何级别过滤，DEBUG 会走完整彩色渲染并 `print(flush=True)`；“使用级别过滤日志器”是一次显式配置选择。

### 3.2 截断点 1：链首处理器 `filter_by_level`（动态，但 event_dict 已建）

实现位于 `src/structlog/stdlib.py:816-845`，核心裁决：

```python
if (
    # We can't use logger.isEnabledFor() because it's always disabled when
    # a log entry is in flight on Python 3.14 and later,
    not logger.disabled
    and NAME_TO_LEVEL[method_name] >= logger.getEffectiveLevel()
):
    return event_dict
raise DropEvent
```

两个对本分析重要的细节：

- 它**不使用** `logger.isEnabledFor()` 的缓存裁决，而是直接比较方法级别与 `logger.getEffectiveLevel()`。后者在 logger 自身 `level == NOTSET` 时沿 parent 链实时向上查找，因此对**任何层级** logger 的 `setLevel`（子 logger 自身或根 logger）都即时反映；`logger.disabled` 也被实时检查。
- 文档与 docstring 都要求把它放在处理器链开头（`src/structlog/stdlib.py:822-824`；`docs/standard-library.md:90-94`），以便在时间戳、callsite、异常格式化、JSON 渲染等昂贵处理器之前中止。

它的成本边界是：阶段 A 已完成、`event_dict` 已分配且 context 已拷贝、`DropEvent` 异常已构造并被捕获。本机实测该丢弃路径 ≈ 1.06 µs/次（6 键绑定上下文），约为静态 nop 的 15 倍，但比“跑完渲染再被 stdlib 丢弃”的 ≈ 5.94 µs 便宜约 5.6 倍。

### 3.3 截断点 2：stdlib `Logger` 自身过滤（最晚，structlog 链已跑完）

如果处理器链里没有 `filter_by_level`，末处理器（如 `JSONRenderer`）已经把事件序列化成字符串，`_base.py:224` 才调用 `logging.Logger.debug`。CPython 3.12 的实现是：

```python
def isEnabledFor(self, level):
    if self.disabled:
        return False
    try:
        return self._cache[level]
    except KeyError:
        _acquireLock()
        try:
            if self.manager.disable >= level:
                is_enabled = self._cache[level] = False
            else:
                is_enabled = self._cache[level] = (level >= self.getEffectiveLevel())
        finally:
            _releaseLock()
        return is_enabled

def debug(self, msg, *args, **kwargs):
    if self.isEnabledFor(DEBUG):
        self._log(DEBUG, msg, args, **kwargs)
```

此时 structlog 的全部处理与渲染成本已经支付，只省下 `_log` 之后的 `LogRecord`/callsite/handler/IO。实测该路径 ≈ 5.94 µs/次。运行时 `Logger.setLevel` 会执行 `self.manager._clear_cache()` 清掉级别缓存，所以这条路径的级别切换同样是即时的——问题从来不是“能不能动态”，而是“截断得够不够早”。

---

## 4. 接口中的异步日志调用：两条 `a*` 路径的成本边界完全不同

structlog 的异步方法（`adebug`/`ainfo`/…，`a` 前缀）语义是“**把同步处理器链卸载到线程池执行，避免阻塞事件循环**”，而不是“写入异步队列接收端”。调用方 `await` 会一直等到工作线程内整条链和 sink 调用完成。文档明确提示这有额外计算成本（`docs/standard-library.md:49-61`；`docs/performance.md:45-49`）。

### 4.1 原生过滤 logger 的 `adebug`：关闭时就是 `_anop`，无线程交接

`src/structlog/_native.py:179-202` 中，级别通过时的 `ameth` 才会：设置 `_ASYNC_CALLING_THREAD` / `_ASYNC_CALLING_STACK` token（供 callsite 收集在 executor 下还原调用帧）、`contextvars.copy_context()`、然后 `await asyncio.get_running_loop().run_in_executor(None, lambda: ctx.run(lambda: self._proxy_to_logger(...)))`。

而低于阈值时类上的 `adebug` 直接是 `_anop`（`_native.py:170`）：一次协程创建 + 立即返回，**没有 contextvars 拷贝、没有 executor 提交**。实测关闭态 `await n_info.adebug(...)` ≈ **0.112 µs/次**。

### 4.2 stdlib `BoundLogger.adebug`：无条件交接 executor，过滤发生在工作线程

`src/structlog/stdlib.py:476-482`：

```python
async def adebug(self, event, *args, **kw):
    await self._dispatch_to_sync(self.debug, event, args, kw)
```

而 `_dispatch_to_sync`（`src/structlog/stdlib.py:450-474`）**不做任何级别预判**，每次都执行 token 设置、`contextvars.copy_context()` 和：

```python
await asyncio.get_running_loop().run_in_executor(
    None,
    lambda: ctx.run(lambda: meth(event, *args, **kw)),
)
```

`meth` 就是 `self.debug`，进入工作线程后才走 `_process_event` 并被链首 `filter_by_level` 丢弃。实测 INFO 阈值下被过滤的 `await sl_drop.adebug(...)` ≈ **51.5 µs/次**（顺序 await 中位数），其中绝大部分是默认 `ThreadPoolExecutor` 的提交、队列、线程唤醒与 future 往返（叠加 contextvars 拷贝）；约为同步链内丢弃（1.06 µs）的 48 倍、原生 `_anop`（0.11 µs）的 460 倍。

这对高频异步接口有两个实际后果：

1. **被关闭的 debug 仍在消耗线程池资源。** `run_in_executor(None, ...)` 使用事件循环的默认 executor（CPython 默认线程数 `min(32, os.cpu_count()+4)`）。大量被过滤的 `adebug` 会排队占用 worker，而 `ainfo`/`aerror`（以及原生 `a*` 启用路径）共用同一个默认池，可能形成队列竞争与延迟抖动。
2. **裁决时机被推迟。** 链内过滤在 worker 执行时刻才读级别；若运维在事件已提交、尚在队列中时切换级别，在途事件的去留取决于切换后的级别。方法入口闸门（调用时刻、事件循环线程内裁决）没有这个窗口。

已废弃的 `structlog.stdlib.AsyncBoundLogger`（`src/structlog/stdlib.py:564-719`，23.1.0 起弃用，见类 docstring `:568-575`）是同一套 executor 模式（`_dispatch_to_sync` 在 `:658-682`），结论相同。若真正想要接收端队列化/异步落盘，应在 logging 接收端使用 `logging.handlers.QueueHandler` + `QueueListener`（或独立日志进程/sidecar），而不是依赖 `a*` 方法。

> 对本任务的直接含义：**“级别过滤 + 异步调用”不会自动继承静态 nop 的低成本。** 选 stdlib 链内过滤时，必须在异步调用点之外再加早期闸门（调用点 `if log.isEnabledFor(DEBUG): await log.adebug(...)`，或 6.2 的闸门子类），才能在关闭态跳过 executor。

---

## 5. 切换详细度后，业务组件已持有的日志入口如何响应

### 5.1 组件手里的“日志入口”具体是什么

典型代码在组件构造或模块级持有：

```python
class OrderService:
    def __init__(self):
        self.log = structlog.stdlib.get_logger("svc.order").bind(component="order")
        self._debug = self.log.debug        # 也可能缓存更窄的绑定方法
```

也可能模块级 `log = structlog.get_logger("svc.order")` 直接持有 `BoundLoggerLazyProxy`。切换级别时这些对象会不会变，取决于**级别状态住在哪一层**。

### 5.2 stdlib 动态路径：共享 `logging.Logger`，所有存量入口下次调用即生效（已实测）

结构上，每个 BoundLogger 都持有 `self._logger`（`src/structlog/_base.py:58`）；`LoggerFactory.__call__` 在传入名字时直接 `return logging.getLogger(args[0])`（`src/structlog/stdlib.py:746-767`），即按名字返回 stdlib 的单例 logger。`bind()` 生成的新 BoundLogger 只复制 context，**共享同一个 `_logger` 和同一组 processors**（`src/structlog/_base.py:74-82`）；缓存的 `self._debug = self.log.debug` 绑定方法最终也调用同一个 BoundLogger 的 `_proxy_to_logger`。

而 `filter_by_level` 每次调用都实时读取 `logger.disabled` 与 `logger.getEffectiveLevel()`（`src/structlog/stdlib.py:837-842`），没有任何 structlog 侧的阈值缓存。因此运维侧任何改变该 stdlib logger 有效级别的动作——管理端点/信号处理里 `logging.getLogger("svc.order").setLevel(logging.DEBUG)`、对根 logger `setLevel`（名为 NOTSET 的子 logger 沿 parent 链继承）、`logging.config.dictConfig(...)` 热重载、配置中心推送——都会被**所有已经持有入口的组件**在下一次日志调用时观察到，无需重启、无需重新注入 logger。

本次探针的真实运行输出（同一进程内先配置、再切换、再回滚）：

```text
[stdlib] held bl: BoundLogger | wrapped: costbench.demo | effective: 20
[stdlib] collected at INFO: ['INFO']                         # bl.debug 被链过滤丢弃，bl.info 到达 handler
[stdlib] after setLevel(DEBUG): effective = 10 | isEnabledFor(DEBUG) = True
[stdlib] collected after raise: ['INFO', 'DEBUG', 'DEBUG']  # 同一个 bl.debug 与缓存的 held_debug 都放行
[stdlib] collected after rollback (expect 3): 3              # 回到 INFO 后新 debug 再次被丢
[stdlib] after logger.disabled toggle, count (expect 3): 3   # logger.disabled=True 时连 info 也被丢
```

需要同时注意的三个层级细节：

- **handler 也有级别。** 把 logger 放到 DEBUG 只打开 structlog 闸门和 `Logger` 裁决；若某个 handler 自身 `setLevel(logging.INFO)` 或挂了过滤项，DEBUG 记录仍会在 `Handler.filter` 阶段被丢弃。热切换 runbook 应同时调整 logger 与 handler（或确认 handler 为 NOTSET），`dictConfig` 整体重配最稳妥。
- **在途异步事件的裁决时刻**（见 4.2）：stock `adebug` 的链过滤在 worker 内执行，队列中的事件可能跨越切换时刻；早期闸门则在调用时刻裁决。
- **`cache_logger_on_first_use=True` 不影响级别动态性**（缓存的 BoundLogger 仍共享 stdlib logger），但此后再次 `structlog.configure(...)` 更换 wrapper/processors 对已缓存实例无效（`docs/performance.md:31-35`）。lazy proxy 未缓存时，每次方法访问都会经 `__getattr__` → `bind()` 装配新 BoundLogger（`src/structlog/_config.py:419-429`），同样共享 stdlib 级别源。

### 5.3 原生静态路径：阈值固化在类里，存量入口对运行时切换无反应（已实测）

如 3.1 所述，`make_filtering_bound_logger(INFO)` 返回的是 `BoundLoggerFilteringAtInfo` 类；组件持有的实例及其 `debug` 绑定方法上，`debug` 就是函数 `_nop`。它**不引用任何 `logging.Logger` 的级别**（其 `_logger` 通常是 `PrintLogger`/`ReturnLogger` 之类的输出对象），所以：

- 运行时 `logging.getLogger().setLevel(logging.DEBUG)`、改环境变量、改日志配置文件，对它毫无影响；
- 再次调用 `structlog.configure(wrapper_class=make_filtering_bound_logger(logging.DEBUG))` 只改变全局默认，只有**之后新装配**的 logger（新的 `get_logger()`、未缓存代理的首次使用）会使用 DEBUG 类；组件构造时已拿到的真实 BoundLogger 继续是 INFO 类；
- 即使组件持有的是 lazy proxy，若已经触发过装配，后续方法调用拿到的也是旧类实例（开了 `cache_logger_on_first_use` 时更是永久缓存）。

探针实证：

```text
[native INFO] type(nlog).debug is _nop : True
[native INFO] type(nlog).adebug is _anop: True
[native INFO] is_enabled_for(DEBUG)     : False | effective: 20
[native] sink after debug+info: ['info']
[native] records after logging.root->DEBUG (expect only info): 1   # 根 logger 放到 DEBUG，旧入口仍静默
[native] NEW DEBUG-class logger emitted: ['debug'] | old held nlog.debug still _nop: True
```

也就是说，目标二（不重启、对**已有组件持有的入口**临时提级）与静态原生过滤**互斥**。若想保留 nop 级关闭成本又要热切换，只有三种架构选择：

1. **动态早期闸门**（第 6 节推荐）：把阈值从类常量换成每次调用读取的可变来源；
2. **稳定门面 + 原子替换**：组件持有一个 `LogHandle` 门面而不是具体 logger，门面内 `current` 指向当前级别类生成的实例，提级时原子替换 `current`，组件经门面转发调用。代价是每次调用多一层属性/方法转发，且所有组件必须注入同一个门面实例（依赖注入要到位）；
3. **重启/滚动发布**切换 `min_level`——这是部署手段，不是运行时运维手段。

### 5.4 两种策略的切换行为对照

| 运维动作 | stdlib + `filter_by_level` | 原生 `make_filtering_bound_logger` | 动态早期闸门（推荐） |
|---|---|---|---|
| `logging.getLogger(name).setLevel(DEBUG)` | 存量入口下次调用立即生效 | 完全无效 | 生效（provider 指向该 logger 时） |
| `structlog.configure(新 min_level)` | 与 wrapper 无关，级别以 stdlib 为准 | 仅影响切换后新装配的 logger | 取决于 provider 实现 |
| 配置中心/自定义原子级别开关 | 需自己把开关写到 stdlib logger | 无效 | 直接作为 provider，天然生效 |
| 进程重启 | 按持久化 logging 配置生效 | 按新的 `min_level` 生效 | 按 provider 的持久化初始值生效 |
| 关闭态单次成本 | 同步 ~1.06 µs；异步 ~51.5 µs（含 executor） | 最低：72 ns / 0.11 µs | 接近最低：~140 ns / 0.18 µs |

---

## 6. 推荐方案：用“同一个级别过滤策略”同时满足两个目标

设计原则只有两条：**(a) 裁决点尽量前移到方法入口/调用点，且在任何事件准备工作（event_dict、渲染、executor）之前；(b) 级别阈值来自一个所有日志入口共享、可在运行时变更的来源。** 这样“关闭时消除开销”和“运行时临时提级”就是同一套裁决机制的两种状态，而不是两套互相冲突的配置。

### 6.1 方案 A：零自定义类 —— stdlib 动态栈 + 高频调用点守卫

配置（使用本检出 API）：

```python
import logging
import structlog
from structlog.stdlib import BoundLogger, LoggerFactory, filter_by_level

# 生产中用 logging.config.dictConfig(...) 统一配置 logger 与 handler 级别
logging.basicConfig(level=logging.INFO, format="%(message)s")

structlog.configure(
    wrapper_class=BoundLogger,
    logger_factory=LoggerFactory(),
    processors=[
        filter_by_level,                        # 链内兜底；尽量放在第一位
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.JSONRenderer(),
    ],
)

log = structlog.stdlib.get_logger("svc.order").bind(component="order")
```

高频接口中，把昂贵的参数准备与异步提交放在守卫之后。`BoundLogger.isEnabledFor` 是长期存在的 stdlib 透传方法（`src/structlog/stdlib.py:412-416`；本检出另加了 snake 别名 `is_enabled_for`，`src/structlog/stdlib.py:418-432`）：

```python
# 同步：守卫本身约 90 ns（级别缓存命中）；关闭时跳过参数构造、event_dict 与整条链
if log.isEnabledFor(logging.DEBUG):
    log.debug("order snapshot", payload=serialize_order(req))

# 异步：守卫位于事件循环线程、executor 之前；关闭时连 adebug 协程都不会创建
if log.isEnabledFor(logging.DEBUG):
    await log.adebug("order snapshot", payload=serialize_order(req))
```

运维提级/复位（建议挂在内部管理端点或 SIGHUP 上，并加 TTL 自动复位）：

```python
logging.getLogger("svc.order").setLevel(logging.DEBUG)   # 临时提高详细度
# ... 排障窗口结束 ...
logging.getLogger("svc.order").setLevel(logging.INFO)    # 复位；所有存量 log 入口立即响应
```

优点：不引入自定义代码；与团队既有的 stdlib 日志、第三方库日志、`dictConfig`/handler 生态完全统一；守卫还顺手解决了阶段 A 的参数求值成本。缺点：要求改造高频调用点；若历史代码中 debug 调用点成百上千、无法逐一加守卫，则用方案 B。

### 6.2 方案 B：把早期动态闸门内建进 wrapper —— `DynamicGateBoundLogger`（已实测验证）

下面的子类继承 `structlog.stdlib.BoundLogger`：级别源就是共享的 stdlib logger（`isEnabledFor` 动态、尊重 `disabled`/`manager.disable`，`setLevel` 会清缓存）；闸门在 `super().debug()`（构建 event_dict）之前、在 `super().adebug()`（提交 executor）之前。

```python
import logging
from structlog.stdlib import BoundLogger


class DynamicGateBoundLogger(BoundLogger):
    def debug(self, event=None, *args, **kw):
        if self.isEnabledFor(logging.DEBUG):
            return super().debug(event, *args, **kw)
        return None

    async def adebug(self, event=None, *args, **kw):
        if self.isEnabledFor(logging.DEBUG):
            return await super().adebug(event, *args, **kw)
        return None

    # 其余级别按同一模式补齐，例如：
    # def info(self, event=None, *args, **kw):
    #     if self.isEnabledFor(logging.INFO):
    #         return super().info(event, *args, **kw)
    # async def ainfo(self, event=None, *args, **kw):
    #     if self.isEnabledFor(logging.INFO):
    #         return await super().ainfo(event, *args, **kw)
    # warning/error/critical 同理（阈值分别为 logging.WARNING/ERROR/CRITICAL）。
```

配置时作为 `wrapper_class`，链中保留 `filter_by_level` 作为第二道防线（两者读同一级别源，结论一致；即使某处绕过子类直接调用链，过滤仍在）：

```python
structlog.configure(
    wrapper_class=DynamicGateBoundLogger,
    logger_factory=LoggerFactory(),
    processors=[
        filter_by_level,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.JSONRenderer(),
    ],
)
```

该原型在本工作区真实运行的验证输出：

```text
at INFO collected: ['INFO']
after DEBUG switch collected: ['INFO', 'DEBUG', 'DEBUG']
gate sync debug-off cost :    139.7 ns/call
gate async adebug-off    :     0.183 us/call
```

即：配置走的是标准 `structlog.configure(...)` + `structlog.stdlib.get_logger("dyn.gate2").bind(...)`；INFO 下同步/异步 debug 均在入口被闸住、只有 INFO 输出；`lg.setLevel(logging.DEBUG)` 后**同一个持有实例**的同步与异步 debug 立即到达 handler。关闭成本与静态 `_nop`（72 ns / 0.11 µs）同量级，比裸 `filter_by_level` 丢弃（1.06 µs / 51.5 µs）低约一个数量级（异步低约 280 倍）。

若级别来源不是 stdlib（例如由配置中心/特性开关统一管控、接收端用 `WriteLogger` 而非 stdlib），可使用等价的 provider 形式：构造时注入 `level_provider: Callable[[], int]`，闸门判断 `level >= self._level_provider()`。本次也验证了该形态：以 `src_logger.getEffectiveLevel` 为 provider 时，`setLevel` 热切换同样生效，关闭态同步 ≈ 168 ns、异步 ≈ 0.27 µs；provider 换成项目内一个带锁/原子变量的可变级别对象即可对接任意运维通道。

### 6.3 选型建议

- **已标准化在 stdlib logging 上、能改造高频调用点**：选方案 A。它就是“structlog 级别过滤策略”的动态形态，运维习惯（`setLevel`/`dictConfig`）零学习成本。
- **高频接口调用点多、无法逐点加守卫，或压测表明异步 `a*` 关闭路径的 executor 成本不可接受**：选方案 B。它把同一策略的截断点前移到入口，是两个目标的最优交集。
- **级别在启动时确定、整个生命周期不变、追求理论最低关闭成本**：才使用 `make_filtering_bound_logger(INFO)`（这是 `docs/performance.md:5-6, 56-86` 推荐的“as fast as it gets”配置）；此时运行时提级靠重启或第 5.3 节的门面替换。
- **明确反模式**：使用静态 `make_filtering_bound_logger` 作为唯一过滤手段，同时以为运维改 `logging` 级别能让存量组件的 debug 开口——两套级别源互不相通，实测无效。

---

## 7. 本机成本实测（用于界定成本边界，非容量承诺）

**方法**：直接以本检出 `src/` 导入 structlog（未安装第三方依赖；仅用标准库）；Python 3.12.3，Linux 6.8，12 CPU。每个 logger 预绑定 6 个典型请求上下文字段（`user_id/request_id/path/method/status/duration_ms`，取值对齐仓库自带 `benchmarks/test_benchmarks.py:25-32` 的 `KWARGS`）。同步计时用 `time.perf_counter()`，50 万次/轮 × 7 轮取中位数（启用路径迭代量下调）；异步在单个 `asyncio.run` 内**顺序 await** 测量，反映单请求延迟形态而非并发吞吐；接收端为 `VoidSink`/`NullHandler`/收集用 `ListSink`。微基准数字随机器/负载波动，应关注**相对量级与截断位置的阶梯**。

| 编号 | 路径（除标注外均为 DEBUG 关闭态） | 中位数成本 | 实际截断位置 |
|---|---|---|---|
| S1 | 原生 `log.debug`（静态 `_nop`，同步） | **71.9 ns** | 方法即 `_nop`（截断点 0） |
| G1 | 方案 B 动态闸门子类 `log.debug`（同步） | **139.7 ns** | 方法入口实时裁决 |
| G2 | provider 动态闸门 `log.debug`（同步） | 167.6 ns | 方法入口实时裁决 |
| G0 | 单独一次 `log.isEnabledFor(DEBUG)`（缓存命中） | 92.8 ns | 调用点守卫本身 |
| S2 | stdlib + 链首 `filter_by_level` 丢弃（同步） | **1060 ns** | 链内处理器（截断点 1） |
| S3 | stdlib 无 structlog 过滤：JSON 全渲染后被 stdlib 丢弃 | **5943 ns** | `Logger.debug`（截断点 2） |
| S4 | 对照：stdlib `info` 全量 → `NullHandler` | 12942 ns | 完整阶段 C |
| S5 | 对照：原生 `info` 全量 JSON → 直写 VoidSink | 5609 ns | 完整链 + 直接 sink |
| A1 | 原生 `await log.adebug`（`_anop`） | **0.112 µs** | 协程即 `_anop`，无 executor |
| GA | 方案 B `await log.adebug` 闸门关闭 | **0.183 µs** | executor 之前 |
| GAA | provider 闸门 `await adebug` 关闭 | 0.270 µs | executor 之前 |
| A2 | stdlib `await log.adebug` 被 `filter_by_level` 丢弃 | **51.45 µs** | worker 线程内链过滤 |
| A5 | 对照：原生 `await ainfo` 全量（executor 卸载） | 65.84 µs | worker 内完整链 |
| A3 | 对照：stdlib `await ainfo` 全量（executor + handler） | 82.90 µs | worker 内完整链 |

读数要点：

1. **截断点每后移一层，关闭成本上一个数量级台阶**：早期闸门/nop ≈ 0.1–0.2 µs（异步与同步同量级）→ 链内 DropEvent ≈ 1 µs（同步）→ 渲染后 stdlib 兜底 ≈ 6 µs → 异步 executor 往返 ≈ 50 µs。
2. 这些数字只衡量“日志调用本身”；阶段 A 中 `serialize_order(req)` 之类的参数准备若存在，成本可能远大于上表所有行之和，且任何过滤器都不会跳过它——守卫是唯一手段。
3. 异步路径下，“配了级别过滤”不等于“关闭时零开销”：stock `adebug` 的过滤发生在线程池 worker 里。高频接口应把闸门放在 `await` 之前（调用点守卫或方案 B 子类）。
4. 并发场景下还需单独压测默认 executor 队列深度与 P99（本表是顺序形状）；被过滤的异步事件同样占用 worker 这一点在高 QPS 下会被放大。

---

## 8. 落地检查清单

- [ ] **统一级别源**：明确运行时提级修改的是哪个共享对象（具名 stdlib logger / root logger / 配置中心 provider），并确认所有业务组件持有的入口都通向它；不存在“一部分 logger 是静态 native 类、一部分是 stdlib 动态栈”的混用。
- [ ] **昂贵 debug 参数守卫**：序列化、大对象 `repr`、`f-string` 拼接、查询结果等放在 `if log.isEnabledFor(logging.DEBUG):` 内，或改为惰性值；特别检查 `await log.adebug(...)` 的参数表达式。
- [ ] **异步关闭路径不过 executor**：要么调用点守卫包住 `await ...adebug`，要么使用 6.2 的早期闸门 wrapper；压测验证关闭态无线程池提交。
- [ ] **处理器链顺序**：`filter_by_level` 尽量在第一位；其后的时间戳/callsite/栈/渲染处理器只对放行事件执行（DropEvent 立即终止链）。
- [ ] **运维 runbook 完整**：提级同时覆盖 logger 与 handler/Formatter 级别及第三方库 logger；提级窗口设 TTL/自动复位；配套 DEBUG 采样、限流、日志量与磁盘/聚合端容量告警。
- [ ] **入口持有方式**：组件在初始化期保存 `.bind()` 返回的真实 BoundLogger，避免热路径经 lazy proxy 重复装配；评估 `cache_logger_on_first_use=True` 的收益与“configure 不再影响缓存实例”的取舍。
- [ ] **回归测试热切换语义**：测试中持有同一 logger 引用（含缓存的绑定方法），断言 `setLevel(DEBUG)` 后该入口的同步/异步 debug 有输出、回滚后无输出；可用 `structlog.testing` 或自定义收集 handler（本文探针即此模式）。
- [ ] **压测对比**：关闭态下对比“静态 native / stdlib 链过滤 / 早期闸门”的 QPS、P99、CPU 与默认 executor 队列；以实测数据决定是否需要方案 B。

---

## 9. 关键源码索引（当前检出）

| 位置 | 内容 |
|---|---|
| `src/structlog/_native.py:86-135` | `make_filtering_bound_logger`；`:102-109` 明确“静态类、配置后不可改级别，动态需求用 stdlib” |
| `src/structlog/_native.py:39-44` | `_nop` / `_anop`：关闭态的全部实现 |
| `src/structlog/_native.py:158-271` | 过滤类生成器：低级别方法替换（`:169-170`）、同步方法（`:174-177`）、异步 executor 卸载（`:179-202`）、固化的 `is_enabled_for`（`:264`） |
| `src/structlog/_native.py:275-289` | 六个预建过滤类与 `min_level → class` 映射 |
| `src/structlog/_base.py:123-191` | `_process_event`：`context.copy()`（`:168`）、`update(event_kw)`（`:169`）、处理器循环（`:173-174`）、末处理器返回值归一化 |
| `src/structlog/_base.py:193-226` | `_proxy_to_logger`：DropEvent 捕获返回 None（`:222-226`）、调用接收端（`:224`） |
| `src/structlog/_base.py:74-82` | `bind()` 返回新实例但共享 `_logger`/`_processors`、复制 context |
| `src/structlog/stdlib.py:816-845` | `filter_by_level`：`disabled` + `getEffectiveLevel()` 实时裁决，不使用 `isEnabledFor` 的原因注释 |
| `src/structlog/stdlib.py:215-289` | stdlib `BoundLogger.debug` 与 `_proxy_to_logger` 的 `positional_args` 处理 |
| `src/structlog/stdlib.py:412-441` | `isEnabledFor` / `is_enabled_for` / `get_effective_level` 对 stdlib logger 的透传 |
| `src/structlog/stdlib.py:449-545` | stdlib 异步 `adebug` 等与 `_dispatch_to_sync`：无条件 contextvars 拷贝 + `run_in_executor` |
| `src/structlog/stdlib.py:564-719` | 已弃用的 `AsyncBoundLogger`（相同 executor 模式） |
| `src/structlog/stdlib.py:722-767` | `LoggerFactory`：按名返回 `logging.getLogger(name)` 单例 |
| `src/structlog/_config.py:40-63` | 默认处理器链、默认 wrapper `make_filtering_bound_logger(0)`、默认 `PrintLoggerFactory` |
| `src/structlog/_config.py:306-443` | `BoundLoggerLazyProxy` 的装配时机与 `cache_logger_on_first_use` 行为 |
| `src/structlog/_output.py:39-119` | `PrintLogger`：文件锁内 `print(..., flush=True)`；各级别方法别名 |
| `src/structlog/exceptions.py:13-18` | `DropEvent(BaseException)` |
| `docs/performance.md:5-6, 37-49, 56-86` | 官方性能建议：原生过滤最快、避开 stdlib 瓶颈、谨慎使用 asyncio、生产配置示例 |
| `docs/standard-library.md:49-61, 90-94` | `a*` 的线程池卸载语义与成本提示；`filter_by_level` 应置于链首 |
| `benchmarks/test_benchmarks.py:25-46, 117-124` | 仓库自带基准的 KWARGS 与“filtered_out”场景（`log.debug` 被静态过滤） |
