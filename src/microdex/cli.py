"""Command-line application for the Microdex session runtime."""

import argparse
import asyncio
import contextlib
import os
import re
import shutil
import subprocess
import sys
import uuid
from collections.abc import Callable
from pathlib import Path

from microdex import openai_oauth
from microdex.client import ModelClient
from microdex.oauth import OAuthError, auth_path, delete_auth, login
from microdex.persistence.checkpointer import open_async_checkpointer
from microdex.permissions import PermissionConfig
from microdex.runtime.protocol import EventMsg
from microdex.runtime.thread import MicrodexThread
from microdex.runtime.thread_manager import ThreadManager


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Codex-style coding-agent session with a submission loop."
    )
    _add_runtime_arguments(parser)
    parser.set_defaults(command=None, prompt=None)

    commands = parser.add_subparsers(dest="command")
    exec_parser = commands.add_parser(
        "exec",
        help="Run one headless task and exit",
        description="Submit one prompt to Microdex, print the response, and exit.",
    )
    _add_runtime_arguments(exec_parser, suppress_defaults=True)
    exec_parser.add_argument("prompt", help="Task prompt")
    for command in ("login", "logout"):
        auth_parser = commands.add_parser(
            command,
            help="Sign in with a subscription" if command == "login" else "Remove a saved login",
        )
        auth_parser.add_argument(
            "--provider",
            choices=("xai", "openai"),
            default=argparse.SUPPRESS,
            help="Login provider: xAI/SuperGrok or OpenAI/ChatGPT",
        )
    args = parser.parse_args(argv)
    if args.provider not in {"xai", "openai"}:
        parser.error("MICRODEX_PROVIDER must be 'xai' or 'openai'")
    return args


def _default_provider() -> str:
    """Prefer an explicit environment setting, then the saved ChatGPT login."""

    return os.environ.get("MICRODEX_PROVIDER") or (
        "openai" if openai_oauth.has_login() else "xai"
    )


def _add_runtime_arguments(
    parser: argparse.ArgumentParser,
    *,
    suppress_defaults: bool = False,
) -> None:
    default = argparse.SUPPRESS if suppress_defaults else None
    parser.add_argument(
        "--cwd",
        type=Path,
        default=argparse.SUPPRESS if suppress_defaults else Path.cwd(),
        help="Working directory given to the tools",
    )
    parser.add_argument(
        "--checkpoint",
        type=Path,
        default=default,
        help="SQLite checkpoint file (defaults to the Git repository's .microdex directory)",
    )
    parser.add_argument(
        "--thread",
        default=argparse.SUPPRESS if suppress_defaults else "",
        help="Conversation id. Reuse it to continue checkpointed history.",
    )
    parser.add_argument(
        "--plain",
        action="store_true",
        default=argparse.SUPPRESS if suppress_defaults else False,
        help="Use the basic line-oriented CLI instead of the TypeScript TUI",
    )
    parser.add_argument("--model", default=default, help="Model name")
    parser.add_argument(
        "--provider",
        choices=("xai", "openai"),
        default=argparse.SUPPRESS if suppress_defaults else _default_provider(),
        help="Model provider (default: saved OpenAI login, otherwise xai; MICRODEX_PROVIDER overrides)",
    )
    parser.add_argument(
        "--sandbox", choices=("workspace-write", "read-only"),
        default=argparse.SUPPRESS if suppress_defaults else "workspace-write",
        help="OS filesystem policy for tools (macOS only)",
    )
    parser.add_argument(
        "--ask-for-approval", choices=("on-request", "untrusted", "never"),
        default=argparse.SUPPRESS if suppress_defaults else "on-request",
        help="When to ask for tool approval (default: on-request)",
    )
    parser.add_argument(
        "--writable-root", action="append", type=Path,
        default=argparse.SUPPRESS if suppress_defaults else [],
        help="Additional base writable directory; may be repeated",
    )
    parser.add_argument(
        "--deny-read", action="append", type=Path,
        default=argparse.SUPPRESS if suppress_defaults else [],
        help="Additional sensitive path denied to tools; may be repeated",
    )
    parser.add_argument(
        "--network", choices=("restricted", "enabled"),
        default=argparse.SUPPRESS if suppress_defaults else "restricted",
        help="Base IP network access for tools (default: restricted)",
    )


def print_event(event: EventMsg) -> None:
    kind = event["kind"]
    if kind == "agent_message_content_delta":
        print(event["text"], end="", flush=True)
    elif kind == "reasoning_content_delta":
        # Summary only. Raw thought stays in history; Codex hides it unless
        # show_raw_agent_reasoning is set.
        print(event["text"], end="", file=sys.stderr, flush=True)
    elif kind == "tool_start":
        print(f"\n[tool] {event['tool_name']}", file=sys.stderr)
    elif kind == "tool_end":
        status = "ok" if event["ok"] else "error"
        print(f"[tool] {event['tool_name']} {status}", file=sys.stderr)
    elif kind == "tool_approval_requested":
        print(
            f"\n[approval required] {event['tool_name']} "
            f"approval_id={event.get('approval_id', '')}",
            file=sys.stderr,
        )
        if event.get("cwd"):
            print(f"  cwd: {event['cwd']}", file=sys.stderr)
        if event.get("reason"):
            print(f"  reason: {event['reason']}", file=sys.stderr)
        _print_permission_delta(event.get("requested_permissions", {}))
        arguments = event.get("tool_arguments", {})
        if event["tool_name"] == "exec_command":
            print(f"  command: {arguments.get('cmd', '')}", file=sys.stderr)
            if arguments.get("workdir"):
                print(f"  workdir: {arguments['workdir']}", file=sys.stderr)
        elif event["tool_name"] == "apply_patch":
            print(arguments.get("patch", ""), file=sys.stderr)
        else:
            print(arguments, file=sys.stderr)
    elif kind == "input_queued":
        print("[input queued for the active turn]", file=sys.stderr)
    elif kind == "error":
        print(f"\n[error] {event['text']}", file=sys.stderr)
    elif kind == "turn_aborted":
        reason = event.get("reason", "aborted")
        print(f"\n[turn aborted: {reason}]", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    _load_dotenv(Path(".env"))
    args_list = list(sys.argv[1:] if argv is None else argv)
    args = parse_args(args_list)
    if args.command == "login":
        return _login(args.provider)
    if args.command == "logout":
        return _logout(args.provider)
    cwd = args.cwd.expanduser().resolve()
    if not cwd.is_dir():
        print(f"Working directory not found: {cwd}", file=sys.stderr)
        return 2
    if args.checkpoint is None:
        args.checkpoint = _default_checkpoint_path(cwd)
    if (
        args.prompt is None
        and not args.plain
        and not args.thread
        and sys.stdin.isatty()
        and sys.stdout.isatty()
    ):
        return _launch_tui(args, cwd)
    try:
        return asyncio.run(_run(args, cwd))
    except KeyboardInterrupt:
        print("\n[interrupted]", file=sys.stderr)
        return 130
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"Could not start Microdex: {exc}", file=sys.stderr)
        return 2


def _launch_tui(args: argparse.Namespace, cwd: Path) -> int:
    """Start the TypeScript terminal UI; Python remains the runtime owner."""

    node = shutil.which("node")
    if node is None:
        print(
            "The Microdex TUI requires Node.js 22.6 or newer. "
            "Install Node.js or run with --plain.",
            file=sys.stderr,
        )
        return 2

    try:
        result = subprocess.run(
            [node, "--version"], capture_output=True, text=True, check=True
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"Could not check the Node.js version: {exc}", file=sys.stderr)
        return 2
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.\d+.*", result.stdout.strip())
    if not match or (int(match.group(1)), int(match.group(2))) < (22, 6):
        print(
            f"The Microdex TUI needs Node.js 22.6 or newer; "
            f"found {result.stdout.strip() or 'unknown'}. "
            "Run with --plain to use the line-oriented CLI.",
            file=sys.stderr,
        )
        return 2

    entry = Path(__file__).parent / "tui" / "main.ts"
    if not entry.is_file():
        print(
            f"Microdex TUI source is missing from this installation: {entry}",
            file=sys.stderr,
        )
        return 2
    command = [
        node,
        "--experimental-strip-types",
        "--disable-warning=ExperimentalWarning",
        str(entry),
        "--cwd",
        str(cwd),
        "--checkpoint",
        str(args.checkpoint.expanduser().resolve()),
        "--provider",
        args.provider,
    ]
    if args.model:
        command.extend(["--model", args.model])
    command.extend(_permission_arguments(args))
    environment = os.environ.copy()
    for name in ("MICRODEX_AUTH_FILE", "MICRODEX_OPENAI_AUTH_FILE"):
        if environment.get(name):
            # The bridge starts in the selected project, not necessarily the
            # directory where this CLI resolved a credential override.
            environment[name] = str(Path(environment[name]).expanduser().resolve())
    environment["MICRODEX_BRIDGE_PYTHON"] = sys.executable
    try:
        return subprocess.call(command, cwd=Path.cwd(), env=environment)
    except OSError as exc:
        print(f"Could not start the Microdex TUI: {exc}", file=sys.stderr)
        return 2


def _default_checkpoint_path(cwd: Path) -> Path:
    """Use one checkpoint database for a repository and its linked worktrees."""

    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return cwd / ".microdex" / "checkpoints.sqlite"
    common_dir = Path(result.stdout.strip())
    if not common_dir.is_absolute():
        common_dir = (cwd / common_dir).resolve()
    return common_dir.parent / ".microdex" / "checkpoints.sqlite"


async def _run(args: argparse.Namespace, cwd: Path) -> int:
    thread_id = args.thread or uuid.uuid4().hex
    model_client = ModelClient(model=args.model, provider=args.provider)
    async with open_async_checkpointer(args.checkpoint) as saver:
        manager = ThreadManager(
            model_client,
            checkpointer=saver,
            permission_config=_permission_config(args),
            can_prompt_approval=sys.stdin.isatty(),
            protected_paths=(args.checkpoint.expanduser().resolve(),),
        )
        thread = await manager.create_thread(cwd, thread_id=thread_id)
        try:
            if args.prompt is not None:
                return 0 if await submit_and_render(thread, args.prompt) else 1
            return await interactive_session(thread)
        finally:
            await manager.shutdown_all()


async def submit_and_render(thread: MicrodexThread, text: str) -> bool:
    """Submit through SessionIo and render until that RegularTask terminates."""

    submission_id = await thread.start_turn(text)
    printed_text = False
    while True:
        event = await thread.next_event()
        print_event(event)
        if event["kind"] == "tool_approval_requested":
            await _answer_one_shot_approval(thread, event)
        printed_text = printed_text or (event["kind"] == "agent_message_content_delta")
        if (
            event["kind"] in {"turn_completed", "turn_aborted"}
            and event["submission_id"] == submission_id
        ):
            if printed_text:
                print()
            return event["kind"] == "turn_completed"


async def _answer_one_shot_approval(thread: MicrodexThread, event: EventMsg) -> None:
    if not sys.stdin.isatty():
        print(
            "[tool approval denied: an interactive terminal is required]",
            file=sys.stderr,
        )
        await thread.approve_tool(event["approval_id"], event["turn_id"], False)
        return
    answer = await asyncio.to_thread(input, "Approve this tool call? [y/N] ")
    approved = answer.strip().lower() in {"y", "yes"}
    await thread.approve_tool(event["approval_id"], event["turn_id"], approved)
    if not approved:
        print("[tool call denied]", file=sys.stderr)


async def interactive_session(
    thread: MicrodexThread,
    read_line: Callable[[str], str] | None = None,
) -> int:
    print(f"thread {thread.id}", file=sys.stderr)
    print(
        "Enter sends input; /approve and /deny answer tool requests; "
        "/interrupt cancels the active task; /exit quits.",
        file=sys.stderr,
    )
    pending_approvals: dict[str, EventMsg] = {}
    event_task = asyncio.create_task(
        _render_interactive_events(thread, pending_approvals),
        name=f"microdex-cli-events-{thread.id}",
    )
    reader = read_line or input
    try:
        while True:
            try:
                if read_line is None:
                    line = await _read_interactive_line("› ")
                else:
                    line = await asyncio.to_thread(reader, "› ")
            except EOFError:
                print(file=sys.stderr)
                return 0
            except KeyboardInterrupt:
                await thread.interrupt()
                continue
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if task is None or task.cancelling() == 0:
                    raise
                task.uncancel()
                await thread.interrupt()
                continue
            text = line.strip()
            if not text:
                continue
            if text in {"/exit", "/quit"}:
                return 0
            if text in {"/interrupt", "/cancel"}:
                await thread.interrupt()
                continue
            if pending_approvals and text.lower() in {"/approve", "yes", "y"}:
                approval_id = next(iter(pending_approvals))
                request = pending_approvals.pop(approval_id)
                await thread.approve_tool(approval_id, request["turn_id"], True)
                continue
            if pending_approvals and text.lower() in {"/deny", "no", "n"}:
                approval_id = next(iter(pending_approvals))
                request = pending_approvals.pop(approval_id)
                await thread.approve_tool(approval_id, request["turn_id"], False)
                continue
            await thread.start_turn(text)
    finally:
        event_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await event_task


async def _read_interactive_line(prompt: str) -> str:
    """Read terminal input without leaving a worker blocked after Ctrl+C."""

    if not sys.stdin.isatty():
        return await asyncio.to_thread(input, prompt)

    print(prompt, end="", flush=True)
    loop = asyncio.get_running_loop()
    future: asyncio.Future[str] = loop.create_future()
    file_descriptor = sys.stdin.fileno()

    def read_ready() -> None:
        if future.done():
            return
        try:
            future.set_result(sys.stdin.readline())
        except Exception as exc:
            future.set_exception(exc)

    loop.add_reader(file_descriptor, read_ready)
    try:
        line = await future
    finally:
        loop.remove_reader(file_descriptor)
    if line == "":
        raise EOFError
    return line.rstrip("\r\n")


async def _render_interactive_events(
    thread: MicrodexThread,
    pending_approvals: dict[str, EventMsg],
) -> None:
    while True:
        event = await thread.next_event()
        if event["kind"] == "tool_approval_requested":
            approval_id = event["approval_id"]
            if not sys.stdin.isatty():
                print(
                    "[tool approval denied: an interactive terminal is required]",
                    file=sys.stderr,
                )
                await thread.approve_tool(approval_id, event["turn_id"], False)
            else:
                pending_approvals[approval_id] = event
        elif event["kind"] == "tool_approval_resolved":
            pending_approvals.pop(event.get("approval_id", ""), None)
        elif event["kind"] in {"turn_completed", "turn_aborted"}:
            for approval_id, request in list(pending_approvals.items()):
                if request["turn_id"] == event["turn_id"]:
                    pending_approvals.pop(approval_id, None)
        print_event(event)
        if event["kind"] == "tool_approval_requested" and sys.stdin.isatty():
            print("Type /approve or /deny at the prompt.", file=sys.stderr)
        if event["kind"] == "session_closed":
            pending_approvals.clear()
            return


def _permission_config(args: argparse.Namespace) -> PermissionConfig:
    return PermissionConfig(
        sandbox=getattr(args, "sandbox", "workspace-write"),
        approval_policy=getattr(args, "ask_for_approval", "on-request"),
        writable_roots=tuple(getattr(args, "writable_root", [])),
        deny_read=tuple(getattr(args, "deny_read", [])),
        network_access=getattr(args, "network", "restricted") == "enabled",
    )


def _permission_arguments(args: argparse.Namespace) -> list[str]:
    values = [
        "--sandbox", args.sandbox,
        "--ask-for-approval", args.ask_for_approval,
        "--network", args.network,
    ]
    for path in args.writable_root:
        values.extend(["--writable-root", str(path)])
    for path in args.deny_read:
        values.extend(["--deny-read", str(path)])
    return values


def _print_permission_delta(permissions: dict) -> None:
    for grant in permissions.get("write_paths", []):
        if isinstance(grant, dict):
            scope = "directory subtree" if grant.get("recursive") else "single path"
            print(f"  additional write ({scope}): {grant.get('path', '')}", file=sys.stderr)
    if permissions.get("network_access"):
        print(
            "  additional network: outbound IP access for this invocation and its children",
            file=sys.stderr,
        )


def run_session(
    on_turn: Callable[[str], None],
    thread_id: str,
    read_line: Callable[[str], str] = input,
) -> int:
    """Compatibility helper for synchronous embedding.

    The production CLI above uses ThreadManager and SessionIo. This helper
    remains for small callers that already provide their own submission
    callback.
    """

    print(f"thread {thread_id}", file=sys.stderr)
    print("empty line is ignored, /exit quits", file=sys.stderr)
    while True:
        try:
            line = read_line("› ")
        except EOFError:
            print(file=sys.stderr)
            return 0
        except KeyboardInterrupt:
            print(file=sys.stderr)
            return 0
        text = line.strip()
        if not text:
            continue
        if text in {"/exit", "/quit"}:
            return 0
        try:
            on_turn(text)
        except KeyboardInterrupt:
            print("\n[interrupted]", file=sys.stderr)
        except Exception as exc:
            print(f"\n[error] {exc}", file=sys.stderr)


def _login(provider: str = "xai") -> int:
    try:
        path = openai_oauth.login() if provider == "openai" else login()
    except KeyboardInterrupt:
        print("\n[login cancelled]", file=sys.stderr)
        return 130
    except (OAuthError, OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    name = "OpenAI / ChatGPT" if provider == "openai" else "xAI / SuperGrok"
    print(f"Signed in to {name}. Saved {path}", file=sys.stderr)
    command = "microdex" if _default_provider() == provider else f"microdex --provider {provider}"
    print(f"Start Microdex with: {command}", file=sys.stderr)
    if provider == "openai" and os.environ.get("OPENAI_API_KEY"):
        print(
            "OPENAI_API_KEY is set and takes priority over this login. "
            "Unset it to use your ChatGPT subscription.",
            file=sys.stderr,
        )
    return 0


def _logout(provider: str = "xai") -> int:
    path = openai_oauth.auth_path() if provider == "openai" else auth_path()
    try:
        removed = openai_oauth.delete_auth() if provider == "openai" else delete_auth()
    except (OAuthError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if removed:
        print(f"Removed {path}", file=sys.stderr)
    else:
        print("No saved login.", file=sys.stderr)
    return 0


def _load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))
