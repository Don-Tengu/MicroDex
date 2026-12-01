"""Turn-owned cancellation gates and bounded subprocess supervision."""

from dataclasses import dataclass
from pathlib import Path
import os
import selectors
import signal
import subprocess
import threading
import time

from microdex import constants


class ToolExecutionAborted(Exception):
    """The owning turn has stopped; do not resample from this observation."""


class TurnExecutionContext:
    """Keep dispatch and process registration atomic with cancellation."""

    def __init__(self, turn_id: str) -> None:
        self.turn_id = turn_id
        self.lock = threading.RLock()
        self._cancelled = False
        self._processes: dict[int, subprocess.Popen[bytes]] = {}

    @property
    def cancelled(self) -> bool:
        with self.lock:
            return self._cancelled

    def check_cancelled(self) -> None:
        if self.cancelled:
            raise ToolExecutionAborted("turn execution was cancelled")

    def close_gate(self) -> None:
        with self.lock:
            self._cancelled = True

    def spawn(
        self,
        argv: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        has_input: bool = False,
    ) -> subprocess.Popen[bytes]:
        with self.lock:
            self.check_cancelled()
            process = subprocess.Popen(
                argv,
                cwd=cwd,
                env=env,
                stdin=subprocess.PIPE if has_input else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                close_fds=True,
                start_new_session=True,
            )
            self._processes[process.pid] = process
            return process

    def unregister(self, process: subprocess.Popen[bytes]) -> None:
        with self.lock:
            self._processes.pop(process.pid, None)

    def cancel(self) -> None:
        with self.lock:
            self._cancelled = True
            processes = list(self._processes.values())
        for process in processes:
            signal_process_group(process, signal.SIGTERM)
        deadline = time.monotonic() + 0.1
        for process in processes:
            try:
                process.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                pass
        for process in processes:
            signal_process_group(process, signal.SIGKILL)
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass

    def close(self) -> None:
        """Prevent late workers from dispatching and clean up surviving children."""

        self.cancel()


def signal_process_group(process: subprocess.Popen[bytes], sig: int) -> None:
    try:
        os.killpg(process.pid, sig)
    except ProcessLookupError:
        pass


@dataclass(frozen=True, slots=True)
class ProcessOutput:
    returncode: int
    stdout: bytes
    stderr: bytes
    truncated: bool = False
    timed_out: bool = False

    @property
    def text(self) -> str:
        output = (self.stdout + self.stderr).decode("utf-8", errors="replace")
        if self.truncated:
            output += constants.TRUNCATION_MARKER
        return output


def run_process(
    context: TurnExecutionContext,
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    input_data: bytes | None = None,
    output_limit: int | None = None,
) -> ProcessOutput:
    """Drain both pipes continuously while bounding retained output and time."""

    process = context.spawn(argv, cwd=cwd, env=env, has_input=input_data is not None)
    limit = constants.EXEC_OUTPUT_CAP_BYTES if output_limit is None else output_limit
    retained: dict[str, bytearray] = {"stdout": bytearray(), "stderr": bytearray()}
    retained_size = 0
    truncated = False
    timed_out = False
    started = time.monotonic()
    stop_drain_at: float | None = None

    def send_input() -> None:
        try:
            if process.stdin is not None:
                process.stdin.write(input_data or b"")
                process.stdin.close()
        except (BrokenPipeError, OSError, ValueError):
            pass

    writer = None
    if input_data is not None:
        writer = threading.Thread(target=send_input, daemon=True)
        writer.start()

    selector = selectors.DefaultSelector()
    try:
        for name, stream in (("stdout", process.stdout), ("stderr", process.stderr)):
            if stream is not None:
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, selectors.EVENT_READ, name)
        while selector.get_map() or process.poll() is None:
            context.check_cancelled()
            now = time.monotonic()
            if not timed_out and now - started >= constants.EXEC_TIMEOUT_SECONDS:
                timed_out = True
                signal_process_group(process, signal.SIGKILL)
                stop_drain_at = now + 0.2
            if stop_drain_at is not None and now >= stop_drain_at:
                break
            for key, _ in selector.select(timeout=0.05):
                try:
                    data = os.read(key.fileobj.fileno(), 65536)
                except BlockingIOError:
                    continue
                if not data:
                    selector.unregister(key.fileobj)
                    continue
                remaining = max(0, limit - retained_size)
                kept = data[:remaining]
                retained[key.data].extend(kept)
                retained_size += len(kept)
                truncated = truncated or len(kept) < len(data)
        try:
            returncode = process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            signal_process_group(process, signal.SIGKILL)
            returncode = -signal.SIGKILL
        context.check_cancelled()
        return ProcessOutput(
            returncode=returncode,
            stdout=bytes(retained["stdout"]),
            stderr=bytes(retained["stderr"]),
            truncated=truncated,
            timed_out=timed_out,
        )
    finally:
        selector.close()
        # Background jobs are not a supported tool capability.
        signal_process_group(process, signal.SIGKILL)
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                stream.close()
        if writer is not None:
            writer.join(timeout=0.1)
        context.unregister(process)
