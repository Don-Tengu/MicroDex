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
  sample -->|"pending_calls is non-empty"| tools["tools<br/>patch and shell wait for approval; read_file and rg may run together"]
  sample -->|"pending_calls is empty"| drain["drain_input<br/>input_queue.drain"]
  tools --> drain
  drain -->|"needs_follow_up"| sample
  drain -->|"otherwise"| endNode([END])
```

1. The client submits TurnInput to SessionIo.
2. submission_loop starts a RegularTask when `active_task` is `None`.
3. RegularTask awaits run_turn on that same task.
4. sample streams the model. A reasoning item is stored beside the assistant
   message. The public summary is streamed to the client. The next chat
   request folds the summary and raw reasoning text onto that assistant
   message as `reasoning_content`.
5. If the response contains tools, the complete batch executes. Each result is
   written to history with its original call id. `read_file` and `rg` may run
   together. `apply_patch` and `exec_command` wait for approval first.
6. Text that arrives while the task is active sits on InputQueue. `drain_input`
   takes it after sample or after the tool batch. Text that arrives after the
   graph has already reached END is taken by the `while pending` loop, which
   starts another run_turn. Text that arrives as the task object itself is
   finishing is taken when submission_loop reaps that task.
7. A response with no tools and no pending input reaches END.
8. The runtime emits turn_completed, turn_aborted, or error as EventMsg.

Clients consume those events. They do not call LangGraph directly.

## Offline debug walkthrough

Run the complete architecture without an API key or network request:

    microdex debug-loop

To stop after each architecture stage:

    microdex debug-loop --pause

The same entry point is also installed as:

    microdex-debug --pause

The walkthrough creates a temporary workspace and uses a gated scripted model.
It demonstrates ThreadManager creation, Submission routing, submission_loop,
RegularTask, steering through InputQueue, a parallel read/search batch,
automatic approval by the scripted walkthrough for apply_patch and
exec_command, model follow-up, turn completion, and the final checkpoint
history. The temporary workspace is printed and removed at the end.
Pass --workspace with an empty directory to keep the generated files.

## Run

Microdex supports macOS and Linux with Python 3.11 or newer. The full-screen
TypeScript TUI also requires Node.js 22.6 or newer.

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

The CLI supports xAI and OpenAI Chat Completions. xAI remains the default.
Set `XAI_API_KEY` or use the optional SuperGrok login flow:

    microdex login
    microdex --provider xai --cwd .

For OpenAI, set its API key and model:

    export OPENAI_API_KEY=...
    export OPENAI_MODEL=...
    microdex --provider openai --cwd .

`OPENAI_BASE_URL` is optional; if omitted, the OpenAI SDK uses its default
endpoint. `microdex login` only configures the xAI provider.

`--model` overrides the provider-specific model environment variable. OpenAI
requires `--model` or `OPENAI_MODEL`; xAI keeps the existing default model.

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

## Tool approvals

`read_file` and `rg` run without approval. Before `apply_patch` changes files or
`exec_command` runs a shell command, Microdex displays the working directory
and exact patch or command, then waits for approval. In an interactive session,
type `/approve` or `/deny`; for a one-shot task, answer `y` or `n`. Without an
interactive terminal, mutating tools are denied and returned to the model as
tool errors.

Approval is a user confirmation, not an OS sandbox. An approved shell command
runs with the current user's permissions and can access files outside the
working directory.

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
        approval.py          runtime-owned approval waiters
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
      tools/                 read, rg, apply_patch, exec_command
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

Stronger sandboxing, context compaction, stop hooks, PTY sessions, subagents,
long-term memory, MCP, and computer use remain future extension points. Their
intended boundaries are documented in AGENTS.md.
