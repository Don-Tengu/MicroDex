import type { SavedSession } from "./protocol.ts";
import type { CursorPosition } from "./terminal.ts";
import {
  BOLD,
  RESET,
  bandBg,
  border,
  diffGreen,
  grayDim,
  muted,
  screenBg,
  scrollThumb,
  scrollTrack,
  selectionBg,
  text,
  textSecondary,
  warning,
} from "./theme.ts";
import {
  INSET,
  layoutTranscript,
  type HitTarget,
  type TranscriptEntry,
  type TranscriptHit,
} from "./transcript.ts";

export type { HitTarget, TranscriptEntry };

export type RenderedFrame = {
  lines: string[];
  cursor?: CursorPosition;
};

const REVERSE = "\x1b[7m";
const SPINNER_FRAMES = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"];
const HOME_MENU_ITEMS = ["Resume Session", "Changelog", "Quit"];
/** Tip line, blank gap, plus the three-row composer pinned to the bottom of the home screen. */
const HOME_FOOTER_ROWS = 5;
const transcriptLayoutCache = new WeakMap<TranscriptEntry[], Map<string, { lines: string[]; hits: TranscriptHit[] }>>();

type HomeMenuLayout = {
  cardWidth: number;
  start: number;
  left: number;
  menuTop: number;
};

function homeMenuLayout(width: number, height: number): HomeMenuLayout {
  const cardWidth = Math.min(78, width - 4);
  const panelHeight = HOME_MENU_ITEMS.length + 5;
  const start = Math.max(1, Math.floor((height - HOME_FOOTER_ROWS - panelHeight) / 2));
  return {
    cardWidth,
    start,
    left: Math.floor((width - cardWidth) / 2),
    menuTop: start + 4,
  };
}

export function homeMenuIndexAt(
  width: number,
  height: number,
  x: number,
  y: number,
): number | undefined {
  const layout = homeMenuLayout(width, height);
  const index = y - layout.menuTop;
  if (
    x < layout.left ||
    x >= layout.left + layout.cardWidth ||
    index < 0 ||
    index >= HOME_MENU_ITEMS.length
  ) {
    return undefined;
  }
  return index;
}

export function renderHome(view: {
  width: number;
  height: number;
  cwd: string;
  version: string;
  provider: string;
  model: string;
  menuIndex: number;
  draft: string;
  status: string;
  loading?: boolean;
  spinnerFrame?: number;
}): RenderedFrame {
  const lines = blankFrame(view.width, view.height);
  const menu = HOME_MENU_ITEMS;
  const { cardWidth, start } = homeMenuLayout(view.width, view.height);
  const inner = cardWidth - 4;
  const card = [
    ` Microdex  ${view.version}`,
    " A small coding agent for your terminal",
    "",
    ...menu.map((item, index) => {
      const hint = index === 2 ? "ctrl+q" : "enter";
      return fit(`  ${item}${" ".repeat(Math.max(1, inner - item.length - hint.length - 4))}${hint}`, inner);
    }),
  ];
  const panel = box(card, cardWidth);
  panel.forEach((line, index) => {
    const menuLine = index >= 4 && index < 4 + menu.length;
    const menuIndex = index - 4;
    const styled = menuLine
      ? menuIndex === view.menuIndex
        ? `${REVERSE}${line}${RESET}`
        : line
      : index === 1
        ? `${text}${line}${RESET}`
        : index === 2
          ? `${muted}${line}${RESET}`
          : line;
    put(lines, start + index, center(styled, cardWidth, view.width));
  });

  const tip = view.loading
    ? formatStatusLine(view.status || "Starting…", {
        animated: true,
        frame: view.spinnerFrame ?? 0,
        maxWidth: Math.max(8, view.width - INSET * 2),
      })
    : view.status
      ? formatStatusLine(view.status, {
          animated: false,
          frame: 0,
          maxWidth: Math.max(8, view.width - INSET * 2),
        })
      : `${muted}Type a task and press Enter to start in this directory.${RESET}`;
  put(lines, view.height - HOME_FOOTER_ROWS, padRow(`${" ".repeat(INSET)}${tip}`, view.width));
  const composerTop = view.height - 3;
  const composer = composerFrame(view.width, view.draft, view.provider, view.model);
  composer.lines.forEach((line, index) => put(lines, composerTop + index, line));
  return {
    lines,
    cursor: { x: composer.cursorX, y: composerTop + 1 },
  };
}

function resumeListLayout(height: number): { top: number; rows: number } {
  return { top: 6, rows: Math.max(1, height - 9) };
}

export function resumeCloseButtonHit(width: number, x: number, y: number): boolean {
  return y === 2 && x >= Math.max(0, width - 6) && x < width - 1;
}

export function resumeSearchBarHit(width: number, x: number, y: number): boolean {
  return y === 4 && x >= 2 && x < Math.max(2, width - 16);
}

export function resumeSessionIndexAt(
  width: number,
  height: number,
  sessionCount: number,
  selected: number,
  x: number,
  y: number,
): number | undefined {
  if (x < 0 || x >= width || sessionCount <= 0) return undefined;
  const layout = resumeListLayout(height);
  const startIndex = Math.max(
    0,
    Math.min(selected - layout.rows + 1, sessionCount - layout.rows),
  );
  const index = startIndex + y - layout.top;
  if (y < layout.top || y >= layout.top + Math.min(layout.rows, sessionCount - startIndex)) {
    return undefined;
  }
  return index;
}

export function renderResume(view: {
  width: number;
  height: number;
  cwd: string;
  branch?: string;
  path?: string;
  sessions: SavedSession[];
  totalSessions?: number;
  selected: number;
  query?: string;
  searching?: boolean;
  status: string;
}): RenderedFrame {
  const lines = blankFrame(view.width, view.height);
  const displayPath = view.path || view.cwd;
  const branchPrefix = view.branch ? `⎇ ${view.branch}  ` : "";
  const clippedPath = clipPlain(displayPath, Math.max(8, view.width - 4 - width(branchPrefix)));
  const location = view.branch
    ? `${muted}⎇ ${textSecondary}${clipPlain(view.branch, Math.max(4, view.width - 6))}  ${muted}${clippedPath}${RESET}`
    : `${muted}${clippedPath}${RESET}`;
  put(lines, 0, padRow(`  ${location}`, view.width));

  const closeLabel = "[x]";
  const titleText = "Resume session";
  const headerGap = Math.max(1, view.width - 2 - width(titleText) - closeLabel.length - 2);
  put(
    lines,
    2,
    padRow(`  ${BOLD}${text}${titleText}${RESET}${" ".repeat(headerGap)}${muted}${closeLabel}${RESET}`, view.width),
  );
  put(lines, 3, `${grayDim}${"─".repeat(view.width)}${RESET}`);

  const query = view.query || "";
  const searching = Boolean(view.searching);
  const totalCount = view.totalSessions ?? view.sessions.length;
  const countLabel = query.trim()
    ? `${view.sessions.length}/${totalCount} sessions`
    : `${totalCount} ${totalCount === 1 ? "session" : "sessions"}`;
  const maxSearchWidth = Math.max(8, view.width - 4 - width(countLabel) - 2);
  let searchShown: string;
  let searchPlainWidth: number;
  let cursor: CursorPosition | undefined;
  if (searching) {
    const fitted = fitTailInput("/ ", query, maxSearchWidth);
    searchPlainWidth = fitted.cursorOffset;
    searchShown = `${text}${fitted.shown}${RESET}`;
    cursor = { x: 2 + fitted.cursorOffset, y: 4 };
  } else if (query) {
    const clipped = clipPlain(`/ ${query}`, maxSearchWidth);
    searchPlainWidth = width(clipped);
    searchShown = `${text}${clipped}${RESET}`;
  } else {
    const clipped = clipPlain("/ to search", maxSearchWidth);
    searchPlainWidth = width(clipped);
    searchShown = `${muted}${clipped}${RESET}`;
  }
  const searchGap = Math.max(1, view.width - 2 - searchPlainWidth - width(countLabel) - 2);
  put(
    lines,
    4,
    padRow(`  ${searchShown}${" ".repeat(searchGap)}${muted}${countLabel}${RESET}`, view.width),
  );

  const groupLabel = clipPlain(resumeGroupLabel(view.cwd), Math.max(8, view.width - 10));
  const trailingRule = Math.max(0, view.width - 4 - width(groupLabel));
  put(
    lines,
    5,
    `${grayDim}── ${textSecondary}${groupLabel}${grayDim} ${"─".repeat(trailingRule)}${RESET}`,
  );

  const { top, rows: availableRows } = resumeListLayout(view.height);
  const selected = Math.min(view.selected, Math.max(0, view.sessions.length - 1));
  const startIndex = Math.max(
    0,
    Math.min(selected - availableRows + 1, view.sessions.length - availableRows),
  );
  const emptyBudget = Math.max(8, view.width - 4);
  if (view.sessions.length === 0) {
    if (view.status === "Loading sessions…") {
      put(lines, top + 1, padRow(`  ${muted}${clipPlain("Loading sessions…", emptyBudget)}${RESET}`, view.width));
    } else if (query.trim()) {
      put(
        lines,
        top + 1,
        padRow(`  ${textSecondary}${clipPlain(`No sessions match "${query}".`, emptyBudget)}${RESET}`, view.width),
      );
      put(lines, top + 2, padRow(`  ${muted}${clipPlain("Press Esc to clear search.", emptyBudget)}${RESET}`, view.width));
    } else {
      put(lines, top + 1, padRow(`  ${textSecondary}${clipPlain("No sessions found in this directory.", emptyBudget)}${RESET}`, view.width));
      put(
        lines,
        top + 2,
        padRow(`  ${muted}${clipPlain("Press Esc to go back and start a conversation from the home screen.", emptyBudget)}${RESET}`, view.width),
      );
    }
  } else {
    view.sessions.slice(startIndex, startIndex + availableRows).forEach((session, offset) => {
      const row = top + offset;
      const isSelected = selected === startIndex + offset;
      const date = relativeDate(session.updated_at);
      const titleBudget = Math.max(8, view.width - 2 - 2 - date.length - 4);
      const label = clipPlain(session.title || "Untitled session", titleBudget);
      const rowGap = Math.max(2, view.width - 2 - 2 - width(label) - date.length - 2);
      if (isSelected) {
        put(
          lines,
          row,
          `${bandBg}${text}  › ${label}${" ".repeat(rowGap)}${textSecondary}${date}  ${RESET}`,
        );
      } else {
        put(
          lines,
          row,
          `  ${muted}› ${textSecondary}${label}${" ".repeat(rowGap)}${muted}${date}  ${RESET}`,
        );
      }
    });
  }

  if (view.status && view.status !== "Loading sessions…") {
    const statusColor = view.status === "Copied session id" ? textSecondary : warning;
    put(lines, view.height - 3, padRow(`  ${statusColor}${clipPlain(view.status, Math.max(8, view.width - 4))}${RESET}`, view.width));
  }
  put(lines, view.height - 2, `${grayDim}${"─".repeat(view.width)}${RESET}`);
  const hints: Array<[string, string]> = searching
    ? [
        ["Esc", "clear"],
        ["Enter", "select"],
        ["↑/↓", "navigate"],
        ["Backspace", "erase"],
      ]
    : [
        ["Esc", "back"],
        ["Enter", "select"],
        ["↑/↓", "navigate"],
        ["/", "search"],
        ["d", "delete"],
        ["y", "copy id"],
      ];
  put(lines, view.height - 1, padRow(formatKeyHints(hints, view.width), view.width));
  return { lines, cursor };
}

export function renderChat(view: {
  width: number;
  height: number;
  provider: string;
  model: string;
  branch: string;
  path: string;
  cwd: string;
  entries: TranscriptEntry[];
  busy: boolean;
  approvalOpen?: boolean;
  status: string;
  elapsedMs?: number;
  spinnerFrame?: number;
  draft: string;
  scroll: number;
  selection?: TextSelection | null;
}): RenderedFrame {
  const lines = blankFrame(view.width, view.height);
  const location = view.branch
    ? `${textSecondary}${view.branch}${RESET}  ${muted}${view.path}${RESET}`
    : `${muted}${view.path}${RESET}`;
  put(lines, 0, fit(`${" ".repeat(INSET)}${location}`, view.width));

  const metrics = chatScrollMetrics(view.entries, view.width, view.height, view.scroll, view.cwd);
  const { transcriptTop, transcriptHeight, maxScroll } = metrics;
  const wrapped = metrics.wrappedLines;
  const start = metrics.windowStart;
  const visible = wrapped.slice(start, start + transcriptHeight);
  visible.forEach((line, index) => {
    const shown = view.selection ? paintSelection(line, start + index, view.selection) : line;
    put(lines, transcriptTop + index, padTranscript(shown, view.width - 3));
  });

  if (maxScroll > 0) {
    for (let row = 0; row < transcriptHeight; row += 1) {
      const glyph = row >= metrics.thumbTop && row < metrics.thumbTop + metrics.thumbHeight
        ? scrollThumb
        : scrollTrack;
      const screenRow = transcriptTop + row;
      const current = lines[screenRow];
      const plain = current.replace(/\x1b\[[0-9;?]*[ -/]*[@-~]/g, "");
      // A user-prompt padding row is spaces painted with the band color. Dropping it
      // because trim() is empty removes the rows above and below the text.
      const content = plain.trim() || current.includes("\x1b")
        ? current
        : " ".repeat(Math.max(0, view.width - 3));
      lines[screenRow] = `${content} ${glyph} `;
    }
  }

  if (view.status) {
    const formattedStatus = formatStatusLine(view.status, {
      animated: view.busy && !view.approvalOpen,
      approval: Boolean(view.approvalOpen),
      frame: view.spinnerFrame ?? 0,
      elapsedMs: view.elapsedMs,
      maxWidth: Math.max(8, view.width - INSET * 2),
    });
    put(lines, view.height - 7, padRow(`${" ".repeat(INSET)}${formattedStatus}`, view.width));
  }
  const composerTop = view.height - 5;
  const composer = composerFrame(view.width, view.draft, view.provider, view.model);
  composer.lines.forEach((line, index) => put(lines, composerTop + index, line));
  const footerHints: Array<[string, string]> = [
    ["Enter", view.busy ? "steer" : "send"],
    ["Ctrl+C", "interrupt"],
    ["Ctrl+Q", "quit"],
  ];
  put(lines, view.height - 1, padRow(formatKeyHints(footerHints, view.width, "  ·  "), view.width));
  return {
    lines,
    cursor: { x: composer.cursorX, y: composerTop + 1 },
  };
}

export function chatScrollLimit(
  entries: TranscriptEntry[],
  width: number,
  height: number,
  cwd: string,
): number {
  return chatScrollMetrics(entries, width, height, 0, cwd).maxScroll;
}

export type ChatScrollMetrics = {
  wrappedLines: string[];
  hits: TranscriptHit[];
  transcriptTop: number;
  transcriptHeight: number;
  totalLines: number;
  windowStart: number;
  maxScroll: number;
  scroll: number;
  thumbHeight: number;
  thumbTop: number;
};

export function chatScrollMetrics(
  entries: TranscriptEntry[],
  width: number,
  height: number,
  requestedScroll: number,
  cwd: string,
): ChatScrollMetrics {
  const transcriptTop = 3;
  const transcriptBottom = Math.max(transcriptTop, height - 8);
  const transcriptHeight = transcriptBottom - transcriptTop;
  const layout = cachedTranscriptLayout(entries, width - 3, cwd);
  const wrappedLines = layout.lines;
  const totalLines = wrappedLines.length;
  const maxScroll = Math.max(0, totalLines - transcriptHeight);
  const scroll = Math.min(maxScroll, Math.max(0, requestedScroll));
  const windowStart = Math.max(0, Math.max(0, totalLines - scroll) - transcriptHeight);
  const thumbHeight = maxScroll > 0
    ? Math.max(1, Math.min(transcriptHeight, Math.round((transcriptHeight * transcriptHeight) / totalLines)))
    : transcriptHeight;
  const thumbTravel = Math.max(0, transcriptHeight - thumbHeight);
  const fromTop = maxScroll - scroll;
  const thumbTop = maxScroll > 0 && thumbTravel > 0
    ? Math.round((fromTop / maxScroll) * thumbTravel)
    : 0;

  return {
    wrappedLines,
    hits: layout.hits,
    transcriptTop,
    transcriptHeight,
    totalLines,
    windowStart,
    maxScroll,
    scroll,
    thumbHeight,
    thumbTop,
  };
}

export type TextSelection = {
  anchorLine: number;
  anchorCol: number;
  headLine: number;
  headCol: number;
};

export function chatCellAt(
  entries: TranscriptEntry[],
  width: number,
  height: number,
  scroll: number,
  cwd: string,
  x: number,
  y: number,
): { line: number; col: number } | undefined {
  if (x < 0 || x >= width - 3) return undefined;
  const metrics = chatScrollMetrics(entries, width, height, scroll, cwd);
  if (y < metrics.transcriptTop || y >= metrics.transcriptTop + metrics.transcriptHeight) return undefined;
  const line = metrics.windowStart + (y - metrics.transcriptTop);
  if (line < 0 || line >= metrics.totalLines) return undefined;
  return { line, col: x };
}

export function selectionText(lines: string[], selection: TextSelection): string {
  const range = normalizeSelection(selection);
  const parts: string[] = [];
  for (let line = range.startLine; line <= range.endLine && line < lines.length; line += 1) {
    const plain = stripCsi(lines[line] ?? "");
    const start = line === range.startLine ? range.startCol : 0;
    const end = line === range.endLine ? range.endCol : Number.POSITIVE_INFINITY;
    parts.push(sliceColumns(plain, start, end));
  }
  return parts.join("\n").replace(/\s+$/u, "");
}

export function chatHitAt(
  entries: TranscriptEntry[],
  width: number,
  height: number,
  scroll: number,
  cwd: string,
  x: number,
  y: number,
): HitTarget | undefined {
  if (x < 0 || x >= width - 3) return undefined;
  const metrics = chatScrollMetrics(entries, width, height, scroll, cwd);
  if (y < metrics.transcriptTop || y >= metrics.transcriptTop + metrics.transcriptHeight) return undefined;
  const index = metrics.windowStart + (y - metrics.transcriptTop);
  return metrics.hits.find((hit) => index >= hit.start && index < hit.end)?.target;
}

export function invalidateChatLayout(entries: TranscriptEntry[]): void {
  transcriptLayoutCache.delete(entries);
}

function normalizeSelection(selection: TextSelection): {
  startLine: number;
  startCol: number;
  endLine: number;
  endCol: number;
} {
  const reversed =
    selection.anchorLine > selection.headLine ||
    (selection.anchorLine === selection.headLine && selection.anchorCol > selection.headCol);
  const startLine = reversed ? selection.headLine : selection.anchorLine;
  const startCol = reversed ? selection.headCol : selection.anchorCol;
  const endLine = reversed ? selection.anchorLine : selection.headLine;
  const endCol = (reversed ? selection.anchorCol : selection.headCol) + 1;
  return { startLine, startCol, endLine, endCol };
}

function paintSelection(line: string, lineIndex: number, selection: TextSelection): string {
  const range = normalizeSelection(selection);
  if (lineIndex < range.startLine || lineIndex > range.endLine) return line;
  const start = lineIndex === range.startLine ? range.startCol : 0;
  const end = lineIndex === range.endLine ? range.endCol : Number.POSITIVE_INFINITY;
  return highlightColumns(line, start, end);
}

function highlightColumns(line: string, start: number, end: number): string {
  if (end <= start) return line;
  let output = "";
  let column = 0;
  let index = 0;
  let active = false;
  let background = screenBg;
  while (index < line.length) {
    if (line[index] === "\u001b") {
      const sequence = /^\x1b\[[0-9;?]*[ -/]*[@-~]/.exec(line.slice(index));
      if (sequence) {
        output += sequence[0];
        if (sequence[0].includes("48;")) background = sequence[0];
        index += sequence[0].length;
        continue;
      }
    }
    const character = Array.from(line.slice(index))[0] ?? "";
    if (!character) break;
    const characterWidth = width(character);
    const next = column + characterWidth;
    if (!active && column < end && next > start) {
      output += selectionBg;
      active = true;
    } else if (active && column >= end) {
      output += background;
      active = false;
    }
    output += character;
    column = next;
    index += character.length;
  }
  return output;
}

function sliceColumns(text: string, start: number, end: number): string {
  let output = "";
  let column = 0;
  for (const character of Array.from(text)) {
    const characterWidth = width(character);
    if (column >= end) break;
    if (column + characterWidth > start) output += character;
    column += characterWidth;
  }
  return output;
}

function stripCsi(text: string): string {
  return text.replace(/\x1b\[[0-9;?]*[ -/]*[@-~]/g, "");
}

function padTranscript(line: string, widthLimit: number): string {
  const gap = widthLimit - width(line.replace(/\x1b\[[0-9;?]*[ -/]*[@-~]/g, ""));
  return gap > 0 ? line + " ".repeat(gap) : line;
}

function cachedTranscriptLayout(
  entries: TranscriptEntry[],
  widthLimit: number,
  cwd: string,
): { lines: string[]; hits: TranscriptHit[] } {
  let layouts = transcriptLayoutCache.get(entries);
  if (!layouts) {
    layouts = new Map();
    transcriptLayoutCache.set(entries, layouts);
  }
  const key = `${widthLimit}\0${cwd}`;
  let layout = layouts.get(key);
  if (!layout) {
    layout = layoutTranscript(entries, widthLimit, cwd);
    layouts.set(key, layout);
  }
  return layout;
}

export function chatScrollAtThumbTop(metrics: ChatScrollMetrics, requestedThumbTop: number): number {
  if (metrics.maxScroll === 0) return 0;
  const thumbTravel = metrics.transcriptHeight - metrics.thumbHeight;
  if (thumbTravel <= 0) return metrics.maxScroll;
  const thumbTop = Math.max(0, Math.min(thumbTravel, requestedThumbTop));
  const fromTop = Math.round((thumbTop / thumbTravel) * metrics.maxScroll);
  return metrics.maxScroll - fromTop;
}

export function renderChangelog(width: number, height: number, linesIn: string[], cwd: string): string[] {
  const lines = blankFrame(width, height);
  put(lines, 0, fit(`${text}Changelog${RESET}  ${muted}${cwd}${RESET}`, width));
  put(lines, 1, fit(`${muted}Recent repository commits${RESET}`, width));
  const available = Math.max(0, height - 5);
  linesIn.slice(0, available).forEach((line, index) => put(lines, 3 + index, fit(line, width - 2)));
  put(lines, height - 2, fit(`${muted}Esc back${RESET}`, width));
  return lines;
}

export function renderApproval(
  background: string[],
  width: number,
  height: number,
  approval: { toolName: string; cwd: string; details: string; scroll: number },
): string[] {
  const lines = [...background];
  const cardWidth = Math.min(width - 4, 100);
  const cardHeight = Math.min(height - 4, 16);
  const x = Math.max(0, Math.floor((width - cardWidth) / 2));
  const y = Math.max(1, Math.floor((height - cardHeight) / 2));
  const contentWidth = cardWidth - 4;
  const details = wrapText(approval.details || "(no arguments)", contentWidth);
  const displayRows = Math.max(1, cardHeight - 6);
  const visibleDetails = details.slice(approval.scroll, approval.scroll + displayRows);
  const content = [
    `Tool approval · ${approval.toolName}`,
    `cwd: ${approval.cwd}`,
    ...visibleDetails,
    `${approval.scroll + displayRows < details.length ? "↓ more" : ""}  y approve  ·  n / Esc deny`,
  ];
  const panel = box(content, cardWidth);
  panel.forEach((line, index) => put(lines, y + index, " ".repeat(x) + `${warning}${line}${RESET}`));
  return lines;
}

function wrapText(text: string, widthLimit: number): string[] {
  const result: string[] = [];
  for (const sourceLine of text.split("\n")) {
    let row = "";
    let rowWidth = 0;
    for (const character of Array.from(sourceLine)) {
      const characterWidth = width(character);
      if (row && rowWidth + characterWidth > widthLimit) {
        result.push(row);
        row = "";
        rowWidth = 0;
      }
      row += character;
      rowWidth += characterWidth;
    }
    result.push(row);
  }
  return result;
}

function box(content: string[], widthLimit: number): string[] {
  const inner = Math.max(8, widthLimit - 4);
  return [
    `+${"-".repeat(widthLimit - 2)}+`,
    ...content.map((line) => `| ${fit(line, inner)} |`),
    `+${"-".repeat(widthLimit - 2)}+`,
  ];
}

function blankFrame(widthLimit: number, height: number): string[] {
  return Array.from({ length: Math.max(1, height) }, () => " ".repeat(Math.max(1, widthLimit)));
}

function put(lines: string[], row: number, text: string): void {
  if (row >= 0 && row < lines.length) lines[row] = text;
}

function center(text: string, itemWidth: number, totalWidth: number): string {
  const left = Math.max(0, Math.floor((totalWidth - itemWidth) / 2));
  return " ".repeat(left) + text;
}

function fit(text: string, widthLimit: number): string {
  const raw = text.replace(/\x1b\[[0-9;?]*[ -/]*[@-~]/g, "");
  if (width(raw) <= widthLimit) return text + " ".repeat(Math.max(0, widthLimit - width(raw)));
  let output = "";
  let used = 0;
  for (const character of Array.from(raw)) {
    const characterWidth = width(character);
    if (used + characterWidth > Math.max(0, widthLimit - 1)) break;
    output += character;
    used += characterWidth;
  }
  return output + "…" + " ".repeat(Math.max(0, widthLimit - used - 1));
}

function composerFrame(
  widthLimit: number,
  draft: string,
  provider: string,
  model: string,
): { lines: string[]; cursorX: number } {
  const frameWidth = Math.max(0, widthLimit - 2);
  const composerInnerWidth = Math.max(0, widthLimit - 4);
  const providerModel = [provider, model].filter(Boolean).join(" · ");
  const modelWidth = Math.min(width(providerModel), Math.max(0, composerInnerWidth - 10));
  const promptWidth = Math.max(0, composerInnerWidth - modelWidth - (modelWidth > 0 ? 1 : 0));
  const prompt = fitInput(draft, promptWidth);
  const modelText = modelWidth > 0 ? fit(providerModel, modelWidth) : "";
  const spacer = " ".repeat(Math.max(0, composerInnerWidth - width(prompt.text) - width(modelText)));
  return {
    lines: [
      `${border}╭${"─".repeat(frameWidth)}╮${RESET}`,
      `${border}│${RESET} ${text}${prompt.text}${RESET}${spacer}${muted}${modelText}${RESET} ${border}│${RESET}`,
      `${border}╰${"─".repeat(frameWidth)}╯${RESET}`,
    ],
    cursorX: 2 + prompt.cursorOffset,
  };
}

function fitTailInput(
  prefix: string,
  value: string,
  widthLimit: number,
): { shown: string; cursorOffset: number } {
  if (widthLimit <= 0) return { shown: "", cursorOffset: 0 };
  const maxTextBudget = Math.max(0, widthLimit - 1);
  const full = `${prefix}${value}`;
  if (width(full) <= maxTextBudget) {
    return { shown: full, cursorOffset: width(full) };
  }
  const tailBudget = Math.max(0, maxTextBudget - width(prefix) - width("…"));
  let tail = "";
  for (const character of Array.from(value).reverse()) {
    if (width(character) + width(tail) > tailBudget) break;
    tail = character + tail;
  }
  const shown = `${prefix}…${tail}`;
  return { shown, cursorOffset: width(shown) };
}

function fitInput(draft: string, widthLimit: number): { text: string; cursorOffset: number } {
  if (widthLimit <= 0) return { text: "", cursorOffset: 0 };
  const { shown, cursorOffset } = fitTailInput("› ", draft, widthLimit);
  return {
    text: shown + " ".repeat(Math.max(0, widthLimit - cursorOffset)),
    cursorOffset,
  };
}

function width(text: string): number {
  let total = 0;
  for (const character of Array.from(text)) {
    const code = character.codePointAt(0) ?? 0;
    total +=
      code >= 0x1100 &&
      (code <= 0x115f || code === 0x2329 || code === 0x232a || (code >= 0x2e80 && code <= 0xa4cf) || (code >= 0xac00 && code <= 0xd7a3) || (code >= 0xf900 && code <= 0xfaff) || (code >= 0xfe10 && code <= 0xfe6f) || (code >= 0xff00 && code <= 0xff60) || (code >= 0x1f300 && code <= 0x1faff))
        ? 2
        : 1;
  }
  return total;
}

function padRow(row: string, widthLimit: number): string {
  const plainWidth = width(stripCsi(row));
  const gap = widthLimit - plainWidth;
  return gap > 0 ? row + " ".repeat(gap) : row;
}

function clipPlain(raw: string, widthLimit: number): string {
  if (widthLimit <= 0) return "";
  if (width(raw) <= widthLimit) return raw;
  let output = "";
  let used = 0;
  for (const character of Array.from(raw)) {
    const characterWidth = width(character);
    if (used + characterWidth > Math.max(0, widthLimit - 1)) break;
    output += character;
    used += characterWidth;
  }
  return `${output}…`;
}

function resumeGroupLabel(cwd: string): string {
  const parts = cwd.split(/[\\/]/).filter(Boolean);
  if (parts.length >= 2) return `${parts[parts.length - 2]}-${parts[parts.length - 1]}`;
  return parts[0] || cwd || "sessions";
}

function formatKeyHints(
  items: Array<[string, string]>,
  widthLimit: number,
  separator = "  |  ",
): string {
  let output = "  ";
  let used = 2;
  const useColon = separator.includes("|");
  for (const [key, label] of items) {
    const separatorPlain = output === "  " ? "" : separator;
    const itemPlain = useColon ? `${key}:${label}` : `${key} ${label}`;
    const needed = separatorPlain.length + width(itemPlain);
    if (used + needed > Math.max(4, widthLimit - 2)) break;
    if (separatorPlain) output += `${grayDim}${separator}`;
    output += useColon ? `${text}${key}${muted}:${label}` : `${text}${key} ${muted}${label}`;
    used += needed;
  }
  return `${output}${RESET}`;
}

function formatStatusLine(
  rawStatus: string,
  options: {
    animated: boolean;
    approval?: boolean;
    frame: number;
    elapsedMs?: number;
    maxWidth: number;
  },
): string {
  const elapsed =
    options.animated && options.elapsedMs !== undefined && options.elapsedMs >= 500
      ? ` · ${formatElapsed(options.elapsedMs)}`
      : "";
  const labelBudget = Math.max(6, options.maxWidth - 2 - width(elapsed));
  const label = clipPlain(rawStatus, labelBudget);

  if (options.approval) {
    return `${warning}◆ ${textSecondary}${label}${RESET}`;
  }
  if (options.animated) {
    const spinner = SPINNER_FRAMES[options.frame % SPINNER_FRAMES.length];
    return `${textSecondary}${spinner} ${shimmerText(label, options.frame)}${grayDim}${elapsed}${RESET}`;
  }
  const lower = label.toLowerCase();
  if (
    lower.includes("interrupt") ||
    lower.includes("error") ||
    lower.includes("exited") ||
    lower.includes("denied") ||
    lower.includes("no active turn") ||
    lower.includes("closed")
  ) {
    return `${warning}● ${textSecondary}${label}${RESET}`;
  }
  if (lower === "ready" || lower.startsWith("approved")) {
    return `${diffGreen}● ${muted}${label}${RESET}`;
  }
  return `${muted}· ${label}${RESET}`;
}

function shimmerText(raw: string, tick: number): string {
  const chars = Array.from(raw);
  if (chars.length === 0) return "";
  const cycle = chars.length + 12;
  const head = (tick % cycle) - 4;
  let output = "";
  let prevIntensity = -1;
  for (let index = 0; index < chars.length; index += 1) {
    const dist = Math.abs(index - head);
    const intensity = Math.max(0, 1 - dist / 3.5);
    const channel = Math.round(108 + (225 - 108) * intensity);
    if (channel !== prevIntensity) {
      output += `\x1b[38;2;${channel};${channel};${channel}m`;
      prevIntensity = channel;
    }
    output += chars[index];
  }
  return `${output}${RESET}`;
}

function formatElapsed(ms: number): string {
  const totalSeconds = Math.max(0, ms / 1000);
  if (totalSeconds < 60) return `${totalSeconds.toFixed(1)}s`;
  const mins = Math.floor(totalSeconds / 60);
  const secs = Math.floor(totalSeconds % 60);
  return `${mins}m${String(secs).padStart(2, "0")}s`;
}

function relativeDate(value: string): string {
  if (!value) return "unknown";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "unknown";
  const seconds = Math.max(0, Math.floor((Date.now() - date.getTime()) / 1000));
  if (seconds < 60) return "just now";
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`;
  return `${Math.floor(seconds / 86400)}d ago`;
}
