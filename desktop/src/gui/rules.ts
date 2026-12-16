// Folio's rules that the desktop interface must apply synchronously, as you
// type -- ported line for line from folio_core so the editor need not wait
// on the service for them. test_folio.py runs these against the Python
// originals; change one, change both.

/** folio_core._list_continuation: what Enter does on a list line.
 *  null: not a list item. {exit: true, keep}: an empty item or quote line --
 *  replace the line with keep ("" leaves a list, "\n" a quote; "> " leaves a
 *  list inside a quote but stays in the quote). {exit: false, prefix}:
 *  start the next line with prefix (number bumped, task boxes unticked). */
export type Continuation = { exit: true; keep: string } | { exit: false; prefix: string };

export function listContinuation(line: string): Continuation | null {
  const q = /^(\s*(?:>[ \t]?)+)(.*)$/.exec(line);
  if (q) {
    let [, quote, rest] = q;
    if (!/[ \t]$/.test(quote)) quote += " ";
    const inner = listContinuation(rest);
    // Leaving a quote leaves a blank line too: Markdown runs a line written
    // straight under a quote into it.
    if (inner === null) return rest.trim() === "" ? { exit: true, keep: "\n" } : { exit: false, prefix: quote };
    return inner.exit ? { exit: true, keep: quote } : { exit: false, prefix: quote + inner.prefix };
  }
  let m = /^(\s*)([-*+])\s+\[[ xX]\]\s*(.*)$/.exec(line);
  if (m) {
    const [, indent, bullet, content] = m;
    return content.trim() === "" ? { exit: true, keep: "" } : { exit: false, prefix: `${indent}${bullet} [ ] ` };
  }
  m = /^(\s*)([-*+])\s+(.*)$/.exec(line);
  if (m) {
    const [, indent, bullet, content] = m;
    return content.trim() === "" ? { exit: true, keep: "" } : { exit: false, prefix: `${indent}${bullet} ` };
  }
  m = /^(\s*)(\d+)([.)])\s+(.*)$/.exec(line);
  if (m) {
    const [, indent, num, sep, content] = m;
    return content.trim() === "" ? { exit: true, keep: "" } : { exit: false, prefix: `${indent}${Number(num) + 1}${sep} ` };
  }
  return null;
}

/** folio_core._match_rank: how well a query matches a name; lower is
 *  better, null is no match. */
export function rank(query: string, name: string): number | null {
  const q = query.trim().toLowerCase();
  const n = name.toLowerCase();
  if (!q || n.startsWith(q)) return 0;
  const parts = q.split(/\s+/);
  if (parts.length > 1) {
    const rs = parts.map((p) => rank(p, name));
    return rs.every((r) => r !== null && r <= 2) ? Math.max(1, ...(rs as number[])) : null;
  }
  if (n.includes(q)) {
    for (const m of n.matchAll(/[a-z]+|[0-9]+/g)) if (n.startsWith(q, m.index!)) return 1;
    return 2;
  }
  const initials = (n.match(/[a-z]+|[0-9]+/g) || []).map((w) => w[0]).join("");
  return q.length > 1 && initials.startsWith(q) ? 3 : null;
}

const ORDERED = /^(\s*)(\d{1,9})([.)])(?=\s|$)/;
const indentOf = (s: string) => /^\s*/.exec(s)![0].replace(/\t/g, "    ").length;

/** Renumber the numbered lists that the given lines (0-based) are in, so
 *  each item is one more than the one before it, counting on from the
 *  list's first number -- as Obsidian does when an item is added, removed
 *  or moved. Returns the edits: which line, and the number's span in it.
 *  Only the list at each touched item's own depth is renumbered; a list
 *  ends at a line that is less indented than its items and is not one of
 *  them. */
export function renumberEdits(lines: string[], touched: number[]):
    { line: number; from: number; to: number; text: string }[] {
  const edits = new Map<number, { line: number; from: number; to: number; text: string }>();
  const done = new Set<string>();
  for (const at of touched) {
    const m = ORDERED.exec(lines[at] ?? "");
    if (!m) continue;
    const ind = indentOf(m[1]), sep = m[3];
    const isItem = (s: string) => {
      const x = ORDERED.exec(s);
      return x !== null && indentOf(x[1]) === ind && x[3] === sep;
    };
    const inside = (s: string) => !s.trim() || indentOf(s) > ind;
    let first = at;
    for (let j = at - 1; j >= 0; j--) {
      if (isItem(lines[j])) first = j;
      else if (!inside(lines[j])) break;
    }
    const key = `${first}:${ind}`;
    if (done.has(key)) continue;
    done.add(key);
    let n = Number(ORDERED.exec(lines[first])![2]);
    for (let j = first; j < lines.length; j++) {
      const s = lines[j];
      if (isItem(s)) {
        const x = ORDERED.exec(s)!;
        if (Number(x[2]) !== n || x[2] !== String(n))
          edits.set(j, { line: j, from: x[1].length, to: x[1].length + x[2].length, text: String(n) });
        n++;
      } else if (!inside(s)) break;
    }
  }
  return [...edits.values()];
}
