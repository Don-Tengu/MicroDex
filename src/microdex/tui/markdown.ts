import {
  BOLD,
  ITALIC,
  RESET,
  STRIKE,
  UNDERLINE,
  charWidth,
  codeText,
  diffGreen,
  displayWidth,
  grayDim,
  muted,
  text,
  textSecondary,
} from "./theme.ts";

type SpanStyle = {
  color?: string;
  bold?: boolean;
  italic?: boolean;
  strike?: boolean;
  underline?: boolean;
};

type StyledSpan = {
  text: string;
  style: SpanStyle;
};

type Align = "left" | "center" | "right";

type Block =
  | { kind: "blank" }
  | { kind: "hr" }
  | { kind: "heading"; level: number; text: string }
  | { kind: "code"; lang: string; lines: string[] }
  | { kind: "quote"; lines: string[] }
  | { kind: "list"; items: ListItem[] }
  | { kind: "table"; headers: string[]; aligns: Align[]; rows: string[][] }
  | { kind: "paragraph"; lines: string[] };

type ListItem = {
  indent: number;
  marker: string;
  checked?: boolean;
  text: string;
};

/** Render Markdown source into styled terminal lines constrained to `width` columns. */
export function renderMarkdown(source: string, width: number): string[] {
  const limit = Math.max(16, width);
  const proseLimit = Math.max(10, limit - 4);
  const blocks = parseBlocks(source);
  const output: string[] = [];

  const pushProse = (lines: string[]) => {
    for (const line of lines) {
      output.push(line ? `  ${line}` : "");
    }
  };

  for (let index = 0; index < blocks.length; index += 1) {
    const block = blocks[index];
    if (!block) continue;
    if (block.kind === "blank") {
      if (output.length > 0 && output[output.length - 1] !== "") output.push("");
      continue;
    }

    switch (block.kind) {
      case "hr":
        pushProse([`${grayDim}${"─".repeat(Math.min(proseLimit, 64))}${RESET}`]);
        break;
      case "heading": {
        if (output.length > 0 && output[output.length - 1] !== "") output.push("");
        const base: SpanStyle = {
          color: block.level <= 2 ? text : textSecondary,
          bold: true,
        };
        const spans = parseInlineSpans(block.text, base);
        pushProse(wrapSpans(spans, proseLimit));
        break;
      }
      case "code":
        output.push(...renderCodeBlock(block.lang, block.lines, limit));
        break;
      case "quote":
        pushProse(renderQuote(block.lines, proseLimit));
        break;
      case "list":
        pushProse(renderList(block.items, proseLimit));
        break;
      case "table":
        pushProse(renderTable(block.headers, block.aligns, block.rows, proseLimit));
        break;
      case "paragraph":
        for (const line of block.lines) {
          const spans = parseInlineSpans(line, { color: text });
          pushProse(wrapSpans(spans, proseLimit));
        }
        break;
    }
  }

  while (output.length > 0 && output[output.length - 1] === "") {
    output.pop();
  }
  return output.length > 0 ? output : [`  ${text} ${RESET}`];
}

function parseBlocks(source: string): Block[] {
  const lines = source.replace(/\r\n?/g, "\n").split("\n");
  const blocks: Block[] = [];
  let index = 0;

  while (index < lines.length) {
    const line = lines[index] ?? "";

    if (!line.trim()) {
      blocks.push({ kind: "blank" });
      index += 1;
      continue;
    }

    const fence = matchFence(line);
    if (fence) {
      const codeLines: string[] = [];
      index += 1;
      while (index < lines.length) {
        const candidate = lines[index] ?? "";
        if (isClosingFence(candidate, fence.marker, fence.length)) {
          index += 1;
          break;
        }
        codeLines.push(candidate);
        index += 1;
      }
      blocks.push({ kind: "code", lang: fence.lang, lines: codeLines });
      continue;
    }

    const heading = /^(#{1,6})\s+(.*)$/.exec(line.trimEnd());
    if (heading) {
      blocks.push({
        kind: "heading",
        level: heading[1].length,
        text: heading[2].replace(/\s+#+\s*$/, "").trim(),
      });
      index += 1;
      continue;
    }

    if (isHorizontalRule(line)) {
      blocks.push({ kind: "hr" });
      index += 1;
      continue;
    }

    if (index + 1 < lines.length && looksLikeTableRow(line)) {
      const aligns = parseTableSeparator(lines[index + 1] ?? "");
      if (aligns) {
        const headers = splitTableRow(line);
        const colCount = Math.max(headers.length, aligns.length);
        const rows: string[][] = [];
        index += 2;
        while (index < lines.length) {
          const rowLine = lines[index] ?? "";
          if (!rowLine.trim() || !looksLikeTableRow(rowLine)) break;
          rows.push(normalizeRow(splitTableRow(rowLine), colCount));
          index += 1;
        }
        blocks.push({
          kind: "table",
          headers: normalizeRow(headers, colCount),
          aligns: normalizeAligns(aligns, colCount),
          rows,
        });
        continue;
      }
    }

    if (/^\s*>\s?/.test(line)) {
      const quoteLines: string[] = [];
      while (index < lines.length) {
        const candidate = lines[index] ?? "";
        if (!/^\s*>\s?/.test(candidate)) break;
        quoteLines.push(candidate.replace(/^\s*>\s?/, ""));
        index += 1;
      }
      blocks.push({ kind: "quote", lines: quoteLines });
      continue;
    }

    if (parseListLine(line)) {
      const items: ListItem[] = [];
      while (index < lines.length) {
        const candidate = lines[index] ?? "";
        const item = parseListLine(candidate);
        if (!item) break;
        items.push(item);
        index += 1;
      }
      blocks.push({ kind: "list", items });
      continue;
    }

    const paragraphLines: string[] = [];
    while (index < lines.length) {
      const candidate = lines[index] ?? "";
      if (
        !candidate.trim() ||
        matchFence(candidate) ||
        /^(#{1,6})\s+/.test(candidate.trimEnd()) ||
        isHorizontalRule(candidate) ||
        /^\s*>\s?/.test(candidate) ||
        parseListLine(candidate) ||
        (index + 1 < lines.length &&
          looksLikeTableRow(candidate) &&
          parseTableSeparator(lines[index + 1] ?? "") !== null)
      ) {
        break;
      }
      paragraphLines.push(candidate);
      index += 1;
    }
    if (paragraphLines.length > 0) {
      blocks.push({ kind: "paragraph", lines: paragraphLines });
    }
  }

  return blocks;
}

function matchFence(line: string): { marker: string; length: number; lang: string } | null {
  const match = /^\s{0,3}(`{3,}|~{3,})(.*)$/.exec(line);
  if (!match) return null;
  const fence = match[1];
  const info = match[2].trim();
  if (fence.startsWith("`") && info.includes("`")) return null;
  return {
    marker: fence[0],
    length: fence.length,
    lang: info.split(/\s+/)[0] || "",
  };
}

function isClosingFence(line: string, marker: string, minLength: number): boolean {
  const trimmed = line.trim();
  if (trimmed.length < minLength) return false;
  for (const ch of trimmed) {
    if (ch !== marker) return false;
  }
  return true;
}

function isHorizontalRule(line: string): boolean {
  const stripped = line.replace(/\s+/g, "");
  return stripped.length >= 3 && (/^-+$/.test(stripped) || /^\*+$/.test(stripped) || /^_+$/.test(stripped));
}

function parseListLine(line: string): ListItem | null {
  const bullet = /^(\s*)([-*+])\s+(.*)$/.exec(line);
  if (bullet) {
    const rawIndent = bullet[1].replace(/\t/g, "  ").length;
    const body = bullet[3];
    const task = /^\[([ xX])\]\s+(.*)$/.exec(body);
    if (task) {
      return {
        indent: Math.floor(rawIndent / 2),
        marker: bullet[2],
        checked: task[1].toLowerCase() === "x",
        text: task[2],
      };
    }
    return {
      indent: Math.floor(rawIndent / 2),
      marker: bullet[2],
      text: body,
    };
  }

  const ordered = /^(\s*)(\d+[.)])\s+(.*)$/.exec(line);
  if (ordered) {
    const rawIndent = ordered[1].replace(/\t/g, "  ").length;
    return {
      indent: Math.floor(rawIndent / 2),
      marker: ordered[2],
      text: ordered[3],
    };
  }
  return null;
}

function looksLikeTableRow(line: string): boolean {
  const trimmed = line.trim();
  return trimmed.includes("|") && !trimmed.startsWith(">");
}

function splitTableRow(line: string): string[] {
  let trimmed = line.trim();
  if (trimmed.startsWith("|")) trimmed = trimmed.slice(1);
  if (trimmed.endsWith("|") && !trimmed.endsWith("\\|")) trimmed = trimmed.slice(0, -1);

  const cells: string[] = [];
  let current = "";
  for (let i = 0; i < trimmed.length; i += 1) {
    const ch = trimmed[i];
    if (ch === "\\" && trimmed[i + 1] === "|") {
      current += "|";
      i += 1;
      continue;
    }
    if (ch === "|") {
      cells.push(current.trim());
      current = "";
      continue;
    }
    current += ch;
  }
  cells.push(current.trim());
  return cells;
}

function parseTableSeparator(line: string): Align[] | null {
  if (!looksLikeTableRow(line)) return null;
  const cells = splitTableRow(line);
  if (cells.length === 0) return null;
  const aligns: Align[] = [];
  for (const cell of cells) {
    if (!/^:?-{1,}:?$/.test(cell)) return null;
    const left = cell.startsWith(":");
    const right = cell.endsWith(":");
    if (left && right) aligns.push("center");
    else if (right) aligns.push("right");
    else aligns.push("left");
  }
  return aligns;
}

function normalizeRow(row: string[], count: number): string[] {
  const padded = row.slice(0, count);
  while (padded.length < count) padded.push("");
  return padded;
}

function normalizeAligns(aligns: Align[], count: number): Align[] {
  const padded = aligns.slice(0, count);
  while (padded.length < count) padded.push("left");
  return padded;
}

function renderCodeBlock(lang: string, codeLines: string[], width: number): string[] {
  const result: string[] = [];
  const boxWidth = Math.max(16, width);
  const clippedLang = lang ? clipPlainText(lang, Math.max(4, boxWidth - 7)) : "";
  const label = clippedLang ? ` ${clippedLang} ` : "";
  const innerWidth = Math.max(4, boxWidth - 4);
  const body = codeLines.length > 0 ? codeLines : [""];
  const wrappedLines = body.flatMap((rawLine) =>
    wrapSpans([{ text: rawLine.replace(/\t/g, "  "), style: { color: textSecondary } }], innerWidth),
  );
  const headerRule = Math.max(0, boxWidth - 3 - displayWidth(label));

  result.push(
    clippedLang
      ? `${grayDim}╭─${codeText}${label}${grayDim}${"─".repeat(headerRule)}╮${RESET}`
      : `${grayDim}╭${"─".repeat(Math.max(0, boxWidth - 2))}╮${RESET}`,
  );
  for (const part of wrappedLines) {
    const gap = Math.max(0, innerWidth - displayWidth(part));
    result.push(`${grayDim}│ ${part}${" ".repeat(gap)}${grayDim} │${RESET}`);
  }
  result.push(`${grayDim}╰${"─".repeat(Math.max(0, boxWidth - 2))}╯${RESET}`);
  return result;
}

function clipPlainText(value: string, maxWidth: number): string {
  if (displayWidth(value) <= maxWidth) return value;
  let out = "";
  let used = 0;
  for (const ch of Array.from(value)) {
    const w = charWidth(ch);
    if (used + w > Math.max(0, maxWidth - 1)) break;
    out += ch;
    used += w;
  }
  return `${out}…`;
}

function renderQuote(quoteLines: string[], width: number): string[] {
  const result: string[] = [];
  const innerWidth = Math.max(6, width - 2);
  for (const rawLine of quoteLines) {
    if (!rawLine.trim()) {
      result.push(`${grayDim}│${RESET}`);
      continue;
    }
    const spans = parseInlineSpans(rawLine, { color: textSecondary });
    for (const wrapped of wrapSpans(spans, innerWidth)) {
      result.push(`${grayDim}│ ${wrapped}`);
    }
  }
  return result;
}

function renderList(items: ListItem[], width: number): string[] {
  const result: string[] = [];
  const bullets = ["•", "◦", "▪"];
  for (const item of items) {
    const indentPad = " ".repeat(Math.min(item.indent, 4) * 2);
    let prefixStyled: string;
    let prefixPlain: string;
    if (item.checked !== undefined) {
      prefixPlain = item.checked ? "☑ " : "☐ ";
      prefixStyled = item.checked ? `${diffGreen}☑ ${RESET}` : `${muted}☐ ${RESET}`;
    } else if (/^\d+[.)]$/.test(item.marker)) {
      prefixPlain = `${item.marker} `;
      prefixStyled = `${muted}${item.marker} ${RESET}`;
    } else {
      const glyph = bullets[Math.min(item.indent, bullets.length - 1)] ?? "•";
      prefixPlain = `${glyph} `;
      prefixStyled = `${muted}${glyph} ${RESET}`;
    }

    const bodyIndentWidth = displayWidth(indentPad) + displayWidth(prefixPlain);
    const bodyWidth = Math.max(8, width - bodyIndentWidth);
    const wrapped = wrapSpans(parseInlineSpans(item.text, { color: text }), bodyWidth);
    const continuationPad = " ".repeat(bodyIndentWidth);
    wrapped.forEach((line, lineIndex) => {
      if (lineIndex === 0) result.push(`${indentPad}${prefixStyled}${line}`);
      else result.push(`${continuationPad}${line}`);
    });
  }
  return result;
}

function renderTable(
  headers: string[],
  aligns: Align[],
  rows: string[][],
  width: number,
): string[] {
  const colCount = headers.length;
  if (colCount === 0) return [];
  if (width < colCount * 5 + 1) {
    return [
      ...renderRowFallback(headers, width),
      ...rows.flatMap((row) => renderRowFallback(row, width)),
    ];
  }

  const headerSpans = headers.map((cell) => parseInlineSpans(cell, { color: text, bold: true }));
  const bodySpans = rows.map((row) => row.map((cell) => parseInlineSpans(cell, { color: text })));

  const naturalWidths = Array.from({ length: colCount }, (_, col) => {
    let maxW = Math.max(3, spansWidth(headerSpans[col] ?? []));
    for (const row of bodySpans) {
      maxW = Math.max(maxW, spansWidth(row[col] ?? []));
    }
    return maxW;
  });

  const maxContentBudget = Math.max(colCount * 4, width - (colCount * 3 + 1));
  const colWidths = distributeColumnWidths(naturalWidths, maxContentBudget);

  const lines: string[] = [];
  lines.push(tableBorder("┌", "┬", "┐", colWidths));
  lines.push(...renderTableRow(headerSpans, colWidths, aligns));
  lines.push(tableBorder("├", "┼", "┤", colWidths));
  for (const row of bodySpans) {
    lines.push(...renderTableRow(row, colWidths, aligns));
  }
  lines.push(tableBorder("└", "┴", "┘", colWidths));
  return lines;
}

function renderRowFallback(cells: string[], width: number): string[] {
  return wrapSpans(parseInlineSpans(cells.join(" | "), { color: text }), width);
}

function distributeColumnWidths(natural: number[], budget: number): number[] {
  const widths = [...natural];
  let total = widths.reduce((sum, w) => sum + w, 0);
  while (total > budget) {
    let widest = -1;
    let widestVal = 4;
    for (let i = 0; i < widths.length; i += 1) {
      if ((widths[i] ?? 0) > widestVal) {
        widestVal = widths[i] ?? 0;
        widest = i;
      }
    }
    if (widest === -1) break;
    widths[widest] -= 1;
    total -= 1;
  }
  return widths;
}

function tableBorder(left: string, mid: string, right: string, widths: number[]): string {
  const segments = widths.map((w) => "─".repeat(w + 2));
  return `${grayDim}${left}${segments.join(mid)}${right}${RESET}`;
}

function renderTableRow(cells: StyledSpan[][], widths: number[], aligns: Align[]): string[] {
  const wrappedCells = cells.map((cell, col) => wrapSpans(cell, widths[col] ?? 4));
  const height = Math.max(1, ...wrappedCells.map((lines) => lines.length));
  const out: string[] = [];

  for (let subRow = 0; subRow < height; subRow += 1) {
    const renderedCols = wrappedCells.map((lines, col) => {
      const colWidth = widths[col] ?? 4;
      const cellLine = lines[subRow] ?? "";
      return padAligned(cellLine, colWidth, aligns[col] ?? "left");
    });
    out.push(`${grayDim}│ ${renderedCols.join(`${grayDim} │ `)}${grayDim} │${RESET}`);
  }
  return out;
}

function padAligned(styled: string, width: number, align: Align): string {
  const gap = Math.max(0, width - displayWidth(styled));
  if (gap === 0) return styled;
  if (align === "right") return `${" ".repeat(gap)}${styled}`;
  if (align === "center") {
    const left = Math.floor(gap / 2);
    const right = gap - left;
    return `${" ".repeat(left)}${styled}${" ".repeat(right)}`;
  }
  return `${styled}${" ".repeat(gap)}`;
}

function parseInlineSpans(input: string, base: SpanStyle): StyledSpan[] {
  const spans: StyledSpan[] = [];
  let plain = "";
  let i = 0;

  const flushPlain = () => {
    if (plain) {
      spans.push({ text: plain, style: base });
      plain = "";
    }
  };

  while (i < input.length) {
    const ch = input[i];

    if (ch === "\\" && i + 1 < input.length && /[\\`*_{}[\]()#+\-.!|]/.test(input[i + 1])) {
      plain += input[i + 1];
      i += 2;
      continue;
    }

    if (ch === "`") {
      let tickCount = 1;
      while (input[i + tickCount] === "`") tickCount += 1;
      const delimiter = "`".repeat(tickCount);
      const close = input.indexOf(delimiter, i + tickCount);
      if (close !== -1) {
        flushPlain();
        const code = input.slice(i + tickCount, close);
        spans.push({
          text: code,
          style: { ...base, color: codeText },
        });
        i = close + tickCount;
        continue;
      }
    }

    if (ch === "[") {
      const link = /^\[([^\]]+)\]\(([^)\s]+)\)/.exec(input.slice(i));
      if (link) {
        flushPlain();
        const label = link[1];
        const url = link[2];
        spans.push(...parseInlineSpans(label, { ...base, underline: true }));
        if (label !== url) {
          spans.push({ text: ` (${url})`, style: { ...base, color: muted } });
        }
        i += link[0].length;
        continue;
      }
    }

    if (input.startsWith("***", i) || input.startsWith("___", i)) {
      const delim = input.slice(i, i + 3);
      const close = findClosingDelimiter(input, i + 3, delim);
      if (close !== -1) {
        flushPlain();
        spans.push(
          ...parseInlineSpans(input.slice(i + 3, close), {
            ...base,
            bold: true,
            italic: true,
          }),
        );
        i = close + 3;
        continue;
      }
    }

    if (input.startsWith("**", i) || input.startsWith("__", i)) {
      const delim = input.slice(i, i + 2);
      const close = findClosingDelimiter(input, i + 2, delim);
      if (close !== -1) {
        flushPlain();
        spans.push(
          ...parseInlineSpans(input.slice(i + 2, close), {
            ...base,
            bold: true,
          }),
        );
        i = close + 2;
        continue;
      }
    }

    if (input.startsWith("~~", i)) {
      const close = findClosingDelimiter(input, i + 2, "~~");
      if (close !== -1) {
        flushPlain();
        spans.push(
          ...parseInlineSpans(input.slice(i + 2, close), {
            ...base,
            color: muted,
            strike: true,
          }),
        );
        i = close + 2;
        continue;
      }
    }

    if (ch === "*" || (ch === "_" && isItalicBoundary(input, i, true))) {
      const close = findSingleItalicClose(input, i + 1, ch);
      if (close !== -1) {
        flushPlain();
        spans.push(
          ...parseInlineSpans(input.slice(i + 1, close), {
            ...base,
            italic: true,
          }),
        );
        i = close + 1;
        continue;
      }
    }

    plain += ch;
    i += 1;
  }

  flushPlain();
  return spans;
}

function findClosingDelimiter(input: string, start: number, delim: string): number {
  let i = start;
  while (i < input.length) {
    if (input[i] === "\\") {
      i += 2;
      continue;
    }
    if (input[i] === "`") {
      const nextTick = input.indexOf("`", i + 1);
      if (nextTick !== -1) {
        i = nextTick + 1;
        continue;
      }
    }
    if (input.startsWith(delim, i) && i > start && !/\s/.test(input[i - 1])) {
      return i;
    }
    i += 1;
  }
  return -1;
}

function isItalicBoundary(input: string, index: number, opening: boolean): boolean {
  const neighbor = opening ? input[index - 1] : input[index + 1];
  return !neighbor || !/[A-Za-z0-9]/.test(neighbor);
}

function findSingleItalicClose(input: string, start: number, marker: string): number {
  if (start >= input.length || /\s/.test(input[start])) return -1;
  let i = start;
  while (i < input.length) {
    if (input[i] === "\\") {
      i += 2;
      continue;
    }
    if (input[i] === "`") {
      const nextTick = input.indexOf("`", i + 1);
      if (nextTick !== -1) {
        i = nextTick + 1;
        continue;
      }
    }
    if (
      input[i] === marker &&
      input[i + 1] !== marker &&
      i > start &&
      !/\s/.test(input[i - 1]) &&
      (marker === "*" || isItalicBoundary(input, i, false))
    ) {
      return i;
    }
    i += 1;
  }
  return -1;
}

function spansWidth(spans: StyledSpan[]): number {
  let total = 0;
  for (const span of spans) {
    for (const ch of Array.from(span.text)) total += charWidth(ch);
  }
  return total;
}

type StyledChar = {
  ch: string;
  w: number;
  style: SpanStyle;
};

function wrapSpans(spans: StyledSpan[], widthLimit: number): string[] {
  const limit = Math.max(1, widthLimit);
  const chars: StyledChar[] = [];
  for (const span of spans) {
    for (const ch of Array.from(span.text)) {
      chars.push({ ch, w: charWidth(ch), style: span.style });
    }
  }
  if (chars.length === 0) return [""];

  const lines: string[] = [];
  let cursor = 0;
  while (cursor < chars.length) {
    let rowWidth = 0;
    let end = cursor;
    let lastSpace = -1;
    while (end < chars.length) {
      const item = chars[end];
      if (!item) break;
      if (rowWidth > 0 && rowWidth + item.w > limit) break;
      if (item.ch === " ") lastSpace = end;
      rowWidth += item.w;
      end += 1;
    }

    if (end < chars.length && lastSpace > cursor) {
      lines.push(renderStyledChars(chars.slice(cursor, lastSpace)));
      cursor = lastSpace + 1;
      while (cursor < chars.length && chars[cursor]?.ch === " ") cursor += 1;
    } else {
      lines.push(renderStyledChars(chars.slice(cursor, end)));
      cursor = end;
    }
  }

  return lines.length > 0 ? lines : [""];
}

function renderStyledChars(chars: StyledChar[]): string {
  if (chars.length === 0) return "";
  let out = "";
  let prevKey = "";
  for (const item of chars) {
    const key = styleKey(item.style);
    if (key !== prevKey) {
      if (prevKey) out += RESET;
      out += styleAnsi(item.style);
      prevKey = key;
    }
    out += item.ch;
  }
  if (prevKey) out += RESET;
  return out;
}

function styleKey(style: SpanStyle): string {
  return `${style.color ?? ""}|${style.bold ? 1 : 0}${style.italic ? 1 : 0}${style.strike ? 1 : 0}${style.underline ? 1 : 0}`;
}

function styleAnsi(style: SpanStyle): string {
  return (
    (style.color ?? "") +
    (style.bold ? BOLD : "") +
    (style.italic ? ITALIC : "") +
    (style.strike ? STRIKE : "") +
    (style.underline ? UNDERLINE : "")
  );
}
