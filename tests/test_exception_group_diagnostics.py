# SPDX-License-Identifier: MIT OR Apache-2.0
# This file is dual licensed under the terms of the Apache License, Version
# 2.0, and the MIT License.  See the LICENSE file in the root of this
# repository for complete details.

"""
Tests for the structured diagnostic chain of batch jobs that fail
collectively: the individual failures are aggregated into an exception
group and rendered through structlog's traceback machinery.

The expected results are derived solely from the *relationships* between the
exceptions (group membership, nesting, ``__cause__`` / ``__context__``) and
from the trimming/hiding conventions that ``structlog.tracebacks`` exposes
publicly (``is_group``/``exceptions``, ``is_cause``, ``max_frames`` and the
``show_locals`` / ``locals_*`` arguments).

Being able to produce *a* piece of exception text is not enough: a correct
outer summary that drops the branch information, or an output that ignores
the size limits, must be caught by these tests.
"""

from __future__ import annotations

import json
import re
import sys

from typing import Any

import pytest

import structlog

from structlog import tracebacks
from structlog.processors import ExceptionRenderer
from structlog.testing import LogCapture


pytestmark = pytest.mark.skipif(
    sys.version_info < (3, 11), reason="Exception groups require Python 3.11+"
)


# ---------------------------------------------------------------------------
# Helpers that build a realistic batch failure tree with real tracebacks.
# ---------------------------------------------------------------------------


def deep(depth: int) -> None:
    """Recurse so that a branch carries a non-trivial number of frames."""
    if depth == 0:
        raise RuntimeError("deep branch failure")
    deep(depth - 1)


def failing_job(job_id: str) -> None:
    # A long local and underscore-prefixed locals exercise the trimming and
    # hiding conventions further down the tree.
    payload = "x" * 80
    _sunder_value = "s"
    __dunder_value = "hidden-by-default"
    _ = (payload, __dunder_value)
    try:
        deep(7)
    except RuntimeError:
        # Re-raising without ``from`` keeps the original failure as
        # implicit __context__ of the job-level failure.
        raise ValueError(f"job {job_id} failed")  # noqa: B904


def run_job(job_id: str) -> None:
    failing_job(job_id)


def reraise(exc: BaseException, depth: int) -> None:
    """Give an existing exception a deep, outer traceback stack."""
    if depth == 0:
        raise exc
    reraise(exc, depth - 1)


def build_batch_group(
    job_ids: tuple[str, ...],
) -> ExceptionGroup:  # noqa: F821
    """Aggregate one failure per batch job into an exception group."""
    errors: list[Exception] = []
    for job_id in job_ids:
        try:
            run_job(job_id)
        except Exception as error:  # noqa: PERF203
            errors.append(error)
    return ExceptionGroup(  # noqa: F821
        "batch of jobs failed", errors
    )


def build_nested_batch_group() -> ExceptionGroup:  # noqa: F821
    """A group whose first branch is itself a group (nested failure tree)."""
    inner_group = build_batch_group(("inner-one",))
    outer_leaf: Exception
    try:
        run_job("outer-leaf")
    except Exception as error:
        outer_leaf = error
    return ExceptionGroup(  # noqa: F821
        "outer batch failed", [inner_group, outer_leaf]
    )


def build_group_with_cause() -> ExceptionGroup:  # noqa: F821
    """A branch whose failure explicitly chains another failure as cause."""

    def job_with_cause() -> None:
        try:
            deep(2)
        except RuntimeError as runtime_error:
            raise ValueError("wrapped branch failure") from runtime_error

    branch_errors: list[Exception] = []
    try:
        job_with_cause()
    except Exception as error:
        branch_errors.append(error)
    branch_errors.append(KeyError("plain sibling"))
    return ExceptionGroup(  # noqa: F821
        "caused batch failed", branch_errors
    )


# ---------------------------------------------------------------------------
# Walking helpers: the structured output is the only source of truth here.
# ---------------------------------------------------------------------------


def collect_stacks(stacks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Flatten every stack of a dict traceback, including group branches."""
    collected: list[dict[str, Any]] = []
    for stack in stacks:
        collected.append(stack)
        for branch in stack["exceptions"]:
            collected.extend(collect_stacks(branch))
    return collected


def collect_stacks_from_trace(
    trace: tracebacks.Trace,
) -> list[tracebacks.Stack]:
    """Flatten every stack of a ``Trace``, including group branches."""
    collected: list[tracebacks.Stack] = []
    for stack in trace.stacks:
        collected.append(stack)
        for branch in stack.exceptions:
            collected.extend(collect_stacks_from_trace(branch))
    return collected


def find_stack(
    stacks: list[dict[str, Any]], exc_type: str, exc_value: str
) -> dict[str, Any]:
    for stack in collect_stacks(stacks):
        if stack["exc_type"] == exc_type and stack["exc_value"] == exc_value:
            return stack
    msg = f"no stack for {exc_type}({exc_value!r})"
    raise AssertionError(msg)


def reconstructed_tree(stacks: list[dict[str, Any]]) -> list[Any]:
    """Rebuild the business failure tree from the structured diagnostics."""
    return [
        (
            stack["exc_type"],
            stack["exc_value"],
            [reconstructed_tree(branch) for branch in stack["exceptions"]],
        )
        for stack in stacks
    ]


# ---------------------------------------------------------------------------
# extract(): the failure tree, its branches and the causal relationships.
# ---------------------------------------------------------------------------


def test_extract_exception_group_keeps_every_branch() -> None:
    """
    Both branch failures survive extraction with their type and message,
    even though the group's own summary only reports the sub-exception count.
    """
    try:
        raise build_batch_group(("one", "two"))
    except Exception as error:
        trace = tracebacks.extract(type(error), error, error.__traceback__)

    group_stack = trace.stacks[0]

    assert group_stack.exc_type == "ExceptionGroup"
    assert group_stack.exc_value == ("batch of jobs failed (2 sub-exceptions)")
    assert group_stack.is_group is True

    assert [
        branch.stacks[0].exc_type for branch in group_stack.exceptions
    ] == ["ValueError", "ValueError"]
    assert [
        branch.stacks[0].exc_value for branch in group_stack.exceptions
    ] == ["job one failed", "job two failed"]

    # The group summary alone must never be mistaken for the whole tree:
    # every branch still carries its own traceback frames.
    assert all(branch.stacks[0].frames for branch in group_stack.exceptions)

    # The implicit context chain of each branch is kept too: the job failure
    # is followed, inside the same branch, by the RuntimeError it handled.
    for branch in group_stack.exceptions:
        assert [stack.exc_type for stack in branch.stacks] == [
            "ValueError",
            "RuntimeError",
        ]
        assert branch.stacks[1].is_cause is False


def test_extract_exception_group_preserves_cause_relationship() -> None:
    """
    A branch's explicit cause (``raise ... from ...``) is kept and marked as
    such inside the group, next to a plain sibling branch.
    """
    try:
        raise build_group_with_cause()
    except Exception as error:
        trace = tracebacks.extract(type(error), error, error.__traceback__)

    by_signature = {
        (stack.exc_type, stack.exc_value): stack
        for stack in collect_stacks_from_trace(trace)
    }

    wrapper = by_signature[("ValueError", "wrapped branch failure")]
    cause = by_signature[("RuntimeError", "deep branch failure")]
    sibling = by_signature[("KeyError", "'plain sibling'")]

    assert wrapper.is_cause is False
    assert cause.is_cause is True
    assert sibling.is_cause is False

    # The causal chain stays attached to the wrapping branch in order, and
    # the unrelated sibling branch remains its own branch next to it.
    group_stack = trace.stacks[0]
    assert group_stack.is_group is True
    wrapped_branch, sibling_branch = group_stack.exceptions
    assert [stack.exc_type for stack in wrapped_branch.stacks] == [
        "ValueError",
        "RuntimeError",
    ]
    assert wrapped_branch.stacks[1].is_cause is True
    assert [stack.exc_type for stack in sibling_branch.stacks] == [
        "KeyError",
    ]


def test_extract_nested_exception_group_recurses() -> None:
    """
    Nested groups keep the full depth of the business failure tree: an inner
    group remains a group and its leaf, plus the outer sibling leaf, are both
    reachable -- including their implicit context chains.
    """
    try:
        raise build_nested_batch_group()
    except Exception as error:
        trace = tracebacks.extract(type(error), error, error.__traceback__)

    outer = trace.stacks[0]
    assert outer.is_group is True
    assert outer.exc_value == "outer batch failed (2 sub-exceptions)"

    inner_branch, sibling_branch = outer.exceptions

    assert inner_branch.stacks[0].is_group is True
    assert inner_branch.stacks[0].exc_value == (
        "batch of jobs failed (1 sub-exception)"
    )
    inner_group = inner_branch.stacks[0]
    inner_leaf = inner_group.exceptions[0].stacks[0]
    assert inner_leaf.exc_type == "ValueError"
    assert inner_leaf.exc_value == "job inner-one failed"

    assert sibling_branch.stacks[0].is_group is False
    assert sibling_branch.stacks[0].exc_value == "job outer-leaf failed"

    leaves = [
        stack
        for stack in collect_stacks_from_trace(trace)
        if not stack.is_group
    ]
    # Each job-level ValueError still carries its RuntimeError context.
    assert sorted(stack.exc_value for stack in leaves) == [
        "deep branch failure",
        "deep branch failure",
        "job inner-one failed",
        "job outer-leaf failed",
    ]


# ---------------------------------------------------------------------------
# ExceptionDictTransformer: JSON-able structure and the trimming/hiding
# conventions, applied consistently at every nesting level.
# ---------------------------------------------------------------------------


def test_dict_transformer_group_is_structured_not_flattened() -> None:
    """
    The dict output keeps the group marker and the list-of-lists branch
    layout. A renderer that only emitted the group summary string would fail
    here: the outer summary is asserted *together with* both branches.
    """
    try:
        raise build_batch_group(("one", "two"))
    except Exception as error:
        result = tracebacks.ExceptionDictTransformer(show_locals=False)(
            (type(error), error, error.__traceback__)
        )

    group = result[0]
    assert group["is_group"] is True
    assert group["exc_value"] == ("batch of jobs failed (2 sub-exceptions)")

    # Branch stacks are themselves lists of stack dicts; nothing is flattened
    # into a single string.
    assert len(group["exceptions"]) == 2
    for branch in group["exceptions"]:
        assert isinstance(branch, list)
        assert branch[0]["exc_type"] == "ValueError"
        assert branch[0]["is_group"] is False
        assert branch[0]["frames"]
        # The implicit context stays inside the same branch.
        assert branch[1]["exc_type"] == "RuntimeError"
        assert branch[1]["is_cause"] is False
        assert branch[0]["exceptions"] == []

    assert [branch[0]["exc_value"] for branch in group["exceptions"]] == [
        "job one failed",
        "job two failed",
    ]


def test_dict_output_round_trips_through_json_with_full_tree() -> None:
    """
    The whole diagnostic row is JSON-serializable and the exact business
    failure tree (outer group, nested inner group, leaves plus their context
    chains) can be rebuilt from it -- something a flat exception string
    cannot offer.
    """
    cap = LogCapture()
    structlog.configure(
        processors=[
            ExceptionRenderer(
                tracebacks.ExceptionDictTransformer(show_locals=False)
            ),
            cap,
        ]
    )
    logger = structlog.get_logger("batch-diagnostics")

    try:
        raise build_nested_batch_group()
    except Exception:
        logger.exception("batch diagnostic")

    row = cap.entries[0]
    assert row["event"] == "batch diagnostic"

    # JSON round trip: the contract is a structured payload, not text.
    decoded = json.loads(json.dumps(row))
    assert decoded == row

    runtime_chain = [
        ("RuntimeError", "deep branch failure", []),
    ]
    assert reconstructed_tree(row["exception"]) == [
        (
            "ExceptionGroup",
            "outer batch failed (2 sub-exceptions)",
            [
                [
                    (
                        "ExceptionGroup",
                        "batch of jobs failed (1 sub-exception)",
                        [
                            [
                                (
                                    "ValueError",
                                    "job inner-one failed",
                                    [],
                                ),
                                *runtime_chain,
                            ]
                        ],
                    )
                ],
                [
                    (
                        "ValueError",
                        "job outer-leaf failed",
                        [],
                    ),
                    *runtime_chain,
                ],
            ],
        )
    ]


def test_dict_transformer_hides_locals_throughout_nested_branches() -> None:
    """
    With show_locals=False not a single frame -- including frames of nested
    group branches -- exposes a ``locals`` key. With show_locals=True the
    dunder/sunder hiding and string truncation conventions apply equally to
    the nested branch frames.
    """
    try:
        raise build_nested_batch_group()
    except Exception as error:
        hidden = tracebacks.ExceptionDictTransformer(show_locals=False)(
            (type(error), error, error.__traceback__)
        )
        shown = tracebacks.ExceptionDictTransformer(
            show_locals=True,
            locals_max_string=8,
            locals_hide_dunder=True,
        )((type(error), error, error.__traceback__))

    assert all(
        "locals" not in frame
        for stack in collect_stacks(hidden)
        for frame in stack["frames"]
    )

    job_frames = [
        frame
        for stack in collect_stacks(shown)
        for frame in stack["frames"]
        if frame["name"] == "failing_job"
    ]
    # One failing_job frame per leaf, also covering the one inside the
    # nested group; the re-raise inside failing_job yields two such frames
    # per leaf (the raise site appears twice on the traceback). The job id
    # strings themselves obey the same max_string truncation.
    job_ids = {frame["locals"]["job_id"] for frame in job_frames}
    assert job_ids == {"'inner-on'+1", "'outer-le'+2"}

    for frame in job_frames:
        locals_ = frame["locals"]
        # Dunder locals are hidden, sunder locals stay visible by default.
        assert "__dunder_value" not in locals_
        assert locals_["_sunder_value"] == "'s'"
        # The 80-char payload is trimmed to the public max-string convention.
        assert locals_["payload"] == "'xxxxxxxx'" + "+72"

    # Truncation is not reserved for the outer stack: every string local in
    # every frame, including deep branch frames of nested groups, obeys the
    # same length limit.
    for stack in collect_stacks(shown):
        for frame in stack["frames"]:
            for value in frame.get("locals", {}).values():
                assert len(value) <= 20


def test_dict_transformer_locals_hide_sunder_in_branches() -> None:
    """
    Enabling locals_hide_sunder hides single-underscore locals in branch
    frames as well, while ordinary locals remain available.
    """
    try:
        raise build_batch_group(("sunder",))
    except Exception as error:
        result = tracebacks.ExceptionDictTransformer(
            show_locals=True,
            locals_hide_sunder=True,
        )((type(error), error, error.__traceback__))

    job_frame = next(
        frame
        for stack in collect_stacks(result)
        for frame in stack["frames"]
        if frame["name"] == "failing_job"
    )

    assert "_sunder_value" not in job_frame["locals"]
    assert "__dunder_value" not in job_frame["locals"]
    assert "job_id" in job_frame["locals"]


def test_dict_transformer_max_frames_limits_outer_stack() -> None:
    """
    max_frames bounds the outer group stack's output: once the group itself
    has a deep traceback, the middle frames are replaced by the public
    "Skipped frames: N" marker (empty filename, lineno -1), keeping the first
    and last frames -- while every branch remains fully attached.
    """
    max_frames = 4
    group = build_batch_group(("deep",))
    try:
        reraise(group, 5)
    except Exception as error:
        result = tracebacks.ExceptionDictTransformer(
            show_locals=False, max_frames=max_frames
        )((type(error), error, error.__traceback__))

    group_stack = result[0]
    assert group_stack["is_group"] is True

    marker = next(
        frame for frame in group_stack["frames"] if frame["lineno"] == -1
    )
    assert marker["filename"] == ""
    assert re.fullmatch(r"Skipped frames: \d+", marker["name"])
    assert int(marker["name"].rsplit(" ", 1)[1]) >= 1

    frames = group_stack["frames"]
    assert len(frames) == max_frames + 1
    assert frames[max_frames // 2] == marker
    # Head and tail of the original traceback are retained.
    assert frames[0]["lineno"] != -1
    assert frames[-1]["lineno"] != -1
    assert frames[-1]["name"] == "reraise"

    # Trimming frames must not trim the failure tree.
    assert [
        branch[0]["exc_value"] for branch in group_stack["exceptions"]
    ] == ["job deep failed"]


def test_max_frames_convention_applies_to_nested_branch_stacks() -> None:
    """
    The public max_frames contract is per *stack* ("Maximum number of frames
    in each stack"), so it must hold for the branch and cause/context stacks
    nested inside an exception group too, not only for the outer stack.

    This guards the failure mode where the outer summary is rendered
    correctly -- with its own "Skipped frames" marker -- while a deeply
    nested branch silently ignores the output-size limit. Each oversized
    stack must carry exactly one marker in the middle, report the number of
    removed frames, and keep its head and tail.
    """
    max_frames = 4
    group = build_batch_group(("deep",))
    try:
        reraise(group, 5)
    except Exception as error:
        untrimmed = tracebacks.extract(type(error), error, error.__traceback__)
        result = tracebacks.ExceptionDictTransformer(
            show_locals=False, max_frames=max_frames
        )((type(error), error, error.__traceback__))

    original_lengths = {
        (stack.exc_type, stack.exc_value): len(stack.frames)
        for stack in collect_stacks_from_trace(untrimmed)
    }

    for stack in collect_stacks(result):
        signature = (stack["exc_type"], stack["exc_value"])
        original_count = original_lengths[signature]
        frames = stack["frames"]
        markers = [frame for frame in frames if frame["lineno"] == -1]

        assert len(frames) <= max_frames + 1

        if original_count <= max_frames:
            assert markers == []
            assert len(frames) == original_count
            continue

        # Oversized stack: exactly one middle marker, head and tail retained.
        assert len(markers) == 1
        marker = frames[max_frames // 2]
        assert marker["filename"] == ""
        assert frames[0]["lineno"] != -1
        assert frames[-1]["lineno"] != -1

        half = max_frames // 2
        skipped = int(marker["name"].rsplit(" ", 1)[1])
        assert skipped == original_count - 2 * half
        assert marker["name"] == f"Skipped frames: {skipped}"


def test_trimming_keeps_branch_identities_and_causal_relationships() -> None:
    """
    Even when stacks are shortened, the failure tree itself is untouched:
    every branch with its type, message and explicit cause remains
    reconstructible after the transformer runs with a tight max_frames.
    """
    max_frames = 4
    try:
        raise build_group_with_cause()
    except Exception as error:
        result = tracebacks.ExceptionDictTransformer(
            show_locals=False, max_frames=max_frames
        )((type(error), error, error.__traceback__))

    group = result[0]
    assert group["is_group"] is True

    # Flattening branches *and* their causal stacks yields all three failures.
    assert [
        (stack["exc_type"], stack["is_cause"])
        for stack in collect_stacks(result)
        if stack["exc_type"] != "ExceptionGroup"
    ] == [
        ("ValueError", False),
        ("RuntimeError", True),
        ("KeyError", False),
    ]

    wrapper = find_stack(result, "ValueError", "wrapped branch failure")
    cause = find_stack(result, "RuntimeError", "deep branch failure")
    sibling = find_stack(result, "KeyError", "'plain sibling'")
    assert wrapper["is_cause"] is False
    assert cause["is_cause"] is True
    assert sibling["is_cause"] is False

    # Frames may be trimmed, but every stack that had frames keeps real code
    # locations at its head and tail (never an all-marker stack); stacks that
    # were already frame-less stay empty rather than gaining fake frames.
    for stack in collect_stacks(result):
        if not stack["frames"]:
            continue
        assert all(
            frame["lineno"] != -1
            for frame in (stack["frames"][0], stack["frames"][-1])
        )
