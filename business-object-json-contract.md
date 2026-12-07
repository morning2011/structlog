# 业务对象 JSON 序列化契约诊断

## 结论摘要

这次接入改变已有事件内容，不是业务对象本身变了，而是渲染链路上**唯一负责调用 `__structlog__` 的那个兜底函数被替换掉了**。

`structlog.processors.JSONRenderer` 通过 `dumps_kw.setdefault("default", _json_fallback_handler)` 安装默认兜底（`src/structlog/processors.py:348`）。`setdefault` 只在 `default` **不存在**时才生效。平台新增的“通用 JSON 序列化回调”会以 `default=` 的形式传进来，于是：

- `_json_fallback_handler` 被整个移除；
- 对象自己的 `__structlog__` 从此不再被调用；
- `json.dumps` 把所有编码器不认识的对象都交给新回调，**已有业务对象也在其中**。

文档其实早已写明这一后果：

> If you choose to pass a *default* parameter as part of *dumps_kw*, support for `__structlog__` is disabled.
> —— `docs/api.rst:183`

所以，“输出成功”与“保留业务含义”**不等价**。两种输出都能序列化成合法 JSON、都不会抛异常，但内容结构已经不同；而对象表示生成失败时，失败会随调用路径不同，变成“请求抛异常”或“审计记录静默丢失”。

---

## 1. 机制：为什么加一个通用回调就会改写已有事件

### 关键代码路径

```python
# src/structlog/processors.py:343-350
def __init__(self, serializer=json.dumps, **dumps_kw):
    dumps_kw.setdefault("default", _json_fallback_handler)
    self._dumps_kw = dumps_kw
    self._dumps = serializer
```

```python
# src/structlog/processors.py:361-374
def _json_fallback_handler(obj):
    ...
    try:
        return obj.__structlog__()
    except AttributeError:
        return repr(obj)
```

`json.dumps(..., default=cb)` 的 `default` 是**单一全局钩子**：编码器遇到任何无法原生编码的对象，就调用它。它没有“只处理某类对象”的能力，等价于“所有未知对象的总入口”。

平台若要“处理新类型”，最自然的写法就是：

```python
JSONRenderer(default=generic_json_callback)
# 或 JSONRenderer(serializer=..., default=generic_json_callback)
```

这恰好命中 `setdefault` 的“已存在则保留传入值”分支，结果 `_json_fallback_handler` 根本没被安装。**`__structlog__` 没有被“改写”，而是整条调用路径被绕过了。**

复现（本项目源码实测）：

```text
旧（默认兜底）：{"subject": {"amount_cents": 1999, "order_id": 42}}
新（通用回调）：{"subject": "Order(42, 1999)"}
```

或回调返回 `vars(obj)` 时：

```text
新：{"subject": {"amount": 1999, "id": 42}}
```

接收方“仍依赖原有 JSON 结构”时，键名、类型、层级全变了。

### 注意：新回调的“作用域”是假的

即使平台声称“回调只管新类型”，`json.dumps` 仍会对**每一个**未知对象调用它，包括：

- 带 `__structlog__` 的已有业务对象；
- 只有 `repr()` 的旧对象；
- `__structlog__` 返回结构里再次嵌套的对象（递归编码时仍会走新回调）。

除非新回调自己显式先查 `__structlog__`（也就是重新实现旧的调度逻辑），否则它无法区分“新类型”与“旧业务对象”。

---

## 2. 对象自己的表示与通用回调如何分工

现状（也是原本设计）：

| 角色 | 位置 | 职责 |
| --- | --- | --- |
| 通用兜底/调度器 | `_json_fallback_handler`（`processors.py:361`） | 对所有未知对象的总入口；先尝试对象表示，再退化到 `repr()` |
| 对象自己的结构化表示 | 对象的 `__structlog__()` 方法 | 类型自己声明“我该如何被 JSON 化”；返回 JSON 可递归编码的结构（dict/list/str/数字） |
| `ThreadLocalDictWrapper` 特例 | `_json_fallback_handler` 开头 | 把线程本地字典还原成普通 `dict` |

也就是说，**二者不是并列的两个“处理器”，而是“调度器 → 专用处理器”的层次关系**：

```text
json 编码器遇到未知对象
        │
        ▼
default 钩子（_json_fallback_handler，通用）
        ├─ ThreadLocalDictWrapper → dict
        ├─ obj.__structlog__()   → 对象自己的结构化表示（专用）
        └─ 否则 repr(obj)        → 字符串退化
```

这次接入把“调度器”换成了“另一套通用逻辑”，于是专用分支（`__structlog__`）整体消失。正确做法应是**保留调度器，把新类型处理挂在它下面**，例如：

```python
def compatible_default(obj):
    meth = getattr(obj, "__structlog__", None)
    if callable(meth):
        return meth()            # 业务对象自己的表示优先
    return generic_json_callback(obj)  # 仅处理其余新类型
```

（实测该组合对带 `__structlog__` 的对象输出与旧版完全一致。）

---

## 3. “输出成功” 与 “保留业务含义” 是否等价

**不等价。**

- 两者都能产出合法 JSON、都不报错、都能被 `json.loads` 解析；如果只看“日志行是否写成功”，接入是“成功”的。
- 但业务含义由**结构契约**承载：键名（`order_id` vs `id`）、数值类型与单位（`amount_cents` vs `amount`）、嵌套层级（对象 vs 字符串）、数组 vs 对象，这些都是接收方解析依赖的内容。
- 通用回调返回字符串时，`json.dumps` **立即停止递归**，对象的内部结构永远不会展开；返回 dict 时又可能改写键名/层级。两种情况都“成功”，但语义都不同。
- 因此“渲染成功”只是传输层成功，**不是契约等价**。把“没有抛异常”当作兼容性证据，正是这次接入误导人的地方。

实测对比（同一事件、同一对象）：

```text
OLD: {"detail":{"action":"create","order":{"amount_cents":1999,"order_id":42}},
      "event":"audit.order","subject":{"amount_cents":1999,"order_id":42}}
NEW: {"detail":{"action":"create","order":{"amount":1999,"id":42}},
      "event":"audit.order","subject":{"amount":1999,"id":42}}
same? False
```

---

## 4. 业务对象生成表示失败时，对请求的影响

`__structlog__` 抛异常会中断**整条 `json.dumps`**（不是丢弃单个字段），随后影响取决于调用路径：

### 4.1 纯 structlog 链路：异常冒到调用点，请求失败

`_proxy_to_logger` 只用 `try` 捕获 `DropEvent`（`src/structlog/_base.py:222-226`），处理器链中的其他异常直接向外抛。实测：

```text
plain raised: RuntimeError boom
buffer: ''            # 整条记录未写出
```

异步方法（`ainfo` 等）经 `run_in_executor` 回传异常，同样抛给 `await` 的调用方。结论：**审计语句会让业务请求本身抛出异常**（通常发生在请求处理末尾，可能导致请求 500 或事务回滚）。

### 4.2 stdlib / `ProcessorFormatter` 链路：记录被静默丢弃

处理器运行在 `logging.Formatter.format` 内部（`src/structlog/stdlib.py:1213-1226`）；异常由 `logging.Handler.emit` → `handleError` 吞掉。在 `logging.raiseExceptions` 为默认 `True` 时，向 stderr 打一段 `--- Logging error ---` 回溯，但**这条记录本身不会输出**。实测：

```text
caller: returned normally          # 请求不受影响
handler stream: ''                 # 该记录完全没有输出
```

也就是说，**审计记录消失，但请求照常成功**——比抛异常更危险，因为兼容性问题被掩盖成“查不到日志”。

### 4.3 `AttributeError` 的特殊陷阱

`_json_fallback_handler` 只用 `except AttributeError` 判定“没有 `__structlog__`”。如果 `__structlog__` **内部**因为缺少属性抛出 `AttributeError`（而非方法不存在），会被误判成“不支持表示”，静默退化为 `repr()`：

```text
{"o": "BadAttr()"}     # 没有报错，但结构化表示悄悄退化为字符串
```

### 4.4 新通用回调自身失败时

同一机制：回调抛异常 → 整个 dump 失败（纯 structlog 抛给请求，stdlib 静默丢记录）；回调返回不可 JSON 化的对象 → 触发下一轮兜底/再次失败。换掉旧兜底并不能改善失败行为，反而把原有“对象表示失败 → `repr()` 兜底”的降级路径也一并去掉。

---

## 5. 为什么不能用“把所有对象转成字符串”来掩盖兼容变化

- 字符串化会让契约从“结构化字段”退化为“不透明文本”。先前 `{"order_id": 42, "amount_cents": 1999}` 是可查询、可聚合、可做 schema 校验的 JSON；字符串化后接收方无法按字段消费。
- 它会把“结构变了”这件事从“测试/联调可见的差异”变成“消费端静默解析失败或字段缺失”，相当于**用兼容性破坏换来一个不报错的假象**。
- 若只是为了让新回调“不炸”，正确做法是让新回调**委托**给旧逻辑（先 `__structlog__`），而不是把对象压成字符串。
- 若确实需要处理某些根本上不可结构化的新类型，也应只对**这些类型**做字符串化，并在监控/日志中显式标记，而不能作为全局默认。

---

## 6. 建议（保持接收方契约）

1. **不要用 `default=` 覆盖旧兜底**。把新类型处理实现为“组合”而不是“替换”：
   ```python
   def default(obj):
       meth = getattr(obj, "__structlog__", None)
       if callable(meth):
           return meth()
       return generic_json_callback(obj)
   ```
2. 或在 `generic_json_callback` 内先调用 `_json_fallback_handler` / 复用其逻辑，保证已有 `__structlog__` 优先。
3. 若必须传自定义 `default`，应在启动时对**已有事件样本**做结构快照回归（键名、类型、嵌套），而不是只断言“能 dumps 成功”。
4. 将 `__structlog__` 内的失败与“方法不存在”区分开：只捕获 `AttributeError` 可能会吞掉真实缺陷；可考虑仅当属性确实不存在时才降级。
5. 明确记录：本次变更在**标题为“成功”**的同时改变了输出契约；接收方依赖原结构，属于不兼容变更，应按不兼容变更评审/发布。

---

## 附录：验证环境

- 源码：`/srv/fb2/morning2011/0269-structlog-6-c7e82bc3`，分支 `task/269`，提交 `8f13009`
- Python 3.12.3，`PYTHONPATH=src` 直接调用 `structlog.processors.JSONRenderer`
- 关键代码引用：
  - `src/structlog/processors.py:348` — `dumps_kw.setdefault("default", _json_fallback_handler)`
  - `src/structlog/processors.py:361-374` — `_json_fallback_handler`（`__structlog__` → `repr()`）
  - `docs/api.rst:183` — 显式说明传入 `default` 会禁用 `__structlog__`
  - `src/structlog/_base.py:168-191` — 处理器链无异常兜底
  - `src/structlog/_base.py:222-226` — 仅捕获 `DropEvent`
  - `src/structlog/stdlib.py:1213-1226` — 处理器运行于 `Formatter.format` 内，异常经 `logging` 吞掉
