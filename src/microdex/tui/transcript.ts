import type { HistoryMessage } from "./protocol.ts";
import { renderMarkdown } from "./markdown.ts";
import { BOLD, RESET, bandBg, diffGreen, diffRed, muted, text, textSecondary, warning } from "./theme.ts";

/** Grok scrollback inset: two columns on each side, clear of the terminal edge. */
export const INSET = 2;
/** Space inside the user band, before the prompt marker. */
const BAND_PAD = 2;
const BULLET = "\u25c6 ";
const COLLAPSED_PROMPT_LINES = 3;
const READ_HEAD_LINES = 5;
const READ_TAIL_LINES = 3;
const SEARCH_MATCH_LIMIT = 20;
const OUTPUT_HEAD_LINES = 12;
const OUTPUT_TAIL_LINES = 8;
const THINKING_TAIL_LINES = 3;

export type ToolEntry = {
  kind: "tool";
  callId: string;
  name: string;
  args: Record<string, unknown>;
  output: string;
  ok: boolean;
  running: boolean;
  expanded: boolean;
  groupOpen: boolean;
};

export type ThinkingEntry = {
  kind: "thinking";
  text: string;
  running: boolean;
  expanded: boolean;
  startedAt: number;
  elapsedMs?: number;
};

export type TranscriptEntry =
  | { kind: "user"; text: string; expanded: boolean }
  | { kind: "assistant"; text: string }
  | { kind: "system"; text: string }
  | ThinkingEntry
  | ToolEntry;

export type HitTarget =
  | { kind: "user"; index: number }
  | { kind: "group"; index: number }
  | { kind: "tool"; index: number }
  | { kind: "thinking"; index: number };

export type TranscriptHit = {
  start: number;
  end: number;
  target: HitTarget;
};

export type TranscriptLayout = {
  lines: string[];
  hits: TranscriptHit[];
};

export function historyToTranscript(history: HistoryMessage[]): TranscriptEntry[] {
  const entries: TranscriptEntry[] = [];
  const pending = new Map<string, ToolEntry>();
  for (const message of history) {
    if (message.role === "user") {
      entries.push({ kind: "user", text: message.content, expanded: false });
      continue;
    }
    if (message.role === "reasoning") {
      const text = message.summary || "";
      if (text) {
        entries.push({
          kind: "thinking",
          text,
          running: false,
          expanded: false,
          startedAt: 0,
        });
      }
      continue;
    }
    if (message.role === "assistant") {
      if (message.content) entries.push({ kind: "assistant", text: message.content });
      for (const call of message.tool_calls ?? []) {
        const tool = toolEntry(call.id, call.name, call.arguments || {}, "", true, false);
        entries.push(tool);
        if (call.id) pending.set(call.id, tool);
      }
      continue;
    }
    const output = message.content || "";
    const matched = message.tool_call_id ? pending.get(message.tool_call_id) : undefined;
    if (matched) {
      matched.output = output;
      matched.ok = !outputLooksFailed(output);
      matched.running = false;
      continue;
    }
    entries.push(toolEntry(message.tool_call_id || "", "tool", {}, output, !outputLooksFailed(output), false));
  }
  return entries;
}

export function layoutTranscript(entries: TranscriptEntry[], widthLimit: number, cwd: string): TranscriptLayout {
  const lines: string[] = [];
  const hits: TranscriptHit[] = [];
  const width = contentWidth(widthLimit);
  let index = 0;
  while (index < entries.length) {
    const entry = entries[index];
    if (entry?.kind === "tool" && verbKind(entry.name)) {
      let end = index + 1;
      while (end < entries.length) {
        const next = entries[end];
        if (next?.kind !== "tool" || !verbKind(next.name)) break;
        end += 1;
      }
      pushGroup(lines, hits, entries, index, end, width, cwd);
      index = end;
      continue;
    }
    if (entry?.kind === "tool") {
      let end = index + 1;
      while (end < entries.length) {
        const next = entries[end];
        if (next?.kind !== "tool" || verbKind(next.name)) break;
        end += 1;
      }
      if (end - index >= 2) pushGroup(lines, hits, entries, index, end, width, cwd);
      else pushTool(lines, hits, entry, index, width, cwd, 0);
      index = end;
      continue;
    }
    if (entry?.kind === "user") pushUser(lines, hits, entry, index, width);
    else if (entry?.kind === "thinking") pushThinking(lines, hits, entry, index, width);
    else if (entry?.kind === "assistant") pushMarkdown(lines, entry.text, width);
    else if (entry?.kind === "system") pushPlain(lines, `· ${entry.text}`, warning, width);
    index += 1;
  }
  return { lines, hits };
}

export function promptFolds(text: string, widthLimit: number): boolean {
  return wrapSegments(text, promptBodyWidth(contentWidth(widthLimit))).length > COLLAPSED_PROMPT_LINES;
}

export function toggleTranscriptEntry(
  entries: TranscriptEntry[],
  target: HitTarget,
  widthLimit: number,
): boolean {
  if (target.kind === "user") {
    const entry = entries[target.index];
    if (entry?.kind !== "user" || !promptFolds(entry.text, widthLimit)) return false;
    entry.expanded = !entry.expanded;
    return true;
  }
  if (target.kind === "group") {
    const entry = entries[target.index];
    if (entry?.kind !== "tool") return false;
    entry.groupOpen = !entry.groupOpen;
    return true;
  }
  if (target.kind === "thinking") {
    const entry = entries[target.index];
    if (entry?.kind !== "thinking" || !entry.text) return false;
    entry.expanded = !entry.expanded;
    return true;
  }
  const entry = entries[target.index];
  if (entry?.kind !== "tool" || !toolHasBody(entry)) return false;
  entry.expanded = !entry.expanded;
  return true;
}

function formatThought(ms: number): string {
  const secs = ms / 1000;
  if (secs < 60) return `${secs.toFixed(1)}s`;
  const mins = Math.floor(secs / 60);
  const remaining = secs - mins * 60;
  return `${mins}m${remaining.toFixed(0)}s`;
}

function pushThinking(
  lines: string[],
  hits: TranscriptHit[],
  entry: ThinkingEntry,
  index: number,
  width: number,
): void {
  const label = entry.running
    ? "Thinking\u2026"
    : entry.elapsedMs != null
      ? `Thought for ${formatThought(entry.elapsedMs)}`
      : "Thought";
  const start = lines.length;
  const column = textColumnWidth(width);
  lines.push(`${contentIndent()}${clipAnsi(`${bullet()}${muted}${BOLD}${label}${RESET}`, column)}`);
  const showBody = entry.text && (entry.expanded || entry.running);
  if (showBody) {
    const wrapped = wrapSegments(entry.text, Math.max(8, column - 2));
    const visible =
      entry.expanded || wrapped.length <= THINKING_TAIL_LINES
        ? wrapped
        : ["\u2026", ...wrapped.slice(-THINKING_TAIL_LINES)];
    for (const part of visible) {
      lines.push(`${contentIndent()}${clipAnsi(`  ${muted}${part}${RESET}`, column)}`);
    }
  }
  hits.push({ start, end: lines.length, target: { kind: "thinking", index } });
  lines.push("");
}

function toolEntry(
  callId: string,
  name: string,
  args: Record<string, unknown>,
  output: string,
  ok: boolean,
  running: boolean,
): ToolEntry {
  return { kind: "tool", callId, name, args, output, ok, running, expanded: false, groupOpen: false };
}

function outputLooksFailed(output: string): boolean {
  return output === "user declined tool execution" || output.startsWith("unknown tool:");
}

function verbKind(name: string): boolean {
  return name === "read_file" || name === "rg";
}

function contentWidth(widthLimit: number): number {
  return Math.max(8, widthLimit - INSET * 2);
}

function toolHasBody(entry: ToolEntry): boolean {
  if (entry.name === "apply_patch" && stringArg(entry.args, "patch").trim()) return true;
  if (entry.running) return entry.output.trim().length > 0;
  return true;
}

function pushUser(
  lines: string[],
  hits: TranscriptHit[],
  entry: Extract<TranscriptEntry, { kind: "user" }>,
  index: number,
  width: number,
): void {
  const inner = promptBodyWidth(width);
  const wrapped = wrapSegments(entry.text || " ", inner);
  const folds = wrapped.length > COLLAPSED_PROMPT_LINES;
  const visible = !folds || entry.expanded ? wrapped : wrapped.slice(0, COLLAPSED_PROMPT_LINES);
  if (folds && !entry.expanded) {
    const mark = " \u2026";
    const budget = Math.max(1, inner - displayWidth(mark));
    visible[visible.length - 1] = cut(visible[visible.length - 1] || "", budget) + mark;
  }
  const start = lines.length;
  const gutter = " ".repeat(BAND_PAD);
  lines.push(inset(bandLine("", "", width)));
  visible.forEach((part, row) => {
    const prefix = row === 0 ? `${gutter}\u203a ` : `${gutter}  `;
    lines.push(inset(bandLine(prefix, part, width)));
  });
  lines.push(inset(bandLine("", "", width)));
  hits.push({ start, end: lines.length, target: { kind: "user", index } });
  lines.push("");
}

function pushMarkdown(lines: string[], source: string, width: number): void {
  const pad = " ".repeat(INSET);
  for (const line of renderMarkdown(source || " ", width)) {
    lines.push(line ? `${pad}${line}` : "");
  }
  lines.push("");
}

function pushPlain(lines: string[], text: string, color: string, width: number): void {
  for (const part of wrapSegments(text || " ", textColumnWidth(width))) {
    lines.push(`${contentIndent()}${color}${part}${RESET}`);
  }
  lines.push("");
}

function pushGroup(
  lines: string[],
  hits: TranscriptHit[],
  entries: TranscriptEntry[],
  startIndex: number,
  endIndex: number,
  width: number,
  cwd: string,
): void {
  const members = entries.slice(startIndex, endIndex).filter((entry): entry is ToolEntry => entry.kind === "tool");
  const header = entries[startIndex];
  const open = header?.kind === "tool" && header.groupOpen;
  const label = groupLabel(members);
  const failed = label.failed > 0 ? `${diffRed} \u00b7 ${label.failed} failed${RESET}` : "";
  const start = lines.length;
  lines.push(`${contentIndent()}${clipAnsi(`${bullet()}${text}${BOLD}${label.text}${RESET}${failed}`, textColumnWidth(width))}`);
  hits.push({ start, end: lines.length, target: { kind: "group", index: startIndex } });
  if (open) {
    members.forEach((member, offset) => {
      pushTool(lines, hits, member, startIndex + offset, width, cwd, 2);
    });
  }
  lines.push("");
}

function pushTool(
  lines: string[],
  hits: TranscriptHit[],
  entry: ToolEntry,
  index: number,
  width: number,
  cwd: string,
  indent: number,
): void {
  const pad = " ".repeat(indent);
  const header = toolHeader(entry, cwd);
  const start = lines.length;
  const column = textColumnWidth(width);
  lines.push(`${contentIndent()}${clipAnsi(`${pad}${bullet()}${header}`, column)}`);
  if (entry.expanded && toolHasBody(entry)) {
    const bodyWidth = Math.max(8, column - indent - 2);
    for (const part of toolBody(entry, bodyWidth)) {
      lines.push(`${contentIndent()}${" ".repeat(indent + 2)}${muted}${part}${RESET}`);
    }
  }
  hits.push({ start, end: lines.length, target: { kind: "tool", index } });
  if (indent === 0) lines.push("");
}

type Bucket = "file" | "search" | "command" | "edit" | "tool";

function bucketOf(name: string): Bucket {
  if (name === "read_file") return "file";
  if (name === "rg") return "search";
  if (name === "exec_command") return "command";
  if (name === "apply_patch") return "edit";
  return "tool";
}

function groupLabel(members: ToolEntry[]): { text: string; failed: number } {
  const order: Bucket[] = [];
  const counts: Record<Bucket, number> = { file: 0, search: 0, command: 0, edit: 0, tool: 0 };
  let failed = 0;
  let running = false;
  for (const member of members) {
    const kind = bucketOf(member.name);
    if (counts[kind] === 0) order.push(kind);
    counts[kind] += kind === "edit" ? Math.max(1, parsePatch(stringArg(member.args, "patch")).length) : 1;
    if (member.running) running = true;
    else if (!member.ok) failed += 1;
  }
  const text = order
    .map((kind) => {
      const count = counts[kind];
      const verb = bucketVerb(kind, running);
      const noun = bucketNoun(kind, count);
      return `${verb} ${count} ${noun}`;
    })
    .join(", ");
  return { text, failed };
}

function bucketVerb(kind: Bucket, running: boolean): string {
  if (kind === "file") return running ? "Reading" : "Read";
  if (kind === "search") return running ? "Searching" : "Searched";
  if (kind === "edit") return running ? "Editing" : "Edited";
  if (kind === "tool") return running ? "Calling" : "Called";
  return running ? "Running" : "Ran";
}

function bucketNoun(kind: Bucket, count: number): string {
  if (kind === "file" || kind === "edit") return count === 1 ? "file" : "files";
  if (kind === "search") return count === 1 ? "pattern" : "patterns";
  if (kind === "tool") return count === 1 ? "tool" : "tools";
  return count === 1 ? "command" : "commands";
}

function bullet(): string {
  return `${muted}${BULLET}${RESET}`;
}

function toolHeader(entry: ToolEntry, cwd: string): string {
  if (entry.name === "read_file") {
    const path = displayPath(stringArg(entry.args, "path"), cwd) || "(missing path)";
    return `${text}${BOLD}Read${RESET} ${path}${failedMark(entry)}`;
  }
  if (entry.name === "rg") {
    const pattern = stringArg(entry.args, "pattern");
    const path = displayPath(stringArg(entry.args, "path") || ".", cwd);
    const summary = entry.running ? "" : matchSummary(entry);
    return `${text}${BOLD}Search${RESET} "${pattern}" in ${path}${muted}${summary}${RESET}${failedMark(entry)}`;
  }
  if (entry.name === "exec_command") {
    const command = stringArg(entry.args, "cmd").replaceAll("\n", " ").trim() || "\u2026";
    const color = !entry.running && !entry.ok ? diffRed : text;
    const verb = entry.running ? "Running" : "Ran";
    return `${text}${BOLD}${verb}${RESET} ${color}${command}${RESET}`;
  }
  if (entry.name === "apply_patch") return patchHeader(entry, cwd);
  const title = entry.name || "tool";
  return `${text}${BOLD}${title}${RESET}${failedMark(entry)}`;
}

function toolBody(entry: ToolEntry, width: number): string[] {
  const output = entry.output.replaceAll("\r\n", "\n").replaceAll("\r", "\n");
  if (entry.name === "read_file" && entry.ok) {
    return clipWindow(output, READ_HEAD_LINES, READ_TAIL_LINES, "lines omitted").map((line) => clip(line, width));
  }
  if (entry.name === "rg" && entry.ok) return clipHead(output, SEARCH_MATCH_LIMIT, "more").map((line) => clip(line, width));
  const text = entry.name === "apply_patch" && entry.ok ? stringArg(entry.args, "patch") || output : output;
  return clipWindow(text, OUTPUT_HEAD_LINES, OUTPUT_TAIL_LINES, "lines omitted").map((line) => clip(line, width));
}

function matchSummary(entry: ToolEntry): string {
  if (!entry.ok) return "";
  const count = nonEmptyLines(entry.output).length;
  if (count === 0) return " (no matches)";
  if (count === 1) return " (1 match)";
  return ` (${count} matches)`;
}

function patchHeader(entry: ToolEntry, cwd: string): string {
  const files = parsePatch(stringArg(entry.args, "patch"));
  const mark = failedMark(entry);
  if (files.length === 1) {
    const file = files[0];
    if (!file) return `${text}${BOLD}Edited${RESET} patch${mark}`;
    const path = displayPath(file.path, cwd);
    if (file.kind === "add") return `${text}${BOLD}Add${RESET} ${path}${mark}`;
    if (file.kind === "delete") return `${text}${BOLD}Delete${RESET} ${path}${mark}`;
    return `${text}${BOLD}Edit${RESET} ${path} ${diffGreen}+${file.added}${RESET}${muted}/${RESET}${diffRed}-${file.removed}${RESET}${mark}`;
  }
  if (files.length > 1) return `${text}${BOLD}Edited${RESET} ${files.length} files${mark}`;
  return `${text}${BOLD}Edited${RESET} patch${mark}`;
}

type PatchFile = { kind: "add" | "update" | "delete"; path: string; added: number; removed: number };

function parsePatch(patch: string): PatchFile[] {
  const files: PatchFile[] = [];
  let current: PatchFile | undefined;
  for (const line of patch.replaceAll("\r\n", "\n").replaceAll("\r", "\n").split("\n")) {
    const header = patchHeaderKind(line);
    if (header) {
      if (current) files.push(current);
      current = { kind: header.kind, path: header.path, added: 0, removed: 0 };
      continue;
    }
    if (!current || line.startsWith("*** ")) continue;
    if (line.startsWith("+") && !line.startsWith("+++")) current.added += 1;
    else if (line.startsWith("-") && !line.startsWith("---")) current.removed += 1;
  }
  if (current) files.push(current);
  return files;
}

function patchHeaderKind(line: string): { kind: PatchFile["kind"]; path: string } | undefined {
  const prefixes: Array<[string, PatchFile["kind"]]> = [
    ["*** Add File: ", "add"],
    ["*** Delete File: ", "delete"],
    ["*** Update File: ", "update"],
  ];
  for (const [prefix, kind] of prefixes) {
    if (line.startsWith(prefix)) return { kind, path: line.slice(prefix.length).trim() };
  }
  return undefined;
}

function failedMark(entry: ToolEntry): string {
  if (entry.running || entry.ok) return "";
  return `${diffRed} \u00b7 failed${RESET}`;
}

function nonEmptyLines(text: string): string[] {
  return text.replaceAll("\r\n", "\n").replaceAll("\r", "\n").split("\n").filter((line) => line.length > 0);
}

function clipHead(text: string, limit: number, unit: string): string[] {
  const lines = nonEmptyLines(text);
  if (lines.length <= limit) return lines.length ? lines : ["(empty)"];
  return [...lines.slice(0, limit), `\u2026 ${lines.length - limit} ${unit}`];
}

function clipWindow(text: string, head: number, tail: number, unit: string): string[] {
  const lines = text.split("\n");
  while (lines.length > 0 && lines[lines.length - 1] === "") lines.pop();
  if (lines.length === 0) return ["(empty)"];
  if (lines.length <= head + tail) return lines;
  const omitted = lines.length - head - tail;
  return [...lines.slice(0, head), `\u2026 ${omitted} ${unit}`, ...lines.slice(lines.length - tail)];
}

function stringArg(args: Record<string, unknown>, key: string): string {
  const value = args[key];
  return typeof value === "string" ? value : "";
}

export function displayPath(path: string, cwd: string): string {
  if (!path) return "";
  const normalized = path.replaceAll("\\", "/");
  const root = cwd.replaceAll("\\", "/").replace(/\/$/, "");
  if (!root) return path;
  if (normalized === root) return ".";
  if (normalized.startsWith(`${root}/`)) return normalized.slice(root.length + 1);
  return path;
}

function inset(line: string): string {
  return `${" ".repeat(INSET)}${line}`;
}

/** Same column as the prompt marker, so replies and tool rows line up with the prompt text. */
function contentIndent(): string {
  return " ".repeat(INSET + BAND_PAD);
}

function textColumnWidth(content: number): number {
  return Math.max(8, content - BAND_PAD);
}

function promptBodyWidth(content: number): number {
  return Math.max(8, content - BAND_PAD - 2);
}

function bandLine(prefix: string, body: string, width: number): string {
  const rest = Math.max(0, width - displayWidth(prefix + body));
  // Real spaces keep the band color. A cursor-only fill is not counted as width, so the
  // following screen padding overwrites the row and the vertical padding disappears.
  return `${bandBg}${textSecondary}${prefix}${text}${body}${" ".repeat(rest)}${RESET}`;
}

function clipAnsi(text: string, width: number): string {
  if (displayWidth(stripAnsi(text)) <= width) return text;
  return `${clip(stripAnsi(text), width)}${RESET}`;
}

function cut(text: string, width: number): string {
  if (displayWidth(text) <= width) return text;
  let output = "";
  let used = 0;
  for (const character of Array.from(text)) {
    const characterWidth = charWidth(character);
    if (used + characterWidth > width) break;
    output += character;
    used += characterWidth;
  }
  return output;
}

function clip(text: string, width: number): string {
  const plain = stripAnsi(text);
  if (displayWidth(plain) <= width) return plain;
  const budget = Math.max(0, width - 1);
  let output = "";
  let used = 0;
  for (const character of Array.from(plain)) {
    const characterWidth = charWidth(character);
    if (used + characterWidth > budget) break;
    output += character;
    used += characterWidth;
  }
  return `${output}\u2026`;
}

function wrapSegments(text: string, width: number): string[] {
  const result: string[] = [];
  const limit = Math.max(1, width);
  for (const sourceLine of text.split("\n")) {
    if (sourceLine === "") {
      result.push("");
      continue;
    }
    let row = "";
    let rowWidth = 0;
    for (const character of Array.from(sourceLine)) {
      const characterWidth = charWidth(character);
      if (row && rowWidth + characterWidth > limit) {
        result.push(row);
        row = "";
        rowWidth = 0;
      }
      row += character;
      rowWidth += characterWidth;
    }
    result.push(row);
  }
  return result.length ? result : [""];
}

function stripAnsi(text: string): string {
  return text.replace(/\x1b\[[0-9;?]*[ -/]*[@-~]/g, "");
}

function displayWidth(text: string): number {
  let total = 0;
  for (const character of Array.from(stripAnsi(text))) total += charWidth(character);
  return total;
}

function charWidth(character: string): number {
  const code = character.codePointAt(0) ?? 0;
  return code >= 0x1100 &&
    (code <= 0x115f ||
      code === 0x2329 ||
      code === 0x232a ||
      (code >= 0x2e80 && code <= 0xa4cf) ||
      (code >= 0xac00 && code <= 0xd7a3) ||
      (code >= 0xf900 && code <= 0xfaff) ||
      (code >= 0xfe10 && code <= 0xfe6f) ||
      (code >= 0xff00 && code <= 0xff60) ||
      (code >= 0x1f300 && code <= 0x1faff))
    ? 2
    : 1;
}
