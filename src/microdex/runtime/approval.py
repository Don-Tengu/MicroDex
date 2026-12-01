"""Runtime-owned, turn-bound approval waiters for frozen tool actions."""

from __future__ import annotations

import asyncio
from concurrent.futures import CancelledError as FutureCancelledError, Future
from copy import deepcopy
from dataclasses import dataclass
from enum import Enum
from threading import Lock
from typing import TYPE_CHECKING, Any
import uuid

from microdex.agent.state import ToolCallState
from microdex.runtime.protocol import EventMsg, event_msg
from microdex.runtime.session_io import SessionIo

if TYPE_CHECKING:
    from microdex.runtime.execution import TurnExecutionContext


class ApprovalOutcome(str, Enum):
    APPROVED = "approved"
    DENIED = "denied"
    ABORTED = "aborted"


@dataclass(slots=True)
class _PendingApproval:
    turn_id: str
    context: TurnExecutionContext
    future: Future[ApprovalOutcome]
    event: EventMsg


class ApprovalBroker:
    """Bridge graph workers to decisions submitted through SessionIo.

    Lock order is the execution-context gate, then the broker lock. Neither
    lock is held while a worker waits for an event-loop coroutine or decision.
    """

    def __init__(
        self,
        thread_id: str,
        io: SessionIo,
        cwd: str,
        *,
        can_prompt_approval: bool = False,
    ) -> None:
        self._thread_id = thread_id
        self._io = io
        self._cwd = cwd
        self._loop = asyncio.get_running_loop()
        self.can_prompt_approval = can_prompt_approval
        self._pending: dict[str, _PendingApproval] = {}
        self._turns: dict[str, TurnExecutionContext] = {}
        self._lock = Lock()
        self._closed = False

    def begin_turn(self, turn_id: str, context: TurnExecutionContext) -> None:
        with context.lock:
            with self._lock:
                if self._closed or context.cancelled:
                    return
                self._turns[turn_id] = context

    def request(
        self,
        call: ToolCallState,
        turn_id: str,
        *,
        requested_permissions: dict[str, Any],
        reason: str,
        cwd: str,
        context: TurnExecutionContext,
    ) -> ApprovalOutcome:
        """Register a unique request before publishing its immutable details."""

        approval_id = uuid.uuid4().hex
        event = event_msg(
            "tool_approval_requested",
            thread_id=self._thread_id,
            turn_id=turn_id,
            tool_name=call["name"],
            tool_call_id=call["id"],
            approval_id=approval_id,
            tool_arguments=deepcopy(call["arguments"]),
            requested_permissions=deepcopy(requested_permissions),
            reason=reason,
            cwd=cwd or self._cwd,
            ok=False,
        )
        pending = _PendingApproval(turn_id, context, Future(), event)
        with context.lock:
            with self._lock:
                if (
                    self._closed
                    or context.cancelled
                    or self._turns.get(turn_id) is not context
                ):
                    return ApprovalOutcome.ABORTED
                if not self.can_prompt_approval:
                    self._emit_resolution(event, ApprovalOutcome.DENIED, "approval_unavailable")
                    return ApprovalOutcome.DENIED
                self._pending[approval_id] = pending
        try:
            asyncio.run_coroutine_threadsafe(
                self._publish_if_active(approval_id, pending), self._loop
            ).result()
            return pending.future.result()
        except (RuntimeError, asyncio.CancelledError, FutureCancelledError):
            return ApprovalOutcome.ABORTED
        finally:
            with self._lock:
                if self._pending.get(approval_id) is pending:
                    del self._pending[approval_id]

    async def _publish_if_active(
        self, approval_id: str, pending: _PendingApproval
    ) -> None:
        with pending.context.lock:
            with self._lock:
                active = (
                    not self._closed
                    and not pending.context.cancelled
                    and self._turns.get(pending.turn_id) is pending.context
                    and self._pending.get(approval_id) is pending
                    and not pending.future.done()
                )
                if not active:
                    if not pending.future.done():
                        pending.future.set_result(ApprovalOutcome.ABORTED)
                    return
            # SessionIo has an unbounded queue: its put does not suspend.
            await self._io.emit(pending.event)

    def resolve(self, approval_id: str, turn_id: str, approved: bool) -> bool:
        if not isinstance(approved, bool):
            return False
        with self._lock:
            pending = self._pending.get(approval_id)
        if pending is None or pending.turn_id != turn_id:
            return False
        with pending.context.lock:
            with self._lock:
                if (
                    self._closed
                    or pending.context.cancelled
                    or self._turns.get(turn_id) is not pending.context
                    or self._pending.get(approval_id) is not pending
                    or pending.future.done()
                ):
                    return False
                outcome = ApprovalOutcome.APPROVED if approved else ApprovalOutcome.DENIED
                del self._pending[approval_id]
                pending.future.set_result(outcome)
            self._emit_resolution(pending.event, outcome)
        return True

    def abort_turn(self, turn_id: str) -> None:
        with self._lock:
            context = self._turns.get(turn_id)
        if context is None:
            return
        with context.lock:
            with self._lock:
                self._turns.pop(turn_id, None)
                pending = [
                    (key, item)
                    for key, item in self._pending.items()
                    if item.turn_id == turn_id
                ]
                for key, item in pending:
                    del self._pending[key]
                    if not item.future.done():
                        item.future.set_result(ApprovalOutcome.ABORTED)
            for _, item in pending:
                self._emit_resolution(item.event, ApprovalOutcome.ABORTED)

    def finish_turn(self, turn_id: str) -> None:
        """Discard any leftover waiters; grants never outlive one tool call."""

        self.abort_turn(turn_id)

    def reject_pending(self, *, close: bool = False) -> None:
        with self._lock:
            if close:
                self._closed = True
            turn_ids = list(self._turns)
        for turn_id in turn_ids:
            self.abort_turn(turn_id)

    def _emit_resolution(
        self, request: EventMsg, outcome: ApprovalOutcome, reason: str = ""
    ) -> None:
        event = event_msg(
            "tool_approval_resolved",
            thread_id=self._thread_id,
            turn_id=request["turn_id"],
            tool_name=request["tool_name"],
            tool_call_id=request["tool_call_id"],
            approval_id=request["approval_id"],
            reason=reason or outcome.value,
            ok=outcome is ApprovalOutcome.APPROVED,
        )
        try:
            self._loop.call_soon_threadsafe(
                lambda: asyncio.create_task(self._io.emit(event))
            )
        except RuntimeError:
            pass
