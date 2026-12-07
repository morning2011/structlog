# 混用来源日志共用 structlog 格式化出口排查报告

- 排查对象：本仓库 structlog 源码快照（分支 `task/278`，提交 `8f13009`，CHANGELOG 显示为 `26.1.0` 之后的 Unreleased）
- 场景：业务日志（`structlog.stdlib.BoundLogger` + `LoggerFactory`）与第三方标准库日志（直接使用 `logging.getLogger(...)`）准备共用 `structlog.stdlib.ProcessorFormatter` 这一格式化出口；平台在链路上补充业务属性，并把**同一条 `LogRecord`** 发往两个接收端（两个 handler / 两个 formatter，各自独立渲染）。
- 验证方式：编写了可执行复现脚本 `mixed_logging_investigation/repro.py`（不依赖安装，`python3 mixed_logging_investigation/repro.py` 即可运行，25 项断言全部通过，完整输出见 `mixed_logging_investigation/repro_output.txt`）；并用 uv 环境运行了上游测试：`tests/test_stdlib.py` 141 项全过，全量套件 **885 passed, 37 skipped**。

## 一、结论速览（先回答三个问题）

1. **来源识别决定预处理范围**：`ProcessorFormatter.format()` 不靠 logger 名字或消息内容判断来源，而是检查 `LogRecord` 上是否带有 `wrap_for_formatter` 通过 `extra` 注入的两个私有标记 `_logger`、`_name`（`src/structlog/stdlib.py:1159-1163`）。
   - 有标记 → 判定为 **structlog 来源**（`_from_structlog=True`）：事件字典就是 structlog 配置链在**调用点已经加工完**的那个 dict 的浅拷贝；`foreign_pre_chain` **整段跳过**，只跑该出口自己的 `processors`。
   - 无标记 → 判定为 **第三方 stdlib 来源**（`_from_structlog=False`）：用 `record.getMessage()` 现建事件 dict，先跑 `foreign_pre_chain`，再跑出口 `processors`。
   - 因此"平台补充逻辑对两种来源含义一致"的正确挂载方式是：把同一套**来源中立、纯函数、幂等**的预处理链同时放在 `structlog.configure(processors=[...])`（末端必须是 `wrap_for_formatter`）和每个 `ProcessorFormatter` 的 `foreign_pre_chain` 中（官方文档也是这个模式，`docs/standard-library.md:421-454`）。挂错层（只挂一边、或在 configure 链和出口链重复挂、或业务链末端不用 `wrap_for_formatter`）就会出现漏加工或重复加工。

2. **消息插值与异常展示的阶段**：
   - **业务日志的消息插值**发生在**调用点的 structlog 链阶段（阶段 0）**，由 `PositionalArgumentsFormatter` 完成 `event_dict["event"] % positional_args`（`src/structlog/stdlib.py:795-813`）；位置参数由 `BoundLogger._proxy_to_logger` 收进 `event_dict["positional_args"]`（`src/structlog/stdlib.py:286-287`）。
   - **第三方 stdlib 日志的消息插值**发生在**每个出口的 `ProcessorFormatter.format()` 阶段（阶段 2）**，由 `record.getMessage()` 完成（`src/structlog/stdlib.py:1179-1183`，默认 `use_get_message=True`），而且**每个出口各插值一次**。
   - **异常展示**有两条独立路径：structlog 处理器 `ExceptionRenderer`/`format_exc_info`/`dict_tracebacks` 在链中把 `exc_info` 消费成 `exception` 字段（字符串或结构化 list，`src/structlog/processors.py:421-431`）——业务日志可在阶段 0 渲染、第三方日志在阶段 2 的 `foreign_pre_chain` 或出口 `processors` 渲染；另一条是 stdlib `Formatter.format` 在尾部用 `formatException` 追加原始 traceback，仅当记录副本保留 `exc_info`（即 `keep_exc_info=True`，默认 `False` 会在副本上清掉，`src/structlog/stdlib.py:1207-1209`）。

3. **记录复制不足以单独保证两个接收出口互不改变业务事件**。`ProcessorFormatter` 确实做了两层复制——`logging.makeLogRecord(record.__dict__)`（`src/structlog/stdlib.py:1157`）和 `record.msg.copy()`（`src/structlog/stdlib.py:1172`）——但两者都是**浅拷贝**：每个出口拿到独立的顶层 dict 和独立的 `LogRecord` 副本，所以处理器对**顶层键**的 `pop`/`del`/赋值不会跨出口、也不会改原始 record（上游测试 `test_other_handlers_get_original_record` 锁定了这一点，`tests/test_stdlib.py:1256-1279`）；但事件 dict 里的**嵌套可变对象**（业务子 dict、list、通过 kwarg/`extra` 传入的对象、`exc_info` 里的 traceback 对象）全部按引用共享。只要补充逻辑或出口处理器原地修改嵌套值，就会在出口之间串改并回写原始业务事件（复现场景 B2/C2 已实证）。平台若在 `ProcessorFormatter` 之外自行扇出并只做一次浅拷贝/共享同一个 dict，后果更严重（第二个出口直接 `KeyError`，场景 C1）。**要保证隔离，必须在扇出边界对每个出口做深拷贝（或让事件不可变、处理器全部返回新 dict），并把统一预处理与出口专属渲染分成两个明确阶段。**

## 二、一条记录的完整生命周期

```
调用点
  │  业务: structlog BoundLogger.info(event, *args, **kw)
  │        BoundLogger._proxy_to_logger 把位置参数塞进 event_kw["positional_args"]
  │        BoundLogger.exception 注入 exc_info=True
  ▼
阶段 0：structlog 配置链（_base.py:_process_event, src/structlog/_base.py:168-174）
  │  event_dict = self._context.copy()   # 浅拷贝绑定上下文
  │  event_dict.update(event_kw); event_dict["event"] = event
  │  依次执行 configure(processors=[...]) 中的处理器（原地修改并返回同一 dict）
  │    —— 平台补充属性、merge_contextvars、add_log_level、
  │       PositionalArgumentsFormatter（业务消息插值）、
  │       format_exc_info/dict_tracebacks（业务异常渲染）都在这一阶段
  │  末端 wrap_for_formatter 返回 ((event_dict,), {"extra": {"_logger":.., "_name":..}})
  ▼
stdlib Logger.<level>(event_dict, extra={"_logger", "_name"})
  │  stdlib 创建唯一的 LogRecord：record.msg 就是阶段 0 的 event_dict；
  │  record.args == ()；_logger/_name 进入 record.__dict__；
  │  .exception() 路径下 record.exc_info 还是真实异常三元组
  ▼
阶段 1：logging 分发 Logger.callHandlers —— 同一个 record 对象依次交给所有 handler
  │  （两个接收端 = 两个挂在同一 logger 上的 Handler，各带一个 ProcessorFormatter）
  ▼
阶段 2：每个出口各自调用 ProcessorFormatter.format(record)（stdlib.py:1148-1228）
     1. record = makeLogRecord(record.__dict__)        # 浅拷贝 LogRecord
     2. 按 _logger/_name 标记分来源分支（见第三节）
     3. 清理副本上的 exc_info/stack_info（按 keep_* 标志）
     4. 执行该出口自己的 self.processors 链（remove_processors_meta、
        出口专属变换、渲染器返回 str）
     5. record.msg = 渲染结果；super().format(record) 套用 "%(message)s"，
        必要时追加 stdlib 风格 traceback
```

第三方日志走的是同一条分发链路，但**没有阶段 0**：`logging.getLogger("vendor").info("模板 %s", arg)` 直接创建 `record.msg="模板 %s"`、`record.args=(arg,)` 的 `LogRecord`，直到阶段 2 才被 `ProcessorFormatter` 识别和加工。

## 三、来源识别怎样决定预处理范围

### 3.1 识别机制：两个标记，而不是名字或形状

`wrap_for_formatter` 是 structlog 侧链的法定末端（`src/structlog/stdlib.py:1230-1244`）：

```python
return (event_dict,), {"extra": {"_logger": logger, "_name": name}}
```

`extra` 会被 stdlib 合并进 `LogRecord.__dict__`。于是 `ProcessorFormatter.format` 开头这样判定（`src/structlog/stdlib.py:1159-1186`）：

```python
logger = getattr(record, "_logger", _SENTINEL)
meth_name = getattr(record, "_name", "__structlog_sentinel__")
if logger is not _SENTINEL and meth_name != "__structlog_sentinel__":
    # structlog 来源：record.msg 是已加工的 event_dict
    ed = cast(dict[str, Any], record.msg).copy()   # 顶层浅拷贝
    ed["_record"] = record
    ed["_from_structlog"] = True
else:
    # 第三方 stdlib 来源：现建 event_dict
    ed = {
        "event": record.getMessage() if self.use_get_message else str(record.msg),
        "_record": record,
        "_from_structlog": False,
    }
    if self.pass_foreign_args:
        ed["positional_args"] = record.args
    record.args = ()
    if record.exc_info:
        ed["exc_info"] = record.exc_info
    if record.stack_info:
        ed["stack_info"] = record.stack_info
    for proc in self.foreign_pre_chain or ():       # 仅 foreign 跑前置链
        ed = proc(logger, meth_name, ed)
```

实测（复现脚本场景 A，`repro_output.txt` 第 25-33 行）四个记录到达出口时，处理器快照里的来源标记依次为 `[True, True, False, False]`，与调用顺序（两条业务、两条第三方）完全一致。

### 3.2 两条来源的预处理范围对照

| 处理环节 | 业务日志（标记存在，`_from_structlog=True`） | 第三方 stdlib 日志（标记缺失，`_from_structlog=False`） |
|---|---|---|
| `structlog.configure` 的处理器链 | **调用点执行一次**（阶段 0），结果固化进 `record.msg` | 完全不执行 |
| `ProcessorFormatter.foreign_pre_chain` | **跳过** | 每个 formatter 调用时执行（阶段 2） |
| 每个出口的 `ProcessorFormatter.processors` | 每个出口各执行一次 | 每个出口各执行一次 |
| 消息插值 | 阶段 0 的 `PositionalArgumentsFormatter`（若配置） | 阶段 2 的 `record.getMessage()`（默认） |
| 异常入 dict | 链中 `exc_info` 键通常是 `True`/异常/三元组 | `ed["exc_info"] = record.exc_info` 真实三元组 |
| 级别名来源 | 链传入的方法名（`info`/`exception`…） | `record.levelname.lower()` |
| 调用点信息 | 由 `LoggerFactory` 的 `_FixedFindCallerLogger.findCaller` 跳过 structlog 帧后填充；或由 `CallsiteParameterAdder` 重走栈 | 直接用 `LogRecord` 的 `pathname/lineno/funcName` |

库内已有处理器就依赖这个区分做"同含义、不同取数路径"：

- `add_logger_name`：event_dict 里有 `_record` 时用 `record.name`，否则用包装 logger 的名字（`src/structlog/stdlib.py:871-882`）。
- `CallsiteParameterAdder`：对 foreign 记录直接从 `LogRecord` 属性取调用点；对 structlog 记录认为 record 上的调用点不可靠，改为自己遍历栈（`src/structlog/processors.py:940-962`，其文档明确建议该处理器要么放 configure 链、要么放 formatter 的 `processors`，不要三处重复）。

### 3.3 对平台补充逻辑的直接含义

- 平台属性如果要"两种来源含义一致"，必须保证**同一段归一化逻辑对每条记录恰好执行一次共享阶段**。官方推荐的写法是把同一组 `shared_processors` 同时用于 configure 链（再接 `wrap_for_formatter`）和 formatter 的 `foreign_pre_chain`（`docs/standard-library.md:429-454`）：业务记录在阶段 0 跑一次，第三方记录在阶段 2 的 pre-chain 跑一次，两条分支互斥，不会重复。
- 但有一个容易被忽略的不对称：**两个出口是两个独立的 `ProcessorFormatter` 实例**，`foreign_pre_chain` 会随每个出口各跑一遍；而业务链只在调用点跑一遍。复现场景 A 用一个带计数和递增时间戳的共享补充器实测（输出见 `repro_output.txt:7-20`）：

  ```text
  业务 info（JSON 出口）: enrich_call_no=1 timestamp=SEQ-0001
  业务 info（TEXT 出口快照）: enrich_call_no=1 timestamp=SEQ-0001   # 同一 dict，完全一致
  第三方 info（JSON 出口）: enrich_call_no=3 timestamp=SEQ-0003 event="vendor call svc-42"
  第三方 info（TEXT 出口）: enrich_call_no=4 timestamp=SEQ-0004 event="vendor call svc-42"
  ```

  即：**纯函数、只从上下文/record 取稳定值的补充器（`merge_contextvars`、`add_log_level`、`add_logger_name`、`ExtraAdder` 等）在两个出口得到一致结果；而含时钟、自增计数器、随机/链路 ID 或可变状态的补充逻辑放在 `foreign_pre_chain` 里，会让同一条第三方记录在两个接收端得到不同的业务属性**，且结果依赖 handler 顺序。业务记录因为阶段 0 只跑一次，两个出口天然共享同一组值（浅拷贝保留了这些标量）。
- 平台业务属性的推荐载体是 contextvars：请求中间件里 `bind_contextvars(tenant_id=..., request_id=...)`，共享链首放 `merge_contextvars`（`src/structlog/contextvars.py:82-100`，用 `setdefault` 合入）。contextvars 在同一请求上下文内对两种来源都可见，且合入的值是调用前确定的稳定值。

## 四、混用后"重复加工 / 内容不一致"的根因清单

以下每条均有复现脚本对应场景和实测输出。

### R1. 业务链末端不是 `wrap_for_formatter` → 来源误判，已渲染事件被整条出口链再加工

如果业务侧 configure 链末端是返回字符串的渲染器（如 `JSONRenderer()`），或误用 `render_to_log_kwargs` / `render_to_log_args_and_kwargs`，stdlib 记录上就没有 `_logger`/`_name` 标记（官方文档专门警告必须用 `wrap_for_formatter`，`docs/standard-library.md:376-380`）。于是 `ProcessorFormatter` 把业务记录当成 foreign：`record.getMessage()` 取到的是**第一次渲染后的字符串**，再跑 `foreign_pre_chain` 和出口 `processors`。

场景 B1 实测（`repro_output.txt:42`），业务侧 `processors=[add_log_level, JSONRenderer()]`、出口又是 `JSONRenderer()`，最终输出：

```json
{"event": "{\"x\": 1, \"event\": \"hello\", \"level\": \"info\"}",
 "_record": "<LogRecord: biz.double, 20, ... \"{\\\"x\\\": 1, ...}\">",
 "_from_structlog": false}
```

第一层 JSON 被当成 `event` 再 JSON 序列化（JSON-in-JSON 双重转义），且因为出口链没有 `remove_processors_meta`，`_record`/`_from_structlog` 也泄漏进输出。同类症状还有：时间戳/级别被加两次、ConsoleRenderer 把 JSON 字符串当普通事件再次排版。

### R2. 同一段补充逻辑在 configure 链、`foreign_pre_chain`、出口 `processors` 多处挂载 → 重复加工

处理器契约是"接收 event_dict、返回 event_dict、**通常原地修改**"（`src/structlog/_base.py:173-174`），链上每出现一次就执行一次。常见错误挂载：

- 平台补充器既放进 `structlog.configure` 链，又放进每个 formatter 的 `processors`（"所有记录都过一遍出口链"）——业务记录因此在阶段 0 加工一次、每个出口阶段 2 再加工一次；
- 把同一个有状态补充器实例同时放进两个 formatter 的 `foreign_pre_chain`——第三方记录每个出口各加工一次（见 R3）；
- 补充逻辑不是幂等的（向 list 追加标记、计数、给字符串加前缀、基于已有字段派生），重复执行后字段值累积/翻倍。

场景 B2 用一个向 `steps` 列表追加标签的处理器模拟"补充逻辑多层挂载"，链路为 configure 链 `[StepAdder("structlog-chain"), wrap]`，JSON 出口链 `[StepAdder("json-exit"), TagAppender("json"), remove_meta, JSON]`，TEXT 出口链 `[StepAdder("text-exit"), TagAppender("text"), remove_meta, Console]`。实测（`repro_output.txt:52-58`）：

```text
JSON 出口: {"tags": ["seed-tag", "json"], "event": "do-it",
            "steps": ["structlog-chain", "json-exit"], ...}
TEXT 出口: do-it ... steps=['structlog-chain', 'json-exit', 'text-exit']
                      tags=['seed-tag', 'json', 'text']
原始 record.msg 最终: steps = ['structlog-chain', 'json-exit', 'text-exit']
调用方传入的 tags 列表: ['seed-tag', 'json', 'text']
```

同一条业务事件被三个阶段各追加一次加工标记，两个出口看到的 `steps` 长度都不同——这就是"重复加工 + 内容不一致"的直接形态。注意顶层键仍然隔离（JSON 出口的 `seen_json-exit` 不会出现在 TEXT 出口，断言 B2 第 4 项通过），说明问题不在"复制失效"，而在**挂载层次和可变状态**。

### R3. `foreign_pre_chain` 按出口重跑 → 第三方来源在两个接收端属性不一致

如 3.3 的 A9 所示：两个 formatter 各自执行自己的 `foreign_pre_chain`（即便共享同一个 list/处理器实例），第三方记录的预处理被执行 N 次（N=出口数）。纯处理器结果稳定；但时间戳（`TimeStamper` 每次调用 `datetime.now()`，`src/structlog/processors.py:543-578`）、自增序号、随机 trace id、调用外部服务的补充器会产生**出口间不同的值**，且结果随 handler 执行顺序变化。业务记录没有这个问题，因为它的共享链在调用点只跑一次——这会让团队误以为"同一套逻辑对两种来源一致"已经成立，实际上只对业务来源成立。

修法方向：让共享预处理只依赖记录本身的稳定数据（时间戳可改用 `LogRecord.created` 派生，它在记录创建时固定、两个出口读到同一个值），或把一次性生成的业务属性放到请求上下文/调用前绑定；出口自己的时间戳/追踪字段应放在各出口链里作为**出口元数据**，而不是假装是事件的共享业务属性。

### R4. 浅拷贝边界内的嵌套可变对象被出口互相改写（核心隔离缺陷）

`ProcessorFormatter.format` 的复制是：

```python
record = logging.makeLogRecord(record.__dict__)   # stdlib.py:1157 —— 新 LogRecord，__dict__.update 浅拷贝
...
ed = cast(dict[str, Any], record.msg).copy()     # stdlib.py:1172 —— 新顶层 dict，值仍是原引用
```

代码注释明确说 `.copy()` 是因为"同一条记录可能被多个 logging formatter 处理"（`src/structlog/stdlib.py:1169-1171`），但这个复制只覆盖顶层。场景 B2 证明：事件 dict 里的 `steps` 列表和调用方作为 `tags=` 传入的 list 都是共享引用，JSON 出口的处理器 `append` 后，TEXT 出口（以及最终的原始 `record.msg`、调用方对象）都能看到追加结果。由于 `callHandlers` 是同步顺序执行、每个 handler 内立即格式化，**先执行的出口按当时状态渲染，后执行的出口会把前一个出口的原地修改带进自己的输出**，接收端拿到的同一条事件内容不同且不可复现顺序。

场景 C 进一步模拟平台在 logging 体系外自行把记录扇出到两个接收端的三种复制方式（`repro_output.txt:69-78`）：

- **C1 两个流水线共用同一个浅拷贝 dict**：第一个出口的 `remove_processors_meta` 删掉 `_record` 后，第二个出口再删 → `KeyError: '_record'`（`remove_processors_meta` 是硬 `del`，`src/structlog/stdlib.py:1258-1259`）。任何 `pop` 型处理器（`ExceptionRenderer` 弹 `exc_info`、`PositionalArgumentsFormatter` 弹 `positional_args`）都有同类问题。
- **C2 每个出口各自 `ed.copy()`（仍是浅拷贝）**：顶层互不影响，但嵌套 `biz.items` 共享——出口 1 得到 `['book', 'item-by-exit1']`，出口 2 得到 `['book', 'item-by-exit1', 'item-by-exit2']`，连原始事件的嵌套对象也被改成长度 3。
- **C3 每个出口 `copy.deepcopy(event)`**：出口 1 得到 `['book', 'item-by-exit1']`、出口 2 得到 `['book', 'item-by-exit2']`、原始事件保持 `['book']`，完全隔离。

此外还有两条复制边界之外的串改路径：

- 同一原始 `LogRecord` 会传给所有 handler；`ProcessorFormatter` 只改自己的副本（上游测试 `test_other_handlers_get_original_record` 验证后续 handler 拿到的 `record.msg` 仍是 `"meh"`），但**普通 `logging.Formatter` 或自研 Filter/Formatter 会直接在原始 record 上写 `record.message`、`record.asctime`、缓存 `record.exc_text`**（见标准库 `Formatter.format` 源码：`record.message = record.getMessage()`、`if not record.exc_text: record.exc_text = ...`）。若两个接收端中一个用裸 stdlib formatter、另一个用 `ProcessorFormatter`，异常文本缓存等状态可能互相可见。
- 异步/队列扇出（记录被放入队列、另起线程格式化）时，共享可变对象的修改还会引入竞态。

### R5. 消息插值阶段错配 → 双重插值报错或参数泄漏

- 第三方记录默认已在 `format()` 里经 `record.getMessage()` 完成 `%` 插值（阶段 2）。此时若又设 `pass_foreign_args=True`（把原始 `record.args` 复制成 `ed["positional_args"]`，`src/structlog/stdlib.py:1188-1189`）并在链中放 `PositionalArgumentsFormatter`，同一个消息会被 `%` 两次。场景 D2 直接复现：

  ```text
  reproduced: TypeError: not all arguments converted during string formatting
  ```

  （`"hi bob" % ("bob",)`——模板里已没有占位符。）
- 反过来，业务日志若 configure 链里**没有** `PositionalArgumentsFormatter`，而 `BoundLogger` 已把位置参数收进 `positional_args`（`src/structlog/stdlib.py:286-287`），stdlib 侧 `record.args=()` 不会做任何插值；`positional_args` 键会留在事件 dict 里并可能被渲染进输出，除非出口链里补一个 `PositionalArgumentsFormatter`（它在阶段 2 对顶层副本操作，每个出口可独立决定）。
- `use_get_message=False` 时第三方消息保持 `str(record.msg)` 原始模板（上游测试 `test_use_get_message_false`，`tests/test_stdlib.py:1493-1519`），此时若要插值必须由链上的 `PositionalArgumentsFormatter` 配合 `pass_foreign_args=True` 完成，且只应插值一次。
- `ProcessorFormatter` 在 foreign 分支把副本的 `record.args` 清空（`src/structlog/stdlib.py:1191`）是必要防护：否则尾部 `super().format()` 里的 `record.getMessage()` 会拿已变成 dict/渲染字符串的 `record.msg` 再做一次 `%`，触发 `TypeError`（上游测试 `test_clears_args`，`tests/test_stdlib.py:1112-1126`）。

### R6. 异常展示阶段错配 → 重复 traceback，或两个出口异常表示被迫一致

- **重复展示**：链里已经用 `format_exc_info`/`ExceptionRenderer` 把异常渲染进 `exception` 字段，同时 formatter 设 `keep_exc_info=True`（或下游还有普通 stdlib formatter），副本上的 `record.exc_info` 没被清掉，`Formatter.format` 会再追加一段完整 traceback。场景 D4 实测同一条输出里 `Traceback (most recent call last):` 出现两次——一次在 JSON 的 `exception` 字符串内（`\n` 转义），一次是 stdlib 追加的裸 traceback（`repro_output.txt:114-118`）。默认 `keep_exc_info=False` 时 `ProcessorFormatter` 会在跑链前把副本的 `exc_info`/`exc_text` 置空（`src/structlog/stdlib.py:1207-1209`），只保留链内渲染的那一份（上游参数化测试 `test_formatter_unsets_exc_info` 覆盖 keep 两种取值，`tests/test_stdlib.py:1282-1317`）。
- **表示不一致/不可独立**：异常渲染放在共享的 configure 链 + `foreign_pre_chain`（如场景 A 的 `shared` 链）时，两个出口拿到的是**同一个 `exception` 值**（都是文本串或都是结构化 list），满足"含义一致"，但各出口无法按接收端需要选择格式。若团队希望 JSON 接收端要结构化栈、文本接收端要可读 traceback，就不应在共享阶段渲染异常，而应把 `dict_tracebacks` / `format_exc_info` 分别放进**每个出口自己的 `processors`**。场景 D3 验证了两种来源都能在各自出口独立渲染（`repro_output.txt:91-104`）：JSON 出口的 `exception` 是帧字典 list（`exc_type/exc_value/frames/...`），TEXT 出口输出完整 `Traceback ... RuntimeError: biz-failure`。
- 一个容易踩的细节：业务 `logger.exception()` 时事件 dict 里的 `exc_info` 往往是布尔 `True`（`BoundLogger.exception` 的 `kw.setdefault("exc_info", True)`，`src/structlog/stdlib.py:260`；上游 `test_logrecord_exc_info` 断言 `structlog_record.msg["exc_info"] is True`，`tests/test_stdlib.py:1486`），同时 stdlib 创建的 record 上还有真实三元组。链上的 `ExceptionRenderer` 对 `True` 会调用 `sys.exc_info()` 补取（`src/structlog/processors.py:631-635`）；这之所以有效，是因为 handler 格式化同步发生在 `except` 块内的调用栈中。异步 `aexception` 路径会显式捕获 `sys.exc_info()` 再下发（`src/structlog/stdlib.py:532-533`），自定义异步/队列扇出时要注意把异常三元组随事件带走，不能依赖格式化时的 `sys.exc_info()`。
- 另外，`ProcessorFormatter` 本身**不会自动渲染异常**：它只把 `record.exc_info` 搬进 `ed["exc_info"]`。若 configure 链和 `foreign_pre_chain`/出口链都没有异常处理器、又用默认 `keep_exc_info=False`，stdlib 的兜底追加会被关闭，而链中无人把三元组格式化成 traceback——实测输出只剩 `"exc_info": ["<class 'RuntimeError'>", "RuntimeError('...')", "<traceback object at ...>"]` 这样的 repr 数组（异常类型和消息尚可辨认，但没有栈帧文本）。混用改造时必须为两种来源都显式安排唯一的异常渲染阶段。

## 五、消息插值与异常展示的阶段归属（汇总）

| 关注点 | 业务日志（structlog） | 第三方 stdlib 日志 | 完成阶段 |
|---|---|---|---|
| 位置参数捕获 | `BoundLogger._proxy_to_logger` 写入 `event_dict["positional_args"]`（`stdlib.py:286`） | stdlib `LogRecord.args` 原生保存 | 调用点（阶段 0 之前） |
| 消息 `%` 插值 | `PositionalArgumentsFormatter` 对 `event` 做 `%` 并默认删除 `positional_args`（`stdlib.py:808-811`）；未配置则可由出口链中的同名处理器在阶段 2 处理 | `ProcessorFormatter.format` 调 `record.getMessage()`（`stdlib.py:1180`），`str(msg) % args`；`use_get_message=False` 可关闭 | 业务：阶段 0（或出口阶段 2）；第三方：**阶段 2，每出口一次** |
| 异常数据来源 | `exc_info=True`/异常/三元组在 event_dict；record 上另有真实三元组（`.exception()`） | `record.exc_info` 三元组拷入 `ed["exc_info"]`（`stdlib.py:1194-1195`） | 记录创建时 |
| 异常→文本/结构 | `format_exc_info`（文本串）或 `dict_tracebacks`（帧 list）等 `ExceptionRenderer`（`processors.py:421-467`） | 同左，挂载在 `foreign_pre_chain` 或出口 `processors` | 阶段 0（仅业务，若在 configure 链）或**阶段 2（每出口链，按挂载位置决定次数）** |
| stdlib 兜底追加 traceback | 同左：`super().format(record)` 对副本执行 `Formatter.format` | 同左 | 阶段 2 尾部，仅 `keep_exc_info=True` 时 |
| 时间戳/级别/logger 名/平台属性 | configure 链一次 | `foreign_pre_chain` 每出口一次（或出口 `processors` 每出口一次） | 阶段 0 / 阶段 2 |
| 最终渲染为字符串 | 出口链最后一个处理器必须返回 `str`（否则 RuntimeWarning 并强转，`stdlib.py:1216-1224`），随后 `Formatter.format` 套 `%(message)s` | 同左 | 阶段 2 末端 |

## 六、记录复制是否足以保证两个接收出口互不改变业务事件？

**判断：不足以（在平台只做"记录复制"而不界定复制深度和加工阶段的前提下）。** 分层说明：

1. **stock `ProcessorFormatter` 的复制对"顶层事件字典"是充分的。** 每个出口拿到独立的 `ed = record.msg.copy()` 和独立的 record 副本；链中处理器对顶层键的增删改（`remove_processors_meta` 删 `_record`/`_from_structlog`、`ExceptionRenderer` 弹 `exc_info`、`PositionalArgumentsFormatter` 弹 `positional_args`、各补充器赋值）只影响本出口。上游 `test_other_handlers_get_original_record`（`tests/test_stdlib.py:1256`）证明 ProcessorFormatter 不会改写传给后续 handler 的原始 record；本报告场景 A 中 spy handler 检查原始 `record.msg` 也确认业务事件 dict 的共享标量值在所有出口后保持阶段 0 的结果。
2. **浅拷贝不隔离嵌套数据图。** `makeLogRecord(record.__dict__)` 和 `dict.copy()` 都只复制一层；事件中所有可变容器/对象（平台业务子对象、`extra` 传入的 list/dict、上下文里的可变值、异常 traceback 帧对象）在两个出口、原始记录、调用方之间共享引用。场景 B2/C2 实证：一个出口的原地 `append/update` 会改变另一出口将要渲染的内容，并回写原始业务对象；同步顺序分发使输出依赖 handler 顺序。这正是"复制了记录还是互相改变业务事件"的原因。
3. **平台自行扇出时常见的两种复制都不够**：`copy.copy(record)` / `dict(event)` 仍是浅拷贝（同第 2 点）；只复制一次然后把同一 dict 传给两条流水线，则 `del/pop` 型处理器会让第二个出口崩溃或丢字段（C1）。
4. **要达成"多个接收出口不会互相改变业务事件"，需要同时满足**：
   - 扇出边界对每个出口提供**独立的事件数据图**：`copy.deepcopy`（事件为纯数据时最稳妥）或 JSON/msgpack 序列化往返；若事件含不可序列化对象，则用自定义深拷贝或改为传递不可变快照；
   - 处理器遵循**不修改入参**的契约（补充/变换返回新 dict，或只对本出口私有副本操作），尤其禁止原地修改嵌套值；
   - 统一预处理（来源归一化 + 平台属性）在扇出**之前**完成一次，产出稳定的规范化事件；两个出口的链只做各自的格式化（含各自的异常表示），不再承担共享补充；
   - 对共享 `LogRecord` 的其他 handler/Filter/Formatter 同样约束：任何可能改写 record 的自定义组件都应先复制，或在所有格式化之前由单一规范化阶段处理；
   - 异步/队列交付时，复制发生在入队时刻（而不是消费时刻），避免后续上下文变化和竞态。

一句话：**structlog 内置的浅复制解决的是"两个 formatter 不要互相删顶层键、不要污染原始 LogRecord"；它没有、也不可能替平台解决"业务事件嵌套对象的跨出口别名共享"。隔离保证来自扇出边界的深拷贝/不可变契约 + 加工阶段的正确分层，而不是"把记录 copy 一下"这个动作本身。**

## 七、建议的目标配置（按本报告结论落地）

```python
import logging
import structlog
from structlog.contextvars import bind_contextvars, merge_contextvars
from structlog.dev import ConsoleRenderer
from structlog.processors import JSONRenderer, add_log_level, format_exc_info
from structlog.stdlib import (
    BoundLogger, LoggerFactory, PositionalArgumentsFormatter,
    ProcessorFormatter, add_logger_name,
)

# ① 平台业务属性：请求入口绑定 contextvars，两种来源都能通过 merge_contextvars 合入
#    bind_contextvars(tenant_id=..., request_id=...)

# ② 来源中立的共享预处理链：必须纯、幂等、只取稳定值；
#    不要放时钟/计数器/随机 ID 等"每跑一次就变"的东西
shared_pre = [
    merge_contextvars,            # 平台属性（tenant_id 等），setdefault 合入
    platform_enricher,            # 自定义补充器：只做顶层赋值，禁止原地改嵌套对象
    add_log_level,
    add_logger_name,
    PositionalArgumentsFormatter(),   # 仅消费业务日志的 positional_args
    format_exc_info,              # 统一异常表示（若两出口要不同异常格式，删掉此行，
                                  # 改到各出口 processors 中分别放 dict_tracebacks / format_exc_info）
]

structlog.configure(
    processors=[*shared_pre, ProcessorFormatter.wrap_for_formatter],  # 末端必须是 wrap
    logger_factory=LoggerFactory(),
    wrapper_class=BoundLogger,
    cache_logger_on_first_use=True,
)

# ③ 两个接收端：各自独立 formatter，链中只放出口专属逻辑 + 渲染
json_formatter = ProcessorFormatter(
    foreign_pre_chain=shared_pre,          # 第三方来源走同一套归一化（每出口各跑一次，
                                           # 故 shared_pre 必须纯且值稳定）
    processors=[
        ProcessorFormatter.remove_processors_meta,
        # 可选：出口专属异常渲染，如 structlog.processors.dict_tracebacks
        JSONRenderer(),
    ],
    keep_exc_info=False,                   # 默认；避免 stdlib 追加与链内 exception 重复
)
text_formatter = ProcessorFormatter(
    foreign_pre_chain=shared_pre,
    processors=[
        ProcessorFormatter.remove_processors_meta,
        ConsoleRenderer(colors=False),
    ],
    keep_exc_info=False,
)

h_json = logging.StreamHandler(json_stream)
h_json.setFormatter(json_formatter)
h_text = logging.StreamHandler(text_stream)
h_text.setFormatter(text_formatter)
root = logging.getLogger()
root.setLevel(logging.INFO)
root.addHandler(h_json)   # 同一 record 依次分发
root.addHandler(h_text)
```

若平台不是通过 logging handler 树扇出、而是自己把事件发给两个接收端（消息队列/双写客户端），则在扇出点：

```python
for sink in sinks:
    event_copy = copy.deepcopy(normalized_event_dict)  # 每个出口独立数据图
    sink.emit(event_copy)                              # sink 内部再跑自己的渲染链
```

并建议补三类回归测试（复现脚本已给出可直接迁移的断言）：

1. **来源/范围测试**：两种来源各发一条，用 recorder 快照断言 `_from_structlog` 序列、共享字段在两出口一致；
2. **隔离测试**：事件中放哨兵嵌套对象（`tags=["seed"]`、`biz={"items": [...]}`），两出口链含原地修改处理器，分发后断言原始对象与各出口渲染结果符合深拷贝语义（参考 `repro.py` 场景 B2/C2/C3）；
3. **阶段测试**：带 `%` 参数和异常的两种来源各一条，断言消息只插值一次、traceback 只出现一份、两个出口的异常表示分别符合预期（参考场景 D2/D3/D4）。

## 八、附：关键代码位置索引

| 主题 | 位置 |
|---|---|
| `ProcessorFormatter.format` 全流程、来源分支、两层复制 | `src/structlog/stdlib.py:1148-1228` |
| 标记注入 `wrap_for_formatter` | `src/structlog/stdlib.py:1230-1244` |
| 元数据清理 `remove_processors_meta` | `src/structlog/stdlib.py:1246-1261` |
| 业务位置参数收集 / 插值 | `src/structlog/stdlib.py:272-289`、`src/structlog/stdlib.py:770-813` |
| `BoundLogger.exception` 注入 `exc_info=True` | `src/structlog/stdlib.py:253-261` |
| 事件 dict 构建与配置链执行 | `src/structlog/_base.py:123-191`（浅拷贝在 `:168`） |
| 异常渲染器与 `exc_info` 归因 | `src/structlog/processors.py:377-467`、`:614-637` |
| contextvars 业务属性合并 | `src/structlog/contextvars.py:82-100` |
| 调用点感知处理器的来源分支 | `src/structlog/processors.py:940-962` |
| 官方双 formatter（plain/colored）配置范例 | `docs/standard-library.md:466-577` |
| 官方"shared chain 与 foreign_pre_chain 应对齐"说明 | `docs/standard-library.md:421-454` |
| 多 formatter 不改原始 record 的上游测试 | `tests/test_stdlib.py:1256-1279` |
| 清 args 防双重格式化 | `tests/test_stdlib.py:1112-1126` |
| 两来源 `exc_info` 一致性 | `tests/test_stdlib.py:1441-1491` |
| `keep_exc_info` 重复 traceback 参数化测试 | `tests/test_stdlib.py:1282-1345` |
| 本报告的可执行复现与断言 | `mixed_logging_investigation/repro.py`、`mixed_logging_investigation/repro_output.txt` |
