// Folio's rules that the desktop interface must apply synchronously, as you
// type -- ported line for line from folio_core so the editor need not wait
// on the service for them. test_folio.py runs these against the Python
// originals; change one, change both.

/** folio_core._list_continuation: what Enter does on a list line.
 *  null: not a list item. {exit: true, indent}: an empty item -- remove
 *  the marker and leave the list. {exit: false, prefix}: start the next
 *  item with prefix (number bumped, task boxes unticked). */
export type Continuation = { exit: true; indent: string } | { exit: false; prefix: string };

export function listContinuation(line: string): Continuation | null {
  let m = /^(\s*)([-*+])\s+\[[ xX]\]\s*(.*)$/.exec(line);
  if (m) {
    const [, indent, bullet, content] = m;
    return content.trim() === "" ? { exit: true, indent } : { exit: false, prefix: `${indent}${bullet} [ ] ` };
  }
  m = /^(\s*)([-*+])\s+(.*)$/.exec(line);
  if (m) {
    const [, indent, bullet, content] = m;
    return content.trim() === "" ? { exit: true, indent } : { exit: false, prefix: `${indent}${bullet} ` };
  }
  m = /^(\s*)(\d+)([.)])\s+(.*)$/.exec(line);
  if (m) {
    const [, indent, num, sep, content] = m;
    return content.trim() === "" ? { exit: true, indent } : { exit: false, prefix: `${indent}${Number(num) + 1}${sep} ` };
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
