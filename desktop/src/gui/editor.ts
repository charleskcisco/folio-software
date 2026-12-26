// The writing surface: CodeMirror 6, set up as Folio's editor.
//
// Markdown is styled but not hidden -- the deck shows the syntax, so the
// desktop shows it too, only dimmed. Enter continues lists by Folio's own
// rules (rules.ts, checked against the core), misspelled words are
// underlined from the core's spell check, and every programmatic change
// goes through CodeMirror's transactions, so undo covers it.
import { Annotation, ChangeSet, EditorSelection, EditorState, type Extension, Prec, RangeSetBuilder, StateEffect, StateField, Transaction } from "@codemirror/state";
import {
  Decoration, DecorationSet, EditorView, ViewPlugin, ViewUpdate, WidgetType, keymap,
  drawSelection, highlightActiveLine,
} from "@codemirror/view";
import { cursorDocEnd, cursorDocStart, defaultKeymap, history, historyKeymap, selectDocEnd, selectDocStart } from "@codemirror/commands";
import {
  HighlightStyle, syntaxHighlighting, codeFolding, foldable, foldEffect, unfoldEffect,
  foldedRanges, foldKeymap, syntaxTree,
} from "@codemirror/language";
import { markdown, markdownLanguage } from "@codemirror/lang-markdown";
import { searchKeymap } from "@codemirror/search";
import { tags as t } from "@lezer/highlight";
import { listContinuation, renumberEdits } from "./rules";
import { links, type LinkOpener } from "./links";
import { pasteFormatted } from "./paste";
import { tables, insertTable, formatInCell, redrawTables, setTablesTyped, type TableMenuItem } from "./table";

const markdownStyle = HighlightStyle.define([
  // Headings in the terminal's heading colour, as everywhere else.
  { tag: t.heading1, fontSize: "1.45em", fontWeight: "600", lineHeight: "1.3", color: "var(--heading)" },
  { tag: t.heading2, fontSize: "1.25em", fontWeight: "600", color: "var(--heading)" },
  { tag: t.heading3, fontSize: "1.1em", fontWeight: "600", color: "var(--heading)" },
  { tag: [t.heading4, t.heading5, t.heading6], fontWeight: "600", color: "var(--heading)" },
  { tag: t.strong, fontWeight: "700" },
  { tag: t.emphasis, fontStyle: "italic" },
  { tag: t.strikethrough, textDecoration: "line-through" },
  { tag: [t.link, t.url], color: "var(--link)" },
  { tag: t.monospace, fontFamily: "ui-monospace, Menlo, Consolas, monospace", fontSize: "0.88em" },
  { tag: t.quote, color: "var(--muted)", fontStyle: "italic" },
  // The syntax itself: #, *, >, list markers, link brackets.
  { tag: [t.processingInstruction, t.meta, t.punctuation, t.labelName], color: "var(--muted)" },
  { tag: t.list, color: "var(--fg)" },
]);

// ── Footnotes ────────────────────────────────────────────────────────────
// ^[an inline note], [^label] and a [^label]: definition, in the heading
// color. Markdown's parser reads ^[ … ] as a link, so without this an
// inline note came out in link blue.

const footnoteMark = Decoration.mark({ class: "cm-footnote" });
const footnoteDelim = Decoration.mark({ class: "cm-footnote-delim" });

function footnoteRanges(text: string, offset: number, out: { from: number; to: number; delim: boolean }[]) {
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

const footnotePlugin = ViewPlugin.fromClass(class {
  decorations: DecorationSet;
  constructor(view: EditorView) { this.decorations = this.build(view); }
  update(u: ViewUpdate) { if (u.docChanged || u.viewportChanged) this.decorations = this.build(u.view); }
  build(view: EditorView): DecorationSet {
    const ranges: { from: number; to: number; delim: boolean }[] = [];
    for (const { from, to } of view.visibleRanges) {
      // Whole lines, so a note is never cut at the viewport's edge.
      const a = view.state.doc.lineAt(from).from, b = view.state.doc.lineAt(to).to;
      footnoteRanges(view.state.doc.sliceString(a, b), a, ranges);
    }
    ranges.sort((x, y) => x.from - y.from);
    const b = new RangeSetBuilder<Decoration>();
    let last = -1;
    for (const r of ranges) {
      if (r.from < last) continue;
      b.add(r.from, r.to, r.delim ? footnoteDelim : footnoteMark);
      last = r.to;
    }
    return b.finish();
  }
}, { decorations: (v) => v.decorations });

// ── Hiding Markdown's marks ──────────────────────────────────────────────
// Markdown's marks are hidden except in the element the cursor is in, as
// in Obsidian. How much of it shows is Settings > Editing > Markdown:
// Minimal hides every part below, Maximal shows every part, and Mixed
// shows the ones picked. Cohere has the same three levels and the same
// seven parts, by the same names: a change here belongs there too.
//   headings   the #s before a heading
//   lists      list bullets, and the > of a quote
//   boxes      - [ ], drawn as a box when hidden; it ticks either way
//   text       **, *, ~~ and `, and -- as the dash it stands for
//   links      a link's address, and a picture's
//   footnotes  shown as their numbers
//   comments   moved into the margin
// Tables are typed out only when everything else is.
// One setting for every pane: setShownMarks, then refresh each editor.

export const MARK_PARTS = ["headings", "lists", "boxes", "text", "links", "footnotes", "comments"] as const;
export type MarkPart = typeof MARK_PARTS[number];
let hidden = new Set<MarkPart>(MARK_PARTS);
export function setShownMarks(shown: Iterable<MarkPart>) {
  const on = new Set(shown);
  hidden = new Set(MARK_PARTS.filter((p) => !on.has(p)));
  setTablesTyped(hidden.size === 0);
}
const refreshSyntax = StateEffect.define<null>();

// While the mouse button is down, nothing opens or folds: the text would
// shift under the pointer, and the click would turn into a selection
// running to wherever the text moved. It all catches up on release.
const pressed = new WeakSet<EditorView>();
const holdWhilePressed = ViewPlugin.fromClass(class {
  constructor(readonly view: EditorView) {}
  destroy() { pressed.delete(this.view); }
}, {
  eventHandlers: {
    mousedown(e, view) {
      if (e.button !== 0) return;
      pressed.add(view);
      const up = () => {
        window.removeEventListener("mouseup", up, true);
        pressed.delete(view);
        setTimeout(() => view.dispatch({ effects: refreshSyntax.of(null) }));
      };
      window.addEventListener("mouseup", up, true);
    },
  },
});
/** Whether an update should redraw what opens and folds with the cursor:
 *  any change to the text, or a cursor move when the mouse isn't down. */
function redraw(u: ViewUpdate): boolean {
  if (u.docChanged || u.viewportChanged) return true;
  // A long note is parsed in the background: when the parser reaches more
  // of it, what it found (bold, headings...) can now hide its marks.
  if (syntaxTree(u.startState) !== syntaxTree(u.state)) return true;
  if (u.transactions.some((tr) => tr.effects.some((e) => e.is(refreshSyntax)))) return true;
  return (u.selectionSet || u.focusChanged) && !pressed.has(u.view);
}

/** Whether the cursor or selection touches from..to, ends included --
 *  only while the editor has focus, so a note just opened (its cursor at
 *  the top) shows its title without the #. */
function touched(view: EditorView, from: number, to: number) {
  return view.hasFocus && view.state.selection.ranges.some((r) => r.from <= to && r.to >= from);
}

const INLINE_MARKS: Record<string, string> = {
  Emphasis: "EmphasisMark", StrongEmphasis: "EmphasisMark",
  Strikethrough: "StrikethroughMark", InlineCode: "CodeMark",
};

// -- and --- show as the en and em dashes an export makes of them.
class DashWidget extends WidgetType {
  /** level: the heading this dash is in, which styles it as that heading. */
  constructor(readonly em: boolean, readonly level = 0) { super(); }
  eq(other: DashWidget) { return other.em === this.em && other.level === this.level; }
  toDOM() {
    const span = document.createElement("span");
    span.textContent = this.em ? "\u2014" : "\u2013";
    if (this.level) span.className = `cm-dash-h${this.level}`;
    return span;
  }
}
const enDash = Decoration.replace({ widget: new DashWidget(false) });
const emDash = Decoration.replace({ widget: new DashWidget(true) });
const headingDash = new Map<string, Decoration>();
/** A dash in a heading is drawn outside the heading's styling (the
 *  editor doesn't carry a lower-precedence style onto a widget that
 *  replaces text), so it is given the heading's look itself. */
function dashAt(state: EditorState, from: number, em: boolean): Decoration {
  for (let node = syntaxTree(state).resolveInner(from, 1).node; ; ) {
    const m = /^(?:ATXHeading|SetextHeading)(\d)$/.exec(node.name);
    if (!m) {
      if (!node.parent) break;
      node = node.parent;
      continue;
    }
    const key = `${em}${m[1]}`;
    if (!headingDash.has(key)) headingDash.set(key, Decoration.replace({ widget: new DashWidget(em, +m[1]) }));
    return headingDash.get(key)!;
  }
  return em ? emDash : enDash;
}
const DASHES = /(?<!-)-{2,3}(?!-)/g;
// Where -- stays as typed: code, tables, rules, comments, links' addresses.
const LITERAL = new Set(["InlineCode", "FencedCode", "CodeBlock", "Table", "HorizontalRule",
  "HTMLBlock", "HTMLTag", "Comment", "CommentBlock", "URL", "Autolink", "SetextHeading2"]);

/** What to hide of the links in from..to: [words](address) keeps its words,
 *  and <address> loses its brackets. Not [words] or [words][label], which
 *  may be a citation or plain brackets, and not in tables or code. */
function linkMarks(view: EditorView, from: number, to: number, out: [number, number, Decoration][]) {
  const doc = view.state.doc;
  syntaxTree(view.state).iterate({ from, to, enter: (n) => {
    if (n.name === "FencedCode" || n.name === "CodeBlock" || n.name === "Table") return false;
    if (n.name !== "Link" && n.name !== "Autolink") return;
    if (touched(view, n.from, n.to)) return;
    const marks = n.node.getChildren("LinkMark");
    if (n.name === "Autolink") {
      for (const m of marks) out.push([m.from, m.to, hideMark]);
      return;
    }
    // [ ] ( ), and ^[a note](like this) is a footnote, not a link.
    if (marks.length < 4 || !n.node.getChild("URL")) return;
    if (doc.sliceString(n.from - 1, n.from) === "^") return;
    const open = marks[0], close = marks[1];
    // With no words there would be nothing left to see or click, and the
    // editor can't hide a line break.
    if (!doc.sliceString(open.to, close.from).trim()) return;
    if (doc.sliceString(close.from, n.to).includes("\n")) return;
    out.push([open.from, open.to, hideMark], [close.from, n.to, hideMark]);
  } });
}

const syntaxPlugin = ViewPlugin.fromClass(class {
  decorations: DecorationSet;
  constructor(view: EditorView) { this.decorations = this.build(view); }
  update(u: ViewUpdate) { if (redraw(u)) this.decorations = this.build(u.view); }
  build(view: EditorView): DecorationSet {
    const inHeadings = hidden.has("headings"), inText = hidden.has("text");
    const inLinks = hidden.has("links");
    if (!inHeadings && !inText && !inLinks) return Decoration.none;
    const doc = view.state.doc;
    const hide: [number, number, Decoration][] = [];
    const literal: [number, number][] = [];
    for (const { from, to } of view.visibleRanges) {
      syntaxTree(view.state).iterate({ from, to, enter: (n) => {
        if (LITERAL.has(n.name)) literal.push([n.from, n.to]);
        const mark = INLINE_MARKS[n.name];
        if (mark) {
          if (!inText || touched(view, n.from, n.to)) return false;
          for (let c = n.node.firstChild; c; c = c.nextSibling) {
            if (c.name === mark) hide.push([c.from, c.to, hideMark]);
          }
          return;
        }
        if (/^ATXHeading\d$/.test(n.name)) {
          const line = doc.lineAt(n.from);
          // Bold inside the heading is still looked at, below it.
          if (!inHeadings || touched(view, line.from, line.to)) return;
          for (let c = n.node.firstChild; c; c = c.nextSibling) {
            if (c.name !== "HeaderMark") continue;
            // The opening #s take the space after them; closing ones the
            // space before.
            if (c.from === n.from) hide.push([c.from, Math.min(c.to + 1, line.to), hideMark]);
            else hide.push([Math.max(c.from - 1, line.from), c.to, hideMark]);
          }
          return;
        }
        if (n.name === "FencedCode" || n.name === "CodeBlock" || n.name === "Table") return false;
      } });
    }
    // The frontmatter's --- fences and anything between them stay as typed.
    let body = 0;
    if (doc.lines > 1 && doc.line(1).text === "---") {
      for (let i = 2; i <= doc.lines; i++) {
        if (doc.line(i).text === "---") { body = doc.line(i).to; literal.push([0, body]); break; }
      }
    }
    for (const { from, to } of view.visibleRanges) {
      if (inLinks && to > body) linkMarks(view, Math.max(from, body), to, hide);
      if (!inText) continue;
      const text = doc.sliceString(from, to);
      for (const m of text.matchAll(DASHES)) {
        const f = from + m.index!, t = f + m[0].length;
        if (literal.some(([a, z]) => f < z && t > a) || touched(view, f, t)) continue;
        hide.push([f, t, dashAt(view.state, f, m[0].length === 3)]);
      }
    }
    hide.sort((a, b) => a[0] - b[0]);
    const b = new RangeSetBuilder<Decoration>();
    let last = -1;
    for (const [f, t, deco] of hide) {
      if (f < last || f >= t) continue;
      b.add(f, t, deco);
      last = t;
    }
    return b.finish();
  }
}, { decorations: (v) => v.decorations });

// ── Comments ─────────────────────────────────────────────────────────────
// <!-- a comment -->, which exports leave out. Where the cursor is, or with
// comments not hidden, it is one quiet box with its <!-- and --> dimmed
// -- the outermost mark (Prec.highest), so nothing splits it. Elsewhere it
// becomes a note in the right margin, beside its line, like a comment in
// Word, with a dot in the text where it sits; with no margin to spare, the
// note stays in the line. Click either to edit it.

const COMMENT = /<!--[\s\S]*?-->/g;
const commentBox = Decoration.mark({ class: "cm-comment" });
const commentDelim = Decoration.mark({ class: "cm-comment-delim" });

function commentRanges(doc: string): [number, number][] {
  return [...doc.matchAll(COMMENT)].map((m) => [m.index!, m.index! + m[0].length]);
}

/** A comment's text and the length of its opening <!--- . */
function commentParts(raw: string): { text: string; open: number } {
  const open = raw.match(/^<!--+/)![0].length;
  const close = raw.match(/-+->$/)![0].length;
  return { text: open + close <= raw.length ? raw.slice(open, raw.length - close).trim() : "", open };
}

class MarginComment extends WidgetType {
  constructor(readonly text: string, readonly open: number, readonly length: number) { super(); }
  eq(o: MarginComment) { return o.text === this.text && o.open === this.open && o.length === this.length; }
  toDOM(view: EditorView) {
    const anchor: HTMLElement = marginCard(view, this.text, this.open, this.length, () => view.posAtDOM(anchor));
    return anchor;
  }
  ignoreEvent() { return true; }
}

/** The dot in the text and the card in the margin for one comment.
 *  `start` finds where the comment begins in the note, at the moment of a
 *  click (text may have moved since the card was drawn). */
function marginCard(view: EditorView, text: string, openLen: number, length: number,
                    start: () => number): HTMLElement {
  {
    const anchor = document.createElement("span");
    anchor.className = "cm-mc-anchor";
    anchor.title = "Comment";
    const note = document.createElement("span");
    note.className = "cm-mc";
    const words = document.createElement("span");
    words.className = "cm-mc-text";
    words.textContent = text || "Empty comment";
    // × on hover deletes the comment (⌘Z brings it back), and a space
    // either side of it with it, so no double space is left behind.
    const del = document.createElement("span");
    del.className = "cm-mc-x";
    del.textContent = "×";
    del.title = "Delete comment";
    del.addEventListener("mousedown", (e) => {
      e.preventDefault(); e.stopPropagation();
      let from: number;
      try { from = start(); } catch { return; }
      let to = from + length;
      const doc = view.state.doc;
      const before = from > 0 ? doc.sliceString(from - 1, from) : "";
      const after = doc.sliceString(to, to + 1);
      if (before === " " && (after === " " || after === "\n" || after === "")) from -= 1;
      else if (after === " " && (before === "" || before === "\n")) to += 1;
      // The cursor goes to where the comment was first, as its own step,
      // so ⌘Z brings the comment back with the cursor beside it rather
      // than jumping to wherever the cursor was before.
      view.dispatch({ selection: { anchor: from }, scrollIntoView: false });
      view.dispatch({ changes: { from, to }, selection: { anchor: from }, userEvent: "delete" });
    });
    note.append(words, del);
    if (!text) note.classList.add("empty");
    anchor.append(note);
    anchor.addEventListener("mousedown", (e) => {
      e.preventDefault(); e.stopPropagation();
      let at: number;
      try { at = start(); } catch { return; }
      view.dispatch({ selection: { anchor: at + openLen + 1 } });
      view.focus();
    });
    return anchor;
  }
}

const commentPlugin = ViewPlugin.fromClass(class {
  decorations: DecorationSet;
  constructor(view: EditorView) { this.decorations = this.build(view); }
  update(u: ViewUpdate) { if (redraw(u)) this.decorations = this.build(u.view); }
  build(view: EditorView): DecorationSet {
    const doc = view.state.doc.toString();
    const b = new RangeSetBuilder<Decoration>();
    for (const [from, to] of commentRanges(doc)) {
      const raw = doc.slice(from, to);
      const open = raw.match(/^<!--+/)![0].length;
      const close = raw.match(/-+->$/)![0].length;
      if (hidden.has("comments") && !raw.includes("\n") && !touched(view, from, to)) {
        const { text } = commentParts(raw);
        b.add(from, to, Decoration.replace({ widget: new MarginComment(text, open, to - from) }));
        continue;
      }
      b.add(from, to, commentBox);
      if (open + close <= to - from) {
        b.add(from, from + open, commentDelim);
        b.add(to - close, to, commentDelim);
      }
    }
    return b.finish();
  }
}, { decorations: (v) => v.decorations });

// ── Footnotes as numbers ─────────────────────────────────────────────────
// With footnotes hidden, one away from the cursor shows as
// its number, raised, as it will print: ^[an inline note] and a [^label]
// alike, numbered in order as pandoc numbers them. Hovering shows the
// note; clicking (or the cursor arriving) opens it for editing.

type Note = { from: number; to: number; inline: boolean; label?: string; text: string };

/** Every footnote reference in the note, in order, with its text: an
 *  inline note's own, a [^label]'s from its definition. */
function findNotes(doc: string): Note[] {
  const defs = new Map<string, string>();
  for (const m of doc.matchAll(/^\[\^([^\]\s]+)\]:[ \t]*(.*)$/gm)) defs.set(m[1], m[2]);
  const notes: Note[] = [];
  for (let i = 0; i < doc.length - 1; i++) {
    if (doc[i] === "\\") { i++; continue; }
    if (doc[i] === "^" && doc[i + 1] === "[") {
      let depth = 0, j = i + 1;
      for (; j < doc.length; j++) {
        if (doc[j] === "\\") { j++; continue; }
        if (doc[j] === "[") depth++;
        else if (doc[j] === "]" && --depth === 0) break;
      }
      if (j >= doc.length) continue;
      notes.push({ from: i, to: j + 1, inline: true, text: doc.slice(i + 2, j) });
      i = j;
    } else if (doc[i] === "[" && doc[i + 1] === "^") {
      const m = /^\[\^([^\]\s]+)\]/.exec(doc.slice(i, i + 200));
      if (!m) continue;
      const atLineStart = i === 0 || doc[i - 1] === "\n";
      if (!(atLineStart && doc[i + m[0].length] === ":")) {
        notes.push({ from: i, to: i + m[0].length, inline: false, label: m[1], text: defs.get(m[1]) ?? "" });
      }
      i += m[0].length - 1;
    }
  }
  return notes;
}

/** A note's text for its preview: escaped, with **bold** and *italic*
 *  (or _italic_) drawn rather than shown as marks. */
function noteHTML(text: string): string {
  const esc = text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  return esc
    .replace(/\*\*(?=\S)(.+?)\*\*/g, "<strong>$1</strong>")
    .replace(/(^|[^*\w])\*(?=\S)(.+?)\*(?!\w)/g, "$1<em>$2</em>")
    .replace(/(^|[^\w])_(?=\S)(.+?)_(?!\w)/g, "$1<em>$2</em>");
}

type NoteComment = { offset: number; text: string; open: number; length: number };

// A folded note's text, shown while the pointer is on its number. One box
// for the page, placed by hand: a hover rule stuck on in WebKit when the
// number was redrawn under a still pointer, and the editor clipped a box
// near the column's right edge.
let notePop: HTMLElement | null = null;
let notePopFor: HTMLElement | null = null;
function hideNotePop() { notePop?.remove(); notePop = null; notePopFor = null; }
function showNotePop(sup: HTMLElement, text: string) {
  hideNotePop();
  const pop = document.createElement("div");
  pop.className = "cm-fn-pop";
  if (text.trim()) pop.innerHTML = noteHTML(text.trim());
  else pop.textContent = "Empty footnote";
  document.body.append(pop);
  const r = sup.getBoundingClientRect();
  const left = Math.max(8, Math.min(r.left - 10, innerWidth - pop.offsetWidth - 8));
  let top = r.bottom + 6;
  if (top + pop.offsetHeight > innerHeight - 8) top = Math.max(8, r.top - pop.offsetHeight - 6);
  pop.style.left = `${left}px`;
  pop.style.top = `${top}px`;
  notePop = pop; notePopFor = sup;
}
// Gone the moment its number is: on a click, a key, a scroll, or a redraw.
for (const ev of ["pointerdown", "keydown", "wheel", "blur"]) addEventListener(ev, hideNotePop, true);
addEventListener("scroll", hideNotePop, true);
addEventListener("pointermove", (e) => {
  if (notePopFor && (!notePopFor.isConnected || !notePopFor.contains(e.target as Node))) hideNotePop();
}, true);

class NoteNumber extends WidgetType {
  constructor(readonly n: number, readonly text: string, readonly inside: number,
              readonly comments: NoteComment[] = []) { super(); }
  eq(o: NoteNumber) {
    return o.n === this.n && o.text === this.text && o.inside === this.inside &&
      JSON.stringify(o.comments) === JSON.stringify(this.comments);
  }
  toDOM(view: EditorView) {
    const sup = this.number(view);
    if (!this.comments.length) return sup;
    // A folded note's comments keep their cards in the margin, each with
    // its dot after the number.
    const wrap = document.createElement("span");
    wrap.className = "cm-fn-wrap";
    wrap.append(sup);
    for (const c of this.comments) {
      wrap.append(marginCard(view, c.text, c.open, c.length, () => view.posAtDOM(wrap) + c.offset));
    }
    return wrap;
  }
  number(view: EditorView): HTMLElement {
    const sup = document.createElement("sup");
    sup.className = "cm-fn-num";
    sup.textContent = String(this.n);
    sup.setAttribute("aria-label", `Footnote ${this.n}`);
    sup.addEventListener("pointerenter", () => showNotePop(sup, this.text));
    sup.addEventListener("pointerleave", hideNotePop);
    sup.addEventListener("mousedown", (e) => {
      e.preventDefault(); e.stopPropagation();
      let at: number;
      try { at = view.posAtDOM((sup.parentElement?.classList.contains("cm-fn-wrap") ? sup.parentElement : sup)!); } catch { return; }
      view.dispatch({ selection: { anchor: at + this.inside } });
      view.focus();
    });
    return sup;
  }
  ignoreEvent() { return true; }
}

const noteNumbers = ViewPlugin.fromClass(class {
  decorations: DecorationSet;
  notes: Note[] = [];
  doc: unknown = null;
  constructor(view: EditorView) { this.decorations = this.build(view); }
  update(u: ViewUpdate) { if (redraw(u)) this.decorations = this.build(u.view); }
  build(view: EditorView): DecorationSet {
    if (!hidden.has("footnotes")) return Decoration.none;
    const text = view.state.doc.toString();
    if (this.doc !== view.state.doc) { this.notes = findNotes(text); this.doc = view.state.doc; }
    const comments = commentRanges(text);
    const numbers = new Map<string, number>();
    let next = 0;
    const b = new RangeSetBuilder<Decoration>();
    for (const note of this.notes) {
      let n: number;
      if (note.inline) n = ++next;
      else if (numbers.has(note.label!)) n = numbers.get(note.label!)!;
      else { n = ++next; numbers.set(note.label!, n); }
      if (touched(view, note.from, note.to)) continue;
      if (text.slice(note.from, note.to).includes("\n")) continue;
      // A note inside a comment stays as typed; a comment inside a note
      // folds away with it.
      if (comments.some(([a, z]) => a <= note.from && note.to <= z)) continue;
      const line = view.state.doc.lineAt(note.from);
      if (line.text.trimStart().startsWith("|")) continue;      // a table's
      b.add(note.from, note.to, Decoration.replace({
        widget: new NoteNumber(n, note.text.replace(COMMENT, " ").replace(/\s+/g, " "), note.inline ? 2 : 1,
          comments.filter(([a, z]) => note.from <= a && z <= note.to)
            .map(([a, z]) => ({ offset: a - note.from, length: z - a, ...commentParts(text.slice(a, z)) }))),
      }));
    }
    return b.finish();
  }
}, { decorations: (v) => v.decorations });

// ── Images ───────────────────────────────────────────────────────────────
// With links hidden, ![alt](picture.png) and ![[picture.png]] show the picture itself; the cursor arriving (or a click) opens the
// Markdown again. The app finds the file: `resolve` turns a note's image
// reference into something an <img> can show, or null.

export type ImageResolver = (view: EditorView, src: string) => Promise<string | null>;

const IMAGE_MD = /!\[((?:[^\]\\]|\\.)*)\]\(\s*<?([^)\s>]+)>?(?:\s+"[^"]*")?\s*\)/g;
const IMAGE_WIKI = /!\[\[([^\]|#]+\.(?:png|jpe?g|gif|svg|webp))(?:\|[^\]]*)?\]\]/gi;

class ImageWidget extends WidgetType {
  constructor(readonly src: string, readonly alt: string, readonly block: boolean,
              readonly resolve: ImageResolver) { super(); }
  eq(o: ImageWidget) { return o.src === this.src && o.alt === this.alt && o.block === this.block; }
  get estimatedHeight() { return this.block ? 200 : -1; }
  toDOM(view: EditorView) {
    const box = document.createElement("span");
    box.className = "cm-image" + (this.block ? " block" : "");
    const img = document.createElement("img");
    img.alt = this.alt;
    img.title = this.alt || this.src;
    img.addEventListener("load", () => view.requestMeasure());
    const missing = () => {
      box.classList.add("missing");
      box.textContent = `Image not found: ${this.src.split("/").pop()}`;
      view.requestMeasure();
    };
    img.addEventListener("error", missing);
    this.resolve(view, this.src).then((url) => { if (url) img.src = url; else missing(); }, missing);
    box.append(img);
    box.addEventListener("mousedown", (e) => {
      e.preventDefault();
      let at: number;
      try { at = view.posAtDOM(box); } catch { return; }
      view.dispatch({ selection: { anchor: at + 2 } });
      view.focus();
    });
    return box;
  }
  ignoreEvent() { return true; }
}

function imagePlugin(resolve: ImageResolver) {
  return ViewPlugin.fromClass(class {
    decorations: DecorationSet;
    constructor(view: EditorView) { this.decorations = this.build(view); }
    update(u: ViewUpdate) { if (redraw(u)) this.decorations = this.build(u.view); }
    build(view: EditorView): DecorationSet {
      if (!hidden.has("links")) return Decoration.none;
      const found: { from: number; to: number; src: string; alt: string }[] = [];
      for (const { from, to } of view.visibleRanges) {
        const text = view.state.doc.sliceString(from, to);
        for (const m of text.matchAll(IMAGE_MD)) {
          found.push({ from: from + m.index!, to: from + m.index! + m[0].length, src: m[2], alt: m[1] });
        }
        for (const m of text.matchAll(IMAGE_WIKI)) {
          found.push({ from: from + m.index!, to: from + m.index! + m[0].length, src: m[1].trim(), alt: "" });
        }
      }
      found.sort((a, b) => a.from - b.from);
      const tree = syntaxTree(view.state);
      const b = new RangeSetBuilder<Decoration>();
      let last = -1;
      for (const f of found) {
        if (f.from < last || touched(view, f.from, f.to)) continue;
        // Not in code: an image written out as an example stays as typed.
        let inCode = false;
        tree.iterate({ from: f.from, to: f.from + 1, enter: (n) => {
          if (/^(FencedCode|CodeBlock|InlineCode)$/.test(n.name)) inCode = true;
        } });
        if (inCode) continue;
        const line = view.state.doc.lineAt(f.from);
        const block = line.text.trim() === view.state.doc.sliceString(f.from, f.to);
        b.add(f.from, f.to, Decoration.replace({ widget: new ImageWidget(f.src, f.alt, block, resolve) }));
        last = f.to;
      }
      return b.finish();
    }
  }, { decorations: (v) => v.decorations });
}

// Whether there is room right of the writing column for margin comments,
// and how wide they may be: the space between the column and the pane's
// edge, less a gap either side.
// Measured again whenever the pane changes size -- the window, the sidebar,
// a split -- which the editor itself may not notice: its column is capped
// at the line width, so a wider window leaves it the same size.
const marginRoom = ViewPlugin.fromClass(class {
  observer: ResizeObserver | null = null;
  constructor(readonly view: EditorView) { this.measure(); setTimeout(() => this.watch()); }
  // The editor may not be in its pane yet when it is made.
  watch() {
    if (this.observer) return;
    const pane = this.view.dom.closest(".doc");
    if (pane) { this.observer = new ResizeObserver(() => this.measure()); this.observer.observe(pane); }
  }
  update(u: ViewUpdate) {
    this.watch();
    if (u.geometryChanged) this.measure();
  }
  destroy() { this.observer?.disconnect(); }
  measure() {
    this.view.requestMeasure({
      read: (view) => {
        const pane = view.dom.closest(".doc") as HTMLElement | null;
        if (!pane) return 0;
        const right = pane.getBoundingClientRect().right - parseFloat(getComputedStyle(pane).paddingRight || "0");
        return right - view.contentDOM.getBoundingClientRect().right;
      },
      write: (room, view) => {
        const w = Math.min(260, room - 28);
        // An attribute, not a class: CodeMirror rewrites the editor's class
        // list whenever focus comes or goes, which took a class away.
        view.dom.toggleAttribute("data-margin-room", w >= 150);
        view.dom.style.setProperty("--mc-w", `${Math.max(w, 0)}px`);
      },
    });
  }
});

// ── Spelling underlines ─────────────────────────────────────────────────

const setMisspelled = StateEffect.define<string[]>();
const misspelledWords = StateField.define<Set<string>>({
  create: () => new Set(),
  update(value, tr) {
    for (const e of tr.effects) if (e.is(setMisspelled)) return new Set(e.value.map((w) => w.toLowerCase()));
    return value;
  },
});
const underline = Decoration.mark({ class: "cm-misspelled" });
const WORD = /[\p{L}\p{M}'’]+/gu;

const spellingPlugin = ViewPlugin.fromClass(class {
  decorations: DecorationSet;
  constructor(view: EditorView) { this.decorations = this.build(view); }
  update(u: ViewUpdate) {
    if (u.docChanged || u.viewportChanged ||
        u.startState.field(misspelledWords) !== u.state.field(misspelledWords)) {
      this.decorations = this.build(u.view);
    }
  }
  build(view: EditorView): DecorationSet {
    const words = view.state.field(misspelledWords);
    const b = new RangeSetBuilder<Decoration>();
    if (!words.size) return b.finish();
    // Not inside comments: they're notes to yourself, never exported.
    const comments = commentRanges(view.state.doc.toString());
    const inComment = (p: number) => comments.some(([a, z]) => p >= a && p < z);
    for (const { from, to } of view.visibleRanges) {
      const text = view.state.doc.sliceString(from, to);
      for (const m of text.matchAll(WORD)) {
        const w = m[0].replace(/^['’]+|['’]+$/g, "");
        if (words.has(w.toLowerCase())) {
          const start = from + m.index! + m[0].indexOf(w);
          if (!inComment(start)) b.add(start, start + w.length, underline);
        }
      }
    }
    return b.finish();
  }
}, { decorations: (v) => v.decorations });

// ── Lists, drawn as Obsidian draws them ──────────────────────────────────
//
// A bullet's marker ("-", "*", "+") shows as •, a number stays as typed,
// and each item hangs: wrapped lines line up with its text, and nesting
// indents a step per level. Only the drawing changes -- the file keeps
// its Markdown. With the cursor at the very start of an item (Home), the
// marker shows as typed, so it can be edited.

const LIST_LINE = /^([ \t]*)([-*+]|\d+[.)])([ \t]+)/;
const MARKER_W = 1.5;   // em: the marker's column
const LEVEL_W = 1.6;    // em: one level of nesting

class BulletWidget extends WidgetType {
  constructor(readonly text: string, readonly bullet: boolean) { super(); }
  eq(other: BulletWidget) { return other.text === this.text && other.bullet === this.bullet; }
  toDOM() {
    const span = document.createElement("span");
    span.className = this.bullet ? "cm-list-marker cm-list-bullet" : "cm-list-marker";
    span.textContent = this.bullet ? "•" : this.text;
    return span;
  }
}

// A task: "- [ ] item" or "- [x] item". Its box is drawn in place of the
// bullet (after the number, in a numbered list) and ticks on a click, as
// in Obsidian; a done item is struck through.
const TASK = /^\[([ xX])\][ \t]/;
const TICK = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3.2" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg>';

class TaskWidget extends WidgetType {
  constructor(readonly done: boolean) { super(); }
  eq(other: TaskWidget) { return other.done === this.done; }
  toDOM(view: EditorView) {
    const box = document.createElement("span");
    box.className = "cm-task" + (this.done ? " done" : "");
    box.setAttribute("role", "checkbox");
    box.setAttribute("aria-checked", String(this.done));
    box.innerHTML = this.done ? TICK : "";
    box.addEventListener("mousedown", (e) => {
      if (e.button !== 0) return;
      e.preventDefault();
      e.stopPropagation();
      toggleTask(view, view.posAtDOM(box));
    });
    return box;
  }
  ignoreEvent() { return true; }
}

function toggleTask(view: EditorView, pos: number) {
  const line = view.state.doc.lineAt(pos);
  const m = LIST_LINE.exec(line.text);
  const t = m && TASK.exec(line.text.slice(m[0].length));
  if (!m || !t) return;
  const at = line.from + m[0].length + 1;
  view.dispatch({ changes: { from: at, to: at + 1, insert: t[1] === " " ? "x" : " " }, userEvent: "input.task" });
}

function listLevel(indent: string): number {
  const tabs = (indent.match(/\t/g) || []).length;
  const spaces = indent.length - tabs;
  return tabs + Math.ceil(spaces / 4);
}

const QUOTE_LINE = /^(?: {0,3}> ?)+/;
const QUOTE_W = 1.25;
const hideMark = Decoration.replace({});

const listPlugin = ViewPlugin.fromClass(class {
  decorations: DecorationSet;
  constructor(view: EditorView) { this.decorations = this.build(view); }
  update(u: ViewUpdate) { if (redraw(u)) this.decorations = this.build(u.view); }
  build(view: EditorView): DecorationSet {
    const b = new RangeSetBuilder<Decoration>();
    const heads = view.state.selection.ranges.map((r) => r.head);
    let inFrontmatter = false;
    for (const { from, to } of view.visibleRanges) {
      for (let pos = from; pos <= to;) {
        const line = view.state.doc.lineAt(pos);
        pos = line.to + 1;
        if (line.number === 1 && line.text === "---") inFrontmatter = true;
        else if (inFrontmatter && line.text === "---") { inFrontmatter = false; continue; }
        if (inFrontmatter) continue;
        // A block quote is indented a step per level, with a rule down
        // its left edge, as in Obsidian; its > marks are hidden until the
        // cursor is on them.
        const q = QUOTE_LINE.exec(line.text);
        if (q) {
          const depth = (q[0].match(/>/g) ?? []).length;
          const bars = Array.from({ length: depth }, (_, i) =>
            `linear-gradient(var(--line), var(--line)) ${i * QUOTE_W}em 0 / 2px 100% no-repeat`);
          b.add(line.from, line.from, Decoration.line({
            class: "cm-quote-line",
            attributes: { style: `padding-left: ${depth * QUOTE_W}em; background: ${bars.join(", ")}` },
          }));
          const end = line.from + q[0].length;
          if (hidden.has("lists") && !heads.some((h) => h >= line.from && h <= end)) b.add(line.from, end, hideMark);
          continue;
        }
        const m = LIST_LINE.exec(line.text);
        if (!m) continue;
        const [whole, indent, marker] = m;
        const end = line.from + whole.length;
        const task = TASK.exec(line.text.slice(whole.length));
        const taskEnd = task ? end + task[0].length : end;
        const done = !!task && task[1] !== " ";
        const bullet = /[-*+]/.test(marker);
        const indentEm = listLevel(indent) * LEVEL_W + MARKER_W;
        b.add(line.from, line.from, Decoration.line({
          ...(done ? { class: "cm-task-done" } : {}),
          attributes: { style: `padding-left: ${indentEm}em; text-indent: -${MARKER_W}em` },
        }));
        // Show the marker (and box) as typed while the cursor is inside it.
        // A box takes its bullet with it, typed or drawn.
        if (heads.some((h) => h >= line.from && h < taskEnd)) continue;
        if (task && bullet) {
          if (hidden.has("boxes")) b.add(line.from, taskEnd, Decoration.replace({ widget: new TaskWidget(done) }));
          continue;
        }
        if (hidden.has("lists")) b.add(line.from, end, Decoration.replace({ widget: new BulletWidget(marker, bullet) }));
        if (task && hidden.has("boxes")) b.add(end, taskEnd, Decoration.replace({ widget: new TaskWidget(done) }));
      }
    }
    return b.finish();
  }
}, {
  decorations: (v) => v.decorations,
  // The drawn marker is one unit: arrows and backspace step over it whole.
  provide: (p) => EditorView.atomicRanges.of((view) => view.plugin(p)?.decorations ?? Decoration.none),
});

// A box that is typed out still ticks on a click, on its brackets or
// between them: a list is for ticking, however much Markdown shows.
const typedBox = Decoration.mark({ class: "cm-task-typed" });
const typedBoxes = ViewPlugin.fromClass(class {
  decorations: DecorationSet;
  constructor(view: EditorView) { this.decorations = this.build(view); }
  update(u: ViewUpdate) { if (redraw(u)) this.decorations = this.build(u.view); }
  build(view: EditorView): DecorationSet {
    if (hidden.has("boxes")) return Decoration.none;
    const b = new RangeSetBuilder<Decoration>();
    for (const { from, to } of view.visibleRanges) {
      for (let pos = from; pos <= to;) {
        const line = view.state.doc.lineAt(pos);
        pos = line.to + 1;
        const m = LIST_LINE.exec(line.text);
        if (!m || !TASK.test(line.text.slice(m[0].length))) continue;
        const at = line.from + m[0].length;
        b.add(at, at + 3, typedBox);
      }
    }
    return b.finish();
  }
}, {
  decorations: (v) => v.decorations,
  eventHandlers: {
    mousedown(e, view) {
      const box = e.target instanceof Element && e.target.closest(".cm-task-typed");
      if (!box || e.button !== 0 || e.shiftKey || e.altKey || e.metaKey || e.ctrlKey) return false;
      e.preventDefault();
      toggleTask(view, view.posAtDOM(box));
      return true;
    },
  },
});

// ── Collapsible headings ────────────────────────────────────────────────
//
// A chevron beside each heading folds its section -- everything up to the
// next heading of the same or a higher level -- as in Obsidian. The chevron
// shows on hover, and stays while the section is folded. The text is only
// hidden, never changed: a folded note saves exactly as an unfolded one.

const HEADING = /^#{1,6}[ \t]/;
const CHEVRON = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 6l6 6-6 6"/></svg>';

function sectionAt(state: EditorState, lineFrom: number) {
  const line = state.doc.lineAt(lineFrom);
  return HEADING.test(line.text) ? foldable(state, line.from, line.to) : null;
}

function foldedAt(state: EditorState, from: number): { from: number; to: number } | null {
  let hit: { from: number; to: number } | null = null;
  foldedRanges(state).between(from, from, (a, b) => { if (a === from) hit = { from: a, to: b }; });
  return hit;
}

function toggleSection(view: EditorView, lineFrom: number) {
  const range = sectionAt(view.state, lineFrom);
  if (!range) return;
  const folded = foldedAt(view.state, range.from);
  view.dispatch({ effects: folded ? unfoldEffect.of(folded) : foldEffect.of(range) });
}

class FoldToggle extends WidgetType {
  constructor(readonly folded: boolean) { super(); }
  eq(other: FoldToggle) { return other.folded === this.folded; }
  toDOM(view: EditorView) {
    const b = document.createElement("span");
    b.className = "cm-fold-toggle" + (this.folded ? " is-folded" : "");
    b.setAttribute("role", "button");
    b.setAttribute("aria-label", this.folded ? "Expand section" : "Collapse section");
    b.innerHTML = CHEVRON;
    b.addEventListener("mousedown", (e) => {
      e.preventDefault();
      toggleSection(view, view.state.doc.lineAt(view.posAtDOM(b)).from);
    });
    return b;
  }
  ignoreEvent() { return true; }
}

const headingFoldPlugin = ViewPlugin.fromClass(class {
  decorations: DecorationSet;
  constructor(view: EditorView) { this.decorations = this.build(view); }
  update(u: ViewUpdate) {
    if (u.docChanged || u.viewportChanged || foldedRanges(u.startState) !== foldedRanges(u.state))
      this.decorations = this.build(u.view);
  }
  build(view: EditorView): DecorationSet {
    const b = new RangeSetBuilder<Decoration>();
    for (const { from, to } of view.visibleRanges) {
      for (let pos = from; pos <= to;) {
        const line = view.state.doc.lineAt(pos);
        pos = line.to + 1;
        const range = HEADING.test(line.text) ? foldable(view.state, line.from, line.to) : null;
        if (!range) continue;
        b.add(line.from, line.from, Decoration.line({ class: "cm-heading-line" }));
        b.add(line.from, line.from, Decoration.widget({
          widget: new FoldToggle(!!foldedAt(view.state, range.from)), side: -1,
        }));
      }
    }
    return b.finish();
  }
}, { decorations: (v) => v.decorations });

// A folded section leaves nothing after its heading: the chevron beside
// the heading already shows it is folded, and unfolds it.
const folding = codeFolding({
  placeholderDOM() {
    const s = document.createElement("span");
    s.className = "cm-fold-placeholder";
    return s;
  },
});

/** Right-clicking a heading offers to fold it, or every heading, as
 *  Word does. Elsewhere the system's own menu (cut, copy, paste) stays. */
function headingMenu(onMenu: (items: TableMenuItem[], e: MouseEvent) => void): Extension {
  return EditorView.domEventHandlers({
    contextmenu(e, view) {
      const pos = view.posAtCoords({ x: e.clientX, y: e.clientY });
      if (pos == null) return false;
      const line = view.state.doc.lineAt(pos);
      if (!HEADING.test(line.text)) return false;
      e.preventDefault();
      const range = sectionAt(view.state, line.from);
      const items: TableMenuItem[] = [];
      if (range) {
        const folded = !!foldedAt(view.state, range.from);
        items.push({ label: folded ? "Expand Section" : "Collapse Section", run: () => toggleSection(view, line.from) }, "-");
      }
      items.push(
        { label: "Collapse All Headings", run: () => foldEveryHeading(view, true) },
        { label: "Expand All Headings", run: () => foldEveryHeading(view, false) },
      );
      onMenu(items, e);
      return true;
    },
  });
}

/** Typing a bracket, a quotation mark or a Markdown mark over a selection
 *  surrounds it instead of replacing it, as in Obsidian; the selection
 *  stays on the text, so a second mark (say * after *) can follow. */
const WRAP: Record<string, string> = {
  "(": ")", "[": "]", "{": "}", '"': '"', "'": "'", "“": "”", "‘": "’",
  "*": "*", "_": "_", "`": "`", "~": "~", "=": "=",
};
const wrapSelection = EditorView.inputHandler.of((view, _from, _to, text) => {
  const close = WRAP[text];
  if (!close || view.state.readOnly || view.state.selection.ranges.every((r) => r.empty)) return false;
  view.dispatch(view.state.changeByRange((r) => r.empty
    ? { changes: { from: r.from, insert: text }, range: EditorSelection.cursor(r.from + text.length) }
    : {
        changes: [{ from: r.from, insert: text }, { from: r.to, insert: close }],
        range: EditorSelection.range(r.anchor + text.length, r.head + text.length),
      }), { userEvent: "input.type", scrollIntoView: true });
  return true;
});

/** Fold or unfold every heading's section. */
function foldEveryHeading(view: EditorView, fold: boolean) {
  const effects = [];
  const { doc } = view.state;
  for (let n = 1; n <= doc.lines; n++) {
    const line = doc.line(n);
    if (!HEADING.test(line.text)) continue;
    const range = foldable(view.state, line.from, line.to);
    if (!range) continue;
    const folded = foldedAt(view.state, range.from);
    if (fold && !folded) effects.push(foldEffect.of(range));
    if (!fold && folded) effects.push(unfoldEffect.of(folded));
  }
  if (effects.length) view.dispatch({ effects });
}

// ── Enter: Folio's list continuation ────────────────────────────────────

function continueList(view: EditorView): boolean {
  const { state } = view;
  const sel = state.selection.main;
  if (!sel.empty) return false;               // replace the selection as usual
  const line = state.doc.lineAt(sel.head);
  const cont = listContinuation(line.text);
  if (!cont) {
    view.dispatch(state.replaceSelection("\n"), { scrollIntoView: true, userEvent: "input" });
    return true;
  }
  if (cont.exit) {
    // An empty item or quote line: remove the marker and leave the list
    // or quote, as the deck does.
    view.dispatch({ changes: { from: line.from, to: sel.head, insert: cont.keep },
                    selection: { anchor: line.from + cont.keep.length }, userEvent: "delete" });
    return true;
  }
  view.dispatch(state.replaceSelection("\n" + cont.prefix), { scrollIntoView: true, userEvent: "input" });
  return true;
}

/** Numbered lists keep counting 1, 2, 3 when an item is added, deleted,
 *  moved or pasted in -- part of the same edit, so one undo takes both. */
const renumberLists = EditorState.transactionFilter.of((tr) => {
  if (!tr.docChanged || tr.annotation(fromOtherPane)
      || !(tr.isUserEvent("input") || tr.isUserEvent("delete") || tr.isUserEvent("move"))) return tr;
  const doc = tr.newDoc;
  const touched = new Set<number>();
  tr.changes.iterChangedRanges((_fa, _ta, fb, tb) => {
    const a = doc.lineAt(fb).number, b = doc.lineAt(Math.min(tb, doc.length)).number;
    for (let n = Math.max(1, a - 1); n <= Math.min(doc.lines, b + 1); n++) touched.add(n - 1);
  });
  // Only what's near the change is read: a long note isn't rescanned.
  const lo = Math.min(...touched), hi = Math.max(...touched);
  const from = Math.max(0, lo - 400), to = Math.min(doc.lines - 1, hi + 400);
  const lines: string[] = [];
  for (let n = from; n <= to; n++) lines.push(doc.line(n + 1).text);
  const edits = renumberEdits(lines, [...touched].map((n) => n - from));
  if (!edits.length) return tr;
  const changes = edits.map((e) => {
    const line = doc.line(e.line + from + 1);
    return { from: line.from + e.from, to: line.from + e.to, insert: e.text };
  });
  return [tr, { changes, sequential: true }];
});

// ── The editor ───────────────────────────────────────────────────────────

// A change copied from another pane showing the same note. It is not
// copied back, and is not in this pane's undo history: each pane undoes
// only its own typing.
const fromOtherPane = Annotation.define<boolean>();
const remoteSpec = (changes: ChangeSet) => ({
  changes, annotations: [fromOtherPane.of(true), Transaction.addToHistory.of(false)],
});
/** Whether an update came from another pane rather than typing here. */
export const isFromOtherPane = (u: ViewUpdate) => u.transactions.some((tr) => tr.annotation(fromOtherPane));
/** A put-aside tab's state, with another pane's change applied. */
export const withChanges = (state: EditorState, changes: ChangeSet) => state.update(remoteSpec(changes)).state;

export type Editor = {
  view: EditorView;
  /** Apply a change made to the same note in another pane. */
  applyRemote(changes: ChangeSet): void;
  getText(): string;
  /** Load a note: replaces the text and clears undo history. */
  setText(text: string): void;
  /** Replace the text with newText, rewriting only the span that changed,
   *  as one undoable step; then put the cursor at cursor. */
  applyEdit(newText: string, cursor: number): void;
  insert(text: string): void;
  selection(): { from: number; to: number };
  select(from: number, to: number): void;
  focus(): void;
  goToLine(line: number): void;
  setMisspelled(words: string[]): void;
  /** Fold (true) or unfold every heading's section. */
  foldHeadings(fold: boolean): void;
  /** The whole editor state -- text, selection, undo history, folds --
   *  for a tab that is put aside, and putting one back. */
  saveState(): EditorState;
  restoreState(state: EditorState): void;
  /** A fresh state for text, for a tab not yet shown. */
  newState(text: string): EditorState;
  /** Insert an empty table at the cursor. */
  insertTable(): void;
  /** Redraw after setShownMarks. */
  refreshSyntax(): void;
  /** Bold or italic in a table cell being edited; false if none is. */
  formatInCell(kind: "bold" | "italic"): boolean;
};

export function createEditor(parent: HTMLElement, opts: {
  /** Called with the update, so the app can tell which pane changed and
   *  copy the change to another showing the same note. */
  onChange: (view: EditorView, u: ViewUpdate) => void;
  keys: { key: string; run: () => void }[];
  /** Show a table's, or a heading's, right-click menu. */
  onTableMenu: (items: TableMenuItem[], e: MouseEvent) => void;
  /** Find a note's image for the editor to draw. */
  resolveImage: ImageResolver;
  /** Open a link that was Cmd- or Ctrl-clicked. */
  onOpenLink: LinkOpener;
}): Editor {
  const extensions = () => [
    history(),
    drawSelection(),
    highlightActiveLine(),
    EditorView.lineWrapping,
    // GitHub's flavor, for ~~strikethrough~~, which pandoc reads too.
    markdown({ base: markdownLanguage }),
    links(opts.onOpenLink),
    tables(opts.onTableMenu),
    headingMenu(opts.onTableMenu),
    wrapSelection,
    pasteFormatted,
    renumberLists,
    syntaxHighlighting(markdownStyle),
    misspelledWords,
    spellingPlugin,
    footnotePlugin,
    holdWhilePressed,
    syntaxPlugin,
    Prec.highest(commentPlugin),
    Prec.highest(noteNumbers),
    imagePlugin(opts.resolveImage),
    marginRoom,
    listPlugin,
    typedBoxes,
    folding,
    headingFoldPlugin,
    // Highest: lang-markdown adds its own Enter (insertNewlineContinueMarkup)
    // at Prec.high, ahead of this, and it differs from the deck's rule.
    Prec.highest(keymap.of([{ key: "Enter", run: continueList }])),
    Prec.high(keymap.of([
      ...opts.keys.map((k) => ({ key: k.key, run: () => { k.run(); return true; }, preventDefault: true })),
    ])),
    // Ctrl+Up / Ctrl+Down: top and bottom of the note on Windows too, as
    // on the deck (a Mac's ⌘↑ / ⌘↓ already are).
    keymap.of([{ key: "Mod-ArrowUp", run: cursorDocStart, shift: selectDocStart },
      { key: "Mod-ArrowDown", run: cursorDocEnd, shift: selectDocEnd }]),
    // Not CodeMirror's own comment toggles: ⌘/ is Folio's Insert comment.
    keymap.of([...historyKeymap, ...defaultKeymap.filter((b) => b.key !== "Mod-/" && b.key !== "Alt-A"), ...foldKeymap,
      ...searchKeymap.filter((b) => b.key !== "Mod-f" && b.key !== "Mod-g")]),
    EditorView.contentAttributes.of({
      "aria-label": "Note", spellcheck: "false", autocorrect: "off",
      autocapitalize: "off", writingsuggestions: "false",
    }),
    EditorView.updateListener.of((u) => { if (u.docChanged) opts.onChange(u.view, u); }),
  ];
  const view = new EditorView({ parent, state: EditorState.create({ doc: "", extensions: extensions() }) });

  const ed: Editor = {
    view,
    applyRemote: (changes) => view.dispatch(remoteSpec(changes)),
    getText: () => view.state.doc.toString(),
    setText(text) {
      view.setState(EditorState.create({ doc: text, extensions: extensions() }));
    },
    applyEdit(newText, cursor) {
      const old = view.state.doc.toString();
      let a = 0;
      while (a < old.length && a < newText.length && old[a] === newText[a]) a++;
      let b = 0;
      while (b < old.length - a && b < newText.length - a &&
             old[old.length - 1 - b] === newText[newText.length - 1 - b]) b++;
      view.dispatch({
        changes: { from: a, to: old.length - b, insert: newText.slice(a, newText.length - b) },
        selection: { anchor: Math.min(cursor, newText.length) },
        scrollIntoView: true, userEvent: "input",
      });
      view.focus();
    },
    insert(text) {
      view.dispatch(view.state.replaceSelection(text), { scrollIntoView: true, userEvent: "input" });
      view.focus();
    },
    selection() {
      const s = view.state.selection.main;
      return { from: s.from, to: s.to };
    },
    select(from, to) {
      view.dispatch({ selection: { anchor: from, head: to }, scrollIntoView: true });
    },
    focus: () => view.focus(),
    goToLine(line) {
      const l = view.state.doc.line(Math.min(Math.max(1, line + 1), view.state.doc.lines));
      view.dispatch({ selection: { anchor: l.from }, effects: EditorView.scrollIntoView(l.from, { y: "start", yMargin: 60 }) });
      view.focus();
    },
    setMisspelled(words) {
      view.dispatch({ effects: setMisspelled.of(words) });
    },
    foldHeadings: (fold) => foldEveryHeading(view, fold),
    saveState: () => view.state,
    restoreState(state) {
      view.setState(state);
      // The setting may have changed while this tab was put aside.
      view.dispatch({ effects: redrawTables.of(null) });
    },
    newState: (text) => EditorState.create({ doc: text, extensions: extensions() }),
    insertTable: () => insertTable(view),
    refreshSyntax: () => view.dispatch({ effects: [refreshSyntax.of(null), redrawTables.of(null)] }),
    formatInCell,
  };
  return ed;
}
