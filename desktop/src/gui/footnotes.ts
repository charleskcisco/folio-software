// Finding footnotes in a note's text, for the editor's colors and for
// copying them out.

/** The parts of each footnote in text: ^[ and ] (delim) with the note
 *  between them, and [^label] or a definition's [^label]: whole. */
export function footnoteRanges(text: string, offset: number, out: { from: number; to: number; delim: boolean }[]) {
  const add = (a: number, b: number, delim: boolean) => out.push({ from: offset + a, to: offset + b, delim });
  for (let i = 0; i < text.length - 1; i++) {
    if (text[i] === "\\") { i++; continue; }
    if (text[i] === "^" && text[i + 1] === "[") {
      // An inline note: to its matching bracket, nested brackets and all.
      let depth = 0, j = i + 1;
      for (; j < text.length; j++) {
        if (text[j] === "\\") { j++; continue; }
        if (text[j] === "[") depth++;
        else if (text[j] === "]" && --depth === 0) break;
      }
      if (j >= text.length) continue;
      add(i, i + 2, true);
      if (j > i + 2) add(i + 2, j, false);
      add(j, j + 1, true);
      i = j;
    } else if (text[i] === "[" && text[i + 1] === "^") {
      const m = /^\[\^[^\]\s]+\]:?/.exec(text.slice(i));
      if (m) { add(i, i + m[0].length, false); i += m[0].length - 1; }
    }
  }
}
