# request-audit-scope.md —— structlog「临时绑定 = 完整请求上下文保存/恢复」的隔离边界诊断

- 诊断对象：多租户接口中，请求入口把租户/关联信息绑定进 structlog 日志上下文，内部业务操作再临时覆盖其中一部分；团队计划把 structlog 的临时绑定当作**完整请求上下文的保存与恢复**，并据此判定作用域退出后的审计归属。
- 诊断基线：本仓库检出 `8f13009`（26.1.0 之后的 Unreleased），Python 3.12，直接以 `src/` 下源码为准；所有关键结论均用随附实验在该检出上实跑验证（见 §7 与附录 A）。
- 阅读对象：设计请求日志/审计归属的后端与平台工程师。

---

## 0. 诊断结论（TL;DR）

**团队的前提不成立。** structlog 的「临时绑定」不是一个覆盖完整请求上下文的快照/恢复机制，它只是**两个互相独立的上下文存储层**之一（外加每次调用的关键字参数与处理器链改写）：

1. **日志器实例自己的 `_context` 字典**：`BoundLoggerBase.bind()` 是**复制出新日志器**，原日志器及其上下文从不被修改（`src/structlog/_base.py:74-82`，契约见 `docs/bound-loggers.md` 的 "Context" 一节）。这里根本没有「保存/恢复」动作——隔离边界是**你通过哪个 logger 引用打日志**。
2. **`contextvars` 上下文**：`structlog.contextvars` 为每个键维护一个独立的 `ContextVar`（`src/structlog/contextvars.py:50`），隔离边界是 `contextvars.Context`（线程 / asyncio Task 拷贝 / greenlet）。`bound_contextvars()` 的 `finally` 只恢复**本次调用显式登记的那几个键**（`src/structlog/contextvars.py:186-194`），不是完整请求上下文。

一条日志最终携带的租户归属，是在**每次 emit 时**按固定优先级把多个来源合并、再经处理器链裁决出来的，而不是由「某个临时作用域是否已退出」决定的：

```
调用关键字参数  >  该 logger 实例的 _context（入口 bind 的业务信息）
              >  contextvars 环境上下文（merge_contextvars，且用 setdefault 只补缺）
              >  处理器链的增改  >  下游 renderer / stdlib Formatter / 审计 sink
```

由此得到三个必须修正的认知：

- **「恢复了作用域」≠「审计归属正确」**。作用域恢复只能回写它登记过的 contextvars 键；它改不了入口 logger 实例 `_context` 里的同键值，也回收不了体内自行 `bind_contextvars` 新增的键、异常路径上漏复位的 token、或入口在收尾审计之前就 `clear_contextvars()` 造成的缺省。
- **同键跨层会互相遮蔽，而且方向常常与直觉相反**：内置默认处理器链的第一个就是 `merge_contextvars`（`src/structlog/_config.py:40-42`），它用的是 `event_dict.setdefault(...)`（`src/structlog/contextvars.py:98`）。也就是说，**入口若已把 `tenant_id` 绑在请求 logger 的 `_context` 上，内部用 `bound_contextvars(tenant_id=...)` 的覆盖对这个 logger 完全不生效**——内部操作的事件会被记成入口租户（该归内部租户的审计归属错了）；而对一个没有自带该键的「全新 `get_logger()`」，覆盖才生效。
- **请求入口是请求级关联数据的唯一总责清理点**。内部作用域只对「自己登记进作用域的键」负责；凡是入口绑定的请求级数据、体内裸加的键、失败路径泄漏的环境变量、线程复用残留、后台任务的上下文快照，最终都要靠入口在请求边界做幂等重置与正确的清理时序来兜底（§6）。

下文先把事件来源与合并顺序讲透（§2），再逐层划定三种「临时绑定」的隔离边界（§3），给出退出后归属的裁决模型（§4）、八类已实测的错配路径（§5）和可落地的职责划分与修复模式（§6），最后是验证记录与可复现实验（§7、附录 A）。

---

## 1. 被诊断的用法模型

把团队的典型写法还原如下（代码为模式还原，变量名对应题意）：

```python
# ---- 请求入口 / 最外层中间件 ----
request_log = structlog.get_logger().bind(
    tenant_id=request.tenant.id,        # 业务租户：绑在 logger 实例 _context
    request_id=uuid4().hex,             # 关联信息：绑在同一 logger
)
structlog.contextvars.clear_contextvars()
structlog.contextvars.bind_contextvars(
    request_id=request_id,              # 同一批关联信息又放进环境上下文
    trace_id=request.headers["x-trace-id"],
)

# ---- 内部业务操作：临时覆盖“其中一部分” ----
def internal_operation(request_log, target_tenant):
    with structlog.contextvars.bound_contextvars(
        tenant_id=target_tenant.id      # 临时覆盖租户
    ):
        request_log.info("internal.op.start", op="rekey")
        deep_service.run()              # 深处用 structlog.get_logger() 打日志
        # 操作中途可能 raise
    # <-- 团队认为：到此“完整请求上下文已保存并恢复”
    request_log.info("internal.op.done")

# ---- 退出请求前的审计归属判定 ----
request_log.info("request.audit_close")   # 团队期望：tenant_id = 入口租户 A
audit_sink.write(...)                     # 审计库按 event_dict 的 tenant_id 落库
```

团队在这个模型上隐含了三个假设，本次诊断逐一检验：

- **H1（快照假设）**：`bind` / `bound_contextvars` 是对「完整请求上下文」的保存，退出时整体回卷。
- **H2（恢复充分假设）**：作用域退出后，所有后续事件的租户归属自动回到入口值，因此可以直接用「作用域已退出」来判定退出后审计的归属。
- **H3（清理边界假设）**：临时作用域自己负责自己的数据；内部操作补的信息或中途失败不会影响请求入口的审计。

§2–§5 的源码分析与实跑实验表明：**H1 只在特定存储层、特定键集合上部分成立；H2 在至少八种现实路径下不成立；H3 把清理责任放错了位置。**

---

## 2. 最终事件由哪些来源决定：装配流水线与合并优先级

### 2.1 一条事件字典的诞生顺序

无论用哪种绑定方式，日志方法最终都走 `BoundLoggerBase._process_event()`（`src/structlog/_base.py:123-191`）：

```python
# src/structlog/_base.py:168-174
event_dict: Any = self._context.copy()   # ① 该 logger 实例自己的上下文（bind 累积）
event_dict.update(event_kw)              # ② 本次 log 调用的关键字参数（优先级更高）
if event is not None:
    event_dict["event"] = event          #    首个位置参数 → event 键
for proc in self._processors:           # ③ 处理器链依次改写（merge_contextvars 通常在最前）
    event_dict = proc(self._logger, method_name, event_dict)
```

随后 `_proxy_to_logger` 把最后一个处理器的结果交给**被包装的底层 logger**（默认 `PrintLogger`，生产常见 `structlog.stdlib.LoggerFactory()`）（`src/structlog/_base.py:222-224`）。

注意三个事实：

1. `self._context.copy()` 是**每次事件一个新字典**；`bind()` 用 `self._context.__class__(self._context, **new_values)` 构造新上下文（`src/structlog/_base.py:78-82`），默认 `dict` 下是复制语义。
2. 处理器链是**可变管道**：排在后面的处理器可以增删改任意键。内置默认链为（实测 P0）：

   ```text
   ['merge_contextvars', 'add_log_level', 'StackInfoRenderer',
    'set_exc_info', 'TimeStamper', 'ConsoleRenderer']
   ```

   即 **`merge_contextvars` 是默认第一个处理器**（`src/structlog/_config.py:40-42`）。很多项目会 `structlog.configure(processors=[...])` 自定义链；若他们把 `merge_contextvars` 拿掉或放到某个会先写入 `tenant_id` 的处理器之后，优先级还会再变。
3. 事件字典在进入底层 logger 时已经「冻结」为一份普通 dict；之后的 formatter / handler / 审计写入读到的都是这份合并结果（stdlib 路径见 §2.4）。

### 2.2 四个来源层（把「作用域管理的信息」与「logger 已绑定的业务信息」接起来）

| 层 | 存储位置 | 写入 API | 生命周期 / 隔离边界 | 在合并中的位置 |
|---|---|---|---|---|
| **L1 日志器上下文** | 每个 `BoundLogger` 实例的 `_context` dict | `logger.bind(**kw)` / `unbind` / `new`；`get_logger(**initial)` 的初值挂在代理的 `_initial_values`（`src/structlog/_config.py:322-324, 353-395`） | **logger 实例引用**；`bind` 返回新对象，旧对象不变（`src/structlog/_base.py:74-82`；`docs/bound-loggers.md` "Context"） | 最先拷贝进 event_dict；随后被 L3 调用参数覆盖 |
| **L2 环境上下文** | 进程内注册表 `_CONTEXT_VARS: dict[str, ContextVar]`，每键一个 `ContextVar`，名前缀 `structlog_`（`src/structlog/contextvars.py:34, 50, 136-141`） | `bind_contextvars` / `unbind_contextvars` / `clear_contextvars` / `bound_contextvars` | **`contextvars.Context`**：线程各有当前 Context；asyncio 每个 Task 创建时 `copy_context()`；greenlet 同理（`docs/contextvars.md:14-26`） | 由 `merge_contextvars` 合并，且用 **`setdefault`**（`src/structlog/contextvars.py:94-99`）——**只补 L1/L3 中尚不存在的键** |
| **L3 调用参数** | 单次 `log.info("evt", tenant_id=...)` 的 `event_kw` | 日志调用关键字 | 仅本次事件 | `event_dict.update(event_kw)`（`src/structlog/_base.py:169`），**高于 L1、L2** |
| **L4 处理器与下游** | 处理器链、renderer、`ProcessorFormatter`、stdlib handlers、审计 sink | 自定义 processor、`add_log_level`、`TimeStamper`、`KeyValueRenderer(key_order=...)`、审计处理器/handler | 每次 emit 同步执行；下游可能在另一线程/队列读到事件快照 | 在 L1–L3 合并之后运行，**可任意覆盖或派生**；渲染器还会把缺失的 `key_order` 键物化成 `None`（`src/structlog/processors.py:79-86, 226-232`，实测 P5） |

> 另有一条**已废弃的 L2' 线程本地层** `structlog.threadlocal`（`wrap_dict` + `merge_threadlocal` + `bind_threadlocal`）。它是「单 dict、线程共享」的可变存储，合并方向是 `context.copy(); context.update(event_dict)`，即**事件字典（L1+L3）覆盖线程本地值**（`src/structlog/threadlocal.py:278-281`）。详见 §3.3。

### 2.3 优先级裁决规则（同键冲突时谁赢）

对任意归属键 `tenant_id`，一次事件的取值按以下顺序裁决（后面的来源只在前面没有该键、或处理器主动改写时才介入）：

1. **L3 调用关键字**：`log.info(..., tenant_id="X")` 永远赢；
2. **L1 当前 logger 实例的 `_context`**：即「你手上这个 logger 是怎么来的」——入口 `request_log = get_logger().bind(tenant_id=A)` 带来的 A，或内部 `op_log = request_log.bind(tenant_id=B)` 带来的 B；
3. **L2 contextvars**：`merge_contextvars` 用 `setdefault`，所以**只有当 L1/L3 都没有这个键时**，`bind_contextvars(tenant_id=...)` 的值才会出现；
4. **L4 处理器/下游**：若链上有自定义租户处理器、审计处理器或 formatter 重新取值/默认化，以它们的输出为准。

一个容易被忽略的自省 API 是 `get_merged_contextvars(bound_logger)`（`src/structlog/contextvars.py:69-79`）：它先取 `get_contextvars()`（L2 的活值副本，过滤掉 `Ellipsis` 与非 `structlog_` 前缀），再 `ctx.update(structlog.get_context(bound_logger))`——**logger 上下文覆盖环境上下文**，与 emit 时的真实优先级一致。诊断「这条事件的租户本该是谁」时，对出问题的 logger 调一次它，比推断作用域状态可靠。

### 2.4 stdlib / 审计链路不会改变上述裁决

生产审计常走 `structlog.stdlib`：structlog 侧处理器链的最后一个通常是 `ProcessorFormatter.wrap_for_formatter`，它把**已经合并完成的整个 `event_dict`** 作为 `record.msg` 并附加 `_logger/_name`（`src/structlog/stdlib.py:1230-1244`）。`ProcessorFormatter.format()` 对 structlog 记录做 `record.msg.copy()`，加上 `_record/_from_structlog` 后再跑 **formatter 自己的处理器链**（`src/structlog/stdlib.py:1169-1214`）。

含义：

- 租户归属在 structlog 侧 emit 的瞬间已由 §2.3 裁决并冻结；审计 handler / DB sink 读到的 `record.msg`（dict）或 `record.__dict__` 里的 extra 字段就是该结果。
- 但若审计 sink 不读事件字典、而是在落库时**重新读取某个框架 ContextVar / `flask.g` / 自己的租户上下文**，那么它看到的是**落库时刻**的环境状态，作用域时序问题依然会传导过去。
- 若审计本身就是处理器链中的一个 processor（在链中段写审计行），它在该事件 emit 时同步拿到 `event_dict`；之后即使后置处理器抛错，已写的审计行归属也已确定，与作用域退出无关。

### 2.5 实测 P1：三层各出一个租户，同一次配置下直接可见

在本检出上以 `[merge_contextvars, 捕获处理器, JSONRenderer]` 配置实跑（完整探针见 §7）：

```python
clear_contextvars()
bind_contextvars(tenant_id="CV-TENANT", request_id="cv-req")   # L2
entry_log = structlog.get_logger().bind(tenant_id="LOGGER-TENANT", svc="billing")  # L1
fresh = structlog.get_logger()                                 # L1 为空

entry_log.info("entry-logger-event")
fresh.info("fresh-logger-event")
entry_log.info("call-kw-event", tenant_id="CALL-TENANT")        # L3
```

捕获到的事件字典：

```text
{'event': 'entry-logger-event', 'tenant_id': 'LOGGER-TENANT', 'request_id': 'cv-req', 'svc': 'billing'}
{'event': 'fresh-logger-event', 'tenant_id': 'CV-TENANT',      'request_id': 'cv-req'}
{'event': 'call-kw-event', 'tenant_id': 'CALL-TENANT',        'request_id': 'cv-req', 'svc': 'billing'}
```

这就是「作用域管理的信息」与「logger 已绑定的业务信息」的接合点：**L2 的 `tenant_id` 被 L1 同名键遮蔽，而 L2 的 `request_id` 因 L1 没有而同表出现；L3 又压过两者。** 团队若以为「在 contextvars 里临时覆盖 tenant 就能改掉 `request_log` 的租户」，从第一条事件起就不会按预期发生。

---

## 3. 三种「临时绑定 / 保存恢复」机制的隔离边界

### 3.1 `BoundLogger.bind()`：不可变复制，边界是 logger 实例引用

`bind()` 的全部实现就是构造同包装 logger、同处理器链、新上下文的新对象（`src/structlog/_base.py:74-82`）：

```python
def bind(self, **new_values: Any) -> Self:
    """Return a new logger with *new_values* added to the existing ones."""
    return self.__class__(
        self._logger, self._processors,
        self._context.__class__(self._context, **new_values),
    )
```

官方文档明确承诺：**「In any case, the original bound logger or its context are never mutated. They always return a copy …」**（`docs/bound-loggers.md`，"Context" 节）。因此：

- 不存在「进入作用域时保存、退出时恢复」的需要，也不存在一个全局的 `bind` 作用域；`with logger.bind(...)` 甚至不是上下文管理器用法（普通 `BoundLoggerBase` 没有 `__enter__/__exit__`）。
- 隔离边界是**对象引用与词法可见性**：`request_log` 永远携带入口租户 A；`op_log = request_log.bind(tenant_id=B)` 是另一个对象，只在被引用/传递时输出 B。操作结束后，只要收尾审计走 `request_log`，自然回到 A——**这是唯一一种「退出即正确」且无需清理的模式**。
- 三个破坏该边界的例外：
  1. **直接改写 `_context`**（约定只读但只是普通 dict）：`request_log._context["tenant_id"] = B` 会污染入口 logger。
  2. **`new()` 会先 `self._context.clear()`**（`src/structlog/_base.py:109-119`）；在默认 dict 上下文下清的是该 logger 自己的 dict，但若上下文是 `threadlocal.wrap_dict` 的代理，`clear()` 会透传到**线程共享字典**（`src/structlog/threadlocal.py:218-228` 经 `__getattr__` 代理），影响同线程所有 logger。
  3. **lazy proxy + `cache_logger_on_first_use=True`**：代理在首次使用后把 `self.bind` 替换为闭包在已组装 logger 上的 `finalized_bind`（`src/structlog/_config.py:380-395`）；语义仍是复制，但排查时要意识到模块级 `get_logger()` 代理与实际缓存 logger 不是同一层对象。

**实测 P4（捕获的内部 logger 逃逸到收尾审计）**：

```python
entry = structlog.get_logger().bind(tenant_id="ENTRY-TENANT", request_id="r-1")
captured = {}
def op():
    scoped = entry.bind(tenant_id="OP-TENANT", operation="rekey")
    captured["scoped"] = scoped          # 内部派生 logger 被带出操作函数
    scoped.info("op-inside")
op()
entry.info("entry-after-op")
captured["scoped"].info("closing-audit-via-captured-scoped")   # 收尾审计用了它
```

```text
{'event': 'op-inside',                              'tenant_id': 'OP-TENANT',  'request_id': 'r-1', 'operation': 'rekey'}
{'event': 'entry-after-op',                         'tenant_id': 'ENTRY-TENANT','request_id': 'r-1'}
{'event': 'closing-audit-via-captured-scoped',     'tenant_id': 'OP-TENANT',  'request_id': 'r-1', 'operation': 'rekey'}
```

操作在词法上早已「退出」，但收尾审计通过被闭包/字典捕获的 `scoped` 发出，L1 里的 `OP-TENANT` 仍然生效。**任何 contextvars 恢复都与这条事件无关**（它的 `_context` 里就有 `tenant_id`，L2 覆盖进不来）。这是「恢复了上下文却仍输出错误租户」最直接的形态。

### 3.2 `bound_contextvars()`：执行上下文边界 + 「登记键」的部分恢复

这是团队最可能套用的「临时绑定 + 保存恢复」。逐行看它到底保存/恢复了什么（`src/structlog/contextvars.py:176-194`）：

```python
@contextlib.contextmanager
def bound_contextvars(**kw: Any) -> Generator[None, None, None]:
    context = get_contextvars()                                  # ① 当前 L2 活值副本
    saved = {k: context[k] for k in context.keys() & kw.keys()}  # ② 只保存“既存活又在本次 kw 中”的键
    bind_contextvars(**kw)                                       # ③ 写入（返回 Token，这里丢弃）
    try:
        yield
    finally:
        unbind_contextvars(*kw.keys())   # ④ 登记键全部置 Ellipsis（= 从 merge 结果中消失）
        bind_contextvars(**saved)        # ⑤ 把②保存的旧值重新 set 回去
```

而 `get_contextvars()`（`src/structlog/contextvars.py:53-66`）只收集**名字以 `structlog_` 开头且值不是 `Ellipsis`** 的 ContextVar。由此划定的边界非常清楚：

**它能保证的**

- 对 `kw` 中**显式登记的键**，无论体内正常返回还是抛异常，`finally` 都会执行：该键回到进入前的可见值；若进入前不存在/已被清除（`Ellipsis`），退出后该键保持「不存在」（`unbind_contextvars` 就是 `var.set(Ellipsis)`，`src/structlog/contextvars.py:160-173`；`merge_contextvars` 跳过 `Ellipsis`，`src/structlog/contextvars.py:97-98`）。
- 嵌套同键作用域可正确层层恢复（内层 `saved` 读到的是外层写入的活值）。

**它不能保证的（即隔离边界的缺口）**

1. **体内自行新增的键不受管。** 体内若直接调用 `bind_contextvars(delegated_tenant=..., actor_id=...)`，这些键不在外层 `kw.keys()` 里，`finally` 的 `unbind_contextvars(*kw.keys())` 不会碰它们。实测 P2：

   ```python
   clear_contextvars()
   bind_contextvars(tenant_id="REQ-TENANT", request_id="req-1")
   with bound_contextvars(tenant_id="INNER-TENANT"):
       bind_contextvars(internal_op="migrate-2026")   # 体内自补
       fresh.info("inside-scope")
   fresh.info("after-scope")
   ```

   ```text
   contextvars after scope: {'tenant_id': 'REQ-TENANT', 'request_id': 'req-1',
                             'internal_op': 'migrate-2026'}   # ← 新增键泄漏
   {'event': 'inside-scope',  'tenant_id': 'INNER-TENANT', 'request_id': 'req-1',
    'internal_op': 'migrate-2026'}
   {'event': 'after-scope',   'tenant_id': 'REQ-TENANT',   'request_id': 'req-1',
    'internal_op': 'migrate-2026'}                          # ← 退出后仍携带
   ```

   多租户审计常把**委托租户/操作租户/组织/操作者**作为归属维度；只要其中任何一个是这样裸补的，`tenant_id` 即使恢复正确，审计行仍可能按 `delegated_tenant` 等键归错主体。

2. **体内对入口键的「清除」不在恢复范围内。** 若体内调用 `clear_contextvars()`（把所有 `structlog_` 变量置 `Ellipsis`，`src/structlog/contextvars.py:103-116`）或 `unbind_contextvars("request_id", ...)`，作用域退出时只回写 `kw` 登记的键；入口绑定但**未登记进本作用域**的键（如 `request_id`、`trace_id`）会保持被清除状态。

3. **手写 Token 模式没有异常保护。** 官方文档给出的 Token 用法是 `tokens = bind_contextvars(a=2); ...; reset_contextvars(**tokens)`（`docs/contextvars.md:86-101`；实现见 `src/structlog/contextvars.py:119-157`）。这要求调用方自己保证 reset 一定执行；一旦 `bind` 之后、`reset` 之前抛出异常且没有 `try/finally`，覆盖值就留在当前 Context 里。实测 P3（内部操作中途 `raise RuntimeError`）：

   ```text
   {'event': 'manual-inside-op',        'tenant_id': 'INNER-MANUAL'}
   {'event': 'request-failed-audit',    'tenant_id': 'INNER-MANUAL', 'error': 'boom-mid-op'}
   {'event': 'post-failure-other-event','tenant_id': 'INNER-MANUAL'}   # ← 失败审计与后续事件全被污染
   ```

   对照 P3b：同样的失败形状改用 `bound_contextvars`，登记键在异常后正确回到入口值 `REQ-TENANT`：

   ```text
   contextvars after: {'tenant_id': 'REQ-TENANT'}
   {'event': 'cm-inside-op',       'tenant_id': 'INNER-CM'}
   {'event': 'request-failed-audit','tenant_id': 'REQ-TENANT', 'error': 'boom-mid-op'}
   {'event': 'cm-after-scope',    'tenant_id': 'REQ-TENANT'}
   ```

   注意 P3/P3b 用的是**不带 L1 租户的全新 logger**（模拟深处/全局审计 logger）；若事件走的是入口 `request_log`，L1 会遮蔽 CV（§2.5），表现形式又不同——这正是必须把两层联系起来看的原因。

4. **Token 与 Context 绑定。** `ContextVar.reset(token)` 要求 token 由当前 `Context` 中的 `var.set()` 创建；在一个 Context 里 `bind_contextvars`、在另一个 Context 里 `reset_contextvars`（例如跨任务/跨线程传递 token）会抛 `ValueError: ... was created in a different Context`。`bound_contextvars` 用「置 Ellipsis + 重新 set 旧值」而非 token 回滚，避开了该问题，但它本身**不是**通用快照（没有保存整个 Context、也不保存非 structlog 前缀的变量）。

5. **并发隔离是 Context 级的，不是请求级的天然保证。**
   - **同步线程复用（WSGI/线程池）**：长驻 worker 线程的当前 Context 跨任务复用。实测 P7（`ThreadPoolExecutor(max_workers=1)`，任务 1 手写绑定后失败不复位，任务 2 不做入口清理）：

     ```text
     {'event': 'thread-req1',                    'tenant_id': 'T-THREAD-LEAK'}
     {'event': 'thread-req2-no-entry-clear',    'tenant_id': 'T-THREAD-LEAK'}  # ← 串请求
     {'event': 'thread-req2-with-entry-clear',   'tenant_id': 'T-REQ2'}         # 入口 clear+bind 后正常
     ```

     官方因此要求「在请求处理开头（最好在通用中间件里）调用 `clear_contextvars()`」（`docs/contextvars.md:28-36`）——这是线程复用下唯一幂等的兜底重置点。
   - **asyncio**：Task 创建时拷贝当前 Context。实测 P8：先创建的 sibling 任务持有泄漏前的 `T-ASYNC-REQ`；在同一任务内裸绑定 `T-ASYNC-INNER` 并捕获异常后，**同一任务的后续事件仍看到 INNER**；泄漏之后才 `create_task` 的后台任务拷贝到的也是 INNER：

     ```text
     {'event': 'async-sibling-task-before-leak',              'tenant_id': 'T-ASYNC-REQ'}
     {'event': 'async-inside',                                'tenant_id': 'T-ASYNC-INNER'}
     {'event': 'async-after-caught',                          'tenant_id': 'T-ASYNC-INNER'}
     {'event': 'async-bg-task-spawned-after-leak',            'tenant_id': 'T-ASYNC-INNER'}
     ```

     含义：请求内 `await` 链上的异常被中间件捕获后继续发收尾审计，泄漏照样影响它；而**派生出的后台/审计任务会继承创建时刻的归属快照**——在内部覆盖作用域内创建的后台任务，即使父请求之后「恢复」，任务内仍是覆盖值。
   - **同步/异步混合框架**（Starlette/FastAPI 等）：同步上下文里设置的 contextvars 在异步上下文的日志中不可见，反之亦然（`docs/contextvars.md:22-26` 的官方警告）。租户若在同步中间件解析、审计在 async 端点/任务发出，可能直接缺键。

### 3.3 遗留 `structlog.threadlocal`：线程边界 + 整字典回卷，且有一个真实误用陷阱

`threadlocal` 模块已自 22.1.0 起弃用（`src/structlog/threadlocal.py:7-13`），但老项目可能仍在用，且 `tmp_bind` 正是「保存当前状态、退出回卷」字面意义的 API。

- 设计意图（仅对 `wrap_dict(dict)` 上下文有效）：`tmp_bind` 用 `as_immutable(logger)._context` 对**线程共享字典做一份普通 dict 快照**，`yield logger.bind(**tmp_values)`，在 `finally` 里 `logger._context.clear()` 再 `update(saved)` 整卷回（`src/structlog/threadlocal.py:141-162`）。而 `wrap_dict` 产生的上下文类把状态放在类级 `ThreadLocal().dict_` 上，所有该类的包装实例共享同一线程字典（`src/structlog/threadlocal.py:96-102, 180-201`）；`bind` 构造新上下文时 `__init__` 会 `self._dict.update(...)`，即**临时绑定本身就写进了线程共享字典**。
- **实测 P6b（正确目标配置）**：退出后线程字典回到 `{tenant_id: 'T-A', request_id: 'r1'}`，退出后的事件不再带 `operation`——整字典回卷成立，但其隔离边界是**线程**，不是请求；线程复用仍需入口 `clear_threadlocal()`（`src/structlog/threadlocal.py:288-299`）。
- **实测 P6（对默认普通 `dict` 上下文误用 `tmp_bind`）**：这是与本任务最相关的陷阱。普通 dict 没有 `_tl`，`as_immutable()` 捕获 `AttributeError` 后**原样返回 logger**（`src/structlog/threadlocal.py:122-138`），于是 `saved` 与 `logger._context` 是**同一个 dict 的别名**。`finally` 先 `clear()` 清空的正是 `saved` 自身，随后 `update(saved)` 从空字典更新：

  ```text
  req._context after tmp_bind: {}
  {'event': 'tmp-inside',                'tenant_id': 'T-A', 'request_id': 'r1', 'operation': 'migrate'}
  {'event': 'tmp-after-via-original-req', 'tenant_id': None}   # 键已不存在
  ```

  即：一次「保存并恢复完整上下文」的调用，在默认配置下把请求 logger 已绑定的租户/关联信息**整体清空**了。这正是「以为恢复了上下文，实际输出错误归属（这里是无租户）」的源码级实例。`bound_threadlocal`（`src/structlog/threadlocal.py:329-349`）与 `bound_contextvars` 同构，也只恢复登记键、不管理体内新增键。

---

## 4. 退出后最终事件的归属裁决模型

把一次「作用域退出之后」的审计事件拆开，它的租户归属由以下五个问题的答案唯一决定；**「作用域已退出」本身不是其中任何一项**：

1. **发射点用的是哪个 logger 对象？**
   - 入口每请求 logger（`request_log`，L1 = 入口租户 A）？
   - 内部派生 logger（`op_log = request_log.bind(tenant_id=B)`，可能被闭包/对象/任务捕获，L1 = B）？
   - 模块级/工厂里的 `structlog.get_logger()`（L1 通常为空，只能靠 L2/L4）？
   - 被 `cache_logger_on_first_use` 缓存的代理组装 logger？
2. **这次调用有没有显式传归属关键字？**（L3 最高优先级；收尾审计最可靠的做法就是显式 `tenant_id=...`。）
3. **发射时刻 L2 contextvars 的真实状态是什么？**
   - 作用域登记键是否被 CM/Token 正确复位？
   - 体内裸加的归属维度键是否仍在？
   - 入口是否已经执行过 `clear_contextvars()`（时序！）？
   - 当前执行 Context 是请求 Task、worker 线程还是派生任务的拷贝？同步/异步层是否互通？
4. **处理器链与审计 processor 是否改写/派生/默认化归属？** 自定义「租户解析处理器」若从事件字典取键、或直接读某个权威 ContextVar，结论可能与上述合并不同；`KeyValueRenderer(key_order=[...], drop_missing=False)` 会把缺失键渲染成 `tenant_id=None`（P5），下游 JSON/审计 schema 可能把 `None` 落成空租户或默认租户。
5. **下游审计通道读的是冻结的事件字典还是实时上下文？** stdlib `ProcessorFormatter`/handler/DB sink、消息队列、异步批量 flush 各读什么；异步投递是否持有事件字典快照（事件字典是每事件新 dict，默认安全；但若 sink 延迟后回读 contextvars 则不安全）。

**时序对照**（以 §1 的模式为例，标注每层状态）：

```text
入口中间件
  clear_contextvars()                 L2 := 空（线程复用兜底）
  bind_contextvars(request_id=...)    L2: request_id
  request_log = get_logger().bind(tenant_id=A, request_id=...)   L1(request_log): tenant=A, req=...
  │
  ├─ 内部操作进入 bound_contextvars(tenant_id=B)
  │     saved(L2 ∩ {tenant}) = {} 或 {tenant: ACV}   # 取决于入口是否把 tenant 放进过 L2
  │     L2.tenant := B；体内可能再 bind(delegated_tenant=...)
  │     事件经 request_log  → 裁决：L1.tenant=A 赢（setdefault），覆盖“不生效”（P1）
  │     事件经 fresh_log   → 裁决：L2.tenant=B 生效（P1/P2/P8）
  │     中途 raise          → CM 的 finally 仍回滚登记键；裸加键/手写 token 不回滚（P2/P3）
  ├─ 作用域退出
  │     L2 登记键恢复；未登记键泄漏；L1 各 logger 引用原样不变
  │
  └─ 收尾审计 emit（关键！）
        走 request_log 且未 clear      → tenant=A（正确，但额外维度可能泄漏）
        走捕获的 op_log                → tenant=B（P4，错误）
        走 fresh_log 且入口从未在 L2 放 tenant、作用域已还原为“不存在”
                                       → tenant 缺失，渲染 None / 落 NULL（附录 A 第 6 行）
        入口 finally 已先 clear         → 所有 L2 关联键缺失（P5）
        异常路径手写 token 未复位       → fresh/审计 logger 仍见 B（P3/P7）
```

**诊断落地手段**：在审计发射点挂一个捕获处理器，把最终 `event_dict`（或用 `structlog.testing.capture_logs` / 自定义 spy）记录下来——归属争议时以这份冻结字典为准；也可对可疑 logger 调 `structlog.contextvars.get_merged_contextvars(log)` 看「L2 + L1」的合并结果。不要用「代码里 `with` 块已经结束」作为归属判据。

---

## 5. 错配清单：「上下文已恢复，租户归属仍错」的八条已验证路径

| # | 症状（退出后审计的 tenant/归属） | 机制（层与优先级） | 证据 / 源码 | 清理责任方 |
|---|---|---|---|---|
| **A** | 收尾审计仍是**内部租户 B** | 审计通过被内部操作捕获/带出的 `op_log` 发出；L1 的 B 压过一切 L2 恢复 | P4；`_base.py:74-82,168-169` | 入口：规定收尾审计只用入口 logger 或显式传参；内部派生 logger 不得逃逸操作作用域 |
| **B** | 内部覆盖**根本没生效**，内部事件被记成**入口租户 A** | 入口把 `tenant_id` 绑在 `request_log._context`（L1），内部用 CV（L2）覆盖；`merge_contextvars` 用 `setdefault`，L1 赢 | P1；`contextvars.py:98`、`_config.py:40-42` | 入口/平台：同一归属键只选一条通道；若用 L2 做临时覆盖，入口就不要在 L1 绑同名键（或内部改用 `request_log.bind`） |
| **C** | `tenant_id` 已恢复，但审计按 **`delegated_tenant`/`org_id`/`actor` 等新维度**归错主体 | 体内裸 `bind_contextvars` 新增键未登记进 `bound_contextvars(**kw)`，finally 不回收 | P2；`contextvars.py:186-194` | 内部操作：所有临时键必须全部登记进同一个 scope；入口在请求边界 `clear_contextvars()` 兜底回收任何漏网键 |
| **D** | 中途失败后，**失败审计与后续事件都是覆盖值 B**，甚至**下一个请求**串租户 | 手写 `tokens=bind_contextvars(...)` + `reset_contextvars` 无 `try/finally`，异常跳过复位；线程池 worker Context 跨任务复用 | P3、P7；`contextvars.py:119-157`；`docs/contextvars.md:86-101` | 内部操作必须用 CM/finally；**入口在每个请求开头 `clear_contextvars()` 是跨请求隔离的最后防线** |
| **E** | 退出后审计 **tenant=None / 空租户 / 被默认租户接管** | 中间件 `finally` 先 `clear_contextvars()` 再发收尾审计；或渲染器 `key_order` 把缺失键物化为 `None`，审计 schema 落 NULL/默认值 | P5；`contextvars.py:103-116`、`processors.py:79-86` | 入口：**清理必须在最后一条日志/审计之后**；或收尾审计显式 `tenant_id=ctx.tenant_id`（L3 最高优先级，不依赖环境状态） |
| **F** | 用了 `tmp_bind` 后，入口请求 logger 的租户/关联**整组消失** | 对默认普通 dict 上下文，`tmp_bind` 的 `saved` 与 `logger._context` 别名，finally 的 `clear()+update(saved)` 清空自身 | P6；`threadlocal.py:141-162,122-138` | 平台：废弃 `threadlocal`；若仍用，必须配 `wrap_dict` 且在入口 `clear_threadlocal()`；新代码统一 contextvars |
| **G** | **后台/异步审计任务**携带内部覆盖租户；或同步层设置的租户在 async 日志里缺失 | asyncio Task 拷贝 Context 的快照语义（泄漏后创建的任务继承 B，泄漏前创建的保留 A）；线程复用；sync/async Context 不互通 | P8、P7；`docs/contextvars.md:22-26` | 入口/任务调度：创建后台任务时**显式传入租户与入口 logger**，不依赖隐式 Context 拷贝；混合框架在两侧各自的入口绑定 |
| **H** | structlog 已恢复，但审计系统仍按**另一个来源**归属（框架 request 上下文、`flask.g`、自研 `TenantContext`、审计处理器里的默认值） | 这些数据不在 `structlog_` 前缀的 ContextVar / logger `_context` 内，structlog 作用域完全管不到；sink 落库时实时读取 | `contextvars.py:53-66`（只收集 `structlog_` 前缀）；§2.4 | 入口：框架级租户上下文由同一中间件在请求边界 set/reset（token 或 CM），并让审计 processor 以**显式权威字段**为准 |

此外还有两类时序性问题值得在评审中检查：

- **处理器链内审计**：审计 processor 在链中段同步写库时，归属以当时 `event_dict` 为准；链上后续处理器抛错不影响已写行，但会让该事件的结构化输出中断——审计 sink 最好放在链末或独立 stdlib handler。
- **日志导出/聚合的二次加工**：若日志经 `ProcessorFormatter`、JSON 落盘再由下游管道 enrich，租户字段以事件字典冻结值为准；任何「恢复后再补字段」的想法都发生在另一个进程/时刻，与本作用域无关。

---

## 6. 隔离边界的正确划法与修复模式

### 6.1 四条设计原则

1. **一个归属键只有一个事实源（single source of truth）。** 建议：**租户等强归属字段走「每请求不可变入口 logger」的 L1 显式传递**（`request.state.log` / 函数参数），contextvars 只放不随内部操作改写的关联标识（`request_id`、`trace_id`、`peer`、`path`）。若团队坚持租户也走 L2，则全代码库统一只用 `bind_contextvars` 一条通道，且内部覆盖必须用 §6.3 的完整键 scope。**绝不要让同一归属键在 L1 与 L2 持有不同期望值**——§2.3 的优先级会让「覆盖」语义取决于 logger 来源，无法推理。
2. **内部作用域只管理「自己引入或改写的键」，并且要把所有这些键登记进同一个作用域。** 需要环境级临时覆盖时，把被覆盖键与新增键一并传入 `bound_contextvars(k1=..., k2=...)`；不要在 `with` 体内裸调 `bind_contextvars`。需要手写 token 时，一律 `try/finally: reset_contextvars(**tokens)`。
3. **入口对请求级数据负总责，且清理时序最后化。** 入口中间件负责：请求开头先 `clear_contextvars()`（对线程复用/任务残留做幂等兜底）→ 解析并绑定请求级信息 → 持有每请求入口 logger → 在**最后一条审计事件发出之后**的 `finally` 中清理环境；收尾审计优先用入口 logger 并显式带 `tenant_id=`。
4. **审计归属以发射时冻结的事件字典为准，并加测试锁死不变量。** 在审计 processor/handler 中只信任 `event_dict["tenant_id"]`（或入口设置的、内部不可改写的权威租户 Var）；用捕获处理器/`capture_logs` 写回归测试。

### 6.2 推荐的入口结构（中间件 + 入口 logger + 收尾审计）

```python
import uuid
import structlog
from structlog.contextvars import clear_contextvars, bind_contextvars


def tenant_middleware(get_response):
    def middleware(request):
        tenant = resolve_tenant(request)          # 入口唯一一次解析租户
        request_id = request.headers.get("x-request-id") or uuid.uuid4().hex

        # ① 请求边界的环境基线：先清后绑。线程池复用 / 异常残留都在这里被兜底。
        clear_contextvars()
        bind_contextvars(request_id=request_id, trace_id=request.headers.get("x-trace-id"))

        # ② 强归属字段放在每请求不可变 logger 的 _context（L1），显式向下传递。
        request.log = structlog.get_logger().bind(
            tenant_id=tenant.id, tenant_slug=tenant.slug, request_id=request_id,
        )
        request.tenant = tenant

        try:
            response = get_response(request)
            # ③ 正常收尾审计：走入口 logger；显式再带一次归属作为双保险（L3 最高优先级）。
            request.log.info(
                "request.audit_close",
                tenant_id=tenant.id, status=response.status_code, outcome="ok",
            )
            return response
        except Exception:
            request.log.exception(
                "request.audit_close", tenant_id=tenant.id, outcome="error",
            )
            raise
        finally:
            # ④ 所有最后一条日志/审计都已发出，才回收 L2 请求级环境。
            #    若审计可能在更外层中间件/响应阶段再发，把 clear 放到更外层的最末 finally，
            #    或让那些审计显式携带 tenant_id（不依赖 L2）。
            clear_contextvars()

    return middleware
```

要点：收尾审计的 `tenant_id=tenant.id` 是调用关键字（L3），在 `_process_event` 中晚于 `_context` 合并（`src/structlog/_base.py:168-169`），因此**只要处理器链不主动改写 `tenant_id`**（§2.3 第 4 级；审计专用 processor 应把显式传入的归属视为权威），即使内部作用域泄漏了任何同名/异名键、即使 L2 已被清理，这一条事件的租户都正确；`request.log` 本身的 L1 绑定是第二重保证。

### 6.3 内部操作的两种正确写法

**写法一（首选）：对象式派生，不碰环境、无需恢复。**

```python
def rekey_tenant(request_log, tenant, target_tenant, actor):
    # 新 logger 携带内部归属；request_log（入口对象）原样不变。
    op_log = request_log.bind(
        tenant_id=target_tenant.id,        # 临时覆盖“其中一部分”
        operation="tenant_rekey",
        actor_id=actor.id,                # 内部补充的归属维度也在这个 L1 字典里，
                                          # 随 op_log 引用生死，不会泄漏到 request_log
    )
    try:
        op_log.info("rekey.start")
        _do_rekey(op_log)                 # 全程把 op_log 传下去；深处不要另建无上下文 logger
        op_log.info("rekey.done")
    except Exception:
        op_log.exception("rekey.failed")
        raise
    # 没有 restore：入口 request_log._context 从未被修改（P4 的反向正确用法：
    # 只要收尾审计不捕获 op_log，退出后走 request_log 自然回到入口租户）。
```

**写法二（必须影响调用链深处的 `get_logger()` 时）：完整键集合的环境作用域。**

```python
from structlog.contextvars import bound_contextvars

def rekey_tenant_ambient(request_log, target_tenant, actor):
    # 被覆盖的键 + 体内会新增的键，全部登记进同一个 scope；
    # 这样 finally 会把它们全部复位/移除，而不是只恢复 tenant_id。
    with bound_contextvars(
        tenant_id=target_tenant.id,
        delegated_tenant_id=target_tenant.id,
        operation="tenant_rekey",
        actor_id=actor.id,
    ):
        deep_service.run()   # 内部所有 structlog.get_logger() 事件都能拿到完整临时归属
```

若必须用底层 Token：

```python
tokens = bind_contextvars(tenant_id=target_tenant.id, operation="tenant_rekey")
try:
    deep_service.run()
finally:
    reset_contextvars(**tokens)   # 异常路径也执行；且不要把 tokens 传到别的 Context 去 reset
```

并加一条代码评审规则：**禁止在 `bound_contextvars` 块内出现不带登记的 `bind_contextvars(...)` / `clear_contextvars()` / `unbind_contextvars(...)`**；禁止把内部派生 logger 存入请求对象/全局/后台任务后用于请求收尾审计。

### 6.4 中途失败时，数据清理责任对照

| 数据 | 失败发生在内部作用域内 | 谁清理 / 如何保证 |
|---|---|---|
| scope 登记的覆盖键（如 `tenant_id`） | `bound_contextvars` 的 `finally` 自动回滚到进入前值或移除（P3b 实测）；手写 token 需自行 `try/finally`（P3 反例） | **内部操作**（作用域作者） |
| 体内裸加的键（`internal_op`、`delegated_tenant`、`actor` 等） | CM 不管；会泄漏到退出后事件（P2），线程复用时还会跨请求（P7） | **内部操作**应登记进 scope；**请求入口**开头 `clear_contextvars()` 做幂等兜底 |
| 入口绑定的 L2 请求键（`request_id`/`trace_id` 等）被体内 `clear/unbind` 清掉 | 作用域只回写登记键，其余保持清除 | **请求入口**：不在内部随意清；入口边界统一 `clear + rebind`；收尾审计显式带关联键 |
| 入口 logger 的 `_context`（L1 租户） | `bind` 复制语义下不受内部影响；只有直接改 `_context`/`new()`/threadlocal 共享字典才会被污染（P6 类） | **请求入口**持有不可变 logger；平台禁止原地改上下文；废弃 threadlocal 或正确配置 |
| 遗留 threadlocal 线程字典 | `tmp_bind` 在 `wrap_dict` 下整卷回（P6b）；默认 dict 下会清空原 logger（P6） | **请求入口** `clear_threadlocal()`；逐步迁移到 contextvars |
| 其他库/框架的请求上下文（自研 `TenantContext`、框架 request scope） | structlog 不可见、不管辖 | **请求入口/框架集成层**在同一中间件里 set + reset |
| 已 emit 的事件 / 已写审计行 | 归属在 emit 时冻结，不存在「回滚日志」 | 审计系统自身的补偿/更正流程；日志层不负责 |
| 派发到后台线程/asyncio Task 的工作 | 任务拷贝创建时刻的 Context（P8） | **入口/调度层**显式传租户与 logger，或在任务内自行建立上下文并在结束时清理 |

### 6.5 并发与部署形态检查项

- **同步 WSGI + 线程池**：确认最外层中间件每个请求开头都调用 `clear_contextvars()`（或 `clear_threadlocal()`）；不要依赖「上个请求的作用域会退出」——异常可能跳过手写复位，而 worker 线程是长驻的（P7）。
- **ASGI / asyncio**：请求内不要用裸 `bind_contextvars` 承载需要跨 `await` 且失败后必须撤销的覆盖；用 CM。后台任务显式传参，不依赖 Context 拷贝；注意任务内捕获异常后继续打审计仍在同一 Context（P8）。
- **Starlette/FastAPI 等 sync/async 混合**：按 `docs/contextvars.md:22-26` 的警告，确认租户绑定与审计发射落在同一执行上下文；必要时在同步与异步两侧的中间件分别绑定，或统一用显式 logger 传参（L1 不依赖 Context 传播）。
- **多进程/多实例**：contextvars/threadlocal 都是进程内状态，不跨进程；审计归属不要依赖任何进程内「恢复」。

### 6.6 建议固化的测试不变量

用捕获处理器（`structlog.testing.capture_logs` 或本报告附录 A 的 spy）对每个接口加断言：

1. 正常路径：内部作用域内、外、收尾审计三条事件的 `tenant_id` 符合预期通道设计（L1 或 L2，按 §2.3 裁决）。
2. 异常路径：内部操作抛错后，入口收尾审计的 `tenant_id` 仍为入口租户；`get_contextvars()` 不含内部新增键。
3. 新增键回收：作用域退出后，任何通过全新 `get_logger()` 发出的事件都不含体内临时补充的键（除非显式设计为请求级）。
4. 清理时序：即使中间件 finally 执行了 `clear_contextvars()`，收尾审计仍携带正确租户（验证显式传参或 logger L1 设计）。
5. 线程复用：同一 `ThreadPoolExecutor(max_workers=1)` 连续跑两个请求（第一个故意失败且不复位），第二个请求的事件不出现第一个租户。
6. 异步隔离：覆盖作用域内派生的后台任务归属符合「显式传参」设计；请求任务捕获异常后的审计归属正确。
7. 渲染/审计 schema：对 `KeyValueRenderer(key_order=["event","tenant_id"])` 与 JSON 审计 sink 分别断言缺失键不会被静默写成 `None`/默认租户。

---

## 7. 验证记录

- 环境：本检出源码 `src/`（`structlog` 未安装为分发包，实验以 `PYTHONPATH=src`/脚本内 `sys.path.insert` 直接加载），Python 3.12.3，Linux。
- 方法：配置 `processors=[merge_contextvars, 捕获处理器, 渲染器]` 与记录型 wrapped logger，逐节构造「入口绑定 → 内部临时覆盖 → （异常）→ 退出后事件」，打印每条事件的最终 `event_dict` 与 `contextvars.get_contextvars()`；另做线程池与 asyncio 实验。探针运行退出码 0，无断言失败。
- 结果汇总（输出为实跑摘录）：

| 实验 | 验证的命题 | 关键结果 |
|---|---|---|
| P0 | 默认链第一个处理器是 `merge_contextvars` | `['merge_contextvars', 'add_log_level', 'StackInfoRenderer', 'set_exc_info', 'TimeStamper', 'ConsoleRenderer']` |
| P1 | 优先级 L3 > L1 > L2（setdefault 遮蔽） | 同次配置下三事件租户分别为 `CALL-TENANT` / `LOGGER-TENANT` / `CV-TENANT` |
| P2 | `bound_contextvars` 只恢复登记键，体内新增键泄漏 | 退出后 `get_contextvars()` 仍含 `internal_op='migrate-2026'`，后续事件持续携带 |
| P3 / P3b | 手写 token 无 finally 在失败路径泄漏；CM 则回滚登记键 | P3 失败审计与后续事件均为 `INNER-MANUAL`；P3b 退出后回到 `REQ-TENANT` |
| P4 | 捕获的内部 logger 让退出后审计仍带内部租户 | `closing-audit-via-captured-scoped` → `tenant_id='OP-TENANT'` |
| P5 | 入口先 clear 再发收尾审计 → 租户缺失并被渲染为 `None` | 渲染行 `event='request-close-audit' tenant_id=None request_id=None` |
| P6 | `tmp_bind` 用于默认 dict 上下文会清空原 logger 上下文 | `req._context after tmp_bind: {}`，退出后事件无 `tenant_id` |
| P6b | `tmp_bind` 对 `wrap_dict` 目标配置整卷回线程字典 | 退出后线程字典 `{'tenant_id': 'T-A', 'request_id': 'r1'}`，`operation` 消失 |
| P7 | worker 线程复用使泄漏 CV 串到下一请求；入口 clear 兜底 | 无清理的第二请求见 `T-THREAD-LEAK`；入口 clear+bind 后为 `T-REQ2` |
| P8 | asyncio 同任务泄漏持续；Task 按创建时刻拷贝 Context | 泄漏前 sibling=`T-ASYNC-REQ`；泄漏后同任务事件与后台任务=`T-ASYNC-INNER` |

附录 A 的精简复现脚本是 P1/P2/P4/P5 核心冲突的最小可运行版本，其输出可直接对照本报告 §0 的结论。

---

## 附录 A：最小可复现实验（可直接运行）

将以下脚本保存为工作区内任意 `_repro.py`（脚本会把仓库 `src/` 加入 `sys.path`），在本仓库根目录执行 `python3 _repro.py`：

```python
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))

import structlog
from structlog.contextvars import (
    bind_contextvars, bound_contextvars, clear_contextvars, merge_contextvars,
)

SEEN = []


class _Null:
    def info(self, *a, **k):
        pass


def spy(_logger, _name, event_dict):
    SEEN.append(dict(event_dict))   # 最终裁决后的事件字典（审计归属的 ground truth）
    return event_dict


structlog.configure(
    processors=[merge_contextvars, spy],   # 与内置默认一致：CV 合并在最前
    logger_factory=lambda *a: _Null(),
    wrapper_class=structlog.BoundLogger,
)

# 入口：关联标识放 L2；强租户绑在每请求 logger 的 L1（团队的典型写法）
clear_contextvars()
bind_contextvars(request_id="req-1")
request_log = structlog.get_logger().bind(tenant_id="T-ENTRY")
fresh_log = structlog.get_logger()          # 深处/全局常见的无租户 logger

request_log.info("entry event")
fresh_log.info("ambient event")

# 内部操作：用 contextvars 临时覆盖租户，并自行补充一个操作维度
with bound_contextvars(tenant_id="T-INNER"):
    bind_contextvars(internal_op="rekey")
    request_log.info("inside via request_log")  # L1 遮蔽 L2：仍是 T-ENTRY
    fresh_log.info("inside via fresh_log")       # 没有 L1：才看到 T-INNER

# 作用域退出后的收尾事件
request_log.info("closing audit via entry logger")
fresh_log.info("closing audit via fresh logger")

for e in SEEN:
    # 排序仅为让摘录输出的键序稳定；归属裁决只取决于“有哪些键、值是什么”
    print({k: e[k] for k in sorted(e)})
```

实测输出（Python 3.12 + 本检出源码；多次运行键值集合一致，仅 dict 显示顺序可能因 Context 迭代顺序不同而变化）：

```text
{'event': 'entry event', 'request_id': 'req-1', 'tenant_id': 'T-ENTRY'}
{'event': 'ambient event', 'request_id': 'req-1'}
{'event': 'inside via request_log', 'internal_op': 'rekey', 'request_id': 'req-1', 'tenant_id': 'T-ENTRY'}
{'event': 'inside via fresh_log', 'internal_op': 'rekey', 'request_id': 'req-1', 'tenant_id': 'T-INNER'}
{'event': 'closing audit via entry logger', 'internal_op': 'rekey', 'request_id': 'req-1', 'tenant_id': 'T-ENTRY'}
{'event': 'closing audit via fresh logger', 'internal_op': 'rekey', 'request_id': 'req-1'}
```

六行依次对应脚本中的六条日志（打印时对键名排序，故键序固定；行序仍是事件发生顺序）。逐行解读：

- 第 1 条 `entry event`（走入口 logger）：租户 `T-ENTRY` 来自 L1，`request_id` 由 L2 补入。
- 第 2 条 `ambient event`（无 L1 的 fresh logger，覆盖前）：**没有 `tenant_id`**——入口把租户只绑在了 `request_log` 上，从未放进 L2。
- 第 3 条 `inside via request_log`（作用域内走入口 logger）：租户仍是 `T-ENTRY`——L1 的同名键经 `setdefault` 合并时遮蔽了 L2 的 `T-INNER`，CV 覆盖对这个 logger 不生效；同时体内新增的 `internal_op` 已出现。
- 第 4 条 `inside via fresh_log`（作用域内走 fresh logger）：才看到临时值 `T-INNER`。
- 第 5 条 `closing audit via entry logger`（退出后走入口 logger）：租户仍正确为 `T-ENTRY`（L1 从未被修改，无需恢复），但带上了泄漏的 `internal_op='rekey'`（体内新增键未登记进 scope）。
- 第 6 条 `closing audit via fresh logger`（退出后走 fresh logger）：`tenant_id` **消失**（scope 把进入前不存在的登记键还原为 `Ellipsis`，merge 跳过），而 `internal_op` 仍在——这就是「恢复了上下文却仍输出错误/缺失租户归属」的最小完整复现：同一批代码里，入口 logger 的收尾审计租户正确但带泄漏维度，全局 logger 的收尾审计则彻底没有租户。

---

## 附录 B：关键源码位置索引（本检出 `8f13009`）

| 主题 | 位置 |
|---|---|
| `bind` 复制新 logger / `unbind` / `new` 清上下文 | `src/structlog/_base.py:74-119` |
| 事件字典装配与处理器链 | `src/structlog/_base.py:168-191` |
| 内置默认处理器（`merge_contextvars` 在首位） | `src/structlog/_config.py:40-59` |
| lazy proxy 的 `bind` 与缓存 | `src/structlog/_config.py:306-429` |
| ContextVar 注册表 / `get_contextvars` | `src/structlog/contextvars.py:50-66` |
| `merge_contextvars`（`setdefault` 语义） | `src/structlog/contextvars.py:82-100` |
| `clear_contextvars`（置 `Ellipsis`） | `src/structlog/contextvars.py:103-116` |
| `bind_contextvars` / `reset_contextvars` / `unbind_contextvars` | `src/structlog/contextvars.py:119-173` |
| `bound_contextvars` 保存/恢复边界 | `src/structlog/contextvars.py:176-194` |
| `tmp_bind` 快照回卷（及别名陷阱） | `src/structlog/threadlocal.py:108-162` |
| thread-local 共享字典代理 | `src/structlog/threadlocal.py:165-228` |
| `merge_threadlocal`（event_dict 覆盖 TL） | `src/structlog/threadlocal.py:260-281` |
| `bound_threadlocal` | `src/structlog/threadlocal.py:329-349` |
| `KeyValueRenderer` 的 `key_order` 缺失物化 | `src/structlog/processors.py:79-122, 202-232` |
| stdlib `wrap_for_formatter` / `ProcessorFormatter.format` | `src/structlog/stdlib.py:1148-1244` |
| 官方 contextvars 用法与并发隔离警告 | `docs/contextvars.md:22-36, 86-101, 105-184` |
| 绑定日志器不可变契约与事件五步 | `docs/bound-loggers.md`（"Context"、"Output" 节） |
