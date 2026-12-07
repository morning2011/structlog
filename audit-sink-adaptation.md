# audit-sink-adaptation.md

# structlog 审计输出迁移：渲染成功后业务接收器仍报参数错误的排查与适配约定

> **场景**：服务端把 structlog 审计输出从**文本接收器**（`PrintLogger` / `WriteLogger` 一类，入口只收一个渲染好的字符串）迁移到**接受结构化参数的业务审计接收器**（形如 `record(*, event_type, actor_id, action, ...)`）。处理器链由不同团队分别维护：链团队负责 enrich/渲染，接收器团队负责业务落库。迁移后现象是——**渲染阶段没有报错，渲染产物看起来正常，但接收器仍然抛出参数错误（`TypeError`）**。
>
> **排查基线**：本仓库即 structlog 源码（`CHANGELOG.md` 顶部为 `Unreleased`，对应 26.1.0 之后的主干）。下文所有 `file:line` 均对应当前工作区代码；所有机制与报错原文均通过 `PYTHONPATH=src`（Python 3.12）实跑复现矩阵验证，复现脚本为临时文件，验证后已删除，文中保留关键代码与实测输出。

---

## 1. 结论摘要（TL;DR）

1. **根因不是渲染失败，而是"末位处理器产物 → 接收器方法调用"这一边界的适配契约错位。** structlog 在 `BoundLoggerBase._process_event()` 末尾有一个**返回类型闸门**（`src/structlog/_base.py:176-191`）：末位处理器返回 `str/bytes/bytearray` 时，产物被包成**唯一的位置参数** `sink.<level>(artifact)`；返回 `dict` 时被展开成 `sink.<level>(**event_dict)`；返回 `tuple` 时按 `(args, kwargs)` 透传。渲染器（如 `JSONRenderer`）正常返回一个 JSON 字符串，**只证明它通过了这个闸门**；闸门承诺的是"structlog 可以这样调用被包装对象"，**完全不承诺业务接收器的形参签名接受这次调用**。

2. **题述现象的精确机制**：迁移时如果只把 `logger_factory`/被包装 logger 换成业务接收器，而他团队维护的链末尾仍是 `JSONRenderer()`/`KeyValueRenderer()`（产物是 `str`），实际发生的调用是 `audit_receiver.info('{"event": "audit.login", ...}')`——一个 JSON 文本被当作**一个位置参数**塞给只接受结构化关键字参数的接收器。Python 在**参数绑定阶段**抛 `TypeError`，接收器函数体根本没有执行（实测接收器记录数为 0）。实测报错原文：
   - 接收器签名为 `info(self, *, event_type, actor_id, action)`（仅关键字）：
     `TypeError: StructuredAuditReceiver.info() takes 1 positional argument but 2 were given`
   - 接收器签名为 `info(self, event_name, actor_id, action)`（位置或关键字）：
     `TypeError: StructuredAuditReceiver.info() missing 2 required positional arguments: 'actor_id' and 'action'`（JSON 字符串被绑定到了 `event_name`）。

3. **反向误接同样报参数错误**：如果"修复"方式是摘掉渲染器、让末位处理器直接返回 `event_dict`，structlog 会执行 `sink.info(event='audit.login', actor='alice', level='info', timestamp=..., service=...)`。此时键名/必填集合与接收器契约不一致，实测：
   - 接收器无 `**kwargs`：`TypeError: StrictAuditReceiver.info() got an unexpected keyword argument 'actor'`；
   - 接收器有 `**attrs` 但要求 `event_type/actor_id`：`TypeError: ... missing 2 required keyword-only arguments: 'event_type' and 'actor_id'`。

4. **"渲染产物属于库允许的类型"是必要条件，远非充分条件。** 库允许的是一个**联合类型** `str | bytes | bytearray | tuple | dict`（`src/structlog/typing.py:65-74`），而每个具体接收器只接受其中更窄的一种调用形状：`WriteLogger.msg(message: str)` 内部做 `message + "\n"`，收到 bytes 会在接收器体内抛 `TypeError: can't concat str to bytes`（实测于 `src/structlog/_output.py:225`）；`BytesLogger.msg(message: bytes)` 则相反（`_output.py:352`）。`WrappedLogger` 类型别名就是 `Any`，文档明确"*structlog* makes **no** assumptions about it"（`src/structlog/typing.py:36-44`）。

5. **重试责任取决于失败落在哪一段**：
   - **格式生成阶段**（链内处理器/序列化/返回闸门，`_base.py:173-191`）失败时，接收器从未被调用（实测 sink 调用计数为 0），且同一事件+同一链必然复现，属**确定性生产侧缺陷**，责任在链/事件数据维护团队，原样重试无意义，应修链/数据并由持久化管线（Outbox/队列）重放或进死信。
   - **调用绑定阶段的参数 `TypeError`（本题）**发生在 `_base.py:224` 的调用点、接收器函数体执行之前，是**契约不匹配的确定性拒绝**（语义等价于 400），**不是瞬时交付故障，不应按重试策略反复投递**（实测相同调用连试 3 次、3 次同样 `TypeError`、接收器 0 记录）。责任由**适配/接线 owner 牵头**，链团队（决定终端产物形状）与接收器团队（决定签名/schema）共同确认契约；修复后只能从持久化存储重放。
   - **接收器体内/传输阶段**的瞬时错误（网络、下游 5xx、IO）才适用退避重试 + 幂等；structlog 自身**不缓冲、不重试**，且 `_proxy_to_logger` 只吞 `DropEvent`（`_base.py:222-226`），其余异常直接抛到业务 `log.info(...)` 调用方。

6. **推荐落点**：在链与业务接收器之间设立**唯一的、版本化的"审计事件契约 + 终端适配器"**：公共链在规范 `event_dict` 点完成富集/脱敏/时间/异常处理，末位处理器把规范字典**显式映射**为接收器签名对应的 dict（或 tuple），由一个薄 `AuditSinkLogger` 把各级别方法路由到业务接收器；迁移期用 fan-out 处理器对新旧两路双跑对账（均已实测可行）。详见第 6、8 节。

---

## 2. 一次审计事件的完整调用路径

以业务代码 `log.info("audit.login", actor="alice", action="login")` 为例（`log` 是 `structlog.get_logger()` 得到的绑定 logger）：

```
业务调用 log.info("audit.login", actor="alice", action="login")
  └─ BoundLogger.__getattr__("info") -> partial(_proxy_to_logger, "info")   # src/structlog/_generic.py:31-41
     （默认 wrapper 是 make_filtering_bound_logger(0) 生成的过滤 logger，同样汇入 _proxy_to_logger；
       stdlib.BoundLogger 亦同，见 src/structlog/stdlib.py:272-289）
     └─ BoundLoggerBase._proxy_to_logger("info", "audit.login", actor=..., action=...)
          # src/structlog/_base.py:222-226
          try:
              args, kw = self._process_event(method_name, event, event_kw)   # 第 223 行：跑链 + 闸门
              return getattr(self._logger, method_name)(*args, **kw)         # 第 224 行：真正调用接收器
          except DropEvent:
              return None
```

`_process_event` 内部（`src/structlog/_base.py:168-191`）：

```python
event_dict: Any = self._context.copy()      # 绑定上下文，如 {"service": "auth-svc"}
event_dict.update(event_kw)                 # 本次调用关键字，如 {"actor": "alice", "action": "login"}
if event is not None:
    event_dict["event"] = event             # 位置事件名，如 "audit.login"（后写，会覆盖同名 kw）
for proc in self._processors:               # 处理器链，团队 A/B 各自维护的环节都在这里
    event_dict = proc(self._logger, method_name, event_dict)

if isinstance(event_dict, (str, bytes, bytearray)):
    return (event_dict,), {}                 # ① 渲染器产物：单位置参数
if isinstance(event_dict, tuple):
    return event_dict                        # ② 末位处理器自定义的 (args, kwargs)
if isinstance(event_dict, dict):
    return (), event_dict                   # ③ 末位仍是字典：全部展开为关键字
msg = "Last processor didn't return an appropriate value. ..."
raise ValueError(msg)                       # ④ 闸门拒绝：格式生成阶段失败
```

随后第 224 行用这个 `(args, kw)` 调用**被包装对象**（即旧文本接收器或新业务接收器）上与日志级别同名的方法（`info`/`warning`/`error`/`exception`…）。

官方文档把这条边界讲得很明确（`docs/processors.md`）：

- 第 29 行："The return value of each processor is passed on to the next one as `event_dict` until finally the return value of the **last** processor gets passed into the wrapped logging method."
- 第 68-69 行："In this case, `f3` has to make sure it returns something `wrapped_logger.info` can handle … For the example with `PrintLogger` above, this means `f3` must return a string."
- 第 139-148 行（"Adapting and rendering"）：末位处理器的职责就是 **adapt the `event_dict` into something the logging methods of the wrapped logger understand**；三种合法返回及调用约定如上表。

**这就是问题的结构性来源**：structlog 的处理器链是一条"字典接力"，只有最后一个处理器需要知道接收器长什么样；当链和接收器分属不同团队、且迁移只换了末端接收器时，这条"适配职责"实际上悬空了——链的末位仍按**旧文本接收器**的约定返回字符串，新接收器却按**结构化参数**的约定定义签名。

---

## 3. 渲染产物与接收调用之间的对应关系（实测建立）

### 3.1 产物形态 → 分发结果 → 接收器实际调用

下表每一行都由复现脚本实测（`CapturingLogger` 式 spy 记录 `_process_event` 的返回 `(args, kw)`，并直接捕获接收器异常）：

| # | 链末位产物（渲染产物） | 产物的库类型 | `_process_event` 返回 | 第 224 行的实际接收调用 | 接收器侧结果（实测） |
|---|---|---|---|---|---|
| 1 | `JSONRenderer()` 输出的 JSON 文本 | `str` | `(json_str,), {}` | `PrintLogger.info(json_str)` → `msg(message: str)` | ✅ 正常落盘（旧链路基线） |
| 2 | 同上，换结构化接收器（仅关键字形参） | `str` | `(json_str,), {}` | `AuditReceiver.info(json_str)` | ❌ `TypeError: ... takes 1 positional argument but 2 were given`，函数体未执行，0 条记录 |
| 3 | 同上，结构化接收器（位置+关键字形参 `event_name,...`） | `str` | `(json_str,), {}` | `AuditReceiver.info(json_str)` | ❌ `TypeError: ... missing 2 required positional arguments: 'actor_id' and 'action'`（JSON 文本被绑定给 `event_name`） |
| 4 | 末位是返回 `event_dict` 的普通处理器（摘掉渲染器） | `dict` | `(), event_dict` | `StrictReceiver.info(event='audit.login', actor='alice', …)` | ❌ 无 `**kwargs`：`TypeError: ... got an unexpected keyword argument 'actor'` |
| 5 | 同 #4，接收器形参名为 `event_type/actor_id` 且带 `**attrs` | `dict` | `(), event_dict` | `Receiver.info(service=…, actor=…, action=…, event=…, level=…, timestamp=…)` | ❌ `TypeError: ... missing 2 required keyword-only arguments: 'event_type' and 'actor_id'`（多余键被 `**attrs` 吞掉，但必填名对不上） |
| 6 | 末位处理器显式 `return (event_dict["event"], event_dict)` | `tuple` | `(("audit.login",), {...})` | `TupleSink.info("audit.login", service=…, actor=…)` | ✅ 正常 |
| 7 | 签名与 event_dict 键**逐一对齐**的接收器 + dict 透传 | `dict` | `(), event_dict` | `MatchingSink.info(event=…, level=…, timestamp=…, service=…, actor=…, action=…, ok=…)` | ✅ 正常 |
| 8 | `JSONRenderer(serializer=lambda …: json.dumps(…).encode())` 输出 | `bytes` | `(json_bytes,), {}` | `WriteLogger.info(json_bytes)` → `msg` 内 `message + "\n"` | ❌ `TypeError: can't concat str to bytes`（抛在 `src/structlog/_output.py:225`，接收器体内） |
| 9 | 同 #8 的 bytes 产物 → `BytesLogger` | `bytes` | `(json_bytes,), {}` | `BytesLogger.info(json_bytes)` → `message + b"\n"` | ✅ 正常写入 `b'{…}\n'` |
| 10 | 末位处理器 `return 12345` | `int`（闸门外） | 不返回 | 调用未发生 | ❌ `ValueError: Last processor didn't return an appropriate value …`（`_base.py:191`），接收器调用计数 0 |
| 11 | JSON 序列化遇到循环引用 | 渲染期异常 | 不返回 | 调用未发生 | ❌ `ValueError: Circular reference detected`（渲染器内 `processors.py:358`），接收器未被调用 |

### 3.2 字段级对应：同一个业务事件 `audit.login`

一次调用在四个层面上的"同名/异名"对应关系（#1 实测产物，时间戳为运行时生成）：

| 业务语义 | 调用方传入 | 合并后的 `event_dict` 键（`_base.py:168-172`） | 经过链后（实测顺序） | 旧文本接收器看到的产物 | 新业务接收器期望的形参（示例契约） | 一致性 |
|---|---|---|---|---|---|---|
| 事件类型/动作 | 位置参数 `"audit.login"` | `event="audit.login"`（第 172 行写入） | 仍是 `event` | JSON 中 `"event": "audit.login"`；KV 中 `event='audit.login'` | `event_type` 或 `event_name`（或 `action`） | ⚠️ **键名/语义都需要约定**，不会自动映射 |
| 操作者 | `actor="alice"` | `actor="alice"` | 不变（除非脱敏/改名处理器） | `"actor": "alice"` | `actor_id` / `operator` / `user_id` | ⚠️ 名字与类型（用户名 vs ID）可能不同 |
| 动作结果 | `ok=True` | `ok=True` | 不变 | `"ok": true` | `success: bool` / `result` | ⚠️ 布尔命名约定 |
| 日志级别 | 调用方法 `log.info` | 无 | `add_log_level` 注入 `level="info"`（`src/structlog/_log_levels.py:79`；`exception` 映射为 `error`，第 55-58 行） | `"level": "info"` | `level` / `severity` / 路由方法名 | ✅ 有现成约定，但接收器需认识该取值 |
| 时间 | — | 无 | `TimeStamper(fmt="iso")` 注入 `timestamp`（ISO 字符串） | `"timestamp": "2026-12-07T16:10:18.110466Z"` | `occurred_at: datetime` / `event_time` | ⚠️ 字符串 vs 日期类型，需解析约定 |
| 服务标识 | `get_logger(service="auth-svc")` 绑定上下文 | `service="auth-svc"`（`context.copy()`） | 随字典传递 | `"service": "auth-svc"` | `service` / `app` / `source` | ⚠️ 上下文键是全局绑定的，所有事件都带 |
| 异常 | `log.exception(...)`（默认 filtering wrapper 会注入 `exc_info=sys.exc_info()`，`src/structlog/_native.py:64-65`） | `exc_info=(type,value,tb)` | `format_exc_info`/`ExceptionRenderer` 转成 `exception` 字符串，或 `dict_tracebacks` 转成结构化栈（`processors.py:377-467`） | `"exception": "Traceback (most recent call last)…"` 或 `[{…栈帧…}]` | `error` / `stacktrace`（字符串或结构） | ⚠️ 必须在契约点之前选定一种异常编码 |
| 调用点 | 可选 `CallsiteParameterAdder` | `filename/lineno/func_name/…`（`processors.py:940` 附近） | 注入一批调用点键 | JSON 中多出 `filename` 等键 | 通常不在业务签名内 | ⚠️ 严格接收器会以"意外关键字"拒绝 |
| 链团队自定义字段 | 各处理器追加 | 任意键 | 如 `request_id`、`trace_id`、脱敏后的 `actor` | 全部进入渲染产物 | 需在 schema 中登记 | ⚠️ 跨团队键漂移 |

**关键点**：旧文本接收器是"**一个字符串吞掉全部信息**"的窄契约（`msg(message: str)`，见 `_output.py:110`、`220`），所以链上**任何**字段增删/改名/类型变化都不会在接收器侧触发参数错误——它们只影响文本内容。迁移到结构化接收器后，接收器签名变成"**逐键、逐类型、逐必填**"的宽契约校验，链团队在共享链上的每次字段变动都会立刻变成接收器的 `TypeError`/校验拒绝。这就是"迁移后才暴露参数错误"的根本原因：**不是新接收器更脆弱，而是适配边界从"字符串"变成了"具名参数契约"，而两边没有建立映射约定。**

### 3.3 为什么不能用"渲染产物是库允许的类型"来认定接收器能接受

这里有两层互相独立的契约：

1. **structlog 内部分发契约**（库保证）：末位返回值属于 `ProcessorReturnValue = Mapping[str, Any] | str | bytes | bytearray | tuple[Any, ...]`（`src/structlog/typing.py:65-67`），`_process_event` 的四个分支据此决定 `*args/**kw` 形状；不在集合内则抛 `ValueError`。这是 structlog 与**它自己的 `_proxy_to_logger` 调用逻辑**之间的契约。
2. **业务接收器签名契约**（接收器团队保证）：`def info(self, event_type: str, actor_id: str, …)` 或 `def record(self, **fields)`，规定参数个数、名字、必填、类型。structlog 对被包装对象"**makes no assumptions**"（`WrappedLogger: TypeAlias = Any`，`typing.py:36-44`），第 224 行只是反射调用 `getattr(self._logger, method_name)(*args, **kw)`，Python 解释器按接收器自己的签名做绑定。

第 1 层通过（渲染成功、类型合法）与第 2 层满足（接收器能绑定）之间没有任何推导关系。实测证据有三：

- **形状错位**：`str` 合法 → 但结构化签名把整个 JSON 字符串当成一个位置实参 → `TypeError`（#2/#3）。
- **键名错位**：`dict` 合法 → 但字典键是 structlog 约定（`event/level/timestamp`）而非接收器约定（`event_type/actor_id`）→ `TypeError`（#4/#5）。
- **同属"库允许"的 `str` 与 `bytes`，具体文本接收器只收其一**：`JSONRenderer` 的返回类型注解就是 `str | bytes`，"The return type of this depends on the return type of self._dumps"（`processors.py:352-358`）——默认 `json.dumps` 给 `str`，换成 `orjson.dumps` 或自定义 serializer 就给 `bytes`。`WriteLogger`（文本文件）要求 `str` 并做 `message + "\n"`（`_output.py:225`），`BytesLogger` 要求 `bytes` 并做 `message + b"\n"`（`_output.py:352`）。链团队一次序列化器切换（甚至只是为了性能换 orjson）就会让"渲染一直成功"的链路在接收器体内炸 `TypeError`（#8）。

> 推论：验收迁移时，"渲染器没抛异常 / 产物能 `json.loads` / 产物类型在 structlog 允许列表里"都**不能**作为接收器兼容性证据；唯一有效的证据是**在第 224 行边界录制到的真实 `(method_name, args, kwargs)` 能被目标接收器签名绑定并通过业务校验**（诊断方法见第 8 节）。

---

## 4. 对题述故障的定位：四种典型误接形态

按在真实迁移中出现概率排序，以下四种形态都能产生"渲染成功 + 接收器参数错误"，且本报告均已复现：

### 形态 A（最可能，与题述完全吻合）：只换接收器，链末位仍是文本渲染器

迁移改动通常只有配置末端：

```python
# 迁移前（链由链团队维护，末位是渲染器；接收器是文本）
structlog.configure(processors=[...共同处理器..., JSONRenderer()],
                    logger_factory=PrintLoggerFactory())

# 迁移后（以为把 factory 换成业务接收器即可）
structlog.configure(processors=[...同一支链..., JSONRenderer()],   # ← 末位仍返回 str
                    logger_factory=lambda: business_audit_sink)     # ← 新接收器要结构化参数
```

实际调用：`business_audit_sink.info('{...JSON 文本...}')` → 绑定失败 `TypeError`（实测原文见第 1 节）。**渲染器视角一切正常**：`json.dumps` 成功、返回 `str`、通过闸门；错误在调用点绑定期抛出，堆栈顶是 `src/structlog/_base.py:224`。

### 形态 B：摘掉渲染器让字典直达，但键契约未对齐

迁移同学意识到"接收器要 kwargs"，于是把末位 `JSONRenderer()` 删掉（或换成某个返回 `event_dict` 的处理器）。此时 `_process_event` 走 dict 分支，`sink.info(**event_dict)`。若没有一张显式的字段映射表，structlog 的内置键（`event`、`level`、`timestamp`、上下文键、调用点键）与接收器形参（`event_type`、`actor_id`…）必然错位，表现为 `unexpected keyword argument` 或 `missing required ...`（实测 #4/#5）。

### 形态 C：业务接收器只有 `record(**params)`，没有 structlog 级别的方法名

structlog 按日志方法名反射调用（`_base.py:224` 的 `getattr(self._logger, method_name)`）。若 `logger_factory` 直接返回业务对象，而该对象只有 `record()`/`audit()` 方法、没有 `info/warning/error/...`，则渲染与分发全部成功后抛：

```
AttributeError: 'BareBusinessSink' object has no attribute 'info'
```

（实测复现。）这不是参数错误而是接线错误，但常被同一批"接收器不接受调用"的现象掩盖。修复方式是加一层**级别路由适配器**（见 6.3）。注意通用 `BoundLogger.__getattr__`（`_generic.py:31-41`）甚至允许任意方法名代理——业务代码若写 `log.audit_login(...)`，structlog 会去调 `sink.audit_login(...)`，自定义方法名也必须在适配层覆盖。

### 形态 D：产物编码/类型在链变更后漂移（str ↔ bytes）

链团队把 `JSONRenderer` 的 serializer 换成 `orjson`（返回 `bytes`），或反过来；旧文本接收器（`WriteLogger`）与新适配器之间的字符串/字节约定不一致，在接收器体内抛 `TypeError: can't concat ...`（实测 #8）。这类错误的堆栈进入接收器/输出类内部（如 `_output.py:225`），与形态 A 的"绑定阶段"堆栈位置不同，是区分根因的快速线索。

### 如何一眼区分 A/B 与"真·接收器内部错误"

看异常堆栈与失败位置：

- 堆栈最浅的 structlog 帧是 `_base.py:224`，且异常是 `TypeError` 且消息含 `takes ... positional argument` / `missing ... argument` / `unexpected keyword argument` → **参数绑定失败，契约错位（形态 A/B/C）**，接收器体未执行。
- 堆栈进入接收器自己的方法体或其调用的 IO/序列化代码后才抛错 → **交付阶段/接收器体内失败**（形态 D 或下游故障）。

---

## 5. 新旧接收器对同一业务事件保持含义所需的约定

"同一个业务事件在新旧接收器间含义不变"不能靠"同一条 structlog 链、换个末端"自然达成。需要以下七项显式约定；它们共同构成一份**跨团队审计事件契约（Audit Event Contract）**。

### 5.1 规范事件模型（Canonical Event Model）——单一事实来源

在链中划定一个**契约点**：所有公共处理器（`merge_contextvars`、`add_log_level`、`TimeStamper`、脱敏、`format_exc_info`/`dict_tracebacks`、调用点注入）跑完之后、**任何接收器专属适配之前**的那个 `event_dict`，就是审计事件的规范表示。需要书面约定：

- **`event` 键的语义**：它在 structlog 里只是"第一个位置参数"的存放键（`_base.py:171-172`），在审计语境下应明确为**事件类型/动作名**（如 `audit.login`），而不是自由文本消息。新接收器的 `event_type`/`event_name`/`action` 与它的映射是契约的一部分；需要改名时可用内置 `EventRenamer(to="event_type")`（`src/structlog/processors.py:965-997`），但官方警告它应放在渲染器之前、且依赖 `event` 键的处理器要先跑完。
- **字段表**：每个字段的规范键名、类型、是否必填、取值枚举（如 `level ∈ {debug,info,warning,error,critical}`，注意 `exception` 经 `add_log_level` 映射为 `error`，`_log_levels.py:49-58`）、单位、格式（时间一律 ISO-8601 带时区，用 `TimeStamper(fmt="iso")`）、主体标识口径（`actor` 是用户名还是 `actor_id` 是主键——二者不能想当然等同）。
- **上下文字段 vs 单次字段**：`bind(service=..., env=..., request_id=...)` 产生的键会出现在**每一条**事件里（`_base.py:168` 的 `context.copy()`），契约要登记这些"隐式必填"字段，避免严格接收器把它们当意外键拒绝。
- **扩展字段策略**：允许 `**attrs`/`extra` 透传还是封闭 schema（封闭 schema 更适合审计合规，但要给链团队加字段的变更流程）。

### 5.2 适配点归属：末位处理器是"接收器适配器"，必须有明确 owner

文档的定位是：末位处理器"is the **only** processor that needs to know anything about the underlying system"（`docs/processors.md:139-140`）。在多团队结构下，这意味着：

- **共享链的公共部分**（字典级、与接收器无关）由链团队维护，产出稳定的规范 `event_dict`；
- **末位终端适配器**（决定返回 `str`/`dict`/`tuple`、做键映射与类型转换）应由**审计迁移集成方/审计平台团队**拥有和版本化，不能留在"他团队维护的共享链"末尾让两边都以为对方负责。当前事故的组织学根因就是这个适配点**没有 owner、没有契约**：链团队按旧 `PrintLogger` 约定交付字符串，接收器团队按新签名交付参数，中间的接线 `configure(...)` 无人验证。

### 5.3 三种合规适配模式（均已实测）

**模式 1（推荐）：规范字典 → 末位映射处理器返回 dict → 薄接收器按 kwargs 收。**

```python
# audit_contract.py —— 审计集成方拥有；是链与业务接收器之间唯一的适配点
from structlog.processors import add_log_level, TimeStamper, format_exc_info
from structlog.contextvars import merge_contextvars

# 业务接收器的稳定契约（由接收器团队提供，最好是带类型的 dataclass/pydantic 模型）
# class BusinessAuditReceiver:
#     def record(self, *, event_type: str, actor_id: str, action: str,
#                level: str, occurred_at: str, service: str,
#                exception: str | None = None, **attrs: object) -> None: ...

def audit_terminal_adapter(logger, method_name, event_dict):
    """末位处理器：把规范 event_dict 显式映射为 BusinessAuditReceiver.record 的关键字。
    返回 dict -> _process_event 走 dict 分支 -> sink.info(**mapped)。"""
    return {
        "event_type": event_dict["event"],          # event 键 = 事件类型
        "actor_id": event_dict["actor"],            # 字段名/口径映射，集中在此
        "action": event_dict["action"],
        "level": event_dict.get("level", method_name),
        "occurred_at": event_dict["timestamp"],     # 链上已用 ISO 格式化
        "service": event_dict.get("service", "unknown"),
        "exception": event_dict.get("exception"),  # 已由 format_exc_info/dict_tracebacks 编码
        # 其余已登记的契约扩展字段原样透传
        **{k: v for k, v in event_dict.items()
           if k not in {"event", "actor", "action", "level", "timestamp",
                        "service", "exception", "exc_info"}},
    }


class AuditSinkLogger:
    """structlog 的 WrappedLogger：把所有级别方法路由到结构化业务接收器。
    它的方法签名与末位适配器返回的键严格对应（或用 **fields 后在内部校验）。"""

    def __init__(self, receiver) -> None:
        self._receiver = receiver

    def _emit(self, **fields):
        # 在此做 schema 校验、补 event_id/幂等键、错误分类、投递/入队
        return self._receiver.record(**fields)

    info = debug = warning = error = critical = exception = _emit


structlog.configure(
    processors=[
        merge_contextvars,
        add_log_level,
        TimeStamper(fmt="iso"),
        format_exc_info,          # 必须在适配器之前把 exc_info 编码成契约内字段
        redact_pii_processor,      # 链团队维护的公共处理器（契约点之前）
        audit_terminal_adapter,   # ← 唯一感知新接收器签名的末位适配器
    ],
    logger_factory=lambda: AuditSinkLogger(business_audit_receiver),
)
```

这样第 224 行的调用形状与 `BusinessAuditReceiver.record` 的签名由同一个映射函数保证；键不匹配会在**适配器单测**里暴露，而不是在线上审计流里以 `TypeError` 出现。

**模式 2（改动最小）：保留旧文本链，在接收器侧加"文本解码 + 映射"适配器。** 适用于链团队暂时无法配合改链的过渡期（实测 #D 通过）：

```python
class TextJsonToAuditAdapter:
    """structlog -facing 入口仍遵守旧文本约定 info(message)；
    内部解析渲染产物并显式映射到结构化业务接收器。"""

    def __init__(self, business_receiver) -> None:
        self._r = business_receiver

    def info(self, message: str | bytes) -> None:
        payload = json.loads(message)          # json.loads 同时接受 str/bytes
        self._r.record(
            event_type=payload["event"],
            actor_id=payload["actor"],
            action=payload["action"],
            level=payload.get("level"),
            occurred_at=payload.get("timestamp"),
        )

    warning = error = critical = debug = exception = info
```

注意：此模式下适配器消费的是**序列化之后的产物**，只能拿到 JSON 能表达的类型（见 5.5），且映射/校验责任全部落在适配器；它是过渡方案，不是终态。

**模式 3：末位返回 tuple 显式控制 `(args, kwargs)`。** 当接收器签名是"一个位置事件名 + 若干关键字"时（实测 #6）：

```python
def tuple_terminal_adapter(logger, method_name, event_dict):
    event_name = event_dict.pop("event")
    return (event_name,), dict(event_dict)     # -> sink.info(event_name, **fields)
```

`ProcessorFormatter.wrap_for_formatter` 就是库内使用 tuple 约定的权威范例：它 `return (event_dict,), {"extra": {"_logger": logger, "_name": name}}`（`src/structlog/stdlib.py:1231-1240`），因为 stdlib `logging.Logger.info` 的调用约定是 `info(msg, *args, extra=...)` 而非 `info(**event_dict)`。这说明**不同下游有不同调用约定，末位处理器本就该按目标接收器定制**。

### 5.4 迁移期双跑与对账：从同一规范字典扇出

切换不应是"换 factory"的一步到位。推荐用一个 **fan-out 处理器**在契约点把同一 `event_dict` 同时送往新旧两路（实测可行，输出见复现 #F）：

```python
def audit_fan_out(logger, method_name, event_dict):
    canonical = dict(event_dict)                       # 契约点快照
    old_text_sink.info(render_old_text(canonical))      # 旧文本接收器路径（保留原渲染约定）
    new_audit_adapter.emit(canonical, method_name)     # 新结构化接收器路径（显式映射）
    return event_dict                                  # 返回值仍需满足被包装 logger
```

双跑期间对同一业务事件做**字段级对账**（事件类型、主体、动作、时间、结果一致；允许表示形式差异但要有映射表），对账通过率达标后再切流、下线旧接收器。这同时满足审计合规对"迁移可验证、可回退"的要求。

### 5.5 类型与序列化保真约定

如果新接收器通过解析文本/JSON 产物获取数据（模式 2 或经消息队列传 JSON），必须约定哪些业务类型允许跨边界以及如何编码：

- `JSONRenderer` 的兜底处理器 `_json_fallback_handler` 对非 JSON 原生类型依次尝试 `__structlog__()`，否则 **`repr(obj)`**（`processors.py:361-374`）。实测直接传 `datetime` 会得到不可逆的 Python repr 字符串：
  ```
  产物: {"event": "audit.login", "occurred_at": "datetime.datetime(2026, 12, 7, 16, 0, tzinfo=datetime.timezone.utc)"}
  json.loads 后类型仍是 str，不是 datetime
  ```
  因此审计字段中的时间必须在链上用 `TimeStamper(fmt="iso")` 预格式化为字符串（或自定义 serializer 提供确定性的 `default`）；异常用 `dict_tracebacks` 输出结构化栈而非 repr；自定义业务值对象实现 `__structlog__()` 或在契约层定义序列化。**"能渲染成 JSON"不等于"信息无损"**——这与"类型合法不等于接收器接受"是同一类边界误区。
- 编码约定要明确产物是 `str`（JSON 文本，配 `PrintLogger`/`WriteLogger`）还是 `bytes`（orjson 等，配 `BytesLogger` 或接受 bytes 的适配器），并把 serializer 固定在契约里；链团队更换 serializer 属于**破坏性变更**，需通知接收器方并跑契约测试。

### 5.6 级别与方法名约定

- structlog 把调用方法名作为第二个参数透传给每个处理器（`method_name`），并由 `add_log_level` 写入 `level` 键；`warn→warning`、`exception→error` 有归一化（`_log_levels.py:49-58`）。
- 业务接收器要么提供与 structlog 级别同名的方法（`info/warning/error/critical/debug/exception`，如 `PrintLogger` 用 `log = debug = info = … = msg` 一行别名，`_output.py:118-119`），要么像 `AuditSinkLogger` 那样用适配器统一路由，并在适配器内完成级别映射。
- 若服务端走 stdlib 集成（`structlog.stdlib.BoundLogger` 包 `logging.Logger` + `ProcessorFormatter`），末端约定又不同：典型末位是 `ProcessorFormatter.wrap_for_formatter` 的 tuple 返回（5.3 模式 3），由 logging handler/formatter 完成交付；此时接收器参数错误可能表现为 formatter/handler 内部错误，且 stdlib 的 `Handler.handleError` 可能吞掉异常——排查时要确认异常是直接传播还是被 logging 错误处理接管。

### 5.7 审计交付的可靠性语义

structlog 本身是**进程内、同步、无缓冲、无重试**的管道：处理器链和接收器调用都在 `log.info(...)` 调用栈内完成，除 `DropEvent` 外异常原样上抛（`_base.py:222-226`）。审计事件不能依赖"structlog 会重试"。迁移约定还应包括：

- 审计事件生成稳定 `event_id`（或用 `(event_type, actor_id, occurred_at, 幂等序号)`），接收器/下游据此幂等去重，支撑至少一次投递；
- 推荐在适配器内把事件写入**本地 Outbox/持久队列**再异步交付业务接收器，使"格式生成成功但接收器参数错误/不可用"的事件不丢、可重放；
- 明确错误分类与重试策略（见第 7 节），并为契约类确定性错误配置死信与告警，而不是无限重试。

---

## 6. 失败阶段判定与重试责任

把一次事件从业务调用到接收器落库切成三段，故障定位决定重试责任归属：

```
[阶段 F 格式生成]                [边界 B 调用绑定]            [阶段 D 交付/接收器体内]
  event_dict 组装                  _base.py:224               接收器方法体执行
  处理器链执行                      getattr(sink, method)       业务校验 / DB / HTTP / IO
  末位渲染/序列化                  (*args, **kw) 参数绑定      下游响应
  返回类型闸门 _base.py:176-191    Python 形参绑定             （可能跨进程/网络）
  ── 失败：ValueError/序列化异常    ── 失败：TypeError          ── 失败：TypeError(体内)、
     （sink 完全未被调用）            （绑定失败，函数体未执行）     网络/超时/5xx/存储异常
```

### 6.1 阶段判定与责任/重试决策表

| 维度 | 阶段 F：格式生成 | 边界 B：参数绑定（本题） | 阶段 D：接收器体内/传输 |
|---|---|---|---|
| 代码位置 | 链处理器、渲染器、`_process_event` 闸门（`_base.py:173-191`） | `_proxy_to_logger` 第 224 行的调用与 Python 绑定 | 接收器方法体及其下游（如 `_output.py:225`、DB/HTTP 客户端） |
| 典型异常（实测） | `ValueError: Last processor didn't return an appropriate value…`；`ValueError: Circular reference detected`；`LogfmtRenderer` 的 `ValueError: Invalid key`；自定义处理器异常 | `TypeError: … takes N positional argument but M were given` / `missing … argument` / `unexpected keyword argument` | `TypeError: can't concat str to bytes`（体内类型错）；`ConnectionError`、超时、下游 5xx、业务校验拒绝 |
| 事件是否到达接收器 | **否**（实测 sink 调用计数 0） | 调用已发起但**绑定失败、函数体未执行**，接收器侧无任何记录 | 是，函数体已执行；可能已部分落库/已发请求 |
| 失败性质 | 确定性（同事件+同链必现） | **确定性契约不匹配**（等价 HTTP 400） | 传输类多为瞬时；schema/类型校验类为确定性 |
| 原样重试是否有效 | 否 | **否**（实测 3 次相同调用 3 次相同 TypeError，0 记录） | 瞬时故障可能有效；确定性拒绝无效 |
| 首要责任方 | 处理器链团队 + 事件调用方（坏数据/坏处理器/末位返回违规） | **适配/接线 owner 牵头**；链团队（终端产物形状）与接收器团队（签名/schema）共担契约确认责任 | 接收器/交付适配器团队（含其依赖的中间件/下游） |
| structlog 行为 | 异常穿过 `_process_event` 抛到 `log.info` 调用方 | 异常在第 224 行抛出，同样直达调用方；structlog 不重试 | 同左；若经 stdlib handler，可能被 `handleError` 接管 |
| 正确处置 | 修链/修事件数据/修序列化器；事件由 Outbox/队列保留后重放；毒消息进 DLQ | 修终端适配器/映射/接收器签名与配置；**契约测试通过后**从持久化存储重放积压；禁止按瞬时故障退避重试 | 瞬时：指数退避 + 幂等键重试，超限进 DLQ；确定性：修适配器/校验规则后重放 |
| 审计语义影响 | 事件未进入交付管道，若调用方无持久化则丢失 | 同左：绑定失败等于未交付，接收器无状态变更 | 可能已交付/部分交付，重试需幂等防重复审计 |

### 6.2 对本次"渲染成功后参数错误"的定性

本题症状的故障点**观测在接收器（TypeError 来自接收器签名）**，但根因在 **F→B 边界的适配契约缺失**：渲染阶段只满足了 structlog 的类型闸门（第 1 层契约），没有满足接收器签名（第 2 层契约）。因此：

- 它**不是**接收器服务故障，也**不是**网络/投递故障，重试基础设施若把 `TypeError` 当作可重试错误反复投递，只会重复产生相同错误并放大日志噪音（复现中连续 3 次完全一致）。
- 重试责任的归属应这样划分：**接收器团队**负责提供准确的结构化签名与机器可判定的错误分类（参数契约错误 vs 下游瞬时错误）；**链团队**负责把末位产物的形状（`str`/`bytes`/`dict`/`tuple`、字段集、编码）作为对外契约冻结并在变更时通知；**迁移集成/审计平台 owner** 拥有两者之间的适配器与接线，对"边界调用可绑定、字段语义一致"负验收责任。在没有持久化兜底时，这个 `TypeError` 会直接抛到业务请求线程——审计事件实际丢失，所以迁移必须先补 Outbox/队列或至少在适配层捕获并落死信。

### 6.3 重试责任的一般原则（写入迁移 Runbook）

1. **先分段，再决定是否重试**：用异常堆栈是否进入接收器函数体、用边界抓包（第 8 节）确认 `(args, kwargs)`，区分 F/B/D。
2. **格式与契约类错误（F、B 以及 D 中的确定性校验/类型错误）不做原样重试**：它们是代码/契约缺陷，修复后由持久化重放；重试逻辑只针对标记为瞬时的错误。
3. **交付阶段瞬时错误由交付侧重试**：退避、抖动、最大次数、DLQ；审计事件必须带幂等键，接收器去重。
4. **重试责任随架构落点走**：若用消息队列/Outbox，重试与死信由队列基础设施和适配器负责；若接收器是进程内直接调用（本场景的 structlog 默认形态），structlog 不承担任何重试，责任在应用调用方与新增的审计交付层。
5. **迁移双跑期**：新旧两路独立失败、独立计数、独立重试；任一路的参数错误都应触发契约告警而不是静默吞掉（不要像 `DropEvent` 那样被 structlog 静默——`_proxy_to_logger` 只吞 `DropEvent`，不要误用自定义异常模拟 DropEvent 来掩盖接线错误）。

---

## 7. 排查 SOP（建议在真实事故中按序执行）

1. **抓边界调用，而不是看渲染文本**。用库自带的 `CapturingLogger`（`src/structlog/testing.py:170-196`，记录 `CapturedCall(method_name, args, kwargs)`）替换接收器跑一遍最小事件：
   ```python
   from structlog.testing import CapturingLoggerFactory
   factory = CapturingLoggerFactory()
   structlog.configure(processors=<线上同一条链>, logger_factory=factory,
                        wrapper_class=structlog.BoundLogger)  # 或线上实际 wrapper
   structlog.get_logger().info("audit.login", actor="alice", action="login")
   print(factory.logger.calls)
   # 典型输出：CapturedCall(method_name='info',
   #   args=('{"event": "audit.login", ...}',), kwargs={})   # 形态 A：一个字符串位置参
   ```
   再对真实业务接收器做同样配置但包一层 spy，或直接 `inspect.signature(AuditReceiver.info)` 比对。`args/kwargs` 与签名不匹配即定位为契约错位。
2. **打印末位处理器的真实返回类型与值**（`type(last_output)`），确认是 `str` 还是 `bytes`、是 `dict` 还是 `tuple`；注意 `JSONRenderer` 随 serializer 变化的 `str|bytes`（`processors.py:352-358`）。
3. **按第 3.1 节对应表对号入座**：根据异常原文（positional/missing/unexpected）确定是形态 A/B/C/D 中的哪一种。
4. **核对字段契约**：导出一条规范 `event_dict`（在契约点加临时处理器或用 fan-out 快照），与接收器签名/ schema 逐键比对，特别检查 `event↔event_type/event_name`、`actor↔actor_id`、`level/timestamp/service` 等内置/上下文键。
5. **验证失败阶段与调用计数**：在接收器入口加计数/日志，确认参数错误时函数体是否执行（绑定失败则计数为 0）；用循环重试验证错误是否确定性复现。
6. **落地修复**：按第 5.3 节选择模式 1（推荐）/模式 2（过渡）/模式 3；补齐第 5.1、5.5、5.7 的契约与可靠性约定。
7. **加契约测试防回归**：
   - 边界快照测试：对固定输入事件，断言 `CapturingLogger.calls[0]` 的 `args/kwargs` 能被目标接收器签名绑定（可用 `inspect.signature.bind`）并通过 schema 校验；
   - 跨团队链变更测试：链团队 CI 中跑"终端产物形状快照"，末位类型/字段集变更必须更新审计契约；
   - 双跑对账测试（5.4）与故障注入测试（渲染期异常、绑定 TypeError、接收器瞬时故障各一，验证分类与重试/DLQ 行为）。

---

## 8. 复现验证记录（本机实测摘要）

在仓库根目录以 `PYTHONPATH=src`、Python 3.12 直接加载当前源码（未安装包元数据，不影响导入与运行），用临时脚本执行 11 个对照用例，关键结果与本报告引用一致：

- 旧基线 `PrintLogger + [add_log_level, TimeStamper(iso), JSONRenderer]`：`PrintLogger.info` 收到单个 JSON `str`，正常输出。
- 同一链接结构化接收器：两种签名分别复现 `takes 1 positional argument but 2 were given` 与 `missing 2 required positional arguments`，接收器记录 0 条。
- 摘渲染器 dict 直达：严格接收器复现 `got an unexpected keyword argument 'actor'`；关键字-only 接收器复现 `missing 2 required keyword-only arguments: 'event_type' and 'actor_id'`。
- 显式 tuple 适配器、签名对齐的 dict 接收器、`TextJsonToAuditAdapter` 解析映射：均成功落库到业务接收器。
- bytes 产物 → `WriteLogger` 复现 `can't concat str to bytes`（栈顶 `_output.py:225`）；→ `BytesLogger` 成功。
- 末位返回 `int`：`ValueError` 闸门消息原文与 `_base.py:187-191` 一致，接收器调用计数 0；循环引用在 JSON 渲染期抛 `ValueError: Circular reference detected`，接收器未被调用。
- 相同 TypeError 连续 3 次重试：错误完全相同，接收器 0 记录。
- `datetime` 经默认 JSON 兜底渲染为 `repr` 字符串，`json.loads` 后类型不可逆。
- fan-out 处理器从同一规范 dict 同时生成旧文本行与新接收器调用，两路字段语义一致（映射后）。

临时复现脚本已删除，工作区仅新增本报告 `audit-sink-adaptation.md`，未改动 structlog 源码。

---

## 9. 关键代码与文档位置索引

| 主题 | 位置 |
|---|---|
| 事件字典组装、跑链、返回类型闸门、`(args, kw)` 分发 | `src/structlog/_base.py:168-191` |
| 调用接收器、只捕获 `DropEvent`、异常上抛 | `src/structlog/_base.py:222-226` |
| 通用绑定 logger 的方法代理（任意方法名） | `src/structlog/_generic.py:31-41` |
| 默认级别过滤 wrapper 与 `exception` 注入 `exc_info` | `src/structlog/_native.py:47-86, 175-241` |
| stdlib wrapper 同样汇入 `_proxy_to_logger` | `src/structlog/stdlib.py:215-289` |
| `ProcessorFormatter.wrap_for_formatter` 的 tuple 约定范例 | `src/structlog/stdlib.py:1231-1240` |
| `PrintLogger.msg(str)` / 级别别名 | `src/structlog/_output.py:110-119` |
| `WriteLogger.msg` 的 `message + "\n"`（str 契约） | `src/structlog/_output.py:220-229` |
| `BytesLogger.msg` 的 `message + b"\n"`（bytes 契约） | `src/structlog/_output.py:347-356` |
| `JSONRenderer` 返回 `str | bytes`（随 serializer） | `src/structlog/processors.py:321-358` |
| JSON 兜底：`__structlog__()` 否则 `repr()`（保真陷阱） | `src/structlog/processors.py:361-374` |
| `KeyValueRenderer` / `LogfmtRenderer` 均返回 `str` | `src/structlog/processors.py:72-199` |
| `add_log_level` 注入 `level` 与级别名归一 | `src/structlog/_log_levels.py:49-81` |
| `EventRenamer` 重命名 `event` 键 | `src/structlog/processors.py:965-997` |
| `ExceptionRenderer` / `dict_tracebacks` 异常编码 | `src/structlog/processors.py:377-467` |
| `Processor` / `ProcessorReturnValue` 类型契约；`WrappedLogger = Any` | `src/structlog/typing.py:36-74` |
| 全局配置与 `logger_factory` 装配 | `src/structlog/_config.py:205-259, 306-429` |
| 诊断抓包 `CapturingLogger` / `CapturedCall` | `src/structlog/testing.py:149-196` |
| `ReturnLogger`：接收器可接受任意 `*args/**kw` 的对照 | `src/structlog/testing.py:103-128` |
| 链语义与末位适配器三种返回约定（官方） | `docs/processors.md:29-36, 68-69, 135-159` |

---

## 10. 一句话给决策层

这次"渲染成功却报参数错误"不是 structlog 渲染能力问题，也不是新接收器本身的 bug，而是**迁移只换了接收器、没有建立"渲染产物形状 ↔ 接收器参数签名"的适配契约与跨团队所有权**。修复的核心动作是：在共享处理器链与业务接收器之间加入一个由审计集成方拥有的、显式字段映射的末位适配器（或经解析的过渡适配器），用边界抓包和契约测试证明真实调用可被接收器绑定，并把参数绑定类确定性错误与瞬时交付错误分开定责、分开重试——前者修契约后重放，后者才退避重试；审计事件的持久化与幂等由 Outbox/队列兜底，因为 structlog 本身不提供重试。
