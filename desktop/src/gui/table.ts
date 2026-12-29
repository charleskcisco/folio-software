// Tables, as Obsidian draws them in Live Preview: a GFM table shows as a
// grid whose cells are edited in place, with + buttons to add a row or a
// column and a right-click menu for the rest. The note keeps the plain
// Markdown table -- every edit here is an ordinary change to the text, so
// it saves, undoes and syncs like any other.

import { EditorState, StateEffect, StateField, Text, type Extension } from "@codemirror/state";
import { Decoration, type DecorationSet, EditorView, WidgetType, keymap } from "@codemirror/view";
import { undo, redo } from "@codemirror/commands";
import { openLink, opensLinks } from "./links";
import { copiedMarkdown } from "./copy";

export type Align = "left" | "center" | "right" | null;
/** A cell: its trimmed text's place, and the whole span between its pipes. */
type Cell = { from: number; to: number; text: string; spanFrom: number; spanTo: number };
type Row = { from: number; to: number; cells: Cell[] };
export type Table = { from: number; to: number; rows: Row[]; aligns: Align[]; cols: number };

/** One menu entry, or "-" for a separator. */
export type TableMenuItem = { label: string; run: () => void } | "-";

// ── Reading tables out of the text ───────────────────────────────────────

const DELIM_CELL = /^\s*:?-+:?\s*$/;

/** A line's cells: the text between unescaped pipes, outside code spans,
 *  with each cell's trimmed position in the document. */
function splitRow(line: string, from: number): Cell[] {
  const bounds: number[] = [];       // positions of separating pipes
  let inCode = 0;
  for (let i = 0; i < line.length; i++) {
    const ch = line[i];
    if (ch === "\\") { i++; continue; }
    if (ch === "`") {
      let n = 1;
      while (line[i + n] === "`") n++;
      if (!inCode) inCode = n; else if (n === inCode) inCode = 0;
      i += n - 1;
      continue;
    }
    if (ch === "|" && !inCode) bounds.push(i);
  }
  const lead = line.search(/\S/);
  const trail = line.trimEnd().length - 1;
  const edges = [...bounds];
  if (edges[0] !== lead) edges.unshift(lead - 1);         // no leading pipe
  if (edges[edges.length - 1] !== trail) edges.push(trail + 1);   // no trailing pipe
  const cells: Cell[] = [];
  for (let k = 0; k + 1 < edges.length; k++) {
    const spanFrom = from + edges[k] + 1, spanTo = from + edges[k + 1];
    let a = edges[k] + 1, b = edges[k + 1];
    const raw = line.slice(a, b);
    const left = raw.length - raw.trimStart().length;
    const text = raw.trim();
    if (text) { a += left; b = a + text.length; }
    else { a = Math.min(a + 1, b); b = a; }               // inside the padding
    cells.push({ from: from + a, to: from + b, text, spanFrom, spanTo });
  }
  return cells;
}

function isRow(text: string): boolean {
  return text.includes("|") && text.trim().length > 0;
}

function delimAligns(cells: Cell[]): Align[] | null {
  if (!cells.length || !cells.every((c) => DELIM_CELL.test(c.text))) return null;
  return cells.map((c) => {
    const l = c.text.startsWith(":"), r = c.text.endsWith(":");
    return l && r ? "center" : r ? "right" : l ? "left" : null;
  });
}

/** Every GFM table in the text, outside fenced code. */
export function findTables(doc: Text): Table[] {
  const tables: Table[] = [];
  let fence: string | null = null;
  for (let n = 1; n < doc.lines; n++) {
    const line = doc.line(n);
    const f = line.text.match(/^\s{0,3}(`{3,}|~{3,})/);
    if (f) {
      if (!fence) fence = f[1][0];
      else if (f[1][0] === fence) fence = null;
      continue;
    }
    if (fence || !isRow(line.text)) continue;
    const next = doc.line(n + 1);
    const aligns = delimAligns(splitRow(next.text, next.from));
    const header = splitRow(line.text, line.from);
    if (!aligns || aligns.length !== header.length) continue;
    const rows: Row[] = [{ from: line.from, to: line.to, cells: header }];
    let end = next.to;
    let m = n + 2;
    for (; m <= doc.lines; m++) {
      const l = doc.line(m);
      if (!isRow(l.text)) break;
      rows.push({ from: l.from, to: l.to, cells: splitRow(l.text, l.from) });
      end = l.to;
    }
    tables.push({ from: line.from, to: end, rows, aligns, cols: header.length });
    n = m - 1;
  }
  return tables;
}

// ── Writing tables ───────────────────────────────────────────────────────

/** The grid of cell texts (header first), padded to the header's width. */
function grid(t: Table): string[][] {
  return t.rows.map((r) => Array.from({ length: t.cols }, (_, c) => r.cells[c]?.text ?? ""));
}

/** A table's Markdown, as Obsidian writes it: | cell | with --- rules. */
export function formatTable(cells: string[][], aligns: Align[]): string {
  const row = (r: string[]) => "| " + r.map((c) => c.padEnd(3)).join(" | ") + " |";
  const rule = aligns.map((a) => a === "center" ? ":-:" : a === "right" ? "--:" : a === "left" ? ":--" : "---");
  return [row(cells[0]), "| " + rule.join(" | ") + " |", ...cells.slice(1).map(row)].join("\n");
}

/** What Insert table puts in: two columns, a header and one row. */
export const NEW_TABLE = formatTable([["", ""], ["", ""]], [null, null]);

// ── Showing cells ────────────────────────────────────────────────────────

const esc = (s: string) => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");

const CELL_LINK = /\[([^\]]+)\]\(([^)]+)\)/g;

/** A cell's Markdown as it reads, for a cell not being edited. */
function renderInline(md: string): string {
  return esc(md)
    .replace(/&lt;br\s*\/?&gt;/gi, "<br>")
    .replace(/\\\|/g, "|")
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*|__([^_]+)__/g, (_m, a, b) => `<strong>${a ?? b}</strong>`)
    .replace(/(^|[^*\w])\*([^*]+)\*|(^|\W)_([^_]+)_/g, (_m, p1, a, p2, b) => `${p1 ?? p2}<em>${a ?? b}</em>`)
    .replace(/~~([^~]+)~~/g, "<del>$1</del>")
    .replace(/==([^=]+)==/g, "<mark>$1</mark>")
    .replace(CELL_LINK, '<span class="cm-table-link">$1</span>');
}

// A cell to focus once the table it is in has been drawn again: after a
// row or column is added, moved or deleted, or a table inserted.
let pendingFocus: { at: number; r: number; c: number; end: boolean } | null = null;

class TableWidget extends WidgetType {
  constructor(readonly source: string, readonly table: Table) { super(); }
  eq(other: TableWidget) { return other.source === this.source; }

  toDOM(view: EditorView) {
    const wrap = document.createElement("div");
    wrap.className = "cm-table-wrap";
    wrap.contentEditable = "false";
    const tbl = document.createElement("table");
    tbl.className = "cm-table";
    const thead = document.createElement("thead");
    const tbody = document.createElement("tbody");
    this.table.rows.forEach((_row, r) => {
      const tr = document.createElement("tr");
      for (let c = 0; c < this.table.cols; c++) {
        const cell = document.createElement(r === 0 ? "th" : "td");
        cell.contentEditable = "true";
        cell.spellcheck = false;
        cell.dataset.r = String(r);
        cell.dataset.c = String(c);
        tr.append(cell);
      }
      (r === 0 ? thead : tbody).append(tr);
    });
    tbl.append(thead, tbody);
    const addCol = document.createElement("button");
    addCol.className = "cm-table-add cm-table-add-col";
    addCol.title = "Add column";
    addCol.textContent = "+";
    const addRow = document.createElement("button");
    addRow.className = "cm-table-add cm-table-add-row";
    addRow.title = "Add row";
    addRow.textContent = "+";
    const scroller = document.createElement("div");
    scroller.className = "cm-table-scroll";
    scroller.append(tbl);
    wrap.append(scroller, addCol, addRow);
    this.fill(wrap);
    wire(view, wrap);
    return wrap;
  }

  /** Keep the grid when only cell text changed -- above all while typing
   *  in a cell, whose caret must not move. */
  updateDOM(dom: HTMLElement, view: EditorView) {
    const rows = dom.querySelectorAll("tr").length;
    const cols = dom.querySelectorAll("thead tr > *").length;
    if (rows !== this.table.rows.length || cols !== this.table.cols) {
      // The grid's shape changed: it is drawn again. Keep the caret in
      // the cell it was in, if that cell is still there.
      const a = document.activeElement;
      if (!pendingFocus && a instanceof HTMLElement && dom.contains(a) && a.dataset.r) {
        const r = Math.min(Number(a.dataset.r), this.table.rows.length - 1);
        const c = Math.min(Number(a.dataset.c), this.table.cols - 1);
        pendingFocus = { at: this.table.from, r, c, end: true };
        queueMicrotask(() => {
          const p = pendingFocus;
          pendingFocus = null;
          if (p) focusCell(view, p.at, p.r, p.c, p.end);
        });
      }
      return false;
    }
    this.fill(dom);
    return true;
  }

  fill(dom: HTMLElement) {
    const active = document.activeElement;
    dom.querySelectorAll<HTMLElement>("th, td").forEach((cell) => {
      const r = Number(cell.dataset.r), c = Number(cell.dataset.c);
      const text = this.table.rows[r]?.cells[c]?.text ?? "";
      cell.style.textAlign = this.table.aligns[c] ?? "";
      if (cell === active) {
        // Typed here: already showing. Changed some other way (undo):
        // show the new text, caret at its end.
        // (Trimmed: the Markdown drops a space just typed at the end,
        // which the cell must keep until the next word arrives.)
        if ((cell.textContent ?? "").replace(/\u00a0/g, " ").trim() !== text) { cell.textContent = text; caretTo(cell, true); }
      } else {
        showRendered(cell, text);
      }
    });
  }

  ignoreEvent() { return true; }
}

function showRendered(cell: HTMLElement, md: string) {
  cell.dataset.md = md;
  const html = renderInline(md);
  // Plain text stays a text node, so a click keeps its place when the
  // cell turns to Markdown for editing.
  if (html === esc(md)) { if (cell.textContent !== md || cell.children.length) cell.textContent = md; }
  else cell.innerHTML = html;
}

function caretTo(el: HTMLElement, end: boolean) {
  const sel = window.getSelection();
  if (!sel) return;
  const range = document.createRange();
  range.selectNodeContents(el);
  range.collapse(!end);
  sel.removeAllRanges();
  sel.addRange(range);
}

function caretAt(el: HTMLElement): { start: boolean; end: boolean } {
  const sel = window.getSelection();
  if (!sel || !sel.rangeCount || !sel.isCollapsed) return { start: false, end: false };
  const r = sel.getRangeAt(0);
  const before = document.createRange();
  before.selectNodeContents(el);
  before.setEnd(r.startContainer, r.startOffset);
  const pos = before.toString().length;
  return { start: pos === 0, end: pos === (el.textContent ?? "").length };
}

// ── Finding a widget's table, and changing it ────────────────────────────

// With all of a note's Markdown showing, a table is its pipes and dashes
// too, and there is no grid to click in.
let typed = false;
export function setTablesTyped(on: boolean) { typed = on; }
export const redrawTables = StateEffect.define<null>();

const tableField = StateField.define<{ tables: Table[]; deco: DecorationSet }>({
  create: (state) => build(state),
  update: (v, tr) => (tr.docChanged || tr.effects.some((e) => e.is(redrawTables)) ? build(tr.state) : v),
  provide: (f) => EditorView.decorations.from(f, (v) => v.deco),
});

function build(state: EditorState) {
  const tables = typed ? [] : findTables(state.doc);
  const deco = Decoration.set(tables.map((t) =>
    Decoration.replace({ widget: new TableWidget(state.doc.sliceString(t.from, t.to), t), block: true })
      .range(t.from, t.to)));
  return { tables, deco };
}

function tableOf(view: EditorView, wrap: HTMLElement): Table | null {
  let at: number;
  try { at = view.posAtDOM(wrap); } catch { return null; }
  return view.state.field(tableField).tables.find((t) => t.from === at) ?? null;
}

function cellEl(view: EditorView, at: number, r: number, c: number): HTMLElement | null {
  for (const wrap of view.contentDOM.querySelectorAll<HTMLElement>(".cm-table-wrap")) {
    let p: number;
    try { p = view.posAtDOM(wrap); } catch { continue; }
    if (p === at) return wrap.querySelector<HTMLElement>(`[data-r="${r}"][data-c="${c}"]`);
  }
  return null;
}

function focusCell(view: EditorView, at: number, r: number, c: number, end = true) {
  const el = cellEl(view, at, r, c);
  if (!el) return;
  el.focus();
  caretTo(el, end);
}

/** Replace the whole table with cells/aligns, then focus cell (r, c). */
function rewrite(view: EditorView, t: Table, cells: string[][], aligns: Align[], r: number, c: number) {
  // The table is drawn again within dispatch, so the new cell can take the
  // caret at once -- leaving no moment for a keystroke to go elsewhere.
  pendingFocus = { at: t.from, r, c, end: true };
  view.dispatch({ changes: { from: t.from, to: t.to, insert: formatTable(cells, aligns) },
                  userEvent: "input.table" });
  pendingFocus = null;
  focusCell(view, t.from, r, c, true);
}

/** Leave the table for the text above (-1) or below (1) it. */
function leave(view: EditorView, t: Table, dir: -1 | 1) {
  const doc = view.state.doc;
  if (dir < 0) {
    if (t.from === 0) {
      view.dispatch({ changes: { from: 0, insert: "\n" }, selection: { anchor: 0 } });
    } else view.dispatch({ selection: { anchor: t.from - 1 } });
  } else if (t.to >= doc.length) {
    view.dispatch({ changes: { from: doc.length, insert: "\n" }, selection: { anchor: doc.length + 1 } });
  } else view.dispatch({ selection: { anchor: t.to + 1 } });
  view.focus();
}

// ── The grid's events ────────────────────────────────────────────────────

let menuHandler: ((items: TableMenuItem[], e: MouseEvent) => void) | null = null;

function wire(view: EditorView, wrap: HTMLElement) {
  const cellOf = (e: Event) => (e.target as HTMLElement).closest<HTMLElement>("th, td");
  const pos = (cell: HTMLElement) => ({ r: Number(cell.dataset.r), c: Number(cell.dataset.c) });

  wrap.addEventListener("focusin", (e) => {
    const cell = cellOf(e);
    if (!cell) return;
    const t = tableOf(view, wrap);
    const { r, c } = pos(cell);
    const md = t?.rows[r]?.cells[c]?.text ?? "";
    if (cell.textContent !== md || cell.children.length) { cell.textContent = md; caretTo(cell, true); }
    cell.classList.add("editing");
  });
  wrap.addEventListener("focusout", (e) => {
    const cell = cellOf(e);
    if (!cell) return;
    cell.classList.remove("editing");
    const t = tableOf(view, wrap);
    const { r, c } = pos(cell);
    showRendered(cell, t?.rows[r]?.cells[c]?.text ?? cell.textContent ?? "");
  });

  wrap.addEventListener("input", (e) => {
    const cell = cellOf(e);
    const t = tableOf(view, wrap);
    if (!cell || !t) return;
    const { r, c } = pos(cell);
    // Browsers type a non-breaking space at the end of editable text.
    let text = (cell.textContent ?? "").replace(/\n/g, " ").replace(/\u00a0/g, " ");
    // A pipe would end the cell: keep it as a character.
    const escaped = text.replace(/(^|[^\\])\|/g, "$1\\|");
    if (escaped !== text) { text = escaped; cell.textContent = text; caretTo(cell, true); }
    const row = t.rows[r];
    const target = row.cells[c];
    if (target) {
      // The whole span between the pipes, so the Markdown stays tidy:
      // "| Name |", never "| Name    |".
      view.dispatch({ changes: { from: target.spanFrom, to: target.spanTo, insert: ` ${text.padEnd(3)} ` },
                      userEvent: "input.type" });
    } else {
      // A short row: write it out whole, with this cell filled.
      const cells = Array.from({ length: t.cols }, (_, k) => row.cells[k]?.text ?? "");
      cells[c] = text;
      view.dispatch({ changes: { from: row.from, to: row.to,
        insert: "| " + cells.map((x) => x.padEnd(3)).join(" | ") + " |" }, userEvent: "input.type" });
    }
  });

  wrap.addEventListener("paste", (e) => {
    if (!cellOf(e)) return;
    e.preventDefault();
    const text = (copiedMarkdown(e.clipboardData)?.md ?? e.clipboardData?.getData("text/plain") ?? "").replace(/\r?\n/g, " ");
    document.execCommand("insertText", false, text);
  });

  wrap.addEventListener("keydown", (e) => {
    const cell = cellOf(e);
    const t = tableOf(view, wrap);
    if (!cell || !t) return;
    const { r, c } = pos(cell);
    const last = t.rows.length - 1;
    const mod = e.metaKey || e.ctrlKey;
    const go = (rr: number, cc: number, end = true) => { e.preventDefault(); focusCell(view, t.from, rr, cc, end); };
    const addRowAfter = (rr: number, cc: number) => {
      e.preventDefault();
      const cells = grid(t);
      cells.splice(rr + 1, 0, Array(t.cols).fill(""));
      rewrite(view, t, cells, t.aligns, rr + 1, cc);
    };
    if (mod && !e.altKey && (e.key === "z" || e.key === "Z" || e.key === "y")) {
      e.preventDefault();
      (e.key === "y" || e.shiftKey ? redo : undo)(view);
      return;
    }
    if (mod && !e.altKey && !e.shiftKey && (e.key === "b" || e.key === "i")) {
      e.preventDefault();
      wrapSelection(e.key === "b" ? "**" : "*");
      return;
    }
    if (mod) return;
    if (e.key === "Tab") {
      if (e.shiftKey) {
        if (c > 0) go(r, c - 1); else if (r > 0) go(r - 1, t.cols - 1); else e.preventDefault();
      } else if (c < t.cols - 1) go(r, c + 1);
      else if (r < last) go(r + 1, 0);
      else addRowAfter(r, 0);
      return;
    }
    if (e.key === "Enter") {
      if (e.shiftKey) { e.preventDefault(); document.execCommand("insertText", false, "<br>"); return; }
      if (r < last) go(r + 1, c); else addRowAfter(r, c);
      return;
    }
    if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); leave(view, t, 1); return; }
    const at = caretAt(cell);
    if (e.key === "ArrowUp") { if (r > 0) go(r - 1, c); else { e.preventDefault(); leave(view, t, -1); } return; }
    if (e.key === "ArrowDown") { if (r < last) go(r + 1, c); else { e.preventDefault(); leave(view, t, 1); } return; }
    if (e.key === "ArrowLeft" && at.start && !e.shiftKey) {
      if (c > 0) go(r, c - 1); else if (r > 0) go(r - 1, t.cols - 1); else { e.preventDefault(); leave(view, t, -1); }
      return;
    }
    if (e.key === "ArrowRight" && at.end && !e.shiftKey) {
      if (c < t.cols - 1) go(r, c + 1, false); else if (r < last) go(r + 1, 0, false);
      else { e.preventDefault(); leave(view, t, 1); }
    }
  });

  // Cmd- or Ctrl-click opens a link, as in the rest of the note, rather
  // than editing its cell. The address is read from the note.
  wrap.addEventListener("mousedown", (e) => {
    const link = (e.target as HTMLElement).closest<HTMLElement>(".cm-table-link");
    const cell = cellOf(e);
    if (!link || !cell || e.button !== 0 || e.shiftKey || !opensLinks(e)) return;
    const { r, c } = pos(cell);
    const md = tableOf(view, wrap)?.rows[r]?.cells[c]?.text ?? "";
    const n = [...cell.querySelectorAll(".cm-table-link")].indexOf(link);
    const address = [...md.matchAll(CELL_LINK)][n]?.[2];
    if (!address) return;
    e.preventDefault();
    e.stopPropagation();
    openLink(address.replace(/\\\|/g, "|").replace(/\s+["'(].*$/, ""));
  });

  wrap.addEventListener("mousemove", (e) => {
    const link = (e.target as HTMLElement).closest<HTMLElement>(".cm-table-link");
    if (link) link.style.cursor = opensLinks(e) ? "pointer" : "";
  });

  wrap.addEventListener("mousedown", (e) => {
    const btn = (e.target as HTMLElement).closest(".cm-table-add");
    if (!btn) return;
    e.preventDefault();
    const t = tableOf(view, wrap);
    if (!t) return;
    const cells = grid(t);
    if (btn.classList.contains("cm-table-add-row")) {
      cells.push(Array(t.cols).fill(""));
      rewrite(view, t, cells, t.aligns, cells.length - 1, 0);
    } else {
      cells.forEach((row) => row.push(""));
      rewrite(view, t, cells, [...t.aligns, null], 0, t.cols);
    }
  });

  wrap.addEventListener("contextmenu", (e) => {
    const cell = cellOf(e);
    const t = tableOf(view, wrap);
    if (!cell || !t || !menuHandler) return;
    e.preventDefault();
    const { r, c } = pos(cell);
    menuHandler(tableMenu(view, t, r, c), e);
  });
}

/** Wrap the selection in the focused cell (or an empty pair at the caret). */
function wrapSelection(mark: string) {
  const sel = window.getSelection();
  if (!sel || !sel.rangeCount) return;
  const text = sel.toString();
  document.execCommand("insertText", false, mark + text + mark);
  if (!text) {
    const s = window.getSelection();
    for (let k = 0; k < mark.length; k++) s?.modify("move", "backward", "character");
  }
}

/** Obsidian's table menu, for the cell at row r, column c. */
function tableMenu(view: EditorView, t: Table, r: number, c: number): TableMenuItem[] {
  const cells = () => grid(t);
  const aligns = () => [...t.aligns];
  const items: TableMenuItem[] = [];
  const blank = () => Array(t.cols).fill("");
  if (r > 0) items.push({ label: "Add row above", run: () => { const g = cells(); g.splice(r, 0, blank()); rewrite(view, t, g, t.aligns, r, c); } });
  items.push({ label: "Add row below", run: () => { const g = cells(); g.splice(r + 1, 0, blank()); rewrite(view, t, g, t.aligns, r + 1, c); } });
  items.push({ label: "Add column before", run: () => {
    const g = cells(); g.forEach((row) => row.splice(c, 0, ""));
    const a = aligns(); a.splice(c, 0, null); rewrite(view, t, g, a, r, c);
  } });
  items.push({ label: "Add column after", run: () => {
    const g = cells(); g.forEach((row) => row.splice(c + 1, 0, ""));
    const a = aligns(); a.splice(c + 1, 0, null); rewrite(view, t, g, a, r, c + 1);
  } });
  items.push("-");
  const swapRows = (a: number, b: number) => { const g = cells(); [g[a], g[b]] = [g[b], g[a]]; rewrite(view, t, g, t.aligns, b, c); };
  const swapCols = (a: number, b: number) => {
    const g = cells(); g.forEach((row) => { [row[a], row[b]] = [row[b], row[a]]; });
    const al = aligns(); [al[a], al[b]] = [al[b], al[a]]; rewrite(view, t, g, al, r, b);
  };
  if (r > 1) items.push({ label: "Move row up", run: () => swapRows(r, r - 1) });
  if (r > 0 && r < t.rows.length - 1) items.push({ label: "Move row down", run: () => swapRows(r, r + 1) });
  if (c > 0) items.push({ label: "Move column left", run: () => swapCols(c, c - 1) });
  if (c < t.cols - 1) items.push({ label: "Move column right", run: () => swapCols(c, c + 1) });
  items.push("-");
  for (const [label, a] of [["Align left", "left"], ["Align center", "center"], ["Align right", "right"]] as const) {
    items.push({ label, run: () => { const al = aligns(); al[c] = al[c] === a ? null : a; rewrite(view, t, cells(), al, r, c); } });
  }
  items.push("-");
  if (r > 0) items.push({ label: "Duplicate row", run: () => { const g = cells(); g.splice(r + 1, 0, [...g[r]]); rewrite(view, t, g, t.aligns, r + 1, c); } });
  items.push({ label: "Duplicate column", run: () => {
    const g = cells(); g.forEach((row) => row.splice(c + 1, 0, row[c]));
    const a = aligns(); a.splice(c + 1, 0, a[c]); rewrite(view, t, g, a, r, c + 1);
  } });
  items.push("-");
  if (r > 0) items.push({ label: "Delete row", run: () => { const g = cells(); g.splice(r, 1); rewrite(view, t, g, t.aligns, Math.min(r, g.length - 1), c); } });
  if (t.cols > 1) items.push({ label: "Delete column", run: () => {
    const g = cells(); g.forEach((row) => row.splice(c, 1));
    const a = aligns(); a.splice(c, 1); rewrite(view, t, g, a, r, Math.min(c, t.cols - 2));
  } });
  items.push({ label: "Delete table", run: () => {
    const doc = view.state.doc;
    const to = t.to < doc.length ? t.to + 1 : t.to;
    view.dispatch({ changes: { from: t.from, to }, selection: { anchor: t.from }, userEvent: "delete" });
    view.focus();
  } });
  return items;
}

// ── Into a table from the text around it ─────────────────────────────────

function enterFrom(dir: 1 | -1) {
  return (view: EditorView): boolean => {
    const sel = view.state.selection.main;
    if (!sel.empty) return false;
    const line = view.state.doc.lineAt(sel.head);
    // Only from the line's last (or first) visual line.
    const moved = view.moveVertically(sel, dir > 0);
    if (dir > 0 ? moved.head <= line.to : moved.head >= line.from) return false;
    const t = view.state.field(tableField).tables.find((x) =>
      dir > 0 ? x.from === line.to + 1 : x.to === line.from - 1);
    if (!t) return false;
    focusCell(view, t.from, dir > 0 ? 0 : t.rows.length - 1, 0, false);
    return true;
  };
}

/** Insert a new table at the cursor, on lines of its own, and put the
 *  caret in its first cell. */
export function insertTable(view: EditorView) {
  const { state } = view;
  const line = state.doc.lineAt(state.selection.main.head);
  const next = line.number < state.doc.lines ? state.doc.line(line.number + 1) : null;
  const prev = line.number > 1 ? state.doc.line(line.number - 1) : null;
  // A blank line before and after, as Markdown needs around a table.
  let pos: number, before: string;
  if (line.text.trim()) { pos = line.to; before = "\n\n"; }
  else { pos = line.from; before = prev && prev.text.trim() ? "\n" : ""; }
  const after = !next ? "\n" : next.text.trim() ? "\n" : "";
  const from = pos + before.length;
  pendingFocus = { at: from, r: 0, c: 0, end: true };
  view.dispatch({
    changes: { from: pos, to: line.text.trim() ? pos : line.to, insert: before + NEW_TABLE + after },
    userEvent: "input.table",
  });
  pendingFocus = null;
  // Typed out, there is no cell to go to: the first one's place instead.
  if (typed) view.dispatch({ selection: { anchor: from + 2 } });
  else focusCell(view, from, 0, 0, true);
}

/** Bold or italic in the focused table cell; false when none has focus. */
export function formatInCell(kind: "bold" | "italic"): boolean {
  const a = document.activeElement;
  if (!(a instanceof HTMLElement) || !a.closest(".cm-table-wrap") || !a.matches("th, td")) return false;
  wrapSelection(kind === "bold" ? "**" : "*");
  return true;
}

export function tables(onMenu: (items: TableMenuItem[], e: MouseEvent) => void): Extension {
  menuHandler = onMenu;
  return [
    tableField,
    keymap.of([{ key: "ArrowDown", run: enterFrom(1) }, { key: "ArrowUp", run: enterFrom(-1) }]),
  ];
}
