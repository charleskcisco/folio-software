// Pasting formatted text: Word, Google Docs, Pages and web pages put HTML on
// the clipboard beside the plain text, and this turns it into Folio's
// Markdown. Headings, bold, italics, strikethrough, links, lists, quotes,
// tables, code, images and Word's footnotes carry over; fonts, colors, sizes
// and underlining, which Markdown can't say, don't.
//
// The HTML is parsed into a document that is never shown, so nothing in it
// runs or loads.
import { EditorView } from "@codemirror/view";
import { EditorSelection, type Extension, Prec } from "@codemirror/state";
import { syntaxTree } from "@codemirror/language";
import { copiedMarkdown } from "./copy";

type Marks = { b?: boolean; i?: boolean; x?: boolean; code?: boolean; href?: string };
/** A stretch of text in one style; raw is Markdown already. */
type Run = { text: string; raw?: boolean; brk?: boolean; m: Marks };
type Kind = "p" | "h" | "list" | "quote" | "table" | "code" | "hr";
type Block = { kind: Kind; md: string };

const SKIP = new Set(["SCRIPT", "STYLE", "META", "LINK", "TITLE", "HEAD", "TEMPLATE", "NOSCRIPT", "SVG", "MATH",
  "IFRAME", "OBJECT", "EMBED", "VIDEO", "AUDIO", "CANVAS", "BUTTON", "SELECT", "TEXTAREA", "COLGROUP"]);
const BLOCK = "p,div,h1,h2,h3,h4,h5,h6,ul,ol,li,blockquote,table,pre,hr,section,article,header,footer,main,aside,"
  + "nav,figure,figcaption,dl,dt,dd,address,details,summary,form,fieldset";
const isBlock = (el: Element) => el.matches(BLOCK);

const styleOf = (el: Element) => (el.getAttribute("style") ?? "").toLowerCase();
function css(el: Element, prop: string): string {
  const m = new RegExp(`(?:^|;)\\s*${prop}\\s*:\\s*([^;]+)`).exec(styleOf(el));
  return m ? m[1].trim() : "";
}
/** A CSS length in points; 0 for what isn't an absolute length. */
function points(v: string): number {
  const m = /^(-?[\d.]+)(pt|px|in|cm|mm)\b/.exec(v);
  if (!m) return 0;
  return Number(m[1]) * ({ pt: 1, px: 0.75, in: 72, cm: 28.35, mm: 2.835 } as Record<string, number>)[m[2]];
}

/** The style an element adds to the text inside it. A style outranks the tag:
 *  Google Docs wraps everything it copies in a <b> that isn't bold. */
function marksIn(el: Element, m: Marks): Marks {
  const out = { ...m };
  switch (el.tagName) {
    case "B": case "STRONG": out.b = true; break;
    case "I": case "EM": case "CITE": case "DFN": out.i = true; break;
    case "S": case "STRIKE": case "DEL": out.x = true; break;
    case "CODE": case "KBD": case "SAMP": case "TT": out.code = true; break;
  }
  const w = css(el, "font-weight");
  if (w) out.b = /^bold/.test(w) || Number(w) >= 600 || (/^(inherit|unset)/.test(w) && !!m.b);
  const s = css(el, "font-style");
  if (s) out.i = /^(italic|oblique)/.test(s) || (/^(inherit|unset)/.test(s) && !!m.i);
  if (/line-through/.test(css(el, "text-decoration(?:-line)?"))) out.x = true;
  return out;
}

function cleanUrl(href: string | null): string {
  let u = (href ?? "").trim();
  const g = /^https?:\/\/www\.google\.com\/url\?(?:.*&)?q=([^&]+)/.exec(u);
  if (g) { try { u = decodeURIComponent(g[1]); } catch { /* leave it as it was */ } }
  if (!/^(https?:|mailto:)/i.test(u)) return "";
  return u.replace(/\s/g, "%20").replace(/\(/g, "%28").replace(/\)/g, "%29").replace(/</g, "%3C").replace(/>/g, "%3E");
}

/** Keep characters Markdown would read as formatting as themselves. */
function escape(s: string): string {
  return s.replace(/[\\`*]/g, "\\$&")
    .replace(/_/g, (c, i: number) => /\w/.test(s[i - 1] ?? "") && /\w/.test(s[i + 1] ?? "") ? c : "\\_")
    .replace(/~~/g, "\\~~").replace(/\^\[/g, "\\^[").replace(/<(?=[a-z/!])/gi, "\\<");
}

const EMPH: ["b" | "i" | "x", string][] = [["b", "**"], ["i", "*"], ["x", "~~"]];

/** Styled runs as Markdown. Neighbors in the same style are joined (Word cuts
 *  a bold phrase into pieces), and a mark never opens or closes against a
 *  space, where Markdown would show it as an asterisk. */
function inline(runs: Run[], esc = escape): string {
  // Whitespace, collapsed as a browser does, in runs of its own.
  const parts: (Run & { ws?: boolean })[] = [];
  const last = () => parts[parts.length - 1];
  for (const r of runs) {
    if (r.brk) {
      if (last()?.ws) parts.pop();
      if (parts.length) parts.push({ text: "  \n", brk: true, ws: true, m: {} });
      continue;
    }
    if (r.raw) { parts.push(r); continue; }
    for (const t of r.text.replace(/[\u200b\u2060\ufeff\u00ad]/g, "").split(/([\s\u00a0]+)/)) {
      if (!t) continue;
      if (/^[\s\u00a0]/.test(t)) {
        if (parts.length && !last().ws) parts.push({ text: " ", ws: true, m: {} });
      } else parts.push({ text: t, m: r.m });
    }
  }
  while (last()?.ws) parts.pop();
  const both = (a: Marks, b: Marks): Marks => ({
    b: a.b && b.b, i: a.i && b.i, x: a.x && b.x, code: a.code && b.code,
    href: a.href === b.href ? a.href : undefined,
  });
  parts.forEach((p, i) => { if (p.ws) p.m = both(parts[i - 1].m, parts[i + 1].m); });

  const emphasis = (ps: Run[]): string => {
    let out = "";
    const open: number[] = [];
    const wants = (p: Run | undefined, k: number) => !!p && !p.m.code && !!p.m[EMPH[k][0]];
    const close = (p: Run | undefined) => {
      const from = open.findIndex((k) => !wants(p, k));
      if (from >= 0) while (open.length > from) out += EMPH[open.pop()!][1];
    };
    for (let i = 0; i < ps.length; i++) {
      const p = ps[i];
      close(p);
      // The one that lasts longest goes outermost.
      const lasts = (k: number) => { let j = i; while (wants(ps[j], k)) j++; return j; };
      for (const k of [0, 1, 2].filter((k) => wants(p, k) && !open.includes(k)).sort((a, b) => lasts(b) - lasts(a))) {
        open.push(k);
        out += EMPH[k][1];
      }
      if (p.m.code && !p.raw && !p.brk) {
        let t = p.text;
        while (ps[i + 1]?.m.code && !ps[i + 1].brk) t += ps[++i].text;
        out += t.includes("`") ? "`` " + t + " ``" : "`" + t + "`";
      } else out += p.raw || p.brk ? p.text : p.text === " " ? " " : esc(p.text);
    }
    close(undefined);
    return out;
  };
  // Join split words back together before escaping, so a_b stays a_b.
  const joined: Run[] = [];
  const same = (a: Marks, b: Marks) => !!a.b === !!b.b && !!a.i === !!b.i && !!a.x === !!b.x && !!a.code === !!b.code && a.href === b.href;
  for (const p of parts) {
    const l = joined[joined.length - 1];
    if (l && !l.raw && !l.brk && !p.raw && !p.brk && same(l.m, p.m)) l.text += p.text;
    else joined.push({ text: p.text, raw: p.raw, brk: p.brk, m: p.m });
  }
  let out = "";
  for (let i = 0; i < joined.length;) {
    const href = joined[i].m.href;
    let j = i + 1;
    while (j < joined.length && joined[j].m.href === href) j++;
    const group = joined.slice(i, j);
    if (!href) out += emphasis(group);
    else {
      const bare = group.map((g) => g.text).join("");
      out += bare === href || "mailto:" + bare === href ? `<${bare}>`
        : `[${group.some((g) => g.raw) ? emphasis(group) : emphasis(group).replace(/[[\]]/g, "\\$&")}](${href})`;
    }
    i = j;
  }
  return out;
}

/** One paste's worth of HTML, turned into blocks. */
class Converter {
  /** Whether there was any formatting, beyond paragraphs, to keep. */
  rich = false;
  private notes = new Map<string, Element>();
  private skip = new Set<Element>();

  constructor(private doc: Document) { this.findNotes(); }

  /** Footnotes and endnotes: Word (and Google's and LibreOffice's HTML) link
   *  the number in the text to the note at the end. Each goes back into the
   *  text as an inline footnote. */
  private findNotes() {
    const target = /^_?(ftn|edn|ftnt|fn|sdfootnote|sdendnote|footnote|endnote)[-_:]?\d+(sym)?$/i;
    for (const a of Array.from(this.doc.querySelectorAll("a[href*='#']"))) {
      const id = a.getAttribute("href")!.split("#").pop()!;
      if (!target.test(id) || this.notes.has(id)) continue;
      const at = Array.from(this.doc.querySelectorAll("[id],[name]"))
        .find((e) => e.id === id || e.getAttribute("name") === id);
      if (!at || at.contains(a)) continue;
      const own = at.matches("div,li,p") ? at : at.closest("div[id],li,p") ?? at;
      const body = own.contains(a) ? at.closest("p,li") : own;
      if (!body || body.contains(a)) continue;
      this.notes.set(id, body);
      this.skip.add(body);
    }
  }

  private noteText(id: string): string {
    const body = this.notes.get(id)!.cloneNode(true) as Element;
    // The number that leads back to the text.
    const back = Array.from(body.querySelectorAll("a[href*='#']"))
      .find((a) => /^[\s\u00a0]*\[?[\divxlc*†‡]*\]?[\s\u00a0↩︎^]*$/i.test(a.textContent ?? ""));
    back?.remove();
    const runs: Run[] = [];
    this.collect(body, {}, runs);
    // A lone ] would end the note early.
    return inline(runs).replace(/  \n/g, " ").trim();
  }

  /** The text under a node as styled runs, blocks and all, for places that
   *  hold one line: headings, table cells, notes. */
  private collect(node: Node, m: Marks, runs: Run[]) {
    for (const c of Array.from(node.childNodes)) this.run(c, m, runs);
  }

  private run(node: Node, m: Marks, runs: Run[]) {
    if (node.nodeType === Node.TEXT_NODE) {
      runs.push({ text: node.textContent ?? "", m });
      return;
    }
    if (!(node instanceof Element)) return;
    const el = node, tag = el.tagName.toUpperCase();
    if (SKIP.has(tag) || this.skip.has(el) || css(el, "display") === "none"
        || /mso-list\s*:\s*ignore/.test(styleOf(el))) return;
    if (tag === "BR") { runs.push({ text: "", brk: true, m }); return; }
    if (tag === "INPUT") return;
    if (tag === "IMG") {
      const src = cleanUrl(el.getAttribute("src"));
      if (/^http/i.test(src)) {
        this.rich = true;
        const alt = (el.getAttribute("alt") ?? "").replace(/\s+/g, " ").replace(/[[\]]/g, "").trim();
        runs.push({ text: `![${alt}](${src})`, raw: true, m: { href: undefined } });
      }
      return;
    }
    let inner = marksIn(el, m);
    if (tag === "A") {
      const href = el.getAttribute("href") ?? "", text = (el.textContent ?? "").trim();
      const id = href.includes("#") ? href.split("#").pop()! : "";
      if (this.notes.has(id)) {
        this.rich = true;
        runs.push({ text: `^[${this.noteText(id)}]`, raw: true, m: {} });
        return;
      }
      if (/^[¶#§]$/.test(text)) return;                       // a heading's own permalink
      if (id && el.closest("sup") && /^\[.{1,4}\]$/.test(text)) return;   // Wikipedia's [1]
      const url = cleanUrl(href);
      if (url && (text || el.querySelector("img"))) inner = { ...inner, href: url };
    }
    if (isBlock(el)) runs.push({ text: " ", m: {} });
    this.collect(el, inner, runs);
    if (isBlock(el)) runs.push({ text: " ", m: {} });
  }

  private text(runs: Run[], drop: "b" | "" = ""): string {
    if (drop) runs = runs.map((r) => ({ ...r, m: { ...r.m, b: false } }));
    if (runs.some((r) => (r.m.b || r.m.i || r.m.x || r.m.code || r.m.href) && r.text.trim())) this.rich = true;
    return inline(runs);
  }

  blocks(node: Node, m: Marks = {}): Block[] {
    const out: Block[] = [];
    let runs: Run[] = [];
    const flush = () => {
      const md = this.text(runs).replace(/^(#{1,6}\s|>)/, "\\$1");
      if (md) out.push({ kind: "p", md });
      runs = [];
    };
    const add = (b: Block[]) => { flush(); out.push(...b); };
    const kids = Array.from(node.childNodes);
    for (let i = 0; i < kids.length; i++) {
      const c = kids[i];
      if (!(c instanceof Element)) { this.run(c, m, runs); continue; }
      const tag = c.tagName.toUpperCase();
      if (SKIP.has(tag) || this.skip.has(c) || css(c, "display") === "none") continue;
      if (!isBlock(c) && !c.querySelector(BLOCK)) { this.run(c, m, runs); continue; }
      const level = /^H([1-6])$/.exec(tag)?.[1];
      if (level) {
        const h: Run[] = [];
        this.collect(c, marksIn(c, m), h);
        const md = this.text(h, "b").replace(/\s*\n/g, " ");
        if (md) { this.rich = true; add([{ kind: "h", md: "#".repeat(Number(level)) + " " + md }]); }
      } else if (this.wordItem(c)) {
        const items: Element[] = [];
        // Word writes a list as paragraphs, one after another.
        for (; i < kids.length; i++) {
          const k = kids[i];
          if (k instanceof Element && this.wordItem(k)) items.push(k);
          else if ((k.textContent ?? "").trim() || k instanceof Element) break;
        }
        i--;
        add([{ kind: "list", md: this.wordList(items, m) }]);
      } else if (tag === "UL" || tag === "OL") {
        const md = this.list(c, m);
        if (md) { this.rich = true; add([{ kind: "list", md }]); }
      } else if (tag === "TABLE") {
        add(this.table(c as HTMLTableElement, m));
      } else if (tag === "PRE") {
        const code = (c.textContent ?? "").replace(/\u00a0/g, " ").replace(/\n+$/, "");
        const fence = code.includes("```") ? "~~~~" : "```";
        if (code.trim()) { this.rich = true; add([{ kind: "code", md: `${fence}\n${code}\n${fence}` }]); }
      } else if (tag === "HR") {
        // Not the short rule Word draws above its footnotes.
        if (c.getAttribute("width") !== "33%") { this.rich = true; add([{ kind: "hr", md: "***" }]); }
      } else if (this.isQuote(c)) {
        const md = join(this.blocks(c, marksIn(c, m)));
        if (md) {
          this.rich = true;
          flush();
          const quoted = md.split("\n").map((l) => (l ? "> " + l : ">")).join("\n");
          const prev = out[out.length - 1];
          // Paragraph after indented paragraph is one quotation.
          if (prev?.kind === "quote" && tag !== "BLOCKQUOTE") prev.md += "\n>\n" + quoted;
          else out.push({ kind: "quote", md: quoted });
        }
      } else add(this.blocks(c, marksIn(c, m)));
    }
    flush();
    return out;
  }

  /** A quotation: the tag, Word's Quote styles, or a paragraph indented as a
   *  block quotation is. A hanging indent is a bibliography, not a quote. */
  private isQuote(el: Element): boolean {
    if (el.tagName === "BLOCKQUOTE") return true;
    if (el.tagName !== "P") return false;
    if (/\bMso(Intense)?Quote/.test(el.className)) return true;
    const margin = css(el, "margin-left") || (css(el, "margin").split(/\s+/)[3] ?? "");
    return points(margin) >= 28 && points(css(el, "text-indent")) >= 0 && !el.closest("li,td,th,blockquote");
  }

  private list(el: Element, m: Marks): string {
    const ordered = el.tagName === "OL";
    let n = Number(el.getAttribute("start") ?? 1) || 1;
    const items: string[] = [];
    for (const li of Array.from(el.children)) {
      if (SKIP.has(li.tagName)) continue;
      // Google Docs puts a nested list beside its item rather than in it.
      if (li.matches("ul,ol")) {
        const sub = this.list(li, m);
        if (sub) items.push(indent(sub));
        continue;
      }
      const box = li.querySelector(":scope > input[type=checkbox], :scope > p > input[type=checkbox], :scope > label > input[type=checkbox]");
      const checked = box ? box.hasAttribute("checked")
        : li.getAttribute("role") === "checkbox" ? li.getAttribute("aria-checked") === "true" : null;
      const parts = this.blocks(li, marksIn(li, m));
      if (!parts.length) continue;
      const mark = ordered ? `${n++}. ` : "- ";
      const task = checked === null ? "" : checked ? "[x] " : "[ ] ";
      let md = "";
      parts.forEach((p, k) => {
        if (!k) md = p.kind === "list" ? p.md : indent(p.md).trimStart();
        else md += (p.kind === "list" ? "\n" : "\n\n") + indent(p.md);
      });
      items.push(mark + task + md);
    }
    return items.join("\n");
  }

  private wordItem(el: Element): boolean {
    return el.tagName === "P" && /mso-list\s*:\s*(?!ignore|none|skip)/.test(styleOf(el));
  }

  private wordList(items: Element[], m: Marks): string {
    this.rich = true;
    const counts: number[] = [];
    const base = Math.min(...items.map((p) => Number(/level(\d+)/.exec(styleOf(p))?.[1] ?? 1)));
    let depth = -1;
    return items.map((p) => {
      const level = Number(/level(\d+)/.exec(styleOf(p))?.[1] ?? 1) - base;
      // No deeper than one below the item above, or it would read as code.
      depth = Math.min(level, depth + 1);
      const mark = (Array.from(p.querySelectorAll("[style]")).find((s) => /mso-list\s*:\s*ignore/.test(styleOf(s)))
        ?.textContent ?? "").replace(/[\s\u00a0]/g, "");
      counts.length = depth + 1;
      const ordered = /^\(?(\d+|[a-z]{1,5})[.)]$/i.test(mark);
      counts[depth] = counts[depth] ? counts[depth] + 1 : Number(/\d+/.exec(mark)?.[0] ?? 1);
      const runs: Run[] = [];
      this.collect(p, marksIn(p, m), runs);
      return " ".repeat(4 * depth) + (ordered ? `${counts[depth]}. ` : "- ") + this.text(runs).replace(/  \n/g, " ");
    }).join("\n");
  }

  private table(t: HTMLTableElement, m: Marks): Block[] {
    const rows = Array.from(t.rows).filter((r) => r.closest("table") === t);
    const cols = Math.max(0, ...rows.map((r) => Array.from(r.cells).reduce((n, c) => n + (c.colSpan || 1), 0)));
    // One column, or a table inside a table, is layout rather than a table.
    if (cols < 2 || t.querySelector("table"))
      return rows.flatMap((r) => Array.from(r.cells).flatMap((c) => this.blocks(c, marksIn(c, m))));
    this.rich = true;
    const lines = rows.map((r, i) => {
      const cells: string[] = [];
      for (const c of Array.from(r.cells)) {
        const runs: Run[] = [];
        this.collect(c, marksIn(c, m), runs);
        cells.push(this.text(runs, i ? "" : "b").replace(/\s*\n/g, " ").replace(/\|/g, "\\|"));
        for (let k = 1; k < (c.colSpan || 1); k++) cells.push("");
      }
      while (cells.length < cols) cells.push("");
      return cells;
    }).filter((r) => r.some(Boolean));
    if (!lines.length) return [];
    const width = Array.from({ length: cols }, (_, k) => Math.min(40, Math.max(3, ...lines.map((r) => r[k].length))));
    const line = (r: string[]) => "| " + r.map((c, k) => c.padEnd(width[k])).join(" | ") + " |";
    const md = [line(lines[0]), "| " + width.map((w) => "-".repeat(w)).join(" | ") + " |", ...lines.slice(1).map(line)];
    return [{ kind: "table", md: md.join("\n") }];
  }
}

const indent = (s: string) => s.split("\n").map((l) => (l ? "    " + l : l)).join("\n");
const join = (b: Block[]) => b.map((x) => x.md).join("\n\n");

/** Clipboard HTML as Markdown blocks, or null where the plain text beside it
 *  is the better paste: nothing formatted, or code from a code editor. */
export function htmlToBlocks(html: string, plain: string): Block[] | null {
  const doc = new DOMParser().parseFromString(html, "text/html");
  const tops = Array.from(doc.body.children);
  if (tops.length === 1 && (tops[0].matches("pre") || /^pre$/.test(css(tops[0], "white-space")))) return null;
  const conv = new Converter(doc);
  const blocks = conv.blocks(doc.body);
  if (!blocks.length) return null;
  if (!conv.rich) {
    // Paragraphs alone still gain the blank line Markdown needs between
    // them -- unless the text is Markdown already.
    if (blocks.length < 2 || /^\s*(#{1,6} |[-*+] |\d+[.)] |>|```|\|)|\*\*|\]\(/m.test(plain)) return null;
  }
  return blocks;
}

/** Paste formatted text as Markdown. ⌘⇧V / Ctrl+Shift+V, which offers the
 *  plain text alone, pastes that. */
export const pasteFormatted: Extension = Prec.high(EditorView.domEventHandlers({
  paste(e, view) {
    const data = e.clipboardData, { state } = view;
    if (!data || state.readOnly) return false;
    // Copied in Folio: the Markdown it was. A line copied with nothing
    // selected goes in above the cursor's line, as CodeMirror does it.
    const own = copiedMarkdown(data);
    if (own) {
      e.preventDefault();
      const line = own.line && state.selection.ranges.every((r) => r.empty);
      view.dispatch(line ? state.changeByRange((r) => {
        const at = state.doc.lineAt(r.from).from;
        return { changes: { from: at, insert: own.md }, range: EditorSelection.cursor(r.from + own.md.length) };
      }) : state.replaceSelection(own.md), { scrollIntoView: true, userEvent: "input.paste" });
      return true;
    }
    if (state.selection.ranges.length > 1) return false;
    const html = data.getData("text/html");
    if (!html || data.types.includes("vscode-editor-data")) return false;
    const { from: start, to } = state.selection.main;
    for (let n: { name: string; parent: any } | null = syntaxTree(state).resolveInner(start, -1); n; n = n.parent)
      if (/^(FencedCode|CodeBlock|InlineCode|CommentBlock|Comment)$/.test(n.name)) return false;
    const plain = data.getData("text/plain");
    let blocks: Block[] | null = null;
    try { blocks = htmlToBlocks(html, plain); } catch (err) { console.error("paste:", err); }
    if (!blocks) return false;

    const line = state.doc.lineAt(start), end = state.doc.lineAt(to);
    const before = line.text.slice(0, start - line.from), after = end.text.slice(to - end.from);
    const first = blocks[0].kind, lastKind = blocks[blocks.length - 1].kind;
    let text = join(blocks), from = start;
    if (blocks.length === 1 && first === "p") {
      // A phrase: keep the spaces it was copied with.
      if (/^[ \u00a0]/.test(plain) && !/(^|\s)$/.test(before)) text = " " + text;
      if (/[ \u00a0]$/.test(plain) && !/^\s/.test(after)) text += " ";
    } else {
      const isItem = (s: string) => /^\s*([-*+]|\d+[.)])\s/.test(s);
      const quote = /^\s*(?:>[ \t]?)+/.exec(before)?.[0] ?? "";
      const lead = before.slice(quote.length);
      const emptyItem = /^(\s*)(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s*)?$/.exec(lead);
      if (first === "list" && emptyItem) {
        // Onto a bullet with nothing after it: the pasted list's bullet
        // takes its place.
        from = line.from + quote.length;
        text = text.split("\n").map((l) => emptyItem[1] + l).join("\n");
      } else if (first !== "p") {
        // Markdown wants a blank line above all but a paragraph.
        const above = line.number > 1 ? state.doc.line(line.number - 1).text : "";
        if (lead.trim()) text = "\n\n" + text;
        else if (above.trim() && !quote && !(first === "list" && isItem(above))) text = "\n" + text;
      }
      const below = end.number < state.doc.lines ? state.doc.line(end.number + 1).text : "";
      if (after.trim()) { if (lastKind !== "p") text += "\n\n"; }
      else if (lastKind !== "p" && below.trim() && !quote && !(lastKind === "list" && isItem(below))) text += "\n";
      if (quote) text = text.split("\n").map((l, i) => (i ? (l ? quote + l : quote.trimEnd()) : l)).join("\n");
    }
    e.preventDefault();
    view.dispatch({
      changes: { from, to, insert: text }, selection: { anchor: from + text.length },
      scrollIntoView: true, userEvent: "input.paste",
    });
    return true;
  },
}));
