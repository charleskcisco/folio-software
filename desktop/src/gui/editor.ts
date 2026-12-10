// The writing surface: CodeMirror 6, set up as Folio's editor.
//
// Markdown is styled but not hidden -- the deck shows the syntax, so the
// desktop shows it too, only dimmed. Enter continues lists by Folio's own
// rules (rules.ts, checked against the core), misspelled words are
// underlined from the core's spell check, and every programmatic change
// goes through CodeMirror's transactions, so undo covers it.
import { EditorState, Prec, RangeSetBuilder, StateEffect, StateField } from "@codemirror/state";
import {
  Decoration, DecorationSet, EditorView, ViewPlugin, ViewUpdate, keymap, drawSelection,
  highlightActiveLine,
} from "@codemirror/view";
import { defaultKeymap, history, historyKeymap } from "@codemirror/commands";
import { HighlightStyle, syntaxHighlighting } from "@codemirror/language";
import { markdown } from "@codemirror/lang-markdown";
import { highlightSelectionMatches, searchKeymap } from "@codemirror/search";
import { tags as t } from "@lezer/highlight";
import { listContinuation } from "./rules";

const markdownStyle = HighlightStyle.define([
  { tag: t.heading1, fontSize: "1.45em", fontWeight: "600", lineHeight: "1.3" },
  { tag: t.heading2, fontSize: "1.25em", fontWeight: "600" },
  { tag: t.heading3, fontSize: "1.1em", fontWeight: "600" },
  { tag: [t.heading4, t.heading5, t.heading6], fontWeight: "600" },
  { tag: t.strong, fontWeight: "700" },
  { tag: t.emphasis, fontStyle: "italic" },
  { tag: t.strikethrough, textDecoration: "line-through" },
  { tag: [t.link, t.url], color: "var(--accent)" },
  { tag: t.monospace, fontFamily: "ui-monospace, Menlo, Consolas, monospace", fontSize: "0.88em" },
  { tag: t.quote, color: "var(--muted)", fontStyle: "italic" },
  // The syntax itself: #, *, >, list markers, link brackets.
  { tag: [t.processingInstruction, t.meta, t.punctuation, t.labelName], color: "var(--muted)" },
  { tag: t.list, color: "var(--fg)" },
]);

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
    for (const { from, to } of view.visibleRanges) {
      const text = view.state.doc.sliceString(from, to);
      for (const m of text.matchAll(WORD)) {
        const w = m[0].replace(/^['’]+|['’]+$/g, "");
        if (words.has(w.toLowerCase())) {
          const start = from + m.index! + m[0].indexOf(w);
          b.add(start, start + w.length, underline);
        }
      }
    }
    return b.finish();
  }
}, { decorations: (v) => v.decorations });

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
    // An empty item: remove the marker and leave the list, as the deck does.
    view.dispatch({ changes: { from: line.from, to: sel.head }, userEvent: "delete" });
    return true;
  }
  view.dispatch(state.replaceSelection("\n" + cont.prefix), { scrollIntoView: true, userEvent: "input" });
  return true;
}

// ── The editor ───────────────────────────────────────────────────────────

export type Editor = {
  view: EditorView;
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
};

export function createEditor(parent: HTMLElement, opts: {
  onChange: () => void;
  keys: { key: string; run: () => void }[];
}): Editor {
  const extensions = () => [
    history(),
    drawSelection(),
    highlightActiveLine(),
    highlightSelectionMatches(),
    EditorView.lineWrapping,
    markdown(),
    syntaxHighlighting(markdownStyle),
    misspelledWords,
    spellingPlugin,
    Prec.high(keymap.of([
      { key: "Enter", run: continueList },
      ...opts.keys.map((k) => ({ key: k.key, run: () => { k.run(); return true; }, preventDefault: true })),
    ])),
    keymap.of([...historyKeymap, ...defaultKeymap, ...searchKeymap.filter((b) => b.key !== "Mod-f")]),
    EditorView.contentAttributes.of({
      "aria-label": "Note", spellcheck: "false", autocorrect: "off",
      autocapitalize: "off", writingsuggestions: "false",
    }),
    EditorView.updateListener.of((u) => { if (u.docChanged) opts.onChange(); }),
  ];
  const view = new EditorView({ parent, state: EditorState.create({ doc: "", extensions: extensions() }) });

  const ed: Editor = {
    view,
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
  };
  return ed;
}
