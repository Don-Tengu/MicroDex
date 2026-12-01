# Microdex

Microdex is a compact Codex-style coding-agent runtime implemented with
Python, asyncio, and LangGraph. The repository now contains the actual
three-layer loop rather than only a sample/tools graph.

## The loop

```mermaid
flowchart TD
  tui["Node TUI process<br/>keyboard and render"]
  serve["coroutine serve<br/>readline blocks pool thread asyncio_0"]
  subq["submissions<br/>asyncio.Queue, one per Session"]
  sloop["coroutine submission_loop<br/>wait for recv_submission or active_task"]
  rtask["coroutine RegularTask.run<br/>while pending"]
  rturn["await run_turn<br/>same Task, not a new coroutine"]
  worker["pool thread<br/>sample streams HTTP, tools run the batch"]
  streamq["LangGraph AsyncQueue"]
  evq["events<br/>asyncio.Queue, one per Session"]
  fwd["coroutine _forward_events"]
  iq["InputQueue<br/>deque plus Lock"]

  tui -->|"stdin JSON"| serve
  serve -->|"start_turn"| subq --> sloop
  sloop -->|"active_task is None"| rtask
  sloop -->|"task already running"| iq
  rtask --> rturn --> worker
  worker -->|"call_soon_threadsafe"| streamq -->|"wake astream"| rturn
  rturn -->|"session.emit"| evq
  sloop --> evq
  worker -->|"approval via run_coroutine_threadsafe"| evq
  evq --> fwd -->|"stdout JSON"| tui
  iq -->|"drain_input, while pending, or reap"| rturn
```

One MicrodexThread is one conversation, not one operating-system thread. It
owns one Session. A Session runs one long-lived submission_loop and at most one
RegularTask at a time. `run_turn` is an `await` inside that task, not a second
coroutine. Over the life of a conversation the session can run many tasks
sequentially.

Multiple conversations work concurrently as asyncio tasks. The read_file and
rg calls from the same model response can run in parallel; state-changing
tools form ordering barriers.

A client can send more input while a task runs. That text goes to InputQueue
and is merged before the next sample, or it starts another run_turn if the
graph has already finished. Use `/interrupt` or Ctrl+C to cancel the task.
`/exit` closes the session.

## What happens to a prompt

```mermaid
flowchart TD
  startNode([START]) --> sample["sample<br/>stream the model and store reasoning beside the assistant message"]
  sample -->|"pending_calls is non-empty"| tools["tools<br/>permission policy and OS sandbox; read_file and rg may run together"]
  sample -->|"pending_calls is empty"| drain["drain_input<br/>input_queue.drain"]
  tools --> drain
  drain -->|"needs_follow_up"| sample
  drain -->|"otherwise"| endNode([END])
```

1. The client submits TurnInput to SessionIo.
2. submission_loop starts a RegularTask when `active_task` is `None`.
3. RegularTask awaits run_turn on that same task.
4. sample streams the model. A reasoning item is stored beside the assistant
   message. The public summary is streamed to the client. Chat Completions
   replays the summary and raw text as `reasoning_content`; the OpenAI OAuth
   Responses path replays the original output items, including encrypted
   reasoning, without converting them to chat messages.
5. If the response contains tools, the complete batch executes. Each result is
   written to history with its original call id. `read_file` and `rg` may run
   together. Every tool executes in an OS sandbox; calls requiring approval
   wait for a matching per-invocation decision first.
6. Text that arrives while the task is active sits on InputQueue. `drain_input`
   takes it after sample or after the tool batch. Text that arrives after the
   graph has already reached END is taken by the `while pending` loop, which
   starts another run_turn. Text that arrives as the task object itself is
   finishing is taken when submission_loop reaps that task.
7. A response with no tools and no pending input reaches END.
8. The runtime emits turn_completed, turn_aborted, or error as EventMsg.

Clients consume those events. They do not call LangGraph directly.

## Run

Microdex requires Python 3.11 or newer. Tool execution currently requires
macOS with `/usr/bin/sandbox-exec`; unsupported platforms or unavailable
sandboxing fail closed instead of running tools with host permissions.
The full-screen TypeScript TUI also requires Node.js 22.6 or newer.

Install the latest source from GitHub directly with pip:

    python3 -m pip install "git+https://github.com/Don-Tengu/MicroDex.git"

Or clone the repository if you want to inspect or modify the source:

    git clone https://github.com/Don-Tengu/MicroDex.git
    cd MicroDex
    python3 -m venv .venv
    source .venv/bin/activate
    python -m pip install -e .

For development, install the test and build tools too:

    python -m pip install -e ".[dev]"

The existing CLI tests predate automatic OpenAI provider selection. Before
running them, isolate `MICRODEX_OPENAI_AUTH_FILE` and `MICRODEX_PROVIDER`:
`tests/scaffold/test_cli.py` assumes xAI is always the default, and the logout
case in `tests/scaffold/test_oauth.py` must explicitly select `--provider xai`
to avoid removing a real saved OpenAI login. Those tests are not updated here.

To use your ChatGPT account, sign in once and start Microdex:

    microdex login --provider openai
    microdex

Login opens a browser and receives the OAuth callback on the loopback interface.
The OpenAI subscription path uses the ChatGPT Codex Responses endpoint and
provides a default model; no API key or model flag is required. Tokens are kept
in `~/.microdex/openai_auth.json`, separately from xAI, and refreshed before
expiry or once after a rejected token. `MICRODEX_OPENAI_AUTH_FILE` can override
that path. Tool sandboxes cannot read or write these credentials or their
temporary files. To remove this login:

    microdex logout --provider openai

Provider selection uses `--provider`, then `MICRODEX_PROVIDER`, then a saved
OpenAI login, otherwise xAI. The same selection is passed to the TUI and its
runtime bridge. To use xAI instead, set `XAI_API_KEY` or use SuperGrok OAuth:

    microdex login --provider xai
    microdex --provider xai

OpenAI API keys remain supported as a separate Chat Completions path:

    export OPENAI_API_KEY=...
    export OPENAI_MODEL=...
    microdex --provider openai --cwd .

An explicit API key or `OPENAI_API_KEY` takes priority over a saved ChatGPT
login. Unset the environment variable to use the subscription login.
`OPENAI_BASE_URL` is optional for API-key requests; if omitted, the OpenAI SDK
uses its default endpoint. OAuth tokens are sent only to the fixed ChatGPT
endpoint, never to `OPENAI_BASE_URL`.

`--model` overrides the provider-specific model environment variable. The
OpenAI API-key path requires `--model` or `OPENAI_MODEL`; the OpenAI OAuth and
xAI paths have defaults.

Running `microdex` in a terminal opens the TUI launcher. Type a task and press
Enter to start a new session in the current directory, or choose Resume Session,
Changelog, or Quit with the arrow keys. You can also hover over and click a menu
item. Resume Session shows a full-width, one-line list of saved sessions whose
checkpointed working directory matches the current directory; use the keyboard
or hover/click a row to restore its transcript and continue that conversation.
Press `d` to delete the selected session.
Changelog shows the latest commits in the current Git repository. New Worktree
is temporarily hidden from the TUI.

In the TUI, a public reasoning summary appears as a thinking row. Raw reasoning
stays in checkpoint history and is not printed. Enter sends a message and also
steers a running task. Ctrl+C
interrupts the active task. When a tool approval is requested, inspect the
command or patch and press `y` to approve or `n`/Esc to deny. Ctrl+Q quits.
Use PageUp/PageDown or the mouse wheel to scroll chat history. Fast touchpad
gestures are normalized and wheel redraws are coalesced to avoid a queued
scroll tail; when history overflows, use the proportional bar on the right to
jump or drag through the conversation.
Use `--plain` for the line-oriented interactive CLI. Use the `exec` subcommand
for a single headless task:

    microdex exec "fix this test" --cwd .

Reuse checkpointed history by supplying the same id:

    microdex --thread my-thread --cwd .

Git repositories and linked worktrees share a default checkpoint database at
the Git common directory's `.microdex/checkpoints.sqlite`. Use `--checkpoint`
to select a different database. Non-TTY runs and invocations with `--thread`
continue to use the line-oriented CLI.

## Permissions, approvals, and sandboxing

The default `workspace-write` policy allows reading host files except explicit
sensitive paths, writing the working directory and a private per-session scratch
directory, and no network access. All four model tools, including native file
reads and patches, execute in macOS Seatbelt child processes. The model HTTP
client, credentials, queues, and checkpoints stay in the trusted Python parent.
A tool approval does not remove the sandbox.

Select the base policy at launch:

    microdex --sandbox workspace-write --ask-for-approval on-request
    microdex --sandbox read-only --ask-for-approval never
    microdex --writable-root /path/to/build-cache --deny-read /path/to/private
    microdex --network enabled

`--writable-root` and `--deny-read` may be repeated. Base settings come from the
client, are snapshotted when a Session is created, and are never restored as
permission grants from checkpoint history or changed by project instructions.
The approval modes are independent of the filesystem policy:

| Mode | Calls within base permissions | Additional write or network permissions |
| --- | --- | --- |
| `on-request` (default) | Run automatically | Ask for one invocation |
| `untrusted` | Ask for every shell command and patch | Ask for the action and its additional permissions |
| `never` | Run within the base sandbox | Return a tool error without prompting |

There is no command-content allow/deny rule engine yet. Under `on-request`, a
shell command can modify or delete files within its permitted writable roots
without an additional prompt.

For shell calls the model can set
`sandbox_permissions="with_additional_permissions"`, provide
`additional_permissions.write_paths` entries with `path` and `recursive`, set
`additional_permissions.network_access`, and explain the request in
`justification`. Patch requests derive missing single-file write grants from
the patch targets. The approval shows the exact invocation, resolved cwd, and
additional permissions. Approval is bound to a unique approval id and turn id;
it does not grant permission to later calls. Full unsandboxed execution and
automatic retry after a sandbox failure are not supported.

In the TUI, press `y` to approve the displayed request or `n`/Esc to deny it.
In line mode use `/approve` or `/deny`; an interactive one-shot invocation asks
for `y` or `n`. Noninteractive clients can run calls within their base sandbox;
requests needing approval return a recoverable error rather than waiting for
input. The TUI bridge declares its approval capability explicitly even though
its own stdin is a pipe.

Sensitive credential paths, including the actual authentication file selected
by `MICRODEX_AUTH_FILE`, are denied to tools. Explicit deny-read roots remain
in force after approval. Runtime installations, interpreter dependencies,
trusted configuration, and the actual checkpoint database and sidecars cannot
be modified by tools. Child environments use an allowlist instead of inheriting
model API keys, shell startup injection variables, or agent sockets. A limited
deny list does not discover every secret on the host; add `--deny-read` paths
when needed.

Repository metadata is read-only by default, including real gitdir/common-dir
paths of linked worktrees. Git writes may require explicit per-call grants;
protected hooks and configuration stay protected. Some signing or hook flows
need unsupported local services and can fail. Microdex does not silently skip
hooks or turn off signing. An editable installation inside the working tree is
also protected; use a runtime installed outside the source workspace when
asking Microdex to edit its own implementation.

Start Microdex from a trusted installation and environment. The manager removes
implicit launch-directory imports and protects explicit import roots and loaded
package paths against later tool writes; this does not undo code already loaded
before the manager was created.

Network approval allows outbound IP access for this invocation and its child
processes. It is not a domain-specific grant and does not open arbitrary local
Unix sockets. The parent's model connection is independent of tool networking.

Interrupt closes the turn's dispatch gate, aborts approvals, and terminates its
ordinary tool process groups with TERM followed by KILL after a short grace
period. Further tool calls from that cancelled turn cannot start. This is not
container-level process isolation: deliberately detached daemon descendants
are outside the process-group guarantee. Persistent background tasks are not
supported.

Seatbelt enforces path permissions, not inode-level isolation. Existing hard
links can alias files outside a writable root; native patch rejects existing
multi-link file writes, but arbitrary shell access does not provide a complete
hard-link or hostile-host isolation guarantee.

The caller supplies the conversation id. ThreadManager tracks live
conversations in the process; SQLite restores LangGraph state for a reused id.
SQLite is not consulted to route every incoming prompt.

## Installing a GitHub Release

Download the `.whl` asset for the version you want, then install it in an
activated virtual environment:

    python -m pip install ./microdex-VERSION-py3-none-any.whl

The matching source archive is also attached to each release.

## Source layout

    src/microdex/
      runtime/
        protocol.py          operations in and events out
        session_io.py        submission and event queues
        approval.py          turn-bound approval waiters
        execution.py         cancellation gate and tool process lifecycle
        input_queue.py       steering during an active task
        session.py           one live session
        submission_loop.py   session event loop
        regular_task.py      one user task
        thread.py            MicrodexThread handle
        thread_manager.py    concurrent conversation registry
      agent/
        turn.py              run_turn execution boundary
        graph.py             LangGraph topology
        state.py             serializable TurnState
        nodes/               model and tool-batch steps
      context/
        agents_md.py         layered project instructions
      permissions.py         immutable session permissions and per-call grants
      sandboxing/            macOS Seatbelt policy compilation
      tools/                 registry, orchestrator, worker, and tool bodies
      persistence/
        checkpointer.py      SQLite graph checkpoint contexts
        session_index.py     list, restore, and delete saved sessions
      tui/
        main.ts              TypeScript terminal UI entry point
        app.ts               screen state and event coordination
        render.ts            launcher, picker, transcript, and approval views
        transcript.ts        transcript layout, thinking rows, and tool rows
        terminal.ts          raw terminal input and lifecycle
        bridge.ts            JSON-lines runtime client
      tui_bridge.py          Python adapter to MicrodexThread and SessionIo

## Later slices

Linux sandboxing, command rules, domain-scoped networking, context compaction,
stop hooks, PTY sessions, subagents, long-term memory, MCP, and computer use
remain future extension points. Their intended boundaries are documented in
AGENTS.md.
