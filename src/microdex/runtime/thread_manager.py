"""Create and own multiple independent MicrodexThread instances."""

import asyncio
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory

from microdex.agent.graph import build_turn_graph
from microdex.client import ModelClient, ScriptedModelClient
from microdex.constants import RECURSION_LIMIT
from microdex.context.agents_md import load_project_instructions
from microdex.permissions import PermissionConfig, PermissionProfile
from microdex.runtime.input_queue import InputQueue
from microdex.runtime.control_plane import secure_import_search_path
from microdex.runtime.approval import ApprovalBroker
from microdex.runtime.session import Session
from microdex.runtime.session_io import SessionIo
from microdex.runtime.submission_loop import submission_loop
from microdex.runtime.thread import MicrodexThread
from microdex.sandboxing.seatbelt import SeatbeltBackend
from microdex.tools.orchestrator import ToolOrchestrator


class ThreadManager:
    """Registry and lifecycle owner for live conversations."""

    def __init__(
        self,
        model_client: ModelClient | ScriptedModelClient,
        *,
        checkpointer=None,
        recursion_limit: int = RECURSION_LIMIT,
        permission_config: PermissionConfig | None = None,
        can_prompt_approval: bool = False,
        protected_paths: tuple[Path, ...] = (),
    ) -> None:
        secure_import_search_path()
        self._model_client = model_client
        self._checkpointer = checkpointer
        self._recursion_limit = recursion_limit
        self._permission_config = permission_config or PermissionConfig()
        self._can_prompt_approval = can_prompt_approval
        checkpoint_path = getattr(checkpointer, "microdex_checkpoint_path", None)
        self._protected_paths = tuple(protected_paths) + (
            (Path(checkpoint_path),) if checkpoint_path is not None else ()
        )
        self._threads: dict[str, MicrodexThread] = {}
        self._lock = asyncio.Lock()

    async def create_thread(
        self,
        cwd: Path | str,
        *,
        thread_id: str | None = None,
    ) -> MicrodexThread:
        resolved = Path(cwd).expanduser().resolve()
        if not resolved.is_dir():
            raise NotADirectoryError(resolved)
        identity = thread_id or uuid.uuid4().hex

        async with self._lock:
            existing = self._threads.get(identity)
            if existing is not None:
                return existing

            backend = SeatbeltBackend()
            backend.check_available()
            scratch = TemporaryDirectory(
                prefix="microdex-session-", ignore_cleanup_errors=True
            )
            try:
                permissions = PermissionProfile.create(
                    resolved,
                    Path(scratch.name),
                    self._permission_config,
                    protected_paths=self._protected_paths,
                )
                io = SessionIo()
                input_queue = InputQueue()
                approval_broker = ApprovalBroker(
                    identity,
                    io,
                    str(resolved),
                    can_prompt_approval=self._can_prompt_approval,
                )
                orchestrator = ToolOrchestrator(
                    permissions, approval_broker, backend=backend
                )
                # Runtime callbacks close over the Session; no live objects enter
                # the serializable graph state or its checkpoint.
                graph = build_turn_graph(
                    self._model_client,
                    checkpointer=self._checkpointer,
                    drain_pending_inputs=input_queue.drain,
                    execute_tool=lambda call, turn_id: session.execute_tool(call, turn_id),
                    check_cancelled=lambda turn_id: session.check_cancelled(turn_id),
                )
                session = Session(
                    id=identity,
                    cwd=resolved,
                    instructions=load_project_instructions(resolved),
                    graph=graph,
                    io=io,
                    input_queue=input_queue,
                    approval_broker=approval_broker,
                    permissions=permissions,
                    tool_orchestrator=orchestrator,
                    scratch_directory=scratch,
                    recursion_limit=self._recursion_limit,
                )
            except BaseException:
                scratch.cleanup()
                raise
            loop_task = asyncio.create_task(
                submission_loop(session),
                name=f"microdex-submissions-{identity}",
            )
            thread = MicrodexThread(session, io, loop_task)
            self._threads[identity] = thread
            return thread

    def get_thread(self, thread_id: str) -> MicrodexThread | None:
        return self._threads.get(thread_id)

    async def shutdown_thread(self, thread_id: str) -> None:
        async with self._lock:
            thread = self._threads.pop(thread_id, None)
        if thread is not None:
            await thread.shutdown()

    async def shutdown_all(self) -> None:
        async with self._lock:
            threads = list(self._threads.values())
            self._threads.clear()
        await asyncio.gather(*(thread.shutdown() for thread in threads))
