// Opening a link from a note: Cmd-click on a Mac, Ctrl-click elsewhere. A
// plain click edits it, as anywhere else in the text.

import { syntaxTree } from "@codemirror/language";
import { type EditorState, type Extension, Prec } from "@codemirror/state";
import { EditorView } from "@codemirror/view";

const isMac = navigator.platform.toUpperCase().includes("MAC");

/** Called with a link's address as it is written in the note. */
export type LinkOpener = (address: string) => void;
let opener: LinkOpener = () => {};
export function openLink(address: string) { opener(address); }

/** Whether a mouse or key event has the key that opens links held. */
export function opensLinks(e: MouseEvent | KeyboardEvent): boolean {
  return isMac ? e.metaKey && !e.ctrlKey : e.ctrlKey && !e.altKey;
}

/** An address as a browser or mail app takes it, or null when it is
 *  neither a web page nor an email address (a file, a heading, a typo). */
export function webAddress(written: string): string | null {
  const s = written.trim().replace(/^<(.*)>$/, "$1").replace(/\\([!-/:-@[-`{-~])/g, "$1").replace(/&amp;/g, "&");
  const full = /^www\./i.test(s) ? `https://${s}` : /^[^\s@:/]+@[^\s@/]+\.[^\s@/]+$/.test(s) ? `mailto:${s}` : s;
  return /^(https?:\/\/[^/\s]|mailto:[^\s])/i.test(full) && URL.canParse(full) ? full : null;
}

/** The address of the link at pos: [words](address), <address> or a bare
 *  one. Null for an image, a citation or plain brackets. */
export function linkAt(state: EditorState, pos: number): string | null {
  for (const side of [1, -1] as const) {
    for (let n = syntaxTree(state).resolveInner(pos, side).node; ; n = n.parent) {
      const holder = n.name === "URL" ? n.parent?.name : "";
      if (n.name === "URL" && !/^(Link|Image|Autolink|LinkReference)$/.test(holder ?? "")) {
        return state.doc.sliceString(n.from, n.to);
      }
      if (n.name === "Link" || n.name === "Autolink") {
        const url = n.getChild("URL");
        if (url) return state.doc.sliceString(url.from, url.to);
      }
      if (!n.parent) break;
    }
  }
  return null;
}

function linkUnder(view: EditorView, e: MouseEvent): string | null {
  // The space beside a line's text is the line itself, and counts as its
  // nearest character: a click there is not on the link.
  const on = e.target as HTMLElement;
  if (on === view.contentDOM || on.classList.contains("cm-line") || !view.contentDOM.contains(on)) return null;
  const pos = view.posAtCoords({ x: e.clientX, y: e.clientY });
  return pos === null ? null : linkAt(view.state, pos);
}

/** The pointing hand over a link while the key is held. */
function point(view: EditorView, over: boolean) {
  if (over) view.dom.dataset.overLink = "";
  else delete view.dom.dataset.overLink;
}

export function links(open: LinkOpener): Extension {
  opener = open;
  let last: MouseEvent | null = null;
  return Prec.highest(EditorView.domEventHandlers({
    mousedown(e, view) {
      if (e.button !== 0 || e.shiftKey || !opensLinks(e)) return false;
      const address = linkUnder(view, e);
      if (address === null) return false;
      e.preventDefault();
      point(view, false);
      openLink(address);
      return true;
    },
    mousemove(e, view) { last = e; point(view, opensLinks(e) && linkUnder(view, e) !== null); return false; },
    mouseleave(_e, view) { last = null; point(view, false); return false; },
    keydown(e, view) { if (last && opensLinks(e)) point(view, linkUnder(view, last) !== null); return false; },
    keyup(e, view) { if (!opensLinks(e)) point(view, false); return false; },
    blur(_e, view) { point(view, false); return false; },
  }));
}
