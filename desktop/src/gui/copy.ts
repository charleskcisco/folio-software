// Copying formatted text: what is copied from a note pastes as headings,
// bold, lists and tables into Word, Google Docs or an email, and as clean
// text, with no Markdown marks, where only plain text goes. Comments, which
// exports leave out, are left out here too. Pasted back into Folio it is
// the Markdown it was. Copy as Markdown copies the text as typed.
import { markdownLanguage } from "@codemirror/lang-markdown";
import { type EditorState, type Extension, Prec } from "@codemirror/state";
import { EditorView } from "@codemirror/view";
import { footnoteRanges } from "./footnotes";
import { isMac } from "./keys";
import { webAddress } from "./links";

type Node = ReturnType<typeof markdownLanguage.parser.parse>["topNode"];
/** The same words twice: as HTML, and as plain text. */
type Out = { h: string; t: string };
/** A stretch of the note that isn't the parser's to read: a footnote, a
 *  comment. note is a footnote's own Markdown. */
type Atom = { from: number; to: number; note?: { key: string; md: string } };

const COMMENT = /<!--[\s\S]*?-->/g;
const WIKI_IMAGE = /!\[\[[^\]\n]+\]\]/g;
const DASHES = /(?<!-)-{2,3}(?!-)/g;
const FRONTMATTER = /^---[ \t]*\n(?:[\s\S]*?\n)?(?:---|\.\.\.)[ \t]*(?:\n|$)/;
const BLOCKS = /^(Paragraph|ATXHeading\d|SetextHeading\d|BulletList|OrderedList|Blockquote|FencedCode|CodeBlock|HorizontalRule|Table|HTMLBlock|Task|LinkReference|CommentBlock|ProcessingInstructionBlock)$/;
// Stands in for a footnote while the text is parsed: punctuation, as the ^
// and ] it replaces are, so the bold or italics beside it read the same.
const HOLD = "\u2020";
const BREAK = "\u0001";

const esc = (s: string) => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
const both = (s: string): Out => ({ h: esc(s), t: s });
const cat = (parts: Out[], sep: Out = { h: "", t: "" }): Out =>
  ({ h: parts.map((p) => p.h).join(sep.h), t: parts.map((p) => p.t).join(sep.t) });
const raised = (n: number) => String(n).replace(/\d/g, (d) => "⁰¹²³⁴⁵⁶⁷⁸⁹"[+d]);
const indent = (s: string, by: string) => s.replace(/\n(?=[^\n])/g, "\n" + by);

function decodeEntity(s: string): string {
  return new DOMParser().parseFromString(s, "text/html").body.textContent || s;
}

/** Numbers footnotes in the order they are met, across a whole copy. */
class Notes {
  list: { key: string; md: string }[] = [];
  number(note: { key: string; md: string }): number {
    const i = this.list.findIndex((n) => n.key === note.key);
    return i >= 0 ? i + 1 : this.list.push(note);
  }
}

class Renderer {
  private atoms: Atom[] = [];
  private src: string;
  private refs = new Map<string, string>();
  private top: Node;

  constructor(private doc: string, private from: number, private to: number, private notes: Notes | null) {
    // Footnotes and comments written out as an example, in code, stay.
    const code: [number, number][] = [];
    markdownLanguage.parser.parse(doc).iterate({ enter: (n) => {
      if (/^(FencedCode|CodeBlock|InlineCode)$/.test(n.name)) { code.push([n.from, n.to]); return false; }
    } });
    const free = (a: number, b: number) => !code.some(([x, y]) => a < y && b > x)
      && !this.atoms.some((o) => a < o.to && b > o.from);
    let src = doc;
    const hold = (a: number, b: number, fill: string) => {
      src = src.slice(0, a) + src.slice(a, b).replace(fill === " " ? /[^\n]/g : /[\s\S]/g, fill) + src.slice(b);
    };
    for (const m of doc.matchAll(COMMENT)) {
      const a = m.index!, b = a + m[0].length;
      if (!free(a, b)) continue;
      this.atoms.push({ from: a, to: b });
      // Alone on its lines it goes, lines and all.
      const alone = /(^|\n)[ \t]*$/.test(doc.slice(0, a)) && /^[ \t]*(\n|$)/.test(doc.slice(b));
      hold(a, b, alone ? " " : HOLD);
    }
    for (const m of doc.matchAll(WIKI_IMAGE)) {
      const a = m.index!, b = a + m[0].length;
      if (free(a, b)) { this.atoms.push({ from: a, to: b }); hold(a, b, HOLD); }
    }
    if (notes) {
      const found: { from: number; to: number; delim: boolean }[] = [];
      footnoteRanges(src, 0, found);
      const defs = new Map<string, string>(), cites: { from: number; to: number; key: string }[] = [];
      for (let i = 0; i < found.length; i++) {
        const f = found[i], text = src.slice(f.from, f.to);
        if (f.delim) {
          if (text !== "^[") continue;
          let end = i + 1;
          while (!found[end].delim) end++;
          const to = found[end].to;
          if (free(f.from, to)) this.atoms.push({ from: f.from, to, note: { key: `at ${f.from}`, md: doc.slice(f.to, to - 1) } });
          i = end;
        } else if (text.endsWith(":") && /(^|\n) {0,3}$/.test(src.slice(0, f.from))) {
          // A definition runs on over indented lines and the blanks between.
          const body = /^[^\n]*(?:\n(?:[ \t]*\n)*(?: {4}|\t)[^\n]*|\n(?![ \t]*(?:\n|$)|\[\^|[-*+>#] |\d+[.)] )[^\n]+)*/.exec(src.slice(f.to))![0];
          if (!free(f.from, f.to)) continue;
          defs.set(text.slice(2, -2), doc.slice(f.to, f.to + body.length).replace(/\n(?: {4}|\t)/g, "\n").trim());
          this.atoms.push({ from: f.from, to: f.to + body.length });
          hold(f.from, f.to + body.length, " ");
        } else cites.push({ from: f.from, to: text.endsWith(":") ? f.to - 1 : f.to, key: text.replace(/^\[\^|\]:?$/g, "") });
      }
      for (const c of cites) {
        const md = defs.get(c.key);
        if (md !== undefined && free(c.from, c.to)) this.atoms.push({ from: c.from, to: c.to, note: { key: c.key, md } });
      }
      for (const a of this.atoms) if (a.note) hold(a.from, a.to, HOLD);
    }
    this.atoms.sort((a, b) => a.from - b.from);
    this.src = src;
    this.top = markdownLanguage.parser.parse(src).topNode;
    this.top.tree?.iterate({ enter: (n) => {
      if (n.name !== "LinkReference") return;
      const label = n.node.getChild("LinkLabel"), url = n.node.getChild("URL");
      if (label && url) this.refs.set(this.label(label), src.slice(url.from, url.to));
      return false;
    } });
  }

  private label(n: Node) { return this.src.slice(n.from + 1, n.to - 1).toLowerCase().replace(/\s+/g, " ").trim(); }
  private hits(n: { from: number; to: number }) { return n.from < this.to && n.to > this.from; }

  /** The footnote the whole selection is inside, if it is in one. */
  static noteAround(doc: string, from: number, to: number): { md: string; from: number } | null {
    const found: { from: number; to: number; delim: boolean }[] = [];
    footnoteRanges(doc, 0, found);
    for (const f of found)
      if (!f.delim && f.from <= from && f.to >= to && doc.slice(f.from - 2, f.from) === "^[")
        return { md: doc.slice(f.from, f.to), from: f.from };
    return null;
  }

  // ── Within a line ──────────────────────────────────────────────────────

  /** Plain text between marks, with the footnotes standing in it. */
  private text(a: number, b: number): Out {
    a = Math.max(a, this.from); b = Math.min(b, this.to);
    const out: Out[] = [];
    const plain = (x: number, y: number) => {
      if (y > x) out.push(both(this.src.slice(x, y).replace(DASHES, (d) => (d.length === 3 ? "\u2014" : "\u2013"))));
    };
    let at = a;
    for (const o of this.atoms) {
      if (o.to <= at || o.from >= b) continue;
      plain(at, o.from);
      // A footnote's number once, where the note starts.
      if (o.note && this.notes && o.from >= at) {
        const n = this.notes.number(o.note);
        out.push({ h: `<sup>${n}</sup>`, t: raised(n) });
      }
      at = Math.max(at, o.to);
    }
    if (a < b) plain(at, b);
    return cat(out);
  }

  /** What is inside a node, its marks aside. */
  private inside(n: Node, a = n.from, b = n.to): Out {
    const out: Out[] = [];
    let at = a;
    for (let c = n.firstChild; c; c = c.nextSibling) {
      if (c.to <= a || c.from >= b) continue;
      out.push(this.text(at, c.from));
      if (this.hits(c)) out.push(this.span(c));
      at = c.to;
    }
    out.push(this.text(at, b));
    return cat(out);
  }

  private wrap(n: Node, tag: string): Out {
    const o = this.inside(n);
    // Spaces at the edge of a clipped selection stay outside the tag.
    return o.h.trim() ? { h: `<${tag}>${o.h}</${tag}>`, t: o.t } : o;
  }

  private link(words: Out, written: string | null): Out {
    const url = written === null ? null : webAddress(written);
    if (!url || !words.h.trim()) return words;
    const shown = words.t.trim(), bare = url.replace(/^(https?:\/\/|mailto:)/i, "").replace(/\/$/, "");
    const same = [url, bare, written!.trim()].includes(shown);
    return { h: `<a href="${esc(url)}">${words.h}</a>`, t: same ? words.t : `${words.t} (${url.replace(/^mailto:/i, "")})` };
  }

  private span(n: Node): Out {
    const raw = () => this.src.slice(n.from, n.to);
    switch (n.name) {
      case "Emphasis": return this.wrap(n, "em");
      case "StrongEmphasis": return this.wrap(n, "strong");
      case "Strikethrough": return this.wrap(n, "s");
      case "Subscript": return this.wrap(n, "sub");
      case "Superscript": return this.wrap(n, "sup");
      case "InlineCode": {
        const marks = n.getChildren("CodeMark");
        const a = Math.max(marks[0].to, this.from), b = Math.min(marks[marks.length - 1].from, this.to);
        const o = both(this.src.slice(a, Math.max(a, b)));
        return o.h ? { h: `<code>${o.h}</code>`, t: o.t } : o;
      }
      case "Escape": return both(raw().slice(1));
      case "Entity": return both(decodeEntity(raw()));
      case "HardBreak": return both(BREAK);
      case "HTMLTag": return both(/^<br\b/i.test(raw()) ? BREAK : "");
      case "Autolink": case "URL": {
        const url = n.name === "URL" ? n : n.getChild("URL");
        if (!url) return both("");
        return this.link(both(this.src.slice(Math.max(url.from, this.from), Math.min(url.to, this.to))), this.src.slice(url.from, url.to));
      }
      case "Link": {
        const marks = n.getChildren("LinkMark"), url = n.getChild("URL"), label = n.getChild("LinkLabel");
        if (marks.length < 2) return this.inside(n);
        const words = () => this.inside(n, marks[0].to, marks[1].from);
        if (url) return this.link(words(), this.src.slice(url.from, url.to));
        const to = this.refs.get(label ? this.label(label)
          : this.src.slice(marks[0].to, marks[1].from).toLowerCase().replace(/\s+/g, " ").trim());
        if (to) return this.link(words(), to);
        // A citation, or plain brackets: as typed.
        return cat([this.text(n.from, marks[0].to), words(), this.text(marks[1].from, n.to)]);
      }
      case "Image": {
        const marks = n.getChildren("LinkMark"), url = n.getChild("URL");
        const alt = marks.length > 1 ? this.src.slice(marks[0].to, marks[1].from) : "";
        const src = url && webAddress(this.src.slice(url.from, url.to));
        // A picture beside the note can't go along: its description does.
        return src && /^https?:/i.test(src) ? { h: `<img src="${esc(src)}" alt="${esc(alt)}">`, t: alt } : both(alt);
      }
      case "EmphasisMark": case "StrikethroughMark": case "CodeMark": case "SubscriptMark": case "SuperscriptMark":
      case "HeaderMark": case "QuoteMark": case "TaskMarker": case "Comment": case "ProcessingInstruction":
        return both("");
    }
    return n.firstChild ? this.inside(n) : this.text(n.from, n.to);
  }

  /** A paragraph's worth: single line breaks are spaces, as in an export. */
  private line(o: Out): Out {
    const tidy = (s: string, br: string) => s.replace(/[ \t]*\n[ \t]*/g, " ").replace(/ {2,}/g, " ")
      .replace(/ *\u0001 */g, br);
    return { h: tidy(o.h, "<br>").trim(), t: tidy(o.t, "\n").trim() };
  }

  // ── Blocks ─────────────────────────────────────────────────────────────

  private blocks(parent: Node): Out[] {
    const out: Out[] = [];
    for (let n = parent.firstChild; n; n = n.nextSibling) if (BLOCKS.test(n.name) && this.hits(n)) out.push(...this.block(n));
    return out.filter((o) => o.h);
  }

  private block(n: Node): Out[] {
    const heading = /^(?:ATX|Setext)Heading(\d)$/.exec(n.name);
    if (heading) {
      const o = this.line(this.inside(n));
      const plain = (s: string) => s.replace(/\s*\{(?:-|[.#][^{}]*)\}$/, "");
      return o.h ? [{ h: `<h${heading[1]}>${plain(o.h)}</h${heading[1]}>`, t: plain(o.t) }] : [];
    }
    switch (n.name) {
      case "Paragraph": case "Task": {
        const o = this.line(this.inside(n));
        return o.h ? [{ h: `<p>${o.h}</p>`, t: o.t }] : [];
      }
      case "Blockquote": {
        const o = cat(this.blocks(n), { h: "", t: "\n\n" });
        return o.h ? [{ h: `<blockquote>${o.h}</blockquote>`, t: o.t }] : [];
      }
      case "BulletList": case "OrderedList": return this.list(n);
      case "HorizontalRule": return [{ h: "<hr>", t: "* * *" }];
      case "FencedCode": case "CodeBlock": {
        const code = n.getChildren("CodeText").filter((c) => this.hits(c))
          .map((c) => this.doc.slice(Math.max(c.from, this.from), Math.min(c.to, this.to))).join("").replace(/\n$/, "");
        return code.trim() ? [{ h: `<pre><code>${esc(code)}</code></pre>`, t: code }] : [];
      }
      case "Table": return this.table(n);
    }
    return [];
  }

  private list(n: Node): Out[] {
    const ordered = n.name === "OrderedList", out: Out[] = [];
    const items = n.getChildren("ListItem");
    const start = ordered ? parseInt(this.src.slice(items[0].from), 10) || 1 : 0;
    let open: { num: number; items: Out[] } | null = null;
    const close = () => {
      if (!open) return;
      const o = cat(open.items, { h: "", t: "\n" });
      out.push({ h: ordered ? `<ol${open.num !== 1 ? ` start="${open.num}"` : ""}>${o.h}</ol>` : `<ul>${o.h}</ul>`, t: o.t });
      open = null;
    };
    items.forEach((item, i) => {
      if (!this.hits(item)) return;
      const parts: Node[] = [];
      for (let c = item.firstChild; c; c = c.nextSibling) if (BLOCKS.test(c.name)) parts.push(c);
      // The selection starts below this item's own words, in a list under
      // it: that list comes along, and this item doesn't.
      if (parts.length && !this.hits(parts[0])) {
        close();
        out.push(...parts.filter((p) => this.hits(p)).flatMap((p) => this.block(p)));
        return;
      }
      const num = start + i, mark = ordered ? `${num}. ` : "\u2022 ";
      let body: Out = both("");
      parts.filter((p) => this.hits(p)).forEach((p, k) => {
        const isList = /List$/.test(p.name);
        if (!k && /^(Paragraph|Task)$/.test(p.name)) {
          const box = p.name === "Task" && p.getChild("TaskMarker");
          const o = this.line(this.inside(p));
          body = box ? cat([both(/x/i.test(this.src.slice(box.from, box.to)) ? "\u2611 " : "\u2610 "), o]) : o;
          return;
        }
        const o = cat(this.block(p), { h: "", t: "\n\n" });
        if (o.h) body = { h: body.h + o.h, t: body.t + (k ? (isList ? "\n" : "\n\n") : "") + o.t };
      });
      open ??= { num, items: [] };
      open.items.push({ h: `<li>${body.h}</li>`, t: mark + indent(body.t, "    ") });
    });
    close();
    return out;
  }

  private table(n: Node): Out[] {
    const align: string[] = [], rows: { head: boolean; cells: Out[] }[] = [];
    const split = (row: Node): [number, number][] => {
      const cuts = row.getChildren("TableDelimiter"), cells: [number, number][] = [];
      let at = row.from;
      for (const c of cuts) { cells.push([at, c.from]); at = c.to; }
      cells.push([at, row.to]);
      if (cuts.length && !this.src.slice(...cells[0]).trim()) cells.shift();
      if (cuts.length && cells.length && !this.src.slice(...cells[cells.length - 1]).trim()) cells.pop();
      return cells;
    };
    for (let r = n.firstChild; r; r = r.nextSibling) {
      if (r.name === "TableDelimiter") {
        for (const c of this.src.slice(r.from, r.to).replace(/^\s*\||\|\s*$/g, "").split("|"))
          align.push(/^\s*:-+:\s*$/.test(c) ? "center" : /-:\s*$/.test(c) ? "right" : "");
      } else if (this.hits(r)) rows.push({ head: r.name === "TableHeader", cells: split(r).map(([a, b]) => this.line(this.inside(r!, a, b))) });
    }
    if (!rows.length) return [];
    const cols = Math.max(align.length, ...rows.map((r) => r.cells.length));
    const h = rows.map(({ head, cells }) => "<tr>" + Array.from({ length: cols }, (_, k) => {
      const tag = head ? "th" : "td", side = align[k] || (head ? "left" : "");
      return `<${tag} style="border:1px solid #999;padding:4px 8px${side ? `;text-align:${side}` : ""}">${cells[k]?.h ?? ""}</${tag}>`;
    }).join("") + "</tr>").join("");
    return [{ h: `<table style="border-collapse:collapse"><tbody>${h}</tbody></table>`,
      t: rows.map((r) => r.cells.map((c) => c.t.replace(/\n/g, " ")).join("\t")).join("\n") }];
  }

  /** The one line of text the selection is part of, when it doesn't take in
   *  the mark that makes it a heading, a list item or a quotation. */
  private phrase(): Node | null {
    let n = this.top;
    const a = this.from + /^\s*/.exec(this.doc.slice(this.from, this.to))![0].length;
    const b = this.to - /\s*$/.exec(this.doc.slice(this.from, this.to))![0].length;
    for (;;) {
      let next: Node | null = null;
      for (let c = n.firstChild; c; c = c.nextSibling) if (c.from <= a && c.to >= b) next = c;
      if (!next) return null;
      n = next;
      if (/^(Paragraph|Task)$/.test(n.name)) return n;
      if (/^(ATX|Setext)Heading/.test(n.name)) {
        // All of a heading's words are the heading: its # may be hidden.
        const mark = n.getChild("HeaderMark");
        const start = mark && mark.from === n.from ? mark.to : n.from;
        return a <= start + 1 && b >= n.to ? null : n;
      }
      if (/^(ListItem|Blockquote)$/.test(n.name) && a <= n.from) return null;
      if (!/^(BulletList|OrderedList|ListItem|Blockquote)$/.test(n.name)) return null;
    }
  }

  /** The selection, and whether it is only a phrase within a line. */
  render(): Out & { phrase: boolean } {
    const within = this.phrase();
    if (within) {
      const o = this.inside(within), lead = /^\s/.test(o.t) ? " " : "", tail = /\s$/.test(o.t) ? " " : "";
      const l = this.line(o);
      return { h: lead + l.h + tail, t: lead + l.t + tail, phrase: true };
    }
    const o = cat(this.blocks(this.top), { h: "\n", t: "\n\n" });
    return { ...o, phrase: false };
  }
}

/** What from..to of a note copies as. html is null for words with nothing
 *  formatted about them, which take on the look of where they are pasted.
 *  Null where only the text as typed will do: a note's details, or part of
 *  a comment. */
export function copyRange(doc: string, from: number, to: number): { html: string | null; text: string } | null {
  const fm = FRONTMATTER.exec(doc)?.[0].length ?? 0;
  if (to <= fm) return null;
  doc = doc.slice(fm); from = Math.max(0, from - fm); to -= fm;
  for (const m of doc.matchAll(COMMENT)) if (m.index! <= from && m.index! + m[0].length >= to) return null;
  const notes = new Notes();
  const inNote = Renderer.noteAround(doc, from, to);
  const o = inNote ? new Renderer(inNote.md, from - inNote.from, to - inNote.from, null).render()
    : new Renderer(doc, from, to, notes).render();
  if (!o.t.trim() && !o.h.trim()) return null;
  let { h, t } = o;
  if (notes.list.length) {
    const ends = notes.list.map((n, i) => {
      const r = new Renderer(n.md, 0, n.md.length, null).render();
      const num = `<sup>${i + 1}</sup> `;
      return { h: r.phrase ? `<p>${num}${r.h.trim()}</p>` : r.h.replace(/^(<p>)?/, (p) => (p || "<p>") + num), t: `${raised(i + 1)} ${r.t.trim()}` };
    });
    const end = cat(ends, { h: "", t: "\n" });
    h = `${o.phrase ? `<p>${h.trim()}</p>` : h}<hr>${end.h}`;
    t = `${t.trimEnd()}\n\n${end.t}`;
  }
  if (o.phrase && h === esc(t)) return { html: null, text: t };
  // Letters past ASCII as entities: some programs guess the encoding wrong.
  const safe = h.replace(/[^\x00-\x7f]/gu, (c) => `&#${c.codePointAt(0)};`);
  return { html: `<meta charset="utf-8">${safe}`, text: t };
}

// ── The clipboard ────────────────────────────────────────────────────────

/** Folio's own flavor, which other programs don't see: the Markdown, and
 *  whether it is a whole line copied with nothing selected. */
const OWN = "application/x-folio-markdown";
export function copiedMarkdown(data: DataTransfer | null): { md: string; line: boolean } | null {
  const own = data?.getData(OWN);
  if (!own) return null;
  try {
    const o = JSON.parse(own);
    return typeof o.md === "string" ? { md: o.md, line: !!o.line } : null;
  } catch { return null; }
}

function selected(state: EditorState): { from: number; to: number; line: boolean } | null {
  if (state.selection.ranges.length > 1) return null;
  const r = state.selection.main;
  if (!r.empty) return { from: r.from, to: r.to, line: false };
  const line = state.doc.lineAt(r.head);
  return { from: line.from, to: Math.min(state.doc.length, line.to + 1), line: true };
}

let asTyped = false;
function put(e: ClipboardEvent, view: EditorView): boolean {
  const data = e.clipboardData, { state } = view, r = selected(state);
  if (!data || !r) return false;
  // Focus elsewhere in the editor: a table cell copies by itself.
  if ((e.target as Element | null)?.closest?.("[contenteditable]") !== view.contentDOM) return false;
  const doc = state.doc.toString();
  let md = doc.slice(r.from, r.to);
  if (r.line && !md.endsWith("\n")) md += "\n";
  if (r.line && !md.trim()) return false;
  let out: ReturnType<typeof copyRange> = null;
  if (!asTyped) try { out = copyRange(doc, r.from, r.to); } catch (err) { console.error("copy:", err); }
  e.preventDefault();
  data.clearData();
  data.setData("text/plain", out?.text ?? md);
  if (out?.html) data.setData("text/html", out.html);
  data.setData(OWN, JSON.stringify({ md, line: r.line }));
  // On a Mac the app then puts the HTML back as written: see copied_html.
  if (out?.html && isMac && "__TAURI_INTERNALS__" in window) {
    const { html, text } = out;
    setTimeout(() => import("@tauri-apps/api/core").then((t) => t.invoke("copied_html", { html, text })).catch(() => {}));
  }
  if (e.type === "cut" && !state.readOnly)
    view.dispatch({ changes: { from: r.from, to: r.to }, scrollIntoView: true, userEvent: "delete.cut" });
  return true;
}

export const copyFormatted: Extension = Prec.high(EditorView.domEventHandlers({ copy: put, cut: put }));

/** Copy the selection as the Markdown itself; false when there is none. */
export function copyAsMarkdown(view: EditorView): boolean {
  if (view.state.selection.main.empty) return false;
  view.focus();
  asTyped = true;
  try { document.execCommand("copy"); } finally { asTyped = false; }
  return true;
}
