/** GrokNight, from grok-build `theme/groknight.rs`. Truecolor, so Kitty's palette is not used. */

export const RESET = "\x1b[0m";
export const BOLD = "\x1b[1m";
export const ITALIC = "\x1b[3m";
export const UNDERLINE = "\x1b[4m";
export const STRIKE = "\x1b[9m";

function fg(r: number, g: number, b: number): string {
  return `\x1b[38;2;${r};${g};${b}m`;
}

function bg(r: number, g: number, b: number): string {
  return `\x1b[48;2;${r};${g};${b}m`;
}

/** Main surface #141414. */
export const screenBg = bg(20, 20, 20);
/** User prompt band #242424. */
export const bandBg = bg(36, 36, 36);
/** Drag selection #3a3e4a. */
export const selectionBg = bg(58, 62, 74);
/** Primary text #e1e1e1. */
export const text = fg(225, 225, 225);
/** Secondary text #c8c8c8. User prompt marker uses this. */
export const textSecondary = fg(200, 200, 200);
/** Muted #6c6c6c. Bullets, paths-in-header chrome, hints. */
export const muted = fg(108, 108, 108);
/** Dimmer gray #585858. */
export const grayDim = fg(88, 88, 88);
export const warning = fg(224, 175, 104);
export const codeText = fg(169, 200, 232);
export const diffGreen = fg(158, 206, 106);
export const diffRed = fg(247, 118, 142);
/** Composer frame #323237. */
export const border = fg(50, 50, 55);
export const scrollTrack = `${bg(17, 17, 17)} ${RESET}`;
export const scrollThumb = `${bg(36, 36, 36)} ${RESET}`;

export const clearScreen = `${screenBg}\x1b[2J\x1b[H`;

/** Pad a rendered row out to `columns` and keep the GrokNight background on the gaps. */
export function paintScreenLine(line: string, columns: number): string {
  const grounded = line.replaceAll(RESET, `${RESET}${screenBg}`);
  const gap = columns - columnWidth(stripCsi(grounded));
  const pad = gap > 0 ? " ".repeat(gap) : "";
  return `${screenBg}${grounded}${screenBg}${pad}${RESET}`;
}

export function stripCsi(text: string): string {
  return text.replace(/\x1b\[[0-9;?]*[ -/]*[@-~]/g, "");
}

export function displayWidth(value: string): number {
  let total = 0;
  for (const character of Array.from(stripCsi(value))) {
    total += charWidth(character);
  }
  return total;
}

export function charWidth(character: string): number {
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

function columnWidth(text: string): number {
  let total = 0;
  for (const character of text) {
    total += charWidth(character);
  }
  return total;
}
