// The writing font: De Gruyter Serif unless Settings picks another.
//
// De Gruyter Serif ships with Folio (fonts/, under the SIL OFL) and is what
// exports are set in, so it is the default and is always there. JetBrains
// Mono ships with the desktop app too. Every other choice is a font the
// computer already has; the list offers only those it finds installed.

import "@fontsource/jetbrains-mono/400.css";
import "@fontsource/jetbrains-mono/400-italic.css";
import "@fontsource/jetbrains-mono/700.css";

export type FontChoice = { name: string; stack: string; group: "Serif" | "Sans serif" | "Monospace"; bundled?: boolean };

export const DEFAULT_FONT = "De Gruyter Serif";

const SERIF = "Georgia, serif", SANS = "system-ui, sans-serif", MONO = "ui-monospace, Menlo, Consolas, monospace";

export const FONTS: FontChoice[] = [
  { name: "De Gruyter Serif", stack: `"De Gruyter Serif", ${SERIF}`, group: "Serif", bundled: true },
  { name: "New York", stack: `ui-serif, ${SERIF}`, group: "Serif" },
  { name: "Iowan Old Style", stack: `"Iowan Old Style", ${SERIF}`, group: "Serif" },
  { name: "Charter", stack: `Charter, "Bitstream Charter", ${SERIF}`, group: "Serif" },
  { name: "Palatino", stack: `Palatino, "Palatino Linotype", "Book Antiqua", ${SERIF}`, group: "Serif" },
  { name: "Baskerville", stack: `Baskerville, "Baskerville Old Face", ${SERIF}`, group: "Serif" },
  { name: "Hoefler Text", stack: `"Hoefler Text", ${SERIF}`, group: "Serif" },
  { name: "Georgia", stack: SERIF, group: "Serif" },
  { name: "Cambria", stack: `Cambria, ${SERIF}`, group: "Serif" },
  { name: "Constantia", stack: `Constantia, ${SERIF}`, group: "Serif" },
  { name: "Times New Roman", stack: `"Times New Roman", Times, ${SERIF}`, group: "Serif" },
  { name: "System font", stack: `-apple-system, BlinkMacSystemFont, "Segoe UI", ${SANS}`, group: "Sans serif" },
  { name: "Helvetica Neue", stack: `"Helvetica Neue", Helvetica, ${SANS}`, group: "Sans serif" },
  { name: "Avenir Next", stack: `"Avenir Next", Avenir, ${SANS}`, group: "Sans serif" },
  { name: "Optima", stack: `Optima, ${SANS}`, group: "Sans serif" },
  { name: "Calibri", stack: `Calibri, ${SANS}`, group: "Sans serif" },
  { name: "Arial", stack: `Arial, ${SANS}`, group: "Sans serif" },
  { name: "Verdana", stack: `Verdana, ${SANS}`, group: "Sans serif" },
  { name: "JetBrains Mono", stack: `"JetBrains Mono", ${MONO}`, group: "Monospace", bundled: true },
  { name: "SF Mono", stack: `"SF Mono", ${MONO}`, group: "Monospace" },
  { name: "Menlo", stack: `Menlo, ${MONO}`, group: "Monospace" },
  { name: "Consolas", stack: `Consolas, ${MONO}`, group: "Monospace" },
  { name: "Courier New", stack: `"Courier New", ${MONO}`, group: "Monospace" },
];

// Fonts reached through a keyword rather than a name, which the width
// test below can't see: present wherever the keyword is understood.
const KEYWORD_FONTS: Record<string, () => boolean> = {
  "New York": () => CSS.supports("font-family", "ui-serif") && /Mac/.test(navigator.platform),
  "System font": () => true,
};

let ctx: CanvasRenderingContext2D | null = null;

/** Whether a font family is installed: text set in it, falling back to a
 *  generic family, is a different width from text in that generic alone. */
export function installed(family: string): boolean {
  ctx ??= document.createElement("canvas").getContext("2d");
  if (!ctx) return true;
  const sample = "mmmmmmmmmmlli WQ@#&1 rhythm";
  return ["monospace", "serif", "sans-serif"].some((generic) => {
    ctx!.font = `72px ${generic}`;
    const base = ctx!.measureText(sample).width;
    ctx!.font = `72px "${family.replace(/"/g, "")}", ${generic}`;
    return ctx!.measureText(sample).width !== base;
  });
}

/** The choices this computer can show. */
export function availableFonts(): FontChoice[] {
  return FONTS.filter((f) => f.bundled || (KEYWORD_FONTS[f.name]?.() ?? installed(f.name)));
}

/** A setting's CSS font stack: a listed font, or any family typed in. */
export function stackFor(name: string): string {
  const known = FONTS.find((f) => f.name === name);
  if (known) return known.stack;
  if (name.trim()) return `"${name.replace(/["\\]/g, "")}", ${SERIF}`;
  return FONTS[0].stack;
}

export function applyFont(name: string) {
  document.documentElement.style.setProperty("--writing-font", stackFor(name || DEFAULT_FONT));
}
