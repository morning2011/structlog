# structlog 审计事件丢弃语义分析

## 结论摘要

**现有 structlog 实现不能让调用方仅凭日志调用的返回值判断审计是否成功。** 原因有两层：

1. 日志方法在正常路径（含事件被业务处理器主动舍弃）下普遍返回 `None`，`None` 不携带"已持久化 / 已丢弃 / 投递失败"任何一种状态；
2. structlog 把"丢弃"定义为一种**正常控制流**（`DropEvent` 继承自 `BaseException`，被框架内部吞掉），而真正的接收端失败在标准库 `logging` 集成下又会被 `logging.Handler.handleError` 吞掉——两种"没有落地"在调用方看来都与一次成功的日志调用毫无区别。

因此，支付接口必须把**支付业务结果**与**审计落库结果**视为两条独立的确认通道，不能用日志调用的成败（或返回值）推断其中任何一者。下文逐项给出代码级依据。

---

## 1. 事件被舍弃后，已发生的审计动作不会撤销

### 1.1 丢弃机制：抛异常即中断，但只中断后续处理器

处理器链在 `BoundLoggerBase._process_event` 中按顺序逐个执行，每个处理器拿到的是上一个处理器返回的 `event_dict`：

```python
# src/structlog/_base.py:168-174
event_dict: Any = self._context.copy()
event_dict.update(event_kw)
if event is not None:
    event_dict["event"] = event
for proc in self._processors:
    event_dict = proc(self._logger, method_name, event_dict)
```

某个处理器抛出 `structlog.DropEvent` 时，异常沿处理器栈向上展开，**排在它后面的处理器不再执行**，但排在它前面、已经执行完的处理器所做的一切都已成为既成事实。

### 1.2 框架只捕获 DropEvent，且捕获后直接返回 None

```python
# src/structlog/_base.py:222-226
try:
    args, kw = self._process_event(method_name, event, event_kw)
    return getattr(self._logger, method_name)(*args, **kw)
except DropEvent:
    return None
```

注意三点：

- **没有任何补偿/回滚逻辑。** structlog 不记录"哪些处理器执行过"，也没有事务或撤销接口。`DropEvent` 只是一个跳转信号，不是回滚指令。
- 被捕获后日志方法返回 `None`，调用方拿不到"事件被丢弃"这一信息（见第 4 节）。
- `DropEvent` 继承自 `BaseException` 而非 `Exception`（`src/structlog/exceptions.py:13`），文档原话是"it's technically not an error"。这意味着业务代码里常见的 `except Exception:` **拦不住它**；想在调用方感知丢弃，只能显式 `except DropEvent`，但框架在更内层已经把它吃掉了，外层根本看不到。

### 1.3 对审计场景的具体含义

如果审计处理器链形如 `[鉴权/脱敏处理器, 审计落库处理器, 业务过滤处理器, 渲染器]`，而业务过滤处理器在落库处理器之后抛出 `DropEvent`：

- 审计落库处理器对外部系统（审计库、消息队列、远程审计服务）发起的**写入已经发出且无法撤回**；
- 事件不会再到达最终渲染器/包装 logger，本地日志里看不到这条记录；
- 日志调用正常返回 `None`，不报错。

反过来，若丢弃发生在落库处理器**之前**（例如 `structlog.stdlib.filter_by_level`，`src/structlog/stdlib.py:837-845`），则落库动作根本不会发生。**"丢弃点之前的动作保留、之后的动作跳过"是唯一的保证，是否产生外部副作用完全取决于处理器的排列顺序和各处理器自身的实现，structlog 不提供原子性。**

---

## 2. 接收端失败如何传回请求

需要区分失败发生在哪一层，两层的传播行为截然不同。

### 2.1 处理器链内失败（非 DropEvent 异常）：会抛给调用方

`_proxy_to_logger` 只捕获 `DropEvent`，其他异常原样穿透。测试 `tests/test_base.py:162-170`（`test_chain_does_not_swallow_all_exceptions`）明确锁定了这一行为：

> If the chain raises anything else than DropEvent, the error is not swallowed.

因此，若审计处理器在调用接收端时收到连接错误、写入被拒、序列化失败等并以普通异常（`ValueError`、`ConnectionError` 等）抛出，**该异常会传播到支付接口的日志调用处**，调用方可以用 `try/except` 捕获。这是整条链路中唯一能把"审计没成功"以异常形式传回请求的位置——前提是审计接收端的调用被实现在一个 structlog 处理器内部，且该处理器不自行吞异常。

异步方法（`ainfo` 等，`src/structlog/stdlib.py:476-545` 与 `src/structlog/_native.py:179-202`）通过 `loop.run_in_executor` 在线程池中执行同步日志逻辑，线程内未捕获的普通异常会在 `await` 处重新抛给调用协程；而线程内的 `DropEvent` 仍由 `_proxy_to_logger` 就地吞掉，`await` 得到 `None`。

### 2.2 包装 logger / handler 层失败（标准库 logging 集成）：默认传不回来

走 `structlog.stdlib` 集成时，处理器链的终点是把事件交给标准库 `logging.Logger`。标准库 handler 的约定是：`emit()` 内部自行捕获异常并调用 `Handler.handleError`，而 `handleError` 的默认实现**不重新抛出**，仅在 `logging.raiseExceptions` 为真（默认值）时把堆栈打印到 `sys.stderr`：

```python
# 标准库 logging/Handler.handleError（CPython 3.12，行为长期稳定）
if raiseExceptions and sys.stderr:
    ...
    sys.stderr.write('--- Logging error ---\n')
    traceback.print_exception(t, v, tb, None, sys.stderr)
```

实测验证（一个模拟审计接收端不可用的 handler）：

- `raiseExceptions=True`（默认）：日志调用返回 `None`，异常只出现在 stderr 的 `--- Logging error ---` 段落里；
- `raiseExceptions=False`（生产环境常见配置）：**完全静默**，无异常、无 stderr、返回 `None`。

即：通过标准库 handler（`SocketHandler`、`HTTPHandler`、文件 handler 等）投递审计事件时，接收端失败在默认配置下**不会传回请求**，只可能留下一条 stderr 诊断记录。只有两种例外能让失败上抛：

1. 自定义 handler 违反标准库约定，在 `emit()` 中不捕获异常（此时异常会穿透 `callHandlers` 直达调用方，但同时也会击穿整个日志调用，属于非标准用法）；
2. 不经过标准库 handler，而是把接收端调用写在 structlog 处理器里并让异常自然传播（即 2.1 的方式）。

### 2.3 内置 PrintLogger / WriteLogger 的情况

默认 logger 工厂产出的 `PrintLogger`/`WriteLogger`（`src/structlog/_output.py`）直接向流写入，不捕获异常。若流写入失败（如管道断裂），异常会直接抛给调用方——但这类 logger 不具备远程接收端语义，不适合作审计投递通道。

---

## 3. 事件没有落地却不向调用方报错的全部情形

下表列出"事件未到达预期审计接收端，但日志调用不抛异常"的情形，均经源码核对与实测确认：

| # | 情形 | 代码位置 / 机制 | 调用方可见现象 |
|---|------|----------------|----------------|
| 1 | 业务处理器主动 `raise DropEvent` | `_base.py:225` 捕获后 `return None` | 返回 `None`，无异常 |
| 2 | 日志级别低于阈值，`filter_by_level` 抛 `DropEvent` | `stdlib.py:837-845` | 返回 `None`，无异常 |
| 3 | 原生过滤 logger 在进入处理器链**之前**按级别短路 | `_native.py:39-44` 的 `_nop`、`_native.py:169-170`、`210-211` | 返回 `None`，处理器链完全不执行 |
| 4 | 标准库 logger/handler 上的 `logging.Filter` 拒绝记录 | 标准库 `Handler.handle` / `Logger.callHandlers` | 返回 `None`，无异常（实测） |
| 5 | 标准库 handler `emit()` 失败，`handleError` 兜底 | 默认 `raiseExceptions=True`：仅打印 stderr；`False`：全静默 | 返回 `None`，无异常 |
| 6 | `logger.disabled` 为真，或 logger 有效级别过滤 | `stdlib.py:840`、标准库 `logging` | 返回 `None`，无异常 |
| 7 | 处理器链末尾返回值无法被包装 logger 接受以外的"软丢弃"——例如测试用 `LogCapture` 捕获后抛 `DropEvent` | `testing.py:57-63` | 返回 `None`，事件只进捕获列表 |
| 8 | 异步方法在线程池中遭遇上述任一丢弃 | `run_in_executor` 内 `_proxy_to_logger` 吞掉 `DropEvent` | `await` 得到 `None`，无异常 |

此外还有一个容易误判的**返回值陷阱**：

- 真实 logger（标准库 `logging.Logger`、`PrintLogger`、原生过滤 logger）的日志方法**正常路径也返回 `None`**。
- 只有测试用的 `ReturnLogger`（`testing.py:103-128`）会把参数/渲染结果返回给调用方；它是测试夹具，不是生产投递通道。

所以"`log.info(...)` 返回了 `None`"这句话同时覆盖了"正常投递""被丢弃""handler 静默失败"三种状态，**返回值不具备判别力**。即便自定义包装 logger 返回非 `None`，该值也只代表"包装 logger 的方法被调用过"，不代表接收端确认持久化。

---

## 4. 两个完成点各自能承诺什么

### 4.1 请求完成（支付接口返回响应）能承诺的范围

支付接口能承诺的**只有支付业务本身**的处理结果：

- 业务事务（扣款、入账、订单状态）按其自身的数据库/下游事务语义成功或失败；
- 接口返回成功仅表示业务处理完成，**不包含任何审计持久化承诺**。审计调用在时间上与业务同处一个请求，但其失败可能被日志框架吞掉（第 2.2、3 节），其丢弃是静默的（第 1.2 节）。

因此对接入方的约束应写明：

> **日志缺失不等于支付失败。** 不得以"没查到审计日志/日志接口没报错信息"为由判定支付未完成或发起重复扣款；支付状态只能以支付接口的业务响应（及对账系统）为准。

### 4.2 审计完成（日志调用返回）能承诺的范围

在当前实现下，一次无异常返回的日志调用**最多**承诺：

1. 处理器链执行到了终点（或在某个处理器处被 `DropEvent` 正常终止——两者不可区分）；
2. 对于标准库集成，事件已被移交给 `logging` 子系统；对于自定义处理器，链上处理器均已正常返回；
3. 处理器链内没有抛出 `DropEvent` 以外的未捕获异常。

它**不能**承诺：

- 事件没有被业务处理器主动丢弃（情形 1、2、7）；
- 事件没有被级别/过滤器短路（情形 3、4、6）；
- 事件已被接收端**确认写入持久存储**——handler 层失败默认不可见（情形 5）；
- 丢弃前已产生的外部副作用被撤销（第 1 节，无回滚机制）。

因此对接入方的约束应写明：

> **接口正常返回不等于审计已持久化。** 审计确认必须来自独立通道（审计系统的查询/回执/对账），不能从日志调用的返回值或"没抛异常"推断。

### 4.3 若业务确实需要"审计成功"可判定，需要的改造方向

structlog 原生语义不满足该需求，需显式建设，可选方案：

1. **专用审计处理器 + 异常透传**：把接收端调用实现在处理器中，失败抛普通异常（不继承 `DropEvent`、不自行吞掉），由支付接口在 `try/except` 中捕获并决定降级策略（失败重试、阻断、入补偿队列）。这是唯一能复用 structlog 调用点的可判定方案。
2. **独立审计网关与回执**：审计写入走独立客户端调用，返回显式 ack/nack，与日志路径彻底分开；structlog 仅承担本地可观测性日志。
3. **带外对账兜底**：接受日志路径的 best-effort 语义，用异步对账周期性比对支付流水与审计落库，对差异补发。此方案下接口层不做审计成功判定。
4. 若需要感知"被丢弃"本身，只能在丢弃处理器处改为显式记录指标/回调，无法通过日志方法返回值获得该信息；同时注意 `DropEvent` 是 `BaseException` 子类，捕获时不要写成 `except Exception`。

无论采用哪种方案，都应在接口契约中固定两条原则：**支付判定与审计判定分离；审计持久化以接收端确认为准，不以日志调用返回为准。**

---

## 附：关键代码索引

| 事实 | 位置 |
|------|------|
| `DropEvent` 继承 `BaseException`，语义为"非错误的静默丢弃" | `src/structlog/exceptions.py:13-17` |
| 处理器链顺序执行、逐处理器传递 `event_dict` | `src/structlog/_base.py:168-174` |
| 仅捕获 `DropEvent` 并返回 `None`，无补偿逻辑 | `src/structlog/_base.py:222-226` |
| 非 `DropEvent` 异常不被吞（有测试锁定） | `tests/test_base.py:162-170` |
| 级别过滤以 `DropEvent` 实现 | `src/structlog/stdlib.py:837-845` |
| 原生过滤 logger 低于阈值直接 `_nop` 返回 `None`，不进处理器链 | `src/structlog/_native.py:39-44, 169-170` |
| `ProcessorFormatter` 中 `DropEvent` 不会被捕获、会击穿应用（文档明示） | `src/structlog/stdlib.py:1055-1057` |
| 测试夹具 `LogCapture` 靠 `DropEvent` 终止链 | `src/structlog/testing.py:57-63` |
| 异步方法经 `run_in_executor` 分发，丢弃在工作线程内被吞 | `src/structlog/stdlib.py:450-474`、`src/structlog/_native.py:179-202` |
| 标准库 handler 失败经 `handleError` 默认只写 stderr、不上抛 | CPython `logging.Handler.handleError`（`logging.raiseExceptions` 默认 `True`） |
