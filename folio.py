#!/usr/bin/env python3
"""Folio — distraction-free Markdown composition for Obsidian vaults."""

from __future__ import annotations

import asyncio
import bisect
import inspect
import io
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from prompt_toolkit import Application
from prompt_toolkit.application.current import get_app
from prompt_toolkit.cursor_shapes import CursorShape
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.mouse_events import MouseEventType
from prompt_toolkit.layout.containers import (
    ConditionalContainer, DynamicContainer, Float, FloatContainer,
    HSplit, VSplit, Window, WindowAlign,
)
from prompt_toolkit.data_structures import Point
from prompt_toolkit.layout.controls import (
    BufferControl, FormattedTextControl, UIContent, UIControl,
)
from prompt_toolkit.layout.dimension import Dimension as D
from prompt_toolkit.layout.layout import Layout
from prompt_toolkit.layout.processors import Processor, Transformation
from prompt_toolkit.lexers import Lexer as PtLexer
from prompt_toolkit.styles import DynamicStyle, Style as PtStyle
from prompt_toolkit.utils import get_cwidth
from prompt_toolkit.widgets import Button, Dialog, Label, TextArea

# ════════════════════════════════════════════════════════════════════════
#  Data Models
# ════════════════════════════════════════════════════════════════════════


@dataclass
class Entry:
    """A markdown file in the vault."""
    path: Path          # Full path to the .md file
    name: str           # Filename without .md extension
    modified: float     # os.path.getmtime timestamp


@dataclass
class BibEntry:
    """Minimal .bib entry for search and insertion."""
    citekey: str


# ════════════════════════════════════════════════════════════════════════
#  Storage
# ════════════════════════════════════════════════════════════════════════


def _ensure_writable(d: "Path") -> bool:
    """Ensure directory d exists and is writable, repairing perms if needed.

    Export dirs can end up read-only (e.g. 0555) on some setups — notably
    Syncthing-managed folders — which makes pandoc/LibreOffice fail to
    write output. Add owner rwx so exports can land there.
    """
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    if os.access(d, os.W_OK):
        return True
    try:
        d.chmod(d.stat().st_mode | 0o700)  # ensure owner read/write/exec
    except OSError:
        pass
    return os.access(d, os.W_OK)


_FOOT_INI = Path.home() / ".config" / "foot" / "foot.ini"


def _get_foot_font_size(ini_path=None):
    """Read the size= from foot.ini's font line, or None."""
    p = ini_path or _FOOT_INI
    try:
        m = re.search(r"(?m)^font\s*=.*?size=(\d+)",
                      p.read_text(encoding="utf-8"))
        return int(m.group(1)) if m else None
    except OSError:
        return None


def _set_foot_font_size(size, ini_path=None):
    """Write size= into foot.ini's font line (foot has no runtime escape
    for font changes, so this takes effect when the terminal restarts).
    Returns True on success."""
    p = ini_path or _FOOT_INI
    try:
        if p.exists():
            text = p.read_text(encoding="utf-8")
            if re.search(r"(?m)^font\s*=.*size=\d+", text):
                text = re.sub(r"(?m)^(font\s*=[^\n]*?size=)\d+",
                              lambda m: m.group(1) + str(size), text)
            elif re.search(r"(?m)^font\s*=", text):
                text = re.sub(r"(?m)^(font\s*=[^\n]*)$",
                              lambda m: m.group(1) + f":size={size}",
                              text, count=1)
            elif "[main]" in text:
                text = text.replace(
                    "[main]", f"[main]\nfont=Noto Sans Mono:size={size}", 1)
            else:
                text = f"[main]\nfont=Noto Sans Mono:size={size}\n" + text
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            text = f"[main]\nfont=Noto Sans Mono:size={size}\n"
        p.write_text(text, encoding="utf-8")
        return True
    except OSError:
        return False


# Characters Windows refuses in a filename, and the device names it
# reserves regardless of extension. Enforced on every platform, not only
# Windows: a vault is a synced folder, so a note titled "Chapter 1: The
# Beginning" created on the deck becomes a file that cannot be written on
# the student's laptop -- a sync error nobody is positioned to debug.
_ILLEGAL_CHARS = '<>:"|?*\\'
_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def _safe_component(part: str) -> str:
    """Make one path component safe to use as a filename anywhere."""
    out = "".join(
        "-" if (ch in _ILLEGAL_CHARS or ord(ch) < 32) else ch for ch in part
    )
    # Windows silently strips trailing dots and spaces, so a name ending
    # in one is written to a different path than the one we then look for.
    out = out.rstrip(". ")
    if out.split(".")[0].upper() in _RESERVED_NAMES:
        out += "_"
    return out


def safe_entry_name(name: str) -> str:
    """Sanitise a vault-relative note name, keeping its subdirectories.

    '/' is meaningful here -- rename_entry treats it as "move to this
    folder under the vault root" -- so components are cleaned
    individually. '..' is dropped rather than cleaned, so a typed name
    can never walk out of the vault.
    """
    parts = [_safe_component(p) for p in name.split("/")
             if p not in ("", ".", "..")]
    return "/".join(p for p in parts if p)


# Windows' classic file API stops at MAX_PATH, 260 characters. A vault in
# OneDrive starts a long way in -- "C:\Users\Name\OneDrive - School
# Name\Vault" is sixty-odd before the first folder -- and one deeply filed
# note took Folio down at startup with WinError 3, "the system cannot find
# the path specified", while Obsidian opened it fine. Obsidian uses the
# extended form, \\?\C:\..., which has no such limit; so does Folio for
# any path that needs it. 248 leaves room for the hidden sibling an atomic
# save writes beside the note.
_WIN_LONG = 248
_WIN_PREFIX = "\\\\?\\"


def _win_long_str(s: str, force: bool = False) -> str:
    """A Windows path in extended-length form if it is long (or forced)."""
    import ntpath
    if s.startswith(_WIN_PREFIX):
        return s
    if not force and len(s) < _WIN_LONG:
        return s
    s = ntpath.abspath(s)
    if s.startswith("\\\\"):            # \\server\share -> \\?\UNC\server\share
        return _WIN_PREFIX + "UNC\\" + s[2:]
    return _WIN_PREFIX + s


def _win_plain_str(s: str) -> str:
    """The same path without the extended-length prefix."""
    if s.startswith(_WIN_PREFIX + "UNC\\"):
        return "\\\\" + s[len(_WIN_PREFIX) + 4:]
    if s.startswith(_WIN_PREFIX):
        return s[len(_WIN_PREFIX):]
    return s


def _win_long(path, force: bool = False) -> Path:
    """path, in a form Windows can open however long it is. Unchanged
    elsewhere, and unchanged on Windows when it is short enough -- so the
    paths that pins and history are keyed on stay as they always were."""
    if sys.platform != "win32":
        return Path(path)
    return Path(_win_long_str(str(path), force))


def _win_plain(path) -> Path:
    if sys.platform != "win32":
        return Path(path)
    return Path(_win_plain_str(str(path)))


def _atomic_write_text(path: Path, text: str) -> None:
    """Replace a file's contents so that a crash leaves the old or the new.

    A plain write truncates the file first and fills it after, so power
    lost in between -- a writerdeck unplugged mid-autosave -- leaves a
    note that is empty or cut short. Writing a hidden sibling, flushing it
    to the disk and renaming it over the note is all-or-nothing.

    The sibling is a dotfile with no .md suffix, which Folio's listing,
    Obsidian and the vault watcher all skip. A symlinked note is written
    through to its target rather than replaced by a regular file. Where
    the rename is refused -- Windows, while another program holds the
    note open -- it falls back to the plain write it replaced.
    """
    target = _win_long(os.path.realpath(path))
    tmp = _win_long(target.with_name(f".{target.name}.folio-tmp"))
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        try:
            shutil.copymode(target, tmp)
        except OSError:
            pass
        try:
            os.replace(tmp, target)
        except PermissionError:
            target.write_text(text, encoding="utf-8")
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


class NoteHistory:
    """Snapshots of each note, kept outside the vault.

    Outside, as Obsidian keeps its own file recovery, and for its reason:
    whatever damages the vault -- a bad sync, a deleted folder -- cannot
    take the history with it. It also keeps Folio out of Obsidian's way
    and out of Syncthing's. Nothing here is synced, so two devices never
    write conflicting history; each keeps its own.

    Layout under root:
      index.json          {id: {"path": "/abs/path/to/note.md"}}
      <id>/<stamp>.md     one file per snapshot, stamped in UTC

    Notes are tracked by id rather than path, so a rename in Folio moves
    the history along (rename). A rename anywhere else -- Obsidian,
    Finder, restoring from the trash -- is caught the next time the note
    is recorded: a note with no history adopts an orphaned one whose
    latest snapshot holds exactly its text.

    Kept per note: the RECENT newest snapshots, plus the newest from each
    of the last DAILY_DAYS days, so yesterday's draft survives a busy
    afternoon. Snapshots are at least MIN_INTERVAL apart while saving;
    opening a note and leaving the editor record regardless.

    Best effort throughout. History exists to rescue writing, so a
    failure here must never stop a save; callers swallow OSError.
    """

    RECENT = 10
    DAILY_DAYS = 14
    MIN_INTERVAL = 300
    _STAMP = "%Y%m%dT%H%M%S.%fZ"

    def __init__(self, root: Path):
        self.root = root
        self._lock = threading.Lock()

    # ── index ──

    def _index_path(self) -> Path:
        return self.root / "index.json"

    def _load(self) -> dict:
        try:
            data = json.loads(self._index_path().read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, index: dict) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(self._index_path(), json.dumps(index, indent=1))

    @staticmethod
    def _key(path) -> str:
        # Without any extended-length prefix: whether a path carries one
        # depends on its length, and a rename can change that.
        return os.path.abspath(str(_win_plain(path)))

    # ── snapshots ──

    def _files(self, note_id: str) -> list:
        """Snapshot files for an id, newest first."""
        d = self.root / note_id
        try:
            files = [f for f in d.glob("*.md") if not f.name.startswith(".")]
        except OSError:
            return []
        return sorted(files, key=lambda f: f.name, reverse=True)

    @classmethod
    def _when(cls, f: Path) -> Optional[datetime]:
        try:
            return datetime.strptime(f.stem, cls._STAMP).replace(
                tzinfo=timezone.utc)
        except ValueError:
            return None

    def _find(self, index: dict, key: str, content: Optional[str]):
        """(id tracking this note, whether an orphan was just adopted).

        An adoption changes the index in memory only; the caller saves.
        """
        for note_id, meta in index.items():
            if meta.get("path") == key:
                return note_id, False
        if content is None:
            return None, False
        for note_id, meta in index.items():
            if os.path.exists(meta.get("path", "")):
                continue
            files = self._files(note_id)
            try:
                if files and files[0].read_text(encoding="utf-8") == content:
                    meta["path"] = key
                    return note_id, True
            except OSError:
                continue
        return None, False

    def record(self, path, content: str, min_interval: float = 0) -> bool:
        """Snapshot content for the note at path; True if one was written.

        Skipped when it matches the latest snapshot, when the latest is
        younger than min_interval, and for a note that has never held any
        text (a fresh, empty note has nothing to recover).
        """
        with self._lock:
            index = self._load()
            key = self._key(path)
            note_id, adopted = self._find(index, key, content)
            files = self._files(note_id) if note_id else []
            if files:
                try:
                    if files[0].read_text(encoding="utf-8") == content:
                        if adopted:
                            self._save(index)
                        return False
                except OSError:
                    pass
                last = self._when(files[0])
                if (min_interval and last and
                        (datetime.now(timezone.utc) - last).total_seconds()
                        < min_interval):
                    return False
            elif not content.strip():
                return False
            if not note_id:
                note_id = uuid.uuid4().hex[:12]
            index.setdefault(note_id, {})["path"] = key
            d = self.root / note_id
            d.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime(self._STAMP)
            _atomic_write_text(d / f"{stamp}.md", content)
            self._prune(note_id)
            self._save(index)
            return True

    def _prune(self, note_id: str) -> None:
        files = self._files(note_id)
        keep = set(files[:self.RECENT])
        today = datetime.now().date()
        seen_days = set()
        for f in files:
            when = self._when(f)
            if when is None:
                continue
            day = when.astimezone().date()
            if (today - day).days < self.DAILY_DAYS and day not in seen_days:
                seen_days.add(day)
                keep.add(f)
        for f in files:
            if f not in keep:
                try:
                    f.unlink()
                except OSError:
                    pass

    def rename(self, old, new) -> None:
        """Move a note's history along with a rename made in Folio."""
        with self._lock:
            index = self._load()
            note_id, _ = self._find(index, self._key(old), None)
            if note_id:
                index[note_id]["path"] = self._key(new)
                self._save(index)

    def versions(self, path, content: Optional[str] = None) -> list:
        """(when, snapshot path) for a note, newest first.

        content, when given, lets a note renamed outside Folio find its
        history before anything has been recorded under the new name.
        """
        with self._lock:
            index = self._load()
            note_id, adopted = self._find(index, self._key(path), content)
            if not note_id:
                return []
            if adopted:
                self._save(index)
            out = []
            for f in self._files(note_id):
                when = self._when(f)
                if when:
                    out.append((when, f))
            return out


class VaultStorage:
    def __init__(self, vault_dir: Path, history: Optional[NoteHistory] = None):
        self.vault_dir = vault_dir
        # None outside the running app, so tests and tools that open a
        # vault never write snapshots into the real config directory.
        self.history = history
        self.pdf_dir = vault_dir / "pdf"
        self.docx_dir = vault_dir / "docx"
        self.vault_dir.mkdir(parents=True, exist_ok=True)
        self.pdf_dir.mkdir(parents=True, exist_ok=True)
        self.docx_dir.mkdir(parents=True, exist_ok=True)
        # Repair read-only export dirs so exports can be written.
        _ensure_writable(self.pdf_dir)
        _ensure_writable(self.docx_dir)

    def list_export_paths(self):
        """The .pdf/.docx files that belong in the exports listing.

        Skips hidden files. Syncing a vault from macOS drags AppleDouble
        sidecars (._name.pdf) along with it, and they otherwise fill the
        exports screen with entries that cannot be printed or shared --
        on a writerdeck they crowded the real exports off the list.

        Shared by the exports listing and the background watcher that
        decides when to refresh it, so the two cannot disagree about
        which files count. iter_md_paths exists for the same reason.
        """
        out = []
        for d in (self.pdf_dir, self.docx_dir):
            if not d.is_dir():
                continue
            for ext in ("*.pdf", "*.docx"):
                out.extend(p for p in d.glob(ext)
                           if not p.name.startswith("."))
        return out

    def iter_md_paths(self):
        """Yield the .md files that belong in the vault listing.

        Skips hidden files, files inside hidden directories (e.g.
        Syncthing's .stversions/.stfolder), and the pdf/docx export
        dirs. Shared by list_entries and the background vault watcher so
        both agree on exactly which files count.
        """
        for p, _ in self._iter_md():
            yield p

    def _walk_md(self):
        """(full path, vault-relative path) of each note, as strings.

        The one walk behind the listing and the background watcher, so the
        two can never disagree about which files count. os.walk on plain
        strings, not pathlib's rglob: per-file Path objects, relative_to
        and is_relative_to cost about a second for 823 notes on a Pi Zero
        2 W, and the watcher's walk held the interpreter long enough to
        stall the screen mid-scroll every thirty seconds.

        Hidden folders and the pdf/docx export folders are never entered.
        On Windows the walk runs in extended-length form, so folders
        nested past MAX_PATH are still searched.
        """
        root = str(_win_long(self.vault_dir, force=True))
        skip = {os.path.normcase(str(_win_long(d, force=True)))
                for d in (self.pdf_dir, self.docx_dir)}
        win = sys.platform == "win32"
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [
                d for d in dirnames if not d.startswith(".")
                and os.path.normcase(os.path.join(dirpath, d)) not in skip]
            rel_dir = os.path.relpath(dirpath, root)
            for name in filenames:
                if name.startswith("."):
                    continue
                if not (name.lower() if win else name).endswith(".md"):
                    continue
                rel = name if rel_dir == os.curdir else os.path.join(rel_dir, name)
                yield os.path.join(dirpath, name), rel

    def _iter_md(self):
        """(path, vault-relative Path) for each note. On Windows a path
        comes back in the form it needs: plain when short, extended when
        long."""
        for _, rel in self._walk_md():
            yield _win_long(self.vault_dir / rel), Path(rel)

    def md_signature(self):
        """A fingerprint of every note -- path, mtime, size -- that changes
        when one is added, removed or rewritten. For the watcher."""
        sig = []
        for full, _ in self._walk_md():
            try:
                st = os.stat(full)
            except OSError:
                continue
            sig.append((full, st.st_mtime_ns, st.st_size))
        sig.sort()
        return tuple(sig)

    def list_entries(self) -> list[Entry]:
        """List .md files recursively, sorted by modified desc.

        A note that cannot be examined is still listed, at the bottom,
        rather than allowed to stop the listing: one unreadable file used
        to take the whole app down before it drew a screen.
        """
        entries = []
        for full, rel in self._walk_md():
            try:
                modified = os.stat(full).st_mtime
            except OSError:
                modified = 0.0
            entries.append(Entry(
                path=_win_long(self.vault_dir / rel),
                name=os.path.splitext(rel)[0], modified=modified,
            ))
        return sorted(entries, key=lambda e: e.modified, reverse=True)

    def read_entry(self, entry: Entry) -> str:
        return entry.path.read_text(encoding="utf-8")

    def save_entry(self, entry: Entry, content: str) -> None:
        _atomic_write_text(entry.path, content)
        self.snapshot(entry, content, NoteHistory.MIN_INTERVAL)

    def snapshot(self, entry: Entry, content: str, min_interval: float = 0) -> None:
        """Record a history snapshot, never letting a failure escape."""
        if self.history is None:
            return
        try:
            self.history.record(entry.path, content, min_interval)
        except (OSError, ValueError):
            pass

    def create_entry(self, name: str) -> Entry:
        name = safe_entry_name(name) or "untitled"
        path = _win_long(self.vault_dir / f"{name}.md")
        _win_long(path.parent).mkdir(parents=True, exist_ok=True)
        path.touch()
        return Entry(path=path, name=name, modified=path.stat().st_mtime)

    def rename_entry(self, entry: Entry, new_name: str) -> Entry:
        new_name = safe_entry_name(new_name) or "untitled"
        if "/" not in new_name:
            # No slash — rename within same directory
            new_path = _win_plain(entry.path).parent / f"{new_name}.md"
        else:
            # Has slash — resolve relative to vault root
            new_path = self.vault_dir / f"{new_name}.md"
        _win_long(new_path.parent).mkdir(parents=True, exist_ok=True)
        _win_long(entry.path).rename(_win_long(new_path))
        if self.history is not None:
            try:
                self.history.rename(entry.path, new_path)
            except (OSError, ValueError):
                pass
        rel = new_path.relative_to(self.vault_dir).with_suffix("")
        new_path = _win_long(new_path)
        return Entry(path=new_path, name=str(rel), modified=new_path.stat().st_mtime)

    def delete_entry(self, entry: Entry) -> None:
        # Soft delete: move into the vault's .trash/ (the same folder
        # Obsidian uses for its vault trash), bumping the name on
        # collision. iter_md_paths skips dot-dirs, so trashed notes
        # disappear from the list and the watcher automatically.
        trash = self.vault_dir / ".trash"
        trash.mkdir(parents=True, exist_ok=True)
        dest = trash / entry.path.name
        counter = 2
        while _win_long(dest).exists():
            dest = trash / f"{entry.path.stem} {counter}{entry.path.suffix}"
            counter += 1
        shutil.move(str(_win_long(entry.path)), str(_win_long(dest)))

    def list_trash(self) -> list[Path]:
        """Trashed notes, newest first."""
        trash = self.vault_dir / ".trash"
        if not trash.is_dir():
            return []
        files = [p for p in trash.glob("*.md") if not p.name.startswith(".")]

        def mtime(p):
            try:
                return p.stat().st_mtime
            except OSError:
                return 0.0

        files.sort(key=mtime, reverse=True)
        return files

    def restore_trashed(self, trash_path: Path) -> Path:
        """Move a trashed note back into the vault root (the origin
        folder isn't recorded), bumping the name on collision."""
        dest = self.vault_dir / trash_path.name
        counter = 2
        while _win_long(dest).exists():
            dest = self.vault_dir / (
                f"{trash_path.stem} {counter}{trash_path.suffix}")
            counter += 1
        shutil.move(str(_win_long(trash_path)), str(_win_long(dest)))
        return _win_long(dest)

    def empty_trash(self) -> int:
        """Permanently delete all trashed notes; returns the count."""
        n = 0
        for p in self.list_trash():
            try:
                p.unlink()
                n += 1
            except OSError:
                pass
        return n


# ════════════════════════════════════════════════════════════════════════
#  PDF Export Helpers
# ════════════════════════════════════════════════════════════════════════

_APP_DIR = Path(__file__).resolve().parent
_REFS_DIR = _APP_DIR / "refs"
_TEMPLATES_DIR = _APP_DIR / "templates"
_FONTS_DIR = _APP_DIR / "fonts"
_CSL_DIR = _APP_DIR / "csl"
_SCREENSHOTS_DIR = _APP_DIR / "screenshots"
_DEFAULT_SPACING = "double"

# Spacings the Typst template implements. Anything else names a reference
# .docx in refs/ (dg.double, quiz, ...) that only the LibreOffice chain can
# honour, so those documents fall back to it -- see _pdf_engine.
_TYPST_SPACINGS = ("single", "double")

# PDF engines, in Options cycling order. Evaluation scaffolding: typst is
# being compared against the original docx->LibreOffice chain, and this
# setting exists so the comparison can be made on the writerdeck itself.
# Remove the option once the decision is made.
PDF_ENGINES = ("typst", "libreoffice")
_UPDATE_RECHECK_SECS = 24 * 3600.0  # re-check for updates daily while running

# File Browser (filebrowser/filebrowser) — optional web share of the vault.
FILEBROWSER_PORT = 8080


def _lan_ip():
    """Best-effort LAN IP for building the File Browser URL. No packets are
    sent (UDP connect just picks the source interface); falls back to the
    hostname / localhost when offline."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        try:
            return socket.gethostbyname(socket.gethostname())
        except OSError:
            return "127.0.0.1"
    finally:
        s.close()


def parse_yaml_frontmatter(content: str) -> dict:
    """Extract key:value pairs from YAML frontmatter fenced by ---."""
    m = re.match(r"^---\n(.*?)\n---", content, re.DOTALL)
    if not m:
        return {}
    yaml: dict[str, str] = {}
    for line in m.group(1).split("\n"):
        idx = line.find(":")
        if idx > 0:
            key = line[:idx].strip()
            val = line[idx + 1 :].strip()
            # Strip surrounding quotes
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                val = val[1:-1]
            yaml[key] = val
    return yaml


def resolve_reference_doc(yaml: dict) -> Optional[Path]:
    """Return path to the reference .docx for pandoc, or None."""
    if not _REFS_DIR.is_dir():
        return None
    # Explicit spacing: field
    if yaml.get("spacing"):
        p = _REFS_DIR / (yaml["spacing"] + ".docx")
        if p.exists():
            return p
    # Default
    p = _REFS_DIR / (_DEFAULT_SPACING + ".docx")
    if p.exists():
        return p
    # Any .docx
    for p in sorted(_REFS_DIR.glob("*.docx")):
        return p
    return None


def _env_bin(var: str) -> Optional[str]:
    """A helper binary named by an environment variable, or None.

    Set by a wrapper that already knows where it put its binaries. A
    bundler may store them under a mangled name -- Tauri suffixes
    sidecars with the target triple (pandoc-aarch64-apple-darwin), which
    no amount of searching ./bin or PATH will ever find. Highest
    precedence, so an explicit path always wins.
    """
    p = os.environ.get(var, "").strip()
    return p if p and os.path.isfile(p) else None


def _bundled_bin(name: str) -> Optional[str]:
    """Path to a helper binary shipped with the app, or None.

    Bundled tools win over PATH so a packaged build is self-contained and
    does not depend on what the host machine happens to have installed.
    A PyInstaller build unpacks to sys._MEIPASS; a source checkout just
    uses the app dir, so dropping a binary in ./bin works either way.
    """
    roots = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        roots.append(Path(meipass))
    roots.append(_APP_DIR)
    exe = name + (".exe" if sys.platform == "win32" else "")
    for root in roots:
        p = root / "bin" / exe
        if p.is_file():
            return str(p)
    return None


def detect_pandoc() -> Optional[str]:
    """Find the pandoc binary."""
    found = (_env_bin("FOLIO_PANDOC") or _env_bin("JOURNAL_PANDOC")
             or _bundled_bin("pandoc")
             or shutil.which("pandoc"))
    if found:
        return found
    for p in [
        "/usr/local/bin/pandoc",
        "/opt/homebrew/bin/pandoc",
        "/usr/bin/pandoc",
        "/snap/bin/pandoc",
    ]:
        if os.path.isfile(p):
            return p
    return None


def detect_typst() -> Optional[str]:
    """Find the typst binary (PDF export engine)."""
    found = (_env_bin("FOLIO_TYPST") or _env_bin("JOURNAL_TYPST")
             or _bundled_bin("typst")
             or shutil.which("typst"))
    if found:
        return found
    for p in [
        "/usr/local/bin/typst",
        "/opt/homebrew/bin/typst",
        "/usr/bin/typst",
        "/snap/bin/typst",
    ]:
        if os.path.isfile(p):
            return p
    return None


def detect_libreoffice() -> Optional[str]:
    """Find the LibreOffice/soffice binary."""
    if sys.platform == "darwin":
        candidates = [
            "/Applications/LibreOffice.app/Contents/MacOS/soffice",
            "/usr/local/bin/soffice",
        ]
    else:
        candidates = [
            "/usr/bin/libreoffice",
            "/usr/bin/soffice",
            "/usr/local/bin/libreoffice",
            "/snap/bin/libreoffice",
        ]
    for p in candidates:
        if os.path.isfile(p):
            return p
    return shutil.which("libreoffice") or shutil.which("soffice")


# ── Lua filter generators ─────────────────────────────────────────────


def _lua_bib_entry_xml() -> str:
    """Lua snippet: convert a Para block to a hanging-indent OpenXML raw block.

    Walks each inline element so that Emph (italic) and Strong (bold)
    formatting survive into the OpenXML output – fixing the bug where
    ``pandoc.utils.stringify`` stripped all markup from bibliography entries.
    """
    return """
local function escape_xml(s)
  s = s:gsub("&", "&amp;")
  s = s:gsub("<", "&lt;")
  s = s:gsub(">", "&gt;")
  return s
end

local function inlines_to_openxml(inlines)
  local runs = {}
  for _, inl in ipairs(inlines) do
    if inl.t == "Emph" then
      local txt = escape_xml(pandoc.utils.stringify(inl))
      table.insert(runs, string.format(
        '<w:r><w:rPr><w:i/><w:iCs/></w:rPr><w:t xml:space="preserve">%s</w:t></w:r>', txt))
    elseif inl.t == "Strong" then
      local txt = escape_xml(pandoc.utils.stringify(inl))
      table.insert(runs, string.format(
        '<w:r><w:rPr><w:b/><w:bCs/></w:rPr><w:t xml:space="preserve">%s</w:t></w:r>', txt))
    elseif inl.t == "Str" then
      table.insert(runs, string.format(
        '<w:r><w:t xml:space="preserve">%s</w:t></w:r>', escape_xml(inl.text)))
    elseif inl.t == "Space" then
      table.insert(runs, '<w:r><w:t xml:space="preserve"> </w:t></w:r>')
    elseif inl.t == "SoftBreak" or inl.t == "LineBreak" then
      table.insert(runs, '<w:r><w:t xml:space="preserve"> </w:t></w:r>')
    elseif inl.t == "Link" then
      local txt = escape_xml(pandoc.utils.stringify(inl))
      table.insert(runs, string.format(
        '<w:r><w:t xml:space="preserve">%s</w:t></w:r>', txt))
    else
      local txt = escape_xml(pandoc.utils.stringify(inl))
      if txt ~= "" then
        table.insert(runs, string.format(
          '<w:r><w:t xml:space="preserve">%s</w:t></w:r>', txt))
      end
    end
  end
  return table.concat(runs)
end

local function bib_entry_block(block)
  local runs_xml = inlines_to_openxml(block.content)
  return pandoc.RawBlock('openxml', string.format([[
<w:p>
  <w:pPr>
    <w:spacing w:after="0" w:line="480" w:lineRule="auto"/>
    <w:ind w:left="720" w:hanging="720"/>
  </w:pPr>
  %s
</w:p>]], runs_xml))
end

local function is_bib_heading(block)
  if block.t ~= "Header" then return false end
  local text = pandoc.utils.stringify(block)
  return text:match("Bibliography") or text:match("References") or text:match("Works Cited")
end
"""


def _lua_basic_filter() -> str:
    """Page break before Bibliography heading + hanging indent for entries."""
    return _lua_bib_entry_xml() + """
function Pandoc(doc)
  local new_blocks = {}
  local in_bib = false
  for i, block in ipairs(doc.blocks) do
    if is_bib_heading(block) then
      in_bib = true
      table.insert(new_blocks, pandoc.RawBlock('openxml', string.format([[
<w:p>
  <w:pPr>
    <w:pStyle w:val="Heading%d"/>
    <w:pageBreakBefore/>
  </w:pPr>
  <w:r>
    <w:t>%s</w:t>
  </w:r>
</w:p>]], block.level, pandoc.utils.stringify(block))))
    elseif in_bib and block.t == "Header" then
      in_bib = false
      table.insert(new_blocks, block)
    elseif in_bib and block.t == "Para" then
      table.insert(new_blocks, bib_entry_block(block))
    else
      table.insert(new_blocks, block)
    end
  end
  doc.blocks = new_blocks
  return doc
end"""


def _lua_coverpage_filter(yaml: dict) -> str:
    """Turabian-style cover page via OpenXML raw blocks."""
    title = yaml.get("title", "").replace('"', '\\"')
    subtitle = yaml.get("subtitle", "").replace('"', '\\"')
    author = yaml.get("author", "").replace('"', '\\"')
    course = yaml.get("course", "").replace('"', '\\"')
    instructor = yaml.get("instructor", "").replace('"', '\\"')
    date = yaml.get("date", "").replace('"', '\\"')

    return _lua_bib_entry_xml() + f"""-- Cover page format (Turabian style)
local meta_title = "{title}"
local meta_subtitle = "{subtitle}"
local meta_author = "{author}"
local meta_course = "{course}"
local meta_instructor = "{instructor}"
local meta_date = "{date}"

local function format_date(date_str)
  local months = {{
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December"
  }}
  local year, month, day = date_str:match("(%d+)-(%d+)-(%d+)")
  if year and month and day then
    local month_name = months[tonumber(month)]
    if month_name then
      return string.format("%s %d, %s", month_name, tonumber(day), year)
    end
  end
  return date_str
end

function Meta(meta)
  if meta.title and meta_title == "" then
    meta_title = pandoc.utils.stringify(meta.title)
  end
  if meta.subtitle and meta_subtitle == "" then
    meta_subtitle = pandoc.utils.stringify(meta.subtitle)
  end
  -- Placed by hand below, like the title; left in the metadata, pandoc
  -- would also print it in the reference document's Subtitle style.
  meta.subtitle = nil
  if meta.author and meta_author == "" then
    meta_author = pandoc.utils.stringify(meta.author)
  end
  if meta.course and meta_course == "" then
    meta_course = pandoc.utils.stringify(meta.course)
  end
  if meta.instructor and meta_instructor == "" then
    meta_instructor = pandoc.utils.stringify(meta.instructor)
  end
  if meta.date and meta_date == "" then
    meta_date = pandoc.utils.stringify(meta.date)
  end
  meta.author = nil
  meta.date = nil
  meta.title = nil
  meta.course = nil
  meta.instructor = nil
  return meta
end

function Pandoc(doc)
  local new_blocks = {{}}

  if meta_title and meta_title ~= "" then
    -- Turabian: with a subtitle, the title line ends with a colon and the
    -- subtitle takes the line below. A title typed with its own colon
    -- keeps just the one.
    local title_line = meta_title
    if meta_subtitle ~= "" and not meta_title:match(":%s*$") then
      title_line = meta_title .. ":"
    end
    table.insert(new_blocks, pandoc.RawBlock('openxml', string.format([[
<w:p>
  <w:pPr>
    <w:spacing w:before="2400" w:after="0" w:line="480" w:lineRule="auto"/>
    <w:jc w:val="center"/>
  </w:pPr>
  <w:r>
    <w:t>%s</w:t>
  </w:r>
</w:p>]], title_line)))
    if meta_subtitle ~= "" then
      table.insert(new_blocks, pandoc.RawBlock('openxml', string.format([[
<w:p>
  <w:pPr>
    <w:spacing w:before="0" w:after="0" w:line="480" w:lineRule="auto"/>
    <w:jc w:val="center"/>
  </w:pPr>
  <w:r>
    <w:t>%s</w:t>
  </w:r>
</w:p>]], meta_subtitle)))
    end
  end

  local gap_before_author = 4320
  local first_info = true

  if meta_author and meta_author ~= "" then
    local spacing_before = first_info and gap_before_author or 0
    first_info = false
    table.insert(new_blocks, pandoc.RawBlock('openxml', string.format([[
<w:p>
  <w:pPr>
    <w:spacing w:before="%d" w:after="0" w:line="480" w:lineRule="auto"/>
    <w:jc w:val="center"/>
  </w:pPr>
  <w:r>
    <w:t>%s</w:t>
  </w:r>
</w:p>]], spacing_before, meta_author)))
  end

  if meta_course and meta_course ~= "" then
    local spacing_before = first_info and gap_before_author or 0
    first_info = false
    table.insert(new_blocks, pandoc.RawBlock('openxml', string.format([[
<w:p>
  <w:pPr>
    <w:spacing w:before="%d" w:after="0" w:line="480" w:lineRule="auto"/>
    <w:jc w:val="center"/>
  </w:pPr>
  <w:r>
    <w:t>%s</w:t>
  </w:r>
</w:p>]], spacing_before, meta_course)))
  end

  if meta_instructor and meta_instructor ~= "" then
    local spacing_before = first_info and gap_before_author or 0
    first_info = false
    table.insert(new_blocks, pandoc.RawBlock('openxml', string.format([[
<w:p>
  <w:pPr>
    <w:spacing w:before="%d" w:after="0" w:line="480" w:lineRule="auto"/>
    <w:jc w:val="center"/>
  </w:pPr>
  <w:r>
    <w:t>%s</w:t>
  </w:r>
</w:p>]], spacing_before, meta_instructor)))
  end

  if meta_date and meta_date ~= "" then
    local formatted_date = format_date(meta_date)
    local spacing_before = first_info and gap_before_author or 0
    first_info = false
    table.insert(new_blocks, pandoc.RawBlock('openxml', string.format([[
<w:p>
  <w:pPr>
    <w:spacing w:before="%d" w:after="0" w:line="480" w:lineRule="auto"/>
    <w:jc w:val="center"/>
  </w:pPr>
  <w:r>
    <w:t>%s</w:t>
  </w:r>
</w:p>]], spacing_before, formatted_date)))
  end

  local page_break_inserted = false
  local in_bib = false
  for i, block in ipairs(doc.blocks) do
    if is_bib_heading(block) then
      in_bib = true
      if not page_break_inserted then
        page_break_inserted = true
      end
      table.insert(new_blocks, pandoc.RawBlock('openxml', string.format([[
<w:p>
  <w:pPr>
    <w:pStyle w:val="Heading%d"/>
    <w:pageBreakBefore/>
  </w:pPr>
  <w:r>
    <w:t>%s</w:t>
  </w:r>
</w:p>]], block.level, pandoc.utils.stringify(block))))
    elseif in_bib and block.t == "Header" then
      in_bib = false
      table.insert(new_blocks, block)
    elseif in_bib and block.t == "Para" then
      table.insert(new_blocks, bib_entry_block(block))
    else
      if not page_break_inserted then
        if block.t == "Header" or
           (block.t == "Para" and #block.content > 0) or
           block.t == "CodeBlock" or
           block.t == "BulletList" or
           block.t == "OrderedList" or
           block.t == "Table" or
           block.t == "BlockQuote" or
           block.t == "RawBlock" then
          table.insert(new_blocks, pandoc.RawBlock('openxml', [[
<w:p>
  <w:pPr>
    <w:pageBreakBefore/>
  </w:pPr>
</w:p>]]))
          page_break_inserted = true
        end
      end
      table.insert(new_blocks, block)
    end
  end

  if not page_break_inserted then
    table.insert(new_blocks, pandoc.RawBlock('openxml', [[
<w:p>
  <w:pPr>
    <w:pageBreakBefore/>
  </w:pPr>
</w:p>]]))
  end

  doc.blocks = new_blocks
  return doc
end"""


def _lua_header_filter(yaml: dict) -> str:
    """MLA-style header block via OpenXML raw blocks."""
    title = yaml.get("title", "").replace('"', '\\"')
    subtitle = yaml.get("subtitle", "").replace('"', '\\"')
    author = yaml.get("author", "").replace('"', '\\"')
    course = yaml.get("course", "").replace('"', '\\"')
    instructor = yaml.get("instructor", "").replace('"', '\\"')
    date = yaml.get("date", "").replace('"', '\\"')

    return _lua_bib_entry_xml() + f"""-- MLA Header format
local meta_title = "{title}"
local meta_subtitle = "{subtitle}"
local meta_author = "{author}"
local meta_course = "{course}"
local meta_instructor = "{instructor}"
local meta_date = "{date}"

local function format_date(date_str)
  local months = {{
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December"
  }}
  local year, month, day = date_str:match("(%d+)-(%d+)-(%d+)")
  if year and month and day then
    local month_name = months[tonumber(month)]
    if month_name then
      return string.format("%d %s %s", tonumber(day), month_name, year)
    end
  end
  return date_str
end

function Meta(meta)
  if meta.title and meta_title == "" then
    meta_title = pandoc.utils.stringify(meta.title)
  end
  if meta.subtitle and meta_subtitle == "" then
    meta_subtitle = pandoc.utils.stringify(meta.subtitle)
  end
  -- Placed by hand below, like the title; left in the metadata, pandoc
  -- would also print it in the reference document's Subtitle style.
  meta.subtitle = nil
  if meta.author and meta_author == "" then
    meta_author = pandoc.utils.stringify(meta.author)
  end
  if meta.course and meta_course == "" then
    meta_course = pandoc.utils.stringify(meta.course)
  end
  if meta.instructor and meta_instructor == "" then
    meta_instructor = pandoc.utils.stringify(meta.instructor)
  end
  if meta.date and meta_date == "" then
    meta_date = pandoc.utils.stringify(meta.date)
  end
  meta.author = nil
  meta.date = nil
  meta.title = nil
  meta.course = nil
  meta.instructor = nil
  return meta
end

function Pandoc(doc)
  local new_blocks = {{}}

  if meta_author and meta_author ~= "" then
    table.insert(new_blocks, pandoc.RawBlock('openxml', string.format([[
<w:p>
  <w:pPr>
    <w:spacing w:after="0" w:line="480" w:lineRule="auto"/>
  </w:pPr>
  <w:r>
    <w:t>%s</w:t>
  </w:r>
</w:p>]], meta_author)))
  end

  if meta_instructor and meta_instructor ~= "" then
    table.insert(new_blocks, pandoc.RawBlock('openxml', string.format([[
<w:p>
  <w:pPr>
    <w:spacing w:after="0" w:line="480" w:lineRule="auto"/>
  </w:pPr>
  <w:r>
    <w:t>%s</w:t>
  </w:r>
</w:p>]], meta_instructor)))
  end

  if meta_course and meta_course ~= "" then
    table.insert(new_blocks, pandoc.RawBlock('openxml', string.format([[
<w:p>
  <w:pPr>
    <w:spacing w:after="0" w:line="480" w:lineRule="auto"/>
  </w:pPr>
  <w:r>
    <w:t>%s</w:t>
  </w:r>
</w:p>]], meta_course)))
  end

  if meta_date and meta_date ~= "" then
    local formatted_date = format_date(meta_date)
    table.insert(new_blocks, pandoc.RawBlock('openxml', string.format([[
<w:p>
  <w:pPr>
    <w:spacing w:after="0" w:line="480" w:lineRule="auto"/>
  </w:pPr>
  <w:r>
    <w:t>%s</w:t>
  </w:r>
</w:p>]], formatted_date)))
  end

  if meta_title and meta_title ~= "" then
    -- MLA keeps title and subtitle on one line, joined by a colon.
    local full_title = meta_title
    if meta_subtitle ~= "" then
      if meta_title:match(":%s*$") then
        full_title = meta_title:gsub("%s*$", "") .. " " .. meta_subtitle
      else
        full_title = meta_title .. ": " .. meta_subtitle
      end
    end
    table.insert(new_blocks, pandoc.RawBlock('openxml', string.format([[
<w:p>
  <w:pPr>
    <w:spacing w:after="0" w:line="480" w:lineRule="auto"/>
    <w:jc w:val="center"/>
  </w:pPr>
  <w:r>
    <w:t>%s</w:t>
  </w:r>
</w:p>]], full_title)))
  end

  local in_bib = false
  for i, block in ipairs(doc.blocks) do
    if is_bib_heading(block) then
      in_bib = true
      table.insert(new_blocks, pandoc.RawBlock('openxml', string.format([[
<w:p>
  <w:pPr>
    <w:pStyle w:val="Heading%d"/>
    <w:pageBreakBefore/>
  </w:pPr>
  <w:r>
    <w:t>%s</w:t>
  </w:r>
</w:p>]], block.level, pandoc.utils.stringify(block))))
    elseif in_bib and block.t == "Header" then
      in_bib = false
      table.insert(new_blocks, block)
    elseif in_bib and block.t == "Para" then
      table.insert(new_blocks, bib_entry_block(block))
    else
      table.insert(new_blocks, block)
    end
  end

  doc.blocks = new_blocks
  return doc
end"""


def _generate_lua_filter(yaml: dict) -> str:
    """Dispatch to the right Lua filter based on style: field."""
    fmt = yaml.get("style", "")
    if fmt == "chicago":
        return _lua_coverpage_filter(yaml)
    if fmt == "mla":
        return _lua_header_filter(yaml)
    return _lua_basic_filter()


# ── DOCX post-processing ──────────────────────────────────────────────

_EMPTY_HEADER_XML = b"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:hdr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:p>
    <w:pPr>
      <w:pStyle w:val="Header"/>
    </w:pPr>
  </w:p>
</w:hdr>"""

_EMPTY_FOOTER_XML = b"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:ftr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:p>
    <w:pPr>
      <w:pStyle w:val="Footer"/>
    </w:pPr>
  </w:p>
</w:ftr>"""


def _author_lastname(yaml: dict) -> str:
    """Surname for the MLA running head.

    Explicit lastname: wins; otherwise take the last whitespace-separated
    token of author:. Shared by both export engines so the docx running
    head and the Typst one can never disagree about the name.
    """
    lastname = yaml.get("lastname", "")
    if lastname:
        return lastname
    parts = yaml.get("author", "").split()
    return parts[-1] if parts else ""


# Rough width of one character of 12pt Times, in twips, and the cell
# padding the Table style adds on each side. Both are estimates -- there
# is no font metric available here -- so the column algorithm below only
# has to be roughly right, and errs toward giving a column more room
# than it needs.
_CHAR_TWIPS = 125
_CELL_PAD_TWIPS = 216
_TEXT_WIDTH_TWIPS = 9360  # us-letter less the 1in side margins


def _column_widths(rows: list, total: int = _TEXT_WIDTH_TWIPS) -> list:
    """Distribute table width by what each column actually holds.

    pandoc sizes columns from the dash counts in the markdown separator
    row, which is a drawing of the source rather than an instruction
    about the output -- a row like

        | ---- | ---- | ------ | -------------------------------- |

    puts 83% of the page in the last column and leaves a "Date" heading
    three characters wide, wrapping it to three lines.

    So measure the content instead. Each column asks for enough room to
    hold its widest cell, and at minimum enough for its longest single
    word, so nothing breaks mid-word. Those requests usually exceed the
    page, and the fair way to settle it is to fill the smallest first:
    take the width evenly available, give any column asking for less
    than that exactly what it asked for, and re-divide what is left
    among the rest. Narrow columns end up at their natural size and the
    prose column absorbs the remainder, which is what a person laying
    the table out by hand would do.
    """
    n = max((len(r) for r in rows), default=0)
    if not n:
        return []
    want, need = [0] * n, [0] * n
    for row in rows:
        for i, cell in enumerate(row[:n]):
            longest_word = max((len(w) for w in cell.split()), default=1)
            need[i] = max(need[i], longest_word)
            want[i] = max(want[i], len(cell))
    to_tw = lambda c: c * _CHAR_TWIPS + _CELL_PAD_TWIPS
    need = [to_tw(max(3, c)) for c in need]
    want = [max(nd, to_tw(w)) for nd, w in zip(need, want)]

    out = [0] * n
    remaining, left = total, sorted(range(n), key=lambda i: want[i])
    while left:
        share = remaining // len(left)
        i = left[0]
        if want[i] > share:
            # Everything still unassigned wants more than its share, so
            # split what is left in proportion to the asking.
            tw = sum(want[j] for j in left) or 1
            alloc = {j: max(need[j], remaining * want[j] // tw) for j in left}
            # need is a floor, not a guarantee: one unbreakable word can
            # be wider than the paper -- a bare URL, say -- and three of
            # them would otherwise produce a table three pages wide.
            # Scale back together and let the word break instead.
            over = sum(alloc.values())
            if over > remaining:
                alloc = {j: max(1, v * remaining // over)
                         for j, v in alloc.items()}
            for j, v in alloc.items():
                out[j] = v
            remaining = 0
            break
        out[i] = want[i]
        remaining -= want[i]
        left.pop(0)
    # Every column got what it asked for and there is page left over.
    # pandoc sets the table to 100% width, so hand the slack to the
    # widest column rather than leaving the grid and the table
    # disagreeing about how wide the thing is.
    if remaining > 0 and out:
        out[out.index(max(out))] += remaining
    return out


def _cell_text_rows(table_xml: str) -> list:
    """Plain text of each cell, row by row."""
    rows = []
    for tr in re.findall(r"<w:tr\b.*?</w:tr>", table_xml, re.S):
        rows.append(["".join(re.findall(r"<w:t[^>]*>([^<]*)</w:t>", tc))
                     for tc in re.findall(r"<w:tc>.*?</w:tc>", tr, re.S)])
    return rows


def _autofit_tables(document_xml: bytes) -> bytes:
    """Re-size every table's columns to fit their contents.

    Nothing in the reference .docx can do this: the widths are direct
    formatting written onto each table, and direct formatting wins over
    a style.
    """
    def one(m):
        tbl = m.group(0)
        widths = _column_widths(_cell_text_rows(tbl))
        if not widths:
            return tbl
        gi = iter(widths)
        tbl = re.sub(r'<w:gridCol w:w="\d+"\s*/>',
                     lambda _: '<w:gridCol w:w="%d"/>' % next(gi, widths[-1]), tbl)
        ci = iter(widths * (len(_cell_text_rows(tbl)) + 1))
        tbl = re.sub(r'<w:tcW w:type="dxa" w:w="\d+"\s*/>',
                     lambda _: '<w:tcW w:type="dxa" w:w="%d"/>' % next(ci, widths[-1]),
                     tbl)
        return tbl

    xml = document_xml.decode("utf-8")
    xml = re.sub(r"<w:tbl>.*?</w:tbl>", one, xml, flags=re.S)
    return xml.encode("utf-8")


def _postprocess_docx(docx_path: str, yaml: dict) -> None:
    """Strip headers/footers and replace {{LASTNAME}} in DOCX zip."""
    fmt = yaml.get("style", "")
    strip_headers = fmt != "mla"  # strip for chicago or blank
    strip_footers = fmt == "mla"  # strip only for mla format

    lastname = _author_lastname(yaml)

    buf = io.BytesIO()
    with zipfile.ZipFile(docx_path, "r") as zin:
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                is_header = re.match(r"word/header\d*\.xml", item.filename)
                is_footer = re.match(r"word/footer\d*\.xml", item.filename)

                if item.filename == "word/document.xml":
                    data = _autofit_tables(data)
                elif strip_headers and is_header:
                    data = _EMPTY_HEADER_XML
                elif strip_footers and is_footer:
                    data = _EMPTY_FOOTER_XML
                elif is_header or is_footer:
                    # Replace {{LASTNAME}} placeholder
                    text = data.decode("utf-8")
                    if lastname:
                        text = text.replace("{{LASTNAME}} ", lastname + " ")
                        text = text.replace("{{LASTNAME}}", lastname)
                    else:
                        text = text.replace("{{LASTNAME}} ", "")
                        text = text.replace("{{LASTNAME}}", "")
                    data = text.encode("utf-8")
                zout.writestr(item, data)

    with open(docx_path, "wb") as f:
        f.write(buf.getvalue())


# ── Typst export helpers ──────────────────────────────────────────────

_MONTH_NAMES = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)


def _format_export_date(yaml: dict) -> str:
    """Render date: for the cover page / MLA header.

    Mirrors the two Lua format_date functions: Turabian writes
    "January 1, 2026", MLA writes "1 January 2026". Anything that is not
    YYYY-MM-DD passes through untouched, exactly as it does today.
    """
    raw = yaml.get("date", "")
    m = re.search(r"(\d+)-(\d+)-(\d+)", raw)
    if not m:
        return raw
    year, month, day = m.group(1), int(m.group(2)), int(m.group(3))
    if not 1 <= month <= 12:
        return raw
    name = _MONTH_NAMES[month - 1]
    if str(yaml.get("style", "")).strip().lower() == "mla":
        return f"{day} {name} {year}"
    return f"{name} {day}, {year}"


def _typst_str(s: str) -> str:
    """Quote a Python string as a Typst string literal."""
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


# Which .typ template renders which style. style: is the one key -- the
# same key the docx path reads -- so a note declares its style once and
# both engines honour it as far as each can.
#
# A note with no style: (or no frontmatter at all) gets folio.typ,
# which is Turabian without the cover page: centred title, author and
# date over a double-spaced body. That template is transcribed from
# refs/*.docx and matches the LibreOffice render exactly, so an unstyled
# note is the one case where the two engines still agree line for line.
#
# mla and chicago route to templates written to the style guides
# instead, which the docx chain cannot reproduce -- those notes are
# deliberately no longer at parity.
_DEFAULT_TEMPLATE = "folio.typ"
_TEMPLATES = {
    "mla": "mla.typ",
    "chicago": "turabian.typ",
    "turabian": "turabian.typ",
}


def _template_name(yaml: dict) -> str:
    """Filename of the .typ template that renders this note.

    Anything unrecognised falls back to the default rather than failing:
    a typo in style: should not cost a student their export.
    """
    key = str(yaml.get("style", "") or "").strip().lower()
    return _TEMPLATES.get(key, _DEFAULT_TEMPLATE)


_typst_flag_cache: dict = {}


def _typst_supports(typst: str, flag: str) -> bool:
    """Whether this typst's compile command accepts flag. Asked, once."""
    key = (typst, flag)
    if key not in _typst_flag_cache:
        try:
            r = subprocess.run([typst, "compile", "--help"], capture_output=True,
                               encoding="utf-8", errors="replace", timeout=20,
                               **_no_console())
            _typst_flag_cache[key] = flag in r.stdout
        except (OSError, subprocess.SubprocessError):
            _typst_flag_cache[key] = False
    return _typst_flag_cache[key]


def _typst_font_args(typst: str) -> list:
    """typst's font options: the bundled fonts, and on the deck nothing else.

    Unless told otherwise typst reads every font on the machine before it
    sets a word. On the deck that is ~2,000 files -- LibreOffice brings
    most of them -- and on a Pi Zero 2 W it took 35 of a 200-paragraph
    export's 45 seconds. Ignoring them took it to 0.4s with the same
    output: the templates name the bundled De Gruyter faces first, and
    typst's built-in fonts cover what those lack (code, Hebrew, a few
    symbols) as well as the deck's system fonts did.

    Not on the desktop. The default template's headings ask for Aptos,
    which many Macs and Windows PCs have and the deck never does, so the
    flag there would change how documents look, not just how fast they
    render. And only where the installed typst knows the flag: a deck
    that has not updated typst in a while must keep exporting.
    """
    if not _FONTS_DIR.is_dir():
        return []
    args = ["--font-path", str(_FONTS_DIR)]
    if not _is_desktop() and _typst_supports(typst, "--ignore-system-fonts"):
        args.append("--ignore-system-fonts")
    return args


_RELEASE_TAG = re.compile(r"^v\d+\.\d+\.\d+$")


def _release_status(app_dir: Path):
    """(newest release tag, commits this checkout is behind it), or None.

    Decks update to the newest *published release*, not to whatever was
    last pushed to main: a release is a version someone chose to ship,
    and a push may be half a piece of work. GitHub creates a release's
    tag when it is published, never for a draft, so tags are exactly the
    published releases. run.sh's update does the same thing in bash;
    keep the two in step.

    0 behind when the checkout already contains the release -- including
    a deck set up from main after it, which stays put until a newer
    release, rather than going backwards. None when the check cannot run:
    no git, offline, no releases yet.
    """
    def git(*args, timeout=10):
        return subprocess.run(["git", "-C", str(app_dir), *args],
                              capture_output=True, encoding="utf-8",
                              errors="replace", timeout=timeout)
    try:
        if git("fetch", "--quiet", "--tags", "--force", "origin",
               timeout=20).returncode != 0:
            return None  # offline or fetch error: don't trust refs
        r = git("tag", "-l", "v*", "--sort=-v:refname")
        tags = [t for t in r.stdout.split() if _RELEASE_TAG.match(t)]
        if r.returncode != 0 or not tags:
            return None
        tag = tags[0]
        r = git("merge-base", "--is-ancestor", tag, "HEAD")
        if r.returncode == 0:
            return tag, 0
        if r.returncode != 1:
            return None
        r = git("rev-list", "--count", f"HEAD..{tag}")
        if r.returncode != 0:
            return None
        return tag, int(r.stdout.strip() or "0")
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _typst_wrapper(yaml: dict, body_name: str) -> str:
    """Source for the main .typ: configure the template, include the body.

    Pure string generation -- no filesystem, no subprocess -- so the
    template wiring stays testable without typst installed.
    """
    fields = [
        ("title", yaml.get("title", "")),
        ("subtitle", yaml.get("subtitle", "")),
        ("author", yaml.get("author", "")),
        ("course", yaml.get("course", "")),
        ("instructor", yaml.get("instructor", "")),
        ("date", _format_export_date(yaml)),
        ("style", yaml.get("style", "")),
        ("spacing", yaml.get("spacing", "") or _DEFAULT_SPACING),
        ("lastname", _author_lastname(yaml)),
    ]
    args = "".join(f"  {k}: {_typst_str(v)},\n" for k, v in fields)
    return (
        '#import "folio.typ": conf\n'
        "#show: conf.with(\n"
        f"{args}"
        ")\n"
        f"#include {_typst_str(body_name)}\n"
    )


def _pdf_engine(yaml: dict, setting: str = "typst") -> str:
    """Which engine renders PDF for this note: "typst" or "libreoffice".

    Precedence, highest first:
      1. FOLIO_PDF_ENGINE, for scripted A/B comparison runs
      2. a spacing: the Typst template cannot express -- those name a
         reference .docx (dg.double, quiz, ...), so only the LibreOffice
         chain can honour them and the note must keep its current output
      3. the Options setting
      4. typst by default, but never when its binary is missing
    """
    env = _env("PDF_ENGINE").strip()
    if env in ("typst", "libreoffice"):
        return env
    spacing = yaml.get("spacing", "")
    if spacing and spacing not in _TYPST_SPACINGS:
        return "libreoffice"
    if setting == "libreoffice":
        return "libreoffice"
    return "typst" if detect_typst() else "libreoffice"


# Headings that begin a reference list, however the writer capitalised
# them. Matches _BIB_TITLES in the templates and is-bib-heading in the
# Lua filters, which have done the same thing for the docx path since
# the beginning.
_BIB_HEADING_RE = re.compile(
    r"^(#{1,6})\s*(bibliography|works\s+cited|references)\s*$",
    re.IGNORECASE | re.MULTILINE)


def _wrap_bibliography(markdown: str) -> str:
    """Fence a hand-typed reference list so the template can style it.

    Students type bibliographies far more often than they keep a .bib,
    and a typed one is just paragraphs: it inherits the body's half-inch
    *first-line* indent where a reference list needs a *hanging* one.

    The fix has to happen here rather than in the template, because a
    Typst show rule cannot reach forward from a heading to the content
    following it. Setting par inside a `show par` rule does not affect
    the paragraph being shown, and rebuilding the paragraph to change it
    recurses until Typst gives up. Wrapping the entries in a labelled
    div gives the template something it can actually select.

    Everything from the heading to the next heading (or the end) is
    taken as entries. Untouched if there is no such heading, if the
    section is empty, or if it already carries a fence -- in each case
    the writer's own markup wins.
    """
    m = _BIB_HEADING_RE.search(markdown)
    if not m:
        return markdown
    start = m.end()
    rest = markdown[start:]
    nxt = re.search(r"^#{1,6}\s", rest, re.MULTILINE)
    end = start + (nxt.start() if nxt else len(rest))
    body = markdown[start:end]
    if not body.strip() or ":::" in body:
        return markdown
    # Both attributes deliberately. The id becomes a <bibentries> label
    # the Typst template can select; custom-style names a paragraph
    # style the docx writer applies, which refs/*.docx defines with the
    # hanging indent. One fence serves both engines.
    return (markdown[:start]
            + '\n\n::: {#bibentries custom-style="Bibliography"}\n'
            + body.strip("\n") + "\n:::\n" + markdown[end:])


def _strip_frontmatter(content: str) -> str:
    """Drop the YAML frontmatter block, keeping the body.

    The Typst path never needs pandoc to read the metadata -- Journal
    parses it itself and passes it to the template as arguments. Handing
    pandoc the block anyway only exposes the export to pandoc's strict
    YAML parser, which rejects things Journal accepts happily. An
    unquoted colon in a title is the common one:

        title: Freedom and Slavery in Galatians: Conclusion

    YAML reads that second colon as a nested mapping and refuses the
    whole document; Journal's own parser splits on the first colon and
    gets the right answer. Academic titles are full of colons, so this
    would otherwise fail routinely.
    """
    m = re.match(r"^---\n(.*?)\n---[ \t]*\n?", content, re.DOTALL)
    return content[m.end():] if m else content


# Citation style implied by a note's style:, used when it names no csl:
# of its own. Without this pandoc falls back to its built-in
# chicago-author-date, so a Turabian note asking for footnotes quietly
# got "(Smith 2020)" instead -- a plausible-looking document in the wrong
# style, which is the worst way to be wrong.
_DEFAULT_CSLS = {
    "chicago": "chicago-notes-bibliography.csl",
    "turabian": "chicago-notes-bibliography.csl",
    "mla": "modern-language-association.csl",
}


def _default_csl_path(yaml: dict) -> Optional[Path]:
    """Bundled CSL for this note's style:, or None."""
    name = _DEFAULT_CSLS.get(str(yaml.get("style", "")).strip().lower())
    if not name:
        return None
    p = _CSL_DIR / name
    return p if p.is_file() else None


# Pandoc citation keys: begin with a letter, digit or underscore, then
# alphanumerics and internal punctuation. Deliberately greedy -- an
# over-matched key costs one unused entry in the filtered bibliography,
# an under-matched one loses a citation.
# citeproc parses the whole bibliography before rendering anything, and
# a writerdeck is slow. Three times the plain budget when a note cites,
# because the failure it prevents -- a timeout partway through -- costs
# the export entirely.
_PANDOC_TIMEOUT = 60

# Citing notes run pandoc under the memory-saving GC flags, which are
# several times slower, on hardware that is already slow. The cap exists
# to catch a hang, not to bound honest work.
_PANDOC_CITE_TIMEOUT = 600

# Every progress notification is shown for as long as the step it
# describes is allowed to take. A message that expires first is worse
# than none: the screen goes quiet while the work continues, and there
# is nothing left to distinguish "still going" from "died silently".
# A writerdeck is slow enough that this happens on ordinary exports,
# not just the pathological ones.
_PROGRESS_SHOWN = 900

# The renderer runs immediately after pandoc, so on a citing export it
# starts on a machine that has just spent minutes thrashing swap. 120s is
# a fair budget for a healthy system and a poor one here: typst took 45s
# of it on a note that had just put the deck through four minutes of
# pandoc, and a longer note would not have made it. The cap is meant to
# catch a hang, not to punish a document for being long.
_RENDER_TIMEOUT = 120
_RENDER_CITE_TIMEOUT = 600

_CITEKEY_RE = re.compile(r"@([A-Za-z0-9_][A-Za-z0-9_:.#$%&+?<>~/-]*)")

# Blocks that carry no key of their own but that entries may depend on.
_BIB_GLOBALS = ("string", "preamble")


def _cited_keys(markdown: str) -> set:
    """Citation keys referenced anywhere in a note."""
    return {k.rstrip(".,;:") for k in _CITEKEY_RE.findall(markdown)}


def _bib_blocks(text: str) -> list:
    """Split a .bib into (kind, key, source) blocks.

    kind is the entry type lowercased; key is None for @string and
    @preamble. Brace matching rather than line matching: a BibTeX entry
    spans as many lines as it likes, and splitting on lines beginning
    with @ truncates any entry whose fields contain one.
    """
    blocks, i, n = [], 0, len(text)
    while True:
        at = text.find("@", i)
        if at < 0:
            break
        m = re.match(r"@\s*([A-Za-z]+)\s*([{(])", text[at:])
        if not m:
            i = at + 1
            continue
        kind = m.group(1).lower()
        # Match only the delimiter the entry actually opened with.
        # BibTeX accepts @entry{...} or @entry(...), but once one is
        # chosen the other is ordinary text -- and prose is full of
        # unbalanced parentheses. Counting both made an abstract
        # containing "(" without its ")" swallow the remaining 710KB of
        # an 800-entry library as one entry.
        #
        # Quote-delimited values are left alone for the same reason:
        # tracking them adds failure modes and the delimiters balance
        # regardless.
        opener = m.group(2)
        closer = "}" if opener == "{" else ")"
        depth, j = 0, at + m.end() - 1
        while j < n:
            c = text[j]
            if c == "\\":
                j += 2
                continue
            if c == opener:
                depth += 1
            elif c == closer:
                depth -= 1
                if depth == 0:
                    j += 1
                    break
            j += 1
        body = text[at:j]
        key = None
        if kind not in _BIB_GLOBALS:
            km = re.match(r"@\s*[A-Za-z]+\s*[{(]\s*([^,\s}]+)", body)
            key = km.group(1) if km else None
        blocks.append((kind, key, body))
        i = j
    return blocks


def _filter_bib(text: str, keys: set) -> Optional[str]:
    """A .bib holding only the entries `keys` needs, or None to give up.

    citeproc parses the whole bibliography into memory before it renders
    anything, so an 800-entry library costs the same whether a note
    cites four sources or four hundred. On a 512MB writerdeck that is
    the difference between an export and an OOM kill.

    Returns None -- meaning "use the original" -- if anything about the
    parse looks unreliable: a key that was found in the full file but
    not in the filtered one, or a file this scanner did not understand.
    Silently dropping a source is far worse than the memory.
    """
    blocks = _bib_blocks(text)
    if not blocks:
        return None
    by_key = {}
    for kind, key, body in blocks:
        if key:
            by_key.setdefault(key, body)
            by_key.setdefault(key.lower(), body)

    # crossref and xdata name further entries, transitively.
    wanted, queue = set(), [k for k in keys]
    while queue:
        k = queue.pop()
        body = by_key.get(k) or by_key.get(k.lower())
        if body is None or k in wanted:
            continue
        wanted.add(k)
        for ref in re.findall(r"(?:crossref|xdata)\s*=\s*[{\"]([^}\"]+)",
                              body, re.I):
            queue.extend(r.strip() for r in ref.split(","))

    if not wanted:
        return None

    out = []
    for kind, key, body in blocks:
        if kind in _BIB_GLOBALS or (key and (
                key in wanted or key.lower() in {w.lower() for w in wanted})):
            out.append(body)
    result = "\n\n".join(out) + "\n"

    # Safety net: every key that exists in the original must survive.
    kept = {k for _, k, _ in _bib_blocks(result) if k}
    for k in keys:
        present = k in by_key or k.lower() in by_key
        if present and k not in kept and k.lower() not in {x.lower() for x in kept}:
            return None
    return result


# Fields no citation style renders, and the bulk of a Zotero export by
# volume: scraped abstracts, local file paths, keyword dumps. In this
# library they account for over a thousand fields across 800 entries.
#
# Dropping them does not save memory -- measured at 0MB, since entry
# filtering has already cut the file to a few KB -- but it halves the
# time citeproc spends parsing what is left, and on a writerdeck that is
# the part a person waits through.
#
# Deliberately excludes shorttitle, which Chicago's shortened notes
# render, and annotation, which an annotated-bibliography style renders.
# The set is chosen to be safe under any CSL, not just the ones used here.
_BIB_NOISE_FIELDS = ("abstract", "file", "keywords")
_BIB_NOISE_RE = re.compile(
    r"(?P<lead>[,{]\s*)(?:" + "|".join(_BIB_NOISE_FIELDS) + r")\s*=\s*",
    re.IGNORECASE)


def _bib_value_end(text: str, i: int) -> Optional[int]:
    """Index just past the BibTeX field value starting at i, or None.

    Handles brace-delimited, quote-delimited, and bare values, treating a
    backslash as escaping the next character -- which is exactly what the
    pathological abstracts need, since they are full of \\$ and \\{.
    Returns None for an unterminated value so the caller can leave the
    field alone rather than truncate the file.
    """
    n = len(text)
    if i >= n:
        return None
    if text[i] == "{":
        depth = 0
        while i < n:
            c = text[i]
            if c == "\\":
                i += 2
                continue
            if c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    return i + 1
            i += 1
        return None
    if text[i] == '"':
        i += 1
        while i < n:
            if text[i] == "\\":
                i += 2
                continue
            if text[i] == '"':
                return i + 1
            i += 1
        return None
    while i < n and text[i] not in ",}":
        i += 1
    return i


def _strip_bib_noise(text: str) -> tuple:
    """Remove non-rendering fields from BibTeX source.

    Returns (cleaned_text, fields_removed). A field whose value cannot be
    terminated is skipped rather than removed, so malformed input is
    passed through unchanged instead of being corrupted further.
    """
    out = []
    pos = removed = 0
    while True:
        m = _BIB_NOISE_RE.search(text, pos)
        if not m:
            out.append(text[pos:])
            break
        end = _bib_value_end(text, m.end())
        if end is None:
            out.append(text[pos:m.end()])
            pos = m.end()
            continue
        out.append(text[pos:m.start()])
        # Take the *leading* separator with the field and leave the
        # trailing one in place. Eating the trailing comma instead would
        # strip the separator the next field needs to be recognised, so a
        # run of noise fields -- abstract, file, keywords back to back, as
        # Zotero writes them -- would only be stripped alternately.
        if m.group("lead")[0] == "{":
            # Field is first in the entry: keep the brace, and here the
            # trailing separator is the redundant one.
            out.append("{")
            while end < len(text) and text[end] in " \t":
                end += 1
            if end < len(text) and text[end] == ",":
                end += 1
        pos = end
        removed += 1
    return "".join(out), removed


# GHC runtime flags that buy peak memory with time. pandoc's default
# copying collector wants roughly twice the live heap; rendering a
# 2800-word note with citations peaked at 172MB on a 512MB writerdeck and
# was killed, while the same command under these flags completed. -c
# selects the compacting collector, -A2m shrinks the allocation area,
# -F1.3 limits speculative heap growth.
#
# Tuned rather than guessed, three runs each on the note that failed:
#
#     default          126 MB  0.11s
#     -c               123 MB  0.13s
#     -c -A4m          120 MB  0.15s
#     -c -A2m -F1.3    114 MB  0.28s   <- here
#     -c -A1m -F1.1    113 MB  0.53s
#
# The last row was shipped first and is a bad trade: one further
# megabyte for twice the runtime. On a writerdeck that time is spent
# thrashing zram, which makes the whole machine crawl -- keystrokes
# included -- so the aggressive setting bought survival by taking the
# device away for the duration.
#
# Not every build enables -rtsopts, and one that does not *fails* when
# handed +RTS rather than ignoring it. Rather than probe -- which costs a
# whole pandoc start-up, seconds on the hardware that needs this most --
# the export runs with them and retries without if pandoc objects. The
# rejection is immediate, so the retry is close to free, and the common
# case pays nothing at all.
_PANDOC_RTS = ("+RTS", "-c", "-A2m", "-F1.3", "-RTS")


def _rts_rejected(result) -> bool:
    """True if pandoc refused the runtime flags rather than the work."""
    return result.returncode != 0 and "RTS" in (result.stderr or "")


def _bib_openers(text: str) -> list:
    """Every entry key in a .bib, by flat scan.

    Independent of _bib_blocks' brace matching on purpose: it exists to
    check that pass's work, and a check sharing the bug it looks for is
    no check at all.
    """
    return re.findall(r"@\s*[A-Za-z]+\s*[{(]\s*([^,\s}]+)", text)


def _narrow_bib(bib_src: Path, markdown: str, tmp_dir) -> Path:
    """Path to a bibliography holding only what this note cites.

    Falls back to the original on any doubt -- an unreadable file, a
    parse that lost a key, or a filter that saved nothing worth the
    risk.
    """
    try:
        text = Path(bib_src).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return bib_src
    keys = _cited_keys(markdown)
    if not keys:
        return bib_src
    small = _filter_bib(text, keys)
    if small:
        # Strip after filtering rather than before: a handful of entries
        # to scan instead of eight hundred.
        small, _ = _strip_bib_noise(small)
    else:
        # The filter gave up, so the whole library is about to reach
        # pandoc -- which is exactly when memory is tightest. Stripping
        # is still worth doing there (129MB -> 117MB, a quarter off the
        # parse) and is a separate, simpler pass: it removes named
        # fields and never reorders or drops an entry.
        #
        # Verified rather than assumed. Every entry opener present
        # before must be present after, checked with a scan that does
        # not rely on the brace matching _filter_bib uses -- otherwise a
        # parser bug would validate its own damage.
        stripped, removed = _strip_bib_noise(text)
        if not removed or _bib_openers(stripped) != _bib_openers(text):
            return bib_src
        small = stripped
    if len(small) >= len(text) * 0.9:
        return bib_src
    try:
        dest = Path(tmp_dir) / "cited.bib"
        dest.write_text(small, encoding="utf-8")
        return dest
    except OSError:
        return bib_src


def _resolve_csl_path(yaml: dict, vault_dir: Path) -> Optional[Path]:
    """Locate the .csl for this note, or None.

    An explicit csl: always wins -- a vault that has curated its own
    style must keep it. Only when the note names none does the style:
    default apply.

    Tries the literal value, then the same name relative to the vault and
    to vault/sources -- frontmatter often carries an absolute path from
    whichever machine wrote it, which will not exist on the other.
    """
    val = (yaml.get("csl") or "").strip()
    if not val:
        return _default_csl_path(yaml)
    name = Path(val).name
    for cand in (Path(val).expanduser(), vault_dir / val,
                 vault_dir / "sources" / name, vault_dir / name):
        try:
            if cand.is_file():
                return cand
        except OSError:
            continue
    # Named but not found -- on another machine, say. Better the style's
    # own default than pandoc's unrelated one.
    return _default_csl_path(yaml)


def _initial_pdf_engine(cfg: dict) -> str:
    """Which PDF engine a device starts on, given its saved config.

    An explicit choice always wins. Without one, the presence of a config
    file is the tell: it means the device was set up before this setting
    existed, so it has been exporting through LibreOffice all along --
    possibly in someone else's hands, somewhere we cannot reach to
    support. Leave those exactly as they are. Silently switching a
    working device's export engine on update is how it stops working.

    Only a genuinely fresh install starts on typst.

    None of that applies to the desktop wrapper, which has no such
    history: it is new, it bundles typst, and it does not bundle
    LibreOffice -- which a student's laptop is unlikely to have at all.
    Worse, the heuristic misfires there. A config file appears as soon as
    anyone picks a vault or a theme, so a wrapper install would start on
    typst and then quietly switch to LibreOffice on its second launch.
    """
    engine = cfg.get("pdf_engine")
    if engine in PDF_ENGINES:
        return engine
    if _is_desktop():
        return "typst"
    return "libreoffice" if _config_path().exists() else "typst"


def _resolve_bib_path(yaml: dict, vault_dir: Path) -> Optional[Path]:
    """Locate the .bib named by bibliography: in the frontmatter.

    Tries the literal value (absolute, then relative to the vault) before
    falling back to the same vault-wide search the citation picker uses,
    so a bare `bibliography: true` still finds the vault's .bib.
    """
    val = (yaml.get("bibliography") or "").strip()
    if val:
        for cand in (Path(val).expanduser(), vault_dir / val):
            try:
                if cand.is_file():
                    return cand
            except OSError:
                continue
    found = _find_bib_file(vault_dir)
    return found if found and found.is_file() else None


# ════════════════════════════════════════════════════════════════════════
#  Helper: fuzzy filter
# ════════════════════════════════════════════════════════════════════════


def _match_rank(query: str, name: str) -> Optional[int]:
    """How well a typed query matches a name; lower is better, None is no.

    0  the name starts with it              "ve"  -> Version history
    1  a later word starts with it          "syl" -> 2627.h.12.syllabus
    2  it appears inside a word             "ve"  -> Save
    3  it spells the words' initials        "vh"  -> Version history

    Words are runs of letters or of digits, so a note's dots, dashes and
    folder slashes separate words as spaces do, and so does the join in a
    citekey: "1943" and "abol" both start words in lewis1943abolition. A query with spaces
    matches when every part does ("barfield theory" finds
    commonplace.barfield.theory), ranked by its weakest part.

    Nothing looser. The searches used to score every substring alike --
    so ties fell back to alphabetical or storage order, and "ve" put Save
    above Version history -- and let near-misses in besides, offering
    names that did not contain the letters at all.
    """
    q = query.strip().lower()
    n = name.lower()
    if not q:
        return 0
    if n.startswith(q):
        return 0
    if q in n:
        at_word = any(n.startswith(q, m.start())
                      for m in re.finditer(r"[a-z]+|[0-9]+", n))
        return 1 if at_word else 2
    parts = q.split()
    if len(parts) > 1:
        ranks = [_match_rank(p, name) for p in parts]
        if all(r is not None and r <= 2 for r in ranks):
            return max(1, max(ranks))
        return None
    initials = "".join(w[0] for w in re.findall(r"[a-z]+|[0-9]+", n))
    if len(q) > 1 and initials.startswith(q):
        return 3
    return None


def _ranked(items, query: str, key) -> list:
    """items that match query, best first; ties keep the given order."""
    if not query.strip():
        return list(items)
    hits = []
    for i, item in enumerate(items):
        rank = _match_rank(query, key(item))
        if rank is not None:
            hits.append((rank, i, item))
    hits.sort(key=lambda h: (h[0], h[1]))
    return [item for _, _, item in hits]


def fuzzy_filter(bib_entries: list[BibEntry], query: str) -> list[BibEntry]:
    return _ranked(bib_entries, query, lambda e: e.citekey)


def fuzzy_filter_entries(entries: list[Entry], query: str) -> list[Entry]:
    # Most recently modified first among equal matches, as the list is.
    return _ranked(entries, query, lambda e: e.name)


# ════════════════════════════════════════════════════════════════════════
#  .bib parser (lightweight)
# ════════════════════════════════════════════════════════════════════════


def parse_bib_lightweight(text: str) -> list[BibEntry]:
    """Extract citekeys from .bib file."""
    entries = []
    for m in re.finditer(r"@\w+\s*\{([^,\s]+)", text):
        citekey = m.group(1).strip()
        if citekey:
            entries.append(BibEntry(citekey=citekey))
    return entries


def _find_bib_file(vault_dir: Path) -> Optional[Path]:
    """Find a .bib file, searching sources/ dirs then recursively."""
    def _valid(p: Path) -> bool:
        return not p.name.startswith("._") and ".Trash" not in p.parts

    # Check vault_dir/sources/ first
    sources_dir = vault_dir / "sources"
    if sources_dir.is_dir():
        for p in sorted(sources_dir.glob("*.bib")):
            if _valid(p):
                return p
    # Search recursively
    for p in sorted(vault_dir.rglob("*.bib")):
        if _valid(p):
            return p
    return None


def _load_bib_entries(vault_dir: Path) -> tuple[list[BibEntry], Optional[Path], float, str]:
    """Load bib entries, returning (entries, path, mtime, error)."""
    bib_path = _find_bib_file(vault_dir)
    if not bib_path:
        return [], None, 0.0, "no_file"
    if not bib_path.exists():
        return [], bib_path, 0.0, "not_exists"
    try:
        text = bib_path.read_text(encoding="utf-8")
        entries = parse_bib_lightweight(text)
        if not entries:
            return [], bib_path, 0.0, "no_entries"
        return entries, bib_path, bib_path.stat().st_mtime, ""
    except Exception as exc:
        return [], bib_path, 0.0, str(exc)


# ════════════════════════════════════════════════════════════════════════
#  Markdown Lexer (prompt_toolkit native — per-line regex, no Pygments)
# ════════════════════════════════════════════════════════════════════════


class MarkdownLexer(PtLexer):
    """Fast per-line markdown highlighter for the editor."""

    _HEADING_RE = re.compile(r'^(#{1,6}\s+)(.+)$')
    _PATTERNS = [
        (re.compile(r'\*\*[^*]+\*\*'), 'class:md.bold'),
        (re.compile(r'(?<!\*)\*(?!\*)[^*]+?(?<!\*)\*(?!\*)'), 'class:md.italic'),
        (re.compile(r'`[^`]+`'), 'class:md.code'),
        # Footnote body may contain escaped brackets (\[ \]); only an
        # unescaped ] terminates the highlight.
        (re.compile(r'\^\[(?:[^\]\\]|\\.)*\]'), 'class:md.footnote'),
        (re.compile(r'\[\[[^\]]+\]\]'), 'class:md.wikilink'),
        (re.compile(r'\[[^\]]+\]\([^)]+\)'), 'class:md.link'),
    ]
    # Blockquote marker, including nested ("> > ") quoting.
    _QUOTE_RE = re.compile(r'^(\s*)((?:>\s?)+)(.*)$')
    # Leading list marker: indent, then a task ("- [ ]"), a bullet, or a
    # number. Requires whitespace after the marker so "---" / a lone "-"
    # aren't treated as lists.
    _LIST_RE = re.compile(
        r'^(\s*)((?:[-*+]\s+\[[ xX]\])|[-*+]|\d+[.)])(\s+)(.*)$')

    @staticmethod
    def _inline_fragments(text):
        """Highlight inline spans (bold/italic/code/footnote/link) in text."""
        matches = []
        for pattern, style in MarkdownLexer._PATTERNS:
            for m in pattern.finditer(text):
                matches.append((m.start(), m.end(), style))
        if not matches:
            return [('', text)]
        matches.sort(key=lambda x: x[0])
        fragments = []
        pos = 0
        for start, end, style in matches:
            if start < pos:
                continue
            if start > pos:
                fragments.append(('', text[pos:start]))
            fragments.append((style, text[start:end]))
            pos = end
        if pos < len(text):
            fragments.append(('', text[pos:]))
        return fragments

    def lex_document(self, document):
        lines = document.lines

        # Dim the YAML frontmatter block (like Obsidian). Only when a
        # closing fence exists, so a lone "---" rule at the top of a
        # fence-less document isn't misread as frontmatter.
        fm_end = -1
        if lines and lines[0] == '---':
            for i in range(1, len(lines)):
                if lines[i] == '---':
                    fm_end = i
                    break

        def get_line(lineno):
            try:
                text = lines[lineno]
            except IndexError:
                return []
            if 0 <= lineno <= fm_end:
                return [('class:md.frontmatter', text)]
            if not text:
                return [('', '')]
            hm = MarkdownLexer._HEADING_RE.match(text)
            if hm:
                return [
                    ('class:md.heading-marker', hm.group(1)),
                    ('class:md.heading', hm.group(2)),
                ]
            qm = MarkdownLexer._QUOTE_RE.match(text)
            if qm:
                indent, marker, rest = qm.groups()
                frags = []
                if indent:
                    frags.append(('', indent))
                frags.append(('class:md.quote-marker', marker))
                frags.extend(MarkdownLexer._inline_fragments(rest))
                return frags
            lm = MarkdownLexer._LIST_RE.match(text)
            if lm:
                indent, marker, ws, rest = lm.groups()
                frags = []
                if indent:
                    frags.append(('', indent))
                frags.append(('class:md.list-marker', marker))
                frags.append(('', ws))
                if rest:
                    frags.extend(MarkdownLexer._inline_fragments(rest))
                return frags
            return MarkdownLexer._inline_fragments(text)

        return get_line


# ════════════════════════════════════════════════════════════════════════
#  Word-Wrap Processor
# ════════════════════════════════════════════════════════════════════════


def _word_wrap_layout(text, width):
    """Word-wrap one logical line for a terminal of the given width.

    Returns (line_starts, padding_inserts, hidden):
      line_starts      source index of the first char of each visual line
      padding_inserts  (index of a space, pad) -- spaces to draw after it
                       so the next word starts on the next row
      hidden           indexes of spaces not drawn at all

    hidden is the hanging space. A word that ends exactly at the margin
    leaves its following space nowhere to go; this used to treat that
    space as the overflow and break at the space before, so the word just
    finished jumped down a line the moment the space was typed. Word
    processors let such a space hang in the margin. A terminal cannot
    draw past its last column, so here it is simply not drawn, and the
    next line starts after it.
    """
    if not text or width <= 0 or len(text) <= width:
        return [0], [], []

    line_starts = [0]
    padding_inserts = []  # (source_index_of_space, pad_count)
    hidden = []
    x = 0
    last_space_i = None
    last_space_x = 0

    for i, c in enumerate(text):
        cw = get_cwidth(c)
        if c == ' ' and x == width and line_starts[-1] != i:
            # The row is exactly full: this space hangs, the next row
            # starts after it, and nothing already laid out moves.
            hidden.append(i)
            line_starts.append(i + 1)
            x = 0
            last_space_i = None
            last_space_x = 0
            continue
        if x + cw > width:
            if last_space_i is not None:
                pad = width - last_space_x - 1
                if pad > 0:
                    padding_inserts.append((last_space_i, pad))
                line_starts.append(last_space_i + 1)
                x = x - last_space_x - 1
                last_space_i = None
                last_space_x = 0
            else:
                line_starts.append(i)
                x = x % width if width else 0
        if c == ' ':
            last_space_i = i
            last_space_x = x
        x += cw

    return line_starts, padding_inserts, hidden


def _word_wrap_boundaries(text, width):
    """(line_starts, padding_inserts) -- see _word_wrap_layout."""
    starts, pads, _ = _word_wrap_layout(text, width)
    return starts, pads


class WordWrapProcessor(Processor):
    """Lay a logical line out as word-wrapped rows: padding after the
    space where a row breaks, and nothing for a space hanging in the
    margin. prompt_toolkit then wraps the result by character."""

    def apply_transformation(self, ti):
        width = ti.width
        if not width or width <= 0:
            return Transformation(ti.fragments)

        text = ''.join(t for _, t, *__ in ti.fragments)
        if not text or len(text) <= width:
            return Transformation(ti.fragments)

        _, padding_inserts, hidden = _word_wrap_layout(text, width)
        if not padding_inserts and not hidden:
            return Transformation(ti.fragments)

        pad_dict = dict(padding_inserts)
        hidden_set = set(hidden)
        new_fragments = []
        # disp[i]: display column of source index i (one past the end
        # included, for a cursor after the last character).
        disp = []
        d = 0
        source_pos = 0
        for style, frag_text, *rest in ti.fragments:
            run = []
            for j, c in enumerate(frag_text):
                i = source_pos + j
                disp.append(d)
                if i in hidden_set:
                    continue
                run.append(c)
                d += 1
                if i in pad_dict:
                    new_fragments.append((style, ''.join(run)))
                    new_fragments.append(('', ' ' * pad_dict[i]))
                    d += pad_dict[i]
                    run = []
            if run:
                new_fragments.append((style, ''.join(run)))
            source_pos += len(frag_text)
        disp.append(d)
        last = len(disp) - 1

        def source_to_display(i):
            return disp[min(max(i, 0), last)]

        def display_to_source(j):
            # The last source index drawn at or before column j; a column
            # inside padding belongs to the start of the next row.
            k = bisect.bisect_right(disp, j) - 1
            if k < 0:
                return 0
            if disp[k] < j and k < last:
                return k + 1
            return k

        return Transformation(new_fragments, source_to_display, display_to_source)


class ActiveHighlightProcessor(Processor):
    """Highlights the active find match or current spell-check word in the editor."""

    def __init__(self, state):
        self._state = state

    def _get_range(self):
        """Return (abs_pos, abs_end, style_class) or None."""
        if (self._state.show_spell_panel and self._state.spell_panel
                and self._state.spell_panel.occurrences):
            panel = self._state.spell_panel
            word, pos = panel.occurrences[panel.current_idx]
            return pos, pos + len(word), "class:spell-error"
        if (self._state.show_find_panel and self._state.find_panel):
            fp = self._state.find_panel
            if fp.matches and 0 <= fp.match_idx < len(fp.matches):
                pos = fp.matches[fp.match_idx]
                length = len(fp.search_buf.text)
                if length > 0:
                    return pos, pos + length, "class:find-match"
        return None

    def apply_transformation(self, ti):
        rng = self._get_range()
        if rng is None:
            return Transformation(ti.fragments)
        abs_pos, abs_end, hl_style = rng
        doc = ti.document
        line_start = doc.translate_row_col_to_index(ti.lineno, 0)
        line_text = ''.join(t for _, t, *__ in ti.fragments)
        line_end = line_start + len(line_text)
        if abs_end <= line_start or abs_pos >= line_end:
            return Transformation(ti.fragments)
        src_start = max(0, abs_pos - line_start)
        src_end = min(len(line_text), abs_end - line_start)
        disp_start = ti.source_to_display(src_start)
        disp_end = ti.source_to_display(src_end)
        new_frags = []
        pos = 0
        for style, text, *rest in ti.fragments:
            frag_end = pos + len(text)
            if frag_end <= disp_start or pos >= disp_end:
                new_frags.append((style, text) + tuple(rest))
            else:
                before = max(pos, disp_start) - pos
                after = min(frag_end, disp_end) - pos
                if before > 0:
                    new_frags.append((style, text[:before]) + tuple(rest))
                new_frags.append((hl_style, text[before:after]) + tuple(rest))
                if after < len(text):
                    new_frags.append((style, text[after:]) + tuple(rest))
            pos = frag_end
        return Transformation(new_frags)


# ════════════════════════════════════════════════════════════════════════
#  SelectableList Widget
# ════════════════════════════════════════════════════════════════════════


# A click counts as a double-click if it lands on the same row this soon
# after the previous one. Three rows a notch is the usual wheel feel.
_DOUBLE_CLICK_SECS = 0.4
_SCROLL_ROWS = 3


def _memoize_layout_division():
    """Remember how prompt_toolkit divides the screen between panes.

    VSplit._divide_widths and HSplit._divide_heights hand out the space
    one cell at a time, re-summing every size at each step: about 60ms of
    every redraw on a Pi Zero 2 W, the same answer every time while
    scrolling a list. The answer depends only on the space available and
    what each pane asks for (and, for heights, whether the app is
    exiting), so it is looked up by exactly those, and prompt_toolkit's
    own code runs whenever that combination has not been seen. The
    layout is identical by construction.

    Only for the prompt_toolkit 3.0 series these methods were read
    from, and any surprise falls through to the original.
    """
    try:
        import prompt_toolkit
        from prompt_toolkit.layout import containers as ptc
    except ImportError:
        return
    if not prompt_toolkit.__version__.startswith("3.0."):
        return
    vsplit_widths = ptc.VSplit._divide_widths
    hsplit_heights = ptc.HSplit._divide_heights
    if getattr(vsplit_widths, "_folio_memo", False):
        return
    cache = {}

    def key(dims):
        return tuple((d.min, d.max, d.preferred, d.weight) for d in dims)

    def remember(k, compute):
        if k not in cache:
            if len(cache) > 512:
                cache.clear()
            cache[k] = compute()
        hit = cache[k]
        return None if hit is None else list(hit)

    def divide_widths(self, width):
        try:
            dims = [c.preferred_width(width) for c in self._all_children]
            k = ("w", id(self), width, key(dims))
        except Exception:
            return vsplit_widths(self, width)
        return remember(k, lambda: vsplit_widths(self, width))

    def divide_heights(self, write_position):
        try:
            if not self.children:
                return []
            w, h = write_position.width, write_position.height
            dims = [c.preferred_height(w, h) for c in self._all_children]
            k = ("h", id(self), w, h, get_app().is_done, key(dims))
        except Exception:
            return hsplit_heights(self, write_position)
        return remember(k, lambda: hsplit_heights(self, write_position))

    divide_widths._folio_memo = True
    divide_widths._original = vsplit_widths
    divide_heights._original = hsplit_heights
    ptc.VSplit._divide_widths = divide_widths
    ptc.HSplit._divide_heights = divide_heights


_memoize_layout_division()


class _ListControl(UIControl):
    """Draws a SelectableList one visible row at a time.

    A FormattedTextControl rebuilt every row of the list on every redraw
    -- four times per keypress, three of them only so the layout could
    ask how tall the list wanted to be. With the deck's 823 notes that
    was about 150ms of each 330ms arrow press on a Pi Zero 2 W. Here the
    layout's questions are answered by counting, and prompt_toolkit asks
    for the rows it is about to draw and no others.

    Drawn exactly as before: the same rows and padding, a blank line
    above each section header after the first, and the empty last line
    that text ending in a newline gave the old control.
    """

    def __init__(self, sl):
        self._sl = sl

    def is_focusable(self):
        return True

    def get_key_bindings(self):
        return self._sl._kb

    def preferred_width(self, max_available_width):
        sl = self._sl
        if not sl.items:
            return get_cwidth("  (empty)")
        width = sl._render_width or 0
        return max((get_cwidth(sl._row(i, width)[1])
                    for i in range(len(sl.items))), default=0)

    def preferred_height(self, width, max_available_height, wrap_lines,
                         get_line_prefix):
        sl = self._sl
        return 2 if not sl.items else len(sl._line_map()) + 1

    def create_content(self, width, height):
        sl = self._sl
        sl._render_width = width
        if not sl.items:
            empty = [("class:select-list.empty", "  (empty)")]
            return UIContent(get_line=lambda i: empty if i == 0 else [],
                             line_count=2, cursor_position=Point(0, 0))
        lines = sl._line_map()

        def get_line(n):
            if n >= len(lines) or lines[n] is None:
                return []
            return [sl._row(lines[n], width)]

        try:
            y = lines.index(sl.selected_index)
        except ValueError:
            y = 0
        return UIContent(get_line=get_line, line_count=len(lines) + 1,
                         cursor_position=Point(0, y))

    def mouse_handler(self, mouse_event):
        sl = self._sl
        lines = sl._line_map() if sl.items else []
        y = mouse_event.position.y
        if y >= len(lines):
            return NotImplemented
        # A header's blank line belongs to it, so the wheel works there.
        index = lines[y] if lines[y] is not None else lines[y + 1]
        return sl._mouse_handler(index)(mouse_event)


class SelectableList:
    """Navigable list widget. Items are (id, label) pairs."""

    def __init__(self, on_select=None):
        self.items = []
        self.selected_index = 0
        self._last_click_index = -1
        self._last_click_time = 0.0
        # Where the wheel has parked the view, or None to let the view
        # follow the selection as usual. See _wheel().
        self._pinned_scroll = None
        self.on_select = on_select
        self.on_navigate = None
        self._kb = KeyBindings()
        sl = self

        @self._kb.add("up")
        def _up(event):
            j = sl._scan(sl.selected_index - 1, -1)
            if j is not None:
                sl._pinned_scroll = None
                sl.selected_index = j
                if sl.on_navigate:
                    sl.on_navigate()

        @self._kb.add("down")
        def _down(event):
            j = sl._scan(sl.selected_index + 1, 1)
            if j is not None:
                sl._pinned_scroll = None
                sl.selected_index = j
                if sl.on_navigate:
                    sl.on_navigate()

        @self._kb.add("enter")
        def _enter(event):
            if sl.items and sl.on_select:
                item = sl.items[sl.selected_index]
                if item[0] is not None:   # not a section header
                    sl.on_select(item[0])

        @self._kb.add("home")
        def _home(event):
            j = sl._scan(0, 1)
            if j is not None:
                sl._pinned_scroll = None
                sl.selected_index = j
                if sl.on_navigate:
                    sl.on_navigate()

        @self._kb.add("end")
        def _end(event):
            if sl.items:
                j = sl._scan(len(sl.items) - 1, -1)
                if j is not None:
                    sl._pinned_scroll = None
                    sl.selected_index = j
                    if sl.on_navigate:
                        sl.on_navigate()

        self._render_width = 0
        self.control = _ListControl(self)
        self.window = Window(
            content=self.control, style="class:select-list", wrap_lines=False,
        )

        # Hold the wheel's scroll position against prompt_toolkit's own
        # scroll-to-cursor, which runs on every render.
        _original_scroll = self.window._scroll

        def _hold_scroll(ui_content, width, height):
            _original_scroll(ui_content, width, height)
            if self._pinned_scroll is not None:
                self.window.vertical_scroll = self._pinned_scroll

        self.window._scroll = _hold_scroll

    def _scan(self, start, step):
        """Index of the next selectable (non-header) item from `start`
        in direction `step`, or None. Header items have id None."""
        i = start
        while 0 <= i < len(self.items):
            if self.items[i][0] is not None:
                return i
            i += step
        return None

    def _wheel(self, delta):
        """Scroll the view by delta rows, leaving the selection alone.

        Letting the Window scroll itself is not enough. The selected row
        carries [SetCursorPosition], so prompt_toolkit re-scrolls to it on
        the next render and the list springs back; dropping that marker is
        worse, because the content cursor then defaults to the top and the
        view is pinned there instead.

        So the offset is recorded and reapplied after prompt_toolkit has
        computed its own -- the same trick _scroll_to_cursor uses, held
        until the selection moves rather than for a single frame.
        """
        window = self.window
        info = window.render_info
        if info is None:
            return
        limit = max(0, info.content_height - info.window_height)
        base = (self._pinned_scroll if self._pinned_scroll is not None
                else window.vertical_scroll)
        self._pinned_scroll = min(max(0, base + delta), limit)

    def _mouse_handler(self, index):
        """Wheel scrolls the list, a click selects, a double-click opens.

        prompt_toolkit has no double-click event, so it is timed here.

        None of this is reachable on the deck, which has no pointer and
        runs with mouse support off; the handlers are simply never called.
        """
        def handle(mouse_event):
            if mouse_event.event_type == MouseEventType.SCROLL_UP:
                self._wheel(-_SCROLL_ROWS)
                return None
            if mouse_event.event_type == MouseEventType.SCROLL_DOWN:
                self._wheel(_SCROLL_ROWS)
                return None
            if mouse_event.event_type != MouseEventType.MOUSE_UP:
                return NotImplemented
            if index >= len(self.items) or self.items[index][0] is None:
                return None

            self._pinned_scroll = None
            now = time.monotonic()
            same_row = index == self._last_click_index
            double = same_row and (now - self._last_click_time) < _DOUBLE_CLICK_SECS
            self._last_click_index, self._last_click_time = index, now

            if self.selected_index != index:
                self.selected_index = index
                if self.on_navigate:
                    self.on_navigate()
            # Clicking a row should also hand it the keyboard, or the
            # arrows carry on driving whatever had focus before.
            try:
                get_app().layout.focus(self.control)
            except ValueError:
                pass
            if double and self.on_select:
                self.on_select(self.items[index][0])
            return None

        return handle

    def snap(self):
        """Move the selection onto a selectable row (e.g. off a header
        it may have landed on)."""
        if self.items and self.items[self.selected_index][0] is None:
            j = self._scan(self.selected_index, 1)
            if j is None:
                j = self._scan(self.selected_index, -1)
            self.selected_index = j or 0

    def _line_map(self):
        """Item index for each drawn line: a header after the first is
        preceded by a blank line (None)."""
        key = (id(self.items), len(self.items))
        if getattr(self, "_lines_key", None) != key:
            lines = []
            for i, item in enumerate(self.items):
                if item[0] is None and i > 0:
                    lines.append(None)
                lines.append(i)
            self._lines, self._lines_key = lines, key
        return self._lines

    def _row(self, i, width):
        """(style, text) for item i, as drawn at width."""
        item = self.items[i]
        if item[0] is None:   # section header: dim, non-selectable
            return "class:form-label bold", f" {item[1]}"
        right = item[2] if len(item) > 2 else ""
        style = "class:select-list.selected" if i == self.selected_index else ""
        left = f"  {item[1]}"
        if right and width:
            pad = max(2, width - get_cwidth(left) - len(right))
            return style, f"{left}{' ' * pad}{right}"
        if right:
            return style, f"{left}  {right}"
        return style, left

    def set_items(self, items):
        self.items = items
        self._pinned_scroll = None
        if self.selected_index >= len(items):
            self.selected_index = max(0, len(items) - 1)
        self.snap()

    def __pt_container__(self):
        return self.window


# ════════════════════════════════════════════════════════════════════════
#  Application State
# ════════════════════════════════════════════════════════════════════════


class AppState:
    """Mutable application state shared across the UI."""

    def __init__(self, storage):
        self.storage = storage
        self.entries = storage.list_entries()
        self.current_entry = None
        self.screen = "journal"
        self.notification = ""
        self.notification_task = None
        self.quit_pending = 0.0
        self.escape_pending = 0.0
        self.showing_exports = False
        self.show_keybindings = False
        self.editor_dirty = False
        self.root_container = None
        self.auto_save_task = None
        self.vault_watch_task = None
        self.export_paths = []
        self.show_word_count = 2  # 0=words, 1=paragraphs, 2=off
        self.last_find_query = ""
        self.show_find_panel = False
        self.find_panel = None
        self.show_spell_panel = False
        self.spell_panel = None
        # Self-update (git checkout only)
        self.update_available = False
        self.update_count = 0
        self.update_pending = 0.0
        self.update_check_task = None
        # Save-conflict guard: mtime of the open note as last seen on disk
        self.editor_disk_mtime = 0.0
        self.save_overwrite_pending = 0.0
        self.autosave_conflict_notified = False
        # In-app clipboard register (source of truth for cut/copy/paste;
        # the system clipboard is synced best-effort in the background)
        self.internal_clipboard = ""
        self.system_clip_synced = True
        # Options (persisted in config.json)
        self.show_folders = False
        self.color_scheme = "dark"
        self.style = None  # active PtStyle, swapped live via DynamicStyle
        self.editor_width = 0      # 0 = full width
        self.show_preview = True   # wide-layout preview pane
        self.autosave_secs = 30    # 0 = timer off (manual saves unaffected)
        self.spell_lang = ""       # "" = aspell default dictionary
        self.pdf_engine = "typst"  # PDF export engine; see PDF_ENGINES
        # File Browser web share
        self.filebrowser_proc = None
        self.share_url = ""
        # .bib cache
        self.bib_entries: list[BibEntry] = []
        self.bib_path: Optional[Path] = None
        self.bib_mtime: float = 0.0
        self.bib_error: str = ""
        self.pinned_paths: set[str] = set()


# ════════════════════════════════════════════════════════════════════════
#  Helpers
# ════════════════════════════════════════════════════════════════════════


def show_notification(state, message, duration=3.0):
    """Show a notification in the status bar, auto-clearing after duration."""
    state.notification = message
    get_app().invalidate()
    if state.notification_task:
        state.notification_task.cancel()

    async def _clear():
        await asyncio.sleep(duration)
        if state.notification == message:
            state.notification = ""
            get_app().invalidate()

    state.notification_task = asyncio.ensure_future(_clear())


def take_screenshot() -> Optional[Path]:
    """Capture the screen to the screenshots folder; return the saved path or None."""
    _SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = _SCREENSHOTS_DIR / f"screenshot_{ts}.png"
    try:
        subprocess.run(["grim", str(dest)], check=True, timeout=10)
        return dest
    except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired):
        return None


async def show_dialog_as_float(state, dialog):
    """Show a modal dialog as a float and await its result."""
    float_ = Float(content=dialog, transparent=False)
    # Float converts its content to the dialog's drawn container, so the
    # dialog object itself -- its cancel() and future -- is kept here for
    # the global Escape handler to find.
    float_.dialog = dialog
    state.root_container.floats.append(float_)
    app = get_app()
    focused_before = app.layout.current_window
    app.layout.focus(dialog)
    app.invalidate()
    result = await dialog.future
    if float_ in state.root_container.floats:
        state.root_container.floats.remove(float_)
    try:
        app.layout.focus(focused_before)
    except ValueError:
        pass
    app.invalidate()
    return result


def _aspell_argv(*args: str) -> list:
    """The aspell command line, pointed at the bundled copy when there is one.

    The desktop app ships aspell and its English dictionaries in aspell/
    beside this script, because a student's Mac or PC has no aspell to
    find. aspell looks its dictionaries up in directories compiled into the
    binary -- paths on the machine that built it -- so the bundled copy is
    told where they really are. Its personal word list goes in the home
    directory, as the system aspell's does: Windows sets no HOME for it to
    find on its own.

    A source checkout has no aspell/ directory, so the deck runs the system
    aspell, as it always has.

    --encoding=utf-8 always, bundled or not. Left to itself aspell takes
    its encoding from the locale, and where there is no UTF-8 locale --
    always on Windows, and on a deck whose session sets none -- it reads
    Folio's UTF-8 as Latin-1: every curly quote or accented letter came
    back as a broken byte sequence, the UTF-8 decode of aspell's answer
    raised, and spell check died without a word. Any essay pasted from
    Word or Obsidian has curly quotes, so on Windows that was nearly every
    essay.
    """
    root = _APP_DIR / "aspell"
    exe = root / "bin" / ("aspell.exe" if sys.platform == "win32" else "aspell")
    if exe.is_file():
        data = root / "lib" / "aspell-0.60"
        return [str(exe), f"--data-dir={data}", f"--dict-dir={data}",
                f"--home-dir={Path.home()}", "--encoding=utf-8", *args]
    return ["aspell", "--encoding=utf-8", *args]


class SpellCheckError(Exception):
    """aspell could not check the text. The message is for the user."""


async def _aspell_run(args, text: str) -> str:
    """Run aspell with text on stdin and return what it printed.

    Raises SpellCheckError rather than returning nothing, because nothing
    is what a clean document looks like: an aspell that could not start,
    or could not find its dictionaries, used to report "No misspellings
    found." aspell's own complaint goes to folio.log.
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            *_aspell_argv(*args),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **_no_console(),
        )
        out, err = await proc.communicate(input=text.encode("utf-8"))
    except FileNotFoundError:
        raise SpellCheckError(
            "aspell not found — install it to use spell check.") from None
    except OSError as exc:
        raise SpellCheckError(
            f"Spell check could not start aspell: {exc.strerror or exc}") from None
    if proc.returncode != 0:
        lines = err.decode("utf-8", errors="replace").strip().splitlines()
        detail = lines[-1] if lines else f"aspell exited with status {proc.returncode}"
        print(f"aspell {' '.join(args)} failed ({proc.returncode}): "
              f"{err.decode('utf-8', errors='replace').strip()}", file=sys.stderr)
        raise SpellCheckError(f"Spell check failed: {detail[:70]}")
    return out.decode("utf-8", errors="replace")


async def _spell_check(text: str, lang: str):
    """(misspelled words, {lowercased word: suggestions}) for text.

    Suggestions are a nicety: if that second pass fails, the misspellings
    are still returned, just without suggestions.
    """
    out = await _aspell_run(("list", f"--lang={lang}"), text)
    misspelled = sorted(set(w for w in out.splitlines() if w.strip()))
    suggestions = {}
    if not misspelled:
        return misspelled, suggestions
    try:
        # Each word behind "^", which tells -a mode to check the rest of
        # the line as text: a word that began with one of its command
        # characters (*, &, @, #, ...) would otherwise be obeyed.
        out = await _aspell_run(("-a", f"--lang={lang}"),
                                "".join(f"^{w}\n" for w in misspelled))
    except SpellCheckError:
        return misspelled, suggestions
    for line in out.splitlines():
        if line.startswith("&"):
            parts = line.split()
            raw = line.split(":", 1)[1] if ":" in line else ""
            suggestions[parts[1].lower()] = [
                w.strip() for w in raw.split(",") if w.strip()]
        elif line.startswith("#"):
            parts = line.split()
            if len(parts) >= 2:
                suggestions[parts[1].lower()] = []
    return misspelled, suggestions


def _aspell_dicts():
    """Installed aspell dictionary names, or [] when unavailable."""
    try:
        r = subprocess.run(_aspell_argv("dump", "dicts"),
                           capture_output=True, encoding="utf-8",
                           errors="replace", timeout=5, **_no_console())
        if r.returncode == 0:
            return sorted(set(r.stdout.split()))
    except (OSError, subprocess.SubprocessError):
        pass
    return []


def _extract_headings(text):
    """ATX headings as (line_index, level, title), skipping fenced code
    blocks (``` or ~~~) so '#' comments inside code aren't picked up."""
    out = []
    in_fence = False
    for i, line in enumerate(text.split("\n")):
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = re.match(r"(#{1,6})\s+(.*)", line)
        if m:
            out.append((i, len(m.group(1)), m.group(2).strip()))
    return out


def _run_power(reboot=False):
    """Shut down or reboot without sudo. The kiosk session's PATH often
    omits /sbin, so try absolute paths (and systemctl) until one
    launches. systemd's shutdown/systemctl delegate to logind, which
    polkit permits for the active console session. Returns True if a
    command launched."""
    flag = "-r" if reboot else "-h"
    candidates = [
        ["/sbin/shutdown", flag, "now"],
        ["/usr/sbin/shutdown", flag, "now"],
        ["shutdown", flag, "now"],
        ["systemctl", "reboot" if reboot else "poweroff"],
    ]
    for cmd in candidates:
        try:
            subprocess.Popen(cmd)
            return True
        except OSError:
            continue
    return False


def _nmcli_available():
    return shutil.which("nmcli") is not None


def _parse_nmcli_terse(line):
    """Split an `nmcli -t` line on unescaped ':' separators, unescaping
    nmcli's backslash escapes (it escapes ':' and '\\' inside fields, so
    SSIDs containing colons survive)."""
    fields, cur, i = [], [], 0
    while i < len(line):
        c = line[i]
        if c == "\\" and i + 1 < len(line):
            cur.append(line[i + 1])
            i += 2
        elif c == ":":
            fields.append("".join(cur))
            cur = []
            i += 1
        else:
            cur.append(c)
            i += 1
    fields.append("".join(cur))
    return fields


def _wifi_signal_bars(sig):
    n = max(1, min(4, sig // 25 + 1))
    return "▮" * n + "▯" * (4 - n)


def _parse_wifi_list(text):
    """Parse `nmcli -t -f IN-USE,SSID,SECURITY,SIGNAL device wifi list`
    output into networks, deduped by SSID (strongest/active wins),
    sorted active-first then by signal."""
    nets = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        f = _parse_nmcli_terse(line)
        if len(f) < 4:
            continue
        inuse, ssid, sec, signal = f[0], f[1], f[2], f[3]
        if not ssid:  # hidden network
            continue
        try:
            sig = int(signal)
        except ValueError:
            sig = 0
        active = inuse.strip() == "*"
        secured = bool(sec.strip()) and sec.strip() != "--"
        prev = nets.get(ssid)
        if prev is None or active or sig > prev["signal"]:
            nets[ssid] = {"ssid": ssid, "secured": secured,
                          "signal": sig, "active": active or
                          (prev["active"] if prev else False)}
    return sorted(nets.values(),
                  key=lambda n: (not n["active"], -n["signal"], n["ssid"].lower()))


async def _wifi_scan():
    """Scan nearby networks; None on failure/unavailable."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "nmcli", "-t", "-f", "IN-USE,SSID,SECURITY,SIGNAL",
            "device", "wifi", "list", "--rescan", "auto",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await proc.communicate()
    except (OSError, ValueError):
        return None
    if proc.returncode != 0:
        return None
    return _parse_wifi_list(out.decode(errors="replace"))


async def _wifi_saved_ssids():
    """Names of saved wifi connections (so we can skip the password
    prompt for known networks)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "nmcli", "-t", "-f", "NAME,TYPE", "connection", "show",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await proc.communicate()
    except (OSError, ValueError):
        return set()
    saved = set()
    for line in out.decode(errors="replace").splitlines():
        f = _parse_nmcli_terse(line)
        if len(f) >= 2 and "wireless" in f[1]:
            saved.add(f[0])
    return saved


async def _wifi_connect(ssid, password=None):
    """Connect to ssid. Returns (ok, message). The password is passed as
    a literal argv element via exec (no shell), so '!', '$', spaces and
    quotes need no escaping."""
    args = ["nmcli", "-w", "25", "device", "wifi", "connect", ssid]
    if password is not None:
        args += ["password", password]
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await proc.communicate()
    except (OSError, ValueError) as e:
        return False, str(e)
    return proc.returncode == 0, out.decode(errors="replace").strip()


async def _wifi_forget(ssid):
    try:
        proc = await asyncio.create_subprocess_exec(
            "nmcli", "connection", "delete", "id", ssid,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.communicate()
    except (OSError, ValueError):
        return False
    return proc.returncode == 0


def _detect_printers():
    """Return available CUPS destination names.

    Tries `lpstat -e` (lists every configured destination, one name per
    line) first, then `lpstat -a` (printers accepting jobs). The first
    token of each line is the printer name in both formats.
    """
    names = []
    for args in (["lpstat", "-e"], ["lpstat", "-a"]):
        try:
            result = subprocess.run(
                args, capture_output=True, text=True, timeout=5)
        except Exception:
            continue
        if result.returncode != 0 or not result.stdout.strip():
            continue
        for line in result.stdout.strip().splitlines():
            parts = line.split()
            if parts and parts[0] not in names:
                names.append(parts[0])
        if names:
            break
    return names


def _no_console() -> dict:
    """subprocess kwargs that stop Windows flashing a console window.

    A windowed build exists precisely so the user never sees a terminal,
    and every shell-out is a chance to break that promise for a frame.
    No-op on POSIX.
    """
    if sys.platform == "win32":
        # Fall back to the documented Win32 value rather than to 0: a 0
        # here means "no flag at all", which is silent failure -- the
        # console flashes and nothing indicates why.
        flag = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        return {"creationflags": flag}
    return {}


# PowerShell decodes and encodes in the console codepage by default, which
# mangles the curly quotes and em dashes a writing app produces constantly.
# Forcing UTF-8 on the way out costs a few characters of command line and
# removes a whole class of "my apostrophes turned into junk" reports.
_PS_PASTE = [
    "powershell", "-NoProfile", "-Command",
    "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-Clipboard -Raw",
]


def _detect_clipboard():
    """Detect available clipboard commands once. Returns (copy_cmd, paste_cmd) or (None, None)."""
    if sys.platform == "darwin":
        candidates = [
            (["/usr/bin/pbcopy"], ["/usr/bin/pbpaste"]),       # macOS (absolute path)
        ]
    elif sys.platform == "win32":
        candidates = [
            (["clip.exe"], _PS_PASTE),                         # Windows
        ]
    else:
        candidates = [
            (["wl-copy"], ["wl-paste", "--no-newline"]),       # Wayland
            (["xclip", "-selection", "clipboard"], ["xclip", "-selection", "clipboard", "-o"]),  # X11
        ]
    for copy_cmd, paste_cmd in candidates:
        try:
            result = subprocess.run(
                copy_cmd, input="", text=True, timeout=1, encoding="utf-8",
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                **_no_console(),
            )
            if result.returncode == 0:
                return copy_cmd, paste_cmd
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            continue
    return None, None


_CLIP_COPY_CMD, _CLIP_PASTE_CMD = _detect_clipboard()


def _redetect_clipboard():
    """Re-run detection and refresh the cached clipboard commands."""
    global _CLIP_COPY_CMD, _CLIP_PASTE_CMD
    _CLIP_COPY_CMD, _CLIP_PASTE_CMD = _detect_clipboard()


def _try_copy(text):
    if not _CLIP_COPY_CMD:
        return False
    try:
        # clip.exe decodes stdin as the console codepage unless it is
        # handed UTF-16LE, so encode explicitly rather than trusting
        # whatever locale the machine happens to have.
        if sys.platform == "win32":
            payload, enc = text.encode("utf-16-le"), {}
        else:
            payload, enc = text, {"text": True}
        result = subprocess.run(
            _CLIP_COPY_CMD, input=payload, timeout=2,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            **enc, **_no_console(),
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _try_paste():
    if not _CLIP_PASTE_CMD:
        return None
    try:
        # pbpaste, wl-paste and the PowerShell command above all emit
        # UTF-8; decoding as the locale codepage instead is how pasted
        # curly quotes turn into junk on a machine that is not UTF-8.
        result = subprocess.run(
            _CLIP_PASTE_CMD, capture_output=True, text=True, timeout=2,
            encoding="utf-8", **_no_console())
        if result.returncode == 0:
            return _normalise_pasted(result.stdout)
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _normalise_pasted(text):
    """Make Windows clipboard text safe to drop into the buffer.

    Two Windows-only quirks, neither of which the POSIX tools have:
    CRLF line endings, which leave stray \\r rendering as control
    characters mid-document; and the trailing newline PowerShell's
    output pipeline appends to Get-Clipboard -Raw -- the same one
    wl-paste suppresses with --no-newline and pbpaste never adds.
    """
    if sys.platform != "win32":
        return text
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text[:-1] if text.endswith("\n") else text


def _clipboard_copy(text):
    """Copy text to the system clipboard.

    On failure, re-detect the clipboard tool and retry once, so a
    transient wl-copy/xclip hiccup doesn't require a reboot. Re-detection
    is safe here because we immediately re-copy the real text afterward.
    """
    if _try_copy(text):
        return True
    _redetect_clipboard()
    return _try_copy(text)


def _clipboard_paste():
    """Get text from the system clipboard, retrying once on failure.

    Note: we retry the *same* paste command rather than re-detecting,
    because detection writes an empty string to the clipboard (wl-copy
    "") and would wipe the very content we're trying to read. Only if no
    paste tool was ever found do we re-detect (nothing to clobber).
    """
    result = _try_paste()
    if result is not None:
        return result
    if _CLIP_PASTE_CMD is None:
        _redetect_clipboard()
    return _try_paste()


def _para_count(text):
    """Count paragraphs in text (excluding YAML frontmatter)."""
    body = re.sub(r"^---\n.*?\n---\n?", "", text, count=1, flags=re.DOTALL)
    return sum(1 for p in re.split(r"\n\s*\n", body) if p.strip())


def _word_count(text):
    """Count words in text (excluding YAML frontmatter)."""
    body = re.sub(r"^---\n.*?\n---\n?", "", text, count=1, flags=re.DOTALL)
    return len(body.split())


def _list_continuation(line):
    """Smart-list-continuation rule for a logical line.

    Returns:
      None            -- not a list item; Enter should insert a plain newline.
      (True, indent)  -- an *empty* list item (marker only); Enter should wipe
                         the marker and exit the list.
      (False, prefix) -- a list item with content; Enter should start the next
                         item with `prefix` (indent + marker, number bumped,
                         tasks reset to unchecked).
    """
    # Task item (bullet + checkbox) -- check before the plain-bullet rule.
    m = re.match(r"^(\s*)([-*+])\s+\[[ xX]\]\s*(.*)$", line)
    if m:
        indent, bullet, content = m.groups()
        if content.strip() == "":
            return (True, indent)
        return (False, f"{indent}{bullet} [ ] ")
    # Bullet item (requires whitespace after the marker, so "---" / "-" don't match).
    m = re.match(r"^(\s*)([-*+])\s+(.*)$", line)
    if m:
        indent, bullet, content = m.groups()
        if content.strip() == "":
            return (True, indent)
        return (False, f"{indent}{bullet} ")
    # Numbered item ("1. " or "1) ").
    m = re.match(r"^(\s*)(\d+)([.)])\s+(.*)$", line)
    if m:
        indent, num, sep, content = m.groups()
        if content.strip() == "":
            return (True, indent)
        return (False, f"{indent}{int(num) + 1}{sep} ")
    return None


# ════════════════════════════════════════════════════════════════════════
#  Dialogs
# ════════════════════════════════════════════════════════════════════════


class InputDialog:
    """Text input dialog (new entry, rename)."""

    def __init__(self, title="", label_text="", initial="", ok_text="OK",
                 password=False):
        self.future = asyncio.Future()
        self.text_area = TextArea(
            text=initial, multiline=False, width=D(preferred=40),
            password=password,
        )
        # Start with the cursor at the end so editing a prefilled value
        # (e.g. the vault path or font size) appends instead of prepending.
        self.text_area.buffer.cursor_position = len(initial)

        def accept(_buf=None):
            # Don't strip passwords — surrounding whitespace can be
            # significant (WPA allows it).
            val = self.text_area.text if password else self.text_area.text.strip()
            if not self.future.done():
                self.future.set_result(val if val else None)

        self.text_area.buffer.accept_handler = accept
        ok_btn = Button(text=ok_text, handler=accept)
        cancel_btn = Button(text="Cancel", handler=self.cancel)
        self.dialog = Dialog(
            title=title,
            body=HSplit([Label(text=label_text), self.text_area]),
            buttons=[ok_btn, cancel_btn],
            modal=True,
        )

    def cancel(self):
        if not self.future.done():
            self.future.set_result(None)

    def __pt_container__(self):
        return self.dialog


class ConfirmDialog:
    """Yes/No confirmation dialog with y/n key bindings."""

    def __init__(self, question="Are you sure?"):
        self.future = asyncio.Future()
        kb = KeyBindings()

        @kb.add("y")
        def _yes(event):
            if not self.future.done():
                self.future.set_result(True)

        @kb.add("n")
        def _no(event):
            if not self.future.done():
                self.future.set_result(False)

        self._control = FormattedTextControl(
            [("", f"\n  {question}\n")],
            focusable=True,
            key_bindings=kb,
        )

        def yes_handler():
            if not self.future.done():
                self.future.set_result(True)

        def no_handler():
            if not self.future.done():
                self.future.set_result(False)

        self.dialog = Dialog(
            title="Confirm",
            body=Window(content=self._control, height=3),
            buttons=[
                Button(text="Yes", handler=yes_handler),
                Button(text="No", handler=no_handler),
            ],
            modal=True,
            width=D(preferred=50),
        )

    def cancel(self):
        if not self.future.done():
            self.future.set_result(False)

    def __pt_container__(self):
        return self.dialog


class ExportFormatDialog:
    """Pick export format: PDF or DOCX."""

    def __init__(self):
        self.future = asyncio.Future()
        self.list = SelectableList(on_select=self._select)
        self.list.set_items([
            ("pdf", "PDF (.pdf)"),
            ("docx", "Word (.docx)"),
        ])
        @self.list._kb.add("c")
        def _cancel(event):
            self.cancel()

        @self.list._kb.add("escape", eager=True)
        def _escape(event):
            self.cancel()

        self.dialog = Dialog(
            title="Export as",
            body=HSplit([self.list], padding=0),
            buttons=[Button(text="Cancel", handler=self.cancel)],
            modal=True,
            width=D(preferred=40, max=50),
        )

    def _select(self, fmt):
        if not self.future.done():
            self.future.set_result(fmt)

    def cancel(self):
        if not self.future.done():
            self.future.set_result(None)

    def __pt_container__(self):
        return self.dialog


def _friendly_time(when: datetime) -> str:
    """A snapshot time as a person would say it, in local time."""
    local = when.astimezone()
    clock = (f"{local.hour % 12 or 12}:{local.minute:02d} "
             f"{'AM' if local.hour < 12 else 'PM'}")
    days = (datetime.now().date() - local.date()).days
    if days == 0:
        return f"Today {clock}"
    if days == 1:
        return f"Yesterday {clock}"
    if 1 < days < 7:
        return f"{local.strftime('%A')} {clock}"
    return f"{local.day} {local.strftime('%b')} {clock}"


class VersionHistoryDialog:
    """Earlier versions of the open note, newest first, under "Now".

    Resolves with ("restore" | "copy", when, text), or None to keep the
    text in the editor. Enter on a version restores it into the editor; c
    restores it as a separate copy, leaving the note as it is -- for
    taking back one lost paragraph without giving up everything written
    since. Enter on Now, or Escape, closes with nothing changed.

    Each row gives its word count against the text as it stands now, and
    the preview opens at the first line where the version differs --
    the part anyone looking for lost writing needs.

    Rows are laid out here at a fixed width rather than with the list's
    right-hand column: that column is placed from the width of the
    previous render, so the first frame came out compact and the rows
    jumped sideways on the first keypress.
    """

    _WIDTH = 78                 # the dialog
    _LEFT, _RIGHT = 30, 38      # a row's two columns; fits inside it

    def _row(self, left, right):
        return f"{left:<{self._LEFT}}{right:>{self._RIGHT}}"

    def __init__(self, versions, current: str):
        self.future = asyncio.Future()
        self._current = current
        self._texts = {}
        self._whens = {}
        now_words = len(current.split())
        items = [("__now__", self._row("Now, in the editor",
                                       f"{now_words:,} words"))]
        for when, f in versions:
            try:
                text = f.read_text(encoding="utf-8")
            except OSError:
                continue
            key = str(f)
            self._texts[key] = text
            self._whens[key] = when
            words = len(text.split())
            if text == current:
                note = "same as now"
            else:
                delta = words - now_words
                note = f"{words:,} words ({'+' if delta >= 0 else '−'}{abs(delta):,})"
            items.append((key, self._row(_friendly_time(when), note)))
        self.has_versions = len(items) > 1
        self.list = SelectableList(on_select=self._select)
        self.list.set_items(items)
        self.list.on_navigate = lambda: get_app().invalidate()
        # As tall as its rows (to a limit), so the list reads as a list
        # instead of one row floating above a gap.
        self.list.window.height = D.exact(min(len(items), 12))

        @self.list._kb.add("escape", eager=True)
        def _esc(event):
            self.cancel()

        @self.list._kb.add("c")
        def _copy(event):
            self._choose("copy",
                         self.list.items[self.list.selected_index][0])

        hints = [("class:accent bold", " ↑↓"), ("class:hint", " choose   "),
                 ("class:accent bold", "enter"), ("class:hint", " restore   "),
                 ("class:accent bold", "c"), ("class:hint", " as a copy   "),
                 ("class:accent bold", "esc"), ("class:hint", " close, keep current")]
        # No buttons: Escape and Enter on Now both close, and a Close
        # button was only somewhere for Tab to strand the focus.
        self.dialog = Dialog(
            title="Version history",
            body=HSplit([
                self.list,
                Window(height=1, char="─", style="class:hint"),
                Window(FormattedTextControl(self._preview),
                       height=D.exact(10), wrap_lines=True),
                Window(height=1),
                Window(FormattedTextControl(hints), height=1),
            ]),
            modal=True,
            width=D(min=50, preferred=self._WIDTH, max=self._WIDTH),
        )

    def _preview(self):
        key = self.list.items[self.list.selected_index][0]
        if key == "__now__":
            if not self.has_versions:
                return [("class:hint",
                         " No earlier versions yet. One is kept when you open"
                         " a note,\n when you leave it, and every few minutes"
                         " while you write.")]
            return [("class:hint",
                     " The text you have open. Choose an earlier version to"
                     "\n see where it differs.")]
        text = self._texts.get(key, "")
        if text == self._current:
            return [("class:hint", " Identical to the text you have open.")]
        old, new = text.split("\n"), self._current.split("\n")
        first = next((i for i, (a, b) in enumerate(zip(old, new)) if a != b),
                     min(len(old), len(new)))
        shown = old[max(first - 1, 0):first + 7]
        head = (" From the first difference:" if first
                else " From the top:")
        return [("class:hint", head + "\n"), ("", "\n".join(shown))]

    def _select(self, key):
        if key == "__now__":
            self.cancel()
        else:
            self._choose("restore", key)

    def _choose(self, action, key):
        if key in self._texts and not self.future.done():
            self.future.set_result((action, self._whens[key], self._texts[key]))

    def cancel(self):
        if not self.future.done():
            self.future.set_result(None)

    def __pt_container__(self):
        return self.dialog


def _file_manager_name() -> str:
    """What the host's file manager is called, for labels."""
    if sys.platform == "darwin":
        return "Finder"
    if sys.platform == "win32":
        return "File Explorer"
    return "file manager"


class AfterExportDialog:
    """Offer to open a finished export or show it in the file manager.

    Desktop only: on the deck there is no default application to hand a
    PDF to, and the exports screen's print action is the way out.
    """

    def __init__(self, path):
        self.future = asyncio.Future()
        self.list = SelectableList(on_select=self._select)
        self.list.set_items([
            ("open", "Open it"),
            ("reveal", f"Show in {_file_manager_name()}"),
            ("none", "Not now"),
        ])

        @self.list._kb.add("escape", eager=True)
        def _escape(event):
            self.cancel()

        self.dialog = Dialog(
            title=f"Exported {Path(path).name}",
            body=HSplit([self.list], padding=0),
            modal=True,
            width=D(preferred=46, max=60),
        )

    def _select(self, choice):
        if not self.future.done():
            self.future.set_result(choice)

    def cancel(self):
        if not self.future.done():
            self.future.set_result(None)

    def __pt_container__(self):
        return self.dialog


MARKDOWN_CHEAT_SHEET = """\
Markdown Cheat Sheet

Headings
  # H1
  ## H2
  ### H3

Emphasis
  **bold text**
  *italicized text*
  ~~strikethrough~~

Lists
  - Unordered item
  1. Ordered item

Blockquote
  > blockquote

Code
  `inline code`

  ```
  fenced code block
  ```

Link & Image
  [link text](https://example.com)
  ![alt text](image.png)

Horizontal Rule
  ---

Table
  | Header | Title |
  | ------ | ----- |
  | Cell   | Cell  |

Footnote
  Sentence with a footnote.[^1]
  [^1]: This is the footnote.

Task List
  - [x] Done
  - [ ] Todo
"""


class TrashDialog:
    """Trash browser. Enter restores the selected note, d deletes it
    forever (caller confirms). Resolves with ('restore', path_str),
    ('delete', path_str), or None when dismissed."""

    def __init__(self, files, initial_index=0):
        self.future = asyncio.Future()
        self.list = SelectableList(on_select=self._restore)
        items = []
        for p in files:
            try:
                mod = datetime.fromtimestamp(p.stat().st_mtime).strftime(
                    "%Y-%m-%d %H:%M")
            except (OSError, ValueError):
                mod = ""
            items.append((str(p), f"  {p.stem}", mod + " "))
        self.has_files = bool(items)
        if not items:
            items = [("__empty__", "Trash is empty.")]
        self.list.set_items(items)
        self.list.selected_index = min(initial_index, len(items) - 1)

        @self.list._kb.add("escape", eager=True)
        def _esc(event):
            self.cancel()

        @self.list._kb.add("d")
        def _del(event):
            idx = self.list.selected_index
            if idx < len(self.list.items):
                key = self.list.items[idx][0]
                if key != "__empty__" and not self.future.done():
                    self.future.set_result(("delete", key))

        @self.list._kb.add("e")
        def _empty(event):
            if self.has_files and not self.future.done():
                self.future.set_result(("empty", None))

        self.dialog = Dialog(
            title="Trash — enter: restore · d: delete · e: empty",
            body=HSplit([self.list]),
            buttons=[Button(text="Close", handler=self.cancel)],
            modal=True,
            width=D(preferred=64, max=76),
        )

    def _restore(self, key):
        if key != "__empty__" and not self.future.done():
            self.future.set_result(("restore", key))

    def cancel(self):
        if not self.future.done():
            self.future.set_result(None)

    def __pt_container__(self):
        return self.dialog


class OutlineDialog:
    """Heading outline for the open note. Resolves with the chosen
    heading's line index, or None when dismissed."""

    def __init__(self, headings, initial_index=0):
        self.future = asyncio.Future()
        self.list = SelectableList(on_select=self._select)
        items = []
        for line_idx, level, title in headings:
            indent = "  " * (level - 1)
            items.append((str(line_idx), f"{indent}{title or '(untitled)'}"))
        if not items:
            items = [("__none__", "No headings in this note.")]
        self.list.set_items(items)
        self.list.selected_index = min(initial_index, len(items) - 1)

        @self.list._kb.add("escape", eager=True)
        def _esc(event):
            self.cancel()

        self.dialog = Dialog(
            title="Outline — enter: jump",
            body=HSplit([self.list]),
            buttons=[Button(text="Close", handler=self.cancel)],
            modal=True,
            width=D(preferred=56, max=72),
        )

    def _select(self, key):
        if key != "__none__" and not self.future.done():
            self.future.set_result(int(key))

    def cancel(self):
        if not self.future.done():
            self.future.set_result(None)

    def __pt_container__(self):
        return self.dialog


class WifiDialog:
    """Wi-Fi network browser. Enter connects, d forgets, r rescans.
    Resolves with ('connect'|'forget'|'rescan', ssid_or_None) or None."""

    def __init__(self, networks, initial_index=0):
        self.future = asyncio.Future()
        self.net_by_ssid = {n["ssid"]: n for n in networks}
        self.list = SelectableList(on_select=self._connect)
        items = []
        for n in networks:
            lock = "🔒" if n["secured"] else "  "
            mark = "● " if n["active"] else "  "
            bars = _wifi_signal_bars(n["signal"])
            items.append((n["ssid"], f"{mark}{n['ssid']}", f"{lock} {bars} "))
        if not items:
            items = [("__none__", "No networks found — press r to rescan.")]
        self.list.set_items(items)
        self.list.selected_index = min(initial_index, len(items) - 1)

        @self.list._kb.add("escape", eager=True)
        def _esc(event):
            self.cancel()

        @self.list._kb.add("d")
        def _forget(event):
            key = self._cur_key()
            if key and not self.future.done():
                self.future.set_result(("forget", key))

        @self.list._kb.add("r")
        def _rescan(event):
            if not self.future.done():
                self.future.set_result(("rescan", None))

        self.dialog = Dialog(
            title="Wi-Fi — enter: connect · d: forget · r: rescan",
            body=HSplit([self.list]),
            buttons=[Button(text="Close", handler=self.cancel)],
            modal=True,
            width=D(preferred=60, max=74),
        )

    def _cur_key(self):
        idx = self.list.selected_index
        if 0 <= idx < len(self.list.items):
            k = self.list.items[idx][0]
            if not k.startswith("__"):
                return k
        return None

    def _connect(self, key):
        if not key.startswith("__") and not self.future.done():
            self.future.set_result(("connect", key))

    def cancel(self):
        if not self.future.done():
            self.future.set_result(None)

    def __pt_container__(self):
        return self.dialog


class PowerDialog:
    """Shut down / reboot confirmation. Resolves with 'shutdown',
    'reboot', or None when cancelled."""

    def __init__(self):
        self.future = asyncio.Future()
        self.list = SelectableList(on_select=self._select)
        self.list.set_items([
            ("shutdown", "Shut down"),
            ("reboot", "Reboot"),
        ])

        @self.list._kb.add("escape", eager=True)
        def _esc(event):
            self.cancel()

        self.dialog = Dialog(
            title="Power",
            body=HSplit([self.list]),
            buttons=[Button(text="Cancel", handler=self.cancel)],
            modal=True,
            width=D(preferred=40, max=50),
        )

    def _select(self, key):
        if not self.future.done():
            self.future.set_result(key)

    def cancel(self):
        if not self.future.done():
            self.future.set_result(None)

    def __pt_container__(self):
        return self.dialog


class OptionsDialog:
    """Options menu (journal screen). Resolves with the chosen setting
    key, or None when dismissed. The caller applies the change and
    re-opens the dialog so updated values are visible immediately."""

    def __init__(self, items, initial_index=0):
        self.future = asyncio.Future()
        self.list = SelectableList(on_select=self._select)
        self.list.set_items(items)
        if items:
            self.list.selected_index = min(initial_index, len(items) - 1)
            self.list.snap()

        @self.list._kb.add("escape", eager=True)
        def _esc(event):
            self.cancel()

        self.dialog = Dialog(
            title="Options",
            body=HSplit([self.list]),
            buttons=[Button(text="Close", handler=self.cancel)],
            modal=True,
            width=D(preferred=58, max=72),
        )

    def _select(self, key):
        if not self.future.done():
            self.future.set_result(key)

    def cancel(self):
        if not self.future.done():
            self.future.set_result(None)

    def __pt_container__(self):
        return self.dialog


class MarkdownHelpDialog:
    """Read-only, scrollable Markdown syntax reference (palette only)."""

    def __init__(self):
        self.future = asyncio.Future()

        def _close():
            if not self.future.done():
                self.future.set_result(None)

        self.body = TextArea(
            text=MARKDOWN_CHEAT_SHEET,
            read_only=True,
            scrollbar=True,
            wrap_lines=False,
            focusable=True,
            height=D(preferred=20, max=28),
        )
        # The TextArea's BufferControl swallows escape, so bind dismissal
        # locally (escape / q / enter) rather than relying on the global
        # handler. Arrow/page keys still scroll the body.
        kb = KeyBindings()

        @kb.add("escape", eager=True)
        @kb.add("q")
        @kb.add("enter")
        def _(event):
            _close()

        self.body.control.key_bindings = kb
        self.dialog = Dialog(
            title="Markdown reference",
            body=self.body,
            buttons=[Button(text="Close", handler=_close)],
            modal=True,
            width=D(preferred=64, max=72),
        )

    def cancel(self):
        if not self.future.done():
            self.future.set_result(None)

    def __pt_container__(self):
        return self.dialog


class PrinterPickerDialog:
    """Pick a printer from available system printers.

    Resolves its future with the chosen printer name (or None if
    cancelled). The actual printing is done by the caller so it can
    convert/await and report errors.
    """

    def __init__(self, printers, file_path):
        self.future = asyncio.Future()
        self.file_path = file_path
        self.list = SelectableList(on_select=self._select)
        self.list.set_items([(p, p) for p in printers])
        @self.list._kb.add("c")
        def _cancel(event):
            self.cancel()

        @self.list._kb.add("escape", eager=True)
        def _escape(event):
            self.cancel()

        self.dialog = Dialog(
            title=f"Print {file_path.name} to",
            body=HSplit([self.list]),
            buttons=[Button(text="Cancel", handler=self.cancel)],
            modal=True,
            width=D(preferred=50, max=60),
        )

    def _select(self, printer):
        if not self.future.done():
            self.future.set_result(printer)

    def cancel(self):
        if not self.future.done():
            self.future.set_result(None)

    def __pt_container__(self):
        return self.dialog


class CitePickerDialog:
    """Fuzzy-search .bib entries and pick one to insert as @citekey."""

    def __init__(self, bib_entries):
        self.future = asyncio.Future()
        self.all_entries = bib_entries
        self.filtered = list(bib_entries)
        self.search_buf = Buffer(multiline=False)
        self.search_buf.on_text_changed += self._on_search_changed
        search_kb = KeyBindings()

        @search_kb.add("escape", eager=True)
        def _escape(event):
            self.cancel()

        @search_kb.add("down")
        def _down(event):
            event.app.layout.focus(self.results.window)

        @search_kb.add("enter")
        def _enter(event):
            if self.filtered:
                idx = min(self.results.selected_index, len(self.filtered) - 1)
                e = self.filtered[idx]
                if not self.future.done():
                    self.future.set_result(f"@{e.citekey}")

        self.search_control = BufferControl(
            buffer=self.search_buf, key_bindings=search_kb,
        )
        self.search_window = Window(
            content=self.search_control, height=1, style="class:input",
        )
        self.results = SelectableList(on_select=self._on_select)
        @self.results._kb.add("escape", eager=True)
        def _escape_list(event):
            self.cancel()

        self._update_results("")
        self.dialog = Dialog(
            title="Insert Citation",
            body=HSplit([self.search_window, self.results], padding=0),
            buttons=[Button(text="Cancel", handler=self.cancel)],
            modal=True,
            width=D(preferred=80, max=100),
        )

    def _on_search_changed(self, buf):
        self._update_results(buf.text)

    def _update_results(self, query):
        self.filtered = fuzzy_filter(self.all_entries, query)
        items = [(e.citekey, e.citekey) for e in self.filtered]
        self.results.set_items(items)
        self.results.selected_index = 0

    def _on_select(self, citekey):
        for e in self.filtered:
            if e.citekey == citekey:
                if not self.future.done():
                    self.future.set_result(f"@{e.citekey}")
                return

    def cancel(self):
        if not self.future.done():
            self.future.set_result(None)

    def __pt_container__(self):
        return self.dialog


class CommandPaletteDialog:
    """Command palette with fuzzy search."""

    def __init__(self, commands):
        self.future = asyncio.Future()
        self.all_commands = commands
        self.filtered = list(commands)
        self.search_buf = Buffer(multiline=False)
        self.search_buf.on_text_changed += self._on_search_changed
        search_kb = KeyBindings()

        @search_kb.add("escape", eager=True)
        def _escape(event):
            self.cancel()

        @search_kb.add("down")
        def _down(event):
            event.app.layout.focus(self.results.window)

        @search_kb.add("enter")
        def _enter(event):
            if self.filtered:
                idx = min(self.results.selected_index, len(self.filtered) - 1)
                if not self.future.done():
                    self.future.set_result(self.filtered[idx][2])

        self.search_control = BufferControl(
            buffer=self.search_buf, key_bindings=search_kb,
        )
        self.search_window = Window(
            content=self.search_control, height=1, style="class:input",
        )
        self.results = SelectableList(on_select=self._on_select)
        @self.results._kb.add("escape", eager=True)
        def _escape_list(event):
            self.cancel()

        self._update_results("")
        self.dialog = Dialog(
            title="Command Palette",
            body=HSplit([self.search_window, self.results], padding=0),
            buttons=[Button(text="Cancel", handler=self.cancel)],
            modal=True,
            width=D(preferred=60, max=80),
        )

    def _on_search_changed(self, buf):
        self._update_results(buf.text)

    def _update_results(self, query):
        if not query:
            self.filtered = list(self.all_commands)
        else:
            ranked = []
            for i, cmd in enumerate(self.all_commands):
                rank = _match_rank(query, cmd[0])
                if rank is not None:
                    ranked.append((rank, i, cmd))
            ranked.sort(key=lambda x: (x[0], x[1]))
            self.filtered = [c for _, _, c in ranked]
        self.results.set_items([
            (str(i), cmd[0]) for i, cmd in enumerate(self.filtered)
        ])
        self.results.selected_index = 0

    def _on_select(self, item_id):
        idx = int(item_id)
        if idx < len(self.filtered):
            if not self.future.done():
                self.future.set_result(self.filtered[idx][2])

    def cancel(self):
        if not self.future.done():
            self.future.set_result(None)

    def __pt_container__(self):
        return self.dialog


class FindReplacePanel:
    """Non-modal side panel for find/replace with match cycling."""

    def __init__(self, editor_buf, state, last_query="", editor_area=None):
        self.editor_buf = editor_buf
        self.state = state
        self.editor_area = editor_area
        self.matches = []
        self.match_idx = -1
        self.status_text = ""

        self.search_buf = Buffer(multiline=False, name="find-search")
        self.replace_buf = Buffer(multiline=False, name="find-replace")
        if last_query:
            self.search_buf.set_document(
                Document(last_query, len(last_query)), bypass_readonly=True,
            )

        search_kb = KeyBindings()
        replace_kb = KeyBindings()

        @search_kb.add("enter")
        def _search_enter(event):
            self._move(1)
            get_app().layout.focus(self.editor_area)

        @search_kb.add("tab")
        def _search_tab(event):
            get_app().layout.focus(self.replace_window)

        @replace_kb.add("enter")
        def _replace_enter(event):
            self._replace_one()

        @replace_kb.add("tab")
        def _replace_tab(event):
            get_app().layout.focus(self.replace_all_window)

        self.search_control = BufferControl(
            buffer=self.search_buf, key_bindings=search_kb,
        )
        self.search_window = Window(
            content=self.search_control, height=1, style="class:input",
        )
        self.replace_control = BufferControl(
            buffer=self.replace_buf, key_bindings=replace_kb,
        )
        self.replace_window = Window(
            content=self.replace_control, height=1, style="class:input",
        )
        self.status_control = FormattedTextControl(
            lambda: [("class:hint", self.status_text)],
        )

        # Replace All button
        btn_kb = KeyBindings()

        @btn_kb.add("enter")
        @btn_kb.add(" ")
        def _btn_activate(event):
            self._replace_all()

        @btn_kb.add("tab")
        def _btn_tab(event):
            get_app().layout.focus(self.search_window)

        self.replace_all_control = FormattedTextControl(
            [("class:button", " Replace All ")],
            key_bindings=btn_kb, focusable=True,
        )
        self.replace_all_window = Window(
            content=self.replace_all_control, height=1,
        )

        self.search_buf.on_text_changed += self._on_changed

        def get_hints():
            return [
                ("class:accent bold", " ret"), ("", "  Highlight match\n"),
                ("class:accent bold", "  ^k"), ("", "  Next result\n"),
                ("class:accent bold", "  ^j"), ("", "  Previous result\n"),
                ("class:accent bold", "  ^f"), ("", "  Switch panel\n"),
                ("class:accent bold", " esc"), ("", "  Close\n"),
            ]

        self.container = HSplit([
            Label(text=" Find:"),
            self.search_window,
            Window(content=self.status_control, height=1),
            Label(text=" Replace:"),
            self.replace_window,
            self.replace_all_window,
            Window(height=1),
            Window(FormattedTextControl(get_hints), height=5),
            # Flexible filler, and not decoration: every other child here
            # has a fixed height, so without this the panel's maximum
            # height is the sum of its parts. It sits in a VSplit beside
            # the editor, all of whose children share one height, so that
            # ceiling became the whole body's ceiling -- opening find
            # collapsed the UI to twelve rows and blanked everything
            # below, status bar included. The spell panel never showed
            # this because its list already grows.
            Window(),
        ], width=24, style="class:find-panel")

    def _scroll_to_cursor(self):
        if self.editor_area is not None:
            row = self.editor_buf.document.cursor_position_row
            target = max(0, row)
            window = self.editor_area.window
            original_scroll = window._scroll

            def _forced_scroll(ui_content, width, height):
                original_scroll(ui_content, width, height)
                window.vertical_scroll = target
                window._scroll = original_scroll

            window._scroll = _forced_scroll

    def _rebuild_matches(self):
        query = self.search_buf.text
        if not query:
            self.matches = []
            self.match_idx = -1
            self.status_text = ""
            return
        text = self.editor_buf.text
        lq = query.lower()
        lt = text.lower()
        self.matches = []
        start = 0
        while True:
            pos = lt.find(lq, start)
            if pos == -1:
                break
            self.matches.append(pos)
            start = pos + 1

    def _on_changed(self, buf):
        self._rebuild_matches()
        if self.matches:
            cur = self.editor_buf.cursor_position
            self.match_idx = 0
            for i, pos in enumerate(self.matches):
                if pos >= cur:
                    self.match_idx = i
                    break
            self.editor_buf.cursor_position = self.matches[self.match_idx]
            n = len(self.matches)
            self.status_text = f" {self.match_idx + 1} of {n} match{'es' if n != 1 else ''}"
            self._scroll_to_cursor()
        else:
            self.match_idx = -1
            if self.search_buf.text:
                self.status_text = " No matches"
            else:
                self.status_text = ""
        get_app().invalidate()

    def _move(self, direction):
        if not self.matches:
            return
        self.match_idx = (self.match_idx + direction) % len(self.matches)
        self.editor_buf.cursor_position = self.matches[self.match_idx]
        n = len(self.matches)
        self.status_text = f" {self.match_idx + 1} of {n} match{'es' if n != 1 else ''}"
        self._scroll_to_cursor()
        get_app().invalidate()

    def _replace_one(self):
        if not self.matches or self.match_idx < 0:
            return
        pos = self.matches[self.match_idx]
        query = self.search_buf.text
        replacement = self.replace_buf.text
        text = self.editor_buf.text
        new_text = text[:pos] + replacement + text[pos + len(query):]
        self.editor_buf.set_document(
            Document(new_text, pos + len(replacement)), bypass_readonly=True,
        )
        self._rebuild_matches()
        if self.matches:
            self.match_idx = min(self.match_idx, len(self.matches) - 1)
            self.editor_buf.cursor_position = self.matches[self.match_idx]
            n = len(self.matches)
            self.status_text = f" {self.match_idx + 1} of {n} match{'es' if n != 1 else ''}"
            self._scroll_to_cursor()
        else:
            self.match_idx = -1
            self.status_text = " No matches"
        get_app().invalidate()

    def _replace_all(self):
        query = self.search_buf.text
        if not query or not self.matches:
            return
        replacement = self.replace_buf.text
        text = self.editor_buf.text
        count = len(self.matches)
        new_text = re.sub(re.escape(query), replacement, text, flags=re.IGNORECASE)
        self.editor_buf.set_document(
            Document(new_text, min(self.editor_buf.cursor_position, len(new_text))),
            bypass_readonly=True,
        )
        self._rebuild_matches()
        self.match_idx = -1
        self.status_text = f" Replaced {count} occurrence{'s' if count != 1 else ''}"
        get_app().invalidate()

    def is_focused(self):
        """Return True if any window in this panel has focus."""
        cur = get_app().layout.current_window
        return (cur is self.search_window or cur is self.replace_window
                or cur is self.replace_all_window)

    def __pt_container__(self):
        return self.container


class SpellCheckPanel:
    """Non-modal side panel for spell checking with suggestions."""

    def __init__(self, occurrences, sugg_map, editor_buf, state, editor_area=None):
        self.occurrences = list(occurrences)
        self.sugg_map = sugg_map
        self.editor_buf = editor_buf
        self.state = state
        self.editor_area = editor_area
        self.current_idx = 0

        self._list = SelectableList(on_select=self._do_replace)

        @self._list._kb.add("escape", eager=True)
        def _esc(event):
            self._close()

        @self._list._kb.add("s")
        def _skip(event):
            self._next()

        @self._list._kb.add("r")
        def _replace_r(event):
            if self._list.items:
                self._do_replace(self._list.items[self._list.selected_index][0])

        @self._list._kb.add("a")
        def _add_dict(event):
            if self.occurrences:
                word, _ = self.occurrences[self.current_idx]
                asyncio.ensure_future(self._add_to_dict_async(word))

        def get_header():
            if not self.occurrences:
                return [("class:hint", " Done — no more misspellings\n")]
            word, _ = self.occurrences[self.current_idx]
            n = self.current_idx + 1
            total = len(self.occurrences)
            return [
                ("class:hint", f" {n}/{total}  "),
                ("class:accent bold", word),
                ("", "\n"),
            ]

        def get_hints():
            return [
                ("class:accent bold", "  ret"), ("", "  Replace\n"),
                ("class:accent bold", "    s"), ("", "  Skip\n"),
                ("class:accent bold", "    a"), ("", "  Add to dict\n"),
                ("class:accent bold", "  esc"), ("", "  Close\n"),
            ]

        self.container = HSplit([
            Window(FormattedTextControl(get_header), height=1),
            self._list,
            Window(height=1),
            Window(FormattedTextControl(get_hints), height=4),
        ], width=24, style="class:find-panel")

        self._update_list()
        if self.occurrences:
            self._goto_current()

    def _update_list(self):
        if not self.occurrences:
            self._list.set_items([])
            return
        word, _ = self.occurrences[self.current_idx]
        suggs = self.sugg_map.get(word.lower(), [])
        self._list.set_items([(s, s) for s in suggs[:8]])
        self._list.selected_index = 0

    def _goto_current(self):
        if not self.occurrences:
            return
        _, pos = self.occurrences[self.current_idx]
        self.editor_buf.cursor_position = pos
        self._scroll_to_cursor()
        get_app().invalidate()

    def _scroll_to_cursor(self):
        if self.editor_area is not None:
            row = self.editor_buf.document.cursor_position_row
            window = self.editor_area.window
            original_scroll = window._scroll

            def _forced_scroll(ui_content, width, height):
                original_scroll(ui_content, width, height)
                window.vertical_scroll = row
                window._scroll = original_scroll

            window._scroll = _forced_scroll

    def _do_replace(self, suggestion):
        if not self.occurrences:
            return
        word, pos = self.occurrences[self.current_idx]
        text = self.editor_buf.text
        new_text = text[:pos] + suggestion + text[pos + len(word):]
        self.editor_buf.set_document(
            Document(new_text, pos + len(suggestion)), bypass_readonly=True,
        )
        diff = len(suggestion) - len(word)
        new_occurrences = []
        for i, (w, p) in enumerate(self.occurrences):
            if i == self.current_idx:
                continue
            new_occurrences.append((w, p + diff if i > self.current_idx else p))
        self.occurrences = new_occurrences
        if self.current_idx >= len(self.occurrences):
            self.current_idx = max(0, len(self.occurrences) - 1)
        self._update_list()
        if self.occurrences:
            self._goto_current()
        else:
            get_app().invalidate()

    def _next(self):
        if not self.occurrences:
            return
        self.current_idx = (self.current_idx + 1) % len(self.occurrences)
        self._update_list()
        self._goto_current()

    async def _add_to_dict_async(self, word):
        try:
            await _aspell_run(
                ("-a", f"--lang={self.state.spell_lang or 'en_US'}"),
                f"*{word}\n#\n")
        except SpellCheckError as exc:
            show_notification(self.state, f"Not added to dictionary: {exc}")
        word_lower = word.lower()
        self.occurrences = [(w, p) for w, p in self.occurrences
                            if w.lower() != word_lower]
        if self.current_idx >= len(self.occurrences):
            self.current_idx = max(0, len(self.occurrences) - 1)
        self._update_list()
        if self.occurrences:
            self._goto_current()
        else:
            get_app().invalidate()

    def _close(self):
        self.state.show_spell_panel = False
        try:
            get_app().layout.focus(self.editor_area)
        except ValueError:
            pass
        get_app().invalidate()

    def is_focused(self):
        return get_app().layout.current_window is self._list.window

    def __pt_container__(self):
        return self.container


# ════════════════════════════════════════════════════════════════════════
#  Application
# ════════════════════════════════════════════════════════════════════════


_FRONTMATTER_PROPS = ["title", "subtitle", "author", "instructor", "course", "date", "spacing", "style"]

# ── Style ────────────────────────────────────────────────────────────────

APP_STYLE = {
    "":                       "#e0e0e0 bg:#2a2a2a",
    "title":                  "#e0e0e0",
    "status":                 "#777777 bg:#333333",
    "hint":                   "#777777 bg:#2a2a2a",
    "hint.sep":               "#4a4a4a",
    "accent":                 "#e0af68",
    "input":                  "bg:#333333 #e0e0e0",
    "editor":                 "",
    "select-list":            "",
    "select-list.selected":   "#2a2a2a bg:#e0af68",
    "select-list.empty":      "#777777",
    "preview":                "#999999",
    "keybindings-panel":      "bg:#2a2a2a",
    "find-panel":             "bg:#2a2a2a",
    "form-label":             "#999999",
    "dialog":                 "#e0e0e0 bg:#2a2a2a",
    "dialog.body":            "#e0e0e0 bg:#2a2a2a",
    "dialog text-area":       "#e0e0e0 bg:#333333",
    "dialog frame.label":     "#e0e0e0 bold",
    "dialog shadow":          "bg:#4a4a4a",
    "button":                 "#e0e0e0 bg:#444444",
    "button.focused":         "#e0e0e0 bg:#777777",
    "label":                  "#e0e0e0",
    "md.heading-marker":      "#4a4a4a",
    "md.heading":             "bold #e0af68",
    "md.list-marker":         "italic #4a4a4a",
    "md.quote-marker":        "italic #4a4a4a",
    "md.wikilink":            "#7aa2f7",
    "md.frontmatter":         "#4a4a4a",
    "md.bold":                "bold",
    "md.italic":              "italic",
    "md.code":                "#a0a0a0",
    "md.footnote":            "#ed712e",
    "md.link":                "#7aa2f7",
    "spell-error":            "bold #ff9999",
    "find-match":             "bold #e0af68",
}

_LIGHT_STYLE = {
    # Paper and ink, not sepia. The previous palette put every secondary
    # element between 1.9:1 and 3.2:1 against its own background -- hints,
    # status bar, list markers and the empty-list notice were all below
    # what is legible, which is what made the scheme look muddy rather
    # than light. Everything here that is meant to be read clears 4.5:1;
    # the syntax markers sit at ~3.5:1 on purpose, since they are
    # decoration to look past, not text to read.
    "":                       "#26241f bg:#faf8f3",
    "title":                  "#26241f",
    "status":                 "#5c574e bg:#ece8df",
    "hint":                   "#6b665c bg:#faf8f3",
    "hint.sep":               "#b0a999",
    "accent":                 "#8a4f0f",
    "input":                  "bg:#ece8df #26241f",
    "editor":                 "",
    "select-list":            "",
    "select-list.selected":   "#faf8f3 bg:#8a4f0f",
    "select-list.empty":      "#6b665c",
    "preview":                "#5c574e",
    "keybindings-panel":      "bg:#faf8f3",
    "find-panel":             "bg:#faf8f3",
    "form-label":             "#5c574e",
    "dialog":                 "#26241f bg:#faf8f3",
    "dialog.body":            "#26241f bg:#faf8f3",
    "dialog text-area":       "#26241f bg:#ece8df",
    "dialog frame.label":     "#26241f bold",
    "dialog shadow":          "bg:#c3bdae",
    "button":                 "#26241f bg:#e2ddd0",
    "button.focused":         "#faf8f3 bg:#5c574e",
    "label":                  "#26241f",
    "md.heading-marker":      "#b0a999",
    "md.heading":             "bold #8a4f0f",
    "md.list-marker":         "italic #8c8577",
    "md.quote-marker":        "italic #8c8577",
    "md.wikilink":            "#1f52a0",
    "md.frontmatter":         "#8c8577",
    "md.bold":                "bold",
    "md.italic":              "italic",
    "md.code":                "#5f5a4e",
    "md.footnote":            "#b8501a",
    "md.link":                "#1f52a0",
    "spell-error":            "bold #b0271a",
    "find-match":             "bold #8a4f0f",
}

_GREEN_STYLE = {
    "":                       "#16c60c bg:#070c07",
    "title":                  "#16c60c",
    "status":                 "#0e8a0e bg:#0d140d",
    "hint":                   "#0e8a0e bg:#070c07",
    "hint.sep":               "#094d09",
    "accent":                 "#2fe02f",
    "input":                  "bg:#0d140d #16c60c",
    "editor":                 "",
    "select-list":            "",
    "select-list.selected":   "#070c07 bg:#2fe02f",
    "select-list.empty":      "#0e8a0e",
    "preview":                "#10a010",
    "keybindings-panel":      "bg:#070c07",
    "find-panel":             "bg:#070c07",
    "form-label":             "#10a010",
    "dialog":                 "#16c60c bg:#070c07",
    "dialog.body":            "#16c60c bg:#070c07",
    "dialog text-area":       "#16c60c bg:#0d140d",
    "dialog frame.label":     "#16c60c bold",
    "dialog shadow":          "bg:#0d330d",
    "button":                 "#16c60c bg:#0d330d",
    "button.focused":         "#070c07 bg:#16c60c",
    "label":                  "#16c60c",
    "md.heading-marker":      "#094d09",
    "md.heading":             "bold #2fe02f",
    "md.list-marker":         "italic #0d6e0d",
    "md.quote-marker":        "italic #0d6e0d",
    "md.wikilink":            "underline #2fe02f",
    "md.frontmatter":         "#0d6e0d",
    "md.bold":                "bold #2fe02f",
    "md.italic":              "italic",
    "md.code":                "#10a010",
    "md.footnote":            "#0d6e0d",
    "md.link":                "underline #2fe02f",
    "spell-error":            "bold reverse",
    "find-match":             "bold reverse",
}

_AMBER_STYLE = {
    "":                       "#ffb000 bg:#0f0a02",
    "title":                  "#ffb000",
    "status":                 "#9c6d08 bg:#1a1305",
    "hint":                   "#9c6d08 bg:#0f0a02",
    "hint.sep":               "#5c3f05",
    "accent":                 "#ffd75e",
    "input":                  "bg:#1a1305 #ffb000",
    "editor":                 "",
    "select-list":            "",
    "select-list.selected":   "#0f0a02 bg:#ffd75e",
    "select-list.empty":      "#9c6d08",
    "preview":                "#c28a10",
    "keybindings-panel":      "bg:#0f0a02",
    "find-panel":             "bg:#0f0a02",
    "form-label":             "#c28a10",
    "dialog":                 "#ffb000 bg:#0f0a02",
    "dialog.body":            "#ffb000 bg:#0f0a02",
    "dialog text-area":       "#ffb000 bg:#1a1305",
    "dialog frame.label":     "#ffb000 bold",
    "dialog shadow":          "bg:#3d2c08",
    "button":                 "#ffb000 bg:#3d2c08",
    "button.focused":         "#0f0a02 bg:#ffb000",
    "label":                  "#ffb000",
    "md.heading-marker":      "#5c3f05",
    "md.heading":             "bold #ffd75e",
    "md.list-marker":         "italic #8a6207",
    "md.quote-marker":        "italic #8a6207",
    "md.wikilink":            "underline #ffd75e",
    "md.frontmatter":         "#8a6207",
    "md.bold":                "bold #ffd75e",
    "md.italic":              "italic",
    "md.code":                "#c28a10",
    "md.footnote":            "#8a6207",
    "md.link":                "underline #ffd75e",
    "spell-error":            "bold reverse",
    "find-match":             "bold reverse",
}

COLOR_SCHEMES = {
    "dark": APP_STYLE,
    "light": _LIGHT_STYLE,
    "green": _GREEN_STYLE,
    "amber": _AMBER_STYLE,
}


def create_app(storage):
    """Build and return the prompt_toolkit Application."""
    state = AppState(storage)

    cfg = _load_config()
    state.pinned_paths = set(cfg.get("pinned", []))
    state.show_folders = bool(cfg.get("show_folders", False))
    scheme = cfg.get("color_scheme", "dark")
    state.color_scheme = scheme if scheme in COLOR_SCHEMES else "dark"
    state.style = PtStyle.from_dict(COLOR_SCHEMES[state.color_scheme])
    _emit_terminal_colors(state.color_scheme)
    try:
        state.editor_width = int(cfg.get("editor_width", 0) or 0)
    except (TypeError, ValueError):
        state.editor_width = 0
    state.show_preview = bool(cfg.get("show_preview", True))
    try:
        state.autosave_secs = int(cfg.get("autosave_secs", 30))
    except (TypeError, ValueError):
        state.autosave_secs = 30
    state.spell_lang = str(cfg.get("spell_lang", "") or "")
    state.pdf_engine = _initial_pdf_engine(cfg)

    # Load .bib cache on startup
    state.bib_entries, state.bib_path, state.bib_mtime, state.bib_error = (
        _load_bib_entries(storage.vault_dir))

    def _refresh_bib_cache():
        """Re-parse .bib if file mtime changed."""
        if state.bib_path and state.bib_path.exists():
            try:
                cur_mtime = state.bib_path.stat().st_mtime
                if cur_mtime != state.bib_mtime:
                    state.bib_entries, state.bib_path, state.bib_mtime, state.bib_error = (
                        _load_bib_entries(storage.vault_dir))
            except OSError:
                pass
        else:
            state.bib_entries, state.bib_path, state.bib_mtime, state.bib_error = (
                _load_bib_entries(storage.vault_dir))

    # ── Journal screen widgets ────────────────────────────────────────

    entry_search = TextArea(
        multiline=False, prompt=" Search: ", height=1,
        style="class:input",
    )
    entry_list = SelectableList()
    export_list = SelectableList()

    export_search = TextArea(
        multiline=False, prompt=" Search: ", height=1,
        style="class:input",
    )

    # Below this terminal width (in columns) the browser/exports screens
    # switch to a narrow, Manuscripts-style layout: a single full-width
    # list with no preview pane, a breadcrumb top bar, and the action
    # hints moved to a footer. (Terminals report size in columns, not
    # pixels.) shutil.get_terminal_size is the app's existing responsive
    # signal -- see the editor margins below.
    _NARROW_COLS = 120

    def _is_narrow():
        return shutil.get_terminal_size().columns < _NARROW_COLS

    def _get_title_hints():
        return [("class:title bold", " Folio")]

    def _get_shutdown_hint():
        now = time.monotonic()
        if now - state.quit_pending < 2.0:
            return [("class:accent bold",
                     f" ({_key('^q')}) press again to quit ")]
        if _is_desktop():
            return []
        return [("class:hint", " (^s) shut down ")]

    # Action-hint segments shared by the wide top bar (right-aligned,
    # with the shutdown hint appended) and the narrow footer bar
    # (left-aligned, no shutdown hint).
    def _browser_action_hints():
        S = ("class:hint.sep", "  ·  ")
        return [
            ("class:hint", " (/) search  (e) exports  (o) options"), S,
            ("class:hint", "(c) copy  (d) delete  (n) new  (p) pin  (r) rename"),
        ]

    def _exports_action_hints():
        S = ("class:hint.sep", "  ·  ")
        actions = ("(↵) open  (⇧↵) reveal  (d) delete" if _is_desktop()
                   else "(↵) print  (s) share  (d) delete")
        return [
            ("class:hint", " (/) search  (j) folio"), S,
            ("class:hint", actions),
        ]

    def _get_right_hints():
        hints = _browser_action_hints()
        # The separator belongs to the shutdown hint, not to the bar. With
        # nothing after it -- as in the wrapper, where shutting the machine
        # down is not on offer -- a trailing divider just dangles.
        tail = _get_shutdown_hint()
        if tail:
            hints.append(("class:hint.sep", "  ·  "))
            hints.extend(tail)
        else:
            # The shutdown hint carried a trailing space that kept the bar
            # off the right edge. Without it the last word sits flush
            # against the window, which looks like a clipped line rather
            # than the end of a list.
            hints.append(("class:hint", " "))
        return hints

    title_hints_window = VSplit([
        Window(content=FormattedTextControl(_get_title_hints), height=1),
        Window(content=FormattedTextControl(_get_right_hints), height=1, align=WindowAlign.RIGHT),
    ])

    def _get_exports_title():
        return [("class:title bold", " Exports")]

    def _get_exports_right_hints():
        hints = _exports_action_hints()
        # The separator belongs to the shutdown hint, not to the bar. With
        # nothing after it -- as in the wrapper, where shutting the machine
        # down is not on offer -- a trailing divider just dangles.
        tail = _get_shutdown_hint()
        if tail:
            hints.append(("class:hint.sep", "  ·  "))
            hints.extend(tail)
        else:
            # The shutdown hint carried a trailing space that kept the bar
            # off the right edge. Without it the last word sits flush
            # against the window, which looks like a clipped line rather
            # than the end of a list.
            hints.append(("class:hint", " "))
        return hints

    exports_title_window = VSplit([
        Window(content=FormattedTextControl(_get_exports_title), height=1),
        Window(content=FormattedTextControl(_get_exports_right_hints), height=1, align=WindowAlign.RIGHT),
    ])

    # ── Narrow (Manuscripts-style) browser/exports chrome ────────────

    def _get_narrow_title():
        return [("class:title bold", " Folio")]

    def _get_narrow_exports_title():
        return [("class:title bold", " Exports")]

    # Narrow top-right hints. Each view puts its mode-switch up top
    # alongside refresh/shutdown: the browser shows (e) exports, the
    # exports view shows (j) journal. (The wide view keeps its crowded top
    # bar unchanged to avoid overflow; ^r still works there.)
    # Separator width scales with the display: tight (" · ") on narrow
    # screens to fit more in the top bar, roomy ("  ·  ") otherwise.
    def _sep():
        tight = shutil.get_terminal_size().columns < _NARROW_COLS
        return ("class:hint.sep", " · " if tight else "  ·  ")

    # Narrow top-right hints. Tight separators plus the plain title (no
    # "· journal" echo) keep refresh + shutdown on the bar without
    # overflowing a small panel.
    def _get_narrow_browser_right_hints():
        hints = [("class:hint", "(e) exports"), _sep(),
                 ("class:hint", "(o) options"), _sep(),
                 ("class:hint", "(^r) refresh")]
        tail = _get_shutdown_hint()
        if tail:
            hints.append(_sep())
            hints.extend(tail)
        else:
            hints.append(("class:hint", " "))
        return hints

    def _get_narrow_exports_right_hints():
        hints = [("class:hint", "(j) folio"), _sep(),
                 ("class:hint", "(^r) refresh")]
        tail = _get_shutdown_hint()
        if tail:
            hints.append(_sep())
            hints.extend(tail)
        else:
            hints.append(("class:hint", " "))
        return hints

    # Narrow footers: per-item actions only. They drop the mode-switch
    # hint (now in the top bar); the wide top bars still show it via the
    # shared _browser_action_hints / _exports_action_hints.
    def _browser_footer_hints_narrow():
        return [
            ("class:hint", " (/) search"), _sep(),
            ("class:hint", "(c) copy  (d) delete  (n) new  (p) pin  (r) rename"),
        ]

    def _exports_footer_hints_narrow():
        return [
            ("class:hint", " (/) search"), _sep(),
            ("class:hint", "(↵) print  (s) share  (d) delete"),
        ]

    narrow_title_window = VSplit([
        Window(content=FormattedTextControl(_get_narrow_title), height=1),
        Window(content=FormattedTextControl(_get_narrow_browser_right_hints), height=1,
               align=WindowAlign.RIGHT),
    ])

    narrow_exports_title_window = VSplit([
        Window(content=FormattedTextControl(_get_narrow_exports_title), height=1),
        Window(content=FormattedTextControl(_get_narrow_exports_right_hints), height=1,
               align=WindowAlign.RIGHT),
    ])

    browser_footer_window = Window(
        content=FormattedTextControl(_browser_footer_hints_narrow),
        height=1, style="class:hint")
    exports_footer_window = Window(
        content=FormattedTextControl(_exports_footer_hints_narrow),
        height=1, style="class:hint")

    _preview_cache = {"path": None, "content": ""}
    preview_buffer = Buffer(name="preview_buffer", read_only=True)
    preview_window = Window(
        BufferControl(
            buffer=preview_buffer,
            input_processors=[WordWrapProcessor()],
            focusable=False,
            # The same lexer the editor uses, so a preview looks like what
            # opening the entry will show. The pane's own dim style still
            # applies to body text -- it is a preview, not the document --
            # while headings, emphasis and markers keep their colours.
            lexer=MarkdownLexer(),
        ),
        wrap_lines=True,
        style="class:preview",
        width=D(weight=1),
    )

    def update_preview():
        if not entry_list.items:
            preview_buffer.set_document(Document("", 0), bypass_readonly=True)
            return
        idx = entry_list.selected_index
        if idx >= len(entry_list.items):
            preview_buffer.set_document(Document("", 0), bypass_readonly=True)
            return
        path_str = entry_list.items[idx][0]
        if path_str == "__empty__":
            preview_buffer.set_document(Document("", 0), bypass_readonly=True)
            return
        if _preview_cache["path"] != path_str:
            try:
                text = Path(path_str).read_text(encoding="utf-8")
            except OSError:
                text = ""
            # Strip YAML front matter
            if text.startswith("---\n"):
                end = text.find("\n---\n", 4)
                if end != -1:
                    text = text[end + 5:].lstrip("\n")
            _preview_cache["path"] = path_str
            _preview_cache["content"] = text
        preview_buffer.set_document(
            Document(_preview_cache["content"], 0), bypass_readonly=True)

    entry_list.on_navigate = update_preview

    def _render_entries(query=""):
        # Render the list from the cached state.entries -- no disk scan.
        # (state.entries is kept mtime-sorted so an updated note re-sorts.)
        _preview_cache["path"] = None
        state.entries.sort(key=lambda e: e.modified, reverse=True)
        filtered = fuzzy_filter_entries(state.entries, query)
        if not state.entries:
            entry_list.set_items([
                ("__empty__", "No entries yet \u2014 press n to create one.")])
        elif not filtered:
            entry_list.set_items([("__empty__", "No matching entries.")])
        else:
            pinned = [e for e in filtered if e.name in state.pinned_paths]
            unpinned = [e for e in filtered if e.name not in state.pinned_paths]
            filtered = pinned + unpinned
            items = []
            for e in filtered:
                try:
                    mod = datetime.fromtimestamp(e.modified).strftime(
                        "%Y-%m-%d %H:%M")
                except (ValueError, TypeError, OSError):
                    mod = ""
                pin = "* " if e.name in state.pinned_paths else "  "
                # Display-only: with folders hidden, show just the note
                # name. Everything keys off the full path, so pin/rename/
                # delete/open are unaffected.
                name_part = e.name if state.show_folders else Path(e.name).name
                items.append((str(e.path), f"{pin}{name_part}", mod))
            entry_list.set_items(items)

    def refresh_entries(query=""):
        # Full rescan of the vault from disk (the expensive rglob+stat),
        # then render. Used on startup, file ops, the background watcher,
        # and ^r -- but NOT on every return from the editor.
        state.entries = state.storage.list_entries()
        _render_entries(query)

    def refresh_exports(query=""):
        files = state.storage.list_export_paths()
        files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        state.export_paths = files
        filtered = files
        if query:
            q = query.lower()
            filtered = [f for f in files if q in f.name.lower()]
        if not files:
            # Show where we're scanning so an empty list reveals which
            # vault the app is using (exports go to <vault>/pdf and /docx).
            try:
                where = "~/" + str(state.storage.vault_dir.relative_to(Path.home()))
            except ValueError:
                where = str(state.storage.vault_dir)
            export_list.set_items(
                [("__empty__", f"No exports yet — looking in {where}/pdf and /docx")])
        elif not filtered:
            export_list.set_items([("__empty__", "No matching exports.")])
        else:
            items = []
            for f in filtered:
                try:
                    mod = datetime.fromtimestamp(f.stat().st_mtime).strftime(
                        "%Y-%m-%d %H:%M")
                except (ValueError, OSError):
                    mod = ""
                items.append((str(f), f"  {f.name}", mod + " "))
            export_list.set_items(items)

    def _on_search_changed(buf):
        # Filter the cached entries on each keystroke -- no disk rescan.
        _render_entries(buf.text)
        update_preview()
    entry_search.buffer.on_text_changed += _on_search_changed

    def _on_export_search_changed(buf):
        refresh_exports(buf.text)
    export_search.buffer.on_text_changed += _on_export_search_changed

    refresh_entries()
    update_preview()

    def open_entry(path_str):
        if path_str == "__empty__":
            return
        path = Path(path_str)
        # Find the entry by path
        entry = None
        for e in state.entries:
            if str(e.path) == path_str:
                entry = e
                break
        if not entry:
            # Try to construct from path
            if path.exists():
                try:
                    rel = path.relative_to(storage.vault_dir).with_suffix("")
                    name = str(rel)
                except ValueError:
                    name = path.stem
                entry = Entry(path=path, name=name,
                              modified=path.stat().st_mtime)
            else:
                return
        try:
            content = state.storage.read_entry(entry)
        except (OSError, UnicodeDecodeError) as exc:
            show_notification(
                state, f"Could not open {entry.name}: "
                + (exc.strerror or str(exc) if isinstance(exc, OSError)
                   else "not UTF-8 text"), duration=6.0)
            return
        state.current_entry = entry
        state.editor_dirty = False
        # The note as found, before any editing: this is what catches a
        # change made in Obsidian or synced from another device, and it
        # is the version to go back to if this session goes wrong.
        state.storage.snapshot(entry, content)
        try:
            state.editor_disk_mtime = entry.path.stat().st_mtime
        except OSError:
            state.editor_disk_mtime = 0.0
        state.save_overwrite_pending = 0.0
        state.autosave_conflict_notified = False
        # Calculate cursor position (below YAML front matter)
        cursor_pos = 0
        if content.startswith("---\n"):
            end = content.find("\n---\n", 4)
            if end != -1:
                cursor_pos = end + 5
                # Skip trailing blank lines after front matter
                while cursor_pos < len(content) and content[cursor_pos] == "\n":
                    cursor_pos += 1
        # reset() loads content and clears the undo/redo stack so
        # undo in a newly-opened document can't bleed into prior documents.
        editor_area.buffer.reset(document=Document(content, cursor_pos))
        state.screen = "editor"
        get_app().layout.focus(editor_area.window)
        if state.auto_save_task:
            state.auto_save_task.cancel()
        state.auto_save_task = asyncio.ensure_future(auto_save_loop())
        get_app().invalidate()

    entry_list.on_select = open_entry

    async def _print_export(path, printers):
        # Ask which printer, then print. .pdf prints directly; .docx is
        # first converted to PDF via LibreOffice (lp/CUPS can't render
        # docx). lp is awaited so any temp PDF is safe to delete only
        # after the job has been spooled.
        dlg = PrinterPickerDialog(printers, path)
        printer = await show_dialog_as_float(state, dlg)
        if not printer:
            return
        loop = asyncio.get_running_loop()
        to_print = path
        tmp_dir = None
        try:
            if path.suffix.lower() == ".docx":
                lo = detect_libreoffice()
                if not lo:
                    show_notification(
                        state, "Install LibreOffice to print .docx files.")
                    return
                show_notification(
                    state, "Preparing document for printing…", duration=_PROGRESS_SHOWN)
                tmp_dir = tempfile.mkdtemp(prefix="folio_print_")
                lo_profile = Path(tmp_dir) / "loprofile"
                lo_args = [
                    lo, f"-env:UserInstallation=file://{lo_profile}",
                    "--headless", "--norestore", "--convert-to", "pdf",
                    "--outdir", tmp_dir, str(path),
                ]
                r = await loop.run_in_executor(
                    None, lambda: subprocess.run(
                        lo_args, capture_output=True, text=True, timeout=120))
                to_print = Path(tmp_dir) / f"{path.stem}.pdf"
                if r.returncode != 0 or not to_print.exists():
                    show_notification(
                        state, "Print failed: could not convert .docx to PDF.")
                    return
            show_notification(state, f"Printing on {printer}…", duration=_PROGRESS_SHOWN)
            r = await loop.run_in_executor(
                None, lambda: subprocess.run(
                    ["lp", "-d", printer, "-o", "sides=two-sided-long-edge",
                     str(to_print)],
                    capture_output=True, text=True, timeout=30))
            if r.returncode != 0:
                err = (r.stderr or r.stdout or "").strip().splitlines()
                msg = err[-1][:60] if err else "lp error"
                show_notification(state, f"Print failed: {msg}")
                return
            show_notification(state, f"Sent to {printer}.")
        finally:
            if tmp_dir:
                shutil.rmtree(tmp_dir, ignore_errors=True)

    def open_export(path_str):
        if path_str == "__empty__":
            return
        path = Path(path_str)
        if _is_desktop():
            # On a laptop the useful thing is the document, not a print
            # queue: hand it to whatever opens PDFs there. Printing is
            # still available from that application, which is where
            # someone would look for it anyway.
            if _open_externally(path):
                show_notification(state, f"Opened {path.name}.")
            else:
                show_notification(state, f"Could not open {path.name}.")
            return
        printers = _detect_printers()
        if not printers:
            # The exports screen is print-only on the deck; do NOT fall
            # back to a GUI opener (that just launches LibreOffice on a
            # writerdeck).
            show_notification(
                state, "No printer found. Configure one in CUPS to print.")
            return
        asyncio.ensure_future(_print_export(path, printers))

    export_list.on_select = open_export

    # Notification line for the journal/exports screens (the editor has
    # its own status bar). Hidden unless there is a message to show, so it
    # surfaces things like print results that would otherwise be invisible
    # here. Reused across all four layouts -- only one is active at a time.
    def _sharing_on_exports():
        return state.showing_exports and _filebrowser_running()

    def _journal_status_text():
        if state.notification:
            return [("class:status", f" {state.notification}")]
        if _sharing_on_exports():
            return [("class:accent",
                     f" File browser: {state.share_url} — press s to stop")]
        if state.update_available:
            return [("class:accent",
                     " Update available — press ^u to install & restart")]
        return []

    journal_status_window = ConditionalContainer(
        Window(
            FormattedTextControl(_journal_status_text),
            height=1, style="class:status"),
        filter=Condition(
            lambda: bool(state.notification) or _sharing_on_exports()
            or state.update_available),
    )

    journal_view = HSplit([
        title_hints_window,
        Window(height=1, char="─", style="class:hint"),
        VSplit([
            HSplit([entry_list], width=D(weight=1)),
            Window(width=1, style="class:hint"),
            Window(width=1, char="\u2502", style="class:hint"),
            Window(width=1, style="class:hint"),
            preview_window,
        ]),
        Window(height=1, char="─", style="class:hint"),
        entry_search,
        journal_status_window,
    ])

    # Wide layout without the preview pane (Options: "Preview pane: off").
    journal_view_nopreview = HSplit([
        title_hints_window,
        Window(height=1, char="─", style="class:hint"),
        entry_list,
        Window(height=1, char="─", style="class:hint"),
        entry_search,
        journal_status_window,
    ])

    exports_view = HSplit([
        exports_title_window,
        Window(height=1, char="─", style="class:hint"),
        export_list,
        Window(height=1, char="─", style="class:hint"),
        export_search,
        journal_status_window,
    ])

    # Narrow variants reuse the same widget instances (entry_list,
    # entry_search, export_list, export_search) -- only one of the
    # wide/narrow trees is ever returned per render, so sharing the
    # Window objects is safe and keeps focus/key handling unchanged.
    journal_view_narrow = HSplit([
        narrow_title_window,
        Window(height=1, char="─", style="class:hint"),
        entry_list,
        Window(height=1, char="─", style="class:hint"),
        entry_search,
        browser_footer_window,
        journal_status_window,
    ])

    exports_view_narrow = HSplit([
        narrow_exports_title_window,
        Window(height=1, char="─", style="class:hint"),
        export_list,
        Window(height=1, char="─", style="class:hint"),
        export_search,
        exports_footer_window,
        journal_status_window,
    ])

    def get_journal_screen():
        narrow = _is_narrow()
        if state.showing_exports:
            return exports_view_narrow if narrow else exports_view
        if narrow:
            return journal_view_narrow
        return journal_view if state.show_preview else journal_view_nopreview

    journal_screen = DynamicContainer(get_journal_screen)

    # ── Editor screen widgets ────────────────────────────────────────

    editor_area = TextArea(
        text="",
        multiline=True,
        wrap_lines=True,
        scrollbar=False,
        style="class:editor",
        focus_on_click=True,
        lexer=MarkdownLexer(),
        input_processors=[WordWrapProcessor(), ActiveHighlightProcessor(state)],
    )
    editor_area.buffer.on_text_changed += lambda buf: setattr(state, 'editor_dirty', True)

    # ── Clipboard (Ctrl+C / Ctrl+V) on editor control ────────────
    _editor_cb_kb = KeyBindings()

    def _clipboard_store(text):
        # The in-app register is the source of truth: instant and
        # infallible, so cut/copy never block or fail. The system
        # clipboard (wl-copy/xclip -- slow to spawn and flaky under
        # cage on the deck) is synced best-effort in the background.
        state.internal_clipboard = text
        state.system_clip_synced = False

        async def _push():
            loop = asyncio.get_running_loop()
            ok = await loop.run_in_executor(None, _clipboard_copy, text)
            if ok:
                state.system_clip_synced = True
            # Quiet on failure: paste falls back to the in-app register.

        asyncio.ensure_future(_push())

    @_editor_cb_kb.add("c-v")
    def _paste(event):
        # Prefer the in-app register when we know the system clipboard
        # doesn't hold our latest copy (background push didn't land).
        if not state.system_clip_synced and state.internal_clipboard:
            event.current_buffer.insert_text(state.internal_clipboard)
            return
        text = _clipboard_paste()
        if not text:
            text = state.internal_clipboard
        if text:
            event.current_buffer.insert_text(text)

    @_editor_cb_kb.add("c-c", eager=True)
    def _copy(event):
        buf = event.current_buffer
        if buf.selection_state:
            start = buf.selection_state.original_cursor_position
            end = buf.cursor_position
            if start > end:
                start, end = end, start
            selected = buf.text[start:end]
            if selected:
                _clipboard_store(selected)
                show_notification(state, "Copied.")
            buf.exit_selection()

    @_editor_cb_kb.add("c-a")
    def _select_all(event):
        buf = event.current_buffer
        buf.cursor_position = 0
        buf.start_selection()
        buf.cursor_position = len(buf.text)

    # eager: c-x and c-c are prefixes of built-in emacs sequences
    # (c-x c-e, c-c c-c, ...), so without eager a lone press sits in the
    # key processor for the full 1s timeout before dispatching.
    @_editor_cb_kb.add("c-x", eager=True)
    def _cut(event):
        buf = event.current_buffer
        if buf.selection_state:
            start = buf.selection_state.original_cursor_position
            end = buf.cursor_position
            if start > end:
                start, end = end, start
            selected = buf.text[start:end]
            buf.exit_selection()
            if selected:
                # Deleting is always safe: the text is in the in-app
                # register (and undo exists), so the cut no longer waits
                # on -- or fails with -- the system clipboard.
                _clipboard_store(selected)
                new_text = buf.text[:start] + buf.text[end:]
                buf.set_document(Document(new_text, start), bypass_readonly=True)
                show_notification(state, "Cut.")

    @_editor_cb_kb.add("backspace")
    def _backspace(event):
        buf = event.current_buffer
        if buf.selection_state:
            start = buf.selection_state.original_cursor_position
            end = buf.cursor_position
            if start > end:
                start, end = end, start
            buf.exit_selection()
            buf.set_document(Document(buf.text[:start] + buf.text[end:], start),
                             bypass_readonly=True)
        else:
            buf.delete_before_cursor()

    @_editor_cb_kb.add("c-u")
    def _ctrl_u(event):
        pass  # Disable unix-line-discard

    @_editor_cb_kb.add("c-m")
    def _ctrl_m(event):
        event.current_buffer.newline()  # Explicit newline

    # ── Shift+arrow: start/extend selection ──────────────────────────

    @_editor_cb_kb.add("s-up")
    def _sel_up(event):
        buf = event.current_buffer
        if not buf.selection_state:
            buf.start_selection()
        # Move by VISUAL line (word-wrap aware), like the plain arrows --
        # cursor_up() moves by logical line and would leap a whole
        # wrapped paragraph. (_visual_cursor_up is defined later in this
        # scope; closures resolve it at call time.)
        _visual_cursor_up()

    @_editor_cb_kb.add("s-down")
    def _sel_down(event):
        buf = event.current_buffer
        if not buf.selection_state:
            buf.start_selection()
        _visual_cursor_down()

    @_editor_cb_kb.add("s-left")
    def _sel_left(event):
        buf = event.current_buffer
        if not buf.selection_state:
            buf.start_selection()
        buf.cursor_left()

    @_editor_cb_kb.add("s-right")
    def _sel_right(event):
        buf = event.current_buffer
        if not buf.selection_state:
            buf.start_selection()
        buf.cursor_right()

    editor_area.control.key_bindings = _editor_cb_kb

    # Word/paragraph counts are whole-document scans; don't redo them on
    # every render while typing. Cache on the Document identity (each edit
    # creates a new Document), recompute at most every 0.5s mid-burst, and
    # schedule a one-shot invalidate so the accurate count appears right
    # after typing stops.
    _count_cache = {"doc": None, "mode": None, "value": 0,
                    "at": 0.0, "pending": False}

    def _counted(mode):
        doc = editor_area.buffer.document
        c = _count_cache
        if c["doc"] is doc and c["mode"] == mode:
            return c["value"]
        now = time.monotonic()
        if c["mode"] != mode or now - c["at"] >= 0.5:
            c["value"] = (_word_count(doc.text) if mode == 0
                          else _para_count(doc.text))
            c["doc"], c["mode"], c["at"] = doc, mode, now
            return c["value"]
        if not c["pending"]:
            c["pending"] = True

            async def _refresh():
                await asyncio.sleep(0.6)
                c["pending"] = False
                get_app().invalidate()

            asyncio.ensure_future(_refresh())
        return c["value"]

    def get_status_text():
        if state.notification:
            return [("class:status", f" {state.notification}")]
        if state.current_entry:
            if state.show_word_count == 0:
                words = _counted(0)
                return [("class:status",
                         f" {state.current_entry.name}  {words} words")]
            elif state.show_word_count == 1:
                paras = _counted(1)
                return [("class:status",
                         f" {state.current_entry.name}  {paras} \u00b6")]
            else:
                return [("class:status",
                         f" {state.current_entry.name}")]
        return [("class:status", "")]

    def get_guide_hint():
        return [("class:hint", f" ({_key('^g')}) guide ")]

    status_bar = VSplit([
        Window(FormattedTextControl(get_status_text), height=1, style="class:status"),
        Window(FormattedTextControl(get_guide_hint), height=1,
               align=WindowAlign.RIGHT, style="class:status", dont_extend_width=True),
    ])

    _KB_ALL = _keys([
        ("esc", "Folio"), ("^p", "Commands"), ("^q", "Quit"), ("^s", "Save"),
        ("^b", "Bold"), ("^i", "Italic"), ("^n", "Footnote"), ("^r", "Cite"),
        ("^f", "Find/Replace"), ("^o", "Outline"), ("^z", "Undo"),
        ("^y", "Redo"),
    ])
    _KB_SECTIONS = [
        _keys([("esc", "Folio"),
               ("^p", "Commands"), ("^q", "Quit"), ("^s", "Save")]),
        _keys([("^b", "Bold"), ("^i", "Italic"), ("^n", "Footnote"),
               ("^r", "Cite"), ("^f", "Find/Replace")]),
        _keys([("^o", "Outline"), ("^z", "Undo"), ("^y", "Redo")]),
    ]
    # Keep descriptions <= 15 chars so each line ( 5 for the key + 2
    # spaces + desc) fits the narrow 22-column guide panel without being
    # clipped at the screen edge.
    # Shut down halts the machine and F12 shells out to grim, a Wayland
    # screenshot tool. Neither belongs in a window on someone's laptop.
    _KB_EXTRAS = _keys([
        ("^up", "Go to top"), ("^dn", "Go to bottom"),
    ] + ([
        ("⌘←→", "Line start/end"), ("⇧⌘", "+arrow: select"),
    ] if _mod() == "⌘" else []) + [
        ("^w", "Word/¶/off"),
        ("↵", "Continue list"),
        ("^g", "Keybindings"),
    ] + ([] if _is_desktop() else [
        ("^s", "Shut down"), ("F12", "Screenshot"),
    ]))

    def get_keybindings_text():
        cols = shutil.get_terminal_size().columns
        if cols >= 100:
            mid = (len(_KB_ALL) + 1) // 2
            left, right = _KB_ALL[:mid], _KB_ALL[mid:]
            result = []
            for i in range(max(len(left), len(right))):
                if i < len(left):
                    k, d = left[i]
                    result.append(("class:accent bold", f" {k:>4}"))
                    result.append(("", f"  {d:<12}"))
                else:
                    result.append(("", " " * 18))
                if i < len(right):
                    k, d = right[i]
                    result.append(("class:accent bold", f"  {k:>4}"))
                    result.append(("", f"  {d}"))
                result.append(("", "\n"))
        else:
            result = []
            for i, section in enumerate(_KB_SECTIONS):
                if i > 0:
                    result.append(("", "\n"))
                for key, desc in section:
                    result.append(("class:accent bold", f" {key:>4}"))
                    result.append(("", f"  {desc}\n"))
        result.append(("", "\n"))
        for key, desc in _KB_EXTRAS:
            result.append(("class:accent bold", f" {key:>4}"))
            result.append(("", f"  {desc}\n"))
        return result

    def _keybindings_panel_width():
        return 40 if shutil.get_terminal_size().columns >= 100 else 22

    # The editor body is a DynamicContainer, so this runs every render.
    # Cache the built container and only rebuild when a side panel toggles
    # (find/spell/keybindings) -- during normal typing the structure is
    # unchanged, so we avoid per-render container allocation and an extra
    # width division. (Widths are still divided per render on whatever
    # container we return, so a cached tree renders correctly at any size.)
    _editor_body_cache = {"sig": None, "container": None}
    _editor_with_margin = VSplit([Window(width=1), editor_area])

    def get_editor_body():
        sig = (
            state.show_spell_panel, id(state.spell_panel) if state.show_spell_panel else 0,
            state.show_find_panel, id(state.find_panel) if state.show_find_panel else 0,
            state.show_keybindings,
            _keybindings_panel_width() if state.show_keybindings else 0,
            state.editor_width,
        )
        if _editor_body_cache["sig"] == sig:
            return _editor_body_cache["container"]
        parts = []
        if state.show_spell_panel and state.spell_panel:
            parts.append(state.spell_panel)
            parts.append(Window(width=1, char="\u2502", style="class:hint"))
        if state.show_find_panel and state.find_panel:
            parts.append(state.find_panel)
            parts.append(Window(width=1, char="\u2502", style="class:hint"))
        if state.editor_width:
            # Centered measure column: flexible spacers either side of a
            # capped editor. Wrap and visual navigation read the rendered
            # width (render_info), so they adapt automatically.
            parts.append(VSplit([
                Window(),
                HSplit([editor_area],
                       width=D(preferred=state.editor_width,
                               max=state.editor_width)),
                Window(),
            ]))
        else:
            parts.append(_editor_with_margin)
        if state.show_keybindings:
            parts.append(Window(width=1, char="\u2502", style="class:hint"))
            parts.append(Window(
                FormattedTextControl(get_keybindings_text),
                width=_keybindings_panel_width(),
                style="class:keybindings-panel",
            ))
        # No side panels -> skip the redundant outer VSplit wrapper.
        container = parts[0] if len(parts) == 1 else VSplit(parts)
        _editor_body_cache["sig"] = sig
        _editor_body_cache["container"] = container
        return container

    editor_screen = HSplit([
        DynamicContainer(get_editor_body),
        status_bar,
    ])

    # ── Screen switcher ──────────────────────────────────────────────

    def get_current_screen():
        if state.screen == "editor":
            return editor_screen
        return journal_screen

    root = FloatContainer(
        content=DynamicContainer(get_current_screen),
        floats=[],
    )
    state.root_container = root

    # ── Auto-save ────────────────────────────────────────────────────

    async def auto_save_loop():
        while state.screen == "editor":
            await asyncio.sleep(state.autosave_secs or 30)
            if not state.autosave_secs:
                continue  # timer off; manual saves unaffected
            if state.editor_dirty and state.current_entry:
                if _disk_changed():
                    # Don't silently overwrite an external change; leave
                    # the buffer dirty and tell the user once.
                    if not state.autosave_conflict_notified:
                        state.autosave_conflict_notified = True
                        show_notification(
                            state, "Auto-save paused: file changed on disk"
                            " — ^s to overwrite.")
                    continue
                content = editor_area.text
                state.editor_dirty = False
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(
                    None, state.storage.save_entry, state.current_entry, content)
                try:
                    state.editor_disk_mtime = (
                        state.current_entry.path.stat().st_mtime)
                except OSError:
                    pass

    # ── Background vault watcher ─────────────────────────────────────
    # Syncthing (or any external process) can add, remove, or rewrite
    # files in the vault while Journal sits idle on the list screen --
    # e.g. right after boot, when Syncthing is still pulling in the
    # background. Poll the vault on a timer and refresh the visible list
    # only when its on-disk signature actually changes, so the list is
    # never stuck showing a stale snapshot.

    _watch_sig = {"md": None, "exports": None}

    def _vault_signature(paths):
        # Cheap fingerprint of a set of files: path + mtime + size.
        # Changes whenever a file is added, removed, or rewritten.
        sig = []
        for p in paths:
            try:
                st = p.stat()
            except OSError:
                continue
            sig.append((str(p), st.st_mtime_ns, st.st_size))
        sig.sort()
        return tuple(sig)

    def _md_signature():
        try:
            return state.storage.md_signature()
        except OSError:
            return None

    def _exports_signature():
        return _vault_signature(state.storage.list_export_paths())

    def _refresh_preserving_selection(widget, do_refresh, query):
        # Keep the cursor on the same file across a background refresh,
        # even though the list re-sorts by modified-time and an incoming
        # file may jump to the top.
        prev_id = None
        if widget.items and widget.selected_index < len(widget.items):
            prev_id = widget.items[widget.selected_index][0]
        do_refresh(query)
        if prev_id is not None:
            for i, item in enumerate(widget.items):
                if item[0] == prev_id:
                    widget.selected_index = i
                    break

    async def vault_watch_loop():
        # Prime signatures so the first tick doesn't trigger a redundant
        # refresh (the initial list is already built at startup).
        _watch_sig["md"] = _md_signature()
        _watch_sig["exports"] = _exports_signature()
        loop = asyncio.get_running_loop()
        # The boot-time update check owns the first run; this stamp makes
        # always-on decks re-check daily instead of only at boot.
        last_update_check = time.monotonic()
        while True:
            await asyncio.sleep(30)
            if (not state.update_available
                    and time.monotonic() - last_update_check
                    >= _UPDATE_RECHECK_SECS):
                last_update_check = time.monotonic()
                asyncio.ensure_future(update_check_once())
            # Only touch the list while it's the active screen; never
            # disturb the editor buffer or fight with an open dialog.
            if state.screen != "journal":
                continue
            changed = False
            try:
                if state.showing_exports:
                    cur = await loop.run_in_executor(None, _exports_signature)
                    if cur != _watch_sig["exports"]:
                        _watch_sig["exports"] = cur
                        _refresh_preserving_selection(
                            export_list, refresh_exports, export_search.text)
                        changed = True
                else:
                    cur = await loop.run_in_executor(None, _md_signature)
                    if cur is not None and cur != _watch_sig["md"]:
                        _watch_sig["md"] = cur
                        _refresh_preserving_selection(
                            entry_list, refresh_entries, entry_search.text)
                        update_preview()
                        changed = True
            except OSError:
                continue
            if changed:
                get_app().invalidate()

    state.vault_watch_task = None

    # ── Self-update check (once, on boot) ────────────────────────────
    async def update_check_once():
        # Only meaningful for a git checkout. Runs git fetch + counts how
        # many commits the upstream is ahead, off the UI thread and with
        # timeouts so it never blocks startup or hangs when offline.
        # Returns the commits-behind count, or None when the check could
        # not run (not a git checkout, disabled, fetch failed/offline) so
        # the manual ^u path can report honestly. Background callers
        # ignore the return value.
        if not (_APP_DIR / ".git").is_dir():
            return None
        if _env("NO_UPDATE_CHECK"):
            return None
        loop = asyncio.get_running_loop()

        def _count_behind():
            status = _release_status(_APP_DIR)
            return None if status is None else status[1]

        n = await loop.run_in_executor(None, _count_behind)
        if n and n > 0:
            state.update_available = True
            state.update_count = n
            get_app().invalidate()
        return n

    # ── Export pipeline ──────────────────────────────────────────────

    async def run_export(export_format):
        entry = state.current_entry
        if not entry:
            return
        # Export to a flat file named only for the note itself, dropping
        # any subfolder path (entry.name may be "folder/sub/note"). This
        # keeps exports in the flat pdf/ and docx/ dirs the browser scans.
        safe_name = entry.path.stem or "export"
        content = editor_area.text
        loop = asyncio.get_running_loop()

        yaml = parse_yaml_frontmatter(content)
        pandoc = detect_pandoc()
        if not pandoc:
            show_notification(state, "Pandoc not found. Install pandoc for export.")
            return

        # PDF has two engines; docx only ever goes through pandoc. Both
        # land at the same export_dir, so only the middle of the pipeline
        # differs.
        engine = (_pdf_engine(yaml, state.pdf_engine)
                  if export_format == "pdf" else "libreoffice")
        export_dir = (state.storage.pdf_dir if export_format == "pdf"
                      else state.storage.docx_dir)

        typst = libreoffice = ref_doc = template = None
        if engine == "typst":
            typst = detect_typst()
            if not typst:
                show_notification(state, "typst not found for PDF export.")
                return
            template = _TEMPLATES_DIR / _template_name(yaml)
            if not template.is_file():
                show_notification(
                    state, f"Missing export template: {template.name}")
                return
        else:
            # pandoc's docx writer needs the reference doc for styling,
            # whether the docx is the deliverable or just LibreOffice's input.
            ref_doc = resolve_reference_doc(yaml)
            if not ref_doc:
                show_notification(state, "No reference .docx found in refs/ directory.")
                return
            if export_format == "pdf":
                libreoffice = detect_libreoffice()
                if not libreoffice:
                    show_notification(state, "LibreOffice not found for PDF export.")
                    return

        def _fmt_dest(p):
            # Show where the export landed so it's findable. Prefer a
            # ~-relative path (shorter, recognizable); fall back to absolute.
            try:
                return "~/" + str(p.relative_to(Path.home()))
            except ValueError:
                return str(p)

        def _exported(path):
            show_notification(state, f"Exported: {_fmt_dest(path)}")
            # On a laptop the export is usually wanted straight away --
            # to read over, or to upload -- so offer to open it or show
            # where it went. Scheduled rather than awaited: the export's
            # own cleanup runs first, and the dialog then waits on the
            # student without holding the export open.
            if _is_desktop():
                asyncio.ensure_future(_offer_to_open(path))

        def _describe_returncode(code):
            """Say what a negative exit code means.

            A killed process reports -N for signal N, with nothing on
            stderr to explain itself. -9 is SIGKILL, and on a 512MB
            writerdeck running pandoc against a large bibliography that
            is almost always the OOM killer rather than anything wrong
            with the note.
            """
            if code is None or code >= 0:
                return str(code)
            sig = -code
            name = {9: "SIGKILL", 15: "SIGTERM", 6: "SIGABRT",
                    11: "SIGSEGV"}.get(sig, f"signal {sig}")
            hint = (" -- killed from outside the app, most often the "
                    "system running out of memory" if sig == 9 else "")
            return f"{code} ({name}){hint}"

        def _log_export_error(stage, cmd, result):
            # The on-screen notification is fleeting and truncated on a
            # writerdeck, so write the full command, exit code, and output
            # somewhere durable.
            #
            # It goes in a hidden folder in the vault, not the config dir:
            # on a writerdeck the vault is the only thing readable without
            # dropping to a shell, and a failed export is exactly when you
            # cannot afford that. Hidden keeps it out of the way -- and
            # iter_md_paths already skips dot-directories, so it never
            # shows up in the browser. Returns a vault-relative path.
            try:
                log_dir = state.storage.vault_dir / ".folio"
                log_dir.mkdir(parents=True, exist_ok=True)
                log = log_dir / "export-error.log"
                log.write_text(
                    f"Journal export failed\n"
                    f"stage:   {stage}\n"
                    f"format:  {export_format}\n"
                    f"note:    {safe_name}\n"
                    f"command:\n  {' '.join(str(c) for c in cmd)}\n"
                    f"returncode: {_describe_returncode(result.returncode)}\n"
                    f"--- stdout ---\n{result.stdout or ''}\n"
                    f"--- stderr ---\n{result.stderr or ''}\n",
                    encoding="utf-8")
                # Vault-relative: short enough for a truncated notification
                # and it says where to look, which a bare filename does not
                # now that the log sits in a hidden folder.
                return str(log.relative_to(state.storage.vault_dir))
            except OSError:
                return None

        # The export target dir must be writable. It can be read-only on
        # some setups (e.g. Syncthing-managed folders) -- LibreOffice/pandoc
        # then fail with an I/O access-denied error. Repair it, or report
        # clearly rather than failing deep in a subprocess.
        if not _ensure_writable(export_dir):
            show_notification(
                state, f"Export folder not writable: {_fmt_dest(export_dir)}")
            return

        tmp_dir = tempfile.mkdtemp(prefix="folio_export_")
        md_path = Path(tmp_dir) / "source.md"
        lua_path = Path(tmp_dir) / "filter.lua"
        docx_path = export_dir / f"{safe_name}.docx" if export_format == "docx" else Path(tmp_dir) / f"{safe_name}.docx"
        pdf_path = export_dir / f"{safe_name}.pdf"

        try:
            # Always name the encoding. Python's text default is the
            # locale codepage until 3.15, which on Windows means cp1252,
            # and pandoc reads UTF-8 no matter what we wrote. That fails
            # twice over: curly quotes and em dashes encode fine as cp1252
            # and so arrive at pandoc as different characters, silently;
            # anything outside those 256 -- Greek, CJK, an arrow -- cannot
            # be written at all and takes the whole export down.
            await loop.run_in_executor(
                None, lambda: md_path.write_text(_wrap_bibliography(content), encoding="utf-8"))

            if engine == "typst":
                # pandoc is the markdown parser only: it emits Typst markup
                # for the body, and the template does all the formatting.
                # No --citeproc -- without it pandoc emits native @citekey
                # references, which Typst's own bibliography engine renders.
                # Resolve the bibliography first: it decides how pandoc is
                # invoked. With a .bib, pandoc emits native Typst citations
                # for Typst's own bibliography engine to resolve. Without
                # one, pandoc's citations extension must be turned off so
                # @keys stay literal text -- otherwise Typst aborts the
                # whole compile on an unresolvable label, where the docx
                # chain simply prints the @key.
                bib_src = (_resolve_bib_path(yaml, state.storage.vault_dir)
                           if "bibliography" in yaml else None)
                # A note that asks for a bibliography and does not get
                # one must not export anyway. Without --citeproc pandoc
                # emits bare #cite() calls, Typst rejects them with "the
                # document does not contain a bibliography", and that
                # message names neither the missing file nor the reason
                # -- after however long the export took to get there.
                if "bibliography" in yaml and not bib_src:
                    show_notification(
                        state, "bibliography: not found — "
                        + str(yaml.get("bibliography", ""))[-46:])
                    return

                csl_src = _resolve_csl_path(yaml, state.storage.vault_dir)

                # Hand pandoc the body only. The template gets its metadata
                # from Journal's own parse, so pandoc has no need of the
                # frontmatter -- and feeding it the block only exposes the
                # export to pandoc's strict YAML parser, which rejects the
                # unquoted colons that academic titles are full of.
                body_md = Path(tmp_dir) / "body.md"
                await loop.run_in_executor(
                    None, lambda: body_md.write_text(
                        _wrap_bibliography(_strip_frontmatter(content)),
                        encoding="utf-8"))

                body_path = Path(tmp_dir) / "body.typ"
                # Announced before the preparation, not after it. Reading
                # and filtering an 800-entry library takes a second on a
                # writerdeck, and a UI that goes quiet first looks frozen
                # rather than busy.
                show_notification(
                    state,
                    "Exporting… (1/2) Running pandoc"
                    + (" — bibliography, this can take a few minutes"
                       if bib_src else ""),
                    duration=_PROGRESS_SHOWN)
                pandoc_args = [pandoc, str(body_md)]
                # Assigned before the branch, not inside it. The retry
                # below reads this unconditionally, so leaving it to the
                # citing arm made every export *without* a bibliography
                # die on an unbound local -- which is most of them.
                rts = []
                if bib_src:
                    # citeproc renders the citations and the reference
                    # list, exactly as it does for docx. Typst's own
                    # bibliography() cannot do this job: under a note
                    # style it turns each citation into a new footnote,
                    # and notes here put citations inside footnotes
                    # already (^[Again, @key]). Footnotes do not nest, so
                    # the citation vanished and left an empty note.
                    bib_use = await loop.run_in_executor(
                        None, lambda: _narrow_bib(bib_src, content, tmp_dir))
                    rts = list(_PANDOC_RTS)
                    pandoc_args[1:1] = rts
                    pandoc_args += ["--citeproc", f"--bibliography={bib_use}"]
                    if csl_src:
                        pandoc_args.append(f"--csl={csl_src}")
                else:
                    pandoc_args += ["--from", "markdown-citations"]
                # typst-citations, not typst: the Typst writer supports
                # citations natively, and when a writer does, pandoc emits
                # its native form -- #cite(<key>) -- instead of the text
                # citeproc rendered. Typst then refuses the document with
                # "the document does not contain a bibliography", because
                # #cite() needs a #bibliography() the template does not
                # have and must not have (Typst's own engine turns each
                # citation into a new footnote, which is what 76e1ee6
                # moved away from).
                #
                # Disabling the extension makes the writer emit citeproc's
                # output as ordinary text. Harmless where the writer
                # already did that -- byte-identical on pandoc 3.10 -- and
                # the fix on builds that do not, such as the 3.1.11.1 a
                # writerdeck gets from Debian.
                pandoc_args += ["--to", "typst-citations", "-o", str(body_path)]
                result = await loop.run_in_executor(
                    None, lambda: subprocess.run(
                        pandoc_args, capture_output=True, text=True,
                        timeout=(_PANDOC_CITE_TIMEOUT if bib_src
                                 else _PANDOC_TIMEOUT)))
                if rts and _rts_rejected(result):
                    for f in rts:
                        pandoc_args.remove(f)
                    result = await loop.run_in_executor(
                        None, lambda: subprocess.run(
                            pandoc_args, capture_output=True, text=True,
                            timeout=(_PANDOC_CITE_TIMEOUT if bib_src
                                     else _PANDOC_TIMEOUT)))
                if result.returncode != 0 or not body_path.exists():
                    err = (result.stderr or result.stdout or "").strip()
                    tail = err.splitlines()[-1][:70] if err else "no output file produced"
                    log = _log_export_error("pandoc", pandoc_args, result)
                    suffix = f" (see {log})" if log else ""
                    if result.returncode == -9:
                        tail = "pandoc was killed (out of memory?)"
                    show_notification(state, f"Export failed (pandoc): {tail}{suffix}")
                    return

                # Assemble a self-contained Typst project in the temp dir so
                # typst's default root confinement is satisfied without
                # granting it access to the vault.
                def _assemble():
                    shutil.copy(template, Path(tmp_dir) / "folio.typ")
                    (Path(tmp_dir) / "main.typ").write_text(
                        _typst_wrapper(yaml, "body.typ"), encoding="utf-8")

                await loop.run_in_executor(None, _assemble)
                # --font-path, so the bundled faces are found whether or
                # not the machine has any fonts of its own. Without it a
                # minimal writerdeck misses every family the template asks
                # for and typst quietly substitutes its own default.
                typst_args = [typst, "compile", "--root", tmp_dir]
                typst_args += await loop.run_in_executor(
                    None, _typst_font_args, typst)
                typst_args += [str(Path(tmp_dir) / "main.typ"), str(pdf_path)]
                show_notification(
                    state, "Exporting… (2/2) Rendering PDF", duration=_PROGRESS_SHOWN)
                result = await loop.run_in_executor(
                    None, lambda: subprocess.run(
                        typst_args, capture_output=True, text=True,
                        timeout=(_RENDER_CITE_TIMEOUT if bib_src
                                 else _RENDER_TIMEOUT)))
                if result.returncode != 0 or not pdf_path.exists():
                    err = (result.stderr or result.stdout or "").strip()
                    tail = (err.splitlines()[-1][:70] if err
                            else "typst ran but produced no PDF")
                    log = _log_export_error("typst", typst_args, result)
                    suffix = f" (see {log})" if log else ""
                    show_notification(state, f"Export failed (typst): {tail}{suffix}")
                    return
                _exported(pdf_path)
                return

            lua_code = _generate_lua_filter(yaml)
            # Same reason as source.md: the filter interpolates title and
            # author straight from the note's frontmatter, so one accented
            # name is enough to fail on a cp1252 default.
            await loop.run_in_executor(
                None, lambda: lua_path.write_text(lua_code, encoding="utf-8"))

            pandoc_args = [
                pandoc, str(md_path), "--standalone",
                f"--reference-doc={ref_doc}", f"--lua-filter={lua_path}",
            ]
            if "bibliography" in yaml and not _resolve_bib_path(
                    yaml, state.storage.vault_dir):
                # Same reasoning as the Typst path; here the citation
                # degrades to a literal [@key] in the finished document
                # rather than failing, which is quieter and worse.
                show_notification(
                    state, "bibliography: not found — "
                    + str(yaml.get("bibliography", ""))[-46:])
                return
            if "bibliography" in yaml:
                pandoc_args.append("--citeproc")
                # Resolve bibliography: and csl: ourselves and pass them
                # explicitly, because pandoc resolves the frontmatter's
                # own values relative to the working directory -- not the
                # vault, and not the note. A path that is right on one
                # machine is wrong on the other, and a relative one is
                # usually wrong on both, which is why exporting used to
                # mean editing the frontmatter first. Command-line options
                # outrank metadata, so this wins without touching the note.
                bib_src = _resolve_bib_path(yaml, state.storage.vault_dir)
                if bib_src:
                    rts = list(_PANDOC_RTS)
                    pandoc_args[1:1] = rts
                    bib_use = await loop.run_in_executor(
                        None, lambda: _narrow_bib(bib_src, content, tmp_dir))
                    pandoc_args.append(f"--bibliography={bib_use}")
                csl_src = _resolve_csl_path(yaml, state.storage.vault_dir)
                if csl_src:
                    pandoc_args.append(f"--csl={csl_src}")
            pandoc_args.extend(["-o", str(docx_path)])

            steps = "1/3" if export_format == "pdf" else "1/2"
            cite = "--citeproc" in pandoc_args
            tmo = _PANDOC_CITE_TIMEOUT if cite else _PANDOC_TIMEOUT
            result = await loop.run_in_executor(
                None, lambda: subprocess.run(
                    pandoc_args, capture_output=True, text=True, timeout=tmo))
            if cite and _rts_rejected(result):
                for f in _PANDOC_RTS:
                    if f in pandoc_args:
                        pandoc_args.remove(f)
                result = await loop.run_in_executor(
                    None, lambda: subprocess.run(
                        pandoc_args, capture_output=True, text=True,
                        timeout=tmo))
            # Trust the output file, not just the exit code: a tool can
            # exit 0 yet write nothing. Surface the real error so silent
            # failures on minimal devices become visible.
            if result.returncode != 0 or not docx_path.exists():
                err = (result.stderr or result.stdout or "").strip()
                tail = err.splitlines()[-1][:70] if err else "no output file produced"
                log = _log_export_error("pandoc", pandoc_args, result)
                suffix = f" (see {log})" if log else ""
                show_notification(state, f"Export failed (pandoc): {tail}{suffix}")
                return

            steps = "2/3" if export_format == "pdf" else "2/2"
            show_notification(state, f"Exporting\u2026 ({steps}) Post-processing", duration=_PROGRESS_SHOWN)
            try:
                await loop.run_in_executor(
                    None, lambda: _postprocess_docx(str(docx_path), yaml))
            except Exception:
                pass

            if export_format == "docx":
                _exported(docx_path)
                return

            show_notification(state, "Exporting\u2026 (3/3) Converting to PDF", duration=_PROGRESS_SHOWN)
            # Give LibreOffice a private, writable profile under the temp
            # dir. Headless soffice commonly exits 0 while producing no
            # output when its default user profile is missing or locked
            # (typical on minimal/writerdeck Linux) -- a dedicated profile
            # avoids that. Longer timeout for slow hardware (Pi cold start).
            lo_profile = Path(tmp_dir) / "loprofile"
            lo_args = [
                libreoffice,
                f"-env:UserInstallation=file://{lo_profile}",
                "--headless", "--norestore", "--convert-to", "pdf",
                "--outdir", str(export_dir), str(docx_path),
            ]
            result = await loop.run_in_executor(
                None, lambda: subprocess.run(
                    lo_args, capture_output=True, text=True,
                    timeout=(_RENDER_CITE_TIMEOUT if "bibliography" in yaml
                             else _RENDER_TIMEOUT)))
            if result.returncode != 0 or not pdf_path.exists():
                err = (result.stderr or result.stdout or "").strip()
                tail = (err.splitlines()[-1][:70] if err
                        else "LibreOffice ran but produced no PDF")
                log = _log_export_error("libreoffice", lo_args, result)
                suffix = f" (see {log})" if log else ""
                show_notification(state, f"Export failed (LibreOffice): {tail}{suffix}")
                return
            _exported(pdf_path)

        except subprocess.TimeoutExpired:
            show_notification(state, "Export failed: timed out")
        except Exception as exc:
            show_notification(state, f"Export failed: {str(exc)[:80]}")
        finally:
            # Clean up temp dir
            try:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            except OSError:
                pass

    async def _offer_to_open(path):
        choice = await show_dialog_as_float(state, AfterExportDialog(path))
        if choice == "open":
            if not _open_externally(path):
                show_notification(state, f"Could not open {Path(path).name}.")
        elif choice == "reveal":
            if not _reveal_in_file_manager(path):
                show_notification(state, f"Could not show {Path(path).name}.")

    # ── Editor actions ───────────────────────────────────────────────

    def _disk_changed():
        # True when the open note's file was modified on disk (e.g. a
        # Syncthing pull) since we read it. A missing file is NOT a
        # conflict -- saving simply recreates it.
        entry = state.current_entry
        if not entry:
            return False
        try:
            cur = entry.path.stat().st_mtime
        except OSError:
            return False
        return abs(cur - state.editor_disk_mtime) > 1e-6

    def do_save(notify=True, force=False):
        if not state.current_entry:
            return False
        if not force and _disk_changed():
            # Don't clobber an external change with a stale buffer.
            state.save_overwrite_pending = time.monotonic()
            show_notification(
                state, "File changed on disk — press ^s again to overwrite.")
            return False
        content = editor_area.text
        state.storage.save_entry(state.current_entry, content)
        try:
            state.editor_disk_mtime = state.current_entry.path.stat().st_mtime
        except OSError:
            state.editor_disk_mtime = 0.0
        state.editor_dirty = False
        state.autosave_conflict_notified = False
        if notify:
            show_notification(state, "Saved.")
        return True

    def return_to_journal():
        conflict_msg = None
        if state.current_entry and _disk_changed():
            # Never force-overwrite and never drop the buffer on the way
            # out: park it in a sibling conflict copy. The on-disk file
            # keeps the external (synced) content.
            base = state.current_entry.path.stem
            conflict_name = f"{base} (conflict)"
            counter = 2
            while (state.storage.vault_dir / f"{conflict_name}.md").exists():
                conflict_name = f"{base} (conflict {counter})"
                counter += 1
            (state.storage.vault_dir / f"{conflict_name}.md").write_text(
                editor_area.text, encoding="utf-8")
            conflict_msg = f"Sync conflict — saved as '{conflict_name}'."
        else:
            do_save(notify=False)
            # Saves snapshot at most every few minutes; leaving always
            # records, so each session's last text is in the history.
            if state.current_entry:
                state.storage.snapshot(state.current_entry, editor_area.text)
        edited = state.current_entry
        # Clear any lingering editor notification (e.g. the "press esc
        # again" prompt) so it doesn't carry onto the journal status line.
        state.notification = ""
        if state.notification_task:
            state.notification_task.cancel()
            state.notification_task = None
        if conflict_msg:
            # Shown on the journal status line (after the clear above, so
            # it isn't wiped with the stale editor notifications).
            show_notification(state, conflict_msg, duration=6.0)
        if state.auto_save_task:
            state.auto_save_task.cancel()
            state.auto_save_task = None
        if state.show_find_panel and state.find_panel:
            state.last_find_query = state.find_panel.search_buf.text
        state.show_find_panel = False
        state.show_spell_panel = False
        state.screen = "journal"
        state.current_entry = None
        state.showing_exports = False
        # Returning is hot path: avoid a full vault rescan. Just refresh
        # the edited note's mtime in the cached list (so it re-sorts to
        # the top) and re-render. External/Syncthing changes are picked up
        # by the 30s background watcher or a manual ^r. Fall back to a full
        # scan only if the note isn't in the cache (e.g. a brand-new file).
        updated = False
        if edited is not None and conflict_msg is None:
            for e in state.entries:
                if e.path == edited.path:
                    try:
                        e.modified = e.path.stat().st_mtime
                    except OSError:
                        pass
                    updated = True
                    break
        if updated:
            _render_entries()
        else:
            # Full rescan: either the note wasn't cached, or a conflict
            # copy was just written and must appear in the list.
            refresh_entries()
        update_preview()
        get_app().layout.focus(entry_list.window)
        get_app().invalidate()

    def _word_at_cursor(buf):
        """Return (start, end) of the word at cursor, or None."""
        text = buf.text
        pos = buf.cursor_position
        if not text:
            return None
        def is_word(c):
            return c.isalnum() or c in ("'", "\u2019")
        at = is_word(text[pos]) if pos < len(text) else False
        before = is_word(text[pos - 1]) if pos > 0 else False
        if not at and not before:
            return None
        start = pos
        while start > 0 and is_word(text[start - 1]):
            start -= 1
        if at:
            end = pos
            while end < len(text) and is_word(text[end]):
                end += 1
        else:
            end = pos
        return (start, end) if start < end else None

    def do_bold():
        buf = editor_area.buffer
        if buf.selection_state:
            start = buf.selection_state.original_cursor_position
            end = buf.cursor_position
            if start > end:
                start, end = end, start
            selected = buf.text[start:end]
            new_text = buf.text[:start] + f"**{selected}**" + buf.text[end:]
            buf.set_document(Document(new_text, start + len(selected) + 4), bypass_readonly=True)
            return
        word = _word_at_cursor(buf)
        if word:
            ws, we = word
            text = buf.text
            # Toggle: remove bold if already wrapped
            if ws >= 2 and we + 2 <= len(text) and text[ws-2:ws] == "**" and text[we:we+2] == "**":
                new_text = text[:ws-2] + text[ws:we] + text[we+2:]
                buf.set_document(Document(new_text, ws - 2), bypass_readonly=True)
            else:
                new_text = text[:ws] + f"**{text[ws:we]}**" + text[we:]
                buf.set_document(Document(new_text, we + 4), bypass_readonly=True)
        else:
            pos = buf.cursor_position
            new_text = buf.text[:pos] + "****" + buf.text[pos:]
            buf.set_document(Document(new_text, pos + 2), bypass_readonly=True)

    def do_italic():
        buf = editor_area.buffer
        if buf.selection_state:
            start = buf.selection_state.original_cursor_position
            end = buf.cursor_position
            if start > end:
                start, end = end, start
            selected = buf.text[start:end]
            new_text = buf.text[:start] + f"*{selected}*" + buf.text[end:]
            buf.set_document(Document(new_text, start + len(selected) + 2), bypass_readonly=True)
            return
        word = _word_at_cursor(buf)
        if word:
            ws, we = word
            text = buf.text
            # Toggle: remove italic if wrapped in single * (but not **)
            before_ok = ws >= 1 and text[ws-1] == "*" and (ws < 2 or text[ws-2] != "*")
            after_ok = we < len(text) and text[we] == "*" and (we + 1 >= len(text) or text[we+1] != "*")
            if before_ok and after_ok:
                new_text = text[:ws-1] + text[ws:we] + text[we+1:]
                buf.set_document(Document(new_text, ws - 1), bypass_readonly=True)
            else:
                new_text = text[:ws] + f"*{text[ws:we]}*" + text[we:]
                buf.set_document(Document(new_text, we + 2), bypass_readonly=True)
        else:
            pos = buf.cursor_position
            new_text = buf.text[:pos] + "**" + buf.text[pos:]
            buf.set_document(Document(new_text, pos + 1), bypass_readonly=True)

    def do_footnote():
        buf = editor_area.buffer
        pos = buf.cursor_position
        new_text = buf.text[:pos] + "^[]" + buf.text[pos:]
        buf.set_document(Document(new_text, pos + 2), bypass_readonly=True)

    def do_insert_frontmatter():
        text = editor_area.text
        m = re.match(r"^---\n(.*?)\n---", text, re.DOTALL)
        if m:
            existing = set()
            for line in m.group(1).split("\n"):
                idx = line.find(":")
                if idx > 0:
                    existing.add(line[:idx].strip())
            missing = [p for p in _FRONTMATTER_PROPS if p not in existing]
            if not missing:
                show_notification(state, "All frontmatter properties already present.")
                return
            new_lines = "\n".join(f"{p}: " for p in missing)
            end_pos = m.end(1)
            new_text = text[:end_pos] + "\n" + new_lines + text[end_pos:]
        else:
            block = "\n".join(f"{p}: " for p in _FRONTMATTER_PROPS)
            new_text = f"---\n{block}\n---\n" + text
        editor_area.buffer.set_document(Document(new_text, 0), bypass_readonly=True)
        show_notification(state, "Frontmatter inserted.")

    async def cmd_version_history():
        entry = state.current_entry
        if not entry:
            return
        current = editor_area.text
        versions = []
        if state.storage.history is not None:
            try:
                versions = state.storage.history.versions(entry.path, current)
            except (OSError, ValueError):
                versions = []
        chosen = await show_dialog_as_float(
            state, VersionHistoryDialog(versions, current))
        if chosen is None:
            return
        action, when, text = chosen
        if action == "copy":
            # Beside the original, named for the version's time. The
            # open note is left exactly as it is.
            local = when.astimezone()
            stamp = (f"{local.day} {local.strftime('%b')} "
                     f"{local.hour % 12 or 12}.{local.minute:02d} "
                     f"{'AM' if local.hour < 12 else 'PM'}")
            base = f"{entry.name} (version from {stamp})"
            name, n = base, 2
            while (state.storage.vault_dir / f"{safe_entry_name(name)}.md").exists():
                name, n = f"{base} {n}", n + 1
            try:
                copy = state.storage.create_entry(name)
                state.storage.save_entry(copy, text)
            except OSError as exc:
                show_notification(state, f"Could not save the copy: {exc}")
                return
            show_notification(state, f"Restored as '{copy.name}'.", duration=5.0)
            return
        if text == current:
            return
        # What is being replaced becomes the newest version, so a restore
        # can be walked back from the history as well as with undo.
        state.storage.snapshot(entry, current)
        buf = editor_area.buffer
        buf.save_to_undo_stack()
        buf.set_document(
            Document(text, min(buf.cursor_position, len(text))),
            bypass_readonly=True)
        show_notification(
            state, f"Restored an earlier version — {_key('^z')} to undo.")

    # ── Get commands for palette ─────────────────────────────────────

    def toggle_keybindings():
        state.show_keybindings = not state.show_keybindings
        get_app().invalidate()

    def toggle_exports():
        state.showing_exports = not state.showing_exports
        if state.showing_exports:
            refresh_exports()
            get_app().layout.focus(export_list.window)
        else:
            export_search.text = ""
            # Leaving the exports screen stops the web share: it's only
            # meaningful while you're on that screen, and the status hint
            # advertising the URL disappears with it.
            if _filebrowser_running():
                _stop_filebrowser()
            get_app().layout.focus(entry_list.window)
        get_app().invalidate()

    # ── File Browser web share ───────────────────────────────────────
    def _filebrowser_running():
        proc = state.filebrowser_proc
        # poll() reaps the child once it has exited.
        return proc is not None and proc.poll() is None

    def _start_filebrowser():
        if _filebrowser_running():
            return
        fb = shutil.which("filebrowser")
        if not fb:
            show_notification(state, "filebrowser not installed.")
            return
        cfg_dir = _config_path().parent
        cfg_dir.mkdir(parents=True, exist_ok=True)
        db = cfg_dir / "filebrowser.db"
        try:
            logf = open(cfg_dir / "filebrowser.log", "ab")
            state.filebrowser_proc = subprocess.Popen(
                [fb, "-r", str(state.storage.vault_dir),
                 "-a", "0.0.0.0", "-p", str(FILEBROWSER_PORT),
                 "--noauth", "-d", str(db)],
                stdout=logf, stderr=logf, stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            show_notification(state, f"Could not start filebrowser: {exc}")
            return
        state.share_url = f"http://{_lan_ip()}:{FILEBROWSER_PORT}"
        show_notification(state, f"Sharing vault at {state.share_url}", duration=6)
        get_app().invalidate()

    def _stop_filebrowser(notify=True):
        proc = state.filebrowser_proc
        state.filebrowser_proc = None
        state.share_url = ""
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

            async def _reap():
                loop = asyncio.get_running_loop()
                try:
                    await loop.run_in_executor(None, lambda: proc.wait(5))
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            asyncio.ensure_future(_reap())
        if notify:
            show_notification(state, "Stopped sharing.")
        get_app().invalidate()

    def toggle_filebrowser():
        if _filebrowser_running():
            _stop_filebrowser()
        else:
            _start_filebrowser()

    # ── Key bindings ─────────────────────────────────────────────────

    kb = KeyBindings()

    is_journal = Condition(lambda: state.screen == "journal")
    is_editor = Condition(lambda: state.screen == "editor")
    no_float = Condition(lambda: len(state.root_container.floats) == 0)
    # The editor's text/cursor bindings must fire only when the editor area
    # itself is focused -- not when a find/replace or spell panel (which
    # live inside the editor screen, not as floats) has focus, or they'd
    # steal Enter/arrows from the panel's own input.
    editor_focused = Condition(
        lambda: state.screen == "editor"
        and len(state.root_container.floats) == 0
        and get_app().layout.current_window == editor_area.window)
    find_panel_open = Condition(
        lambda: state.show_find_panel and state.find_panel is not None)
    search_not_focused = Condition(
        lambda: get_app().layout.current_window != entry_search.window
        and get_app().layout.current_window != export_search.window)
    entry_list_focused = is_journal & no_float & search_not_focused

    # -- Global --
    @kb.add("escape", eager=True)
    def _(event):
        if state.root_container.floats:
            # This is what closes a dialog when its list does not have the
            # focus -- after Tab onto a button, or a click on one. It used
            # to read the float's content, which is the drawn container
            # rather than the dialog, so it found nothing to cancel and
            # Escape did nothing at all.
            dialog = getattr(state.root_container.floats[-1], "dialog", None)
            if hasattr(dialog, 'cancel'):
                dialog.cancel()
            elif hasattr(dialog, 'future') and not dialog.future.done():
                dialog.future.set_result(None)
        elif state.screen == "editor":
            if state.show_find_panel and state.find_panel and state.find_panel.is_focused():
                state.last_find_query = state.find_panel.search_buf.text
                state.show_find_panel = False
                event.app.layout.focus(editor_area)
                event.app.invalidate()
                return
            if state.show_spell_panel and state.spell_panel and state.spell_panel.is_focused():
                state.show_spell_panel = False
                event.app.layout.focus(editor_area)
                event.app.invalidate()
                return
            if editor_area.buffer.selection_state:
                editor_area.buffer.exit_selection()
                event.app.invalidate()
                return
            now = time.monotonic()
            if now - state.escape_pending < 2.0:
                state.escape_pending = 0.0
                return_to_journal()
            else:
                state.escape_pending = now
                show_notification(state,
                                  "Press esc again to return to Folio.",
                                  duration=2.0)
        elif state.screen == "journal":
            if state.showing_exports:
                toggle_exports()
            else:
                event.app.layout.focus(entry_search.window)

    @kb.add("c-q")
    def _(event):
        if state.root_container.floats:
            return
        now = time.monotonic()
        if now - state.quit_pending < 2.0:
            event.app.exit()
        else:
            state.quit_pending = now
            show_notification(state, "Press ^q again to quit.", duration=2.0)

    @kb.add("f12")
    def _(event):
        path = take_screenshot()
        if path:
            show_notification(state, f"Screenshot saved: {path.name}")
        else:
            show_notification(state, "Screenshot failed (grim not available).")

    # -- Journal screen --
    @kb.add("n", filter=entry_list_focused)
    def _(event):
        if state.showing_exports:
            return

        async def _do():
            dlg = InputDialog(title="New Entry", label_text="Name:",
                              ok_text="Create")
            name = await show_dialog_as_float(state, dlg)
            if name:
                entry = state.storage.create_entry(name)
                open_entry(str(entry.path))

        asyncio.ensure_future(_do())

    def _selected_entry():
        # Resolve the highlighted entry from the DISPLAY list, which is
        # ordered pinned-first by refresh_entries. Indexing
        # fuzzy_filter_entries() directly would use storage order and act
        # on the wrong file whenever a pin is set.
        idx = entry_list.selected_index
        if idx >= len(entry_list.items):
            return None
        path_str = entry_list.items[idx][0]
        if path_str == "__empty__":
            return None
        return next((e for e in state.entries if str(e.path) == path_str), None)

    @kb.add("r", filter=entry_list_focused)
    def _(event):
        if state.showing_exports:
            return
        entry = _selected_entry()
        if not entry:
            return

        async def _do():
            dlg = InputDialog(title="Rename", label_text="New name:",
                              initial="", ok_text="Rename")
            new_name = await show_dialog_as_float(state, dlg)
            if new_name:
                state.storage.rename_entry(entry, new_name)
                refresh_entries(entry_search.text)
                update_preview()
                show_notification(state, f"Renamed to '{new_name}'.")

        asyncio.ensure_future(_do())

    # Shift+Enter on the exports screen: show the file in the system file
    # manager rather than opening it.
    #
    # Bound to c-] because that is what the wrapper sends for Shift+Enter.
    # A terminal cannot distinguish Enter from Shift+Enter -- both are a
    # carriage return -- so main.ts translates it into something that can
    # be told apart.
    #
    # Escape+Enter was the obvious encoding and does not work: several
    # screens bind Escape with eager=True, so the Escape fires on arrival
    # and the Enter then lands on whatever screen that left behind. c-] is
    # a single keypress with no such competition, and nothing else here
    # binds it.
    @kb.add("c-]", filter=entry_list_focused)
    def _(event):
        if not (state.showing_exports and _is_desktop()):
            return
        idx = export_list.selected_index
        if idx >= len(export_list.items):
            return
        path_str = export_list.items[idx][0]
        if path_str == "__empty__":
            return
        path = Path(path_str)
        if _reveal_in_file_manager(path):
            show_notification(state, f"Revealed {path.name}.")
        else:
            show_notification(state, f"Could not reveal {path.name}.")

    @kb.add("d", filter=entry_list_focused)
    def _(event):
        if state.showing_exports:
            idx = export_list.selected_index
            if idx >= len(export_list.items):
                return
            path = Path(export_list.items[idx][0])

            async def _do():
                dlg = ConfirmDialog(f"Delete '{path.name}'?")
                ok = await show_dialog_as_float(state, dlg)
                if ok:
                    try:
                        path.unlink()
                    except OSError:
                        pass
                    refresh_exports(export_search.text)
                    show_notification(state, "Export deleted.")

            asyncio.ensure_future(_do())
            return
        entry = _selected_entry()
        if not entry:
            return

        async def _do():
            dlg = ConfirmDialog(f"Delete '{entry.name}'?")
            ok = await show_dialog_as_float(state, dlg)
            if ok:
                state.storage.delete_entry(entry)
                refresh_entries(entry_search.text)
                update_preview()
                show_notification(state, "Moved to .trash.")

        asyncio.ensure_future(_do())

    @kb.add("c", filter=entry_list_focused)
    def _(event):
        if state.showing_exports:
            return
        entry = _selected_entry()
        if not entry:
            return
        # Generate copy name: "Name (copy)", "Name (copy 2)", etc.
        base = entry.name
        copy_name = f"{base} (copy)"
        counter = 2
        while (state.storage.vault_dir / f"{copy_name}.md").exists():
            copy_name = f"{base} (copy {counter})"
            counter += 1
        text = entry.path.read_text(encoding="utf-8")
        (state.storage.vault_dir / f"{copy_name}.md").write_text(text, encoding="utf-8")
        refresh_entries(entry_search.text)
        update_preview()
        show_notification(state, f"Copied to '{copy_name}'.")

    @kb.add("p", filter=entry_list_focused)
    def _(event):
        if state.showing_exports:
            return
        entry = _selected_entry()
        if not entry:
            return
        if entry.name in state.pinned_paths:
            state.pinned_paths.discard(entry.name)
            show_notification(state, f"Unpinned '{entry.name}'.")
        else:
            state.pinned_paths.add(entry.name)
            show_notification(state, f"Pinned '{entry.name}'.")
        cfg = _load_config()
        cfg["pinned"] = sorted(state.pinned_paths)
        _save_config(cfg)
        refresh_entries(entry_search.text)
        update_preview()

    @kb.add("e", filter=entry_list_focused)
    def _(event):
        toggle_exports()

    def _options_items():
        font = _get_foot_font_size()
        items = [
            (None, "Appearance"),
            ("scheme", f"Color scheme: {state.color_scheme}"),
        ]
        # Font size is read from and written to foot.ini, the deck's
        # terminal emulator. In the wrapper the terminal is xterm.js and
        # this setting would change nothing at all.
        if not _is_desktop():
            items.append(
                ("font",
                 f"Font size: {font if font is not None else 'default'}"
                 "  (applies on restart)"))
        items += [
            (None, "Folio"),
            ("vault", f"Vault: {state.storage.vault_dir}"),
            ("folders",
             f"Show folder names: {'on' if state.show_folders else 'off'}"),
        ]
        # The preview pane does nothing on a narrow display (list-only
        # layout), so only offer it where it has an effect.
        if not _is_narrow():
            items.append(
                ("preview",
                 f"Preview pane: {'on' if state.show_preview else 'off'}"))
        items += [
            (None, "Editor"),
            ("width", f"Editor width: {state.editor_width or 'off'}"),
            ("autosave",
             "Auto-save: "
             + (f"{state.autosave_secs}s" if state.autosave_secs else "off")),
            ("spell",
             f"Aspell language: {state.spell_lang or 'default'}"),
            (None, "Export"),
            ("pdfengine", f"PDF engine: {state.pdf_engine}"),
        ]
        trash = ("trash", f"Trash ({len(state.storage.list_trash())})")
        if _is_desktop():
            items += [(None, "Storage"), trash]
        else:
            items += [(None, "Device"), ("wifi", "Wi-Fi…"), trash]
        return items

    @kb.add("o", filter=entry_list_focused)
    def _(event):
        if state.showing_exports:
            return

        async def _flow():
            idx = 0
            while True:
                dlg = OptionsDialog(_options_items(), idx)
                choice = await show_dialog_as_float(state, dlg)
                if choice is None:
                    return
                idx = dlg.list.selected_index
                if choice == "folders":
                    state.show_folders = not state.show_folders
                    cfg = _load_config()
                    cfg["show_folders"] = state.show_folders
                    _save_config(cfg)
                    _render_entries(entry_search.text)
                    update_preview()
                elif choice == "preview":
                    state.show_preview = not state.show_preview
                    cfg = _load_config()
                    cfg["show_preview"] = state.show_preview
                    _save_config(cfg)
                    get_app().invalidate()
                elif choice == "width":
                    widths = [0, 60, 80, 90, 100, 120]
                    cur = (widths.index(state.editor_width)
                           if state.editor_width in widths else 0)
                    state.editor_width = widths[(cur + 1) % len(widths)]
                    cfg = _load_config()
                    cfg["editor_width"] = state.editor_width
                    _save_config(cfg)
                    get_app().invalidate()
                elif choice == "autosave":
                    secs = [0, 10, 30, 60, 120]
                    cur = (secs.index(state.autosave_secs)
                           if state.autosave_secs in secs else secs.index(30))
                    state.autosave_secs = secs[(cur + 1) % len(secs)]
                    cfg = _load_config()
                    cfg["autosave_secs"] = state.autosave_secs
                    _save_config(cfg)
                elif choice == "spell":
                    dicts = _aspell_dicts()
                    if not dicts:
                        show_notification(
                            state, "aspell not found — install it for"
                            " spell check.")
                        continue
                    langs = [""] + dicts   # "" = aspell default
                    cur = (langs.index(state.spell_lang)
                           if state.spell_lang in langs else 0)
                    state.spell_lang = langs[(cur + 1) % len(langs)]
                    cfg = _load_config()
                    cfg["spell_lang"] = state.spell_lang
                    _save_config(cfg)
                elif choice == "pdfengine":
                    # Guard like "spell" does: never select an engine whose
                    # binary is missing, or the next export just fails.
                    order = list(PDF_ENGINES)
                    nxt = order[(order.index(state.pdf_engine) + 1) % len(order)]
                    if nxt == "typst" and not detect_typst():
                        show_notification(
                            state, "typst not found — install it to compare"
                            " PDF engines.")
                        continue
                    if nxt == "libreoffice" and not detect_libreoffice():
                        show_notification(
                            state, "LibreOffice not found — install it to"
                            " compare PDF engines.")
                        continue
                    state.pdf_engine = nxt
                    cfg = _load_config()
                    cfg["pdf_engine"] = state.pdf_engine
                    _save_config(cfg)
                elif choice == "scheme":
                    order = list(COLOR_SCHEMES)
                    state.color_scheme = order[
                        (order.index(state.color_scheme) + 1) % len(order)]
                    state.style = PtStyle.from_dict(
                        COLOR_SCHEMES[state.color_scheme])
                    cfg = _load_config()
                    cfg["color_scheme"] = state.color_scheme
                    _save_config(cfg)
                    _emit_terminal_colors(state.color_scheme)
                    get_app().invalidate()
                elif choice == "font":
                    cur = _get_foot_font_size()
                    d = InputDialog(
                        title="Font size",
                        label_text="Terminal font size (points):",
                        initial=str(cur if cur is not None else 13),
                        ok_text="Save")
                    val = await show_dialog_as_float(state, d)
                    if val:
                        try:
                            n = int(val)
                        except ValueError:
                            show_notification(state, "Not a number.")
                            continue
                        if not 6 <= n <= 32:
                            show_notification(
                                state, "Font size must be 6–32.")
                            continue
                        if _set_foot_font_size(n):
                            show_notification(
                                state, "Font size saved — takes effect on"
                                " restart.")
                        else:
                            show_notification(
                                state, "Could not write foot.ini.")
                elif choice == "vault":
                    d = InputDialog(
                        title="Vault root",
                        label_text="Path to vault:",
                        initial=str(state.storage.vault_dir),
                        ok_text="Save")
                    val = await show_dialog_as_float(state, d)
                    if val:
                        p = Path(val).expanduser()
                        if not p.is_dir():
                            show_notification(
                                state, "Not a directory — vault unchanged.")
                            continue
                        if p == state.storage.vault_dir:
                            continue
                        cfg = _load_config()
                        cfg["vault"] = str(p)
                        _save_config(cfg)
                        if _env("VAULT"):
                            show_notification(
                                state, "Saved, but FOLIO_VAULT overrides"
                                " it — unset the env var.")
                            continue
                        # Relaunch through the run.sh loop (exit code 43)
                        # so everything rebinds to the new vault cleanly.
                        event.app.exit(result="restart")
                        return
                elif choice == "trash":
                    tidx = 0
                    while True:
                        files = state.storage.list_trash()
                        tdlg = TrashDialog(files, tidx)
                        action = await show_dialog_as_float(state, tdlg)
                        if action is None:
                            break
                        tidx = tdlg.list.selected_index
                        verb, key = action
                        if verb == "empty":
                            n = len(state.storage.list_trash())
                            ok = await show_dialog_as_float(
                                state,
                                ConfirmDialog(
                                    f"Delete {n} trashed note(s) forever?"))
                            if ok:
                                state.storage.empty_trash()
                                show_notification(state, "Trash emptied.")
                            continue
                        p = Path(key)
                        if verb == "restore":
                            dest = state.storage.restore_trashed(p)
                            refresh_entries(entry_search.text)
                            update_preview()
                            show_notification(
                                state, f"Restored '{dest.stem}'.")
                        else:
                            ok = await show_dialog_as_float(
                                state,
                                ConfirmDialog(
                                    f"Delete '{p.stem}' forever?"))
                            if ok:
                                try:
                                    p.unlink()
                                except OSError:
                                    pass
                elif choice == "wifi":
                    if not _nmcli_available():
                        show_notification(
                            state, "nmcli not found — install"
                            " network-manager for in-app Wi-Fi.")
                        continue
                    widx = 0
                    while True:
                        show_notification(
                            state, "Scanning Wi-Fi…", duration=15)
                        nets = await _wifi_scan()
                        if nets is None:
                            show_notification(state, "Wi-Fi scan failed.")
                            break
                        saved = await _wifi_saved_ssids()
                        wdlg = WifiDialog(nets, widx)
                        action = await show_dialog_as_float(state, wdlg)
                        if action is None:
                            break
                        widx = wdlg.list.selected_index
                        verb, ssid = action
                        if verb == "rescan":
                            continue
                        net = wdlg.net_by_ssid.get(ssid, {})
                        if verb == "forget":
                            ok = await show_dialog_as_float(
                                state, ConfirmDialog(f"Forget '{ssid}'?"))
                            if ok:
                                await _wifi_forget(ssid)
                                show_notification(state, f"Forgot '{ssid}'.")
                            continue
                        # connect
                        pw = None
                        if net.get("secured") and ssid not in saved:
                            d = InputDialog(
                                title=f"Connect to {ssid}",
                                label_text="Password:",
                                ok_text="Connect", password=True)
                            pw = await show_dialog_as_float(state, d)
                            if pw is None:
                                continue
                        show_notification(
                            state, f"Connecting to {ssid}…", duration=30)
                        ok, msg = await _wifi_connect(ssid, pw)
                        show_notification(
                            state,
                            f"Connected to {ssid}." if ok
                            else f"Connect failed: {msg[:50]}")
                        # Exit Options entirely so the result shows on the
                        # journal screen (reopening Wi-Fi would re-scan and
                        # bury it). Re-enter Options to manage more.
                        return

        asyncio.ensure_future(_flow())

    @kb.add("j", filter=entry_list_focused)
    def _(event):
        if state.showing_exports:
            toggle_exports()

    @kb.add("s", filter=entry_list_focused)
    def _(event):
        # Exports screen only: start/stop the File Browser web share.
        if state.showing_exports:
            toggle_filebrowser()

    @kb.add("c-r", filter=is_journal & no_float)
    def _(event):
        # Force an immediate re-scan of the vault, independent of the
        # 30s background watcher. Works whether the list or its search
        # box is focused, on both the journal and exports lists.
        if state.showing_exports:
            refresh_exports(export_search.text)
        else:
            refresh_entries(entry_search.text)
            update_preview()
        # The list visibly updating is the feedback; the browser screen
        # has no status bar to surface a notification.
        event.app.invalidate()


    @kb.add("/", filter=entry_list_focused)
    def _(event):
        if state.showing_exports:
            event.app.layout.focus(export_search.window)
        else:
            event.app.layout.focus(entry_search.window)

    search_focused = Condition(
        lambda: state.screen == "journal"
        and len(state.root_container.floats) == 0
        and get_app().layout.current_window == entry_search.window)

    export_search_focused = Condition(
        lambda: state.screen == "journal"
        and state.showing_exports
        and len(state.root_container.floats) == 0
        and get_app().layout.current_window == export_search.window)

    @kb.add("escape", filter=export_search_focused, eager=True)
    def _(event):
        event.app.layout.focus(export_list.window)

    @kb.add("down", filter=export_search_focused)
    def _(event):
        event.app.layout.focus(export_list.window)

    @kb.add("escape", filter=search_focused, eager=True)
    def _(event):
        event.app.layout.focus(entry_list.window)

    @kb.add("down", filter=search_focused)
    def _(event):
        if state.showing_exports:
            event.app.layout.focus(export_list.window)
        else:
            event.app.layout.focus(entry_list.window)

    @kb.add("enter", filter=search_focused)
    def _(event):
        filtered = fuzzy_filter_entries(state.entries, entry_search.text)
        if filtered:
            open_entry(str(filtered[0].path))

    @kb.add("c-s", filter=is_journal & no_float)
    def _(event):
        # The dialog itself is the confirmation (replaces the old
        # double-press idiom) and adds a reboot option.
        async def _flow():
            choice = await show_dialog_as_float(state, PowerDialog())
            if choice in ("shutdown", "reboot"):
                if _run_power(reboot=(choice == "reboot")):
                    get_app().exit()
                else:
                    show_notification(
                        state, "Could not run shutdown/systemctl.")

        asyncio.ensure_future(_flow())

    @kb.add("c-u", filter=is_journal & no_float)
    def _(event):
        if not state.update_available:
            # No update known: run an on-demand check instead of trusting
            # a possibly stale (or offline) background result.
            if state.update_check_task and not state.update_check_task.done():
                return  # a check is already in flight
            show_notification(state, "Checking for updates…", duration=30)

            async def _check():
                result = await update_check_once()
                if state.update_available:
                    # Clear the "Checking…" notice so the persistent
                    # "Update available — ^u" hint shows immediately.
                    state.notification = ""
                    if state.notification_task:
                        state.notification_task.cancel()
                        state.notification_task = None
                elif result is None:
                    show_notification(
                        state, "Update check failed (offline, or not a"
                        " git checkout).")
                else:
                    show_notification(state, "Folio is up to date.")
                get_app().invalidate()

            state.update_check_task = asyncio.ensure_future(_check())
            return
        now = time.monotonic()
        if now - state.update_pending < 2.0:
            state.update_pending = 0.0
            # Signal the launcher (run.sh) to pull + relaunch. main()
            # translates this result into exit code 42.
            event.app.exit(result="update")
        else:
            state.update_pending = now
            show_notification(
                state, "Press ^u again to update & restart.", duration=2.0)

    # -- Editor screen --
    @kb.add("c-s", filter=is_editor & no_float)
    def _(event):
        # Second ^s within the window forces an overwrite after a
        # changed-on-disk warning (same idiom as ^q / ^u).
        if time.monotonic() - state.save_overwrite_pending < 3.0:
            state.save_overwrite_pending = 0.0
            do_save(force=True)
        else:
            do_save()

    # Plain arrows cancel selection; only fires when selection is active
    # so normal visual-line movement is unaffected.
    editor_has_selection = Condition(
        lambda: editor_area.buffer.selection_state is not None)

    @kb.add("up", filter=editor_focused & editor_has_selection)
    def _(event):
        editor_area.buffer.exit_selection()
        _visual_cursor_up()

    @kb.add("down", filter=editor_focused & editor_has_selection)
    def _(event):
        editor_area.buffer.exit_selection()
        _visual_cursor_down()

    @kb.add("left", filter=editor_focused & editor_has_selection)
    def _(event):
        editor_area.buffer.exit_selection()
        editor_area.buffer.cursor_left()

    @kb.add("right", filter=editor_focused & editor_has_selection)
    def _(event):
        editor_area.buffer.exit_selection()
        editor_area.buffer.cursor_right()

    @kb.add("<any>", filter=editor_focused & editor_has_selection)
    def _(event):
        if not event.data or not event.data.isprintable():
            return
        buf = editor_area.buffer
        start = buf.selection_state.original_cursor_position
        end = buf.cursor_position
        if start > end:
            start, end = end, start
        buf.exit_selection()
        buf.set_document(Document(buf.text[:start] + buf.text[end:], start),
                         bypass_readonly=True)
        buf.insert_text(event.data)

    @kb.add("enter", filter=editor_focused, eager=True)
    def _(event):
        # Smart list continuation: continue a bullet/number/task on Enter,
        # and wipe the marker (exit the list) when Enter is pressed on an
        # empty item.
        buf = editor_area.buffer
        # Enter over a selection replaces it with a plain newline.
        if buf.selection_state:
            start = buf.selection_state.original_cursor_position
            end = buf.cursor_position
            if start > end:
                start, end = end, start
            buf.exit_selection()
            buf.set_document(
                Document(buf.text[:start] + buf.text[end:], start),
                bypass_readonly=True)
            buf.insert_text("\n")
            return
        cont = _list_continuation(buf.document.current_line)
        if cont is None:
            buf.insert_text("\n")
        elif cont[0]:  # empty item -> remove the marker, exit the list
            buf.delete_before_cursor(
                count=len(buf.document.current_line_before_cursor))
        else:          # continue the list with the next marker
            buf.insert_text("\n" + cont[1])

    @kb.add("c-z", filter=editor_focused)
    def _(event):
        editor_area.buffer.undo()

    @kb.add("c-y", filter=editor_focused, save_before=lambda e: False)
    def _(event):
        editor_area.buffer.redo()

    @kb.add("c-b", filter=editor_focused)
    def _(event):
        do_bold()

    @kb.add("c-i", filter=editor_focused)
    def _(event):
        do_italic()

    @kb.add("c-n", filter=editor_focused)
    def _(event):
        do_footnote()

    @kb.add("c-w", filter=is_editor & no_float)
    def _(event):
        state.show_word_count = (state.show_word_count + 1) % 3
        get_app().invalidate()

    @kb.add("c-g", filter=is_editor & no_float)
    def _(event):
        toggle_keybindings()

    @kb.add("c-o", filter=is_editor & no_float)
    def _(event):
        buf = editor_area.buffer
        headings = _extract_headings(buf.text)
        if not headings:
            show_notification(state, "No headings in this note.")
            return
        # Preselect the heading the cursor is currently within.
        row = buf.document.cursor_position_row
        cur = 0
        for i, (line_idx, _lvl, _t) in enumerate(headings):
            if line_idx <= row:
                cur = i
            else:
                break

        async def _flow():
            line_idx = await show_dialog_as_float(
                state, OutlineDialog(headings, cur))
            if line_idx is not None:
                buf.cursor_position = \
                    buf.document.translate_row_col_to_index(line_idx, 0)

        asyncio.ensure_future(_flow())

    @kb.add("c-f", filter=is_editor & no_float)
    def _(event):
        if state.show_find_panel and state.find_panel:
            if state.find_panel.is_focused():
                # Panel focused -> switch to editor
                state.last_find_query = state.find_panel.search_buf.text
                event.app.layout.focus(editor_area)
            else:
                # Editor focused -> switch to panel
                event.app.layout.focus(state.find_panel.search_window)
        else:
            # Open the panel
            panel = FindReplacePanel(
                editor_area.buffer, state, state.last_find_query,
                editor_area=editor_area)
            state.find_panel = panel
            state.show_find_panel = True
            event.app.invalidate()
            try:
                event.app.layout.focus(panel.search_window)
            except ValueError:
                pass

    @kb.add("c-k", filter=is_editor & no_float & find_panel_open)
    def _(event):
        state.find_panel._rebuild_matches()
        state.find_panel._move(1)

    @kb.add("c-j", filter=is_editor & no_float & find_panel_open)
    def _(event):
        state.find_panel._rebuild_matches()
        state.find_panel._move(-1)

    @kb.add("c-r", filter=editor_focused)
    def _(event):
        _refresh_bib_cache()
        if not state.bib_entries:
            if state.bib_error == "no_file":
                show_notification(state, f"No .bib file found in {storage.vault_dir}")
            elif state.bib_error == "no_entries":
                show_notification(state, f"0 entries parsed from {state.bib_path}")
            elif state.bib_error:
                show_notification(state, f".bib error: {state.bib_error[:60]}")
            else:
                show_notification(state, "No .bib file found.")
            return

        async def _do():
            dlg = CitePickerDialog(state.bib_entries)
            citekey = await show_dialog_as_float(state, dlg)
            if citekey:
                editor_area.buffer.insert_text(citekey)

        asyncio.ensure_future(_do())

    @kb.add("c-p", filter=no_float)
    def _(event):
        async def _do_full():
            if state.screen == "editor":

                async def cmd_export():
                    dlg = ExportFormatDialog()
                    fmt = await show_dialog_as_float(state, dlg)
                    if fmt:
                        await run_export(fmt)

                async def cmd_cite():
                    _refresh_bib_cache()
                    if not state.bib_entries:
                        if state.bib_error == "no_file":
                            show_notification(state, f"No .bib file found in {storage.vault_dir}")
                        elif state.bib_error:
                            show_notification(state, f".bib error: {state.bib_error[:60]}")
                        else:
                            show_notification(state, "No .bib file found.")
                        return
                    dlg = CitePickerDialog(state.bib_entries)
                    ck = await show_dialog_as_float(state, dlg)
                    if ck:
                        editor_area.buffer.insert_text(ck)

                def cmd_find():
                    if not state.show_find_panel or not state.find_panel:
                        panel = FindReplacePanel(
                            editor_area.buffer, state, state.last_find_query,
                            editor_area=editor_area)
                        state.find_panel = panel
                        state.show_find_panel = True
                    get_app().invalidate()
                    try:
                        get_app().layout.focus(state.find_panel.search_window)
                    except ValueError:
                        pass

                async def cmd_spell_check():
                    text = editor_area.buffer.text
                    fm = re.match(r"^---\n.*?\n---\n?", text, re.DOTALL)
                    spell_text = (" " * fm.end() + text[fm.end():]) if fm else text
                    spell_text = re.sub(r"@\S+", lambda m: " " * len(m.group()), spell_text)
                    try:
                        misspelled, sugg_map = await _spell_check(
                            spell_text, state.spell_lang or "en_US")
                    except SpellCheckError as exc:
                        show_notification(state, str(exc), duration=6.0)
                        return
                    if not misspelled:
                        show_notification(state, "No misspellings found.")
                        return
                    # Find all occurrences sorted by position
                    occurrences = []
                    for word in misspelled:
                        for match in re.finditer(
                            r'\b' + re.escape(word) + r'\b', text, re.IGNORECASE
                        ):
                            occurrences.append((match.group(), match.start()))
                    occurrences.sort(key=lambda x: x[1])
                    panel = SpellCheckPanel(
                        occurrences, sugg_map, editor_area.buffer, state, editor_area
                    )
                    state.spell_panel = panel
                    state.show_spell_panel = True
                    get_app().invalidate()
                    try:
                        get_app().layout.focus(panel._list.window)
                    except ValueError:
                        pass

                async def cmd_markdown_help():
                    await show_dialog_as_float(state, MarkdownHelpDialog())

                cmds = [
                    ("Export", "Export document", cmd_export),
                    ("Find", "^F", cmd_find),
                    ("Insert blank footnote", "^N", do_footnote),
                    ("Insert frontmatter", "YAML frontmatter", do_insert_frontmatter),
                    ("Insert citation", "^R", cmd_cite),
                    ("Keybindings", "^G", toggle_keybindings),
                    ("Markdown reference", "Syntax help", cmd_markdown_help),
                    ("Return to Folio", "Esc", return_to_journal),
                    ("Save", "^S", lambda: do_save()),
                    ("Spell check", "Check spelling", cmd_spell_check),
                    ("Version history", "Earlier versions", cmd_version_history),
                ]
            else:
                cmds = [
                    ("Exports", "Toggle exports", toggle_exports),
                    ("New entry", "Create new", None),
                    ("Quit", "Exit app", None),
                ]
            dlg = CommandPaletteDialog(cmds)
            action = await show_dialog_as_float(state, dlg)
            if action is not None:
                if inspect.iscoroutinefunction(action):
                    await action()
                elif callable(action):
                    action()

        asyncio.ensure_future(_do_full())

    # ── Visual-line cursor movement ─────────────────────────────────

    def _editor_width():
        ri = editor_area.window.render_info
        return ri.window_width if ri else 60

    # Visual (word-wrap-aware) vertical movement, shared by the plain
    # arrows and shift+arrow selection so both move by one *visual* line.
    # prompt_toolkit's cursor_up/down move by logical line, which on a
    # wrapped paragraph jumps the whole paragraph.
    def _visual_cursor_up():
        buf = editor_area.buffer
        doc = buf.document
        row, col = doc.cursor_position_row, doc.cursor_position_col
        width = _editor_width()
        line = doc.lines[row]
        starts, _ = _word_wrap_boundaries(line, width)
        # Find which visual line the cursor is on.
        vline = 0
        for idx, s in enumerate(starts):
            if col >= s:
                vline = idx
        visual_col = col - starts[vline]
        if vline > 0:
            # Move up within the same paragraph.
            prev_start = starts[vline - 1]
            prev_end = starts[vline] - 1
            new_col = min(prev_start + visual_col, prev_end)
            buf.cursor_position = doc.translate_row_col_to_index(row, new_col)
        elif row > 0:
            # Move to last visual line of previous paragraph.
            prev_line = doc.lines[row - 1]
            prev_starts, _ = _word_wrap_boundaries(prev_line, width)
            last_start = prev_starts[-1]
            new_col = min(last_start + visual_col, len(prev_line))
            buf.cursor_position = doc.translate_row_col_to_index(row - 1, new_col)

    def _visual_cursor_down():
        buf = editor_area.buffer
        doc = buf.document
        row, col = doc.cursor_position_row, doc.cursor_position_col
        width = _editor_width()
        line = doc.lines[row]
        starts, _ = _word_wrap_boundaries(line, width)
        vline = 0
        for idx, s in enumerate(starts):
            if col >= s:
                vline = idx
        visual_col = col - starts[vline]
        if vline < len(starts) - 1:
            # Move down within the same paragraph.
            next_start = starts[vline + 1]
            next_end = starts[vline + 2] - 1 if vline + 2 < len(starts) else len(line)
            new_col = min(next_start + visual_col, next_end)
            buf.cursor_position = doc.translate_row_col_to_index(row, new_col)
        elif row < doc.line_count - 1:
            # Move to first visual line of next paragraph.
            next_line = doc.lines[row + 1]
            next_starts, _ = _word_wrap_boundaries(next_line, width)
            first_end = next_starts[1] - 1 if len(next_starts) > 1 else len(next_line)
            new_col = min(visual_col, first_end)
            buf.cursor_position = doc.translate_row_col_to_index(row + 1, new_col)

    def _visual_line_bounds():
        """Start and end index of the visual (wrapped) line under the cursor.

        Line start/end means the line as drawn, as it does in any Mac or
        Windows editor -- in prose a logical line is a whole paragraph, and
        Home jumping to the top of one is not what anyone means.
        """
        doc = editor_area.buffer.document
        row, col = doc.cursor_position_row, doc.cursor_position_col
        line = doc.lines[row]
        starts, _ = _word_wrap_boundaries(line, _editor_width())
        vline = 0
        for idx, s in enumerate(starts):
            if col >= s:
                vline = idx
        end = starts[vline + 1] - 1 if vline + 1 < len(starts) else len(line)
        base = doc.translate_row_col_to_index(row, 0)
        return base + starts[vline], base + end

    # Home/End and their Shift and Ctrl forms. The Mac wrapper sends these
    # for Cmd+arrows (with Shift to select), which is the idiom students
    # bring from every other Mac app; Windows keyboards and the deck send
    # them directly. Ctrl+Up/Down above stay as they were.
    def _move_to(pos, select):
        buf = editor_area.buffer
        if select:
            if not buf.selection_state:
                buf.start_selection()
        elif buf.selection_state:
            buf.exit_selection()
        buf.cursor_position = pos

    @kb.add("home", filter=editor_focused)
    def _(event):
        _move_to(_visual_line_bounds()[0], select=False)

    @kb.add("end", filter=editor_focused)
    def _(event):
        _move_to(_visual_line_bounds()[1], select=False)

    @kb.add("s-home", filter=editor_focused)
    def _(event):
        _move_to(_visual_line_bounds()[0], select=True)

    @kb.add("s-end", filter=editor_focused)
    def _(event):
        _move_to(_visual_line_bounds()[1], select=True)

    @kb.add("c-home", filter=editor_focused)
    def _(event):
        _move_to(0, select=False)

    @kb.add("c-end", filter=editor_focused)
    def _(event):
        _move_to(len(editor_area.text), select=False)

    @kb.add("c-s-home", filter=editor_focused)
    def _(event):
        _move_to(0, select=True)

    @kb.add("c-s-end", filter=editor_focused)
    def _(event):
        _move_to(len(editor_area.text), select=True)

    @kb.add("up", filter=editor_focused)
    def _(event):
        _visual_cursor_up()

    @kb.add("down", filter=editor_focused)
    def _(event):
        _visual_cursor_down()

    @kb.add("c-up", filter=editor_focused)
    def _(event):
        editor_area.buffer.cursor_position = 0

    @kb.add("c-down", filter=editor_focused)
    def _(event):
        editor_area.buffer.cursor_position = len(editor_area.text)

    @kb.add("left", filter=editor_focused)
    def _(event):
        buf = editor_area.buffer
        if buf.cursor_position > 0:
            buf.cursor_position -= 1

    @kb.add("right", filter=editor_focused)
    def _(event):
        buf = editor_area.buffer
        if buf.cursor_position < len(buf.text):
            buf.cursor_position += 1

    # ── Smooth line-by-line scrolling ────────────────────────────────

    def _smooth_editor_scroll(ui_content, width, height):
        window = editor_area.window
        cursor_row = ui_content.cursor_position.y

        def get_line_height(lineno):
            return ui_content.get_height_for_line(lineno, width, window.get_line_prefix)

        # Cursor's visual line within its paragraph
        cursor_vline = 0
        if cursor_row < len(editor_area.buffer.document.lines):
            line = editor_area.buffer.document.lines[cursor_row]
            col = ui_content.cursor_position.x
            starts, _ = _word_wrap_boundaries(line, width)
            for idx, s in enumerate(starts):
                if col >= s:
                    cursor_vline = idx

        # Start from previous scroll state
        vs = window.vertical_scroll
        vs2 = window.vertical_scroll_2

        # Validate
        if vs >= ui_content.line_count:
            vs, vs2 = max(0, ui_content.line_count - 1), 0
        vs_height = get_line_height(vs)
        if vs2 >= vs_height:
            vs2 = max(0, vs_height - 1)

        # Compute cursor's visual offset from viewport top
        if cursor_row == vs:
            offset = cursor_vline - vs2
        elif cursor_row > vs:
            offset = (get_line_height(vs) - vs2)
            for r in range(vs + 1, cursor_row):
                offset += get_line_height(r)
            offset += cursor_vline
        else:
            offset = cursor_vline - vs2
            for r in range(cursor_row, vs):
                offset -= get_line_height(r)

        # Scroll up if cursor above viewport
        if offset < 0:
            steps = -offset
            while steps > 0 and (vs > 0 or vs2 > 0):
                if vs2 > 0:
                    step = min(steps, vs2)
                    vs2 -= step
                    steps -= step
                else:
                    vs -= 1
                    vs2 = get_line_height(vs) - 1
                    steps -= 1

        # Scroll down if cursor below viewport
        elif offset >= height:
            steps = offset - height + 1
            while steps > 0:
                h = get_line_height(vs)
                remaining = h - vs2
                if steps < remaining:
                    vs2 += steps
                    steps = 0
                else:
                    steps -= remaining
                    vs += 1
                    vs2 = 0
                    if vs >= ui_content.line_count:
                        vs = ui_content.line_count - 1
                        vs2 = 0
                        break

        # Prevent scrolling beyond bottom
        if not window.allow_scroll_beyond_bottom():
            visible = get_line_height(vs) - vs2
            for r in range(vs + 1, ui_content.line_count):
                visible += get_line_height(r)
                if visible >= height:
                    break
            if visible < height:
                deficit = height - visible
                while deficit > 0 and (vs > 0 or vs2 > 0):
                    if vs2 > 0:
                        step = min(deficit, vs2)
                        vs2 -= step
                        deficit -= step
                    else:
                        vs -= 1
                        vs2 = get_line_height(vs) - 1
                        deficit -= 1

        window.vertical_scroll = vs
        window.vertical_scroll_2 = vs2
        window.horizontal_scroll = 0

    editor_area.window._scroll = _smooth_editor_scroll

    # ── Style ────────────────────────────────────────────────────────

    # DynamicStyle so the Options menu can swap color schemes live.
    style = DynamicStyle(lambda: state.style)

    # ── Build Application ────────────────────────────────────────────

    layout = Layout(root, focused_element=entry_list.window)

    app = Application(
        layout=layout,
        key_bindings=kb,
        style=style,
        full_screen=True,
        # Off on the deck, which has no pointer, and on in the wrapper,
        # where a wheel over the preview pane should scroll it. Enabling
        # it makes the terminal hand mouse events to the application
        # instead of doing its own selection, which is why the wrapper
        # turns on Option-drag to select (see main.ts).
        mouse_support=_is_desktop(),
        # Bar/beam cursor instead of a block: prompt_toolkit's cursor sits
        # *between* characters, so a block drawn on top of a glyph is
        # misleading (e.g. shift+left wouldn't include the "covered" char).
        cursor=CursorShape.BEAM,
    )
    app.ttimeoutlen = 0.05

    def _start_background_tasks():
        # Called by app.run(pre_run=...) once the event loop is running,
        # so ensure_future has a loop to attach the tasks to.
        if state.vault_watch_task is None or state.vault_watch_task.done():
            state.vault_watch_task = asyncio.ensure_future(vault_watch_loop())
        if state.update_check_task is None or state.update_check_task.done():
            state.update_check_task = asyncio.ensure_future(update_check_once())

    app.start_background_tasks = _start_background_tasks

    def _cleanup():
        # Don't leave the File Browser server running after the TUI exits
        # (or before a self-update relaunch). Safe to block briefly here:
        # the event loop is gone and the terminal is restored.
        proc = state.filebrowser_proc
        state.filebrowser_proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    app.cleanup = _cleanup

    return app


# ════════════════════════════════════════════════════════════════════════
#  Entry point
# ════════════════════════════════════════════════════════════════════════


def _env(name: str, default: str = "") -> str:
    """An app environment variable, honouring the pre-Folio spelling.

    FOLIO_VAULT is the name now; JOURNAL_VAULT still works. These live
    in people's shell profiles and launcher scripts, where a rename is a
    silent breakage rather than an error -- the variable simply stops
    being read and the app quietly does something else.
    """
    return (os.environ.get("FOLIO_" + name)
            or os.environ.get("JOURNAL_" + name)
            or default)


def _is_desktop() -> bool:
    """True when Folio is running inside the desktop wrapper.

    The wrapper sets FOLIO_HOST; the deck does not. This gates the parts of
    the UI that only mean something on the device -- shutting the machine
    down, the Wi-Fi picker, the console font, grabbing the framebuffer --
    so a student on a laptop is not offered controls that do nothing.
    """
    return _env("HOST") == "desktop"


def _mod() -> str:
    """The modifier symbol the guide should show.

    Only the macOS wrapper translates Cmd into the control codes Folio
    binds, so Cmd is honest there and nowhere else. A Mac user running
    folio.py in Terminal.app still presses Ctrl, and the guide has to say
    Ctrl -- which is why this keys off the wrapper, not off sys.platform
    alone.
    """
    return "\u2318" if _is_desktop() and sys.platform == "darwin" else "^"


def _key(k: str) -> str:
    """Render one key label for the host we are actually running on."""
    if _mod() == "^" or not k.startswith("^"):
        return k
    rest = k[1:]
    return _mod() + {"up": "\u2191", "dn": "\u2193"}.get(rest, rest.upper())


def _keys(pairs):
    """Render a list of (key, description) rows."""
    return [(_key(k), d) for k, d in pairs]


def _open_externally(path) -> bool:
    """Hand a file to the desktop's default application."""
    if sys.platform == "darwin":
        cmd = ["open", str(path)]
    elif sys.platform == "win32":
        cmd = ["cmd", "/c", "start", "", str(path)]
    else:
        cmd = ["xdg-open", str(path)]
    try:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
        return True
    except (OSError, ValueError):
        return False


def _reveal_in_file_manager(path) -> bool:
    """Show a file in the desktop's file manager, selected.

    Linux has no standard "reveal" verb, so it opens the containing folder
    instead -- close enough, and better than nothing.
    """
    if sys.platform == "darwin":
        cmd = ["open", "-R", str(path)]
    elif sys.platform == "win32":
        # The comma is part of the syntax, not a separator. explorer also
        # exits non-zero on success, so its status is not worth reading.
        cmd = ["explorer", "/select,%s" % path]
    else:
        cmd = ["xdg-open", str(Path(path).parent)]
    try:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
        return True
    except (OSError, ValueError):
        return False


def _scheme_colors(scheme: str) -> tuple[str, str]:
    """The (foreground, background) hex pair of a scheme's base style."""
    fg = bg = ""
    for token in COLOR_SCHEMES.get(scheme, {}).get("", "").split():
        if token.startswith("bg:#"):
            bg = token[3:]
        elif token.startswith("#"):
            fg = token
    return fg, bg


def _emit_terminal_colors(scheme: str) -> None:
    """Tell the host terminal which colours this scheme uses.

    OSC 10 and OSC 11 are how a full-screen program reports its foreground
    and background to the terminal it is running in. The desktop wrapper
    listens for them to colour the window frame, so the frame follows the
    scheme without keeping its own copy of this palette -- one source of
    truth, and nothing to drift when a scheme is edited here.

    Wrapper only. On the deck this would repaint foot's background, which
    changes the behaviour of a running device for no gain. The sequences
    are cursor-neutral, so writing them mid-frame cannot disturb what
    prompt_toolkit has drawn.
    """
    if not _is_desktop():
        return
    fg, bg = _scheme_colors(scheme)
    if not (fg and bg):
        return
    try:
        sys.__stdout__.write(f"\x1b]10;{fg}\x1b\\\x1b]11;{bg}\x1b\\")
        sys.__stdout__.flush()
    except (OSError, ValueError, AttributeError):
        pass


def _config_root(name: str) -> Path:
    """Per-platform config directory for an application name.

    Windows has no ~/.config convention; %APPDATA% is the per-user
    application data location, and it roams with the profile.
    """
    if sys.platform == "win32":
        base = os.environ.get("APPDATA")
        root = Path(base) if base else Path.home() / "AppData" / "Roaming"
        return root / name
    return Path.home() / ".config" / name


def _config_path() -> Path:
    """Where config.json lives."""
    return _config_root("folio") / "config.json"


def _legacy_config_path() -> Path:
    """Where it lived when the app was called Journal.

    Read once, on the first run after the rename, and then left alone --
    never written to, never deleted. A device that rolls back to an
    older build finds its configuration exactly where it left it.
    """
    return _config_root("journal") / "config.json"


def _migrate_config() -> None:
    """Copy a pre-Folio config into place, once.

    Renaming the config directory without this would silently orphan
    every configured device: the app would find no config, decide it was
    a fresh install, and create an empty vault beside the real one. The
    writing would still be on disk, and the writer would have no way to
    know that.

    Best effort throughout. If the copy cannot be written, _load_config
    still reads the old file, so the worst case is doing this again next
    launch rather than losing anything.
    """
    new, old = _config_path(), _legacy_config_path()
    try:
        if new.exists() or not old.is_file():
            return
        new.parent.mkdir(parents=True, exist_ok=True)
        new.write_text(old.read_text(encoding="utf-8"), encoding="utf-8")
    except OSError:
        pass


def _load_config() -> dict:
    _migrate_config()
    # The old path is still read directly, not just migrated from, so a
    # config that could not be copied -- read-only home, full disk --
    # keeps working rather than reverting the device to a first run.
    for p in (_config_path(), _legacy_config_path()):
        try:
            if p.exists():
                return json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
    return {}


def _save_config(cfg: dict) -> None:
    p = _config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")


def _default_vault() -> Path:
    """The vault to create when there is no config yet.

    ~/Documents is present and backed up on every platform we target, and
    on machines signed into iCloud Drive or OneDrive it is often synced
    already -- which is as much backup as this app needs to arrange.
    """
    return Path.home() / "Documents" / "Journal"


def _run_quietly(app):
    """Run the app with stderr diverted to a log.

    Folio paints every cell itself, so anything written to stderr lands on
    top of the interface and stays there -- prompt_toolkit has no idea the
    screen changed underneath it, so it never repaints those cells. One
    DeprecationWarning during an export is enough to scramble a page of
    text and leave it scrambled.

    The output still matters, so it goes to a file rather than nowhere.
    stderr is restored before returning, so a traceback that escapes the
    app still reaches the terminal, where it belongs.
    """
    stream = None
    try:
        log = _config_path().parent / "folio.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        stream = open(log, "a", encoding="utf-8", buffering=1)
    except OSError:
        stream = None

    original = sys.stderr
    if stream is not None:
        sys.stderr = stream
    try:
        return app.run(pre_run=getattr(app, "start_background_tasks", None))
    finally:
        sys.stderr = original
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


def main() -> None:
    if _env("VAULT"):
        data_dir = Path(_env("VAULT"))
    else:
        cfg = _load_config()
        if cfg.get("vault"):
            data_dir = Path(cfg["vault"]).expanduser()
        else:
            # First run: pick a vault rather than asking for one. The old
            # bare "Vault path:" prompt is the worst first contact the app
            # has -- it asks a question most users cannot answer, before
            # anything on screen has explained what a vault is. Anyone who
            # wants a different location can set it in Options afterwards,
            # or point FOLIO_VAULT at it.
            data_dir = _default_vault()
            try:
                data_dir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                print(f"Could not create {data_dir}: {exc}", file=sys.stderr)
                return
            _save_config({"vault": str(data_dir)})

    # Disable terminal dsusp (^Y) so Ctrl+Y reaches the application.
    #
    # POSIX only. The import must be guarded separately: when it fails
    # (Windows has no termios), Python still evaluates the handler's
    # exception tuple, and naming termios.error there raises
    # UnboundLocalError -- which the handler does not catch, killing the
    # app at startup before it draws anything.
    #
    # VDSUSP itself is BSD/macOS; Linux lacks it, hence AttributeError.
    try:
        import termios
    except ImportError:
        termios = None
    if termios is not None:
        try:
            fd = sys.stdin.fileno()
            attrs = termios.tcgetattr(fd)
            attrs[6][termios.VDSUSP] = b'\x00'
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
        except (AttributeError, ValueError, OSError, termios.error):
            pass

    app = create_app(VaultStorage(
        data_dir, history=NoteHistory(_config_root("folio") / "history")))
    result = _run_quietly(app)
    cleanup = getattr(app, "cleanup", None)
    if cleanup:
        cleanup()
    # Exit code 42 tells the launcher (run.sh) to pull the update and
    # relaunch. Every other exit (^Q quit, ^S shutdown, crash) returns
    # normally, so the launcher loop just ends -- nothing auto-relaunches.
    if result == "update":
        sys.exit(42)
    # Exit code 43 asks the launcher for a plain relaunch (no git pull) --
    # used when an Options change (e.g. vault root) needs a clean restart.
    if result == "restart":
        sys.exit(43)


if __name__ == "__main__":
    main()
