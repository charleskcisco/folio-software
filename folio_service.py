"""Folio's core as a service, for an interface that is not a terminal.

    folio --serve        (the frozen app)
    python folio.py --serve

speaks JSON-RPC 2.0 on stdin and stdout, one message per line. The desktop
interface sends requests and reads responses and progress notifications;
everything it asks for is done by folio_core, the same code the deck runs,
so the two read and write notes, history and exports identically.

A request:   {"jsonrpc": "2.0", "id": 7, "method": "notes.read",
              "params": {"path": "/.../essay.md"}}
A response:  {"jsonrpc": "2.0", "id": 7, "result": {"text": "...", ...}}
An error:    {"jsonrpc": "2.0", "id": 7, "error": {"code": -32001,
              "message": "...", "data": {...}}}
Progress:    {"jsonrpc": "2.0", "method": "export.progress",
              "params": {"request": 7, "message": "Exporting… (2/2) ..."}}

Requests are handled concurrently, so a long export does not hold up the
note list -- and so replies can arrive in any order, matched to requests
by id. A request that depends on another (read after save, list after
create) must wait for that one's reply before it is sent. Notes are named by absolute path, as the core names them, and a
path outside the vault is refused. stdout carries only protocol; anything
else a library prints goes to stderr, which the caller should log.
"""

from __future__ import annotations

import asyncio
import re
import json
import os
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

import folio_core as core

PROTOCOL_VERSION = 1

# Error codes beyond JSON-RPC's own.
CHANGED_ON_DISK = -32001   # notes.save: the note changed since it was read
FAILED = -32002            # the operation ran and did not succeed
REFUSED = -32003           # bad path, unknown setting, missing note



def _slashed(name: str) -> str:
    """A note name with "/" between folders, whatever the platform."""
    return name.replace(os.sep, "/") if os.sep != "/" else name

class ServiceError(Exception):
    def __init__(self, code, message, data=None):
        super().__init__(message)
        self.code, self.message, self.data = code, message, data


# Settings an interface may read and change, with what each accepts. A
# new vault is only read at startup, so an interface restarts after it.
_SETTINGS = {
    "pdf_engine": lambda v: v in core.PDF_ENGINES,
    "autosave_secs": lambda v: isinstance(v, int) and v >= 0,
    "spell_lang": lambda v: isinstance(v, str),
    "color_scheme": lambda v: isinstance(v, str),
    # Desktop only: which interface the app opens (lib.rs reads it), and
    # whether the desktop editor underlines misspellings as you type.
    "interface": lambda v: v in ("gui", "terminal"),
    "spell_underline": lambda v: isinstance(v, bool),
    "editor_font": lambda v: isinstance(v, str) and len(v) < 100,
    # Desktop: how wide the writing column runs before it wraps.
    "line_width": lambda v: v in ("narrow", "medium", "wide", "full"),
    "export_font": lambda v: isinstance(v, str) and len(v) < 100,
    # Desktop sidebar: each note by its file name or its frontmatter title.
    "sidebar_label": lambda v: v in ("name", "title"),
    # Both interfaces: ^[inline] footnotes, or [^1] with the note at the end.
    "footnote_style": lambda v: v in core.FOOTNOTE_STYLES,
    # Desktop: how much of a note's Markdown shows away from the cursor,
    # and what Mixed shows. Cohere has the same levels and parts.
    "markdown_level": lambda v: v in ("minimal", "mixed", "maximal"),
    "markdown_shown": lambda v: isinstance(v, list) and all(
        m in ("headings", "lists", "boxes", "text", "links", "footnotes", "comments") for m in v),
    # What came before, read when markdown_level isn't there: hide_marks, a
    # list of the parts to hide, and until 0.2.13 hide_syntax, one switch.
    "hide_marks": lambda v: isinstance(v, list) and all(
        m in ("headings", "body", "links", "footnotes", "comments") for m in v),
    # Saved beside hide_marks: tells links left showing on purpose from a
    # hide_marks that 0.2.14 saved, before links had a switch of their own.
    "hide_links": lambda v: isinstance(v, bool),
    "hide_syntax": lambda v: isinstance(v, bool),
    "sidebar_folders": lambda v: isinstance(v, bool),
    # Desktop: whether the app asks GitHub for newer releases.
    "update_check": lambda v: isinstance(v, bool),
    # Desktop citations: off until a student who uses Zotero turns them
    # on; bib_file is a chosen .bib ("" searches the vault, as decks do).
    "citations": lambda v: isinstance(v, bool),
    "bib_file": lambda v: isinstance(v, str) and (
        v == "" or (v.lower().endswith(".bib") and os.path.isfile(v))),
    # Desktop: a new vault takes effect when the app restarts.
    "vault": lambda v: isinstance(v, str) and os.path.isabs(v) and os.path.isdir(v),
    # Desktop hotkeys: command id -> combination, "" for none.
    "keybindings": lambda v: isinstance(v, dict) and all(
        isinstance(k, str) and isinstance(c, str) and len(c) < 40 for k, c in v.items()),
}


class Service:
    def __init__(self, vault: Path):
        self.storage = core.VaultStorage(
            vault, history=core.NoteHistory(core._config_root("folio") / "history"))
        self._config_lock = threading.Lock()
        self._bib_cache = None          # ((path, mtime_ns), parsed entries)
        self._export_fonts = None       # typst's font families, asked once
        self._titles = core.NoteTitles()

    # ── helpers ──

    def _note_path(self, path) -> Path:
        """An absolute path inside the vault, or refused."""
        if not isinstance(path, str) or not path:
            raise ServiceError(REFUSED, "path is required")
        p = Path(path)
        plain = core._win_plain(p)
        vault = Path(os.path.abspath(self.storage.vault_dir))
        if not os.path.abspath(plain).startswith(str(vault) + os.sep):
            raise ServiceError(REFUSED, f"not in the vault: {path}")
        return core._win_long(plain)

    def _entry(self, path) -> core.Entry:
        p = self._note_path(path)
        if not p.is_file():
            raise ServiceError(REFUSED, f"no such note: {path}")
        rel = os.path.relpath(core._win_plain(p), self.storage.vault_dir)
        return core.Entry(path=p, name=os.path.splitext(rel)[0],
                          modified=p.stat().st_mtime)

    @staticmethod
    def _note_json(e: core.Entry, pinned: set) -> dict:
        # The interface groups notes into folders by "/", and renaming
        # treats "/" as "this folder under the notes directory", so names
        # always cross with "/" -- on Windows they're built with "\".
        # Pins keep the platform's own form, as they're saved.
        return {"path": str(core._win_plain(e.path)), "name": _slashed(e.name),
                "modified": e.modified, "pinned": e.name in pinned}

    def _pinned(self) -> set:
        return set(core._load_config().get("pinned", []))

    def _update_config(self, **changes):
        with self._config_lock:
            cfg = core._load_config()
            cfg.update(changes)
            core._save_config(cfg)

    # ── app ──

    async def app_info(self):
        return {
            "protocol": PROTOCOL_VERSION,
            "vault": str(self.storage.vault_dir),
            # FOLIO_VAULT outranks the vault setting, so changing it would do nothing.
            "vault_from_env": bool(core._env("VAULT")),
            "platform": sys.platform,
            "frontmatter": list(core._FRONTMATTER_PROPS),
            "pdf_engines": list(core.PDF_ENGINES),
            "markdown_reference": core.MARKDOWN_CHEAT_SHEET,
            "tools": {"pandoc": bool(core.detect_pandoc()),
                      "typst": bool(core.detect_typst()),
                      "libreoffice": bool(core.detect_libreoffice())},
        }

    # ── notes ──

    async def notes_list(self, query: str = "", titles: bool = False):
        """The notes, best match first. With titles, each carries its
        frontmatter title too, and searching matches the title as well."""
        def run():
            entries = self.storage.list_entries()
            if not titles:
                return [(e, None) for e in core.fuzzy_filter_entries(entries, query or "")]
            return [(e, self._titles.get(e)) for e in self._titles.filter(entries, query or "")]
        pinned = self._pinned()
        out = []
        for e, title in await asyncio.to_thread(run):
            j = self._note_json(e, pinned)
            if title is not None:
                j["title"] = title
            out.append(j)
        return out

    async def notes_read(self, path):
        e = self._entry(path)
        text = await asyncio.to_thread(self.storage.read_entry, e)
        # The note as found, as the terminal app records on opening.
        await asyncio.to_thread(self.storage.snapshot, e, text)
        return {"text": text, "mtime_ns": self._mtime(e)}

    @staticmethod
    def _mtime(e: core.Entry) -> str:
        # A string: nanosecond timestamps are past the 2**53 a JavaScript
        # number holds exactly, so a number came back rounded, never
        # matched, and every save looked like a change on disk.
        return str(e.path.stat().st_mtime_ns)

    async def notes_save(self, path, text, base_mtime_ns=None, force=False):
        """Save, refusing -- unless force -- when the note changed on disk
        since base_mtime_ns, so a synced edit is never silently overwritten."""
        e = self._entry(path)
        if base_mtime_ns is not None and not force:
            now = self._mtime(e)
            if now != str(base_mtime_ns):
                raise ServiceError(CHANGED_ON_DISK, "The note changed on disk.",
                                   {"mtime_ns": now})
        await asyncio.to_thread(self.storage.save_entry, e, text)
        return {"mtime_ns": self._mtime(e)}

    async def notes_close(self, path, text):
        """Leaving a note: record its last text in the history."""
        e = self._entry(path)
        await asyncio.to_thread(self.storage.snapshot, e, text)
        return {}

    async def notes_create(self, name):
        e = await asyncio.to_thread(self.storage.create_entry, name)
        return self._note_json(e, self._pinned())

    async def notes_rename(self, path, name):
        old = self._entry(path)
        try:
            e = await asyncio.to_thread(self.storage.rename_entry, old, name)
        except FileExistsError:
            raise ServiceError(REFUSED, f"There's already a note called “{name}”.")
        self._carry_pin(old.name, e.name)
        return self._note_json(e, self._pinned())

    async def notes_move(self, path, folder=""):
        """Move a note into folder ("" for the top level), keeping its name."""
        old = self._entry(path)
        try:
            e = await asyncio.to_thread(self.storage.move_entry, old, folder)
        except FileExistsError:
            base = _slashed(old.name).rsplit("/", 1)[-1]
            raise ServiceError(REFUSED, f"“{folder or 'Notes'}” already has a note called “{base}”.")
        self._carry_pin(old.name, e.name)
        return self._note_json(e, self._pinned())

    def _carry_pin(self, old: str, new: str):
        """A pinned note stays pinned under its new name."""
        if old == new:
            return
        with self._config_lock:
            cfg = core._load_config()
            pins = cfg.get("pinned", [])
            if old in pins:
                cfg["pinned"] = sorted({new if p == old else p for p in pins})
                core._save_config(cfg)

    # ── folders ──

    async def folders_list(self):
        return await asyncio.to_thread(self.storage.list_folders)

    async def folders_rename(self, folder, name):
        try:
            new, moved = await asyncio.to_thread(self.storage.rename_folder, folder, name)
        except FileExistsError:
            raise ServiceError(REFUSED, f"There's already a folder called “{name}”.")
        except ValueError as e:
            raise ServiceError(REFUSED, str(e))
        for p, e in moved:
            old = os.path.splitext(os.path.relpath(p, self.storage.vault_dir))[0]
            self._carry_pin(old, e.name)
        pinned = self._pinned()
        return {"name": new, "moved": [{"from": str(p), "note": self._note_json(e, pinned)}
                                       for p, e in moved]}

    async def folders_trash(self, folder):
        try:
            n, gone = await asyncio.to_thread(self.storage.trash_folder, folder)
        except ValueError as e:
            raise ServiceError(REFUSED, str(e))
        return {"trashed": n, "removed": gone}

    async def folders_create(self, name):
        try:
            rel = await asyncio.to_thread(self.storage.create_folder, name)
        except FileExistsError:
            raise ServiceError(REFUSED, f"There's already a folder called “{name}”.")
        except ValueError as e:
            raise ServiceError(REFUSED, str(e))
        return {"name": rel}

    async def notes_duplicate(self, path):
        return {"name": _slashed(await asyncio.to_thread(
            self.storage.duplicate_entry, self._entry(path)))}

    async def notes_conflict_copy(self, path, text):
        return {"name": _slashed(await asyncio.to_thread(
            self.storage.save_conflict_copy, self._entry(path), text))}

    async def notes_trash(self, path):
        await asyncio.to_thread(self.storage.delete_entry, self._entry(path))
        return {}

    async def notes_pin(self, path, pinned=True):
        name = self._entry(path).name
        with self._config_lock:
            cfg = core._load_config()
            pins = set(cfg.get("pinned", []))
            (pins.add if pinned else pins.discard)(name)
            cfg["pinned"] = sorted(pins)
            core._save_config(cfg)
        return {"pinned": bool(pinned)}

    # ── trash ──

    async def trash_list(self):
        # Notes by name, as everywhere; a trashed export with its extension,
        # so "essay.pdf" is not mistaken for the note "essay".
        return [{"path": str(p), "name": p.stem if p.suffix == ".md" else p.name,
                 "modified": p.stat().st_mtime}
                for p in await asyncio.to_thread(self.storage.list_trash, True)]

    async def trash_restore(self, path):
        p = Path(path)
        if p.parent != self.storage.vault_dir / ".trash" or not p.is_file():
            raise ServiceError(REFUSED, f"not in the trash: {path}")
        dest = await asyncio.to_thread(self.storage.restore_trashed, p)
        return {"path": str(core._win_plain(dest))}

    async def trash_empty(self):
        return {"deleted": await asyncio.to_thread(self.storage.empty_trash, True)}

    # ── history ──

    async def history_list(self, path, text=None):
        e = self._entry(path)
        if self.storage.history is None:
            return []
        versions = await asyncio.to_thread(self.storage.history.versions, e.path, text)
        out = []
        for when, f in versions:
            body = f.read_text(encoding="utf-8")
            out.append({"version": str(f), "when": when.isoformat(),
                        "label": core._friendly_time(when),
                        # As the status bar counts: without the frontmatter.
                        "words": core._word_count(body),
                        "same_as_text": text is not None and body == text})
        return out

    def _version_file(self, version) -> Path:
        f = Path(version)
        root = self.storage.history.root if self.storage.history else None
        if root is None or root not in f.parents or not f.is_file():
            raise ServiceError(REFUSED, f"no such version: {version}")
        return f

    async def history_read(self, version):
        return {"text": self._version_file(version).read_text(encoding="utf-8")}

    async def history_restore_copy(self, path, version):
        e, f = self._entry(path), self._version_file(version)
        when = core.NoteHistory._when(f)
        copy = await asyncio.to_thread(self.storage.save_version_copy, e,
                                       when, f.read_text(encoding="utf-8"))
        return self._note_json(copy, self._pinned())

    # ── export ──

    async def export_run(self, path, text, format, _request_id=None):
        if format not in ("pdf", "docx"):
            raise ServiceError(REFUSED, f"unknown format: {format}")
        e = self._entry(path)
        messages = []

        def notify(message, duration=None):
            messages.append(message)
            send({"jsonrpc": "2.0", "method": "export.progress",
                  "params": {"request": _request_id, "message": message}})

        engine = core._initial_pdf_engine(core._load_config())
        out = await core.export_note(self.storage, e, text, format, engine, notify,
                                     export_font=str(core._load_config().get("export_font") or ""))
        if out is None:
            message = messages[-1] if messages else "Export failed."
            # The terminal says where the log is; a window can open it.
            log = self.storage.vault_dir / ".folio" / "export-error.log"
            data = None
            if "(see " in message and log.exists():
                message = message[:message.rindex(" (see ")]
                data = {"log": str(core._win_plain(log))}
            raise ServiceError(FAILED, message, data)
        return {"path": str(core._win_plain(out)), "message": messages[-1]}

    async def exports_trash(self, path):
        p = Path(path)
        exports = await asyncio.to_thread(self.storage.list_export_paths)
        if not any(core._win_plain(q) == core._win_plain(p) for q in exports):
            raise ServiceError(REFUSED, f"not an export: {path}")
        await asyncio.to_thread(self.storage.trash_export, core._win_plain(p))
        return {}

    async def exports_list(self):
        paths = await asyncio.to_thread(self.storage.list_export_paths)
        files = sorted(paths, key=lambda p: p.stat().st_mtime, reverse=True)
        return [{"path": str(p), "name": p.name, "kind": p.suffix.lstrip(".").upper(),
                 "modified": p.stat().st_mtime} for p in files]

    # ── spelling and citations ──

    async def spell_check(self, text, lang=""):
        # Citation keys (@lewis1943) aren't words; blank them, as the
        # terminal's spell check does, so positions still line up.
        text = re.sub(r"@\S+", lambda m: " " * len(m.group()), text)
        try:
            misspelled, suggestions = await core._spell_check(text, lang or "en_US")
        except core.SpellCheckError as exc:
            raise ServiceError(FAILED, str(exc))
        return {"misspelled": misspelled, "suggestions": suggestions}

    async def spell_add(self, word, lang=""):
        try:
            await core._aspell_run(("-a", f"--lang={lang or 'en_US'}"), f"*{word}\n#\n")
        except core.SpellCheckError as exc:
            raise ServiceError(FAILED, str(exc))
        return {}

    async def spell_dicts(self):
        return await asyncio.to_thread(core._aspell_dicts)

    async def fonts_export(self):
        """The families an export can be set in: what typst finds."""
        if self._export_fonts is None:
            self._export_fonts = await asyncio.to_thread(core.typst_font_families)
        return self._export_fonts

    async def bib_entries(self):
        """The .bib's entries with title, authors, year and Chicago notes,
        and the keys inserted most recently. Parsed again only when the
        file changes: a Zotero library runs to thousands of entries."""
        def load():
            p = core._find_bib_file(self.storage.vault_dir)
            if not p:
                return None, "no_file", []
            try:
                stamp = (str(p), p.stat().st_mtime_ns)
            except OSError:
                return p, "not_exists", []
            if self._bib_cache and self._bib_cache[0] == stamp:
                entries = self._bib_cache[1]
            else:
                try:
                    entries = core.load_bib_details(p)
                except Exception as exc:     # a .bib this parser can't read
                    return p, str(exc), []
                self._bib_cache = (stamp, entries)
            return p, (None if entries else "no_entries"), entries
        path, error, entries = await asyncio.to_thread(load)
        recent = core._load_config().get("citation_history", [])
        return {"file": str(path) if path else None, "error": error, "entries": entries,
                "recent": recent if isinstance(recent, list) else []}

    async def bib_used(self, key):
        """Put a citekey at the front of the recent list (100 kept)."""
        with self._config_lock:
            core.record_citation_use(key)
        return {"ok": True}

    async def bib_list(self):
        entries, path, _mtime, error = await asyncio.to_thread(
            core._load_bib_entries, self.storage.vault_dir)
        return {"file": str(path) if path else None, "error": error or None,
                "citekeys": [b.citekey for b in entries]}

    # ── editing ──

    @staticmethod
    def _edit(result):
        text, cursor = result
        return {"text": text, "cursor": cursor}

    async def edit_bold(self, text, cursor, selection=None):
        return self._edit(core.toggle_bold(text, cursor, tuple(selection) if selection else None))

    async def edit_italic(self, text, cursor, selection=None):
        return self._edit(core.toggle_italic(text, cursor, tuple(selection) if selection else None))

    async def edit_footnote(self, text, cursor):
        style = str(core._load_config().get("footnote_style") or "inline")
        return self._edit(core.insert_footnote(text, cursor, style))

    async def edit_comment(self, text, cursor):
        return self._edit(core.insert_comment(text, cursor))

    async def edit_insert_frontmatter(self, text):
        new_text, message = core.insert_frontmatter(text)
        return {"text": new_text, "message": message}

    async def edit_continue_list(self, line):
        return {"continuation": core._list_continuation(line)}

    async def frontmatter_get(self, text):
        fields, extra = core.frontmatter_fields(text)
        yaml = core.parse_yaml_frontmatter(text)
        # The citation keys, for the form to show when citations are on;
        # None when the note does not have the key at all.
        cite = {k: (str(yaml[k]) if k in yaml else None) for k in ("csl", "bibliography")}
        return {"fields": fields, "extra": extra, "citation": cite,
                "notes": str(yaml.get("notes", "")).strip().lower()}

    async def citations_styles(self):
        """The bundled citation styles, each style:'s default, and the
        .bib chosen in Settings (or found in the notes directory)."""
        bib = await asyncio.to_thread(core._find_bib_file, self.storage.vault_dir)
        return {"styles": [{"file": f, "label": label} for f, label in core.bundled_csls()],
                "defaults": dict(core._DEFAULT_CSLS),
                "bib": str(bib) if bib else None}

    async def frontmatter_set(self, text, fields):
        return {"text": core.set_frontmatter_fields(text, fields)}

    async def outline(self, text):
        return [{"line": line, "level": level, "title": title}
                for line, level, title in core._extract_headings(text)]

    async def find(self, text, query):
        return core.find_matches(text, query)

    async def replace_all(self, text, query, replacement):
        new_text, count = core.replace_all(text, query, replacement)
        return {"text": new_text, "count": count}

    async def counts(self, text):
        body, notes = core._word_counts(text)
        return {"words": body + notes, "body": body, "notes": notes,
                "paragraphs": core._para_count(text)}

    async def pages(self, path, text):
        """How many pages the note's PDF would run to; null when it can't
        be laid out (no typst, a missing bibliography, an error)."""
        e = self._entry(path)
        n = await core.export_note(self.storage, e, text, "pdf", "typst", lambda *a, **k: None,
                                   export_font=str(core._load_config().get("export_font") or ""),
                                   pages_only=True)
        return {"pages": n}

    async def preview(self, path, text):
        """The note's pages as its PDF would print them, each as SVG;
        null when it can't be laid out."""
        e = self._entry(path)
        svgs = await core.export_note(self.storage, e, text, "pdf", "typst", lambda *a, **k: None,
                                      export_font=str(core._load_config().get("export_font") or ""),
                                      preview=True)
        return {"pages": svgs}

    async def image_read(self, path, src):
        """A note's image, for the editor to draw: a web address as it is,
        a file in the vault as a data: URL, anything else null."""
        if re.match(r"https?://|data:image/", src, re.IGNORECASE):
            return {"url": src}
        note_dir = self._entry(path).path.parent
        url = await asyncio.to_thread(core.image_data_url, src, note_dir, self.storage.vault_dir)
        return {"url": url}

    # ── settings and files ──

    async def config_get(self):
        cfg = core._load_config()
        out = {k: cfg.get(k) for k in _SETTINGS}
        out["pdf_engine"] = core._initial_pdf_engine(cfg)
        return out

    async def config_set(self, key, value):
        if key not in _SETTINGS or not _SETTINGS[key](value):
            raise ServiceError(REFUSED, f"cannot set {key} to {value!r}")
        self._update_config(**{key: value})
        return {key: value}

    async def files_open(self, path):
        return {"ok": core._open_externally(path)}

    async def files_reveal(self, path):
        return {"ok": core._reveal_in_file_manager(path)}


# "notes.list" -> Service.notes_list, for every public coroutine.
_METHODS = {name.replace("_", ".", 1): name for name in dir(Service)
            if not name.startswith("_") and asyncio.iscoroutinefunction(getattr(Service, name))}

_write_lock = threading.Lock()
_out = None


def send(message: dict):
    data = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
    with _write_lock:
        _out.write(data)
        _out.flush()


async def _handle(service: Service, request: dict):
    rid = request.get("id")
    try:
        if request.get("jsonrpc") != "2.0" or not isinstance(request.get("method"), str):
            raise ServiceError(-32600, "invalid request")
        name = _METHODS.get(request["method"])
        if name is None:
            raise ServiceError(-32601, f"no such method: {request['method']}")
        params = request.get("params") or {}
        if not isinstance(params, dict):
            raise ServiceError(-32602, "params must be an object")
        if name == "export_run":
            params = dict(params, _request_id=rid)
        try:
            result = await getattr(service, name)(**params)
        except TypeError as exc:
            raise ServiceError(-32602, f"bad params for {request['method']}: {exc}")
        reply = {"jsonrpc": "2.0", "id": rid, "result": result}
    except ServiceError as exc:
        reply = {"jsonrpc": "2.0", "id": rid,
                 "error": {"code": exc.code, "message": exc.message, "data": exc.data}}
    except Exception as exc:  # a bug, not a refusal: report it and carry on
        print(f"folio service: {request.get('method')} failed: {exc!r}", file=sys.stderr)
        reply = {"jsonrpc": "2.0", "id": rid,
                 "error": {"code": -32603, "message": f"internal error: {exc}"}}
    if rid is not None:
        send(reply)


def _default_vault_dir() -> Path:
    """The vault the terminal app would open, without creating config."""
    if core._env("VAULT"):
        return Path(core._env("VAULT"))
    cfg = core._load_config()
    if cfg.get("vault"):
        return Path(cfg["vault"]).expanduser()
    vault = core._default_vault()
    vault.mkdir(parents=True, exist_ok=True)
    cfg["vault"] = str(vault)          # kept alongside any other settings
    core._save_config(cfg)
    return vault


def serve(vault: Path | None = None) -> int:
    """Run until stdin closes."""
    global _out
    _out = sys.stdout.buffer
    # Anything else that writes to stdout would corrupt the protocol.
    sys.stdout = sys.stderr
    core._migrate_config()
    service = Service(vault or _default_vault_dir())

    async def main():
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue()

        def reader():
            for raw in sys.stdin.buffer:
                loop.call_soon_threadsafe(queue.put_nowait, raw)
            loop.call_soon_threadsafe(queue.put_nowait, None)

        threading.Thread(target=reader, daemon=True).start()
        send({"jsonrpc": "2.0", "method": "ready",
              "params": {"protocol": PROTOCOL_VERSION}})
        tasks = set()
        while True:
            raw = await queue.get()
            if raw is None:
                break
            line = raw.strip()
            if not line:
                continue
            try:
                request = json.loads(line)
            except ValueError:
                send({"jsonrpc": "2.0", "id": None,
                      "error": {"code": -32700, "message": "parse error"}})
                continue
            task = asyncio.ensure_future(_handle(service, request))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(main())
    return 0


if __name__ == "__main__":
    sys.exit(serve())
