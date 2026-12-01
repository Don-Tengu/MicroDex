"""Execute one complete model-requested tool batch before resampling."""

from concurrent.futures import ThreadPoolExecutor
from collections.abc import Callable

from microdex.agent.state import (
    HistoryMessage,
    ToolCallState,
    ToolResult,
    TurnState,
)
from microdex.events import Emit, tool_end, tool_start
from microdex.tools.registry import is_parallel_safe

ToolExecutor = Callable[[ToolCallState, str], ToolResult]
TurnGuard = Callable[[str], None]


def tool_message(call: ToolCallState, result: ToolResult) -> HistoryMessage:
    return {
        "role": "tool",
        "content": result["output"],
        "tool_call_id": call["id"],
        "tool_calls": [],
    }


def record_tool_result(
    state: TurnState,
    call: ToolCallState,
    result: ToolResult,
) -> dict:
    """Compatibility helper for one result; the graph uses the batch form."""

    remaining = [
        pending for pending in state["pending_calls"] if pending["id"] != call["id"]
    ]
    return {
        "history": [tool_message(call, result)],
        "pending_calls": remaining,
        "needs_follow_up": True,
    }


def record_tool_results(
    calls: list[ToolCallState],
    results: list[ToolResult],
) -> dict:
    return {
        "history": [
            tool_message(call, result)
            for call, result in zip(calls, results, strict=True)
        ],
        "pending_calls": [],
        "needs_follow_up": True,
    }


def tools_node(
    state: TurnState,
    emit: Emit,
    execute: ToolExecutor | None = None,
    check_cancelled: TurnGuard | None = None,
) -> dict:
    """Schedule a batch; runtime callbacks own all authority and execution."""

    calls = list(state["pending_calls"])
    results: list[ToolResult] = []

    def guard() -> None:
        if check_cancelled is not None:
            check_cancelled(state["turn_id"])

    def dispatch(call: ToolCallState) -> ToolResult:
        guard()
        if execute is None:
            return {
                "ok": False,
                "output": "sandbox_unavailable: tools require a session ToolOrchestrator",
            }
        result = execute(call, state["turn_id"])
        guard()
        return result

    index = 0
    while index < len(calls):
        guard()
        if not is_parallel_safe(calls[index]["name"]):
            call = calls[index]
            emit(tool_start(call))
            result = dispatch(call)
            emit(tool_end(call, result))
            results.append(result)
            index += 1
            continue

        end = index
        while end < len(calls) and is_parallel_safe(calls[end]["name"]):
            end += 1
        batch = calls[index:end]
        for call in batch:
            emit(tool_start(call))
        with ThreadPoolExecutor(max_workers=min(8, len(batch))) as pool:
            batch_results = list(pool.map(dispatch, batch))
        guard()
        for call, result in zip(batch, batch_results, strict=True):
            emit(tool_end(call, result))
        results.extend(batch_results)
        index = end

    guard()
    return record_tool_results(calls, results)
