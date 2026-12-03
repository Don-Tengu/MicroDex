import { spawn } from "node:child_process";
import { RuntimeBridge } from "./bridge.ts";
import { abbreviateHome, readGitBranch } from "./location.ts";
import type { BridgeMessage, KeyPress, RuntimeEvent, SavedSession } from "./protocol.ts";
import {
  invalidateChatLayout,
  chatCellAt,
  chatHitAt,
  chatScrollAtThumbTop,
  chatScrollMetrics,
  chatScrollLimit,
  homeMenuIndexAt,
  resumeCloseButtonHit,
  resumeSearchBarHit,
  resumeSessionIndexAt,
  renderApproval,
  renderChangelog,
  renderChat,
  renderHome,
  renderResume,
  selectionText,
  type TextSelection,
} from "./render.ts";
import { Terminal, type CursorPosition, type MouseEvent } from "./terminal.ts";
import { WheelNormalizer } from "./scroll.ts";
import {
  historyToTranscript,
  toggleTranscriptEntry,
  type HitTarget,
  type ToolEntry,
  type TranscriptEntry,
} from "./transcript.ts";

type Page = "home" | "resume" | "changelog" | "chat" | "loading";

export type TuiOptions = {
  cwd: string;
  checkpoint: string;
  provider: string;
  model?: string;
  permissionArgs?: string[];
};

type Approval = {
  approvalId: string;
  turnId: string;
  toolName: string;
  cwd: string;
  details: string;
  scroll: number;
};

export class TuiApp {
  private readonly terminal = new Terminal();
  private readonly bridge: RuntimeBridge;
  private page: Page = "home";
  private cwd: string;
  private provider: string;
  private model: string;
  private version = "";
  private menuIndex = 0;
  private draft = "";
  private sessions: SavedSession[] = [];
  private selectedSession = 0;
  private resumeQuery = "";
  private resumeSearching = false;
  private pendingDeletes = new Set<string>();
  private entries: TranscriptEntry[] = [];
  private locationPath = "";
  private locationBranch = "";
  private locationRequest = 0;
  private busy = false;
  private streamOpen = false;
  private chatScroll = 0;
  private selection: TextSelection | null = null;
  private pointer: { line: number; col: number } | null = null;
  private selecting = false;
  private readonly wheelNormalizer = new WheelNormalizer();
  private wheelFrameTimer: ReturnType<typeof setTimeout> | undefined;
  private pendingWheelDelta = 0;
  private pendingWheelPage: "chat" | "resume" | undefined;
  private scrollbarDragging = false;
  private scrollbarGrabOffset = 0;
  private approval: Approval | undefined;
  private initialPrompt: string | undefined;
  private status = "";
  private turnStartedAt: number | undefined;
  private spinnerFrame = 0;
  private spinnerTimer: ReturnType<typeof setInterval> | undefined;
  private changelog: string[] = [];
  private closing = false;
  private shutdownTimer: ReturnType<typeof setTimeout> | undefined;

  constructor(options: TuiOptions) {
    this.cwd = options.cwd;
    this.provider = options.provider;
    this.model = options.model || "";
    this.bridge = new RuntimeBridge({
      cwd: options.cwd,
      checkpoint: options.checkpoint,
      provider: options.provider,
      model: options.model,
      permissionArgs: options.permissionArgs,
      onMessage: (message) => this.onBridgeMessage(message),
      onExit: (code) => this.onBridgeExit(code),
    });
  }

  start(): void {
    this.terminal.setRender(() => this.render());
    try {
      this.terminal.start(
        (text, key) => this.onKey(text, key),
        (event) => this.onMouse(event),
      );
      this.bridge.start();
    } catch (error) {
      this.terminal.restore();
      throw error;
    }
    this.render();
  }

  private onBridgeMessage(message: BridgeMessage): void {
    if (this.closing) return;
    switch (message.type) {
      case "ready":
        this.cwd = message.cwd;
        this.provider = message.provider;
        this.model = message.model;
        this.version = message.version;
        this.refreshLocation();
        break;
      case "sessions_loaded":
        for (const id of [...this.pendingDeletes]) {
          if (!message.sessions.some((session) => session.id === id)) this.pendingDeletes.delete(id);
        }
        this.sessions = message.sessions.filter((session) => !this.pendingDeletes.has(session.id));
        if (this.cwd !== message.cwd) {
          this.cwd = message.cwd;
          this.refreshLocation();
        }
        this.selectedSession = Math.min(this.selectedSession, Math.max(0, this.filteredSessions().length - 1));
        if (this.page === "resume" && this.status === "Loading sessions…") this.status = "";
        break;
      case "session_loaded":
        this.cwd = message.session.cwd || this.cwd;
        this.refreshLocation();
        this.entries = historyToTranscript(message.session.history || []);
        this.page = "chat";
        this.chatScroll = 0;
        this.busy = false;
        this.streamOpen = false;
        this.status = message.session.history.length ? "Session resumed" : "New session";
        if (this.initialPrompt) {
          const prompt = this.initialPrompt;
          this.initialPrompt = undefined;
          this.submit(prompt);
        }
        break;
      case "event":
        this.onRuntimeEvent(message.event);
        break;
      case "changelog_loaded":
        this.changelog = message.lines;
        this.page = "changelog";
        this.status = "";
        break;
      case "bridge_error":
        this.status = message.message;
        if (this.page === "loading") this.page = "home";
        if (message.op === "delete_session") {
          this.pendingDeletes.clear();
          this.bridge.send({ op: "list_sessions", cwd: this.cwd });
        }
        break;
      case "submitted":
        break;
    }
    this.render();
  }

  private onRuntimeEvent(event: RuntimeEvent): void {
    const width = Math.max(40, process.stdout.columns || 80);
    const height = Math.max(18, process.stdout.rows || 24);
    const preserveScroll = this.chatScroll > 0;
    const beforeTotal = preserveScroll
      ? chatScrollMetrics(this.entries, width, height, this.chatScroll, this.cwd).totalLines
      : 0;
    let transcriptChanged = false;
    switch (event.kind) {
      case "turn_started":
        this.busy = true;
        this.streamOpen = false;
        this.turnStartedAt = this.turnStartedAt ?? Date.now();
        this.status = "Working";
        break;
      case "reasoning_content_delta":
        this.appendThinking(event.text || "");
        this.status = "Thinking";
        transcriptChanged = true;
        break;
      case "reasoning_raw_content_delta":
        break;
      case "agent_message_content_delta":
        this.finishThinking();
        this.status = "Responding";
        if (!this.streamOpen) {
          this.entries.push({ kind: "assistant", text: event.text || "" });
          this.streamOpen = true;
          transcriptChanged = true;
        } else {
          const last = this.entries[this.entries.length - 1];
          if (last?.kind === "assistant") last.text += event.text || "";
          else {
            this.entries.push({ kind: "assistant", text: event.text || "" });
          }
          transcriptChanged = true;
        }
        break;
      case "tool_start":
        this.finishThinking();
        this.streamOpen = false;
        this.status = toolStatusLabel(event.tool_name);
        this.entries.push(runningTool(event));
        transcriptChanged = true;
        break;
      case "tool_end": {
        this.streamOpen = false;
        this.finishTool(event);
        const activeTool = this.entries.find(
          (entry): entry is ToolEntry => entry.kind === "tool" && entry.running,
        );
        if (this.busy) {
          this.status = activeTool ? toolStatusLabel(activeTool.name) : "Working";
        }
        transcriptChanged = true;
        break;
      }
      case "tool_approval_requested":
        this.approval = {
          approvalId: event.approval_id || "",
          turnId: event.turn_id || "",
          toolName: event.tool_name || "tool",
          cwd: event.cwd || this.cwd,
          details: this.approvalDetails(event),
          scroll: 0,
        };
        this.status = "Tool approval required";
        break;
      case "tool_approval_resolved":
        if (this.approval?.approvalId === event.approval_id) this.approval = undefined;
        break;
      case "session_closed":
        this.approval = undefined;
        transcriptChanged = this.finishThinking();
        transcriptChanged = this.finishRunningTools("Session closed") || transcriptChanged;
        this.busy = false;
        this.turnStartedAt = undefined;
        this.status = "Session closed";
        break;
      case "input_queued":
        this.status = "Instruction queued for this turn";
        break;
      case "turn_completed":
        if (this.approval?.turnId === event.turn_id) this.approval = undefined;
        transcriptChanged = this.finishThinking();
        this.busy = false;
        this.turnStartedAt = undefined;
        this.streamOpen = false;
        this.status = "Ready";
        break;
      case "turn_aborted":
        if (this.approval?.turnId === event.turn_id) this.approval = undefined;
        transcriptChanged = this.finishThinking();
        transcriptChanged = this.finishRunningTools("Tool execution interrupted; effects may be partial") || transcriptChanged;
        this.busy = false;
        this.turnStartedAt = undefined;
        this.streamOpen = false;
        this.status = `Turn interrupted${event.reason ? `: ${event.reason}` : ""}`;
        break;
      case "error":
        this.finishThinking();
        this.finishRunningTools("Tool result unavailable after turn failure");
        this.busy = false;
        this.turnStartedAt = undefined;
        this.streamOpen = false;
        this.status = event.text || "Runtime error";
        this.entries.push({ kind: "system", text: event.text || "Runtime error" });
        transcriptChanged = true;
        break;
      case "interrupt_ignored":
        this.status = "There is no active turn to interrupt";
        break;
    }
    if (transcriptChanged) {
      invalidateChatLayout(this.entries);
      if (preserveScroll) {
        const after = chatScrollMetrics(this.entries, width, height, 0, this.cwd);
        const delta = after.totalLines - beforeTotal;
        this.chatScroll = Math.max(0, Math.min(after.maxScroll, this.chatScroll + delta));
      }
    }
  }

  private approvalDetails(event: RuntimeEvent): string {
    const args = event.tool_arguments || {};
    let action: string;
    if (event.tool_name === "exec_command") action = String(args.cmd || "");
    else if (event.tool_name === "apply_patch") action = String(args.patch || "");
    else action = JSON.stringify(args, null, 2);
    const lines = [action];
    if (event.reason) lines.push(`\nReason: ${event.reason}`);
    const permissions = event.requested_permissions;
    for (const grant of permissions?.write_paths || []) {
      lines.push(`Additional write (${grant.recursive ? "directory subtree" : "single path"}): ${grant.path}`);
    }
    if (permissions?.network_access) {
      lines.push("Additional network: outbound IP access for this invocation and its children");
    }
    lines.push("Approval applies to this exact invocation only; other sandbox restrictions remain.");
    return lines.join("\n");
  }

  private onKey(text: string, key: KeyPress): void {
    if (this.closing) return;
    if (key.ctrl && key.name === "q") {
      this.quit();
      return;
    }
    if (key.ctrl && key.name === "c") {
      if (this.page === "chat" && this.busy) {
        this.bridge.send({ op: "interrupt" });
        this.status = "Interrupt requested";
      } else if (this.approval) {
        this.decideApproval(false);
      } else {
        this.quit();
      }
      this.render();
      return;
    }

    if (this.approval) {
      this.handleApprovalKey(text, key);
      this.render();
      return;
    }

    if (this.page === "loading") return;
    if (this.page === "home") this.handleHomeKey(text, key);
    else if (this.page === "resume") this.handleResumeKey(text, key);
    else if (this.page === "changelog") this.handleChangelogKey(key);
    else if (this.page === "chat") this.handleChatKey(text, key);
    this.render();
  }

  private onMouse(event: MouseEvent): void {
    if (this.closing || this.page === "loading") return;
    if (event.kind === "up") {
      this.finishPointer();
      return;
    }
    if (this.approval) return;

    const width = Math.max(40, process.stdout.columns || 80);
    const height = Math.max(18, process.stdout.rows || 24);
    if (event.kind === "wheel") {
      if (event.delta === 0) return;
      if (this.page !== "chat" && this.page !== "resume") return;
      if (this.pendingWheelPage !== undefined && this.pendingWheelPage !== this.page) {
        this.pendingWheelDelta = 0;
      }
      if (this.pendingWheelDelta !== 0 && Math.sign(this.pendingWheelDelta) !== event.delta) {
        this.pendingWheelDelta = 0;
      }
      const delta = this.wheelNormalizer.consume(event.delta);
      if (delta === 0) return;
      this.pendingWheelPage = this.page;
      if (this.pendingWheelDelta !== 0 && Math.sign(this.pendingWheelDelta) !== Math.sign(delta)) {
        this.pendingWheelDelta = 0;
      }
      this.pendingWheelDelta = Math.max(-9, Math.min(9, this.pendingWheelDelta + delta));
      if (!this.wheelFrameTimer) {
        this.wheelFrameTimer = setTimeout(() => this.flushWheelFrame(), 16);
      }
      return;
    }

    if (this.page === "chat") {
      if (this.scrollbarDragging && event.kind === "move") {
        if (event.button !== 0) {
          this.finishScrollbarDrag();
          return;
        }
        if (this.scrollFromScrollbarPointer(event.y, width, height, this.scrollbarGrabOffset)) {
          this.render();
        }
        return;
      }
      if (this.selecting && event.kind === "move" && event.pressed) {
        this.extendSelection(event.x, event.y, width, height);
        return;
      }
      if (event.kind === "down" && event.button === 0 && event.x >= width - 3 && event.x < width) {
        const metrics = chatScrollMetrics(this.entries, width, height, this.chatScroll, this.cwd);
        const trackRow = event.y - metrics.transcriptTop;
        if (metrics.maxScroll > 0 && trackRow >= 0 && trackRow < metrics.transcriptHeight) {
          const onThumb = trackRow >= metrics.thumbTop && trackRow < metrics.thumbTop + metrics.thumbHeight;
          this.scrollbarGrabOffset = onThumb
            ? trackRow - metrics.thumbTop
            : Math.floor(metrics.thumbHeight / 2);
          this.scrollbarDragging = true;
          if (this.scrollFromScrollbarPointer(event.y, width, height, this.scrollbarGrabOffset)) {
            this.render();
          }
        }
      } else if (event.kind === "down" && event.button === 0) {
        const cell = chatCellAt(this.entries, width, height, this.chatScroll, this.cwd, event.x, event.y);
        this.pointer = cell ?? null;
        this.selecting = false;
        if (this.selection) {
          this.selection = null;
          this.render();
        }
      } else if (event.kind === "move" && event.pressed && this.pointer) {
        const cell = chatCellAt(this.entries, width, height, this.chatScroll, this.cwd, event.x, event.y);
        if (!cell || (cell.line === this.pointer.line && cell.col === this.pointer.col)) return;
        this.selecting = true;
        this.selection = {
          anchorLine: this.pointer.line,
          anchorCol: this.pointer.col,
          headLine: cell.line,
          headCol: cell.col,
        };
        this.render();
      }
      return;
    }

    if (event.kind !== "move" && event.kind !== "down") return;

    if (this.page === "resume") {
      if (event.kind === "down" && event.button === 0) {
        if (resumeCloseButtonHit(width, event.x, event.y)) {
          this.exitResumePage();
          this.render();
          return;
        }
        if (resumeSearchBarHit(width, event.x, event.y)) {
          this.resumeSearching = true;
          this.render();
          return;
        }
      }
      const filtered = this.filteredSessions();
      const index = resumeSessionIndexAt(
        width,
        height,
        filtered.length,
        this.selectedSession,
        event.x,
        event.y,
      );
      if (index === undefined) return;
      const changed = this.selectedSession !== index;
      this.selectedSession = index;
      if (event.kind === "down" && event.button === 0) {
        const session = filtered[index];
        if (session) this.startSession(session.cwd, undefined, session.id);
        this.render();
      } else if (changed) {
        this.render();
      }
      return;
    }
    if (this.page !== "home") return;

    const index = homeMenuIndexAt(width, height, event.x, event.y);
    if (index === undefined) return;
    const changed = this.menuIndex !== index;
    this.menuIndex = index;
    if (event.kind === "down" && event.button === 0) {
      this.activateMenuItem();
      this.render();
    } else if (changed) {
      this.render();
    }
  }

  private scrollFromScrollbarPointer(
    pointerY: number,
    width: number,
    height: number,
    grabOffset: number,
  ): boolean {
    const metrics = chatScrollMetrics(this.entries, width, height, this.chatScroll, this.cwd);
    const trackRow = pointerY - metrics.transcriptTop;
    const requestedThumbTop = trackRow - grabOffset;
    const nextScroll = chatScrollAtThumbTop(metrics, requestedThumbTop);
    if (nextScroll === this.chatScroll) return false;
    this.chatScroll = nextScroll;
    return true;
  }

  private finishScrollbarDrag(): void {
    this.scrollbarDragging = false;
    this.scrollbarGrabOffset = 0;
  }

  private finishPointer(): void {
    const wasSelecting = this.selecting;
    const pointer = this.pointer;
    this.finishScrollbarDrag();
    this.pointer = null;
    this.selecting = false;
    if (wasSelecting) {
      this.copySelection();
      return;
    }
    if (!pointer || this.page !== "chat" || this.approval) return;
    const width = Math.max(40, process.stdout.columns || 80);
    const height = Math.max(18, process.stdout.rows || 24);
    const hit = chatHitAt(this.entries, width, height, this.chatScroll, this.cwd, pointer.col, this.screenRow(pointer.line, width, height));
    if (hit) this.toggleHit(hit);
  }

  private screenRow(line: number, width: number, height: number): number {
    const metrics = chatScrollMetrics(this.entries, width, height, this.chatScroll, this.cwd);
    return metrics.transcriptTop + (line - metrics.windowStart);
  }

  private extendSelection(x: number, y: number, width: number, height: number): void {
    let metrics = chatScrollMetrics(this.entries, width, height, this.chatScroll, this.cwd);
    if (y < metrics.transcriptTop) this.scrollChat(2);
    else if (y >= metrics.transcriptTop + metrics.transcriptHeight) this.scrollChat(-2);
    metrics = chatScrollMetrics(this.entries, width, height, this.chatScroll, this.cwd);
    let cell = chatCellAt(this.entries, width, height, this.chatScroll, this.cwd, x, y);
    if (!cell && this.pointer && metrics.totalLines > 0) {
      const line = y < metrics.transcriptTop
        ? metrics.windowStart
        : Math.min(metrics.totalLines - 1, metrics.windowStart + metrics.transcriptHeight - 1);
      cell = { line, col: Math.max(0, Math.min(x, width - 4)) };
    }
    if (!cell || !this.pointer) return;
    this.selection = {
      anchorLine: this.pointer.line,
      anchorCol: this.pointer.col,
      headLine: cell.line,
      headCol: cell.col,
    };
    this.render();
  }

  private copySelection(): void {
    if (!this.selection) return;
    const width = Math.max(40, process.stdout.columns || 80);
    const height = Math.max(18, process.stdout.rows || 24);
    const lines = chatScrollMetrics(this.entries, width, height, this.chatScroll, this.cwd).wrappedLines;
    const text = selectionText(lines, this.selection);
    if (!text) return;
    this.copyToClipboard(text);
  }

  private copyToClipboard(text: string): void {
    const child = spawn("pbcopy", [], { stdio: ["pipe", "ignore", "ignore"] });
    child.on("error", () => {});
    child.stdin.write(text);
    child.stdin.end();
  }

  private flushWheelFrame(): void {
    this.wheelFrameTimer = undefined;
    const delta = this.pendingWheelDelta;
    const page = this.pendingWheelPage;
    this.pendingWheelDelta = 0;
    this.pendingWheelPage = undefined;
    if (this.closing || delta === 0 || page !== this.page || this.approval) return;

    if (page === "chat") {
      this.scrollChat(-delta);
    } else {
      const count = this.filteredSessions().length;
      this.selectedSession = Math.max(
        0,
        Math.min(Math.max(0, count - 1), this.selectedSession - delta),
      );
    }
    this.render();
  }

  private handleHomeKey(text: string, key: KeyPress): void {
    if (key.name === "up") {
      this.menuIndex = (this.menuIndex + 2) % 3;
      return;
    }
    if (key.name === "down") {
      this.menuIndex = (this.menuIndex + 1) % 3;
      return;
    }
    if (key.name === "backspace") {
      this.draft = removeLastCharacter(this.draft);
      return;
    }
    if (key.name === "return") {
      if (this.draft.trim()) {
        const prompt = this.draft;
        this.draft = "";
        this.startSession(this.cwd, prompt);
        return;
      }
      this.activateMenuItem();
      return;
    }
    if (key.name === "escape") {
      this.draft = "";
      return;
    }
    if (!key.ctrl && !key.meta && text && isPrintable(text)) this.draft += text;
  }

  private activateMenuItem(): void {
    if (this.menuIndex === 0) {
      this.page = "resume";
      this.selectedSession = 0;
      this.resumeQuery = "";
      this.resumeSearching = false;
      this.status = "Loading sessions…";
      if (!this.locationPath) this.refreshLocation();
      this.bridge.send({ op: "list_sessions", cwd: this.cwd });
    } else if (this.menuIndex === 1) {
      this.status = "Loading recent changes…";
      this.bridge.send({ op: "changelog" });
    } else {
      this.quit();
    }
  }

  private filteredSessions(): SavedSession[] {
    const query = this.resumeQuery.trim().toLowerCase();
    if (!query) return this.sessions;
    return this.sessions.filter(
      (session) =>
        session.title.toLowerCase().includes(query) ||
        session.preview.toLowerCase().includes(query) ||
        session.id.toLowerCase().includes(query),
    );
  }

  private exitResumePage(): void {
    this.page = "home";
    this.resumeQuery = "";
    this.resumeSearching = false;
    this.status = "";
  }

  private handleResumeKey(text: string, key: KeyPress): void {
    const filtered = this.filteredSessions();
    if (key.name === "up") {
      this.selectedSession = Math.max(0, this.selectedSession - 1);
      return;
    }
    if (key.name === "down") {
      this.selectedSession = Math.min(Math.max(0, filtered.length - 1), this.selectedSession + 1);
      return;
    }
    if (key.name === "pageup") {
      this.selectedSession = Math.max(0, this.selectedSession - 8);
      return;
    }
    if (key.name === "pagedown") {
      this.selectedSession = Math.min(Math.max(0, filtered.length - 1), this.selectedSession + 8);
      return;
    }
    if (key.name === "return") {
      const selected = filtered[this.selectedSession];
      if (selected) this.startSession(selected.cwd, undefined, selected.id);
      else if (this.resumeSearching) this.resumeSearching = false;
      return;
    }

    if (this.resumeSearching) {
      if (key.name === "escape") {
        this.resumeQuery = "";
        this.resumeSearching = false;
        this.selectedSession = 0;
        return;
      }
      if (key.name === "backspace") {
        if (this.resumeQuery) {
          this.resumeQuery = removeLastCharacter(this.resumeQuery);
          this.selectedSession = 0;
        } else {
          this.resumeSearching = false;
        }
        return;
      }
      if (!key.ctrl && !key.meta && text && isPrintable(text)) {
        this.resumeQuery += text;
        this.selectedSession = 0;
      }
      return;
    }

    if (key.name === "escape") {
      if (this.resumeQuery) {
        this.resumeQuery = "";
        this.selectedSession = 0;
      } else {
        this.exitResumePage();
      }
    } else if (!key.ctrl && !key.meta && text === "/") {
      this.resumeSearching = true;
    } else if (!key.ctrl && !key.meta && !key.shift && (key.name === "d" || text === "d")) {
      this.deleteSelectedSession();
    } else if (!key.ctrl && !key.meta && !key.shift && (key.name === "y" || text === "y")) {
      const selected = filtered[this.selectedSession];
      if (selected) {
        this.copyToClipboard(selected.id);
        this.status = "Copied session id";
      }
    }
  }

  private deleteSelectedSession(): void {
    const filtered = this.filteredSessions();
    const selected = filtered[this.selectedSession];
    if (!selected || this.pendingDeletes.has(selected.id)) return;
    this.pendingDeletes.add(selected.id);
    this.sessions = this.sessions.filter((session) => session.id !== selected.id);
    this.selectedSession = Math.min(
      this.selectedSession,
      Math.max(0, this.filteredSessions().length - 1),
    );
    this.status = "";
    this.bridge.send({ op: "delete_session", thread_id: selected.id, cwd: this.cwd });
  }

  private handleChangelogKey(key: KeyPress): void {
    if (key.name === "escape" || key.name === "return") {
      this.page = "home";
      this.status = "";
    }
  }

  private handleChatKey(text: string, key: KeyPress): void {
    if (key.name === "pageup") {
      this.scrollChat(8);
    } else if (key.name === "pagedown") {
      this.scrollChat(-8);
    } else if (key.name === "up" && !this.draft) {
      this.scrollChat(1);
    } else if (key.name === "down" && !this.draft) {
      this.scrollChat(-1);
    } else if (key.name === "backspace") {
      this.draft = removeLastCharacter(this.draft);
    } else if (key.name === "return") {
      if (this.draft.trim()) {
        const prompt = this.draft;
        this.draft = "";
        this.submit(prompt);
      }
    } else if (!key.ctrl && !key.meta && text && isPrintable(text)) {
      this.draft += text;
    }
  }

  private scrollChat(delta: number): void {
    const width = Math.max(40, process.stdout.columns || 80);
    const height = Math.max(18, process.stdout.rows || 24);
    const limit = chatScrollLimit(this.entries, width, height, this.cwd);
    this.chatScroll = Math.max(0, Math.min(limit, this.chatScroll + delta));
  }

  private handleApprovalKey(text: string, key: KeyPress): void {
    if (!this.approval) return;
    if (key.name === "pageup" || key.name === "up") {
      this.approval.scroll = Math.max(0, this.approval.scroll - 6);
    } else if (key.name === "pagedown" || key.name === "down") {
      this.approval.scroll += 6;
    } else if (key.name === "escape" || text.toLowerCase() === "n") {
      this.decideApproval(false);
    } else if (text.toLowerCase() === "y") {
      this.decideApproval(true);
    }
  }

  private decideApproval(approved: boolean): void {
    if (!this.approval) return;
    this.bridge.send({
      op: "approval_decision",
      approval_id: this.approval.approvalId,
      turn_id: this.approval.turnId,
      approved,
    });
    this.status = approved ? `Approved ${this.approval.toolName}` : `Denied ${this.approval.toolName}`;
    this.approval = undefined;
  }

  private refreshLocation(): void {
    const cwd = this.cwd;
    const path = abbreviateHome(cwd);
    this.locationPath = path;
    this.locationBranch = "";
    const request = ++this.locationRequest;
    void readGitBranch(cwd).then((branch) => {
      if (this.closing || request !== this.locationRequest || this.cwd !== cwd) return;
      this.locationBranch = branch || "";
      if (this.page === "chat" || this.page === "resume") this.render();
    });
  }

  private appendThinking(text: string): void {
    const last = this.entries[this.entries.length - 1];
    if (last?.kind === "thinking" && last.running) {
      last.text += text;
      return;
    }
    this.finishThinking();
    this.entries.push({
      kind: "thinking",
      text,
      running: true,
      expanded: false,
      startedAt: Date.now(),
    });
  }

  private finishThinking(): boolean {
    for (let index = this.entries.length - 1; index >= 0; index -= 1) {
      const entry = this.entries[index];
      if (entry?.kind !== "thinking" || !entry.running) continue;
      entry.running = false;
      entry.elapsedMs = Math.max(0, Date.now() - entry.startedAt);
      return true;
    }
    return false;
  }

  private finishTool(event: RuntimeEvent): void {
    const existing = findTool(this.entries, event.tool_call_id || "");
    const output = event.text || "";
    const ok = event.ok !== false;
    if (existing) {
      existing.output = output;
      existing.ok = ok;
      existing.running = false;
      if (event.tool_arguments) existing.args = event.tool_arguments;
      if (event.tool_name) existing.name = event.tool_name;
      return;
    }
    this.entries.push({
      kind: "tool",
      callId: event.tool_call_id || "",
      name: event.tool_name || "tool",
      args: event.tool_arguments || {},
      output,
      ok,
      running: false,
      expanded: false,
      groupOpen: false,
    });
  }

  private finishRunningTools(reason: string): boolean {
    let changed = false;
    for (const entry of this.entries) {
      if (entry.kind !== "tool" || !entry.running) continue;
      entry.running = false;
      entry.ok = false;
      entry.output = entry.output ? `${entry.output}\n${reason}` : reason;
      changed = true;
    }
    return changed;
  }

  private toggleHit(target: HitTarget): void {
    const width = Math.max(40, process.stdout.columns || 80);
    const height = Math.max(18, process.stdout.rows || 24);
    const before = chatScrollMetrics(this.entries, width, height, this.chatScroll, this.cwd);
    const hit = before.hits.find((item) => sameTarget(item.target, target));
    if (!hit) return;
    if (!toggleTranscriptEntry(this.entries, target, width - 3)) return;
    invalidateChatLayout(this.entries);
    const after = chatScrollMetrics(this.entries, width, height, 0, this.cwd);
    const delta = after.totalLines - before.totalLines;
    const viewportEnd = before.totalLines - before.scroll;
    const next = hit.start >= viewportEnd ? before.scroll + delta : before.scroll;
    this.chatScroll = Math.max(0, Math.min(after.maxScroll, next));
    this.render();
  }

  private startSession(cwd: string, prompt?: string, threadId?: string): void {
    this.initialPrompt = prompt;
    this.page = "loading";
    this.status = threadId ? "Loading session history…" : "Starting a new session…";
    this.bridge.send({ op: "start_session", cwd, thread_id: threadId });
  }

  private submit(text: string): void {
    this.entries.push({ kind: "user", text, expanded: false });
    invalidateChatLayout(this.entries);
    this.chatScroll = 0;
    if (!this.busy) this.turnStartedAt = Date.now();
    this.status = this.busy ? "Steering message sent" : "Working";
    this.bridge.send({ op: "submit", text });
  }

  private syncSpinnerTimer(): void {
    const animate =
      !this.closing &&
      ((this.page === "chat" && this.busy && !this.approval) || this.page === "loading");
    if (animate && !this.spinnerTimer) {
      this.spinnerTimer = setInterval(() => {
        this.spinnerFrame += 1;
        this.render();
      }, 80);
    } else if (!animate && this.spinnerTimer) {
      clearInterval(this.spinnerTimer);
      this.spinnerTimer = undefined;
    }
  }

  private render(): void {
    if (this.closing) return;
    this.syncSpinnerTimer();
    const width = Math.max(40, process.stdout.columns || 80);
    const height = Math.max(18, process.stdout.rows || 24);
    let lines: string[];
    let cursor: CursorPosition | undefined;
    if (this.page === "resume") {
      const filtered = this.filteredSessions();
      const frame = renderResume({
        width,
        height,
        cwd: this.cwd,
        branch: this.locationBranch,
        path: this.locationPath || abbreviateHome(this.cwd),
        sessions: filtered,
        totalSessions: this.sessions.length,
        selected: this.selectedSession,
        query: this.resumeQuery,
        searching: this.resumeSearching,
        status: this.status,
      });
      lines = frame.lines;
      cursor = frame.cursor;
    } else if (this.page === "chat") {
      const frame = renderChat({
        width,
        height,
        provider: this.provider,
        model: this.model,
        branch: this.locationBranch,
        path: this.locationPath || abbreviateHome(this.cwd),
        cwd: this.cwd,
        entries: this.entries,
        busy: this.busy,
        approvalOpen: Boolean(this.approval),
        status: this.status,
        elapsedMs: this.busy && this.turnStartedAt ? Date.now() - this.turnStartedAt : undefined,
        spinnerFrame: this.spinnerFrame,
        draft: this.draft,
        scroll: this.chatScroll,
        selection: this.selection,
      });
      lines = frame.lines;
      cursor = frame.cursor;
    } else if (this.page === "changelog") {
      lines = renderChangelog(width, height, this.changelog, this.cwd);
    } else {
      const homeStatus = this.page === "loading"
          ? this.status || "Starting…"
          : this.status;
      const frame = renderHome({
        width,
        height,
        cwd: this.cwd,
        version: this.version,
        provider: this.provider,
        model: this.model || "model required",
        menuIndex: this.menuIndex,
        draft: this.draft,
        status: homeStatus,
        loading: this.page === "loading",
        spinnerFrame: this.spinnerFrame,
      });
      lines = frame.lines;
      cursor = this.page === "loading" ? undefined : frame.cursor;
    }
    if (this.approval && this.page === "chat") {
      lines = renderApproval(lines, width, height, this.approval);
      cursor = undefined;
    }
    this.terminal.draw(lines, cursor);
  }

  private onBridgeExit(code: number): void {
    if (this.shutdownTimer) clearTimeout(this.shutdownTimer);
    if (!this.closing) {
      this.status = `Runtime bridge exited (${code})`;
      this.render();
      return;
    }
    process.exitCode = code === 0 ? 0 : 1;
  }

  private quit(): void {
    if (this.closing) return;
    this.closing = true;
    if (this.spinnerTimer) clearInterval(this.spinnerTimer);
    this.spinnerTimer = undefined;
    if (this.wheelFrameTimer) clearTimeout(this.wheelFrameTimer);
    this.wheelFrameTimer = undefined;
    this.pendingWheelDelta = 0;
    this.scrollbarDragging = false;
    this.scrollbarGrabOffset = 0;
    this.terminal.restore();
    this.bridge.stop();
    this.shutdownTimer = setTimeout(() => this.bridge.kill(), 3000);
  }
}

function toolStatusLabel(name?: string): string {
  switch (name) {
    case "read_file":
      return "Reading file";
    case "rg":
      return "Searching codebase";
    case "exec_command":
      return "Running command";
    case "apply_patch":
      return "Applying patch";
    default:
      return name ? `Running ${name}` : "Working";
  }
}

function runningTool(event: RuntimeEvent): ToolEntry {
  return {
    kind: "tool",
    callId: event.tool_call_id || "",
    name: event.tool_name || "tool",
    args: event.tool_arguments || {},
    output: "",
    ok: true,
    running: true,
    expanded: false,
    groupOpen: false,
  };
}

function findTool(entries: TranscriptEntry[], callId: string): ToolEntry | undefined {
  if (!callId) return undefined;
  for (let index = entries.length - 1; index >= 0; index -= 1) {
    const entry = entries[index];
    if (entry?.kind === "tool" && entry.callId === callId) return entry;
  }
  return undefined;
}

function sameTarget(left: HitTarget, right: HitTarget): boolean {
  return left.kind === right.kind && left.index === right.index;
}

function removeLastCharacter(value: string): string {
  return Array.from(value).slice(0, -1).join("");
}

function isPrintable(value: string): boolean {
  return !value.includes("\u001b") && !value.includes("\u0000") && value !== "\r" && value !== "\n";
}
