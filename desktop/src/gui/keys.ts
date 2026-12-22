// Hotkeys: a key press as a combination string, and back to something a
// person reads.
//
// A combination is stored as e.g. "Mod+Shift+E": Mod is ⌘ on a Mac and
// Ctrl elsewhere, so a binding made on one carries to the other. Ctrl on
// a Mac is "Ctrl"; Alt is ⌥. Letters and digits come from the physical
// key (event.code), so ⌥ on a Mac -- which changes the character typed --
// still names the key.

export const isMac = navigator.platform.toUpperCase().includes("MAC");

const CODE_KEYS: Record<string, string> = {
  Comma: ",", Period: ".", Slash: "/", Backslash: "\\", Semicolon: ";", Quote: "'",
  BracketLeft: "[", BracketRight: "]", Minus: "-", Equal: "=", Backquote: "`",
  Space: "Space", Enter: "Enter", Tab: "Tab", Backspace: "Backspace", Delete: "Delete",
  ArrowUp: "Up", ArrowDown: "Down", ArrowLeft: "Left", ArrowRight: "Right",
  Home: "Home", End: "End", PageUp: "PageUp", PageDown: "PageDown",
};

function keyName(e: KeyboardEvent): string | null {
  const c = e.code;
  if (/^Key[A-Z]$/.test(c)) return c.slice(3);
  if (/^Digit[0-9]$/.test(c)) return c.slice(5);
  if (/^F([1-9]|1[0-9])$/.test(c)) return c;
  return CODE_KEYS[c] ?? null;
}

/** The combination a key press makes, or null for a lone modifier or a
 *  key Folio doesn't bind. */
export function comboFromEvent(e: KeyboardEvent): string | null {
  const key = keyName(e);
  if (!key) return null;
  const parts: string[] = [];
  if (isMac ? e.metaKey : e.ctrlKey) parts.push("Mod");
  if (isMac && e.ctrlKey) parts.push("Ctrl");
  if (e.altKey) parts.push("Alt");
  if (e.shiftKey) parts.push("Shift");
  parts.push(key);
  return parts.join("+");
}

/** Whether a combination can be a hotkey: it needs ⌘/Ctrl, ⌃ or ⌥ --
 *  else it would steal a key from typing -- unless it is a function key. */
export function bindable(combo: string): boolean {
  const parts = combo.split("+");
  const key = parts[parts.length - 1];
  return /^F\d+$/.test(key) || parts.some((p) => p === "Mod" || p === "Ctrl" || p === "Alt");
}

const MAC_SYMBOLS: Record<string, string> = { Ctrl: "⌃", Alt: "⌥", Shift: "⇧", Mod: "⌘" };
const MAC_KEYS: Record<string, string> = {
  Up: "↑", Down: "↓", Left: "←", Right: "→", Enter: "↩", Backspace: "⌫", Delete: "⌦", Tab: "⇥",
};

/** "Mod+Shift+E" as ⇧⌘E on a Mac, Ctrl+Shift+E elsewhere. */
export function formatCombo(combo: string): string {
  const parts = combo.split("+");
  const key = parts.pop()!;
  if (isMac) {
    const order = ["Ctrl", "Alt", "Shift", "Mod"];
    return order.filter((m) => parts.includes(m)).map((m) => MAC_SYMBOLS[m]).join("") + (MAC_KEYS[key] ?? key);
  }
  const names: Record<string, string> = { Mod: "Ctrl", Alt: "Alt", Shift: "Shift" };
  return [...parts.map((p) => names[p] ?? p), key].join("+");
}

/** Combinations Folio, the editor or the system already use; a hotkey
 *  can't take them. */
export const RESERVED = new Set([
  "Mod+P", "Mod+S", "Mod+N", "Mod+,", "Mod+B", "Mod+I", "Mod+Z", "Mod+Shift+Z", "Mod+Y",
  "Mod+C", "Mod+V", "Mod+Shift+V", "Mod+X", "Mod+A", "Mod+Q", "Mod+W", "Mod+H", "Mod+M",
  "Mod+Alt+H",
  // Tabs and windows.
  "Mod+T", "Mod+O", "Mod+Shift+N", "Mod+Shift+W", "Mod+Shift+[", "Mod+Shift+]",
  "Mod+1", "Mod+2", "Mod+3", "Mod+4", "Mod+5", "Mod+6", "Mod+7", "Mod+8", "Mod+9",
  isMac ? "Ctrl+Tab" : "Mod+Tab", isMac ? "Ctrl+Shift+Tab" : "Mod+Shift+Tab",
  isMac ? "Ctrl+PageUp" : "Mod+PageUp", isMac ? "Ctrl+PageDown" : "Mod+PageDown",
]);
