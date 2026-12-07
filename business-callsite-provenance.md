# 业务调用位置溯源约定（Business Callsite Provenance）

> 适用范围：服务端把日志调用收敛进公共日志模块后，审计字段（`pathname` /
> `func_name` / `lineno` / `thread_name` 等）仍需指向**发起业务操作的代码**。
> 系统同时存在三类事件来源：直接的 structlog 事件、标准库 `logging` 事件、
> 以及异步（`asyncio` 执行器 / 工作线程）写入。
>
> 本文结论基于当前分支源码（`src/structlog/`）与可复现的实证实验，所有行号
> 均指向本仓库代码。

---

## 1. 结论速览（TL;DR）

**一套 `additional_ignores` 配置无法让三类来源统一归到业务调用位置。** 原因是
structlog 内部存在两条互斥的取值路径，忽略规则只对其中一条生效：

1. **实时栈回溯路径**——由 `structlog._frames._find_first_app_frame_and_name()`
   逐帧向上查找，`additional_ignores` 在这里生效。直接 structlog 事件（含
   `a*` 异步方法）以及"由 structlog 自己产生的 `LogRecord`"走这条路径。
2. **记录对象路径**——事件字典里带有非 structlog 来源的 `logging.LogRecord`
   时，`CallsiteParameterAdder` 直接拷贝 `LogRecord` 上已经定型的属性，
   **完全不遍历栈、不读任何 ignore 配置**。纯标准库日志走这条路径。

因此：

- 对**直接 structlog 事件**，把公共日志模块加入 `additional_ignores` 可以让
  审计位置跳过包装层、指向业务帧；同步与 `a*` 异步均成立。
- 对**纯 stdlib 外域事件**，位置在 `LogRecord` 创建那一刻（业务代码调用
  `logging.getLogger().info(...)` 时）已由标准库自己的 `findCaller` 定死，
  structlog 的忽略规则对它无效；要跳过包装层只能在包装模块内使用标准库的
  `stacklevel` 参数，或把包装层改成 structlog 调用。
- 对**普通工作线程**（非 structlog `a*` 方法），请求发起帧根本不在该线程的
  调用栈上，任何 ignore 都无法"还原"请求位置；审计必须结合 `thread_name`
  判读，不能把线程执行位置误认为请求发起位置。

---

## 2. 机制基础

### 2.1 帧查找：`_find_first_app_frame_and_name()`

核心实现见 `src/structlog/_frames.py:39-80`：

```python
ignores = ("structlog", *tuple(additional_ignores or ()))
f = _ASYNC_CALLING_STACK.get(_getframe())          # 异步桥接的起点
name = f.f_globals.get("__name__") or "?"
while name.startswith(ignores):                    # 前缀匹配，不是相等匹配
    if f.f_back is None:
        name = "?"
        break
    f = f.f_back
    name = f.f_globals.get("__name__") or "?"
```

四条必须记住的语义：

| 语义 | 含义与风险 |
| --- | --- |
| **前缀匹配** | `name.startswith(ignore)`：忽略 `acme.common_log` 会同时屏蔽 `acme.common_log_backup`、`acme.common_logging.v2` 等所有同前缀模块。 |
| **只跳过连续帧** | 从起点开始逐帧上溯，遇到第一个不匹配的帧立即停止，其后的帧不再过滤。包装帧与业务帧之间若夹了未忽略的中间帧，包装层会重新露出。 |
| **structlog 恒忽略** | `"structlog"` 是硬编码前缀，无法通过配置取消；`CallsiteParameterAdder` 还会自动追加 `"logging"`（`processors.py:921`）。 |
| **兜底不报错** | 整条栈都被忽略时返回最内层帧、名称记为 `"?"`（`test_frames.py:113-121`）。不会抛异常，但该位置已无审计意义。 |

`CallsiteParameterAdder` 不暴露 `stacklevel`（见 `processors.py:956-958`，
内部调用未传该参数），因此对它而言**跳过包装层的唯一手段就是
`additional_ignores`**。`_find_first_app_frame_and_name` 本身支持
`stacklevel`，但目前只有 `_FixedFindCallerLogger.findCaller`
（`stdlib.py:132-153`）使用。

### 2.2 两条取值路径的分叉点

`CallsiteParameterAdder.__call__`（`src/structlog/processors.py:940-962`）：

```python
record = event_dict.get("_record")
from_structlog = event_dict.get("_from_structlog", False)

if record is not None and not from_structlog:
    # 路径 B：直接拷贝 LogRecord 的现成属性，不碰栈、不看 ignores
    for mapping in self._record_mappings:
        event_dict[mapping.event_dict_key] = record.__dict__[mapping.record_attribute]
    return event_dict

# 路径 A：实时栈回溯，additional_ignores 在此生效
frame, module = _find_first_app_frame_and_name(
    additional_ignores=self._additional_ignores
)
```

`_record` 与 `_from_structlog` 两个标记由
`ProcessorFormatter.format` 写入（`src/structlog/stdlib.py:1163-1186`）：
带 `_logger`/`_name` extra 的是 structlog 事件（`_from_structlog=True`），
其余进入 handler 的都是外域 stdlib 事件（`_from_structlog=False`）。

映射表 `_record_attribute_map`（`processors.py:891-901`）只覆盖 9 个字段：
`pathname / filename / module / funcName / lineno / thread / threadName /
process / processName`。这意味着：

- 外域事件的这 9 个字段**全部由 `LogRecord` 决定**，其中线程/进程信息是
  `LogRecord` 创建时所在线程的信息。
- `QUAL_NAME`、`QUAL_MODULE` 不在映射表中，外域事件不会获得这两个键
  （测试见 `tests/processors/test_processors.py:357-382`）；它们只能由
  栈回溯路径产出。

### 2.3 异步桥接：两个 ContextVar

`src/structlog/contextvars.py:37-45` 定义：

- `_ASYNC_CALLING_STACK`：保存发起异步日志调用时的帧对象；
- `_ASYNC_CALLING_THREAD`：保存发起时刻的 `(线程 id, 线程名)`。

`a*` 方法在**事件循环线程内、把任务交给执行器之前**写入这两个变量，并通过
`contextvars.copy_context()` 把上下文带进执行器线程：

- native logger：`src/structlog/_native.py:68-81, 187-202, 231-246`，
  捕获 `sys._getframe().f_back`（即业务协程帧）；
- stdlib `BoundLogger`：`src/structlog/stdlib.py:460-474` 与已弃用的
  `AsyncBoundLogger`（`stdlib.py:668-682`），捕获 `f_back.f_back`。

执行器线程内运行处理器时，`_find_first_app_frame_and_name` 从 ContextVar
取出的**发起帧**而非工作线程当前帧开始查找；`_get_callsite_thread*`
（`processors.py:811-824`）同样优先读 ContextVar。这套机制只在 structlog
自己的 `a*` 方法里 set/reset，业务自行向线程池提交任务时不存在。

---

## 3. 三类来源的归属判定矩阵

| # | 事件来源 | 位置由什么决定 | `additional_ignores` 是否生效 | 线程字段来源 |
| --- | --- | --- | --- | --- |
| 1 | 直接 structlog 事件，同步（native 或 stdlib `BoundLogger`） | 实际调用链栈回溯（路径 A） | **生效** | 当前线程 |
| 2 | structlog 事件经 `ProcessorFormatter`（`_from_structlog=True`） | 仍是栈回溯（路径 A，record 被显式跳过） | **生效** | 同步：当前线程；`a*`：ContextVar |
| 3 | 纯 stdlib 外域事件（`_from_structlog=False`） | `LogRecord` 创建时定型（路径 B） | **不生效** | `LogRecord` 创建所在线程 |
| 4 | structlog `a*` 异步方法（执行器写入） | ContextVar 保存的发起协程帧 + 栈回溯 | **生效** | 发起线程（ContextVar），不是执行器线程 |
| 5 | 普通工作线程 / 自建线程池内调用 structlog | 工作线程栈上的实际调用帧 | 生效，但栈上没有请求帧，无法还原 | 工作线程本身 |
| 6 | `StackInfoRenderer` 产出的 `stack` | 同一套帧查找（`processors.py:727-735`） | **生效**（注意它不自动追加 `"logging"`） | — |

补充：使用 `structlog.stdlib.LoggerFactory()` 会调用
`logging.setLoggerClass(_FixedFindCallerLogger)`（`stdlib.py:744`），此后新建
logger 的 `findCaller` 改用 structlog 的帧查找并硬编码忽略 `["logging"]`
（`stdlib.py:147-150`）。它**不读取** `CallsiteParameterAdder` 的
`additional_ignores`；工厂构造参数 `ignore_frame_names` 仅用于推断 logger
名称（`stdlib.py:763-767`），两套忽略名单互不相通，配置时不要混为一谈。

---

## 4. 哪些位置来自实际调用链，哪些已由记录对象决定

### 4.1 来自实际调用链（可被 ignore 规则影响）

- 所有直接 structlog 事件的 `pathname / filename / module / qual_module /
  func_name / qual_name / lineno`；
- `a*` 异步事件——但链的起点是 ContextVar 冻结的发起帧，不是执行器线程的
  实时栈；
- structlog 源 `LogRecord`（`_from_structlog=True`）的同类字段；
- `StackInfoRenderer` 渲染的整段 `stack` 文本。

这些字段的可信度取决于帧查找何时停止：包装模块必须在**连续的**可忽略前缀
区段内，业务帧必须是该区段之后的第一个帧。

### 4.2 已由记录对象决定（ignore 规则不可触及）

- 外域 stdlib 事件的 9 个映射字段。`LogRecord` 在业务（或包装）代码调用
  `logging` 的瞬间构造，`findCaller` 只跳过标准库 `logging` 自身的帧；
  公共包装模块若直接调 stdlib，记录下来的就是包装模块内的位置。
- 外域事件的 `thread / threadName`：记录的是 `LogRecord` 创建线程。若日志
  是在工作线程里通过 stdlib 发出的，这里天然是工作线程。
- 外域事件拿不到 `qual_name / qual_module`（无映射、不补算）。

**实践含义**：要求"所有来源统一指向业务帧"时，纯 stdlib 路径必须单独治理
（包装函数内 `logger.info(msg, stacklevel=2)`，或收口为 structlog 调用），
不能指望在 `CallsiteParameterAdder` 上做文章。

---

## 5. 调整忽略规则会不会误伤业务调用

会，而且有三种明确的误伤/失效模式。以下均经实证验证（复现方式见第 8 节）。

### 5.1 前缀碰撞：同前缀的业务模块被一起跳过

`startswith` 是前缀匹配。配置 `additional_ignores=["acme.common_logging"]`
后，名为 `acme.common_logging_backup` 的真实业务模块同样被跳过，callsite
继续上溯到它的调用者——审计位置指向了错误的一行。

实证（模块 `sample_pkg.common_logging_backup` 是业务代码，仅因前缀相同被
跳过）：

```text
business module sharing prefix -> module='probe_callsite' func_name='<module>'
```

**约定**：

1. 公共日志模块使用**独立、收敛、不会被业务模块复用的命名空间**，例如
   `acme.platformlog`（包装层专用），业务模块禁止以该字符串为前缀命名。
2. ignore 条目写到**完整包路径 + 模块名**粒度，禁止使用 `"acme"`、
   `"common"` 这类短前缀。
3. 新增 ignore 条目时必须附带回归测试：枚举业务包内全部模块，断言没有任何
   业务模块名 `startswith` 该条目（参考 `tests/additional_frame.py` 与
   `tests/processors/test_processors.py:463-480` 的测试模式）。

### 5.2 连续性断裂：包装层露出

帧查找命中第一个不可忽略帧即停止。若业务帧与包装帧之间存在未列入 ignore
的中间层（装饰器、动态代理、第三方 AOP），包装帧不会被跳过。包装层数变化
时，基于名称的 ignore 比固定深度的 `stacklevel` 更耐重构，但前提是所有
中间层模块都在名单内；评审 ignore 名单时必须按"包装调用链上的全部模块"
核对，而不是只列最内层那一个。

### 5.3 名单是处理器级全局配置，无法按来源区分

一个 `CallsiteParameterAdder` 实例服务所有经过该处理器链的事件，无法对
"经过包装层的事件"和"业务代码直采的事件"使用不同名单。缓解方式：

- 包装层全部集中在第 5.1 节约定的专用命名空间，让"被忽略"与"是包装层"
  两个集合天然等价；
- 需要差异化处理时，拆成两条处理器链（structlog 链与
  `foreign_pre_chain` 可分别配置，见 `processors.py:862-870` 的官方说明），
  而不是扩大同一名单。

### 5.4 全栈被忽略的兜底

若名单写错把业务包也覆盖了，不会有异常，只会得到 `name="?"` 的帧
（`_frames.py:67-69`）。监控/审计侧应对 `module == "?"` 或空 callsite
建立告警，它几乎总是 ignore 配置失误的信号。

---

## 6. 线程执行位置 vs 请求发起位置

这是审计场景最容易误判的地方，两类异步必须分开看。

### 6.1 structlog `a*` 方法：位置是请求协程，线程字段也是发起线程

`ainfo()` 等在事件循环线程里先冻结 `_ASYNC_CALLING_STACK` 与
`_ASYNC_CALLING_THREAD`，再 `run_in_executor` 执行同步写入。实证：

```text
ainfo captured from event loop -> module='probe_callsite'
                                  func_name='coro_business' lineno=119
                                  thread_name='MainThread'
```

实际写日志的执行器线程被完全隐藏，callsite 与 `thread_name` 都指向发起方。
这正是审计想要的语义，但要意识到 **`thread_name` 在这里表示"谁发起的"，
不表示"谁执行的"**——排查 I/O 或队列问题时不能用该字段定位执行器线程。

### 6.2 普通工作线程：位置只能是线程内帧，ignore 无法跨越线程

业务自行 `Thread(target=...).start()` 或向自建线程池提交任务，任务函数内部
调用 structlog 时：

- ContextVar 没有被 structlog 写入，帧查找从工作线程的当前帧开始；
- 实证：即使加上 `["concurrent", "threading"]`，结果仍是
  `func_name='worker2' thread_name='bg-worker-2'`，而不是请求入口。

原因是调用栈本身是线程私有的：请求发起帧从来不在工作线程的栈上，忽略规则
只能"删掉栈里有的帧"，变不出栈里没有的帧。

**约定**：

1. 审计判读时 `thread_name` 为必采字段（`CallsiteParameter.THREAD_NAME`）。
   凡 `thread_name` 不属于请求处理线程池的事件，其 callsite 一律按
   "线程内执行位置"理解，禁止等同于请求入口。
2. 需要把工作线程日志关联回请求时，在**提交任务之前**显式传播：
   - 用 `contextvars.copy_context()` 包裹任务（structlog `a*` 方法即此
     模式），或
   - 在事件字典里绑定请求标识（`bind_contextvars(request_id=...)`）与显式
     的发起位置字段，由业务自己负责填充。
3. 公共日志模块封装异步写入时，优先直接暴露/转发 structlog 的 `a*` 方法，
   不要另起线程池同步调用，以免丢失第 6.1 节的桥接语义。

---

## 7. 推荐配置约定

```python
import structlog
from structlog.processors import CallsiteParameter, CallsiteParameterAdder

# 约定 1：完整模块路径、专用命名空间；业务模块不得此前缀命名。
WRAPPER_IGNORES = ["acme.platformlog"]

callsite_adder = CallsiteParameterAdder(
    parameters=[
        CallsiteParameter.PATHNAME,
        CallsiteParameter.FUNC_NAME,
        CallsiteParameter.LINENO,
        CallsiteParameter.MODULE,
        CallsiteParameter.QUAL_MODULE,
        CallsiteParameter.THREAD_NAME,   # 约定 2：线程名必采，用于第 6 节判读
    ],
    additional_ignores=WRAPPER_IGNORES,
)

structlog.configure(
    processors=[
        # ... 其他处理器
        callsite_adder,
        structlog.processors.JSONRenderer(),
    ],
    # 约定 3：异步一律走 a* 方法，保留 ContextVar 桥接。
)
```

配合 `ProcessorFormatter` 时遵守处理器放置约定（类 docstring，
`processors.py:862-870`），二选一：

- 同一 adder 实例同时用于 `structlog.configure(processors=...)` 与
  `ProcessorFormatter(foreign_pre_chain=...)`；或
- 只放在 `ProcessorFormatter(processors=...)`，structlog 侧与
  `foreign_pre_chain` 都不放。

外域 stdlib 事件的包装层单独治理：

```python
# acme/platformlog.py —— 公共模块内部，位置让给业务调用者
def stdlib_info(logger, msg):
    logger.info(msg, stacklevel=2)   # stdlib findCaller 支持
```

上线前检查清单：

- [ ] 每个 ignore 条目都是完整模块路径，且无业务模块共享该前缀（自动化测试
      断言）。
- [ ] 包装调用链上的全部模块（含装饰器/代理）都在名单内。
- [ ] 纯 stdlib 包装函数使用 `stacklevel`，或已收口为 structlog 调用。
- [ ] 审计看板包含 `thread_name` 与 `module == "?"` 的异常告警。
- [ ] 工作线程日志通过 `copy_context()` 或显式请求字段关联，不依赖
      callsite 反推请求入口。
- [ ] 异步写入统一使用 `a*` 方法；代码评审禁止在公共模块内自建线程池做
      同步日志写入。

---

## 8. 实证记录与复现

以下结果在 Python 3.15 / 当前分支源码上实测得到，覆盖本文全部关键论断：

```text
=== 1. 直接 structlog 事件（同步）===
no ignore, direct call              -> func='business_direct'            （业务帧）
no ignore, via wrapper              -> func='log_info'（包装帧露出）
ignore wrapper prefix, via wrapper  -> func='business_via_wrapper'       （ignore 生效）
business module sharing prefix      -> func='<module>'（前缀碰撞，业务帧被误跳）

=== 3a. a* 异步方法（执行器写入）===
ainfo captured from event loop      -> func='coro_business' thread='MainThread'
no ignore, async via wrapper        -> func='ainfo'（common_logging 包装帧）
ignore wrapper prefix, async        -> func='coro_through_wrapper'       （桥接+ignore 同时生效）

=== 3b. 普通工作线程 ===
worker site (ignores=concurrent,threading)
                                    -> func='worker2' thread='bg-worker-2'
                                       （请求帧不在栈上，ignore 无法还原）

=== 2. 外域 stdlib（ProcessorFormatter）===
foreign stdlib record               -> func='foreign_business'（LogRecord 定型）
foreign stdlib via wrapper module   -> func='stdlib_log'（包装帧；adder 的 ignore 无效）
structlog-origin record + ignore    -> func='structlog_business'（栈回溯路径生效）
```

复现要点（脚本与样例包放在仓库外的隔离目录，以 `-I` 运行，structlog 源码
路径显式注入 `sys.path`，不依赖 CWD 或环境变量）：

1. 构造一个公共包装模块 `pkg/common_logging.py`（内含同步、`a*`、stdlib
   三种包装函数）和一个同前缀的业务模块 `pkg/common_logging_backup.py`。
2. 分别在"无 ignore / 忽略包装前缀"两种配置下发出同步 structlog 事件、
   `await logger.ainfo(...)` 事件、工作线程事件。
3. 配置 `ProcessorFormatter` + `foreign_pre_chain=[CallsiteParameterAdder(
   additional_ignores=[...])]`，从纯 stdlib logger 发事件，确认外域
   `LogRecord` 的字段不随 ignore 变化。
4. 断言点与 `tests/processors/test_processors.py` 中
   `TestCallsiteParameterAdder`、`tests/test_frames.py` 的既有测试一致；
   修改 ignore 名单后应回归这两个测试文件。

---

## 9. 关键源码索引

| 主题 | 位置 |
| --- | --- |
| 帧查找、前缀匹配、`stacklevel` 兜底 | `src/structlog/_frames.py:39-80` |
| 两条取值路径分叉、record 映射表 | `src/structlog/processors.py:835-962` |
| `StackInfoRenderer` 的 ignore 语义 | `src/structlog/processors.py:699-735` |
| 异步 ContextVar 定义 | `src/structlog/contextvars.py:37-45` |
| native `a*` 方法的帧/线程捕获 | `src/structlog/_native.py:55-83, 179-248` |
| stdlib `a*` 与 `AsyncBoundLogger` 捕获 | `src/structlog/stdlib.py:449-474, 658-682` |
| `_FixedFindCallerLogger.findCaller` | `src/structlog/stdlib.py:126-153` |
| `ProcessorFormatter` 来源标记 | `src/structlog/stdlib.py:1148-1228` |
| `LoggerFactory` 与 logger 类替换 | `src/structlog/stdlib.py:722-767` |
| 线程字段的 ContextVar 优先逻辑 | `src/structlog/processors.py:811-824` |
