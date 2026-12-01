"""Runtime-owned state for one MicrodexThread."""

import asyncio
from _thread import LockType
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from typing import Any

from langgraph.graph.state import CompiledStateGraph

from microdex.agent.state import ToolCallState, ToolResult
from microdex.runtime.input_queue import InputQueue
from microdex.runtime.approval import ApprovalBroker
from microdex.runtime.execution import ToolExecutionAborted, TurnExecutionContext
from microdex.runtime.protocol import EventMsg
from microdex.runtime.session_io import SessionIo
from microdex.permissions import PermissionProfile
from microdex.tools.orchestrator import ToolOrchestrator


# Cleanup must not queue behind synchronous model requests on the event loop's
# default executor, otherwise a busy conversation can delay another interrupt.
_CLEANUP_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="microdex-reap")


@dataclass(slots=True)
class Session:
    id: str
    cwd: Path
    instructions: str
    graph: CompiledStateGraph
    io: SessionIo
    input_queue: InputQueue
    approval_broker: ApprovalBroker
    permissions: PermissionProfile
    tool_orchestrator: ToolOrchestrator
    scratch_directory: TemporaryDirectory[str]
    recursion_limit: int
    active_task: asyncio.Task[None] | None = field(default=None, init=False)
    active_submission_ids: list[str] = field(default_factory=list, init=False)
    closed: bool = field(default=False, init=False)
    _execution: TurnExecutionContext | None = field(default=None, init=False)
    _execution_lock: LockType = field(default_factory=Lock, init=False, repr=False)

    @property
    def graph_config(self) -> dict[str, Any]:
        return {
            "configurable": {"thread_id": self.id},
            "recursion_limit": self.recursion_limit,
        }

    async def emit(self, event: EventMsg) -> None:
        await self.io.emit(event)

    def begin_execution(self, turn_id: str) -> TurnExecutionContext:
        context = TurnExecutionContext(turn_id)
        with self._execution_lock:
            if self._execution is not None:
                raise RuntimeError("a turn execution context is already active")
            self._execution = context
        self.approval_broker.begin_turn(turn_id, context)
        return context

    def execution_context(self, turn_id: str) -> TurnExecutionContext:
        with self._execution_lock:
            context = self._execution
        if context is None or context.turn_id != turn_id:
            raise ToolExecutionAborted("turn is no longer active")
        context.check_cancelled()
        return context

    def check_cancelled(self, turn_id: str) -> None:
        self.execution_context(turn_id).check_cancelled()

    def execute_tool(self, call: ToolCallState, turn_id: str) -> ToolResult:
        return self.tool_orchestrator.execute(call, self.execution_context(turn_id))

    async def abort_active_execution(self) -> None:
        with self._execution_lock:
            context = self._execution
        if context is not None:
            context.close_gate()
            self.approval_broker.abort_turn(context.turn_id)
            await asyncio.get_running_loop().run_in_executor(
                _CLEANUP_EXECUTOR, context.cancel
            )

    async def finish_execution(self, context: TurnExecutionContext) -> None:
        context.close_gate()
        self.approval_broker.finish_turn(context.turn_id)
        cleanup = asyncio.get_running_loop().run_in_executor(
            _CLEANUP_EXECUTOR, context.close
        )
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            # Interrupt can race with normal completion while this finally
            # block is already reaping processes. Finish reaping before the
            # submission loop is allowed to start another RegularTask.
            await cleanup
            raise
        finally:
            with self._execution_lock:
                if self._execution is context:
                    self._execution = None

    def finish_submission_ids(self, fallback: str) -> list[str]:
        ids = self.active_submission_ids or [fallback]
        self.active_submission_ids = []
        return ids
