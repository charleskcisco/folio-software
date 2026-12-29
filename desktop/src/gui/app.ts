// Folio's desktop interface: the terminal app's counterpart in the language
// of a desktop app. Everything that reads or writes notes, history or
// exports is done by Folio's core through `folio --serve` (service.ts), so
// this and the deck behave identically; this file only draws and asks.
import { invoke } from "@tauri-apps/api/core";
import avatarUrl from "../assets/charles.jpg";
import { version as appVersion } from "../../package.json";
import { Service, ServiceError, CHANGED_ON_DISK } from "./service";
import { createEditor, isFromOtherPane, setShownMarks, withChanges, MARK_PARTS, type MarkPart, type Editor } from "./editor";
import type { EditorView, ViewUpdate } from "@codemirror/view";
import type { TableMenuItem } from "./table";
import { rank } from "./rules";
import { bindable, comboFromEvent, formatCombo, RESERVED } from "./keys";
import { webAddress } from "./links";
import type { EditorState } from "@codemirror/state";
import { applyFont, availableFonts, DEFAULT_FONT, FONTS, installed, stackFor } from "./fonts";
import "./gui.css";

type Note = { path: string; name: string; modified: number; pinned: boolean; title?: string };
type Fields = Record<string, string>;

const isMac = navigator.platform.toUpperCase().includes("MAC");
const MOD = isMac ? "⌘" : "Ctrl+";
/** Windows: Folio draws its own window buttons (no system title bar). */
const WIN_FRAME = (!isMac && navigator.platform.toUpperCase().startsWith("WIN")
  && "__TAURI_INTERNALS__" in window)
  || (!("__TAURI_INTERNALS__" in window) && new URLSearchParams(location.search).get("frame") === "win");
const svc = new Service();

// ── State ────────────────────────────────────────────────────────────────

const S = {
  markdownRef: "",
  notes: [] as Note[],                    // the sidebar's list: filtered while searching
  allNotes: [] as Note[],                 // every note, whatever the search
  folders: [] as string[],                // every folder worth showing, empty ones too
  query: "",
  view: "empty" as "empty" | "editor",
  detailsOpen: false,
  detailsMode: "form" as "form" | "yaml",
  autosaveSecs: 30,
  frontmatterProps: [] as string[],
  scheme: "dark" as Scheme,
  font: "",                               // "" is De Gruyter Serif
  lineWidth: "medium" as LineWidth,
  spellLang: "",
  spellUnderline: true,
  pdfEngine: "typst",
  vault: "",
  tools: {} as Record<string, boolean>,
  keys: {} as Record<string, string>,   // command id -> combination ("" = none)
  citations: false,                       // off until turned on in Settings
  bibFile: "",                            // a chosen .bib; "" searches the directory
  vaultFromEnv: false,
  exportFont: "",                         // "" is De Gruyter Serif
  sidebarLabel: "name" as "name" | "title",
  sidebarFolders: true,
  footnoteStyle: "inline" as "inline" | "reference",
  markdownLevel: "minimal" as MarkdownLevel,
  /** What Mixed shows. Kept while another level is chosen. */
  markdownShown: ["headings"] as MarkPart[],
  updateCheck: true,
};

type Doc = {
  path: string;
  name: string;
  fm: string;          // the frontmatter block exactly as in the file, or ""
  mtime: string;       // st_mtime_ns as last read or written, as a string
  saved: string;       // the text as last read or written
  conflict: boolean;   // changed on disk since; autosave paused
  saving: boolean;
};
let doc: Doc | null = null;     // the active tab's note

// Tabs: each holds a note and, while it is not the one shown, its whole
// editor state -- text, cursor, undo history, folds. The shown tab's state
// lives in the editor itself (state: null). A tab is saved when it is put
// aside, so only the shown one can have unsaved typing.
// back/fwd: the notes this tab showed before and after the one it shows,
// as in a browser tab (most recent last in back, next first in fwd).
// A tab holds a note -- or, a "tool" tab, the export preview, spelling or
// version history of one. A tool tab borrows a tab's place and looks but
// never holds a note itself: opening a note while it's in front opens a
// new tab beside it. Its state is always null (there's no editor in it).
type ToolKind = "preview" | "spell" | "history";
const TOOL_NAME: Record<ToolKind, string> = { preview: "Export preview", spell: "Spell check", history: "Version history" };
const TOOL_SHORT: Record<ToolKind, string> = { preview: "Preview", spell: "Spell check", history: "History" };
const TOOL_ICON: Record<ToolKind, "file" | "check" | "clock"> = { preview: "file", spell: "check", history: "clock" };
const TOOL_MARK = "\u0000";        // a remembered tool tab: "\0kind\0path"
type PreviewState = { shown: string | null; busy: boolean; timer: number; urls: string[] };
type Tab = {
  doc: Doc; state: EditorState | null; scroll: number; back?: string[]; fwd?: string[];
  tool?: ToolKind; view?: HTMLElement; sel?: number; pv?: PreviewState; spellTimer?: number;
};
type Pane = {
  root: HTMLElement; head: HTMLElement; $tabs: HTMLElement; $tool: HTMLElement;
  $editorWrap: HTMLElement; $details: HTMLElement; editor: Editor;
  tabs: Tab[]; active: number;
};
let panes: Pane[] = [];
let cur!: Pane;                      // the focused pane
let splitDir: "row" | "column" = "row";
let splitRatio = 0.5;
// This window's name: "main" for the first, then one per window opened.
let windowLabel = "main";

// The frontmatter block, as folio_core.parse_yaml_frontmatter finds it.
const FM = /^---\n[\s\S]*?\n---\n?/;

function split(text: string): { fm: string; body: string } {
  const m = FM.exec(text);
  return m ? { fm: m[0], body: text.slice(m[0].length) } : { fm: "", body: text };
}

// ── DOM helpers ──────────────────────────────────────────────────────────

function el<K extends keyof HTMLElementTagNameMap>(
  tag: K, props: Record<string, any> = {}, ...children: (Node | string | null | undefined | false)[]
): HTMLElementTagNameMap[K] {
  const node = document.createElement(tag);
  // Fields here hold searches, file names, keys and the like, not prose:
  // the Mac's autocorrect would turn "bup" into "but" as focus leaves the
  // field, so it and its spelling marks stay off unless a field asks.
  if (tag === "input" || tag === "textarea") {
    node.setAttribute("autocorrect", "off");
    node.setAttribute("autocapitalize", "off");
    node.setAttribute("autocomplete", "off");
    node.setAttribute("spellcheck", "false");
  }
  for (const [k, v] of Object.entries(props)) {
    if (v === undefined || v === null || v === false) continue;
    if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2).toLowerCase(), v);
    else if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k in node && typeof v !== "string") (node as any)[k] = v;
    else node.setAttribute(k, String(v));
  }
  for (const c of children) if (c) node.append(c);
  return node;
}

const ICON = {
  plus: '<path d="M12 5v14M5 12h14"/>',
  folderPlus: '<path d="M3 7.5A2.5 2.5 0 0 1 5.5 5H9l2 2.5h7.5A2.5 2.5 0 0 1 21 10v6.5a2.5 2.5 0 0 1-2.5 2.5h-13A2.5 2.5 0 0 1 3 16.5z"/><path d="M12 10.5v5M9.5 13h5"/>',
  gear: '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/>',
  sidebar: '<rect x="3" y="4" width="18" height="16" rx="2.5"/><path d="M9 4v16"/>',
  search: '<circle cx="11" cy="11" r="7"/><path d="M20 20l-3.5-3.5"/>',
  file: '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/>',
  trash: '<path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13"/>',
  chevron: '<path d="M9 6l6 6-6 6"/>',
  close: '<path d="M6 6l12 12M18 6L6 18"/>',
  check: '<path d="M5 12l5 5L20 7"/>',
  clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
  list: '<path d="M8 6h12M8 12h12M8 18h12M4 6h.01M4 12h.01M4 18h.01"/>',
  terminal: '<path d="M5 7l5 5-5 5M12 18h7"/>',
  compose: '<path d="M12 4H6a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-6"/><path d="M17.5 3.5a2.1 2.1 0 0 1 3 3L12 15l-4 1 1-4z"/>',
};
function icon(name: keyof typeof ICON, size = 16): SVGElement {
  const wrap = document.createElement("span");
  wrap.innerHTML = `<svg aria-hidden="true" width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${ICON[name]}</svg>`;
  return wrap.firstChild as SVGElement;
}

// ── Window buttons (Windows) ─────────────────────────────────────────────
// With no system title bar, the first row's far end carries minimize,
// maximize and close, drawn like Windows' own. They sit wherever the
// toolbar's end is: the toolbar, or the right-hand (or top) pane's head.

/** Windows 11 (platform version 13 or later), which has snap layouts. */
let win11 = false;
if (WIN_FRAME) {
  (navigator as unknown as { userAgentData?: { getHighEntropyValues(h: string[]): Promise<{ platformVersion?: string }> } })
    .userAgentData?.getHighEntropyValues(["platformVersion"])
    .then((v) => { win11 = parseInt(v.platformVersion ?? "0", 10) >= 13; }).catch(() => {});
}

const WIN_GLYPH = {
  min: '<path d="M0 5.5h10"/>',
  max: '<rect x="0.5" y="0.5" width="9" height="9"/>',
  restore: '<rect x="0.5" y="2.5" width="7" height="7"/><path d="M2.5 2.5v-2h7v7h-2"/>',
  close: '<path d="M0.5 0.5l9 9M9.5 0.5l-9 9"/>',
};

function winGlyph(name: keyof typeof WIN_GLYPH): SVGElement {
  const wrap = document.createElement("span");
  wrap.innerHTML = `<svg aria-hidden="true" viewBox="0 0 10 10" fill="none" stroke="currentColor" stroke-width="1">${WIN_GLYPH[name]}</svg>`;
  return wrap.firstChild as SVGElement;
}

function windowControls(): HTMLElement {
  const win = async () => (await import("@tauri-apps/api/window")).getCurrentWindow();
  const max = el("button", { class: "win-btn", "aria-label": "Maximize", title: "Maximize",
    onClick: async () => (await win()).toggleMaximize() }, winGlyph("max"));
  const showState = async () => {
    const zoomed = await (await win()).isMaximized().catch(() => false);
    max.replaceChildren(winGlyph(zoomed ? "restore" : "max"));
    max.title = zoomed ? "Restore" : "Maximize";
    max.setAttribute("aria-label", max.title);
  };
  win().then((w) => { w.onResized(() => { showState(); }); showState(); }).catch(() => {});
  // Windows 11 opens its snap layouts menu when the pointer rests on a
  // maximize button; it can't see this one, so Folio asks for the menu.
  let rest = 0;
  max.addEventListener("mouseenter", () => {
    if (!win11) return;
    rest = window.setTimeout(async () => {
      const { invoke } = await import("@tauri-apps/api/core");
      invoke("snap_layouts").catch(() => {});
    }, 600);
  });
  for (const ev of ["mouseleave", "mousedown"]) max.addEventListener(ev, () => clearTimeout(rest));
  return el("div", { class: "win-controls" },
    el("button", { class: "win-btn", "aria-label": "Minimize", title: "Minimize",
      onClick: async () => (await win()).minimize() }, winGlyph("min")),
    max,
    el("button", { class: "win-btn close", "aria-label": "Close", title: "Close", onClick: closeWindow },
      winGlyph("close")));
}

// ── Toasts ───────────────────────────────────────────────────────────────

let toastTimer = 0;
function toast(message: string, ms = 3500) {
  const t = document.getElementById("toast")!;
  t.textContent = message;
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => (t.hidden = true), ms);
}
function fail(e: unknown) {
  toast(e instanceof Error ? e.message : String(e), 6000);
}

// ── Dates, as a desktop app shows them ──────────────────────────────────

function shortDate(epochSecs: number): string {
  const d = new Date(epochSecs * 1000);
  const now = new Date();
  if (d.toDateString() === now.toDateString())
    return d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  const opts: Intl.DateTimeFormatOptions = { month: "short", day: "numeric" };
  if (d.getFullYear() !== now.getFullYear()) opts.year = "numeric";
  return d.toLocaleDateString([], opts);
}

// ── Layout ───────────────────────────────────────────────────────────────

let $list: HTMLElement, $search: HTMLInputElement, $crumb: HTMLElement, $main: HTMLElement,
  $panes: HTMLElement, $divider: HTMLElement, $tabSlot: HTMLElement,
  $toolbar: HTMLElement, $toolbarEnd: HTMLElement, $settingsBtn: HTMLElement,
  $status: HTMLElement, $banner: HTMLElement,
  $findBar: HTMLElement;

function buildLayout() {
  document.body.innerHTML = "";
  document.body.className = WIN_FRAME ? "gui win-frame" : isMac ? "gui mac" : "gui";
  $search = el("input", {
    type: "search", placeholder: "Search notes", "aria-label": "Search notes",
    onInput: () => { S.query = $search.value; refreshList(); },
    onKeydown: (e: KeyboardEvent) => {
      if (e.key === "ArrowDown") { e.preventDefault(); ($list.querySelector("button.row") as HTMLElement)?.focus(); }
      if (e.key === "Enter") { e.preventDefault(); ($list.querySelector("button.row") as HTMLElement)?.click(); }
    },
  });
  $list = el("nav", { class: "list", "aria-label": "Notes",
    onKeydown: (e: KeyboardEvent) => {
      if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
      const rows = [...$list.querySelectorAll<HTMLElement>("button.row")];
      const i = rows.indexOf(document.activeElement as HTMLElement);
      const next = rows[Math.max(0, Math.min(rows.length - 1, i + (e.key === "ArrowDown" ? 1 : -1)))];
      if (next) { e.preventDefault(); next.focus(); }
    } });
  // The first row sits over the sidebar's top rather than inside it, so
  // that folded on a Mac it can stay wider than the strip, holding the
  // window buttons and the button to unfold it, as Obsidian does.
  const brand = el("div", { class: "brand", "data-tauri-drag-region": "" },
    el("span", { class: "wordmark", text: "Folio", "data-tauri-drag-region": "" }),
    el("span", { class: "brand-btns" }, sidebarButton("brand-toggle")));
  const sidebar = el("aside", { class: "sidebar", id: "sidebar" },
    el("div", { class: "brand-space", "data-tauri-drag-region": "" }),
    el("label", { class: "search" }, icon("search", 15), $search),
    $list,
    el("div", { class: "foot" },
      el("button", { class: "foot-btn", onClick: showExports, title: "Exports" }, icon("file"), el("span", { class: "label", text: "Exports" })),
      el("button", { class: "foot-btn", onClick: showTrash, title: "Trash" }, icon("trash"), el("span", { class: "label", text: "Trash" })),
      $settingsBtn = el("button", { class: "foot-btn", onClick: openSettings, title: `Settings (${MOD},)` },
        icon("gear"), el("span", { class: "label", text: "Settings" }),
        el("span", { class: "update-dot", "aria-label": "Update available", hidden: true }))),
    sidebarResizer(),
  );
  $crumb = el("div", { class: "crumb", "data-tauri-drag-region": "" });
  $tabSlot = el("div", { class: "tab-slot" });
  $toolbarEnd = el("div", { class: "toolbar-end" }, arrangeButton(),
    el("button", { class: "icon-btn plain toolbar-cmd", "aria-label": "Commands",
      title: `Commands (${MOD}P)`, onClick: openPalette }, icon("terminal")),
    ...(WIN_FRAME ? [windowControls()] : []));
  $toolbar = el("header", { class: "toolbar", "data-tauri-drag-region": "" },
    $tabSlot, $crumb, $toolbarEnd);
  const toolbar = $toolbar;
  $banner = el("div", { class: "banner", hidden: true });
  $findBar = el("div", { class: "findbar", hidden: true });
  panes = [makePane()];
  cur = panes[0];
  $panes = el("div", { class: "panes" }, cur.root);
  $divider = paneDivider();
  $tabSlot.append(cur.$tabs);
  // With no note open: the two ways in, each with its key.
  const pill = (ic: keyof typeof ICON, label: string, key: string, run: () => void) =>
    el("button", { class: "empty-pill", onClick: run }, icon(ic, 18),
      el("span", { class: "label", text: label }), el("kbd", { text: formatCombo(key) }));
  const empty = el("div", { class: "empty" },
    pill("compose", "New note", "Mod+N", newNote),
    pill("search", "Open a note", "Mod+O", () => quickOpen("here")));
  $status = el("footer", { class: "status" });
  $main = el("main", { class: "main" }, toolbar, $banner, $findBar,
    el("div", { class: "body-row" }, $panes, empty), $status);
  document.body.append(sidebar, $main, brand,
    el("div", { id: "overlay", hidden: true }),
    el("div", { id: "toast", role: "status", hidden: true }));
}

/** The sidebar's show/hide button, at the right of its first row. Its tooltip names the key, read on
 *  hover so a key changed in Settings shows. */
function sidebarButton(extra: string): HTMLElement {
  const label = () => document.body.classList.contains("no-sidebar") ? "Show the sidebar" : "Hide the sidebar";
  return el("button", { class: `icon-btn plain ${extra}`, "aria-label": "Show or hide the sidebar",
    onClick: () => toggleSidebar(),
    onMouseenter: (e: MouseEvent) => {
      const k = keyFor("sidebar");
      (e.currentTarget as HTMLElement).title = k ? `${label()} (${formatCombo(k)})` : label();
    } }, icon("sidebar"));
}

// The sidebar hides as in Finder and Notes: ⌃⌘S on a Mac, Ctrl+\ elsewhere,
// unless Settings > Hotkeys changes it. Remembered between launches.
// While the sidebar slides, each open note's column takes its final
// width at once and keeps it, so its text rewraps once, as the slide
// starts, rather than on every frame or with a jump as it ends. Folding,
// the column is wider than its side for a moment; the side clips it.
let unfreezeTimer = 0;
function toggleSidebar(show?: boolean) {
  const body = document.body;
  const hidden = show === undefined ? !body.classList.contains("no-sidebar") : !show;
  const pages = body.classList.contains("animate") && hidden !== body.classList.contains("no-sidebar")
    ? [...document.querySelectorAll<HTMLElement>(".pane .page")].filter((p) => p.offsetParent) : [];
  if (pages.length) {
    pages.forEach((p) => { p.style.width = ""; });
    body.classList.remove("animate");
    body.classList.toggle("no-sidebar", hidden);
    const after = pages.map((p) => p.offsetWidth);
    body.classList.toggle("no-sidebar", !hidden);
    void body.offsetWidth;
    body.classList.add("animate");
    pages.forEach((p, i) => { p.style.width = `${after[i]}px`; });
    body.classList.add("sliding");
    clearTimeout(unfreezeTimer);
    unfreezeTimer = window.setTimeout(() => {
      pages.forEach((p) => { p.style.width = ""; });
      body.classList.remove("sliding");
    }, 260);
  }
  body.classList.toggle("no-sidebar", hidden);
  localStorage.setItem("folio.sidebar", hidden ? "hidden" : "shown");
}

// Drag the sidebar's right edge to resize it; double-click to reset.
const SIDEBAR_W = { min: 210, max: 480, normal: 260 };
function setSidebarWidth(w: number) {
  const width = Math.round(Math.min(SIDEBAR_W.max, Math.max(SIDEBAR_W.min, w)));
  document.body.style.setProperty("--sidebar-w", `${width}px`);
  localStorage.setItem("folio.sidebarWidth", String(width));
}
function sidebarResizer(): HTMLElement {
  const handle = el("div", { class: "resizer", role: "separator", "aria-orientation": "vertical",
    "aria-label": "Resize the sidebar", title: "Drag to resize; double-click to reset" });
  handle.addEventListener("pointerdown", (e: PointerEvent) => {
    e.preventDefault();
    handle.setPointerCapture(e.pointerId);
    document.body.classList.add("resizing");
    const left = document.getElementById("sidebar")!.getBoundingClientRect().left;
    const move = (ev: PointerEvent) => setSidebarWidth(ev.clientX - left);
    const up = () => {
      handle.removeEventListener("pointermove", move);
      document.body.classList.remove("resizing");
    };
    handle.addEventListener("pointermove", move);
    handle.addEventListener("pointerup", up, { once: true });
    handle.addEventListener("lostpointercapture", up, { once: true });
  });
  handle.addEventListener("dblclick", () => setSidebarWidth(SIDEBAR_W.normal));
  return handle;
}

function setView(view: typeof S.view) {
  S.view = view;
  $panes.hidden = view !== "editor";
  ($main.querySelector(".empty") as HTMLElement).hidden = view !== "empty";
  placeChrome();
  renderStatus();
  renderCrumb();
}

/** With two documents on show, the toolbar's row would hold nothing but
 *  its buttons: they move into the panes' own tab rows instead -- the
 *  sidebar button to the first, Arrange and Commands to the top right --
 *  and the toolbar goes. */
function placeChrome() {
  if (!$toolbar) return;
  const inPanes = panes.length > 1 && S.view === "editor";
  $toolbar.hidden = inPanes;
  if (inPanes) {
    (splitDir === "row" ? panes[1] : panes[0]).head.append($toolbarEnd);
  } else {
    $toolbar.append($toolbarEnd);
  }
}

// ── Theme ────────────────────────────────────────────────────────────────

// "light" is the sepia scheme the deck calls light, shown here as Warm;
// "white" is the desktop's plain white one, shown as Light.
type Scheme = "dark" | "white" | "light" | "green" | "amber";
const SCHEMES: [Scheme, string][] = [["dark", "Dark"], ["white", "Light"], ["light", "Warm"], ["green", "Green"], ["amber", "Amber"]];

/** One of the deck's color schemes; anything unknown is dark, as there. */
function applyTheme(scheme: string | null) {
  S.scheme = SCHEMES.some(([s]) => s === scheme) ? scheme as Scheme : "dark";
  document.documentElement.dataset.theme = S.scheme;
  const bg = getComputedStyle(document.documentElement).getPropertyValue("--side").trim();
  invoke("set_window_background", { color: bg }).catch(() => {});
}

// ── Notes list ───────────────────────────────────────────────────────────

async function refreshList() {
  const query = S.query;
  const titles = S.sidebarLabel === "title";
  const [all, notes, folders] = await Promise.all([
    svc.call<Note[]>("notes.list", { query: "", titles }),
    query ? svc.call<Note[]>("notes.list", { query, titles }) : null,
    S.sidebarFolders ? svc.call<string[]>("folders.list").catch(() => S.folders) : S.folders,
  ]);
  if (query !== S.query) return;          // a newer search has started
  S.allNotes = all;
  S.folders = folders;
  S.notes = notes ?? all;
  renderList();
}

// Folders start open; the ones collapsed in the sidebar are kept across
// launches.
const closedFolders = new Set<string>(JSON.parse(localStorage.getItem("folio.folders.closed") ?? "[]"));
function setFolderOpen(folder: string, open: boolean) {
  if (open) closedFolders.delete(folder); else closedFolders.add(folder);
  localStorage.setItem("folio.folders.closed", JSON.stringify([...closedFolders]));
}
/** Open every folder above a note, so the note in front is in sight. */
function revealInFolders(name: string) {
  const parts = name.split("/");
  for (let i = 1; i < parts.length; i++) setFolderOpen(parts.slice(0, i).join("/"), true);
}

type FolderNode = { folders: Map<string, FolderNode>; notes: Note[] };
function folderTree(notes: Note[], folders: string[] = []): FolderNode {
  const root: FolderNode = { folders: new Map(), notes: [] };
  // Every folder, so an empty one shows too.
  for (const f of folders) {
    let node = root;
    for (const p of f.split("/")) {
      if (!node.folders.has(p)) node.folders.set(p, { folders: new Map(), notes: [] });
      node = node.folders.get(p)!;
    }
  }
  for (const n of notes) {
    const parts = n.name.split("/");
    let node = root;
    for (const p of parts.slice(0, -1)) {
      if (!node.folders.has(p)) node.folders.set(p, { folders: new Map(), notes: [] });
      node = node.folders.get(p)!;
    }
    node.notes.push(n);
  }
  return root;
}
const countNotes = (f: FolderNode): number =>
  f.notes.length + [...f.folders.values()].reduce((a, c) => a + countNotes(c), 0);

function renderList() {
  $list.innerHTML = "";
  const searching = S.query.trim() !== "";
  const pinned = searching ? [] : S.notes.filter((n) => n.pinned);
  const rest = searching ? S.notes : S.notes.filter((n) => !n.pinned);
  // By title when Settings says so and the note has one; the file name
  // is still there on hover.
  const label = (n: Note, inFolder = false) =>
    (S.sidebarLabel === "title" && n.title) || (inFolder ? n.name.split("/").pop()! : n.name);
  const row = (n: Note, depth = -1) => el("button", {
    class: "row" + (doc?.path === n.path && S.view === "editor" ? " on" : ""),
    style: depth > 0 ? `padding-left: ${9 + (depth - 1) * 14 + 16}px` : "",
    title: n.name,
    onPointerdown: (e: PointerEvent) => dragNote(n, e),
    onClick: (e: MouseEvent) => {
      if (Date.now() - noteDragEnded < 300) return;
      openNote(n.path, (isMac ? e.metaKey : e.ctrlKey) ? "tab" : "here");
    },
    onAuxclick: (e: MouseEvent) => { if (e.button === 1) { e.preventDefault(); openNote(n.path, "tab"); } },
    onContextmenu: (e: MouseEvent) => noteMenu(n, e),
  }, el("span", { class: "name", text: label(n, depth >= 0) }), el("span", { class: "date", text: shortDate(n.modified) }));
  if (pinned.length) {
    $list.append(el("div", { class: "heading", text: "Pinned" }), ...pinned.map((n) => row(n)));
  }
  const foldersShown = !searching && S.sidebarFolders;
  $list.append(el("div", { class: "heading with-btn", ...(foldersShown ? { "data-folder": "" } : {}) },
    el("span", { text: searching ? "Results" : "Notes" }),
    el("span", { class: "heading-btns" },
      foldersShown ? el("button", { class: "icon-btn plain heading-btn", "aria-label": "New folder", title: "New folder",
        onClick: () => newFolder("") }, icon("folderPlus", 12)) : null,
      el("button", { class: "icon-btn plain heading-btn", "aria-label": "New note", title: `New note (${MOD}N)`,
        onClick: newNote }, icon("plus", 12)))));
  if (!rest.length && !(foldersShown && S.folders.length)) {
    $list.append(el("div", { class: "none", text: searching ? `No notes match “${S.query}”.` : "No notes yet." }));
  } else if (!foldersShown) {
    $list.append(...rest.map((n) => row(n)));
  } else {
    // Folders first, by name, each collapsible; then the notes at that
    // level, newest first, as the flat list has them.
    const draw = (node: FolderNode, path: string, depth: number) => {
      const names = [...node.folders.keys()].sort((a, b) => a.localeCompare(b, undefined, { numeric: true }));
      for (const f of names) {
        const full = path ? `${path}/${f}` : f;
        const sub = node.folders.get(f)!;
        const open = !closedFolders.has(full);
        $list.append(el("button", {
          class: "row folder" + (open ? " open" : ""), "aria-expanded": String(open), title: full,
          style: `padding-left: ${9 + depth * 14}px`, "data-folder": full,
          onClick: () => { if (Date.now() - noteDragEnded < 300) return; setFolderOpen(full, !open); renderList(); },
          onContextmenu: (e: MouseEvent) => folderMenu(full, e),
        }, icon("chevron", 12), el("span", { class: "name", text: f }),
           el("span", { class: "date", text: String(countNotes(sub)) })));
        if (open) draw(sub, full, depth + 1);
      }
      for (const n of node.notes) $list.append(row(n, depth));
    };
    draw(folderTree(rest, S.folders), "", 0);
  }
}

// Dragging a note onto a folder moves it there; onto the Notes heading,
// out to the top level. A closed folder opens when held over.
let noteDragEnded = 0;
function dragNote(n: Note, down: PointerEvent) {
  if (down.button !== 0 || !S.sidebarFolders || S.query.trim()) return;
  const rowEl = down.currentTarget as HTMLElement;
  let ghost: HTMLElement | null = null, over: HTMLElement | null = null;
  let hold = 0, scroll = 0;
  const from = n.name.includes("/") ? n.name.slice(0, n.name.lastIndexOf("/")) : "";
  const targetAt = (x: number, y: number): HTMLElement | null => {
    const t = (document.elementFromPoint(x, y) as HTMLElement | null)?.closest<HTMLElement>("[data-folder]");
    return t && $list.contains(t) ? t : null;
  };
  const setOver = (t: HTMLElement | null) => {
    if (t === over) return;
    over?.classList.remove("drop-target");
    clearTimeout(hold);
    over = t;
    if (!t) return;
    t.classList.add("drop-target");
    const f = t.dataset.folder!;
    if (f && closedFolders.has(f)) {
      hold = window.setTimeout(() => { setFolderOpen(f, true); over = null; renderList(); }, 700);
    }
  };
  const move = (e: PointerEvent) => {
    if (!ghost) {
      if (Math.hypot(e.clientX - down.clientX, e.clientY - down.clientY) < 6) return;
      ghost = el("div", { class: "tab-ghost", text: n.name.split("/").pop()! });
      document.body.append(ghost);
      document.body.classList.add("dragging-tab");
    }
    ghost.style.left = `${e.clientX + 12}px`;
    ghost.style.top = `${e.clientY + 8}px`;
    // Near the list's top or bottom edge, it scrolls.
    const r = $list.getBoundingClientRect();
    clearInterval(scroll);
    const step = e.clientY < r.top + 28 ? -8 : e.clientY > r.bottom - 28 ? 8 : 0;
    if (step) scroll = window.setInterval(() => { $list.scrollTop += step; }, 16);
    setOver(targetAt(e.clientX, e.clientY));
  };
  const end = async () => {
    rowEl.removeEventListener("pointermove", move);
    rowEl.removeEventListener("pointerup", end);
    rowEl.removeEventListener("lostpointercapture", end);
    clearInterval(scroll); clearTimeout(hold);
    if (!ghost) return;
    ghost.remove();
    document.body.classList.remove("dragging-tab");
    noteDragEnded = Date.now();
    const to = over?.dataset.folder;
    over?.classList.remove("drop-target");
    if (to === undefined || to === from) return;
    await moveNote(n.path, to);
  };
  rowEl.setPointerCapture(down.pointerId);
  rowEl.addEventListener("pointermove", move);
  rowEl.addEventListener("pointerup", end);
  rowEl.addEventListener("lostpointercapture", end);
}

/** A note has a new path and name: the tabs showing it follow. */
async function relocated(path: string, n: Note) {
  const open = holders(path)[0];
  const tools = toolTabs(path);
  if (open) {
    open.doc.path = n.path; open.doc.name = n.name;
    open.doc.mtime = (await svc.call<{ mtime_ns: string }>("notes.read", { path: n.path })).mtime_ns;
  }
  for (const t of tools) { t.doc.path = n.path; t.doc.name = n.name; }
  if (open || tools.length) { renderCrumb(); renderTabs(); rememberTabs(); }
}

async function moveNote(path: string, folder: string) {
  const open = holders(path)[0];
  if (open && !(await saveDoc(open.doc, tabText(open)))) return;
  try {
    const n = await svc.call<Note>("notes.move", { path, folder });
    await relocated(path, n);
    if (folder) revealInFolders(n.name);
    await refreshList();
  } catch (e) { fail(e); }
}

async function newFolder(parent: string) {
  const name = (await prompt(parent ? `New folder in “${parent}”` : "New folder", "Name", "", "Create"))?.trim();
  if (!name) return;
  try {
    const r = await svc.call<{ name: string }>("folders.create", { name: parent ? `${parent}/${name}` : name });
    revealInFolders(`${r.name}/x`);
    await refreshList();
  } catch (e) { fail(e); }
}

/** Notes inside a folder, at any depth. */
const notesIn = (folder: string) => S.allNotes.filter((n) => n.name.startsWith(folder + "/"));

async function renameFolder(folder: string) {
  const leaf = folder.split("/").pop()!;
  const name = (await prompt("Rename folder", "Name", leaf, "Rename"))?.trim();
  if (!name || name === leaf) return;
  // What's open inside is saved first, as for renaming a note.
  for (const n of notesIn(folder)) {
    const open = holders(n.path)[0];
    if (open && !(await saveDoc(open.doc, tabText(open)))) return;
  }
  try {
    const r = await svc.call<{ name: string; moved: { from: string; note: Note }[] }>("folders.rename", { folder, name });
    for (const m of r.moved) await relocated(m.from, m.note);
    // Folded folders stay folded under the new name.
    for (const k of [...closedFolders]) {
      if (k === folder || k.startsWith(folder + "/")) { setFolderOpen(k, true); setFolderOpen(r.name + k.slice(folder.length), false); }
    }
    await refreshList();
  } catch (e) { fail(e); }
}

async function trashFolder(folder: string) {
  const notes = notesIn(folder);
  const ok = await confirmDialog(
    notes.length ? `Move “${folder}” and its ${notes.length === 1 ? "note" : `${notes.length} notes`} to the Trash?`
      : `Remove the empty folder “${folder}”?`,
    notes.length ? "Notes can be restored from the Trash, to the top level of your notes. "
      + "Anything in the folder that isn't a note, such as images, stays where it is." : "",
    notes.length ? "Move to Trash" : "Remove");
  if (!ok) return;
  for (const n of notes) {
    for (const t of [...holders(n.path), ...toolTabs(n.path)]) {
      const p = paneOf(t);
      if (p && !(await closeTab(p.tabs.indexOf(t), p))) return;
    }
  }
  try {
    const r = await svc.call<{ trashed: number; removed: boolean }>("folders.trash", { folder });
    toast(r.trashed
      ? `Moved ${r.trashed === 1 ? "1 note" : `${r.trashed} notes`} to the trash.${r.removed ? "" : " The folder stays for the other files in it."}`
      : `Removed “${folder}”.`);
    await refreshList();
  } catch (e) { fail(e); }
}

function folderMenu(folder: string, e: MouseEvent) {
  e.preventDefault();
  popupMenu([
    { label: "New Folder Inside…", run: () => newFolder(folder) },
    { label: "Rename…", run: () => renameFolder(folder) },
    "-",
    { label: `Show in ${isMac ? "Finder" : "File Explorer"}`, run: () => {
      const sep = S.vault.includes("\\") ? "\\" : "/";            // Windows' own, for Explorer
      svc.call("files.reveal", { path: S.vault + sep + folder.split("/").join(sep) });
    } },
    "-",
    { label: "Move to Trash", run: () => trashFolder(folder) },
  ], e);
}

// ── Panes ────────────────────────────────────────────────────────────────
// One document, or two: side by side, or one above the other. Each pane
// has its own tabs and editor. The focused one is `cur`, and everything
// that acts on "the note" -- the palette, Document details, export, ⌘S,
// the status bar -- acts on its note. A note open in both panes shares one
// Doc, and what is typed in one is copied into the other.

const editorOpts = () => ({
  onChange: onEdit,
  keys: [
    { key: "Mod-b", run: () => editCommand("edit.bold").catch(fail) },
    { key: "Mod-i", run: () => editCommand("edit.italic").catch(fail) },
  ],
  onTableMenu: (items: TableMenuItem[], e: MouseEvent) => { popupMenu(items, e); },
  resolveImage,
  onOpenLink: openNoteLink,
});

// A note's images, found by the core (beside the note, or anywhere in the
// notes folder by name) and kept for the session.
const imageCache = new Map<string, Promise<string | null>>();
function resolveImage(view: EditorView, src: string): Promise<string | null> {
  const pane = panes.find((q) => q.root.contains(view.dom));
  const d = pane ? shownDoc(pane) : doc;
  if (!d) return Promise.resolve(null);
  const key = `${d.path}\u0000${src}`;
  let p = imageCache.get(key);
  if (!p) {
    p = svc.call<{ url: string | null }>("image.read", { path: d.path, src }).then((r) => r.url, () => null);
    imageCache.set(key, p);
  }
  return p;
}

function makePane(): Pane {
  const $details = el("section", { class: "details" });
  const host = el("div", { class: "editor" });
  const editor = createEditor(host, editorOpts());
  const $editorWrap = el("div", { class: "doc" }, el("div", { class: "page" }, $details, host));
  const $tabs = el("div", { class: "tabs", role: "tablist", "aria-label": "Open notes", hidden: true,
    "data-tauri-drag-region": "" });
  const head = el("div", { class: "pane-head", "data-tauri-drag-region": "" });
  // The panel (its colour and rounded corners) wraps the scrolling doc, so
  // the doc's edges can fade without fading the panel's own.
  const $tool = el("div", { class: "tool-host", hidden: true });
  const root = el("section", { class: "pane" }, head, el("div", { class: "doc-panel" }, $editorWrap, $tool));
  const p: Pane = { root, head, $tabs, $tool, $editorWrap, $details, editor, tabs: [], active: -1 };
  // Clicking or tabbing into a pane makes it the one commands act on --
  // but not a click on the bare tab bar, which only drags the window.
  root.addEventListener("pointerdown", (e) => {
    const target = e.target as HTMLElement;
    if (target.hasAttribute?.("data-tauri-drag-region")) return;
    // The window's own buttons (Commands, Arrange) ride in a pane's head
    // while split; they act on the pane already in focus.
    if ($toolbarEnd?.contains(target)) return;
    focusPane(p);
  }, true);
  root.addEventListener("focusin", (e) => { if (!$toolbarEnd?.contains(e.target as Node)) focusPane(p); });
  return p;
}

const shownTab = (p: Pane): Tab | null => (p.active >= 0 ? p.tabs[p.active] : null);
/** The note a pane shows -- none while a tool tab is in front. */
const shownDoc = (p: Pane): Doc | null => { const t = shownTab(p); return t && !t.tool ? t.doc : null; };
const paneOf = (t: Tab): Pane | undefined => panes.find((q) => q.tabs.includes(t));
const otherPane = (p: Pane): Pane | undefined => panes.find((q) => q !== p);
/** Every tab holding a note, in any pane (tool tabs about it aren't). */
function holders(d: Doc | string): Tab[] {
  return panes.flatMap((q) => q.tabs.filter((t) => !t.tool
    && (typeof d === "string" ? t.doc.path === d : t.doc === d)));
}
/** Tool tabs, every one or those about the note at path. */
function toolTabs(path?: string): Tab[] {
  return panes.flatMap((q) => q.tabs.filter((t) => t.tool && (path === undefined || t.doc.path === path)));
}
/** The same tab's content: one note, or one tool for one note. */
function sameTab(a: Tab, b: Tab): boolean {
  return a.tool ? b.tool === a.tool && b.doc.path === a.doc.path : !b.tool && b.doc === a.doc;
}
/** The note a tool tab is about, as it is now: the open copy if any. */
function toolDoc(t: Tab): Doc {
  const h = holders(t.doc.path)[0];
  if (h) t.doc = h.doc;
  return t.doc;
}
/** A note's whole text: as it stands in an open tab, else as saved. */
function noteText(d: Doc): string {
  const h = holders(d.path)[0];
  return h ? tabText(h) : d.saved;
}
const isShown = (t: Tab): boolean => {
  const p = paneOf(t);
  return !!p && shownTab(p) === t && S.view === "editor";
};

/** Make p the pane commands act on. Redraws nothing in the pane itself,
 *  so a click that brought it into focus still lands. */
function focusPane(p: Pane) {
  if (p === cur || !panes.includes(p)) return;
  cur = p;
  paneFocused();
}

function paneFocused() {
  syncDoc();
  for (const q of panes) q.root.classList.toggle("focused", panes.length > 1 && q === cur);
  $findBar.hidden = true;
  if (doc) renderDetails(false);
  renderBanner(); renderList(); renderStatus(); updateCounts();
  rememberTabs();
}

/** Put the panes, the divider between them, and each pane's tab strip in
 *  place: the strip goes in the toolbar for one document, above each pane
 *  for two. Panes already in place are left there, keeping their scroll. */
function layoutPanes() {
  $panes.classList.toggle("split", panes.length > 1);
  $panes.classList.toggle("column", splitDir === "column");
  if (panes.length > 1) {
    if (panes[0].root.parentElement !== $panes) $panes.prepend(panes[0].root);
    if ($divider.previousElementSibling !== panes[0].root) panes[0].root.after($divider);
    if ($divider.nextElementSibling !== panes[1].root) $divider.after(panes[1].root);
    panes[0].root.style.flex = `${splitRatio} 1 0`;
    panes[1].root.style.flex = `${1 - splitRatio} 1 0`;
    for (const q of panes) q.head.append(q.$tabs);
  } else {
    $divider.remove();
    if (panes[0].root.parentElement !== $panes) $panes.append(panes[0].root);
    panes[0].root.style.flex = "";
    $tabSlot.append(panes[0].$tabs);
  }
  for (const q of panes) q.root.classList.toggle("focused", panes.length > 1 && q === cur);
  placeChrome();
  renderTabs();
  rememberTabs();
}

/** Two documents, side by side ("row") or one above the other ("column").
 *  Already split: just turn the split. Otherwise the note in front moves
 *  to the new side by itself, and the other tabs stay where they were.
 *  With only the one note open, it shows on both sides. */
async function splitView(dir: "row" | "column") {
  splitDir = dir;
  if (panes.length > 1) { layoutPanes(); return; }
  const front = shownTab(cur);
  if (!front || S.view !== "editor" || (front.tool && cur.tabs.length < 2)) { toast("Open a note first."); return; }
  const note = front.doc.path;
  const from = cur;
  const p = makePane();
  panes.push(p);
  layoutPanes();
  if (from.tabs.length > 1) { await moveTab(from, from.active, p); return; }
  cur = p;
  await openNote(note, "tab");
  paneFocused();
  p.editor.focus();
}

/** Back to one document. The other pane's tabs join this one's, so
 *  nothing is closed by it. */
async function unsplit() {
  if (panes.length < 2) return;
  const keep = cur, gone = otherPane(cur)!;
  if (gone.active >= 0) stashTab(gone);
  for (const t of gone.tabs) {
    if (keep.tabs.some((k) => sameTab(k, t))) { dropTool(t); continue; }     // open here already
    keep.tabs.push(t);
  }
  gone.tabs = [];
  removePane(gone);
}

function removePane(p: Pane) {
  p.editor.view.destroy();
  p.root.remove();
  panes = panes.filter((q) => q !== p);
  cur = panes[0];
  layoutPanes();
  paneFocused();
  if (S.view === "editor" && cur.active >= 0) display(cur.active);
}

function swapPanes() {
  if (panes.length < 2) return;
  panes.reverse();
  splitRatio = 1 - splitRatio;
  $panes.prepend(panes[0].root);
  layoutPanes();
}

function focusOtherPane() {
  const o = otherPane(cur);
  if (!o) return;
  focusPane(o);
  const t = shownTab(o);
  if (t?.tool) t.view?.focus(); else o.editor.focus();
}

/** Move tab i of `from` to pane `to`. A note already open there is
 *  switched to rather than opened twice. A pane left with no tabs closes. */
async function moveTab(from: Pane, i: number, to: Pane) {
  const t = from.tabs[i];
  if (!t || from === to) return;
  const wasShown = i === from.active;
  if (wasShown) stashTab(from);
  from.tabs.splice(i, 1);
  if (to.active >= 0) stashTab(to);
  const there = to.tabs.findIndex((x) => sameTab(x, t));
  if (there < 0) to.tabs.splice(to.active + 1, 0, t);
  else if (t.tool) dropTool(t);
  if (!from.tabs.length) {
    from.active = -1;
    if (panes.length > 1) removePaneQuietly(from);
  } else if (wasShown) showInPane(from, Math.min(i, from.tabs.length - 1));
  else if (i < from.active) from.active--;
  cur = to;
  paneFocused();
  display(there >= 0 ? there : to.tabs.indexOf(t));
  if (from.tabs.length && panes.includes(from)) drawPaneDetails(from);
}

function removePaneQuietly(p: Pane) {
  p.editor.view.destroy();
  p.root.remove();
  panes = panes.filter((q) => q !== p);
  if (cur === p) cur = panes[0];
  layoutPanes();
}

/** Drag the divider between the panes to resize them; double-click to
 *  make them even. */
function paneDivider(): HTMLElement {
  const handle = el("div", { class: "pane-divider", role: "separator",
    title: "Drag to resize; double-click to even out" });
  handle.addEventListener("pointerdown", (e: PointerEvent) => {
    e.preventDefault();
    handle.setPointerCapture(e.pointerId);
    document.body.classList.add("resizing-panes", splitDir === "row" ? "resizing" : "resizing-rows");
    const r = $panes.getBoundingClientRect();
    const move = (ev: PointerEvent) => {
      const f = splitDir === "row" ? (ev.clientX - r.left) / r.width : (ev.clientY - r.top) / r.height;
      splitRatio = Math.min(0.8, Math.max(0.2, f));
      layoutPanes();
    };
    const up = () => {
      handle.removeEventListener("pointermove", move);
      document.body.classList.remove("resizing-panes", "resizing", "resizing-rows");
    };
    handle.addEventListener("pointermove", move);
    handle.addEventListener("pointerup", up, { once: true });
    handle.addEventListener("lostpointercapture", up, { once: true });
  });
  handle.addEventListener("dblclick", () => { splitRatio = 0.5; layoutPanes(); });
  return handle;
}

// The Arrange menu: the toolbar's split button opens it on hover, as the
// green window button does, or on a click.
const ARRANGE_ICON = {
  row: '<rect x="3" y="4" width="18" height="16" rx="2.5"/><path d="M12 4v16"/>',
  column: '<rect x="3" y="4" width="18" height="16" rx="2.5"/><path d="M3 12h18"/>',
  single: '<rect x="3" y="4" width="18" height="16" rx="2.5"/>',
  swap: '<path d="M4 9h14l-4-4M20 15H6l4 4"/>',
};
function arrangeIcon(name: keyof typeof ARRANGE_ICON, size = 20): SVGElement {
  const wrap = document.createElement("span");
  wrap.innerHTML = `<svg aria-hidden="true" width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${ARRANGE_ICON[name]}</svg>`;
  return wrap.firstChild as SVGElement;
}

let arrangeTimer = 0;
function arrangeButton(): HTMLElement {
  const btn = el("button", { class: "icon-btn plain arrange-btn", "aria-label": "Arrange documents",
    "aria-haspopup": "true", title: "Arrange documents" }, arrangeIcon("row", 16));
  btn.addEventListener("click", () => {
    if (document.querySelector(".arrange-pop")) closeArrange(); else openArrange(btn);
  });
  btn.addEventListener("mouseenter", () => {
    clearTimeout(arrangeTimer);
    arrangeTimer = window.setTimeout(() => { if (!document.querySelector(".arrange-pop")) openArrange(btn); }, 450);
  });
  btn.addEventListener("mouseleave", () => { clearTimeout(arrangeTimer); arrangeTimer = window.setTimeout(closeArrange, 350); });
  return btn;
}

function closeArrange() {
  document.querySelector(".arrange-pop")?.remove();
  window.removeEventListener("mousedown", arrangeAway, true);
  window.removeEventListener("keydown", arrangeAway, true);
}
function arrangeAway(ev: Event) {
  if (ev instanceof KeyboardEvent && ev.key !== "Escape") return;
  if (ev.target instanceof Node && (document.querySelector(".arrange-pop")?.contains(ev.target)
      || document.querySelector(".arrange-btn")?.contains(ev.target))) return;
  closeArrange();
}

function openArrange(btn: HTMLElement) {
  closeArrange();
  const split = panes.length > 1;
  const tile = (name: keyof typeof ARRANGE_ICON, label: string, on: boolean, run: () => unknown, disabled = false) =>
    el("button", { title: label, "aria-label": label, "aria-pressed": String(on), disabled,
      onClick: () => { closeArrange(); run(); } }, arrangeIcon(name));
  const noNote = !doc || S.view !== "editor";
  const r = btn.getBoundingClientRect();
  const pop = el("div", { class: "arrange-pop", role: "menu",
    style: `top: ${r.bottom + 6}px; right: ${Math.max(8, window.innerWidth - r.right)}px` },
    el("h4", { text: "Arrange" }),
    el("div", { class: "tiles" },
      tile("single", "One document", !split, unsplit, !split),
      tile("row", "Side by side", split && splitDir === "row", () => splitView("row"), noNote && !split),
      tile("column", "One above the other", split && splitDir === "column", () => splitView("column"), noNote && !split),
      tile("swap", "Swap sides", false, swapPanes, !split)));
  pop.addEventListener("mouseenter", () => clearTimeout(arrangeTimer));
  pop.addEventListener("mouseleave", () => { arrangeTimer = window.setTimeout(closeArrange, 350); });
  document.body.append(pop);
  window.addEventListener("mousedown", arrangeAway, true);
  window.addEventListener("keydown", arrangeAway, true);
}

// ── Opening, editing, saving ─────────────────────────────────────────────

function currentText(): string {
  return doc ? doc.fm + cur.editor.getText() : "";
}

function syncDoc() { doc = cur ? shownDoc(cur) : null; }

/** A tab's full text, wherever its editor state is. */
function tabText(t: Tab): string {
  if (t.state !== null) return t.doc.fm + t.state.doc.toString();
  const p = paneOf(t);
  return t.doc.fm + (p ? p.editor.getText() : "");
}

/** Put a pane's shown tab's editor state aside. */
function stashTab(p: Pane) {
  const t = shownTab(p);
  if (t?.tool) { if (t.view) t.scroll = t.view.scrollTop; return; }
  if (!t || t.state !== null) return;
  t.state = p.editor.saveState();
  t.scroll = p.$editorWrap.scrollTop;
}
function stashActive() { stashTab(cur); }

/** Put tab i's state into its pane's editor, without anything else. */
function showInPane(p: Pane, i: number) {
  p.active = i;
  const t = p.tabs[i];
  if (t.tool) { showTool(p, t); if (p === cur) syncDoc(); return; }
  p.$tool.hidden = true;
  p.$editorWrap.hidden = false;
  if (t.state !== null) { p.editor.restoreState(t.state); t.state = null; }
  p.$editorWrap.scrollTop = t.scroll;
  if (p === cur) syncDoc();
}

/** Show tab i of the focused pane. */
function display(i: number) {
  showInPane(cur, i);
  const t = cur.tabs[i];
  setView("editor");
  if (!t.tool) cur.$editorWrap.scrollTop = t.scroll;
  renderDetails();
  renderBanner();
  renderList();
  renderTabs();
  revealInFolders(t.doc.name);
  if (t.tool) t.view?.focus({ preventScroll: true }); else cur.editor.focus();
  scheduleSpelling(0);
  updateCounts();
  rememberTabs();
}

async function switchTab(i: number) {
  if (i < 0 || i >= cur.tabs.length) return;
  if (i === cur.active && S.view === "editor") return;
  if (i !== cur.active) {
    if (doc && !doc.conflict) await save();
    stashActive();
  }
  display(i);
}

/** Open a note: in the shown tab ("here"), or a new tab beside it. A note
 *  already open in a tab of this pane is switched to rather than opened
 *  twice; one open in the other pane shares its text. */
async function openNote(path: string, where: "here" | "tab" = "here",
                        hist?: { back: string[]; fwd: string[] }) {
  const open = cur.tabs.findIndex((t) => !t.tool && t.doc.path === path);
  if (open >= 0) { await switchTab(open); return; }
  if (shownTab(cur)?.tool) where = "tab";       // a tool tab never takes a note
  try {
    const other = holders(path)[0];
    let d: Doc, body: string;
    if (other) {
      d = other.doc;
      body = split(tabText(other)).body;
    } else {
      const r = await svc.call<{ text: string; mtime_ns: string }>("notes.read", { path });
      const n = S.allNotes.find((x) => x.path === path);
      const parts = split(r.text);
      body = parts.body;
      d = { path, name: n?.name ?? path.split(/[\\/]/).pop()!.replace(/\.md$/, ""), fm: parts.fm,
            mtime: r.mtime_ns, saved: r.text, conflict: false, saving: false };
    }
    const tab: Tab = { doc: d, state: cur.editor.newState(body), scroll: 0 };
    if (cur.active < 0) {
      cur.tabs = [tab];
      display(0);
    } else if (where === "tab") {
      if (doc && !doc.conflict) await save();
      stashActive();
      cur.tabs.splice(cur.active + 1, 0, tab);
      display(cur.active + 1);
    } else {
      const old = cur.tabs[cur.active];
      if (!(await releaseDoc(old.doc, currentText(), holders(old.doc).length === 1))) return;
      tab.back = hist ? hist.back : [...(old.back ?? []), old.doc.path].slice(-50);
      tab.fwd = hist ? hist.fwd : [];
      cur.tabs[cur.active] = tab;
      display(cur.active);
    }
  } catch (e) {
    fail(e);
  }
}

/** Save a note for the last time and, when no other tab still has it
 *  open (`last`), tell the service it is closed; false if it could not be
 *  left safely. */
async function releaseDoc(d: Doc, text: string, last = true): Promise<boolean> {
  for (let i = 0; i < 40 && d.saving; i++) await new Promise((r) => setTimeout(r, 50));
  if (d.conflict) {
    if (!last) return true;
    // As the terminal does: never overwrite a synced edit, never drop ours.
    if (text !== d.saved) {
      const r = await svc.call<{ name: string }>("notes.conflict_copy", { path: d.path, text });
      toast(`Sync conflict — your version was saved as “${r.name}”.`, 6000);
    }
  } else if (text !== d.saved && !(await saveDoc(d, text))) {
    return false;
  }
  if (last) await svc.call("notes.close", { path: d.path, text }).catch(() => {});
  return true;
}

/** Back or forward through the notes the current tab has shown, skipping
 *  any since deleted. A note already open in another tab here is switched
 *  to instead, leaving this tab's history as it was. */
async function tabHistory(dir: -1 | 1) {
  const t = cur.tabs[cur.active];
  if (!t || t.tool || S.view !== "editor") return;
  const exists = (p: string) => S.allNotes.some((n) => n.path === p);
  const back = (t.back ?? []).filter(exists), fwd = (t.fwd ?? []).filter(exists);
  const path = dir < 0 ? back.pop() : fwd.shift();
  if (!path) { t.back = back; t.fwd = fwd; renderTabs(); return; }
  if (cur.tabs.some((x) => x.doc.path === path)) { await openNote(path); return; }
  await openNote(path, "here", dir < 0
    ? { back, fwd: [t.doc.path, ...fwd] }
    : { back: [...back, t.doc.path], fwd });
}

/** Close tab i of a pane (the focused one unless given), saving it first.
 *  A pane left with no tabs closes, leaving one document. */
async function closeTab(i: number, p: Pane = cur): Promise<boolean> {
  const t = p.tabs[i];
  if (!t) return true;
  if (t.tool) dropTool(t);
  else if (!(await releaseDoc(t.doc, tabText(t), holders(t.doc).length === 1))) return false;
  const wasShown = i === p.active;
  p.tabs.splice(i, 1);
  if (!p.tabs.length) {
    p.active = -1;
    if (panes.length > 1) { removePane(p); return true; }
    syncDoc();
    if (S.view === "editor") setView("empty");
    renderList(); renderTabs(); rememberTabs();
    return true;
  }
  if (wasShown) {
    const next = Math.min(i, p.tabs.length - 1);
    if (p === cur && S.view === "editor") display(next);
    else { showInPane(p, next); renderTabs(); rememberTabs(); drawPaneDetails(p); }
  } else {
    if (i < p.active) p.active--;
    renderTabs(); rememberTabs();
  }
  return true;
}

async function closeActiveTab() {
  if (cur.active >= 0 && S.view === "editor") { await closeTab(cur.active); return; }
  // Nothing to close here: close the window, as ⌘W does in any Mac app.
  if ("__TAURI_INTERNALS__" in window) {
    const { getCurrentWindow } = await import("@tauri-apps/api/window");
    getCurrentWindow().close();
  }
}

function cycleTab(step: number) {
  const n = cur.tabs.length;
  if (!n || (n < 2 && S.view === "editor")) return;
  switchTab(((cur.active + step) % n + n) % n);
}

/** Leave the shown note before showing something else in its place. */
async function save(force = false): Promise<boolean> {
  if (!doc) return false;
  return saveDoc(doc, currentText(), force);
}

async function saveDoc(d: Doc, text: string, force = false): Promise<boolean> {
  if (d.saving) return false;
  if (text === d.saved && !force) return true;
  d.saving = true;
  renderStatus();
  try {
    const r = await svc.call<{ mtime_ns: string }>("notes.save",
      { path: d.path, text, base_mtime_ns: d.mtime, force });
    d.mtime = r.mtime_ns;
    d.saved = text;
    d.conflict = false;
    refreshList();
    return true;
  } catch (e) {
    if (e instanceof ServiceError && e.code === CHANGED_ON_DISK) {
      d.conflict = true;
      if (d === doc) renderBanner();
    } else fail(e);
    return false;
  } finally {
    d.saving = false;
    renderStatus();
  }
}

// ── The tab strips ───────────────────────────────────────────────────────

let dragEnded = 0;      // when a tab drag last ended: its click is not a click

function renderTabs() {
  for (const p of panes) renderPaneTabs(p);
}

function renderPaneTabs(p: Pane) {
  const $t = p.$tabs;
  $t.innerHTML = "";
  $t.hidden = !p.tabs.length;
  const at = p.tabs[p.active];
  const navBtn = (dir: -1 | 1) => el("button", {
    class: "icon-btn plain tab-nav-btn" + (dir < 0 ? " back" : ""),
    "aria-label": dir < 0 ? "Back" : "Forward",
    title: `${dir < 0 ? "Back" : "Forward"} (${formatCombo(keyFor(dir < 0 ? "back" : "forward")) || "no key"})`,
    disabled: !((dir < 0 ? at?.back : at?.fwd)?.length),
    onClick: () => { focusPane(p); tabHistory(dir); } }, icon("chevron", 14));
  if (p.tabs.length) $t.append(el("span", { class: "tab-nav" }, navBtn(-1), navBtn(1)));
  p.tabs.forEach((t, i) => {
    const on = i === p.active && S.view === "editor";
    const close = el("span", { class: "tab-close", role: "button", "aria-label": `Close ${t.doc.name}`,
      title: `Close (${MOD}W)` }, icon("close", 12));
    close.addEventListener("click", (e) => { e.stopPropagation(); focusPane(p); closeTab(i, p); });
    const tab = el("button", { class: "tab" + (on ? " on" : "") + (t.tool ? " tool-tab" : ""),
      title: t.tool ? `${TOOL_NAME[t.tool]} of ${t.doc.name}` : t.doc.name,
      "aria-pressed": on ? "true" : "false",
      onClick: () => { if (Date.now() - dragEnded < 300) return; focusPane(p); switchTab(i); },
      onAuxclick: (e: MouseEvent) => { if (e.button === 1) { e.preventDefault(); closeTab(i, p); } },
      onContextmenu: (e: MouseEvent) => tabMenu(p, i, e),
    }, t.tool ? el("span", { class: "tab-icon" }, icon(TOOL_ICON[t.tool], 12)) : null,
      el("span", { class: "tab-name", text: tabTitle(t) }), close);
    tab.addEventListener("pointerdown", (e: PointerEvent) => dragTab(p, i, tab, e));
    $t.append(tab);
  });
  $t.append(el("button", { class: "icon-btn plain tab-new", "aria-label": "Open a note in a new tab",
    title: `Open in a new tab (${MOD}T)`, onClick: () => { focusPane(p); quickOpen(); } }, icon("plus", 14)));
  $t.querySelector(".tab.on")?.scrollIntoView({ block: "nearest", inline: "nearest" });
}

function tabLabel(t: Tab): string {
  const n = S.allNotes.find((x) => x.path === t.doc.path);
  return (S.sidebarLabel === "title" && n?.title) || t.doc.name.split("/").pop()!;
}
/** What a tab says: the note's name, or for a tool tab "Preview · essay". */
function tabTitle(t: Tab): string {
  return t.tool ? `${TOOL_SHORT[t.tool]} · ${tabLabel(t)}` : tabLabel(t);
}

/** Right-click on a tab. */
async function tabMenu(p: Pane, i: number, e: MouseEvent) {
  e.preventDefault();
  focusPane(p);
  if (i !== p.active) await switchTab(i);
  const t = p.tabs[i];
  if (!t) return;
  const path = t.doc.path, at = () => p.tabs.indexOf(t);
  const split = panes.length > 1;
  await popupMenu([
    ...(!t.tool || p.tabs.length > 1 ? [
      { label: "Split Right", run: () => splitView("row") },
      { label: "Split Down", run: () => splitView("column") }] : []),
    ...(split ? [{ label: "Move to Other Side", run: () => moveTab(p, at(), otherPane(p)!) }] : []),
    "-",
    ...("__TAURI_INTERNALS__" in window && !t.tool ? [{ label: "Open in New Window", run: () => newWindow(path) }] : []),
    { label: "Close Tab", run: () => closeTab(at(), p) },
  ], e);
}

/** Drag a tab: to another pane's tab strip or middle to move it there, or
 *  to an edge of the editor to split there. A press that doesn't move is
 *  a click. */
function dragTab(from: Pane, i: number, tab: HTMLElement, down: PointerEvent) {
  if (down.button !== 0 || (down.target as Element).closest(".tab-close")) return;
  const t = from.tabs[i];
  let ghost: HTMLElement | null = null, zone: HTMLElement | null = null;
  type Drop = { pane: Pane; edge: "left" | "right" | "top" | "bottom" | null } | null;
  let drop: Drop = null;
  const target = (x: number, y: number): Drop => {
    for (const q of panes) {
      const r = q.root.getBoundingClientRect();
      if (x < r.left || x > r.right || y < r.top || y > r.bottom) continue;
      const strip = q.$tabs.getBoundingClientRect();
      const onStrip = !q.$tabs.hidden && y >= strip.top && y <= strip.bottom && x >= strip.left && x <= strip.right;
      if (panes.length > 1 || onStrip) return q === from ? null : { pane: q, edge: null };
      // One document: an edge splits it.
      const fx = (x - r.left) / r.width, fy = (y - r.top) / r.height;
      const edge = fx < 0.25 ? "left" : fx > 0.75 ? "right" : fy < 0.25 ? "top" : fy > 0.75 ? "bottom" : null;
      return edge ? { pane: q, edge } : null;
    }
    // Over the toolbar's strip, with one document: nothing to do.
    return null;
  };
  const showZone = (d: Drop) => {
    if (!d) { zone?.remove(); zone = null; return; }
    // Always the document's own area, never its tab row: the same shape
    // whether the window is split or not.
    const body = d.pane.root.querySelector(".doc-panel") ?? d.pane.root;
    let { left, top, width, height } = body.getBoundingClientRect();
    if (d.edge === "left" || d.edge === "right") { width /= 2; if (d.edge === "right") left += width; }
    if (d.edge === "top" || d.edge === "bottom") { height /= 2; if (d.edge === "bottom") top += height; }
    if (!zone) { zone = el("div", { class: "drop-zone" }); document.body.append(zone); }
    Object.assign(zone.style, { left: `${left + 6}px`, top: `${top + 6}px`, width: `${width - 12}px`, height: `${height - 12}px` });
  };
  const move = (e: PointerEvent) => {
    if (!ghost) {
      if (Math.hypot(e.clientX - down.clientX, e.clientY - down.clientY) < 6) return;
      ghost = el("div", { class: "tab-ghost", text: tabTitle(t) });
      document.body.append(ghost);
      document.body.classList.add("dragging-tab");
    }
    ghost.style.left = `${e.clientX + 12}px`;
    ghost.style.top = `${e.clientY + 8}px`;
    drop = target(e.clientX, e.clientY);
    showZone(drop);
  };
  const end = async () => {
    tab.removeEventListener("pointermove", move);
    tab.removeEventListener("pointerup", end);
    tab.removeEventListener("lostpointercapture", end);
    if (!ghost) return;
    ghost.remove(); zone?.remove();
    document.body.classList.remove("dragging-tab");
    dragEnded = Date.now();
    const d = drop;
    if (!d) return;
    const at = from.tabs.indexOf(t);
    if (at < 0) return;
    if (d.edge === null) { await moveTab(from, at, d.pane); return; }
    // Split the one document at that edge.
    splitDir = d.edge === "left" || d.edge === "right" ? "row" : "column";
    const p = makePane();
    if (d.edge === "left" || d.edge === "top") panes.unshift(p); else panes.push(p);
    $panes.prepend(panes[0].root);
    layoutPanes();
    if (from.tabs.length > 1 || t.tool) { await moveTab(from, at, p); return; }
    // Its only tab: the note shows on both sides.
    cur = p;
    await openNote(t.doc.path, "tab");
    paneFocused();
  };
  tab.setPointerCapture(down.pointerId);
  tab.addEventListener("pointermove", move);
  tab.addEventListener("pointerup", end);
  tab.addEventListener("lostpointercapture", end);
}

/** Pick a note to open in a new tab. */
/** Pick a note to open: in the tab in front (⌘O), or a new one (⌘T). */
function quickOpen(where: "here" | "tab" = "tab") {
  if (!cur.tabs.length) where = "tab";
  const what = where === "tab" ? "Open a note in a new tab" : "Open a note";
  picker<Note>({
    label: what, placeholder: what, empty: "No notes yet.",
    items: S.allNotes.map((n) => ({
      label: (S.sidebarLabel === "title" && n.title) || n.name,
      hint: shortDate(n.modified),
      search: `${n.title ?? ""} ${n.name}`,
      run: () => openNote(n.path, where),
    })),
  });
}

/** Every key, grouped, as this computer spells them: the note commands
 *  and app actions with their current (perhaps rebound) keys, then the
 *  fixed ones. Palette > Keybindings, or ⌘G as ^G on the deck. */
function showKeyGuide() {
  const k = (c: string) => formatCombo(c);
  const bound = (id: string) => keyFor(id);
  const live = bindables().filter((c) => !c.when || c.when());
  const named = (ids: string[]) => live.filter((c) => ids.includes(c.id) && bound(c.id))
    .map((c) => [k(bound(c.id)), c.label] as [string, string]);
  const others = live.filter((c) => bound(c.id) && !["find", "outline", "citation", "footnote", "keys",
    "sidebar", "back", "forward"].includes(c.id)).map((c) => [k(bound(c.id)), c.label] as [string, string]);
  const groups: [string, [string, string][]][] = [
    ["Writing", [
      [k("Mod+B"), "Bold"], [k("Mod+I"), "Italic"], ...named(["footnote", "citation"]),
      [k("Mod+Z"), "Undo"], [k(isMac ? "Mod+Shift+Z" : "Mod+Y"), "Redo"],
      [k("Mod+Shift+V"), "Paste as plain text"], [`${MOD}click`, "Open a link"],
      [k("Mod+Up") + " " + k("Mod+Down"), "Top / bottom of the note"],
    ]],
    ["The note", [
      [k("Mod+P"), "Commands"], [k("Mod+S"), "Save"], ...named(["find", "outline"]),
    ]],
    ["Notes and tabs", [
      [k("Mod+N"), "New note"], [k("Mod+O"), "Open a note"], [k("Mod+T"), "Open in a new tab"],
      [k("Mod+W"), "Close tab"], [isMac ? "⌃PgUp  ⌃PgDn" : "Ctrl+PgUp / PgDn", "Previous / next tab"],
      [k("Mod+1") + "–9", "Go to a tab"], ...named(["back", "forward"]),
    ]],
    ["Window", [
      ...named(["sidebar"]), [k("Mod+Shift+N"), "New window"], [k("Mod+Shift+W"), "Close window"],
      [k("Mod+=") + " " + k("Mod+-") + " " + k("Mod+0"), "Zoom in / out / actual size"],
      [k("Mod+,"), "Settings"], [k("Mod+G"), "This guide"],
    ]],
  ];
  if (others.length) groups.push(["Your own keys", others]);
  const body = el("div", { class: "key-guide" });
  for (const [title, rows] of groups) {
    body.append(el("h3", { text: title }));
    for (const [key, label] of rows)
      body.append(el("div", { class: "key-row" }, el("kbd", { text: key }), el("span", { text: label })));
  }
  const box = el("div", { class: "dialog wide settings", role: "dialog", "aria-label": "Keybindings" },
    el("h2", { text: "Keybindings" }), body,
    el("p", { class: "muted small", text: "Change any of the command keys in Settings > Hotkeys." }),
    el("div", { class: "row-btns end" }, el("button", { class: "btn", text: "Done", onClick: () => close() })));
  scrollBody(box);
  const close = overlay(box);
}

/** The deck's Markdown reference, word for word. */
function showMarkdownRef() {
  const box = el("div", { class: "dialog wide settings", role: "dialog", "aria-label": "Markdown reference" },
    el("h2", { text: "Markdown reference" }),
    el("pre", { class: "md-ref", text: S.markdownRef.replace(/^Markdown Cheat Sheet\n+/, "") }),
    el("div", { class: "row-btns end" }, el("button", { class: "btn", text: "Done", onClick: () => close() })));
  scrollBody(box);
  const close = overlay(box);
}

// Each window remembers its tabs and how its panes were arranged, and
// reopens them next time.
function rememberTabs() {
  localStorage.setItem(`folio.tabs.${windowLabel}`, JSON.stringify({
    panes: panes.map((p) => ({ paths: p.tabs.map((t) => (t.tool ? `${TOOL_MARK}${t.tool}${TOOL_MARK}${t.doc.path}` : t.doc.path)),
      active: p.active })),
    focused: Math.max(0, panes.indexOf(cur)), dir: splitDir, ratio: splitRatio,
  }));
}

type SavedPane = { paths?: string[]; active?: number };
async function restoreTabs() {
  let saved: SavedPane & { panes?: SavedPane[]; focused?: number; dir?: string; ratio?: number } = {};
  try { saved = JSON.parse(localStorage.getItem(`folio.tabs.${windowLabel}`) || "{}"); } catch { /* none */ }
  // Before panes, a window remembered one list of tabs.
  const list: SavedPane[] = (saved.panes ?? [saved]).slice(0, 2);
  splitDir = saved.dir === "column" ? "column" : "row";
  splitRatio = typeof saved.ratio === "number" ? Math.min(0.8, Math.max(0.2, saved.ratio)) : 0.5;
  const loaded: { pane: Pane; active: number }[] = [];
  for (const sp of list) {
    const p = loaded.length === 0 ? panes[0] : makePane();
    for (const saved of sp.paths ?? []) {
      // A tool tab is saved as "\0kind\0path".
      const [, kind, toolPath] = saved.startsWith(TOOL_MARK) ? saved.split(TOOL_MARK) : [];
      const tool = (["preview", "spell", "history"] as const).find((k) => k === kind);
      const path = tool ? toolPath : saved;
      if (!S.allNotes.some((n) => n.path === path)) continue;
      try {
        if (tool) {
          const open = holders(path)[0];
          const d = open ? open.doc : await (async () => {
            const r = await svc.call<{ text: string; mtime_ns: string }>("notes.read", { path });
            return { path, name: noteName(path), fm: split(r.text).fm, mtime: r.mtime_ns, saved: r.text,
              conflict: false, saving: false };
          })();
          p.tabs.push({ doc: d, state: null, scroll: 0, tool });
          continue;
        }
        const other = holders(path)[0];
        if (other) {
          p.tabs.push({ doc: other.doc, state: p.editor.newState(split(tabText(other)).body), scroll: 0 });
          continue;
        }
        const r = await svc.call<{ text: string; mtime_ns: string }>("notes.read", { path });
        const { fm, body } = split(r.text);
        p.tabs.push({ doc: { path, name: noteName(path), fm, mtime: r.mtime_ns, saved: r.text,
          conflict: false, saving: false }, state: p.editor.newState(body), scroll: 0 });
      } catch { /* gone since */ }
    }
    if (!p.tabs.length) { if (p !== panes[0]) p.editor.view.destroy(); continue; }
    if (p !== panes[0]) panes.push(p);
    loaded.push({ pane: p, active: Math.min(Math.max(0, sp.active ?? 0), p.tabs.length - 1) });
  }
  if (!loaded.length) return;
  // A remembered second pane whose first went missing becomes the only one.
  if (loaded[0].pane !== panes[0]) { panes[0].editor.view.destroy(); panes[0].root.remove(); panes.shift(); }
  layoutPanes();
  for (const { pane, active } of loaded) showInPane(pane, active);
  cur = loaded[Math.min(saved.focused ?? 0, loaded.length - 1)].pane;
  paneFocused();
  display(cur.active);
  for (const q of panes) if (q !== cur) drawPaneDetails(q);
}

function renderBanner() {
  $banner.innerHTML = "";
  $banner.hidden = !doc?.conflict;
  if (!doc?.conflict) return;
  $banner.append(
    el("span", { text: "This note changed on disk, probably synced from another device. Autosave is paused." }),
    el("button", { class: "btn quiet small", text: "Keep mine", onClick: () => save(true).then(renderBanner) }),
    el("button", { class: "btn quiet small", text: "Save mine as a copy", onClick: async () => {
      if (!doc) return;
      const r = await svc.call<{ name: string }>("notes.conflict_copy", { path: doc.path, text: currentText() });
      toast(`Saved yours as “${r.name}”.`);
      await reloadFromDisk();
    } }),
    el("button", { class: "btn quiet small", text: "Use the version on disk", onClick: reloadFromDisk }));
}

async function reloadFromDisk() {
  if (!doc) return;
  const r = await svc.call<{ text: string; mtime_ns: string }>("notes.read", { path: doc.path });
  const { fm, body } = split(r.text);
  Object.assign(doc, { fm, mtime: r.mtime_ns, saved: r.text, conflict: false });
  for (const t of holders(doc)) {
    const p = paneOf(t);
    if (t.state !== null) t.state = p!.editor.newState(body);
    else p?.editor.setText(body);
  }
  renderDetails(); renderBanner(); updateCounts(); refreshList(); scheduleSpelling(0);
}

let countTimer = 0;
// Save a moment after typing stops, as Obsidian does, so closing, quitting
// or a crash loses at most that moment. The autosave interval stays as a
// backstop; an autosave setting of 0 turns both off, as on the deck.
let saveTimer = 0;
function onEdit(view?: EditorView, u?: ViewUpdate) {
  if (view && u) {
    const p = panes.find((q) => q.editor.view === view);
    if (isFromOtherPane(u)) { if (p === cur) renderStatus(); return; }
    const d = p && shownDoc(p);
    if (d) {
      for (const t of holders(d)) {
        const q = paneOf(t);
        if (!q || q === p) continue;
        if (t.state === null) q.editor.applyRemote(u.changes);
        else t.state = withChanges(t.state, u.changes);
      }
    }
    if (p !== cur) return;
  } else {
    // The frontmatter changed (Document details): redraw the other pane's
    // form if it shows this note.
    for (const q of panes) if (q !== cur && shownDoc(q) === doc) drawDetails(q.$details);
  }
  clearTimeout(saveTimer);
  if (S.autosaveSecs > 0) saveTimer = window.setTimeout(() => { if (doc && !doc.conflict) save(); }, 1000);
  renderStatus();
  clearTimeout(countTimer);
  countTimer = window.setTimeout(updateCounts, 400);
  scheduleSpelling();
  if (doc) refreshTools(doc.path);
}

// Spelling is checked by the core's aspell when typing pauses, and the
// misspelled words underlined; the Spelling tab offers the fixes.
let spellTimer = 0;
let spellingOff = false;
function scheduleSpelling(delay = 1200) {
  clearTimeout(spellTimer);
  if (spellingOff || !doc || !S.spellUnderline) return;
  spellTimer = window.setTimeout(async () => {
    try {
      const r = await svc.call<{ misspelled: string[] }>("spell.check", { text: cur.editor.getText(), lang: S.spellLang });
      cur.editor.setMisspelled(r.misspelled);
    } catch {
      spellingOff = true;        // no aspell here: no underlines, no retries
    }
  }, delay);
}

let words = 0, bodyWords = 0, noteWords = 0, paragraphs = 0;
// What the status bar counts: words (body and footnotes apart, comments
// left out), paragraphs, pages as the PDF would run, or nothing.
// Clicking the count moves to the next.
type CountMode = "words" | "paragraphs" | "pages" | "off";
const COUNT_MODES: CountMode[] = ["words", "paragraphs", "pages", "off"];
let countMode: CountMode = COUNT_MODES.find((m) => m === localStorage.getItem("folio.count")) ?? "words";
function cycleCount() {
  countMode = COUNT_MODES[(COUNT_MODES.indexOf(countMode) + 1) % COUNT_MODES.length];
  localStorage.setItem("folio.count", countMode);
  renderStatus();
  if (countMode === "pages") countPages(0);
}
async function updateCounts() {
  if (!doc) return;
  try {
    const r = await svc.call<{ words: number; body: number; notes: number; paragraphs: number }>(
      "counts", { text: cur.editor.getText() });
    words = r.words;
    bodyWords = r.body;
    noteWords = r.notes;
    paragraphs = r.paragraphs;
    renderStatus();
  } catch { /* the count is cosmetic */ }
  if (countMode === "pages") countPages(1500);
}

// Pages: the note laid out as its PDF would be, in the background, a
// moment after typing stops. One at a time; the latest text wins.
let pages: { path: string; text: string; n: number | null } | null = null;
let pagesTimer = 0, pagesBusy = false;
function countPages(delay: number) {
  clearTimeout(pagesTimer);
  pagesTimer = window.setTimeout(async () => {
    if (!doc || countMode !== "pages") return;
    // The whole note: style and spacing live in the frontmatter.
    const path = doc.path, text = currentText();
    if (pages && pages.path === path && pages.text === text) return;
    if (pagesBusy) { countPages(800); return; }
    pagesBusy = true;
    try {
      const r = await svc.call<{ pages: number | null }>("pages", { path, text });
      pages = { path, text, n: r.pages };
    } catch {
      pages = { path, text, n: null };
    } finally {
      pagesBusy = false;
    }
    renderStatus();
  }, delay);
}

function applyEdit(newText: string, cursor: number) {
  cur.editor.applyEdit(newText, cursor);
}

async function editCommand(method: string) {
  const { from, to } = cur.editor.selection();
  const sel = from !== to ? [from, to] : null;
  const r = await svc.call<{ text: string; cursor: number }>(method,
    { text: cur.editor.getText(), cursor: to, ...(method === "edit.footnote" || method === "edit.comment" ? {} : { selection: sel }) });
  applyEdit(r.text, r.cursor);
}

// ── Document details: frontmatter as a form, or as YAML ─────────────────

let detailsFields: Fields = {};
let detailsExtra: string[] = [];
let detailsCite: { csl: string | null; bibliography: string | null } = { csl: null, bibliography: null };
let detailsNotes = "";
let citeStyles: { styles: { file: string; label: string }[]; defaults: Record<string, string>; bib: string | null } | null = null;

async function renderDetails(draw = true) {
  if (!doc) return;
  const d = doc;
  const r = await svc.call<{ fields: Fields; extra: string[]; citation: typeof detailsCite; notes: string }>(
    "frontmatter.get", { text: currentText() });
  if (d !== doc) return;               // another note came to the front meanwhile
  detailsFields = r.fields;
  detailsExtra = r.extra;
  detailsCite = r.citation;
  detailsNotes = r.notes ?? "";
  if (S.citations) {
    citeStyles = await svc.call<NonNullable<typeof citeStyles>>("citations.styles").catch(() => null);
  }
  if (draw) drawDetails();
}

/** Draw Document details in a pane that is not in focus -- the other side,
 *  as a window reopens. The form's state stays the focused note's. */
async function drawPaneDetails(p: Pane) {
  const t = shownTab(p);
  if (!t || t.tool || p === cur) return;
  const r = await svc.call<{ fields: Fields; extra: string[]; citation: typeof detailsCite; notes: string }>(
    "frontmatter.get", { text: tabText(t) }).catch(() => null);
  if (!r || shownTab(p) !== t) return;
  const kept = [detailsFields, detailsExtra, detailsCite, detailsNotes] as const;
  const keptDoc = doc;
  [detailsFields, detailsExtra, detailsCite, detailsNotes] = [r.fields, r.extra, r.citation, r.notes ?? ""];
  doc = t.doc;                         // summary() and the YAML view read it
  try { drawDetails(p.$details); }
  finally { [detailsFields, detailsExtra, detailsCite, detailsNotes] = kept; doc = keptDoc; }
}

const baseName = (p: string) => p.split(/[\\/]/).pop() || p;

/** Set or remove (null) a citation key in the frontmatter. */
async function setCiteField(key: "csl" | "bibliography" | "notes", value: string | null) {
  if (!doc) return;
  const r = await svc.call<{ text: string }>("frontmatter.set", { text: currentText(), fields: { [key]: value } });
  doc.fm = split(r.text).fm;
  onEdit();
  await renderDetails();
}

/** A select whose last option opens a file dialog. */
function citeSelect(label: string, options: [string, string][], current: string,
                    choose: () => Promise<string | null>, set: (v: string) => void): HTMLElement {
  const sel = el("select", { "aria-label": label }) as HTMLSelectElement;
  for (const [value, text] of options) sel.append(el("option", { value, text }));
  sel.value = current;
  sel.addEventListener("change", async () => {
    if (sel.value !== "__choose") { set(sel.value); return; }
    const path = await choose();
    if (path) set(path); else sel.value = current;
  });
  return el("label", { class: "field wide" }, label, sel);
}

function citationFields(): HTMLElement[] {
  if (!citeStyles) return [];
  const { styles, defaults, bib } = citeStyles;
  const byFile = new Map(styles.map((s) => [s.file, s.label]));
  const csl = detailsCite.csl ?? "";
  const styleDefault = defaults[detailsFields.style || ""];
  const cslOptions: [string, string][] = [
    ["", `Default (${styleDefault ? byFile.get(styleDefault) ?? styleDefault : "Chicago author-date"})`],
    ...styles.map((s) => [s.file, s.label] as [string, string]),
  ];
  if (csl && !byFile.has(baseName(csl))) cslOptions.push([csl, baseName(csl)]);
  cslOptions.push(["__choose", "Other .csl file…"]);
  const cslValue = csl && byFile.has(baseName(csl)) ? baseName(csl) : csl;

  const b = detailsCite.bibliography;
  const fromSettings = b !== null && (b === "" || b.toLowerCase() === "true");
  const bibOptions: [string, string][] = [
    ["__none", "None: citekeys stay as typed"],
    ["true", bib ? `From Settings: ${baseName(bib)}` : "From Settings (none chosen yet)"],
  ];
  if (b !== null && !fromSettings) bibOptions.push([b, baseName(b)]);
  bibOptions.push(["__choose", "Another .bib file…"]);
  const bibValue = b === null ? "__none" : fromSettings ? "true" : b;

  return [
    citeSelect("Citation style", cslOptions, cslValue,
      () => choosePath("csl", "Choose a citation style", ""),
      (v) => setCiteField("csl", v || null)),
    citeSelect("Bibliography", bibOptions, bibValue,
      () => choosePath("bib", "Choose a bibliography", b && !fromSettings ? b : bib ?? ""),
      (v) => setCiteField("bibliography", v === "__none" ? null : v)),
  ];
}

function summary(): string {
  const style = { chicago: "Chicago", mla: "MLA" }[detailsFields.style] ?? "No style";
  const spacing = detailsFields.spacing === "single" ? "single-spaced" : "double-spaced";
  return doc?.fm ? `${style}, ${spacing}` : "None yet";
}

function drawDetails(target: HTMLElement = cur.$details) {
  target.innerHTML = "";
  const head = el("div", { class: "details-head" },
    el("button", { class: "disclose", "aria-expanded": String(S.detailsOpen),
      onClick: () => { S.detailsOpen = !S.detailsOpen; drawDetails(); } },
      icon("chevron", 14), "Document details", el("span", { class: "muted", text: summary() })));
  if (S.detailsOpen) {
    const seg = el("div", { class: "seg small", role: "group", "aria-label": "Edit as" });
    for (const [mode, label] of [["form", "Form"], ["yaml", "YAML"]] as const) {
      seg.append(el("button", { text: label, "aria-pressed": String(S.detailsMode === mode),
        onClick: () => { S.detailsMode = mode; drawDetails(); } }));
    }
    head.append(seg);
  }
  target.append(head);
  if (!S.detailsOpen) return;
  if (S.detailsMode === "yaml") {
    const ta = el("textarea", { class: "yaml", spellcheck: "false", "aria-label": "Frontmatter",
      rows: Math.max(6, doc!.fm.split("\n").length + 1),
      onInput: () => {
        let v = ta.value;
        if (v && !v.endsWith("\n")) v += "\n";
        doc!.fm = v;
        onEdit();
      },
      onChange: () => renderDetails() });
    ta.value = doc!.fm || "---\n---\n";
    target.append(el("div", { class: "details-body" }, ta,
      el("p", { class: "muted small", text: "Saved at the top of the note, exactly as the deck shows it." })));
    return;
  }
  const grid = el("div", { class: "details-body grid" });
  const labels: Record<string, string> = { title: "Title", subtitle: "Subtitle", author: "Author",
    course: "Course", instructor: "Instructor", date: "Date" };
  for (const key of ["title", "subtitle", "author", "course", "instructor", "date"]) {
    const input = el("input", { value: detailsFields[key] ?? "",
      onInput: () => setField(key, input.value) });
    grid.append(el("label", { class: "field" }, labels[key], input));
  }
  const segField = (label: string, key: string, options: [string, string][]) => {
    const seg = el("div", { class: "seg", role: "group", "aria-label": label });
    for (const [value, text] of options) {
      seg.append(el("button", { text, "aria-pressed": String((detailsFields[key] || "") === value),
        onClick: () => { setField(key, value, true); } }));
    }
    return el("div", { class: "field" }, label, seg);
  };
  grid.append(segField("Style", "style", [["chicago", "Chicago"], ["mla", "MLA"], ["", "None"]]),
              segField("Spacing", "spacing", [["single", "Single"], ["double", "Double"]]));
  // A Chicago paper's notes go at the foot of each page or, with
  // notes: endnotes, together at the end.
  const chicago = detailsFields.style === "chicago";
  if (chicago) {
    const seg = el("div", { class: "seg", role: "group", "aria-label": "Notes" });
    for (const [value, text] of [["", "Footnotes"], ["endnotes", "Endnotes"]] as const) {
      seg.append(el("button", { text, "aria-pressed": String((detailsNotes === "endnotes" ? "endnotes" : "") === value),
        onClick: () => { detailsNotes = value; setCiteField("notes", value || null); } }));
    }
    grid.append(el("div", { class: "field" }, "Notes", seg));
  }
  // With citations on, the form handles csl: and bibliography: too.
  const handled = new Set([...(S.citations ? ["csl", "bibliography"] : []), ...(chicago ? ["notes"] : [])]);
  const extra = detailsExtra.filter((k) => !handled.has(k));
  if (S.citations) grid.append(...citationFields());
  if (extra.length) {
    grid.append(el("div", { class: "extra" }, icon("list", 14),
      el("span", { text: `${extra.length} more field${extra.length === 1 ? "" : "s"} in this note’s frontmatter: ${extra.join(", ")}` }),
      el("button", { class: "link", text: "Show in YAML", onClick: () => { S.detailsMode = "yaml"; drawDetails(); } })));
  }
  target.append(grid);
}

let fieldTimer = 0;
const fieldQueue: Fields = {};
function setField(key: string, value: string, redraw = false) {
  detailsFields[key] = value;
  fieldQueue[key] = value;
  clearTimeout(fieldTimer);
  fieldTimer = window.setTimeout(async () => {
    const updates = { ...fieldQueue };
    for (const k of Object.keys(fieldQueue)) delete fieldQueue[k];
    if (!doc) return;
    const r = await svc.call<{ text: string }>("frontmatter.set", { text: currentText(), fields: updates });
    doc.fm = split(r.text).fm;
    onEdit();
    if (redraw) drawDetails(); else {
      const m = cur.$details.querySelector(".details-head .muted");
      if (m) m.textContent = summary();
    }
  }, redraw ? 0 : 250);
  if (redraw) drawDetails();
}

// ── Status and crumb ─────────────────────────────────────────────────────

function renderStatus() {
  $status.innerHTML = "";
  if (!doc) return;
  const state = doc.conflict ? "Changed on disk" : doc.saving ? "Saving…"
    : currentText() === doc.saved ? "Saved" : "Edited";
  // Every count reads the same way: a dimmed label, then its number.
  const part = (k: string, v: number | string) =>
    el("span", { class: "count-part" }, el("span", { class: "count-key", text: k }),
      " " + (typeof v === "number" ? v.toLocaleString() : v));
  let label: string | HTMLElement[];
  if (countMode === "off") label = "Count off";
  else if (countMode === "paragraphs") label = [part("Paragraphs", paragraphs)];
  else if (countMode === "pages") {
    const known = pages && pages.path === doc.path ? pages : null;
    label = [part("Pages", !known ? "…" : known.n === null ? "can’t lay out" : known.n)];
  } else if (noteWords) {
    label = [part("Body", bodyWords), part("Footnotes", noteWords), part("Total", words)];
  } else label = [part("Words", words)];
  $status.append(
    el("button", { class: "count" + (countMode === "off" ? " off" : ""),
      title: "Click to count words, paragraphs, pages, or nothing", onClick: cycleCount },
      typeof label === "string" ? el("span", { text: label }) : el("span", { class: "count-parts" }, ...label)),
    el("span", { class: "save-state", text: state }));
}

function renderCrumb() {
  // The tabs name the notes; nothing else takes the editor's place now.
  $crumb.textContent = "";
  if (panes.length) renderTabs();
}

// ── Tool tabs: export preview, spelling, version history ─────────────────
// Each is a tab about one note: opened from it, it sits on the other side
// of a split (making one if needed) and follows that note as it changes.

/** Open the tool for the note in front -- or bring it up if it's open. */
async function openTool(kind: ToolKind) {
  const front = shownTab(cur);
  if (!front || S.view !== "editor") { toast("Open a note first."); return; }
  const d = front.tool ? toolDoc(front) : front.doc;
  const have = toolTabs(d.path).find((t) => t.tool === kind);
  if (have) {
    const p = paneOf(have)!;
    if (shownTab(p) !== have) { stashTab(p); showInPane(p, p.tabs.indexOf(have)); renderTabs(); rememberTabs(); }
    return;
  }
  const t: Tab = { doc: d, state: null, scroll: 0, tool: kind };
  // Beside the note: in the other pane, splitting the window if there's one.
  let to = front.tool ? cur : otherPane(cur);
  if (!to) {
    to = makePane();
    panes.push(to);
    layoutPanes();
  }
  if (to.active >= 0) stashTab(to);
  to.tabs.splice(to.active + 1, 0, t);
  showInPane(to, to.tabs.indexOf(t));
  if (to === cur) { syncDoc(); paneFocused(); }
  renderTabs();
  rememberTabs();
}

/** A tool tab is going: stop its work and let its pages go. */
function dropTool(t: Tab) {
  if (t.pv) { clearTimeout(t.pv.timer); t.pv.urls.forEach((u) => URL.revokeObjectURL(u)); t.pv.urls = []; }
  clearTimeout(t.spellTimer);
  t.view?.remove();
  t.view = undefined;
}

/** Show a tool tab in its pane, in place of the editor. */
function showTool(p: Pane, t: Tab) {
  p.$editorWrap.hidden = true;
  p.$tool.hidden = false;
  const fresh = !t.view;
  if (!t.view) {
    t.view = el("div", { class: "doc tool-view", tabindex: "-1" },
      el("div", { class: "tool-page" + (t.tool === "preview" ? " wide" : "") }));
  }
  if (p.$tool.firstChild !== t.view) p.$tool.replaceChildren(t.view);
  requestAnimationFrame(() => { if (t.view) t.view.scrollTop = t.scroll; });
  if (t.tool === "preview") renderPreview(t);
  else if (t.tool === "spell") renderSpelling(t);
  else if (fresh || t.tool === "history") renderHistory(t);
}

/** The note changed: bring its tools that are on show up to date. */
function refreshTools(path: string) {
  for (const t of toolTabs(path)) {
    if (!isShown(t)) continue;
    if (t.tool === "preview") schedulePreview(t);
    else if (t.tool === "spell") {
      clearTimeout(t.spellTimer);
      t.spellTimer = window.setTimeout(() => renderSpelling(t), 1200);
    }
  }
}

/** Bring the note a tool tab is about to the front -- opening it on the
 *  other side if it isn't open -- and give back its pane's editor. */
async function noteEditor(t: Tab): Promise<Editor | null> {
  const d = toolDoc(t);
  let h = holders(d.path)[0];
  if (!h) {
    const tp = paneOf(t);
    const side = (tp && otherPane(tp)) ?? tp;
    if (!side) return null;
    focusPane(side);
    await openNote(d.path, "tab");
    h = holders(d.path)[0];
    if (!h) return null;
  }
  const p = paneOf(h)!;
  focusPane(p);
  if (shownTab(p) !== h) await switchTab(p.tabs.indexOf(h));
  return p.editor;
}

/** A tool's page, emptied for drawing. The tab names it; there's no
 *  heading row. */
function toolPage(t: Tab): HTMLElement {
  const page = t.view!.firstElementChild as HTMLElement;
  page.replaceChildren();
  return page;
}

// ── Preview export ────────────────────────────────────────────────────────
// The note's pages as its PDF would print them -- style, spacing, notes
// and all -- redrawn a moment after typing stops. Pages are typst's SVGs,
// each in an <img> so their ids can't collide.

function renderPreview(t: Tab) {
  // Already drawn: just bring it up to date, keeping the pages (and the
  // scroll) rather than flashing an empty page.
  if (t.view!.querySelector(".preview-pages")) { schedulePreview(t, 0); return; }
  const page = toolPage(t);
  page.append(el("p", { class: "muted preview-state", text: "Laying out…" }), el("div", { class: "preview-pages" }));
  if (t.pv) t.pv.shown = null;
  schedulePreview(t, 0);
}

function schedulePreview(t: Tab, delay = 1200) {
  const pv = (t.pv ??= { shown: null, busy: false, timer: 0, urls: [] });
  clearTimeout(pv.timer);
  pv.timer = window.setTimeout(async () => {
    if (!isShown(t) || !t.view) return;
    const d = toolDoc(t), path = d.path, text = noteText(d);
    if (pv.shown === text) return;
    if (pv.busy) { schedulePreview(t, 600); return; }
    pv.busy = true;
    const state = t.view.querySelector<HTMLElement>(".preview-state");
    try {
      const r = await svc.call<{ pages: string[] | null }>("preview", { path, text });
      const box = t.view?.querySelector<HTMLElement>(".preview-pages");
      if (!box) return;
      if (!r.pages) {
        if (state) { state.hidden = false; state.textContent = "Can’t lay this note out."; }
        return;
      }
      // Swap the pages in place, so the view keeps its scroll.
      const urls = r.pages.map((svg) => URL.createObjectURL(new Blob([svg], { type: "image/svg+xml" })));
      const imgs = [...box.querySelectorAll("img")];
      urls.forEach((u, i) => {
        if (imgs[i]) imgs[i].src = u;
        else box.append(el("img", { class: "preview-page", src: u, alt: `Page ${i + 1}` }));
      });
      imgs.slice(urls.length).forEach((img) => img.remove());
      const old = pv.urls;
      pv.urls = urls;
      setTimeout(() => old.forEach((u) => URL.revokeObjectURL(u)), 1000);
      if (state) state.hidden = true;
      // The page count, where the heading used to give it: on the tab.
      const tab = paneOf(t)?.$tabs.querySelector<HTMLElement>(".tab.on.tool-tab");
      if (tab) tab.title = `${TOOL_NAME.preview} of ${t.doc.name}: ${urls.length} page${urls.length === 1 ? "" : "s"}`;
      pv.shown = text;
    } catch {
      if (state) { state.hidden = false; state.textContent = "Can’t lay this note out."; }
    } finally {
      pv.busy = false;
    }
  }, delay);
}

function goToLine(line: number) {
  cur.editor.goToLine(line);
}

type Version = { version: string; when: string; label: string; words: number; same_as_text: boolean };

async function renderHistory(t: Tab) {
  const d = toolDoc(t);
  const text = noteText(d);
  const open = holders(d.path).length > 0;
  const [versions, counts] = await Promise.all([
    svc.call<Version[]>("history.list", { path: d.path, text }),
    svc.call<{ words: number }>("counts", { text: split(text).body }).catch(() => ({ words: 0 })),
  ]);
  if (!t.view) return;
  const keep = t.view.scrollTop;
  const page = toolPage(t);
  const nowWords = counts.words;
  const rows = [{ label: open ? "Now, in the editor" : "Now, as saved", words: nowWords, version: "", same_as_text: true } as Version,
    ...versions];
  const sel = (t.sel = Math.min(t.sel ?? 0, rows.length - 1));
  const list = el("div", { class: "versions" });
  rows.forEach((v, i) => {
    const delta = v.words - nowWords;
    const right = i === 0 ? `${nowWords.toLocaleString()} words`
      : v.same_as_text ? "same as now"
      : `${v.words.toLocaleString()} words (${delta >= 0 ? "+" : "−"}${Math.abs(delta).toLocaleString()})`;
    list.append(el("button", { class: "version" + (i === sel ? " on" : ""), "aria-pressed": String(i === sel),
      onClick: () => { t.sel = i; renderHistory(t); } },
      el("span", { text: v.label }), el("span", { class: "muted", text: right })));
  });
  page.append(list);
  const preview = el("div", { class: "preview" });
  page.append(preview);
  t.view.scrollTop = keep;
  if (sel === 0) {
    preview.append(el("p", { class: "muted", text: versions.length
      ? "The text as it stands. Choose an earlier version to see where it differs. Versions are kept on this computer."
      : "No earlier versions yet. One is kept on this computer when you open a note, when you leave it, and every few minutes while you write." }));
    return;
  }
  const v = rows[sel];
  const old = (await svc.call<{ text: string }>("history.read", { version: v.version })).text;
  if (old === text) {
    preview.append(el("p", { class: "muted", text: "Identical to the text as it stands." }));
  } else {
    const a = old.split("\n"), b = text.split("\n");
    let first = 0;
    while (first < Math.min(a.length, b.length) && a[first] === b[first]) first++;
    preview.append(el("p", { class: "muted small", text: first ? "From the first difference:" : "From the top:" }),
      el("div", { class: "serif", text: a.slice(Math.max(first - 1, 0), first + 7).join("\n") }));
  }
  page.append(el("div", { class: "row-btns" },
    el("button", { class: "btn", text: "Restore", onClick: async () => {
      const ed = await noteEditor(t);
      if (!ed || !doc) return;
      const { fm, body } = split(old);
      doc.fm = fm;
      ed.applyEdit(body, 0);
      renderDetails();
      toast(`Restored the version from ${v.label}. ${MOD}Z to undo.`);
      t.sel = 0;
      renderHistory(t);
    } }),
    el("button", { class: "btn quiet", text: "Restore as a copy", onClick: async () => {
      try {
        const n = await svc.call<Note>("history.restore_copy", { path: toolDoc(t).path, version: v.version });
        toast(`Restored as “${n.name}”.`);
        refreshList();
      } catch (e) { fail(e); }
    } })));
}

/** Where word occurs in text, as a whole word (letters either side don't
 *  count, accented ones included). */
function wordPattern(word: string): RegExp {
  const esc = word.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  return new RegExp(`(?<![\\p{L}\\p{M}'’])${esc}(?![\\p{L}\\p{M}'’])`, "gu");
}

async function renderSpelling(t: Tab) {
  const d = toolDoc(t);
  const text = split(noteText(d)).body;
  let r: { misspelled: string[]; suggestions: Record<string, string[]> } | null = null, err = "";
  try {
    r = await svc.call("spell.check", { text, lang: S.spellLang });
  } catch (e) {
    err = e instanceof Error ? e.message : String(e);
  }
  if (!t.view) return;
  const keep = t.view.scrollTop;
  const page = toolPage(t);
  if (!r) { page.append(el("p", { class: "muted", text: err })); return; }
  // The note's underlines, where it's on show, match the list.
  const shown = holders(d.path).find(isShown);
  if (shown) paneOf(shown)!.editor.setMisspelled(S.spellUnderline ? r.misspelled : []);
  // In the order they appear, as the terminal's spell check goes.
  const found = r.misspelled
    .map((word) => ({ word, at: [...text.matchAll(wordPattern(word))].map((m) => m.index!) }))
    .filter((w) => w.at.length)
    .sort((a, b) => a.at[0] - b.at[0]);
  if (!found.length) {
    page.append(el("p", { class: "muted", text: "No misspellings found." }));
    return;
  }
  for (const { word, at } of found) {
    const sugg = r.suggestions[word.toLowerCase()] ?? [];
    let next = 0;
    // The word itself: each click goes to its next occurrence in the note.
    const where = el("span", { class: "spell-where",
      text: at.length > 1 ? `1 of ${at.length}` : "Show" });
    const jump = el("button", { class: "spell-word",
      title: at.length > 1 ? "Show the next place it appears" : "Show in the note", onClick: async () => {
      const ed = await noteEditor(t);
      if (!ed) return;
      const here = [...ed.getText().matchAll(wordPattern(word))].map((m) => m.index!);
      if (!here.length) return;
      const i = next % here.length;
      next++;
      ed.select(here[i], here[i] + word.length);
      ed.focus();
      if (here.length > 1) where.textContent = `${i + 1} of ${here.length}`;
    } }, el("span", { class: "spell-text", text: word }), where, icon("chevron", 13));
    page.append(el("div", { class: "spell" },
      el("div", { class: "spell-head" }, jump,
        el("button", { class: "btn quiet small", text: "Add to dictionary", onClick: async () => {
          await svc.call("spell.add", { word, lang: S.spellLang }).catch(fail);
          renderSpelling(t);
          scheduleSpelling(0);
        } })),
      sugg.length
        ? el("div", { class: "spell-sugg" },
            el("span", { class: "spell-label", text: "Replace with" }),
            ...sugg.slice(0, 5).map((s) => el("button", { class: "chip", text: s, onClick: async () => {
              const ed = await noteEditor(t);
              if (!ed) return;
              ed.applyEdit(ed.getText().replace(wordPattern(word), s), ed.selection().to);
              renderSpelling(t);
            } })))
        : el("div", { class: "spell-label", text: "No suggestions" })));
  }
  t.view.scrollTop = keep;
}

// ── Find and replace ─────────────────────────────────────────────────────

function openFind() {
  if (S.view !== "editor") return;
  $findBar.innerHTML = "";
  $findBar.hidden = false;
  let matches: number[] = [];
  let at = -1;
  const status = el("span", { class: "muted small" });
  const q = el("input", { type: "search", placeholder: "Find", "aria-label": "Find" });
  const rep = el("input", { type: "text", placeholder: "Replace with", "aria-label": "Replace with" });
  const show = () => {
    status.textContent = !q.value ? "" : matches.length ? `${at + 1} of ${matches.length}` : "No matches";
    if (at >= 0) {
      cur.editor.select(matches[at], matches[at] + q.value.length);
      q.focus();
    }
  };
  const search = async () => {
    matches = q.value ? await svc.call<number[]>("find", { text: cur.editor.getText(), query: q.value }) : [];
    at = matches.length ? Math.max(0, matches.findIndex((m) => m >= cur.editor.selection().from)) : -1;
    show();
  };
  const step = (d: number) => { if (matches.length) { at = (at + d + matches.length) % matches.length; show(); } };
  q.addEventListener("input", search);
  q.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); step(e.shiftKey ? -1 : 1); } });
  $findBar.append(q, status,
    el("button", { class: "btn quiet small", text: "Next", onClick: () => step(1) }), rep,
    el("button", { class: "btn quiet small", text: "Replace all", onClick: async () => {
      if (!q.value) return;
      const r = await svc.call<{ text: string; count: number }>("replace.all",
        { text: cur.editor.getText(), query: q.value, replacement: rep.value });
      applyEdit(r.text, cur.editor.selection().to);
      toast(`Replaced ${r.count} occurrence${r.count === 1 ? "" : "s"}.`);
      search();
    } }),
    el("button", { class: "icon-btn plain", "aria-label": "Close find", onClick: closeFind }, icon("close", 14)));
  q.focus();
}
function closeFind() { $findBar.hidden = true; cur.editor.focus(); }

// ── Overlays: palette, dialogs ───────────────────────────────────────────

type Layer = { content: HTMLElement; top: boolean; modal: boolean };
const layers: Layer[] = [];

/** Show a dialog. One opened from another -- a confirmation from Settings
 *  -- goes on top, and closing it brings back the one beneath. */
/** Moves a dialog's contents into a scrolling body inside it, so a long
 *  dialog's text can fade at its edges (see fadeEdges) while the dialog's
 *  own rounded edges stay put. */
function scrollBody(dialog: HTMLElement): HTMLElement {
  const body = el("div", { class: "dialog-body" });
  body.append(...dialog.childNodes);
  dialog.append(body);
  dialog.classList.add("scrolls");
  return dialog;
}

function overlay(content: HTMLElement, opts: { top?: boolean; modal?: boolean } = {}): () => void {
  const o = document.getElementById("overlay")!;
  const layer: Layer = { content, top: !!opts.top, modal: !!opts.modal };
  layers.push(layer);
  const show = (l: Layer) => {
    o.replaceChildren(l.content);
    o.className = l.top ? "top" : "";
    o.hidden = false;
    // Take the keyboard, so Escape reaches the overlay and typing can't go
    // to the note behind it. A dialog that focuses a field or button of its
    // own (right after this returns) keeps that focus.
    l.content.tabIndex = -1;
    l.content.focus();
  };
  const close = () => {
    const i = layers.indexOf(layer);
    if (i < 0) return;                         // already closed
    layers.splice(i, 1);
    if (i < layers.length) return;             // it was under another: nothing to redraw
    if (layers.length) { show(layers[layers.length - 1]); return; }
    o.hidden = true;
    o.replaceChildren();
    if (S.view === "editor") cur.editor.focus();
  };
  const closeTop = () => { const t = layers[layers.length - 1]; if (t && !t.modal) closers.get(t)?.(); };
  closers.set(layer, close);
  o.onclick = (e) => { if (e.target === o) closeTop(); };
  o.onkeydown = (e) => { if (e.key === "Escape") { e.preventDefault(); closeTop(); } };
  show(layer);
  return close;
}
const closers = new WeakMap<Layer, () => void>();

type Command = { id: string; label: string; run: () => void; when?: () => boolean };

/** The palette works on the note in front of you, as on the deck; the
 *  rest of the app is reached through its own buttons and menus. */
function commands(): Command[] {
  return [
    { id: "export-pdf", label: "Export as PDF", run: () => runExport("pdf") },
    { id: "export-docx", label: "Export as Word document", run: () => runExport("docx") },
    { id: "find", label: "Find and replace", run: openFind },
    { id: "citation", label: "Insert citation", run: insertCitation, when: () => S.citations },
    { id: "comment", label: "Insert comment", run: () => editCommand("edit.comment").catch(fail) },
    { id: "footnote", label: "Insert footnote", run: () => editCommand("edit.footnote").catch(fail) },
    { id: "copy-markdown", label: "Copy as Markdown", run: copyMarkdown },
    { id: "table", label: "Insert table", run: () => cur.editor.insertTable() },
    { id: "spell", label: "Spell check", run: () => openTool("spell") },
    { id: "history", label: "Version history", run: () => openTool("history") },
    { id: "outline", label: "Outline", run: openOutline },
    { id: "fold-all", label: "Collapse all headings", run: () => cur.editor.foldHeadings(true) },
    { id: "unfold-all", label: "Expand all headings", run: () => cur.editor.foldHeadings(false) },
    { id: "preview", label: "Preview export", run: () => openTool("preview") },
    { id: "keys", label: "Keybindings", run: showKeyGuide },
    { id: "markdown", label: "Markdown reference", run: showMarkdownRef },
    // As the deck's palette has it (^⇧W there; no default key here, where
    // ⌘⇧W / Ctrl+Shift+W closes the window). Hotkeys can give it one.
    { id: "count", label: "Toggle count", run: cycleCount },
  ];
}

/** Palette commands that work with no note open too: the two guides. */
const NO_NOTE_NEEDED = new Set(["keys", "markdown"]);

/** Actions that are not about the note -- so not in the palette -- but
 *  still have a hotkey Settings can change. */
function appActions(): Command[] {
  return [
    { id: "sidebar", label: "Show or hide sidebar", run: () => toggleSidebar() },
    { id: "split-right", label: "Split right", run: () => splitView("row") },
    { id: "split-down", label: "Split down", run: () => splitView("column") },
    { id: "unsplit", label: "One document", run: unsplit },
    { id: "focus-other", label: "Focus the other side", run: focusOtherPane },
    { id: "back", label: "Back", run: () => tabHistory(-1) },
    { id: "forward", label: "Forward", run: () => tabHistory(1) },
  ];
}
/** Everything a hotkey can be set for: the palette's commands, then these. */
function bindables(): Command[] { return [...commands(), ...appActions()]; }

// As on the deck (^F, ^R, ^G, ^K, ^/), where a terminal allows it.
// Outline has none: ⌘L can lock a Mac. (The deck keeps ^L.)
const DEFAULT_KEYS: Record<string, string> = {
  find: "Mod+F", citation: "Mod+R", footnote: "Mod+K", comment: "Mod+/",
  keys: "Mod+G",
  "copy-markdown": "Mod+Shift+C",
  // As in Finder and Notes on a Mac.
  sidebar: isMac ? "Mod+Ctrl+S" : "Mod+\\",
  // As in Obsidian: ⌘⌥← / ⌘⌥→, and Ctrl+Alt+Left / Right on Windows.
  back: "Mod+Alt+Left",
  forward: "Mod+Alt+Right",
};

/** Each command's combination: the default, unless Settings changed it. */
function keyFor(id: string): string {
  return id in S.keys ? S.keys[id] : DEFAULT_KEYS[id] ?? "";
}

/** A hotkey pressed anywhere -- before the editor sees it, so a binding
 *  wins over the editor's own. */
function onCommandKey(e: KeyboardEvent) {
  if (!document.getElementById("overlay")!.hidden) return;
  const combo = comboFromEvent(e);
  if (!combo) return;
  // The app's own actions work with or without a note open.
  const action = appActions().find((c) => keyFor(c.id) === combo);
  if (action) { e.preventDefault(); e.stopPropagation(); action.run(); return; }
  const help = commands().find((c) => NO_NOTE_NEEDED.has(c.id) && keyFor(c.id) === combo);
  if (help) { e.preventDefault(); e.stopPropagation(); help.run(); return; }
  if (S.view !== "editor" || !doc) return;
  const cmd = commands().find((c) => keyFor(c.id) === combo);
  if (!cmd || (cmd.when && !cmd.when())) return;
  e.preventDefault();
  e.stopPropagation();
  cmd.run();
}

// ── Windows and the menu bar ─────────────────────────────────────────────

async function newWindow(note?: string) {
  if (!("__TAURI_INTERNALS__" in window)) return;
  if (note) {
    // A note moves to the new window rather than being open in two.
    for (const t of [...holders(note), ...toolTabs(note)]) {
      const p = paneOf(t);
      if (p && !(await closeTab(p.tabs.indexOf(t), p))) return;
    }
  }
  const { invoke } = await import("@tauri-apps/api/core");
  await invoke("window_new", { note: note ?? null }).catch(fail);
}

async function closeWindow() {
  if (!("__TAURI_INTERNALS__" in window)) return;
  const { getCurrentWindow } = await import("@tauri-apps/api/window");
  getCurrentWindow().close();
}

/** Undo or redo in whatever has focus: the editor's own history, or a
 *  field's. (The menu's Undo would otherwise reach only the webview's.) */
function undoRedo(redo: boolean) {
  if (cur.editor.view.hasFocus) {
    import("@codemirror/commands").then((c) => (redo ? c.redo : c.undo)(cur.editor.view));
  } else document.execCommand(redo ? "redo" : "undo");
}

/** Run a command from the Mac menu bar. */
function runMenu(id: string) {
  const overlayOpen = !document.getElementById("overlay")!.hidden;
  if (id === "undo" || id === "redo") { undoRedo(id === "redo"); return; }
  if (overlayOpen) return;                 // a dialog is up: leave it be
  const needsNote = (f: (path: string) => unknown) => () => {
    if (doc && S.view === "editor") f(doc.path); else toast("Open a note first.");
  };
  const inEditor = (f: () => unknown) => () => { if (cur.editor.view.hasFocus) f(); };
  const actions: Record<string, () => unknown> = {
    settings: openSettings,
    "new-note": newNote,
    "new-tab": () => quickOpen("tab"),
    "open-note": () => quickOpen("here"),
    "new-window": () => newWindow(),
    "close-tab": closeActiveTab,
    "close-window": closeWindow,
    save: () => save(doc?.conflict ?? false).then(renderBanner),
    rename: needsNote(renameNote),
    duplicate: needsNote(duplicateNote),
    reveal: needsNote((path) => svc.call("files.reveal", { path })),
    trash: needsNote(trashNote),
    bold: inEditor(() => cur.editor.formatInCell("bold") || editCommand("edit.bold").catch(fail)),
    italic: inEditor(() => cur.editor.formatInCell("italic") || editCommand("edit.italic").catch(fail)),
    sidebar: () => toggleSidebar(),
    palette: openPalette,
    "fold-all": () => cur.editor.foldHeadings(true),
    "unfold-all": () => cur.editor.foldHeadings(false),
    "next-tab": () => cycleTab(1),
    "split-right": () => splitView("row"),
    "split-down": () => splitView("column"),
    unsplit,
    "focus-other": focusOtherPane,
    "prev-tab": () => cycleTab(-1),
    "zoom-in": () => stepZoom(1),
    "zoom-out": () => stepZoom(-1),
    "zoom-reset": () => stepZoom(0),
    help: () => import("@tauri-apps/plugin-opener")
      .then((o) => o.openUrl("https://github.com/charleskcisco/folio-software")).catch(fail),
  };
  if (actions[id]) { actions[id](); return; }
  const cmd = commands().find((c) => c.id === id);
  if (!cmd) return;
  if (cmd.when && !cmd.when()) return;
  if ((S.view !== "editor" || !doc) && !NO_NOTE_NEEDED.has(cmd.id)) { toast("Open a note first."); return; }
  cmd.run();
}

/** A hotkey as the menu bar writes it: "Mod+Shift+K" -> "CmdOrCtrl+Shift+K". */
function menuAccelerator(combo: string): string | null {
  if (!combo) return null;
  const names: Record<string, string> = {
    ",": "Comma", ".": "Period", "/": "Slash", "\\": "Backslash", ";": "Semicolon", "'": "Quote",
    "[": "BracketLeft", "]": "BracketRight", "-": "Minus", "=": "Equal", "`": "Backquote",
    Up: "ArrowUp", Down: "ArrowDown", Left: "ArrowLeft", Right: "ArrowRight",
  };
  return combo.split("+").map((p) => p === "Mod" ? "CmdOrCtrl" : names[p] ?? p).join("+");
}

/** Give the menu bar the commands' current hotkeys, and say which apply. */
async function syncMenu() {
  if (!isMac || !("__TAURI_INTERNALS__" in window)) return;
  const { invoke } = await import("@tauri-apps/api/core");
  await invoke("menu_sync", { items: bindables().map((c) => ({
    id: c.id, accelerator: menuAccelerator(keyFor(c.id)), enabled: !c.when || c.when(),
  })) }).catch(() => {});
}

// ── Pickers: the palette, citations, the outline ─────────────────────────

type PickItem<T = unknown> = {
  label: string; hint?: string; indent?: number; run: () => void;
  sub?: string;        // a second, smaller line
  search?: string;     // what typing matches, when more than the label
  data?: T;
};

/** Lower case without accents, so "abel" finds Ábel. */
const fold = (s: string) => s.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase();

/** A search box over a list, as the palette is: typing ranks the items
 *  the way Folio ranks everything; arrows, Page Up/Down and Enter. */
function picker<T>(o: {
  label: string; placeholder: string; items: PickItem<T>[]; empty: string; limit?: number;
  wide?: boolean; footer?: HTMLElement;
  /** A key on the highlighted item other than plain Enter; true if handled. */
  onKey?: (item: PickItem<T>, e: KeyboardEvent) => boolean;
}) {
  const input = el("input", { type: "text", placeholder: o.placeholder, "aria-label": o.placeholder });
  const list = el("div", { class: "palette-list", role: "listbox" });
  let sel = 0;
  let shown: PickItem<T>[] = [];
  let rows: HTMLElement[] = [];
  // Scrolling the list moves rows under a still pointer, and WebKit then
  // reports the pointer as moving: only a real move takes the highlight.
  let pointer = "";
  const highlight = (i: number, scroll = true) => {
    rows[sel]?.classList.remove("on");
    sel = Math.max(0, Math.min(i, rows.length - 1));
    const row = rows[sel];
    if (!row) return;
    row.classList.add("on");
    if (!scroll) return;
    if (row.offsetTop < list.scrollTop) list.scrollTop = row.offsetTop - 6;
    else if (row.offsetTop + row.offsetHeight > list.scrollTop + list.clientHeight)
      list.scrollTop = row.offsetTop + row.offsetHeight - list.clientHeight + 6;
  };
  const draw = () => {
    const q = fold(input.value);
    shown = o.items.map((it, i) => ({ it, i, r: rank(q, fold(it.search ?? it.label)) }))
      .filter((x) => x.r !== null).sort((a, b) => a.r! - b.r! || a.i - b.i)
      .map((x) => x.it).slice(0, o.limit ?? 500);
    list.innerHTML = "";
    rows = shown.map((it, i) => el("button", { class: "palette-row" + (it.sub ? " two-line" : ""), tabindex: "-1",
      style: it.indent ? `padding-left: ${11 + it.indent * 16}px` : "",
      onClick: () => { close(); it.run(); },
      onMousemove: (e: MouseEvent) => {
        const at = `${e.screenX},${e.screenY}`;
        if (at === pointer) return;
        pointer = at;
        if (i !== sel) highlight(i, false);
      } },
      it.sub
        ? el("span", { class: "two-line-text" }, el("span", { class: "pick-title", text: it.label }),
            el("span", { class: "pick-sub muted", text: it.sub }))
        : el("span", { text: it.label }),
      el("span", { class: "muted", text: it.hint ?? "" })));
    list.append(...rows);
    if (!shown.length) list.append(el("div", { class: "none", text: input.value ? "Nothing matches." : o.empty }));
    list.scrollTop = 0;
    sel = 0;
    highlight(0);
  };
  input.addEventListener("input", draw);
  input.addEventListener("keydown", (e) => {
    const page = Math.max(1, Math.floor(list.clientHeight / (rows[0]?.offsetHeight || 36)) - 1);
    const moves: Record<string, number> = { ArrowDown: 1, ArrowUp: -1, PageDown: page, PageUp: -page };
    if (e.key in moves) { e.preventDefault(); highlight(sel + moves[e.key]); }
    if (e.key === "Home" && !input.value) { e.preventDefault(); highlight(0); }
    if (e.key === "End" && !input.value) { e.preventDefault(); highlight(rows.length - 1); }
    if (e.key === "Enter" && shown[sel] && o.onKey && (e.metaKey || e.ctrlKey || e.altKey || e.shiftKey)) {
      const it = shown[sel];
      e.preventDefault();
      close();
      if (!o.onKey(it, e)) it.run();
      return;
    }
    if (e.key === "Enter" && shown[sel]) { e.preventDefault(); close(); shown[sel].run(); }
  });
  const close = overlay(el("div", { class: "palette" + (o.wide ? " wide" : ""), role: "dialog", "aria-label": o.label },
    el("label", { class: "palette-input" }, icon("search", 16), input), list, o.footer ?? ""), { top: true });
  draw();
  input.focus();
  // Windows' webview can hand focus back to the button that opened this
  // once its click finishes; take it again then, so typing searches.
  const refocus = () => {
    if (input.isConnected && !document.activeElement?.closest(".palette")) input.focus();
  };
  requestAnimationFrame(refocus);
  setTimeout(refocus, 120);
}

function openPalette() {
  if (S.view !== "editor" || !doc) { toast("Open a note to use commands."); return; }
  picker({
    label: "Commands", placeholder: "Type a command", empty: "No commands.",
    items: commands().filter((c) => !c.when || c.when()).map((c) => ({
      label: c.label, hint: keyFor(c.id) ? formatCombo(keyFor(c.id)) : "", run: c.run,
    })),
  });
}

async function openOutline() {
  if (!doc) return;
  const heads = await svc.call<{ line: number; level: number; title: string }[]>("outline", { text: cur.editor.getText() });
  picker({
    label: "Outline", placeholder: "Go to heading", empty: "No headings yet.",
    items: heads.map((h) => ({ label: h.title, indent: h.level - 1, run: () => goToLine(h.line) })),
  });
}

function prompt(title: string, label: string, initial: string, okText: string): Promise<string | null> {
  return new Promise((resolve) => {
    const input = el("input", { value: initial, "aria-label": label });
    const done = (v: string | null) => { close(); resolve(v); };
    input.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); done(input.value.trim() || null); } });
    const close = overlay(el("div", { class: "dialog", role: "dialog", "aria-label": title },
      el("h2", { text: title }), el("label", { class: "field" }, label, input),
      el("div", { class: "row-btns end" },
        el("button", { class: "btn quiet", text: "Cancel", onClick: () => done(null) }),
        el("button", { class: "btn", text: okText, onClick: () => done(input.value.trim() || null) }))));
    input.focus();
    input.select();
  });
}

function confirmDialog(title: string, text: string, okText: string): Promise<boolean> {
  return new Promise((resolve) => {
    const done = (v: boolean) => { close(); resolve(v); };
    const ok = el("button", { class: "btn danger", text: okText, onClick: () => done(true) });
    const close = overlay(el("div", { class: "dialog", role: "dialog", "aria-label": title },
      el("h2", { text: title }), el("p", { text }),
      el("div", { class: "row-btns end" },
        el("button", { class: "btn quiet", text: "Cancel", onClick: () => done(false) }), ok)));
    ok.focus();
  });
}

// ── Note commands ────────────────────────────────────────────────────────

async function newNote() {
  const name = await prompt("New note", "Name", "", "Create");
  if (!name) return;
  try {
    const n = await svc.call<Note>("notes.create", { name });
    await refreshList();
    await openNote(n.path);
  } catch (e) { fail(e); }
}

function noteName(path: string): string {
  return S.allNotes.find((n) => n.path === path)?.name ?? path.split(/[\\/]/).pop()!.replace(/\.md$/, "");
}

async function renameNote(path: string) {
  const old = noteName(path);
  const name = await prompt("Rename note", "Name", old, "Rename");
  if (!name || name === old) return;
  const open = holders(path)[0];
  if (open && !(await saveDoc(open.doc, tabText(open)))) return;
  try {
    const n = await svc.call<Note>("notes.rename", { path, name });
    await relocated(path, n);
    await refreshList();
  } catch (e) { fail(e); }
}

async function duplicateNote(path: string) {
  const open = holders(path)[0];
  if (open) await saveDoc(open.doc, tabText(open));
  try {
    const r = await svc.call<{ name: string }>("notes.duplicate", { path });
    toast(`Copied to “${r.name}”.`);
    refreshList();
  } catch (e) { fail(e); }
}

async function pinNote(path: string, pinned: boolean) {
  await svc.call("notes.pin", { path, pinned }).catch(fail);
  refreshList();
}

async function trashNote(path: string) {
  const name = noteName(path);
  for (const t of [...holders(path), ...toolTabs(path)]) {
    const p = paneOf(t);
    if (p && !(await closeTab(p.tabs.indexOf(t), p))) return;
  }
  try {
    await svc.call("notes.trash", { path });
    toast(`Moved “${name}” to the trash.`);
    refreshList();
  } catch (e) { fail(e); }
}

type MenuAction = { label: string; run: () => void } | "-";

/** Right-click on a note: the platform's own menu in the app; drawn in
 *  the page when running in a browser for development. */
async function noteMenu(n: Note, e: MouseEvent) {
  e.preventDefault();
  await popupMenu([
    { label: "Open in New Tab", run: () => openNote(n.path, "tab") },
    ...("__TAURI_INTERNALS__" in window ? [{ label: "Open in New Window", run: () => newWindow(n.path) }] : []),
    "-",
    { label: n.pinned ? "Unpin" : "Pin", run: () => pinNote(n.path, !n.pinned) },
    { label: "Rename…", run: () => renameNote(n.path) },
    { label: "Duplicate", run: () => duplicateNote(n.path) },
    "-",
    { label: `Show in ${isMac ? "Finder" : "File Explorer"}`, run: () => svc.call("files.reveal", { path: n.path }) },
    "-",
    { label: "Move to Trash", run: () => trashNote(n.path) },
  ], e);
}

/** A right-click menu: the platform's own in the app; drawn in the page
 *  when running in a browser for development. */
async function popupMenu(actions: MenuAction[], e: MouseEvent) {
  if ("__TAURI_INTERNALS__" in window) {
    const { Menu, MenuItem, PredefinedMenuItem } = await import("@tauri-apps/api/menu");
    const items = await Promise.all(actions.map((a) => a === "-"
      ? PredefinedMenuItem.new({ item: "Separator" })
      : MenuItem.new({ text: a.label, action: () => a.run() })));
    await (await Menu.new({ items })).popup();
    return;
  }
  const menu = el("div", { class: "context-menu", role: "menu", style: `left: ${e.clientX}px; top: ${e.clientY}px` },
    ...actions.map((a) => a === "-" ? el("div", { class: "context-sep" })
      : el("button", { role: "menuitem", text: a.label, onClick: () => { menu.remove(); a.run(); } })));
  document.body.append(menu);
  const away = (ev: Event) => {
    if (ev instanceof KeyboardEvent && ev.key !== "Escape") return;
    if (ev.target instanceof Node && menu.contains(ev.target)) return;
    menu.remove();
    window.removeEventListener("mousedown", away, true);
    window.removeEventListener("keydown", away, true);
  };
  window.addEventListener("mousedown", away, true);
  window.addEventListener("keydown", away, true);
}

type BibItem = { key: string; type: string; title: string; year: string; authors: string;
                 note: string; short: string; bib: string };

/** Whether the cursor is inside an inline footnote, ^[ … ]. */
function inInlineNote(text: string, pos: number): boolean {
  let depth = 0;
  for (let i = pos - 1; i >= 0; i--) {
    const c = text[i];
    if (c === "\n" && text[i - 1] === "\n") return false;     // a paragraph break ends it
    if (c === "]") depth++;
    else if (c === "[") {
      if (depth === 0) return text[i - 1] === "^";
      depth--;
    }
  }
  return false;
}

/** Insert a citation, the way the obsidian-citekey plugin does: the key,
 *  a full or short Chicago note, or a bibliography entry. */
async function insertCitation() {
  const r = await svc.call<{ file: string | null; error: string | null; entries: BibItem[]; recent: string[] }>("bib.entries");
  if (!r.entries.length) {
    toast(!r.file ? "No .bib file yet. Choose one in Settings → Citations."
      : r.error === "not_exists" ? "The chosen .bib file is missing. Choose another in Settings."
      : `Couldn't read the .bib file${r.error && r.error !== "no_entries" ? `: ${r.error}` : "."}`);
    return;
  }
  const order = new Map(r.recent.map((k, i) => [k, i]));
  const entries = [...r.entries].sort((a, b) =>
    (order.get(a.key) ?? 1e9) - (order.get(b.key) ?? 1e9));       // recent first; stable otherwise
  const note = (text: string) => {
    const { to } = cur.editor.selection();
    cur.editor.insert(inInlineNote(cur.editor.getText(), to) ? text : `^[${text}]`);
  };
  const use = (b: BibItem, text: string) => {
    if (text === "note") note(b.note);
    else if (text === "short") note(b.short);
    else if (text === "bib") cur.editor.insert(b.bib);
    else {
      cur.editor.insert(`@${b.key}`);
      // A bare citekey needs bibliography: for an export to resolve it;
      // a note without one gets the .bib chosen in Settings.
      svc.call<{ citation: { bibliography: string | null } }>("frontmatter.get", { text: currentText() })
        .then((fm) => { if (fm.citation.bibliography === null) return setCiteField("bibliography", "true"); })
        .catch(() => {});
    }
    svc.call("bib.used", { key: b.key }).catch(() => {});
  };
  const k = (keys: string, what: string) => el("span", { class: "pick-hint" }, el("b", { text: keys }), ` ${what}`);
  const mod = isMac ? "⌘" : "Ctrl+", alt = isMac ? "⌥" : "Alt+", shift = isMac ? "⇧" : "Shift+";
  picker<BibItem>({
    label: "Insert citation", placeholder: "Search by title, author, year or key", empty: "No citations.",
    limit: 200, wide: true,
    items: entries.map((b) => ({
      label: b.title, data: b,
      sub: [b.key, b.year, b.authors].filter(Boolean).join("  ·  "),
      search: `${b.title} ${b.authors} ${b.year} ${b.key}`,
      run: () => use(b, "key"),
    })),
    footer: el("div", { class: "pick-hints" },
      k("↵", "citekey"), k(`${mod}↵`, "full footnote"), k(`${alt}↵`, "short footnote"),
      k(isMac ? `${shift}${mod}↵` : `${mod}${shift}↵`, "bibliography")),
    onKey: (it, e) => {
      const b = it.data!;
      const modKey = isMac ? e.metaKey : e.ctrlKey;
      if (modKey && e.shiftKey) use(b, "bib");
      else if (modKey) use(b, "note");
      else if (e.altKey) use(b, "short");
      else return false;
      return true;
    },
  });
}

// ── Export ───────────────────────────────────────────────────────────────

async function runExport(format: "pdf" | "docx") {
  if (!doc) return;
  const kind = format === "pdf" ? "PDF" : "Word document";
  const progress = el("p", { class: "muted small", text: `${summary()}.` });
  const close = overlay(el("div", { class: "dialog", role: "dialog", "aria-label": "Exporting" },
    el("h2", { text: `Exporting “${doc.name}” as a ${kind}` }), progress), { modal: true });
  const off = svc.on("export.progress", (p) => { progress.textContent = p.message; });
  try {
    await save();
    const r = await svc.call<{ path: string; message: string }>("export.run",
      { path: doc.path, text: currentText(), format });
    close();
    const leftOut = r.message.match(/ — (\d+ images? left out.*)$/);
    exported(r.path, leftOut ? leftOut[1][0].toUpperCase() + leftOut[1].slice(1) + "." : "");
  } catch (e) {
    close();
    const log = e instanceof ServiceError ? (e.data as { log?: string } | undefined)?.log : undefined;
    if (log) exportFailed(e instanceof Error ? e.message : String(e), log);
    else fail(e);
  } finally { off(); }
}

/** A failed export, with the way to its log. */
function exportFailed(message: string, log: string) {
  const openLog = el("button", { class: "btn", text: "Open error log",
    onClick: () => { close(); svc.call("files.open", { path: log }).catch(fail); } });
  const close = overlay(el("div", { class: "dialog", role: "dialog", "aria-label": "Export failed" },
    el("h2", { text: "Export failed" }),
    el("p", { class: "muted", text: message.replace(/^Export failed\s*/, "").replace(/^\((\w+)\):\s*/, "$1: ") }),
    el("div", { class: "row-btns end" },
      el("button", { class: "btn quiet", text: "Close", onClick: () => close() }),
      el("button", { class: "btn quiet", text: `Show in ${isMac ? "Finder" : "File Explorer"}`,
        onClick: () => { close(); svc.call("files.reveal", { path: log }).catch(fail); } }), openLog)));
  openLog.focus();
}

function exported(path: string, note = "") {
  const name = path.split(/[\\/]/).pop()!;
  const open = el("button", { class: "btn", text: "Open", onClick: () => { close(); svc.call("files.open", { path }); } });
  const close = overlay(el("div", { class: "dialog", role: "dialog", "aria-label": "Exported" },
    el("h2", { class: "with-icon" }, icon("check", 20), `Exported ${name}`),
    ...(note ? [el("p", { class: "muted", text: note })] : []),
    el("div", { class: "row-btns end" },
      el("button", { class: "btn quiet", text: "Not now", onClick: () => close() }),
      el("button", { class: "btn quiet", text: `Show in ${isMac ? "Finder" : "File Explorer"}`,
        onClick: () => { close(); svc.call("files.reveal", { path }); } }), open)));
  open.focus();
}

// Exports open as a dialog over the note, as Trash does: not a page in
// the editor's place, which looked like a tab but didn't act like one.
async function showExports() {
  const list = el("div", { class: "trash-list export-list" });
  const draw = async () => {
    const files = await svc.call<{ path: string; name: string; kind: string; modified: number }[]>("exports.list");
    list.innerHTML = "";
    if (!files.length) list.append(el("p", { class: "muted", text: "Nothing exported yet." }));
    for (const f of files) {
      list.append(el("div", { class: "export-row" },
        el("span", { class: "badge", text: f.kind === "DOCX" ? "WORD" : f.kind }),
        el("span", { class: "name", text: f.name, title: f.name }),
        el("span", { class: "muted", text: shortDate(f.modified) }),
        el("button", { class: "btn quiet small", text: "Open", onClick: () => svc.call("files.open", { path: f.path }).catch(fail) }),
        el("button", { class: "btn quiet small", text: `Show in ${isMac ? "Finder" : "File Explorer"}`,
          onClick: () => svc.call("files.reveal", { path: f.path }).catch(fail) }),
        el("button", { class: "icon-btn plain", "aria-label": `Move ${f.name} to the trash`,
          title: "Move to Trash", onClick: async () => {
            try {
              await svc.call("exports.trash", { path: f.path });
              toast(`Moved “${f.name}” to the trash.`);
              await draw();
            } catch (e) { fail(e); }
          } }, icon("trash", 15))));
    }
  };
  try { await draw(); } catch (e) { fail(e); return; }
  const close = overlay(el("div", { class: "dialog wide exports-dialog", role: "dialog", "aria-label": "Exports" },
    el("h2", { text: "Exports" }),
    el("p", { class: "muted small", text: "PDFs and Word documents made from your notes, newest first." }), list,
    el("div", { class: "row-btns end" },
      el("button", { class: "btn", text: "Done", onClick: () => close() }))));
}

async function showTrash() {
  const files = await svc.call<{ path: string; name: string; modified: number }[]>("trash.list");
  const list = el("div", { class: "trash-list" });
  const draw = (items: typeof files) => {
    list.innerHTML = "";
    if (!items.length) list.append(el("p", { class: "muted", text: "The trash is empty." }));
    for (const f of items) {
      list.append(el("div", { class: "trash-row" }, el("span", { class: "name", text: f.name }),
        el("span", { class: "muted", text: shortDate(f.modified) }),
        el("button", { class: "btn quiet small", text: "Restore", onClick: async () => {
          await svc.call("trash.restore", { path: f.path }).catch(fail);
          toast(`Restored “${f.name}”.`);
          refreshList();
          draw(await svc.call("trash.list"));
        } })));
    }
  };
  draw(files);
  const close = overlay(el("div", { class: "dialog wide", role: "dialog", "aria-label": "Trash" },
    el("h2", { text: "Trash" }), list,
    el("div", { class: "row-btns end" },
      el("button", { class: "btn quiet", text: "Empty trash", onClick: async () => {
        close();
        if (await confirmDialog("Empty the trash?", "The notes in it are deleted for good. This cannot be undone.", "Empty trash")) {
          const r = await svc.call<{ deleted: number }>("trash.empty");
          toast(`Deleted ${r.deleted} note${r.deleted === 1 ? "" : "s"}.`);
        }
      } }),
      el("button", { class: "btn", text: "Done", onClick: () => close() }))));
}

async function setScheme(scheme: Scheme) {
  applyTheme(scheme);
  await svc.call("config.set", { key: "color_scheme", value: scheme }).catch(fail);
}

// ── Keys ─────────────────────────────────────────────────────────────────

// ── Update check ─────────────────────────────────────────────────────────
// Folio asks GitHub for its newest published release (drafts and
// pre-releases don't count) at launch and every six hours, and marks
// Settings when there is a newer one. Nothing is sent but the request.
const RELEASES = "https://api.github.com/repos/charleskcisco/folio-software/releases/latest";
let update: { version: string; url: string } | null = null;
let updateTimer = 0;

/** -1, 0 or 1, comparing "0.2.10" with "0.2.9" as numbers. */
function compareVersions(a: string, b: string): number {
  const p = (v: string) => v.replace(/^v/, "").split(/[.+-]/).slice(0, 3).map((n) => parseInt(n, 10) || 0);
  const [x, y] = [p(a), p(b)];
  for (let i = 0; i < 3; i++) if ((x[i] ?? 0) !== (y[i] ?? 0)) return (x[i] ?? 0) < (y[i] ?? 0) ? -1 : 1;
  return 0;
}

async function checkForUpdate() {
  if (!S.updateCheck) return;
  if (!("__TAURI_INTERNALS__" in window)) {
    // Development view: ?update=1.2.3 pretends that release exists.
    const v = new URLSearchParams(location.search).get("update");
    if (v) { update = { version: v, url: "https://github.com/charleskcisco/folio-software/releases" }; showUpdate(); }
    return;
  }
  try {
    const { getVersion } = await import("@tauri-apps/api/app");
    const mine = await getVersion();
    const ctl = new AbortController();
    const t = window.setTimeout(() => ctl.abort(), 10_000);
    const r = await fetch(RELEASES, { headers: { Accept: "application/vnd.github+json" }, signal: ctl.signal });
    clearTimeout(t);
    if (!r.ok) return;                   // offline, rate-limited: try again later
    const rel = await r.json() as { tag_name?: string; html_url?: string; draft?: boolean; prerelease?: boolean };
    if (!rel.tag_name || rel.draft || rel.prerelease) return;
    update = compareVersions(rel.tag_name, mine) > 0
      ? { version: rel.tag_name.replace(/^v/, ""), url: rel.html_url || "https://github.com/charleskcisco/folio-software/releases" }
      : null;
  } catch { return; }                    // no network: nothing to say
  showUpdate();
}

function showUpdate() {
  ($settingsBtn.querySelector(".update-dot") as HTMLElement).hidden = !update;
  $settingsBtn.title = update ? `Settings — Folio ${update.version} is available` : `Settings (${MOD},)`;
}

function startUpdateChecks() {
  clearInterval(updateTimer);
  if (!S.updateCheck) { update = null; showUpdate(); return; }
  window.setTimeout(checkForUpdate, 4000);
  updateTimer = window.setInterval(checkForUpdate, 6 * 60 * 60 * 1000);
}

/** Copy what is selected as Markdown: ⌘C copies it formatted. */
function copyMarkdown() {
  if (!cur.editor.copyMarkdown()) toast("Select some text to copy first.");
}

/** Open a note's link in the browser, or the mail app for an address. */
function openNoteLink(written: string) {
  const address = webAddress(written);
  if (!address) { toast(`Folio opens web and email links only. This one goes to: ${written}`, 6000); return; }
  import("@tauri-apps/plugin-opener").then((o) => o.openUrl(address)).catch(fail);
}

function openReleasePage() {
  import("@tauri-apps/plugin-opener")
    .then((o) => o.openUrl(update?.url || "https://github.com/charleskcisco/folio-software/releases")).catch(fail);
}

/** The foot of Settings: who made Folio, and where to support it. */
function aboutRow(): HTMLElement {
  const link = el("a", { href: "https://buymeacoffee.com/charlescisco", text: "BMAC", onClick: (e: MouseEvent) => {
    e.preventDefault();
    import("@tauri-apps/plugin-opener").then((o) => o.openUrl("https://buymeacoffee.com/charlescisco")).catch(fail);
  } });
  return el("div", { class: "about" },
    el("img", { class: "about-photo", src: avatarUrl, alt: "" }),
    el("p", {}, `I'm Charles Cisco, the designer of this application. You're using Folio ${appVersion}, an app originally designed for writerdecks and ported to the desktop. `
      + "If you find it useful and are so inclined, please support development by donating to my ", link, "."));
}

/** The line at the top of Settings: what's new, or that Folio is current. */
function updateRow(): HTMLElement {
  if (update) {
    return el("div", { class: "update-banner" },
      el("span", { class: "update-dot" }),
      el("span", { text: `Folio ${update.version} is available.` }),
      el("button", { class: "btn small", text: "Download…", onClick: openReleasePage }));
  }
  return el("span", { hidden: true });
}

// ── Zoom: ⌘+ / ⌘- / ⌘0, the whole window, as in a browser ─────────────────
const ZOOMS = [0.67, 0.75, 0.8, 0.9, 1, 1.1, 1.25, 1.5, 1.75, 2];
// What "100%" means: the page drawn at 90% of its CSS size, which reads
// better on a laptop than the full size did.
const BASE_ZOOM = 0.9;
let zoom = Number(localStorage.getItem("folio.zoom")) || 1;
/** Marks a scrolling surface with whether more lies above or below, so
 *  its edges fade only where text runs on (see gui.css). */
const FADE_SEL = ".doc, .list, .trash-list, .dialog-body, .palette-list";
function fadeEdges(e: Element) {
  const more = e.scrollHeight - e.clientHeight > 1;
  e.classList.toggle("more-above", more && e.scrollTop > 1);
  e.classList.toggle("more-below", more && e.scrollTop + e.clientHeight < e.scrollHeight - 1);
}
document.addEventListener("scroll", (ev) => {
  const t = ev.target;
  if (t instanceof Element && t.matches(FADE_SEL)) fadeEdges(t);
}, true);
const fadeObserver = new ResizeObserver((entries) => entries.forEach((en) => fadeEdges(en.target)));
const fadeWatched = new WeakSet<Element>();
function watchFades() {
  document.querySelectorAll(FADE_SEL).forEach((e) => {
    if (!fadeWatched.has(e)) { fadeWatched.add(e); fadeObserver.observe(e); if (e.firstElementChild) fadeObserver.observe(e.firstElementChild); }
    fadeEdges(e);
  });
}
new MutationObserver(() => requestAnimationFrame(watchFades)).observe(document.body, { childList: true, subtree: true });

/** The writing column's widest, by the Line width setting. */
type LineWidth = "narrow" | "medium" | "wide" | "full";
const LINE_WIDTHS: Record<LineWidth, string> = { narrow: "580px", medium: "700px", wide: "900px", full: "none" };
function applyLineWidth(w: LineWidth) {
  document.body.style.setProperty("--page-w", LINE_WIDTHS[w] ?? LINE_WIDTHS.medium);
}

async function applyZoom(z: number) {
  zoom = Math.min(2, Math.max(0.67, z));
  if (zoom === 1) localStorage.removeItem("folio.zoom"); else localStorage.setItem("folio.zoom", String(zoom));
  const actual = zoom * BASE_ZOOM;
  document.documentElement.style.setProperty("--zoom", String(actual));
  if ("__TAURI_INTERNALS__" in window) {
    const { getCurrentWebview } = await import("@tauri-apps/api/webview");
    await getCurrentWebview().setZoom(actual).catch(fail);
  } else {
    (document.documentElement.style as CSSStyleDeclaration & { zoom: string }).zoom = String(actual);
  }
}
/** Settings' Zoom row, kept in step when ⌘+ / ⌘- change it. */
let zoomShown: ((z: number) => void) | null = null;
function stepZoom(dir: 1 | -1 | 0, quiet = false) {
  // The nearest level, then one step from it.
  const at = ZOOMS.reduce((b, z, i) => Math.abs(z - zoom) < Math.abs(ZOOMS[b] - zoom) ? i : b, 0);
  const next = dir === 0 ? 1 : ZOOMS[Math.min(ZOOMS.length - 1, Math.max(0, at + dir))];
  applyZoom(next);
  zoomShown?.(next);
  if (!quiet) toast(`Zoom ${Math.round(next * 100)}%`, 1200);
}
function zoomControl(): HTMLElement {
  const value = el("button", { class: "zoom-value", title: "Back to 100%",
    onClick: () => stepZoom(0, true) });
  const out = el("button", { text: "−", "aria-label": "Zoom out", onClick: () => stepZoom(-1, true) });
  const inn = el("button", { text: "+", "aria-label": "Zoom in", onClick: () => stepZoom(1, true) });
  zoomShown = (z) => {
    value.textContent = `${Math.round(z * 100)}%`;
    (out as HTMLButtonElement).disabled = z <= ZOOMS[0];
    (inn as HTMLButtonElement).disabled = z >= ZOOMS[ZOOMS.length - 1];
  };
  zoomShown(zoom);
  return el("div", { class: "seg zoom-seg", role: "group", "aria-label": "Zoom" }, out, value, inn);
}

function onKey(e: KeyboardEvent) {
  if (e.defaultPrevented) return;          // CodeMirror handled it
  const mod = isMac ? e.metaKey : e.ctrlKey;
  // Zoom works anywhere, dialogs included.
  if (mod && !e.altKey && !(isMac && e.ctrlKey)) {
    const dir = ({ Equal: 1, NumpadAdd: 1, Minus: -1, NumpadSubtract: -1, Digit0: 0, Numpad0: 0 } as const)[e.code as "Equal"];
    if (dir !== undefined) { e.preventDefault(); stepZoom(dir); return; }
  }
  if (!document.getElementById("overlay")!.hidden) return;
  if (e.key === "Escape") {
    if (!$findBar.hidden) { closeFind(); e.preventDefault(); return; }
  }
  // Ctrl+Tab and Ctrl+Shift+Tab move between tabs, on a Mac too; so do
  // Ctrl+PgUp / Ctrl+PgDn, as on the deck.
  if (e.ctrlKey && !e.metaKey && !e.altKey && e.key === "Tab") {
    e.preventDefault(); cycleTab(e.shiftKey ? -1 : 1); return;
  }
  if (e.ctrlKey && !e.metaKey && !e.altKey && !e.shiftKey && (e.key === "PageUp" || e.key === "PageDown")) {
    e.preventDefault(); cycleTab(e.key === "PageDown" ? 1 : -1); return;
  }
  if (mod && !e.altKey && !(isMac && e.ctrlKey)) {
    // ⌘1-⌘8 pick a tab; ⌘9 the last, as in a browser.
    if (/^Digit[1-9]$/.test(e.code) && !e.shiftKey && cur.tabs.length) {
      e.preventDefault();
      const n = Number(e.code.slice(5));
      switchTab(n === 9 ? cur.tabs.length - 1 : Math.min(n, cur.tabs.length) - 1);
      return;
    }
    if (e.shiftKey && (e.code === "BracketRight" || e.code === "BracketLeft")) {
      e.preventDefault(); cycleTab(e.code === "BracketRight" ? 1 : -1); return;
    }
    if (e.shiftKey && e.code === "KeyN") { e.preventDefault(); newWindow(); return; }
    if (e.shiftKey && e.code === "KeyW") { e.preventDefault(); closeWindow(); return; }
    if (!e.shiftKey && e.code === "KeyW") { e.preventDefault(); closeActiveTab(); return; }
    if (!e.shiftKey && e.code === "KeyT") { e.preventDefault(); quickOpen("tab"); return; }
    if (!e.shiftKey && e.code === "KeyO") { e.preventDefault(); quickOpen("here"); return; }
  }
  if (!mod || e.altKey || (isMac && e.ctrlKey)) return;
  const k = e.key.toLowerCase();
  // The app menu has no Undo item -- see lib.rs -- so the webview does it
  // for ordinary fields. The editor's own history handles the editor.
  if (k === "z") { e.preventDefault(); document.execCommand(e.shiftKey ? "redo" : "undo"); return; }
  if (k === "y" && !isMac) { e.preventDefault(); document.execCommand("redo"); return; }
  const actions: Record<string, () => void> = {
    p: openPalette, s: () => { save(doc?.conflict ?? false).then(renderBanner); },
    n: newNote, ",": openSettings,
  };
  if (actions[k] && !e.shiftKey) { e.preventDefault(); actions[k](); }
}

// ── Settings ─────────────────────────────────────────────────────────────

let autosaveTimer = 0;
function startAutosave() {
  clearInterval(autosaveTimer);
  if (S.autosaveSecs > 0)
    autosaveTimer = window.setInterval(() => { if (doc && !doc.conflict) save(); }, S.autosaveSecs * 1000);
}

async function setSetting(key: string, value: unknown) {
  await svc.call("config.set", { key, value }).catch(fail);
  if (key === "keybindings" || key === "citations") syncMenu();
  if (key === "citations" || key === "bib_file") renderDetails();
}

/** A row of mutually exclusive buttons, like the Document details form's. */
function segmented<T extends string | number | boolean>(
  label: string, options: [T, string][], current: T, onPick: (v: T) => void,
): HTMLElement {
  const seg = el("div", { class: "seg", role: "group", "aria-label": label });
  const draw = (cur: T) => {
    seg.innerHTML = "";
    for (const [v, t] of options)
      seg.append(el("button", { text: t, "aria-pressed": String(v === cur),
        onClick: () => { draw(v); onPick(v); } }));
  };
  draw(current);
  return seg;
}

type MarkdownLevel = "minimal" | "mixed" | "maximal";

/** The parts of a note whose Markdown shows, at the level chosen. */
function shownMarks(): MarkPart[] {
  return S.markdownLevel === "maximal" ? [...MARK_PARTS] : S.markdownLevel === "mixed" ? S.markdownShown : [];
}

/** The level saved, and what Mixed shows. Up to 0.2.14 the parts to hide
 *  were saved instead, fewer of them: hiding all is Minimal, hiding none
 *  is Maximal, and anything between is Mixed with the same things showing. */
function savedMarkdown(cfg: any): [MarkdownLevel, MarkPart[]] {
  const picked = Array.isArray(cfg.markdown_shown)
    ? MARK_PARTS.filter((m) => cfg.markdown_shown.includes(m)) : ["headings"] as MarkPart[];
  if (["minimal", "mixed", "maximal"].includes(cfg.markdown_level)) return [cfg.markdown_level, picked];
  if (!Array.isArray(cfg.hide_marks)) return [cfg.hide_syntax === false ? "maximal" : "minimal", picked];
  const hid = new Set<string>(cfg.hide_marks);
  if (!hid.size) return ["maximal", picked];
  // Links hid with the rest before they had a switch of their own.
  if (typeof cfg.hide_links !== "boolean") hid.add("links");
  if (hid.has("body")) for (const m of ["lists", "boxes", "text"]) hid.add(m);
  const shown = MARK_PARTS.filter((m) => !hid.has(m));
  return shown.length ? ["mixed", shown] : ["minimal", picked];
}

/** How much Markdown shows, and Mixed's own switches while it is chosen. */
function markdownRows(): HTMLElement[] {
  const apply = () => {
    setShownMarks(shownMarks());
    for (const p of panes) p.editor.refreshSyntax();
  };
  const parts = settingRow("Show in Mixed", multiToggle("Show in Mixed", [
    ["headings", "Headings", "The # before a heading"],
    ["lists", "Bullets and quotes", "The - before a bullet and the > before a quote"],
    ["boxes", "Checkboxes", "- [ ] in place of a drawn box. It ticks either way"],
    ["text", "Bold and italics", "** and *, along with ~~, ` and --"],
    ["links", "Links and images", "Addresses, along with the words"],
    ["footnotes", "Footnotes", "The note itself in place of its number"],
    ["comments", "Comments", "Comments where they were typed, not in the margin"],
  ], S.markdownShown, (shown) => {
    S.markdownShown = shown;
    apply();
    setSetting("markdown_shown", shown);
  }));
  // A class, not hidden: the settings search turns hidden on and off.
  const showParts = () => {
    parts.classList.toggle("off", S.markdownLevel !== "mixed");
    parts.hidden = false;
  };
  showParts();
  return [settingRow("Markdown", segmented("Markdown",
    [["minimal", "Minimal"], ["mixed", "Mixed"], ["maximal", "Maximal"]], S.markdownLevel, (level) => {
      S.markdownLevel = level as MarkdownLevel;
      showParts();
      apply();
      setSetting("markdown_level", level);
      if (level === "mixed") setSetting("markdown_shown", S.markdownShown);
    }), "Minimal hides its marks except where the cursor is. Maximal shows them all. Mixed shows the ones you pick."), parts];
}

/** Like segmented, but each part turns on and off by itself. */
function multiToggle<T extends string>(
  label: string, options: [T, string, string][], current: T[], onChange: (on: T[]) => void,
): HTMLElement {
  const on = new Set(current);
  const seg = el("div", { class: "seg multi", role: "group", "aria-label": label });
  for (const [v, text, title] of options) {
    const b = el("button", { text, title, "aria-pressed": String(on.has(v)), onClick: () => {
      if (!on.delete(v)) on.add(v);
      b.setAttribute("aria-pressed", String(on.has(v)));
      onChange(options.map((o) => o[0]).filter((o) => on.has(o)));
    } });
    seg.append(b);
  }
  return seg;
}

function settingRow(label: string, control: HTMLElement, note = ""): HTMLElement {
  return el("div", { class: "setting" },
    el("div", { class: "setting-label" }, label, note ? el("div", { class: "muted small", text: note }) : ""),
    control);
}

/** Ask for a folder or a .bib file: the platform's own dialog in the app,
 *  a typed path when running in a browser for development. */
async function choosePath(kind: "folder" | "bib" | "csl", title: string, start: string): Promise<string | null> {
  if ("__TAURI_INTERNALS__" in window) {
    const { open } = await import("@tauri-apps/plugin-dialog");
    const r = await open(kind === "folder"
      ? { directory: true, title, defaultPath: start || undefined }
      : { title, defaultPath: start || undefined, filters: kind === "bib"
          ? [{ name: "BibTeX", extensions: ["bib"] }] : [{ name: "Citation style", extensions: ["csl"] }] });
    return typeof r === "string" ? r : null;
  }
  return prompt(title, "Path", start, "Choose");
}

/** A location in Settings: where it is, and buttons to change it, show
 *  it, and -- for a choice that has an automatic default -- go back to
 *  that. The notes directory and the .bib file both use it. */
function pathRow(o: {
  label: string; path: string; empty: string; note?: string;
  change?: () => void; changeText?: string; reset?: () => void; resetText?: string;
}): HTMLElement {
  const btns = el("div", { class: "row-btns" });
  if (o.path) btns.append(el("button", { class: "btn quiet small", text: `Show in ${isMac ? "Finder" : "File Explorer"}`,
    onClick: () => svc.call("files.reveal", { path: o.path }) }));
  if (o.reset) btns.append(el("button", { class: "btn quiet small", text: o.resetText ?? "Reset", onClick: o.reset }));
  if (o.change) btns.append(el("button", { class: "btn small", text: o.changeText ?? "Change…", onClick: o.change }));
  return el("div", { class: "path-setting" },
    el("div", { class: "setting-label" }, o.label, o.note ? el("div", { class: "muted small", text: o.note }) : ""),
    el("div", { class: "path-box" },
      // The marks keep a right-to-left box from moving the path's slashes.
      el("div", { class: "path-text" + (o.path ? "" : " muted"), title: o.path,
        text: o.path ? `\u200e${o.path}\u200e` : o.empty }),
      btns));
}

function vaultRow(): HTMLElement {
  return pathRow({
    label: "Directory", path: S.vault, empty: "",
    note: S.vaultFromEnv ? "Set by the FOLIO_VAULT environment variable, which overrides this setting."
      : "The folder in which notes reside.",
    change: S.vaultFromEnv ? undefined : async () => {
      const dir = await choosePath("folder", "Choose the folder for your notes", S.vault);
      if (!dir || dir === S.vault) return;
      if (!(await confirmDialog("Open this folder?",
        `Folio will restart and use the notes in “${dir}”. The notes in the current folder will not be modified or moved.`, "Restart"))) return;
      await flush();
      try { await svc.call("config.set", { key: "vault", value: dir }); }
      catch (e) { fail(e); return; }
      if ("__TAURI_INTERNALS__" in window) await invoke("app_restart");
      else toast("Restart the dev bridge to use the new directory.");
    },
  });
}

/** Settings' editor font: De Gruyter Serif, or one this computer has. */
function fontRow(): HTMLElement {
  const fonts = availableFonts();
  const current = S.font || DEFAULT_FONT;
  const select = el("select", { "aria-label": "Editor font" }) as HTMLSelectElement;
  for (const group of ["Serif", "Sans serif", "Monospace"] as const) {
    // (Editor fonts: what the window can draw.)
    const og = el("optgroup", { label: group });
    for (const f of fonts.filter((f) => f.group === group))
      og.append(el("option", { value: f.name, text: f.name === DEFAULT_FONT ? `${f.name} (default)` : f.name }));
    if (og.children.length) select.append(og);
  }
  // A font typed in under Other stays listed as itself.
  const custom = !FONTS.some((f) => f.name === current);
  if (custom) select.append(el("option", { value: current, text: current }));
  select.append(el("option", { value: "\u0000other", text: "Other installed font…" }));
  select.value = current;
  const sample = el("div", { class: "font-sample", text: SAMPLE });
  const set = async (name: string) => {
    S.font = name === DEFAULT_FONT ? "" : name;
    applyFont(S.font);
    await setSetting("editor_font", S.font);
  };
  select.addEventListener("change", async () => {
    if (select.value !== "\u0000other") { await set(select.value); return; }
    const name = (await prompt("Other font", "Font name, as your computer lists it", custom ? current : "", "Use"))?.trim();
    if (name && installed(name)) { await set(name); }
    else if (name) toast(`“${name}” is not installed on this computer.`);
    select.value = S.font || DEFAULT_FONT;
    if (name && installed(name) && !FONTS.some((f) => f.name === name)) {
      select.insertBefore(el("option", { value: name, text: name }), select.lastElementChild);
      select.value = name;
    }
  });
  return el("div", { class: "font-setting" },
    settingRow("Editor font", select, "Font for composition."),
    sample);
}

const SAMPLE = "There was a boy called Eustace Clarence Scrubb, and he almost deserved it.";

/** Settings' export font: any family typst can find here -- the bundled
 *  De Gruyter Serif first, then the usual book faces, then everything. */
function exportFontRow(): HTMLElement {
  const select = el("select", { "aria-label": "Export font" }) as HTMLSelectElement;
  const current = S.exportFont || DEFAULT_FONT;
  select.append(el("option", { value: current, text: current === DEFAULT_FONT ? `${current} (default)` : current }));
  select.value = current;
  select.disabled = true;
  const sample = el("div", { class: "font-sample", text: SAMPLE });
  sample.style.fontFamily = stackFor(current);
  svc.call<string[]>("fonts.export").then((families) => {
    const have = new Set(families);
    select.innerHTML = "";
    const add = (parent: HTMLElement, f: string) =>
      parent.append(el("option", { value: f, text: f === DEFAULT_FONT ? `${f} (default)` : f }));
    add(select, DEFAULT_FONT);
    const common = el("optgroup", { label: "Suggested" });
    for (const f of FONTS) if (f.name !== DEFAULT_FONT && have.has(f.name)) add(common, f.name);
    if (common.children.length) select.append(common);
    const all = el("optgroup", { label: "All fonts" });
    for (const f of families) if (f !== DEFAULT_FONT && !f.startsWith("De Gruyter Sans Math")) add(all, f);
    select.append(all);
    if (!have.has(current) && current !== DEFAULT_FONT) add(select, current);   // since uninstalled
    select.value = current;
    select.disabled = false;
  }).catch(fail);
  select.addEventListener("change", async () => {
    S.exportFont = select.value === DEFAULT_FONT ? "" : select.value;
    sample.style.fontFamily = stackFor(select.value);
    await setSetting("export_font", S.exportFont);
  });
  return el("div", { class: "font-setting" },
    settingRow("Export font", select, "Font for exports (for .docx to adhere to this setting, the selected font must be installed system-wide)."),
    sample);
}

/** Settings' Citations: a switch, then the .bib file it reads. */
function citationRows(): HTMLElement {
  const box = el("div", { class: "citations" });
  const draw = async () => {
    box.innerHTML = "";
    box.append(settingRow("Citations", segmented("Citations", [[true, "On"], [false, "Off"]], S.citations, async (on) => {
      S.citations = on;
      await setSetting("citations", on);
      draw();
    }), "Insert citations from a .bib file."));
    if (!S.citations) return;
    const found = await svc.call<{ file: string | null; error: string | null; citekeys: string[] }>("bib.list")
      .catch(() => ({ file: null, error: null, citekeys: [] as string[] }));
    const n = found.citekeys.length, count = `${n} source${n === 1 ? "" : "s"}`;
    const status = S.bibFile
      ? (found.error === "not_exists" ? "That file is missing." : `${count}.`)
      : found.file ? `Found in the notes directory: ${count}.` : "No .bib file in the notes directory yet. Choose one.";
    box.append(pathRow({
      label: "Bibliography", path: S.bibFile || found.file || "", empty: "None chosen", note: status,
      changeText: "Choose…",
      change: async () => {
        const f = await choosePath("bib", "Choose your .bib file", S.bibFile || found.file || S.vault);
        if (!f) return;
        try { await svc.call("config.set", { key: "bib_file", value: f }); }
        catch (e) { fail(e); return; }
        S.bibFile = f;
        draw();
      },
      reset: S.bibFile ? async () => { S.bibFile = ""; await setSetting("bib_file", ""); draw(); } : undefined,
      resetText: "Search the directory",
    }));
  };
  draw();
  return box;
}

/** Settings' Hotkeys: each command's combination, which a click records
 *  anew. Escape cancels; Delete or Backspace clears it. */
function hotkeyRows(): HTMLElement {
  const box = el("div", { class: "hotkeys" });
  const note = el("p", { class: "muted small", text: "" });
  const draw = () => {
    box.innerHTML = "";
    for (const c of bindables().filter((c) => !c.when || c.when())) {
      const combo = keyFor(c.id);
      const btn = el("button", { class: "kbd-btn" + (combo ? "" : " unset"),
        text: combo ? formatCombo(combo) : "Not set", "aria-label": `Hotkey for ${c.label}` });
      btn.addEventListener("click", () => record(c, btn));
      box.append(el("div", { class: "setting" }, el("div", { class: "setting-label", text: c.label }), btn));
    }
    const changed = Object.keys(S.keys).length > 0;
    box.append(note, el("div", { class: "row-btns end" },
      el("button", { class: "btn quiet small", text: "Restore defaults", disabled: !changed,
        onClick: async () => { S.keys = {}; await setSetting("keybindings", {}); note.textContent = ""; draw(); } })));
  };
  const record = (c: Command, btn: HTMLElement) => {
    btn.textContent = "Press keys…";
    btn.classList.add("recording");
    note.textContent = "Escape cancels; Delete clears.";
    const onKey = async (e: KeyboardEvent) => {
      e.preventDefault();
      e.stopPropagation();
      const plain = !e.metaKey && !e.ctrlKey && !e.altKey && !e.shiftKey;
      if (plain && e.key === "Escape") return finish("");
      if (plain && (e.key === "Backspace" || e.key === "Delete")) return finish(null);
      const combo = comboFromEvent(e);
      if (!combo) return;                       // a modifier on its own: keep waiting
      if (!bindable(combo)) { note.textContent = `${formatCombo(combo)} would type a character. Add ${isMac ? "⌘, ⌃ or ⌥" : "Ctrl or Alt"}.`; return; }
      if (RESERVED.has(combo)) { note.textContent = `${formatCombo(combo)} is already used by Folio or the system.`; return; }
      const other = bindables().find((o) => o.id !== c.id && keyFor(o.id) === combo);
      if (other) { note.textContent = `${formatCombo(combo)} is already set for ${other.label}.`; return; }
      finish(combo);
    };
    // "": cancelled, leave it as it was; null: clear it; else the new combination.
    const finish = async (combo: string | null) => {
      window.removeEventListener("keydown", onKey, true);
      if (combo !== "") {
        S.keys = { ...S.keys, [c.id]: combo ?? "" };
        if ((combo ?? "") === (DEFAULT_KEYS[c.id] ?? "")) delete S.keys[c.id];
        await setSetting("keybindings", S.keys);
        note.textContent = "";
      } else note.textContent = "";
      draw();
    };
    window.addEventListener("keydown", onKey, true);
  };
  draw();
  return box;
}

async function openSettings() {
  const dicts = await svc.call<string[]>("spell.dicts").catch(() => [] as string[]);
  const lang = el("select", { "aria-label": "Spelling language" },
    el("option", { value: "", text: "Default (en_US)" }),
    ...dicts.map((d) => el("option", { value: d, text: d })));
  (lang as HTMLSelectElement).value = S.spellLang;
  lang.addEventListener("change", () => {
    S.spellLang = (lang as HTMLSelectElement).value;
    spellingOff = false;
    setSetting("spell_lang", S.spellLang);
    scheduleSpelling(0);
  });
  const engines: [string, string][] = [["typst", "Typst"]];
  if (S.tools.libreoffice || S.pdfEngine === "libreoffice") engines.push(["libreoffice", "LibreOffice"]);

  const dialog = scrollBody(el("div", { class: "dialog wide settings", role: "dialog", "aria-label": "Settings" },
    updateRow(),
    el("h3", { text: "General" }),
    vaultRow(),
    citationRows(),
    settingRow("Check for updates", segmented("Check for updates", [[true, "On"], [false, "Off"]],
      S.updateCheck, async (on) => {
        S.updateCheck = on;
        await setSetting("update_check", on);
        startUpdateChecks();
      }), "Asks GitHub every few hours whether a newer version of Folio exists."),
    el("h3", { text: "Interface" }),
    settingRow("Theme", segmented("Theme", SCHEMES, S.scheme, (v) => setScheme(v)),
      "Folio's color schemes."),
    settingRow("Zoom", zoomControl(),
      `Make everything in the window larger or smaller. ${formatCombo("Mod+=")} and ${formatCombo("Mod+-")} do the same; click the size for 100%.`),
    settingRow("Sidebar labels", segmented("Sidebar labels", [["name", "File name"], ["title", "Title"]],
      S.sidebarLabel, async (v) => {
        S.sidebarLabel = v;
        await setSetting("sidebar_label", v);
        refreshList();
      }), "A title comes from the note's frontmatter; notes without one show a file name instead."),
    settingRow("Sidebar folders", segmented("Sidebar folders", [[true, "On"], [false, "Off"]],
      S.sidebarFolders, async (on) => {
        S.sidebarFolders = on;
        await setSetting("sidebar_folders", on);
        refreshList();
      }), "When on, notes are grouped by folder in the sidebar. Off lists every note newest first."),
    settingRow("Classic writerdeck interface", el("button", { class: "btn quiet small", text: "Switch…", onClick: async () => {
      if (!(await confirmDialog("Switch to the classic writerdeck interface?",
        "Folio will restart in its terminal-style interface, the one the writerdeck uses. "
        + "Use its Options screen (o) to switch back.", "Restart"))) return;
      await flush();
      await setSetting("interface", "terminal");
      await invoke("app_restart");
    } }), "The terminal-style interface, as on the writerdeck."),
    el("h3", { text: "Editing" }),
    fontRow(),
    settingRow("Line width", segmented("Line width",
      [["narrow", "Narrow"], ["medium", "Medium"], ["wide", "Wide"], ["full", "Full"]], S.lineWidth, (v) => {
        S.lineWidth = v as LineWidth;
        applyLineWidth(S.lineWidth);
        setSetting("line_width", v);
      }), "Sets how wide the text runs before line wrapping. Full fills the pane."),
    settingRow("Save automatically", segmented("Save automatically",
      [[true, "On"], [false, "Off"]], S.autosaveSecs > 0, (on) => {
        S.autosaveSecs = on ? 30 : 0;
        startAutosave();
        setSetting("autosave_secs", S.autosaveSecs);
      }), `The second typing stops, the active note autosaves. ${MOD}S saves manually.`),
    ...markdownRows(),
    settingRow("Footnotes", segmented("Footnotes",
      [["inline", "Inline ^[ ]"], ["reference", "Reference [^1]"]], S.footnoteStyle, (v) => {
        S.footnoteStyle = v as "inline" | "reference";
        setSetting("footnote_style", v);
      }), "Inline keeps a note's text at the place it is cited. Reference puts [^1] there and the note at the end of the document."),
    settingRow("Underline misspellings", segmented("Underline misspellings",
      [[true, "On"], [false, "Off"]], S.spellUnderline, (on) => {
        S.spellUnderline = on;
        setSetting("spell_underline", on);
        if (on) { spellingOff = false; scheduleSpelling(0); } else cur.editor.setMisspelled([]);
      })),
    settingRow("Spelling language", lang),
    el("h3", { text: "Exporting" }),
    settingRow("PDF engine", segmented("PDF engine", engines, S.pdfEngine, (v) => {
      S.pdfEngine = v;
      setSetting("pdf_engine", v);
    }), "Legacy option. Only change this if you know what you're doing."),
    exportFontRow(),
    el("h3", { text: "Hotkeys" }),
    hotkeyRows(),
    el("h3", { text: "About" }),
    aboutRow(),
    el("div", { class: "row-btns end" }, el("button", { class: "btn", text: "Done", onClick: () => close() }))));
  const search = settingsSearch(dialog.querySelector(".dialog-body") as HTMLElement);
  dialog.prepend(el("div", { class: "settings-head" }, el("h2", { text: "Settings" }), search));
  const close = overlay(dialog);
  (search.querySelector("input") as HTMLInputElement).focus();
}

/** Settings' search box: keeps the settings whose name, note or choices
 *  hold every word typed. A section whose heading matches ("hotkeys",
 *  "exporting") shows whole, and a heading with nothing left under it
 *  goes. Escape clears a search before it closes Settings. */
function settingsSearch(body: HTMLElement): HTMLElement {
  const input = el("input", { type: "text", placeholder: "Search settings", "aria-label": "Search settings" });
  const empty = el("p", { class: "muted small settings-empty", text: "No settings match.", hidden: true });
  body.prepend(empty);
  const has = (text: string, words: string[]) => {
    const t = text.toLowerCase();
    return words.every((w) => t.includes(w));
  };
  const apply = () => {
    const words = input.value.toLowerCase().split(/\s+/).filter(Boolean);
    let head: HTMLElement | null = null, headMatch = false, shown = 0, inSection = 0;
    const endSection = () => { if (head) head.hidden = !!words.length && !inSection; };
    for (const item of Array.from(body.children) as HTMLElement[]) {
      if (item === empty) continue;
      if (item.tagName === "H3") {
        endSection();
        head = item; headMatch = has(item.textContent ?? "", words); inSection = 0;
        continue;
      }
      if (item.matches(".row-btns.end")) continue;           // Done
      const rows = item.matches(".setting") ? [item]
        : Array.from(item.querySelectorAll<HTMLElement>(".setting"));
      let visible: boolean;
      if (rows.length) {
        visible = false;
        for (const r of rows) {
          r.hidden = r.classList.contains("off") || !!words.length && !headMatch && !has(r.textContent ?? "", words);
          visible ||= !r.hidden;
        }
      } else visible = !words.length || headMatch || has(item.textContent ?? "", words);
      item.hidden = !visible;
      if (visible) { inSection++; shown++; }
    }
    endSection();
    empty.hidden = !words.length || shown > 0;
  };
  input.addEventListener("input", apply);
  input.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && input.value) { e.preventDefault(); e.stopPropagation(); input.value = ""; apply(); }
  });
  // Hotkeys redraws its rows after a change: search them again.
  new MutationObserver(() => { if (input.value) apply(); }).observe(body, { childList: true, subtree: true });
  return el("label", { class: "search" }, icon("search", 15), input);
}

// ── Closing and quitting: save first ────────────────────────────────────

/** Save what's unsaved, waiting for a save already under way. Never
 *  throws, and gives up after a few seconds so closing can't hang. */
async function flush() {
  const attempt = (async () => {
    for (const t of panes.flatMap((p) => p.tabs).filter((x) => !x.tool)) {
      const d = t.doc, text = tabText(t);
      for (let i = 0; i < 40 && d.saving; i++) await new Promise((r) => setTimeout(r, 50));
      if (!d.conflict) await saveDoc(d, text);
      else if (text !== d.saved) {
        // Changed on disk and here: keep both, as leaving the note does.
        await svc.call("notes.conflict_copy", { path: d.path, text });
      }
    }
  })().catch(() => {});
  await Promise.race([attempt, new Promise((r) => setTimeout(r, 2500))]);
}

async function saveBeforeClosing() {
  if (!("__TAURI_INTERNALS__" in window)) return;
  const { getCurrentWindow } = await import("@tauri-apps/api/window");
  const { listen } = await import("@tauri-apps/api/event");
  const { invoke } = await import("@tauri-apps/api/core");
  await getCurrentWindow().onCloseRequested(async () => { await flush(); });
  await listen("folio://save-and-quit", async () => { await flush(); await invoke("window_saved"); });
  const { getCurrentWebviewWindow } = await import("@tauri-apps/api/webviewWindow");
  // Menu commands come to the window in front only.
  await getCurrentWebviewWindow().listen<string>("folio://menu", (e) => runMenu(e.payload));
}

// ── Start ────────────────────────────────────────────────────────────────

export async function start() {
  // An error the app's webview would otherwise swallow: show it.
  const shown = (e: unknown) => { try { toast(`Error: ${e instanceof Error ? e.message : String(e)}`); } catch { /* none */ } };
  window.addEventListener("error", (e) => shown(e.error ?? e.message));
  window.addEventListener("unhandledrejection", (e) => shown(e.reason));
  if ("__TAURI_INTERNALS__" in window) {
    const { getCurrentWindow } = await import("@tauri-apps/api/window");
    windowLabel = getCurrentWindow().label;
  }
  buildLayout();
  applyZoom(zoom);
  toggleSidebar(localStorage.getItem("folio.sidebar") !== "hidden");
  // Animate showing and hiding the sidebar from now on, not this first layout.
  requestAnimationFrame(() => requestAnimationFrame(() => document.body.classList.add("animate")));
  setSidebarWidth(Number(localStorage.getItem("folio.sidebarWidth")) || SIDEBAR_W.normal);
  setView("empty");
  try {
    await svc.start((code) => {
      document.body.innerHTML = "";
      document.body.append(el("div", { class: "fatal" },
        el("h1", { text: "Folio stopped" }),
        el("p", { text: `Its service exited (code ${code}). Your notes are saved as of the last autosave.` }),
        el("button", { class: "btn", text: "Restart", onClick: () => location.reload() })));
    });
  } catch (e) {
    document.body.textContent = `Could not start Folio's service: ${e}`;
    return;
  }
  const [info, cfg] = await Promise.all([svc.call("app.info"), svc.call("config.get")]);
  S.frontmatterProps = info.frontmatter;
  S.markdownRef = info.markdown_reference ?? "";
  S.vault = info.vault;
  S.vaultFromEnv = !!info.vault_from_env;
  S.tools = info.tools;
  S.autosaveSecs = typeof cfg.autosave_secs === "number" ? cfg.autosave_secs : 30;
  S.spellLang = typeof cfg.spell_lang === "string" ? cfg.spell_lang : "";
  S.spellUnderline = cfg.spell_underline !== false;
  S.pdfEngine = cfg.pdf_engine || "typst";
  S.keys = cfg.keybindings && typeof cfg.keybindings === "object" ? cfg.keybindings : {};
  S.citations = cfg.citations === true;
  S.bibFile = typeof cfg.bib_file === "string" ? cfg.bib_file : "";
  S.exportFont = typeof cfg.export_font === "string" ? cfg.export_font : "";
  S.sidebarLabel = cfg.sidebar_label === "title" ? "title" : "name";
  S.sidebarFolders = cfg.sidebar_folders !== false;
  S.footnoteStyle = cfg.footnote_style === "reference" ? "reference" : "inline";
  [S.markdownLevel, S.markdownShown] = savedMarkdown(cfg);
  setShownMarks(shownMarks());
  S.updateCheck = cfg.update_check !== false;
  applyTheme(cfg.color_scheme);
  S.font = typeof cfg.editor_font === "string" ? cfg.editor_font : "";
  applyFont(S.font);
  S.lineWidth = cfg.line_width in LINE_WIDTHS ? cfg.line_width : "medium";
  applyLineWidth(S.lineWidth);
  window.addEventListener("keydown", onCommandKey, true);
  // Scroll bars brighten while their surface scrolls (see gui.css).
  const scrollTimers = new WeakMap<Element, number>();
  document.addEventListener("scroll", (e) => {
    const t = e.target instanceof Element ? e.target : document.scrollingElement;
    if (!t) return;
    t.classList.add("scrolling");
    clearTimeout(scrollTimers.get(t));
    scrollTimers.set(t, window.setTimeout(() => t.classList.remove("scrolling"), 900));
  }, true);
  // In full screen the Mac's window buttons go, and the room kept for them
  // with them. Judged from the window's size, which macOS reports
  // reliably, unlike its full-screen flag.
  const fullScreen = () => document.body.classList.toggle("fullscreen",
    Math.abs(window.innerWidth - screen.width) < 2 && Math.abs(window.innerHeight - screen.height) < 2);
  window.addEventListener("resize", fullScreen);
  fullScreen();
  // Back from another app -- the PDF just opened, File Explorer -- with
  // nothing focused, the keyboard would go nowhere: give it to the note.
  window.addEventListener("focus", () => {
    const active = document.activeElement;
    if ((!active || active === document.body) && S.view === "editor"
        && document.getElementById("overlay")!.hidden) cur.editor.focus();
  });
  window.addEventListener("keydown", onKey);
  // A mouse's own back and forward buttons go back and forward in the tab.
  window.addEventListener("mouseup", (e) => {
    if (e.button !== 3 && e.button !== 4) return;
    e.preventDefault();
    if (document.getElementById("overlay")!.hidden) tabHistory(e.button === 3 ? -1 : 1);
  });
  await refreshList();
  // The first window reopens its tabs; a new window opens the note it was
  // opened for, if any.
  let first: string | null = null;
  if ("__TAURI_INTERNALS__" in window && windowLabel !== "main") {
    const { invoke } = await import("@tauri-apps/api/core");
    first = await invoke<string | null>("window_initial_note").catch(() => null);
  }
  if (first) await openNote(first);
  else if (windowLabel === "main") await restoreTabs();
  syncMenu();
  // Autosave on Folio's own interval (0 = off); the list follows the
  // vault the way the terminal's watcher does.
  startAutosave();
  startUpdateChecks();
  await saveBeforeClosing();
  window.setInterval(() => { if (document.hasFocus()) refreshList(); }, 30_000);
  window.addEventListener("blur", () => { if (doc && !doc.conflict) save(); });
  if (!doc) $search.focus();
}
