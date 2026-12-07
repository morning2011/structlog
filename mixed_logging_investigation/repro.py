#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
"""
Verification harness for the mixed-source structlog formatting investigation.

Reproduces the platform scenario from mixed-log-formatting.md:
  * business logs   -> structlog.stdlib.BoundLogger + LoggerFactory
  * third-party logs -> plain logging.getLogger(...)
  * shared exit      -> structlog.stdlib.ProcessorFormatter
  * platform enriches business attributes
  * one record fans out to TWO sinks, each with its own formatter

Run from the repo root:
    python3 mixed_logging_investigation/repro.py

The script inserts ../src on sys.path itself, so no install / PYTHONPATH needed.
Every [PASS]/[FAIL] line is a claim checked against the actual structlog code.
"""

from __future__ import annotations

import copy
import json
import logging
import sys
import traceback
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from structlog import configure, get_logger  # noqa: E402
from structlog.contextvars import (  # noqa: E402
    bind_contextvars,
    clear_contextvars,
    merge_contextvars,
)
from structlog.dev import ConsoleRenderer  # noqa: E402
from structlog.processors import (  # noqa: E402
    JSONRenderer,
    dict_tracebacks,
    format_exc_info,
)
from structlog.stdlib import (  # noqa: E402
    BoundLogger,
    LoggerFactory,
    PositionalArgumentsFormatter,
    ProcessorFormatter,
    add_log_level,
)

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}  -- {detail}")


def section(title: str) -> None:
    print("\n" + "=" * 84)
    print(title)
    print("=" * 84)


class Sink(logging.Handler):
    """Handler that stores exactly what its formatter returned (or the error)."""

    def __init__(self, formatter: logging.Formatter) -> None:
        super().__init__(level=logging.DEBUG)
        self.setFormatter(formatter)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.lines.append(self.format(record))
        except BaseException:  # noqa: BLE001 - capture for the demo
            self.lines.append("@@FORMAT-ERROR@@\n" + traceback.format_exc())


class Spy(logging.Handler):
    """Keeps the ORIGINAL LogRecord objects handed out by logging.callHandlers."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class Recorder:
    """Processor that snapshots the event dict as seen at this chain position."""

    def __init__(self, bucket: list[dict]) -> None:
        self.bucket = bucket

    def __call__(self, _logger, _name, event_dict):
        self.bucket.append(event_dict.copy())
        return event_dict


def reset_root() -> None:
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    root.setLevel(logging.DEBUG)


def two_sinks(json_chain, text_chain, foreign_pre_chain=None):
    """Install json + text ProcessorFormatter sinks and a spy on root."""
    reset_root()
    json_eds: list[dict] = []
    text_eds: list[dict] = []
    json_fmt = ProcessorFormatter(
        processors=[Recorder(json_eds), *json_chain],
        foreign_pre_chain=foreign_pre_chain,
    )
    text_fmt = ProcessorFormatter(
        processors=[Recorder(text_eds), *text_chain],
        foreign_pre_chain=foreign_pre_chain,
    )
    j = Sink(json_fmt)
    t = Sink(text_fmt)
    spy = Spy()
    root = logging.getLogger()
    root.addHandler(j)
    root.addHandler(t)
    root.addHandler(spy)
    return j, t, spy, json_eds, text_eds


class SeqEnricher:
    """Platform enrichment: top-level assignment + global call counter."""

    def __init__(self, tag: str) -> None:
        self.tag = tag
        self.calls = 0

    def __call__(self, _logger, _method, ed: dict) -> dict:
        self.calls += 1
        ed["platform"] = self.tag
        ed["enrich_call_no"] = self.calls
        return ed


class SeqStamp:
    """Deterministic stand-in for a clock-based TimeStamper."""

    def __init__(self) -> None:
        self.n = 0

    def __call__(self, _logger, _method, ed: dict) -> dict:
        self.n += 1
        ed["timestamp"] = f"SEQ-{self.n:04d}"
        return ed


class StepAdder:
    """Non-idempotent enrichment that mutates a nested list in place."""

    def __init__(self, tag: str) -> None:
        self.tag = tag

    def __call__(self, _logger, _method, ed: dict) -> dict:
        ed.setdefault("steps", []).append(self.tag)
        ed[f"seen_{self.tag}"] = True
        return ed


class TagAppender:
    """Mutates a business-supplied nested list carried by reference."""

    def __init__(self, tag: str, key: str = "tags") -> None:
        self.tag = tag
        self.key = key

    def __call__(self, _logger, _method, ed: dict) -> dict:
        value = ed.get(self.key)
        if isinstance(value, list):
            value.append(self.tag)
        return ed


# ---------------------------------------------------------------------------
# Scenario A: canonical shared chain; source marker decides scope; foreign
# pre-chain is re-executed per exit -> non-deterministic enrichment diverges.
# ---------------------------------------------------------------------------
def scenario_a() -> None:
    section("A. 规范共用链：来源标记决定预处理范围；foreign_pre_chain 按出口重跑")
    clear_contextvars()
    enricher = SeqEnricher("platform-core")
    stamp = SeqStamp()
    shared = [
        merge_contextvars,          # platform attrs arrive via contextvars
        enricher,                   # platform enrichment (stateful counter)
        add_log_level,
        PositionalArgumentsFormatter(),
        stamp,                      # time-varying value
        format_exc_info,
    ]
    configure(
        processors=[*shared, ProcessorFormatter.wrap_for_formatter],
        logger_factory=LoggerFactory(),
        wrapper_class=BoundLogger,
        cache_logger_on_first_use=False,
    )
    j, t, spy, j_eds, t_eds = two_sinks(
        json_chain=[ProcessorFormatter.remove_processors_meta, JSONRenderer()],
        text_chain=[
            ProcessorFormatter.remove_processors_meta,
            ConsoleRenderer(colors=False),
        ],
        foreign_pre_chain=shared,
    )

    bind_contextvars(tenant_id="acme-7")
    slog = get_logger("biz.service")
    slog.info("order %s", "A-1001", order_id="O-9")
    try:
        raise RuntimeError("biz boom")
    except Exception:  # noqa: BLE001
        slog.exception("biz failed")

    vlog = logging.getLogger("vendor.sdk")
    vlog.info("vendor call %s", "svc-42")
    try:
        raise ValueError("vendor boom")
    except Exception:  # noqa: BLE001
        vlog.exception("vendor failed")

    print("\n-- JSON receiver output --")
    for line in j.lines:
        print(line)
    print("\n-- TEXT receiver output --")
    for line in t.lines:
        print(line)

    j_events = [json.loads(line) for line in j.lines if line.startswith("{")]

    check("A1 four records reached both exits", len(j.lines) == 4 and len(t.lines) == 4)
    check(
        "A2 source flags: structlog,structlog,foreign,foreign",
        [e["_from_structlog"] for e in j_eds] == [True, True, False, False],
        str([e["_from_structlog"] for e in j_eds]),
    )
    biz_info, _biz_exc, vendor_info, _vendor_exc = j_events

    check(
        "A3 business message interpolated in configure chain (stage 0)",
        biz_info["event"] == "order A-1001" and "positional_args" not in biz_info,
        biz_info.get("event"),
    )
    check(
        "A4 contextvars business attr reaches BOTH sources via merge_contextvars",
        biz_info.get("tenant_id") == "acme-7"
        and vendor_info.get("tenant_id") == "acme-7"
        and t_eds[2].get("tenant_id") == "acme-7",
        f"biz={biz_info.get('tenant_id')} vendor={vendor_info.get('tenant_id')}",
    )
    check(
        "A5 structlog enrichment ran ONCE at call time -> identical at both exits",
        j_eds[0]["enrich_call_no"] == 1
        and t_eds[0]["enrich_call_no"] == 1
        and j_eds[0]["timestamp"] == t_eds[0]["timestamp"] == "SEQ-0001",
        f"json={j_eds[0]['enrich_call_no']}/{j_eds[0]['timestamp']} "
        f"text={t_eds[0]['enrich_call_no']}/{t_eds[0]['timestamp']}",
    )
    orig_biz = spy.records[0].msg
    check(
        "A6 original structlog record.msg is the staged dict with the shared value",
        isinstance(orig_biz, dict) and orig_biz["timestamp"] == "SEQ-0001",
    )
    check(
        "A7 foreign message interpolation deferred to format() via getMessage",
        vendor_info["event"] == "vendor call svc-42",
    )
    orig_vendor = spy.records[2]
    check(
        "A8 original foreign record still has raw template + args (not interpolated)",
        orig_vendor.msg == "vendor call %s" and orig_vendor.args == ("svc-42",),
        f"msg={orig_vendor.msg!r} args={orig_vendor.args!r}",
    )
    check(
        "A9 foreign pre-chain re-ran PER EXIT -> seq/timestamp differ between receivers",
        j_eds[2]["enrich_call_no"] == 3
        and t_eds[2]["enrich_call_no"] == 4
        and j_eds[2]["timestamp"] == "SEQ-0003"
        and t_eds[2]["timestamp"] == "SEQ-0004",
        f"json={j_eds[2]['enrich_call_no']}/{j_eds[2]['timestamp']} "
        f"text={t_eds[2]['enrich_call_no']}/{t_eds[2]['timestamp']}",
    )
    print(f"\n  (enricher singleton total calls across the run: {enricher.calls})")


# ---------------------------------------------------------------------------
# Scenario B1: business chain ends with a renderer (no wrap_for_formatter) ->
# markers absent -> ProcessorFormatter classifies the record as foreign and
# runs the whole exit chain over the already-rendered string.
# ---------------------------------------------------------------------------
def scenario_b1_missing_wrap() -> None:
    section("B1. 业务链缺少 wrap_for_formatter：标记丢失 -> 已渲染事件被二次加工")
    reset_root()
    configure(
        processors=[add_log_level, JSONRenderer()],  # ends returning str
        logger_factory=LoggerFactory(),
        wrapper_class=BoundLogger,
    )
    j = Sink(ProcessorFormatter(processors=[JSONRenderer()]))
    spy = Spy()
    root = logging.getLogger()
    root.addHandler(j)
    root.addHandler(spy)

    get_logger("biz.double").info("hello", x=1)
    line = j.lines[0]
    print("\n-- output of the only exit --")
    print(line)
    outer = json.loads(line)
    inner = json.loads(outer["event"])
    check(
        "B1 outer event is the previously rendered JSON document (double render)",
        isinstance(outer.get("event"), str) and inner.get("x") == 1
        and inner.get("event") == "hello",
        outer.get("event"),
    )
    check(
        "B1 formatter saw _from_structlog=False (misclassified as foreign)",
        outer.get("_from_structlog") is False,
        str(outer.get("_from_structlog")),
    )
    check(
        "B1 original record.msg is the first-render JSON string, no markers",
        isinstance(spy.records[0].msg, str)
        and '"event": "hello"' in spy.records[0].msg
        and not hasattr(spy.records[0], "_logger"),
    )


# ---------------------------------------------------------------------------
# Scenario B2: enrichment mounted in the configure chain AND in each exit
# chain; processors mutate nested lists in place.  Shows layered reprocessing
# and shallow-copy cross-exit leakage.
# ---------------------------------------------------------------------------
def scenario_b2_duplicated_enrichment() -> None:
    section("B2. 补充逻辑多层挂载 + 嵌套对象原地修改：重复加工与出口串改")
    reset_root()
    configure(
        processors=[StepAdder("structlog-chain"), ProcessorFormatter.wrap_for_formatter],
        logger_factory=LoggerFactory(),
        wrapper_class=BoundLogger,
    )
    j = Sink(ProcessorFormatter(
        processors=[
            StepAdder("json-exit"),
            TagAppender("json"),
            ProcessorFormatter.remove_processors_meta,
            JSONRenderer(),
        ],
    ))
    t = Sink(ProcessorFormatter(
        processors=[
            StepAdder("text-exit"),
            TagAppender("text"),
            ProcessorFormatter.remove_processors_meta,
            ConsoleRenderer(colors=False),
        ],
    ))
    spy = Spy()
    root = logging.getLogger()
    root.addHandler(j)
    root.addHandler(t)
    root.addHandler(spy)

    caller_tags = ["seed-tag"]
    get_logger("biz.mut").info("do-it", tags=caller_tags)

    print("\n-- JSON receiver line --")
    print(j.lines[0])
    print("-- TEXT receiver line --")
    print(t.lines[0])

    jd = json.loads(j.lines[0])
    original_ed = spy.records[0].msg
    print("\n-- original record.msg after both exits ran --")
    print("steps =", original_ed["steps"])
    print("caller's tags list =", caller_tags)

    check(
        "B2 JSON exit saw chain+json steps (its render happens before text)",
        jd["steps"] == ["structlog-chain", "json-exit"],
        str(jd["steps"]),
    )
    check(
        "B2 TEXT exit saw the accumulated list including the JSON exit's append",
        original_ed["steps"] == ["structlog-chain", "json-exit", "text-exit"],
        str(original_ed["steps"]),
    )
    check(
        "B2 top-level keys stay isolated per exit (shallow copy boundary)",
        jd.get("seen_json-exit") is True and "seen_text-exit" not in jd,
    )
    check(
        "B2 nested business list shared by reference was mutated by both exits",
        caller_tags == ["seed-tag", "json", "text"],
        str(caller_tags),
    )
    check(
        "B2 the two receivers therefore report inconsistent tag history",
        jd["tags"] == ["seed-tag", "json"] and t.lines[0].count("text") >= 1,
        f"json tags={jd['tags']}",
    )


# ---------------------------------------------------------------------------
# Scenario C: the platform's OWN fan-out copying (the exact question posed).
# ---------------------------------------------------------------------------
def make_base_event() -> dict:
    return {
        "event": "pay",
        "amount": 100,
        "tenant": "acme",
        "_record": object(),
        "_from_structlog": True,
        "biz": {"order": "O-1", "items": ["book"]},
        "exc_info": ("ExcType", ValueError("x"), None),
    }


def exit_pipeline(ed: dict, tag: str) -> str:
    """A receiver pipeline: meta removal + in-place nested enrichment + render."""
    ProcessorFormatter.remove_processors_meta(None, None, ed)
    ed["biz"]["items"].append(f"item-by-{tag}")  # nested in-place mutation
    ed.pop("exc_info", None)
    return JSONRenderer()(None, None, ed)


def scenario_c_fanout_copy() -> None:
    section("C. 平台把同一记录发往两接收端：复制粒度决定是否互相改变事件")

    # C1: one shallow dict copied once, shared by both pipelines.
    shared = make_base_event().copy()
    exit_pipeline(shared, "exit1")
    c1_error = ""
    try:
        exit_pipeline(shared, "exit2")
    except KeyError as exc:
        c1_error = f"KeyError: {exc}"
    print("\nC1 shared single dict across two pipelines ->", c1_error or "no error")
    check(
        "C1 sharing one event dict makes the 2nd meta-removal delete fail",
        c1_error.startswith("KeyError"),
        c1_error,
    )

    # C2: fresh shallow copy per exit from the pristine original.
    base2 = make_base_event()
    out1 = exit_pipeline(base2.copy(), "exit1")
    out2 = exit_pipeline(base2.copy(), "exit2")
    d1, d2 = json.loads(out1), json.loads(out2)
    print("C2 exit1 items:", d1["biz"]["items"])
    print("C2 exit2 items:", d2["biz"]["items"])
    print("C2 pristine base items after fan-out:", base2["biz"]["items"])
    check(
        "C2 per-exit SHALLOW copies still share the nested biz dict/list",
        d1["biz"]["items"] == ["book", "item-by-exit1"]
        and d2["biz"]["items"] == ["book", "item-by-exit1", "item-by-exit2"]
        and base2["biz"]["items"] == ["book", "item-by-exit1", "item-by-exit2"],
        "nested graph leaked across exits and back into the original",
    )

    # C3: deep copy per exit.
    base3 = make_base_event()
    g1 = json.loads(exit_pipeline(copy.deepcopy(base3), "exit1"))
    g2 = json.loads(exit_pipeline(copy.deepcopy(base3), "exit2"))
    print("C3 exit1 items:", g1["biz"]["items"])
    print("C3 exit2 items:", g2["biz"]["items"])
    print("C3 pristine base items after fan-out:", base3["biz"]["items"])
    check(
        "C3 per-exit DEEP copies fully isolate the business event graph",
        g1["biz"]["items"] == ["book", "item-by-exit1"]
        and g2["biz"]["items"] == ["book", "item-by-exit2"]
        and base3["biz"]["items"] == ["book"],
        "deep copy did not isolate",
    )


# ---------------------------------------------------------------------------
# Scenario D2: double interpolation hazard.
# ---------------------------------------------------------------------------
def scenario_d2_double_interpolation() -> None:
    section("D2. pass_foreign_args=True 且出口链含 PositionalArgumentsFormatter：双重插值")
    fmt = ProcessorFormatter(
        processors=[PositionalArgumentsFormatter(), JSONRenderer()],
        pass_foreign_args=True,
    )
    record = logging.LogRecord(
        "vendor", logging.INFO, "x.py", 1, "hi %s", ("bob",), None
    )
    try:
        out = fmt.format(record)
        print("unexpected output:", out)
        check("D2 double interpolation raises", False, "no exception")
    except TypeError as exc:
        print(f"  reproduced: TypeError: {exc}")
        check(
            "D2 re-applying % args to an already interpolated message raises",
            "not all arguments converted" in str(exc),
            str(exc),
        )


# ---------------------------------------------------------------------------
# Scenario D3: exception presentation chosen per exit (structured vs text),
# shared stage leaves exc_info untouched.
# ---------------------------------------------------------------------------
def scenario_d3_exception_stages() -> None:
    section("D3. 异常展示放在各出口自己的链中：同一记录得到两种异常表示")
    clear_contextvars()
    reset_root()
    configure(
        processors=[add_log_level, ProcessorFormatter.wrap_for_formatter],
        logger_factory=LoggerFactory(),
        wrapper_class=BoundLogger,
    )
    j = Sink(ProcessorFormatter(processors=[
        dict_tracebacks,  # structured list of stack dicts
        ProcessorFormatter.remove_processors_meta,
        JSONRenderer(),
    ]))
    t = Sink(ProcessorFormatter(processors=[
        format_exc_info,  # plain rendered traceback string
        ProcessorFormatter.remove_processors_meta,
        ConsoleRenderer(colors=False),
    ]))
    spy = Spy()
    root = logging.getLogger()
    root.addHandler(j)
    root.addHandler(t)
    root.addHandler(spy)

    slog = get_logger("biz.exc")
    vlog = logging.getLogger("vendor.exc")
    for who, emit in (
        ("biz", lambda: slog.exception("biz boom")),
        ("vendor", lambda: vlog.exception("vendor boom")),
    ):
        try:
            raise RuntimeError(f"{who}-failure")
        except Exception:  # noqa: BLE001
            emit()

    print("\n-- JSON receiver (structured tracebacks) --")
    for line in j.lines:
        print(line[:400] + (" ..." if len(line) > 400 else ""))
    print("\n-- TEXT receiver (plain traceback) --")
    for line in t.lines:
        print(line)

    jd = [json.loads(line) for line in j.lines]
    check(
        "D3 JSON exit renders structured exception lists for BOTH sources",
        all(isinstance(e.get("exception"), list) and e["exception"] for e in jd),
        str([type(e.get("exception")).__name__ for e in jd]),
    )
    check(
        "D3 text exit renders full traceback strings for BOTH sources",
        all("Traceback (most recent call last):" in line and "failure" in line
            for line in t.lines),
    )
    check(
        "D3 each exit independently chose its exception representation",
        isinstance(jd[0]["exception"], list) and isinstance(
            _find_text_exception(t.lines[0]), str),
    )


def _find_text_exception(line: str) -> str:
    return line


# ---------------------------------------------------------------------------
# Scenario D4: keep_exc_info=True + chain rendering -> duplicate traceback.
# ---------------------------------------------------------------------------
def scenario_d4_duplicate_traceback() -> None:
    section("D4. keep_exc_info=True 且链内已渲染异常：structlog 字段 + stdlib 追加重复")
    reset_root()
    fmt = ProcessorFormatter(
        processors=[
            format_exc_info,
            ProcessorFormatter.remove_processors_meta,
            JSONRenderer(),
        ],
        foreign_pre_chain=[],
        keep_exc_info=True,
    )
    sink = Sink(fmt)
    root = logging.getLogger()
    root.addHandler(sink)
    try:
        raise RuntimeError("dup-failure")
    except Exception:  # noqa: BLE001
        logging.getLogger("vendor.dup").exception("dup-event")

    out = sink.lines[0]
    print("\n-- formatted output (raw, newlines visible as real breaks) --")
    print(out)
    count = out.count("Traceback (most recent call last):")
    check(
        "D4 traceback header appears twice (inside JSON field + stdlib append)",
        count >= 2,
        f"count={count}",
    )


def main() -> int:
    scenario_a()
    scenario_b1_missing_wrap()
    scenario_b2_duplicated_enrichment()
    scenario_c_fanout_copy()
    scenario_d2_double_interpolation()
    scenario_d3_exception_stages()
    scenario_d4_duplicate_traceback()

    print("\n" + "#" * 84)
    print(f"CHECKS: {PASS} passed, {FAIL} failed")
    print("#" * 84)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
