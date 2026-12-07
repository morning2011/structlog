# 惰性代理与首次使用缓存能否兑现"配置切换后所有新请求采用同一约定"

> 结论先行：**惰性代理能兑现"每次物化时取当前配置"，首次使用缓存恰好相反——它把物化时刻锁成永久代次。两者组合既不能保证"新请求一致"，也不能保证"旧对象保留旧约定"；只能保证"旧对象不被后续 `configure()` 改掉"。要在同一服务内明确划分配置代次，必须由接入方显式持有"代次快照 + 代次号"，不能依赖 `structlog` 的全局可变状态。**

本文基于当前仓库源码（`src/structlog/_config.py`、`_base.py`、`stdlib.py`、`testing.py`），并在本仓库源码树上做了可复现实测，结果见文末附录。

---

## 一、两个机制到底做了什么

### 1.1 `get_logger()` 返回的不是 logger，是代理

`structlog.get_logger()` → `wrap_logger(None, ...)` → `BoundLoggerLazyProxy`（`src/structlog/_config.py:117-146`、`:306`）。

模块级常见写法：

```python
logger = structlog.get_logger()   # 此刻不读取任何配置，只记下 initial_values
```

业务组件拿到的也是这个代理对象。它的全部行为集中在 `bind()`（`_config.py:353-395`）和 `__getattr__`（`:419-429`）。

### 1.2 `bind()` 在**调用那一刻**逐字段读取全局配置

`BoundLoggerLazyProxy.bind()` 每次执行（未缓存时）都会做以下读取（`_config.py:353-395`）：

| 读取项 | 代码位置 | 说明 |
| --- | --- | --- |
| `context_class` | `:358-360` | 未显式传入则读 `_CONFIG.default_context_class` |
| `logger_factory` | `:362-364` | 未显式传入 `_logger` 则调用 `_CONFIG.logger_factory(...)` |
| `processors` | `:366-367` | `self._processors is None` 时读 `_CONFIG.default_processors` |
| `wrapper_class` | `:371` | 未显式传入则读 `_CONFIG.default_wrapper_class` |
| 是否缓存 | `:389-393` | 读 `_CONFIG.cache_logger_on_first_use` |

关键点：

- **生效时点是 `bind()`（以及任何会隐式调用它的 `__getattr__`），不是 `get_logger()` 的调用时刻。** 所以模块导入时创建代理是安全的，但**在模块作用域调用 `bind()`/`new()` 才是危险的**——那会在配置完成前物化出内置默认代次。这一点官方文档也有警告：`docs/configuration.md:42-46`。
- 代理直接打日志（`logger.info(...)`）会走 `__getattr__` → `bind()` → 每次重新读取配置。也就是说**没有缓存的模块级代理本身天然跟着最新配置走**——实测见附录 A。
- 但 `bind()` 的五个字段是**分开读的**，`configure()` 也是**分开写的**（`_config.py:248-259`，5 条独立赋值，没有锁）。因此一次物化可能读到"新 processors + 旧 wrapper_class"之类的撕裂组合（见第四节第 4 条实测）。

### 1.3 `cache_logger_on_first_use=True` 实际做的事

它并不是"缓存一个字典"，而是**在第一次 `bind()` 结束时，把代理实例上的 `bind` 方法替换成闭包 `finalized_bind`**（`_config.py:380-395`）：

```python
if self._cache_logger_on_first_use is True or (
    self._cache_logger_on_first_use is None
    and _CONFIG.cache_logger_on_first_use is True
):
    self.bind = finalized_bind     # 实例属性遮蔽类方法
```

`finalized_bind()` 从此返回同一个已装配好的 `BoundLogger` 实例（`:380-387`）。由此得到三个重要推论：

1. **锁定的时点是"该代理第一次 `bind()`"，而不是进程启动、也不是 `configure()`。** 同一进程里不同模块、不同 worker 代理首用时间不同，就被钉在不同代次——这本身就是"同一服务内约定不一致"的结构性来源。
2. **锁定之后 `configure()` 完全无效**（`docs/performance.md:33` 已承认），`reset_defaults()` 也无效（它只重置 `_CONFIG` 字段，`:292-303`，不会回收已经替换过的 `bind`）。
3. **缓存开关本身也在 `bind()` 时读取**：如果在代理创建后才 `configure(cache_logger_on_first_use=True)`，第一次 `bind()` 就会开始永久缓存（实测附录 E）。即"是否切换得动"取决于首用与配置开关的先后，而不是创建顺序。

另外：缓存的 `BoundLogger` 不可 pickle（`docs/performance.md:34`），这对多进程/任务队列场景是硬约束。

### 1.4 已物化的 logger 会不会被后续 `configure()` 改掉

- **替换字段时：不会。** `BoundLoggerBase.__init__` 把 `processors` 列表与 `logger` 对象存进实例（`_base.py:52-59`），`bind()` 复制自身时复用同一引用（`_base.py:74-83`），`_process_event` 迭代 `self._processors`（`:173`）。`configure()` 只是替换 `_CONFIG` 上的字段（`:251-259`），旧实例手里的引用不变。实测附录 B/C。
- **原地修改列表时：会，而且是刻意设计的。** `configure()` 保存的是调用方传进来的**同一个列表对象**（`:251`）；所有未显式传 processors 的 bound logger 都持有这个同一列表。任何 `list.clear()/extend()/append()` 都会**穿透到已持有的旧 logger**。`structlog.testing.capture_logs` 正是依赖这一点（`src/structlog/testing.py:84-100`）。所以"保留已传入业务组件的日志对象"在**对象引用层面**成立，在**内容层面**并不绝对。
- **显式传参时：完全固定。** `wrap_logger(processors=...)`、`wrapper_class=` 等一旦显式传入，后续 `configure()` 对该项永久无效（`_config.py:366-371` 的 `is None` 判断）；实测附录 D。

---

## 二、能否兑现团队目标

| 目标 | 惰性代理（不缓存） | 首次使用缓存 | 结论 |
| --- | --- | --- | --- |
| 切换配置后，**之后新发生的物化**采用新约定 | ✅ 每次 `bind()`/`__getattr__` 重读 | ❌ 首用后永久冻结 | 代理可，缓存不可 |
| 切换配置后，**同一模块级代理**的新请求采用新约定 | ✅ 每次日志调用都会重新 `bind()` | ❌ 除重启或换新代理外无效 | 代理可，缓存不可 |
| **已经在业务组件手里的 logger 对象**保留原约定 | ✅ 替换字段不影响实例 | ✅ 同左（但改为钉住的代次） | 两者都可，但只保证"不改"，不保证考古一致 |
| 切换是**原子**的（一次切换内所有请求同代次） | ❌ 五个字段分读写，可撕裂 | — | 都不满足 |
| 所有 worker / 进程的**新请求**代次一致 | ⚠️ 依赖各自 `bind()` 时点 | ❌ 依赖各自首用时点，更差 | 都不满足 |
| 审计需要能**看出来**某条日志属于哪一代 | ❌ 无代次标识 | ❌ 无代次标识 | 需接入方自己加 |

核心判断：

- **惰性代理是"按物化时刻取配置"的机制**，它兑现的是"晚绑定"，不是"代次一致性"。只要服务里还存在已物化对象、缓存代理、或在切换窗口内物化的对象，就会同时存在多代约定。
- **首次使用缓存是反代次一致性的**：它把"首用时刻"这一不可控的、按对象/按 worker 各异的时钟点，固化成永久代次。它适合"配置一次定型、之后只读"的进程，不适合"运行中切换配置"的服务。

---

## 三、配置切换可依赖的生效时点（generation boundary）

按当前实现，**可以依赖**的边界只有两个，且都必须由接入方动作来触发：

1. **`proxy.bind()` / `proxy.new()` / 对代理做任意属性访问（`__getattr__`）**——每次都会读取当时 `_CONFIG` 的字段（未缓存时）。这是"新代次从下一次物化开始"的唯一明确时点。
2. **接入方显式传给 `wrap_logger()` 的参数**——一旦显式传入，就不再读取全局配置（`_config.py:366-371`），本身就是一个自洽的"代次快照"。

**不能依赖**的时点/信号：

- `is_configured()`：只在 `True`/`False` 之间翻转（`configure()` 置 `True`，`reset_defaults()` 置 `False`，`:87-95`、`:248`、`:298`），**没有任何版本/代次语义**；两次 `configure()` 之间无法区分。
- `get_config()`：每次调用返回一个**新字典**（改它不影响 structlog），但里面装的是当时字段对象的引用，**不带版本号**；两次切换可能得到同名字段不同对象，也可能在下一次 `configure()` 之前/之后各拿到一半，没有一致性保证。对 processors 列表的原地修改仍会透过 `get_config()` 被观察到。
- `configure()` 返回：返回 `None`，没有"已生效"确认。
- `reset_defaults()`：只是重置 `_CONFIG`，**不回收已缓存代理，也不更新已有实例的字段**。
- `structlog.stdlib.recreate_defaults()`：注意它是 `reset_defaults()` **再** `configure()`（`src/structlog/stdlib.py:107-119`），两次调用之间存在"内置默认代次"的可见窗口。生产环境运行中切换若复用它，会短暂对所有新物化暴露默认配置（含 `PrintLoggerFactory`）。
- 输出侧：`ProcessorFormatter` 的 `self.processors` 在构造时就固化（`stdlib.py:1136`、`:1213`），挂在 handler 上；切换 `structlog.configure(processors=...)` **不会改变已挂 formatter 的渲染约定**。审计格式若要切换，必须同时替换 handler/formatter，否则"structlog 侧已是新代次、落盘还是旧格式"。

因此，配置切换的准确语义应表述为：

> 只在**下一次 `bind()` 物化**（且该对象未被缓存、且没有显式固定字段）时生效；已物化对象保持其物化时的字段引用；`configure()` 的多字段写入之间没有一致性保证。

---

## 四、同一服务里的请求为何仍会采用不同的日志约定

1. **持有物类型不同。** 模块级 `get_logger()` 是代理；`logger.bind()` / `logger.new()` 返回的是具体的 `BoundLogger`。前者每次调用重读配置，后者永久持有物化时的 processors/logger。实测 `via-proxy` 切换后走新格式，`held` 实例仍走旧格式（附录 A）。
2. **物化时点不同。** 任何在模块/类作用域、启动期 DI 单例、或"第一次请求预热"时调用 `bind()` 的代码，都会把当时的配置（很可能还是内置默认）钉死。`docs/configuration.md:42-46` 的警告就是这个意思。进程里"谁先 `bind()` 谁决定代次"。
3. **缓存开启状态与开启时点不同。** 未缓存代理每次跟新配置；缓存代理永远停在首用代次。若 `cache_logger_on_first_use` 在部分 worker/部分阶段才打开，同服务内会天然分裂（附录 E）。
4. **配置切换不是原子的。** `configure()` 逐字段写 5 个全局变量（`_config.py:248-259`），`bind()` 逐字段读（`353-395`），中间没有锁。当切换逻辑在字段写入之间做了别的事（校验、构造下一阶段、`recreate_defaults` 的 reset→configure 间隙），并发请求就能读到混合代次。实测把窗口拉开后 200000/200000 次物化都读到混合字段（附录 F）。
5. **列表共享身份带来的原地修改。** 所有未显式传 processors 的 logger 共享配置里的同一个列表对象；`capture_logs`、测试夹具、或任何"原地改配置"的热更新代码，会同时改变已持有的旧 logger（`testing.py:84-100`）。这会造成"对象没换、约定却变了"，比代次混用更难审计。
6. **显式传参造成局部固定代次。** 部分组件用 `wrap_logger(processors=..., wrapper_class=...)` 或 `get_logger(processors=...)`——后者尤其隐蔽：`get_logger(**initial_values)` 的参数会直接落到 `wrap_logger` 的同名形参而不是上下文（`_config.py:146` 的 `wrap_logger(None, ..., **initial_values)`），所以 `get_logger(processors=[...])` 实际是**固定处理链**而非绑定上下文（附录 G）。这些对象在切换后仍然是旧代次。
7. **输出侧固化。** 即使 structlog 侧统一到新代次，stdlib handler 上已构造的 `ProcessorFormatter`（`stdlib.py:1015`、`:1136`）仍按旧渲染器输出；audit 文件/采集侧看到的就是两套格式。

另外两个容易忽略但影响"代次一致性"的点：

- 未缓存的代理在每次 `logger.info(...)` 时都会调用一次 `logger_factory`（`_config.py:362-364`；实测 3 次日志 = 3 次工厂调用，附录 H）。这本身不是错误，但意味着"一次请求处理的每条日志都重新读配置"，切换窗口内同一请求的不同日志可能跨代。
- `proxy.bind()` 的上下文来自 `_initial_values`（`get_logger()` 时刻捕获）。若把"业务上下文"塞进 `get_logger(**kwargs)`，也可能撞上 `processors=`/`wrapper_class=` 这类保留名（附录 G）。

---

## 五、给接入方的持有方式：显式代次快照

目标：业务组件继续持有 logger 对象；每次配置切换产生可命名的"代次"；所有新请求由**同一代次**的 logger 处理；日志里带代次号，审计可对账。

### 5.1 设计原则

1. **不再让业务代码直接持有 `structlog` 全局配置的产物。** 改为持有"代次句柄"（generation handle），句柄自己带 `generation_id`，内部是显式参数构造的 logger。
2. **代次快照在配置阶段构建，构建完成后再单引用发布**（Python 中对单个模块级名字的赋值是原子的，足够做发布点）。切换期间旧代次完全可用，新代次构建失败则旧代次不撤。
3. **每代次每次请求物化一次，且显式传全部字段**，从而与后续 `configure()` 完全解耦（`:366-371` 的 `is None` 分支永不触发）。代次内可重复使用同一个已物化 logger，但不要再依赖 `cache_logger_on_first_use` 决定"物化几次"。
4. **processors 用每代次私有的 list/tuple，不与全局配置共享**；这样 `capture_logs` / 原地热更新不会穿透到已发布代次。
5. **代次号写入 context**（如 `logging_generation`），并在渲染器/审计格式里固定输出。
6. **需要运行中切换的服务禁用 `cache_logger_on_first_use=True`**；如为性能必须开，则视为"该进程不再支持热切换"，只在进程启动后配置定型时开一次。

### 5.2 参考实现

```python
# generation.py —— 应用启动与每次切换共用
from dataclasses import dataclass
from typing import Any, Callable

import structlog
from structlog.typing import Processor, WrappedLogger


@dataclass(frozen=True)
class Generation:
    """一代配置的不可变快照。构建后不再读取 structlog 全局状态。"""
    id: int
    processors: tuple[Processor, ...]       # 私有 tuple，杜绝原地修改穿透
    wrapper_class: type
    logger_wrapper_factory: Callable[[], WrappedLogger] | WrappedLogger
    renderer_meta: dict[str, Any]           # 供输出侧 handler/formatter 同步切换

    def logger(self, **initial_values: Any) -> Any:
        """在请求边界调用；返回已物化、已钉住本代次的 bound logger。"""
        # 关键：先显式调用本代次的工厂，再把得到的 wrapped logger 作为第一参数
        # 传给 wrap_logger。若写成 wrap_logger(None, logger_factory=...) 是错的：
        # wrap_logger 没有 logger_factory 形参，该 kwarg 会落进 initial_values
        # 变成上下文，工厂仍会在 bind() 时从 _CONFIG 读取（实测见附录 K）。
        wrapped = self.logger_wrapper_factory() if callable(
            self.logger_wrapper_factory
        ) else self.logger_wrapper_factory
        return structlog.wrap_logger(
            wrapped,
            processors=self.processors,
            wrapper_class=self.wrapper_class,
            context_class=dict,
            cache_logger_on_first_use=False,   # 代次由我们自己控制，不交给 structlog 缓存
            **{"logging_generation": self.id, **initial_values},
        ).bind()


_CURRENT: Generation | None = None


def install(gen: Generation) -> None:
    """原子发布；旧代次仍可被已持有对象继续使用。"""
    global _CURRENT
    _CURRENT = gen


def current() -> Generation:
    if _CURRENT is None:                    # 启动早期兜底，不要依赖 structlog 默认
        raise RuntimeError("logging generation not installed yet")
    return _CURRENT
```

切换流程（构建与发布分离）：

```python
def switch(new_cfg) -> None:
    gen = Generation(
        id=new_cfg.revision,
        processors=tuple(build_processors(new_cfg)),
        wrapper_class=new_cfg.wrapper_class,
        logger_wrapper_factory=new_cfg.logger_wrapper_factory,
        renderer_meta=new_cfg.renderer_meta,
    )
    configure_output_handler(gen.renderer_meta)   # 审计格式与 structlog 侧同步
    install(gen)                                   # 单引用赋值 = 新请求起点
```

请求边界（中间件 / 视图入口）：

```python
def handle_request(req):
    log = current().logger(request_id=req.id, user=req.user)
    req.scope["logger"] = log          # 本请求内所有业务组件只用这一个实例
    ...
```

注：`wrap_logger` 的第一个参数是**已经实例化**的 wrapped logger，因此"按 logger 名取实例"不能再依赖 `get_logger("name")` 的 `logger_factory_args` 机制；由代次自己负责。可以把按名字绑定的工厂做成闭包/`functools.partial`，例如 `Generation.logger_named(name)` 内部调用 `self.logger_wrapper_factory(name)`（此时字段类型写成 `Callable[[str], WrappedLogger]`）；对 stdlib 场景，通常直接用 `logging.getLogger("app.audit")` 得到实例后传入即可。

业务组件持有方式二选一：

- **短生命周期（推荐）**：由请求上下文/依赖注入拿到 `log`，不跨请求保存。
- **长生命周期组件**：持有 `current()` 的**代次句柄**，在真正打日志时取 `current().logger(...)`；或者持有 `(generation_id, logger)` 二元组，并接受"该组件是该代次的一部分"，切换时整体重建该组件。
- **绝对不要**：在模块/类作用域 `get_logger().bind()`；不要依赖 `cache_logger_on_first_use` 来"省构造"；不要用 `structlog.configure()` 作为运行中切换的唯一手段。

### 5.3 被"固定"的对象如何表达

如果某业务组件确实需要保留旧 logger（比如长连接、后台 worker），把它标记为"代次 N 的持有者"，不要再对它调用 `configure()` 期望生效：

```python
@dataclass(frozen=True)
class PinnedLogger:
    generation_id: int
    bound_logger: Any          # 显式参数构造，后续 configure 不影响
```

审计侧据此即可回答"为什么这条日志是旧格式"：它来自被 pin 的代次，而不是 bug。

### 5.4 如果继续用 structlog 全局代理（兼容路径）

适用于无法改造成依赖注入的库代码，需接受以下约束：

- 模块级 `logger = get_logger()` 保持为**未缓存代理**；不要缓存。
- 只在请求边界 `bind()`/`new()`，或直接用代理打日志（每次都会重读，代价是每条日志一次工厂调用）。
- 所有"运行中切换"必须**构建新代次快照并发布会话**，不要用 `recreate_defaults()`（reset→configure 有可见窗口）。
- 由于这里没有原子读写保证，切换时按"先 drain 旧请求、再发布新代次"的滚动策略比热覆盖更安全。
- 输出侧 handler 的 `ProcessorFormatter` 必须与代次同批替换，否则结构侧新、落盘旧。

### 5.5 接入检查清单

- [ ] 模块/类作用域没有 `bind()`/`new()`；只有请求/任务边界有。
- [ ] 运行中切换的服务 `cache_logger_on_first_use=False`（或声明不支持热切换）。
- [ ] 代次构建显式传入 `processors`/`wrapper_class`/`context_class`，并**先调用工厂、把返回的 wrapped logger 作为 `wrap_logger` 第一参数**（`wrap_logger` 没有 `logger_factory` 形参），不再依赖 `_CONFIG` 的 `is None` 分支。
- [ ] 每代次 processors 是私有 `tuple`/新 `list`，不与 `configure()` 传参对象共享。
- [ ] 发布点为单次模块级引用赋值；构建失败不影响旧代次。
- [ ] 每条日志带 `logging_generation`，审计可按代次分组。
- [ ] handler/formatter 与代次同步替换。
- [ ] 已 pin 的旧 logger 有显式 `generation_id` 标注，不期待 `configure()` 对其生效。

---

## 六、实测附录（在本仓库源码树上运行）

命令均为 `PYTHONPATH=src python3 ...`（Python 3.12），使用本地源码，不依赖已安装的 structlog。

**A. 模块级代理 vs 已物化实例，切换后行为分裂**

```python
p = structlog.get_logger()
p.info("via-proxy-1")          # fmt=A
held = p.bind(); held.info("held-1")   # fmt=A
structlog.configure(processors=[mk("B")])
p.info("via-proxy-2")          # fmt=B
held.info("held-2")            # fmt=A
```

结果：`['A', 'A', 'B', 'A']` —— 代理跟随切换，实例冻结。

**B. `bind()` 读配置的时点**

```python
p = get_logger(x=1); configure(processors=["B"]); p.new()   # new after switch: ['B']
```

`bind()`/`new()`/`__getattr__` 都在调用时读取，而不是 `get_logger()` 时。

**C. 已物化实例在 `configure()` 后保留旧列表引用**

`h = get_logger().bind(); configure(processors=["B"])` → `h._processors == ["A"]`，且 `h._processors is old_list`。

**D. 显式 processors 永久固定**

`wrap_logger(None, processors=["explicit"]).bind()` → 之后 `configure(processors=["B"])`，该实例仍为 `["explicit"]`。

**E. 缓存开关在首用 `bind()` 时才生效，且一旦生效永久钉住**

```python
p = get_logger()                              # 创建早于缓存开关
configure(cache_logger_on_first_use=True, processors=["C"])
b1 = p.bind(); b2 = p.bind()                  # b1 is b2 → True；之后 configure 无效
```

未缓存时 `p.bind()` 两次不同；缓存后同一实例。`configure` 后的新 processors 对已缓存代理无效。

**F. `configure()` 非原子：可观测到混合代次**

在切换逻辑里字段写入之间插入 0.5ms（模拟真实切换要做的校验/构造；`recreate_defaults()` 本身就是 reset→configure 两个调用），并发 `bind()` 200000 次，全部读到 `processors=新, wrapper_class=旧` 的组合（`mixed: 200000/200000`）。单次 `configure()` 覆盖 5 个字段时，GIL 通常使窗口很窄（另一次实验中 100000 次未见混合），但实现**不提供任何一致性保证**；当切换需要在字段写入之间做任何事时，混合代次就是稳定可复现的。

**G. `get_logger(**kwargs)` 与 `wrap_logger` 形参同名冲突**

`get_logger(processors=["only-mine"]).bind()._processors == ['only-mine']` —— 该 kwarg 被当成"固定处理链"而非上下文。`get_logger(logger_factory_args=("x",))` 直接抛 `TypeError: got multiple values for keyword argument 'logger_factory_args'`。接入时不要把保留名当业务字段。

**H. 未缓存代理每打一条日志就调用一次工厂**

工厂计数：3 次 `p.info(...)` → `factory calls: 3`。这意味着切换窗口内同一请求的多条日志可能各读一次配置。

**I. 原地修改穿透已持有对象**

`configure(processors=old_list)` 后 `held._processors` 与该列表是同一对象；`old_list.clear(); old_list.append("C")` → `held._processors == ["C"]`。`capture_logs`（`testing.py:84-100`）正是依赖这一特性。

**J. 缓存实例不可 pickle 的文档约束**

`docs/performance.md:34` 明确 cached bound logger 不可 pickle；多进程/任务队列传递 logger 时不能用缓存。

**K. `wrap_logger` 没有 `logger_factory` 形参——想 pin 工厂必须传入 wrapped logger 实例**

```python
structlog.wrap_logger(None, logger_factory="oops").bind()._context
# {'logger_factory': 'oops'}  <- 进了上下文，工厂仍从 _CONFIG 取（实际是 PrintLogger）

class Sink:
    def info(self, *a, **k): ...
sink = Sink()
h = structlog.wrap_logger(sink, processors=(pinned_proc,)).bind()
structlog.configure(logger_factory=lambda: Other(), processors=[new_proc])
h.info("x")        # 仍然打到 sink，processors 仍是 pinned_proc
```

因此代次快照如果要"固定输出端"，必须**先调用该代次的工厂得到 wrapped logger，再把它作为 `wrap_logger` 第一参数**；只传 `processors=` 只能固定处理链，工厂仍会在 `bind()` 时读全局。实测附录 K 中显式传入 `Sink("A")` 的 logger 在两次全局 `configure()` 后仍输出 `fmt=1`、`logging_generation=1` 且进入原 sink。

---

## 七、一句话总结

- **惰性代理** = "物化时才读配置"，兑现的是**晚绑定**，能保证"切换后的下一次物化用新配置"，但不能保证同一请求/同一时刻的一致性。
- **首次使用缓存** = "首用时把代次钉死"，兑现的是**性能与稳定**，与"运行中统一切换"目标相反；必须只在配置定型后启用。
- **"保留已传入业务组件的日志对象"** 只保证对象引用不被 `configure()` 换掉；列表共享与原地修改、以及输出侧 formatter 的固化，仍会让约定穿透或滞后。
- 接入方要拿到"明确代次"，唯一可靠做法是**自己构建不可变代次快照（显式 processors/wrapper_class + 已实例化的 wrapped logger + 代次号），在请求边界物化，单引用发布新代次**，并让审计日志携带代次号。不要用 `configure()`、`is_configured()` 或 `cache_logger_on_first_use` 充当代次信号。
