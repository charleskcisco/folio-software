"""Folio's core: notes, storage, export, citations, spell check and settings.

Everything here works without a screen. The terminal app (folio.py) draws
the deck's interface on top of it, and a desktop interface can use the
same code, so both read and write notes, history and exports identically.
Nothing in this module may import prompt_toolkit; test_folio.py checks.
"""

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
        return self._relocate(entry, new_path)

    def move_entry(self, entry: Entry, folder: str) -> Entry:
        """Move a note into folder (vault-relative, "/" between levels; ""
        for the top level), keeping its name."""
        folder = safe_entry_name(folder or "")
        base = os.path.basename(_win_plain(entry.path)).rsplit(".", 1)[0]
        new_path = (self.vault_dir / folder if folder else self.vault_dir) / f"{base}.md"
        return self._relocate(entry, new_path)

    def _relocate(self, entry: Entry, new_path: Path) -> Entry:
        """Rename or move a note to new_path, with its history. Refuses,
        with FileExistsError, to land on another note: a file rename on a
        Mac or Linux replaces what was there without a word."""
        old = _win_plain(entry.path)
        if str(old) == str(new_path):
            return entry
        if _win_long(new_path).exists():
            try:
                same = os.path.samefile(_win_long(old), _win_long(new_path))
            except OSError:
                same = False
            if not same:                 # not just a change of case
                raise FileExistsError(str(new_path))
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

    def list_folders(self) -> list[str]:
        """The folders worth showing, vault-relative with "/": each with a
        note somewhere inside, and each that is quite empty, as one just
        made is. A folder of images or other files only is left out, and
        hidden and export folders are never entered, as the note walk
        leaves them."""
        root = str(_win_long(self.vault_dir, force=True))
        skip = {os.path.normcase(str(_win_long(d, force=True)))
                for d in (self.pdf_dir, self.docx_dir)}
        win = sys.platform == "win32"
        info = {}
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [
                d for d in dirnames if not d.startswith(".")
                and os.path.normcase(os.path.join(dirpath, d)) not in skip]
            rel = os.path.relpath(dirpath, root)
            files = [n for n in filenames if not n.startswith(".")]
            notes = any((n.lower() if win else n).endswith(".md") for n in files)
            kids = [d if rel == os.curdir else os.path.join(rel, d) for d in dirnames]
            info[rel] = (notes, bool(files), kids)
        keep = []

        def visit(rel):
            notes, files, kids = info.get(rel, (False, False, []))
            below = [visit(k) for k in kids]
            has_note = notes or any(b[0] for b in below)
            empty = not files and all(b[1] for b in below)
            if rel != os.curdir and (has_note or empty):
                keep.append(rel.replace(os.sep, "/"))
            return has_note, empty

        visit(os.curdir)
        return sorted(keep)

    def create_folder(self, name: str) -> str:
        """Make a folder (vault-relative, "/" between levels) and return
        its cleaned name. FileExistsError if it is there already;
        ValueError for a name that would not show."""
        rel = safe_entry_name(name)
        if not rel:
            raise ValueError("A folder needs a name.")
        if any(p.startswith(".") for p in rel.split("/")):
            raise ValueError("A folder whose name starts with a dot is hidden.")
        path = self.vault_dir / rel
        for d in (self.pdf_dir, self.docx_dir):
            if path == d or d in path.parents:
                raise ValueError(f"“{d.name}” is where exports go.")
        if _win_long(path).exists():
            raise FileExistsError(rel)
        _win_long(path).mkdir(parents=True)
        return rel

    def _folder_path(self, folder: str) -> Path:
        """A shown folder's path, refusing what is not one."""
        rel = safe_entry_name(folder or "")
        path = self.vault_dir / rel
        if not rel or not _win_long(path).is_dir():
            raise ValueError(f"No folder called “{folder}”.")
        return path

    def rename_folder(self, folder: str, new_name: str) -> tuple[str, list]:
        """Rename a folder in place (or, with "/" in new_name, move it
        under the vault root), its notes' histories with it. Returns the
        new name and (old path, new Entry) for each note inside."""
        old = self._folder_path(folder)
        new_rel = safe_entry_name(new_name)
        if not new_rel:
            raise ValueError("A folder needs a name.")
        if any(p.startswith(".") for p in new_rel.split("/")):
            raise ValueError("A folder whose name starts with a dot is hidden.")
        new = (old.parent / new_rel) if "/" not in new_rel else (self.vault_dir / new_rel)
        if new == old:
            return str(old.relative_to(self.vault_dir)).replace(os.sep, "/"), []
        if old in new.parents:
            raise ValueError("A folder can't go inside itself.")
        if _win_long(new).exists():
            try:
                same = os.path.samefile(_win_long(old), _win_long(new))
            except OSError:
                same = False
            if not same:
                raise FileExistsError(str(new))
        notes = [Path(full) for full, rel in self._walk_md()
                 if old in _win_plain(Path(full)).parents]
        _win_long(new.parent).mkdir(parents=True, exist_ok=True)
        _win_long(old).rename(_win_long(new))
        moved = []
        for p in notes:
            p = _win_plain(p)
            q = new / p.relative_to(old)
            if self.history is not None:
                try:
                    self.history.rename(p, q)
                except (OSError, ValueError):
                    pass
            rel = q.relative_to(self.vault_dir).with_suffix("")
            q = _win_long(q)
            moved.append((p, Entry(path=q, name=str(rel), modified=q.stat().st_mtime)))
        return str(new.relative_to(self.vault_dir)).replace(os.sep, "/"), moved

    def trash_folder(self, folder: str) -> tuple[int, bool]:
        """Move every note in a folder to the trash, then remove the folder
        if nothing else is left in it. Files that aren't notes (images and
        the like) are never touched: the folder stays for them. Returns
        how many notes went, and whether the folder is gone."""
        path = self._folder_path(folder)
        notes = [Path(full) for full, _ in self._walk_md()
                 if path in _win_plain(Path(full)).parents]
        for p in notes:
            self.delete_entry(Entry(path=p, name="", modified=0.0))
        # Remove what is now empty, deepest first; stop at anything left.
        for dirpath, _dirs, _files in sorted(os.walk(_win_long(path)), key=lambda t: -len(t[0])):
            try:
                os.rmdir(dirpath)
            except OSError:
                pass
        return len(notes), not _win_long(path).exists()

    def duplicate_entry(self, entry: Entry) -> str:
        """Copy a note to "<name> (copy)", "<name> (copy 2)", ... beside it,
        and return the new name."""
        base = entry.name
        copy_name = f"{base} (copy)"
        counter = 2
        while (self.vault_dir / f"{copy_name}.md").exists():
            copy_name = f"{base} (copy {counter})"
            counter += 1
        text = entry.path.read_text(encoding="utf-8")
        (self.vault_dir / f"{copy_name}.md").write_text(text, encoding="utf-8")
        return copy_name

    def save_version_copy(self, entry: Entry, when: datetime, text: str) -> Entry:
        """Save an earlier version of a note as a new note beside it, named
        for the version's local time -- "essay (version from 28 Sep 9.54
        AM)", numbered if that exists. Dots, not colons: a colon is illegal
        in a Windows filename. The note itself is not touched."""
        local = when.astimezone()
        stamp = (f"{local.day} {local.strftime('%b')} "
                 f"{local.hour % 12 or 12}.{local.minute:02d} "
                 f"{'AM' if local.hour < 12 else 'PM'}")
        base = f"{entry.name} (version from {stamp})"
        name, n = base, 2
        while (self.vault_dir / f"{safe_entry_name(name)}.md").exists():
            name, n = f"{base} {n}", n + 1
        copy = self.create_entry(name)
        self.save_entry(copy, text)
        return copy

    def save_conflict_copy(self, entry: Entry, content: str) -> str:
        """Park content in a sibling "<note> (conflict)" note and return its
        name, leaving the note itself as it is on disk. For leaving the
        editor when the note changed underneath it -- a Syncthing pull --
        so neither version is lost."""
        base = entry.path.stem
        conflict_name = f"{base} (conflict)"
        counter = 2
        while (self.vault_dir / f"{conflict_name}.md").exists():
            conflict_name = f"{base} (conflict {counter})"
            counter += 1
        (self.vault_dir / f"{conflict_name}.md").write_text(content, encoding="utf-8")
        return conflict_name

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

    def trash_export(self, path: Path) -> Path:
        """Move an exported PDF or Word file into the trash, beside the
        trashed notes, so it can be restored to the exports folder."""
        trash = self.vault_dir / ".trash"
        trash.mkdir(parents=True, exist_ok=True)
        dest = trash / path.name
        counter = 2
        while _win_long(dest).exists():
            dest = trash / f"{path.stem} {counter}{path.suffix}"
            counter += 1
        shutil.move(str(_win_long(path)), str(_win_long(dest)))
        return dest

    def list_trash(self, exports: bool = False) -> list[Path]:
        """Trashed notes, newest first; with exports, trashed PDF and Word
        files too (the desktop's trash -- the deck's lists notes only)."""
        trash = self.vault_dir / ".trash"
        if not trash.is_dir():
            return []
        patterns = ("*.md", "*.pdf", "*.docx") if exports else ("*.md",)
        files = [p for pat in patterns for p in trash.glob(pat) if not p.name.startswith(".")]

        def mtime(p):
            try:
                return p.stat().st_mtime
            except OSError:
                return 0.0

        files.sort(key=mtime, reverse=True)
        return files

    def restore_trashed(self, trash_path: Path) -> Path:
        """Move a trashed note back into the vault root (the origin
        folder isn't recorded), bumping the name on collision. A trashed
        export goes back to its exports folder."""
        home = {".pdf": self.pdf_dir, ".docx": self.docx_dir}.get(
            trash_path.suffix.lower(), self.vault_dir)
        home.mkdir(parents=True, exist_ok=True)
        dest = home / trash_path.name
        counter = 2
        while _win_long(dest).exists():
            dest = home / (
                f"{trash_path.stem} {counter}{trash_path.suffix}")
            counter += 1
        shutil.move(str(_win_long(trash_path)), str(_win_long(dest)))
        return _win_long(dest)

    def empty_trash(self, exports: bool = False) -> int:
        """Permanently delete all trashed notes (and, with exports, trashed
        exports); returns the count."""
        n = 0
        for p in self.list_trash(exports):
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


def _reference_doc_with_font(ref_doc: Path, font: str, out_dir) -> Path:
    """A copy of ref_doc whose text and heading fonts are font.

    Word reads a style's font from styles.xml and, where a style follows
    the theme, from theme1.xml; both name De Gruyter Serif or Aptos, and
    every one of those becomes font. Code (Consolas) is left alone.
    """
    import zipfile
    from xml.sax.saxutils import escape
    name = escape(font, {'"': "&quot;"})
    out = Path(out_dir) / "reference-font.docx"
    with zipfile.ZipFile(ref_doc) as zin, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename in ("word/styles.xml", "word/theme/theme1.xml"):
                xml = data.decode("utf-8")
                for old in ("De Gruyter Serif", "Aptos Display", "Aptos"):
                    xml = xml.replace(f'"{old}"', f'"{name}"')
                data = xml.encode("utf-8")
            zout.writestr(item, data)
    return out


def typst_font_families() -> list:
    """Every font family typst can set a PDF in here, bundled ones
    included: the export font can only be one of these."""
    typst = detect_typst()
    if not typst:
        return []
    try:
        r = subprocess.run([typst, "fonts", *_typst_font_args(typst)], capture_output=True,
                           encoding="utf-8", errors="replace", timeout=60, **_no_console())
    except (OSError, subprocess.SubprocessError):
        return []
    return sorted({ln.strip() for ln in r.stdout.splitlines() if ln.strip()}, key=str.lower)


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


# Endnotes for the Word export. Runs after --citeproc, so the notes a
# note style makes of citations are gathered along with typed ones. pandoc
# writes only footnotes to .docx; this turns each note into a superscript
# number and sets the notes out in a Notes section on a page of its own,
# before the bibliography (or at the end), as Turabian 16.3.2 has them.
_LUA_ENDNOTES = r"""
local BIB = { bibliography = true, ["works cited"] = true, references = true }

local function is_bib(block)
  if block.t == "Header" then
    return BIB[pandoc.utils.stringify(block):lower()] ~= nil
  end
  -- The Chicago filter has already turned a typed bibliography heading
  -- into raw Word XML, to start it on a new page.
  if block.t == "RawBlock" and block.format == "openxml" then
    local text = block.text:match("<w:t>(.-)</w:t>")
    return text ~= nil and BIB[text:lower()] ~= nil
  end
  return block.t == "Div" and block.identifier == "refs"
end

local function para_xml(inner, extra)
  return pandoc.RawBlock("openxml",
    '<w:p><w:pPr>' .. (extra or "") .. '</w:pPr>' .. inner .. '</w:p>')
end

function Pandoc(doc)
  local notes = {}
  local blocks = doc.blocks:walk({
    Note = function(el)
      table.insert(notes, el.content)
      return pandoc.Superscript({ pandoc.Str(tostring(#notes)) })
    end,
  })
  if #notes == 0 then return doc end

  local section = {}
  table.insert(section, para_xml("", "<w:pageBreakBefore/>"))
  table.insert(section, para_xml('<w:r><w:t>Notes</w:t></w:r>',
    '<w:spacing w:after="240" w:line="240" w:lineRule="auto"/><w:jc w:val="center"/><w:ind w:firstLine="0"/>'))
  for i, content in ipairs(notes) do
    local first = true
    for _, b in ipairs(content) do
      if (b.t == "Para" or b.t == "Plain") then
        local inl = pandoc.List(b.content)
        if first then
          inl:insert(1, pandoc.Str(tostring(i) .. ". "))
          first = false
        end
        table.insert(section, pandoc.Div({ pandoc.Para(inl) },
          pandoc.Attr("", {}, { ["custom-style"] = "Footnote Text" })))
      else
        table.insert(section, b)
      end
    end
  end

  local out, placed = pandoc.List(), false
  for _, b in ipairs(blocks) do
    if not placed and is_bib(b) then
      out:extend(section)
      placed = true
    end
    out:insert(b)
  end
  if not placed then out:extend(section) end
  doc.blocks = out
  return doc
end
"""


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

  -- A note with nothing for a cover page gets none: the essay starts on
  -- the first page rather than after a blank one.
  local has_cover = (meta_title .. meta_subtitle .. meta_author .. meta_course
                     .. meta_instructor .. meta_date) ~= ""
  local page_break_inserted = not has_cover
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
    # The heading block follows spacing: like the body, which takes it
    # from the single or double reference document.
    line = 240 if yaml.get("spacing") == "single" else 480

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
    <w:spacing w:after="0" w:line="{line}" w:lineRule="auto"/>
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
    <w:spacing w:after="0" w:line="{line}" w:lineRule="auto"/>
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
    <w:spacing w:after="0" w:line="{line}" w:lineRule="auto"/>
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
    <w:spacing w:after="0" w:line="{line}" w:lineRule="auto"/>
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
    <w:spacing w:after="0" w:line="{line}" w:lineRule="auto"/>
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
    # The reference document leaves its first page unnumbered, which is
    # right only for a Chicago cover page. Every other first page --
    # MLA's, a style-less note's, a Chicago note with nothing to put on a
    # cover -- carries its number like the rest.
    has_cover = fmt == "chicago" and any(
        str(yaml.get(k, "")).strip()
        for k in ("title", "subtitle", "author", "course", "instructor", "date"))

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
                    data = _flush_after_block_text(data.decode("utf-8")).encode("utf-8")
                    if not has_cover:
                        data = re.sub(rb"<w:titlePg\s*/>", b"", data)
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


# Images in a note, for the typst export: ![alt](target "title"), and
# Obsidian's ![[file.png]] / ![[file.png|300]].
_MD_IMAGE = re.compile(r'!\[((?:[^\]\\]|\\.)*)\]\(\s*<?([^)\s>]+)>?((?:\s+"[^"]*")?)\s*\)')
_WIKI_IMAGE = re.compile(r'!\[\[([^\]|#]+\.(?:png|jpe?g|gif|svg|webp))(?:\|[^\]]*)?\]\]', re.IGNORECASE)
_IMAGE_TYPES = {"image/png": ".png", "image/jpeg": ".jpg", "image/jpg": ".jpg", "image/gif": ".gif",
                "image/svg+xml": ".svg", "image/webp": ".webp"}
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp"}
_IMAGE_MAX_BYTES = 25 * 1024 * 1024


def _fetch_image(url: str, dest_stem: Path) -> Path | None:
    """Download an image from the web for an export; None if it can't be.

    curl, not urllib: it is on every Mac, Windows 10 and later, and
    Raspberry Pi OS, and it checks certificates against the system's own,
    which a frozen Python on a Mac cannot find. Offline it fails at once.
    """
    curl = shutil.which("curl")
    if not curl:
        return None
    tmp = dest_stem.with_suffix(".download")
    try:
        r = subprocess.run(
            [curl, "-fsSL", "--max-time", "20", "--max-filesize", str(_IMAGE_MAX_BYTES),
             "-A", "Folio", "-o", str(tmp), "-w", "%{content_type}", url],
            capture_output=True, encoding="utf-8", errors="replace", timeout=30, **_no_console())
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0 or not tmp.exists():
        tmp.unlink(missing_ok=True)
        return None
    ctype = (r.stdout or "").split(";")[0].strip().lower()
    ext = _IMAGE_TYPES.get(ctype) or (Path(url.split("?")[0]).suffix.lower()
                                      if Path(url.split("?")[0]).suffix.lower() in _IMAGE_EXTS else "")
    if not ext:
        tmp.unlink(missing_ok=True)
        return None
    dest = dest_stem.with_suffix(ext)
    tmp.replace(dest)
    return dest


def _find_local_image(target: str, note_dir: Path, vault_dir: Path) -> Path | None:
    """The image file a note's ![](target) or ![[target]] means: beside the
    note, from the vault's top, or -- for a bare name, as Obsidian does --
    anywhere in the vault outside hidden folders."""
    from urllib.parse import unquote
    rel = unquote(target)
    cands = [note_dir / rel, vault_dir / rel]
    if "/" not in rel and "\\" not in rel:
        cands += [q for q in vault_dir.rglob(rel)
                  if not any(part.startswith(".") for part in q.relative_to(vault_dir).parts)][:1]
    for cand in cands:
        cand = _win_long(cand)
        if cand.is_file() and cand.suffix.lower() in _IMAGE_EXTS:
            return cand
    return None


def image_data_url(target: str, note_dir: Path, vault_dir: Path) -> str | None:
    """A note's local image as a data: URL, for the desktop editor to draw.
    Only files inside the vault, and only images of a sensible size."""
    p = _find_local_image(target, note_dir, vault_dir)
    if p is None:
        return None
    try:
        inside = Path(os.path.realpath(p)).is_relative_to(Path(os.path.realpath(vault_dir)))
        if not inside or p.stat().st_size > _IMAGE_MAX_BYTES:
            return None
        import base64
        mime = {v: k for k, v in _IMAGE_TYPES.items() if k != "image/jpg"}.get(
            ".jpg" if p.suffix.lower() == ".jpeg" else p.suffix.lower(), "image/png")
        return f"data:{mime};base64," + base64.b64encode(p.read_bytes()).decode("ascii")
    except OSError:
        return None


def _localise_images(md: str, note_dir: Path, vault_dir: Path, tmp_dir: Path) -> tuple[str, list[str]]:
    """Copy or download a note's images into the export folder.

    typst reads only files inside the export's folder, and never the web,
    so an image linked from a website or kept beside the note stops the
    whole export. Each image is fetched into tmp_dir and the note points
    at the copy. One that can't be found or downloaded is left out, so
    the essay still exports; the names left out are returned.
    """
    missing: list[str] = []
    found: dict[str, str] = {}
    n = 0

    def local(target: str) -> str | None:
        nonlocal n
        if target in found:
            return found[target]
        n += 1
        stem = tmp_dir / f"folio-image-{n}"
        data = re.match(r"data:(image/[\w.+-]+);base64,(.+)$", target, re.IGNORECASE)
        if data:
            import base64, binascii
            ext = _IMAGE_TYPES.get(data.group(1).lower())
            try:
                raw = base64.b64decode(data.group(2), validate=False)
            except (binascii.Error, ValueError):
                raw = b""
            got = None
            if ext and raw:
                got = stem.with_suffix(ext)
                got.write_bytes(raw)
        elif re.match(r"https?://", target, re.IGNORECASE):
            # A quotation mark pasted onto the end of a link (%22) is never
            # part of an image's address.
            url = re.sub(r'(?:%22|%27|["\'])+$', "", target)
            got = _fetch_image(url, stem)
        else:
            got = None
            cand = _find_local_image(target, note_dir, vault_dir)
            if cand is not None:
                got = stem.with_suffix(cand.suffix.lower())
                shutil.copyfile(cand, got)
        found[target] = got.name if got else ""
        return found[target]

    def md_image(m):
        alt, target, title = m.group(1), m.group(2), m.group(3)
        name = local(target)
        if not name:
            missing.append("an embedded image" if target.startswith("data:")
                           else target.rsplit("/", 1)[-1][:60])
            return ""
        return f"![{alt}]({name}{title})"

    def wiki_image(m):
        name = local(m.group(1).strip())
        if not name:
            missing.append(m.group(1).strip())
            return ""
        return f"![]({name})"

    md = _MD_IMAGE.sub(md_image, md)
    md = _WIKI_IMAGE.sub(wiki_image, md)
    return md, missing


# What pandoc's own typst template defines and its output calls. Folio's
# templates replace pandoc's, and the note is included as a file of its
# own, which sees nothing main.typ defines -- so these go at the top of
# the note's typst. A section break (---) is #horizontalrule from pandoc
# 3.10 and older and #divider() from 3.11; both draw the same short rule.
#
# Tables are drawn as Obsidian exports them: a thin grey grid with the
# header row in bold. pandoc's own template sets stroke: none and draws a
# rule under the header; without that setting typst drew its default
# black grid with pandoc's rule doubled on top of it.
_BODY_PRELUDE = (
    "#let horizontalrule = align(center, line(length: 50%, stroke: 0.5pt))\n"
    "#let horizontalRule = horizontalrule\n"
    "#let divider(..args) = horizontalrule\n"
    "#set table(inset: (x: 7pt, y: 5pt), stroke: 0.5pt + luma(150))\n"
    "#set table.hline(stroke: 0.5pt + luma(150))\n"
    "#show table.cell.where(y: 0): set text(weight: \"bold\")\n"
)


_PARA_START = re.compile(r"[^\s#=+\-/<\]`$|]")


def _flush_after_quotes(text: str) -> str:
    """Start the paragraph after a block quotation flush left.

    Text after a block quote usually carries on the paragraph that
    introduced it (Chicago 13.24, MLA), so it is not indented as a new
    paragraph would be. Markdown cannot tell the two apart; flush left is
    the common case. Only top-level quotes: pandoc writes them as
    `#quote(block: true)[` ... `]` at the start of a line.
    """
    lines = text.split("\n")
    out, i, in_quote = [], 0, False
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        if line.startswith("#quote(block: true)["):
            in_quote = True
            continue
        if not (in_quote and line == "]"):
            continue
        in_quote = False
        j = i
        while j < len(lines) and not lines[j].strip():
            j += 1
        if j >= len(lines) or not _PARA_START.match(lines[j]):
            continue
        k = j
        while k < len(lines) and lines[k].strip():
            k += 1
        out.extend(lines[i:j])
        out.append("#par(first-line-indent: 0pt)[" + lines[j])
        out.extend(lines[j + 1:k])
        out[-1] += "]"
        i = k
    return "\n".join(out)


def _add_body_prelude(body_path: Path) -> None:
    text = body_path.read_text(encoding="utf-8")
    body_path.write_text(_BODY_PRELUDE + _flush_after_quotes(text), encoding="utf-8")


def _flush_after_block_text(xml: str) -> str:
    """The docx twin of _flush_after_quotes: the first paragraph after a
    block quotation (pandoc's BlockText style) loses its first-line
    indent."""
    paras = list(re.finditer(r"<w:p>.*?</w:p>|<w:p [^>]*>.*?</w:p>", xml, flags=re.S))
    out, last, prev_quote = [], 0, False
    for m in paras:
        p = m.group(0)
        style = re.search(r'<w:pStyle w:val="([^"]+)"', p)
        style = style.group(1) if style else ""
        if prev_quote and style != "BlockText":
            if style in ("FirstParagraph", "BodyText") and "<w:ind " not in p:
                p = re.sub(r'(<w:pStyle w:val="[^"]+"\s*/>)', r'\1<w:ind w:firstLine="0"/>', p, count=1)
            prev_quote = False
        if style == "BlockText":
            prev_quote = True
        out.append(xml[last:m.start()])
        out.append(p)
        last = m.end()
    out.append(xml[last:])
    return "".join(out)


def _typst_error_summary(err: str, tmp_dir: str = "") -> str:
    """The line of typst's output that says what went wrong.

    typst prints the error first, then where it happened, and for anything
    inside the note itself it ends with the line that included the note --
    `include "body.typ"`, which says nothing. So: the first "error:" line,
    with the export's temporary folder taken out of any path in it.
    """
    lines = [ln.strip() for ln in err.splitlines() if ln.strip()]
    if not lines:
        return "typst ran but produced no PDF"
    first = next((ln for ln in lines if ln.lower().startswith("error:")), lines[-1])
    first = first[len("error:"):].strip() if first.lower().startswith("error:") else first
    if tmp_dir:
        for prefix in {tmp_dir, str(Path(tmp_dir).resolve())}:
            first = first.replace(prefix.rstrip("/\\") + os.sep, "").replace(prefix.rstrip("/\\") + "/", "")
    # A missing image says which, in the note's own words.
    m = re.match(r"file not found \(searched at (.+)\)$", first)
    if m:
        first = f"file not found: {Path(m.group(1)).name}"
    return first[:110]


def _wants_endnotes(yaml: dict) -> bool:
    """notes: endnotes on a Chicago note. Only the Chicago template sets
    notes either way; for anything else the key means nothing."""
    return (str(yaml.get("style", "")).strip().lower() in ("chicago", "turabian")
            and str(yaml.get("notes", "")).strip().lower() == "endnotes")


def _typst_wrapper(yaml: dict, body_name: str, font: str = "") -> str:
    """Source for the main .typ: configure the template, include the body.

    Pure string generation -- no filesystem, no subprocess -- so the
    template wiring stays testable without typst installed. font is the
    desktop's export font; passed only when chosen, so a deck's main.typ
    is unchanged.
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
    if font:
        fields.append(("font", font))
    if _wants_endnotes(yaml):
        fields.append(("notes", "endnotes"))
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


# The styles Folio bundles, as the desktop's Document details offers them.
# A note names one by file name (csl: apa.csl), which every device finds
# in its own csl/ folder.
BUNDLED_CSLS = [
    ("chicago-notes-bibliography.csl", "Chicago 18th: notes and bibliography"),
    ("chicago-shortened-notes-bibliography.csl", "Chicago 18th: shortened notes"),
    ("chicago-author-date.csl", "Chicago 18th: author-date"),
    ("modern-language-association.csl", "MLA 9th"),
    ("apa.csl", "APA 7th"),
    ("society-of-biblical-literature-fullnote-bibliography.csl", "SBL 2nd: notes"),
]


def bundled_csls() -> list:
    """[(file, label)] for the bundled styles present on this device."""
    return [(f, label) for f, label in BUNDLED_CSLS if (_CSL_DIR / f).is_file()]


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

# Pandoc's Markdown, less its "example lists": with them on, a line that
# is only "@key." -- a footnote that is just a citation, say -- is read as
# an empty numbered list item, and the citation vanishes. Nobody writes
# example lists in Folio.
_PANDOC_MARKDOWN = "markdown-example_lists"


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
                 vault_dir / "sources" / name, vault_dir / name, _CSL_DIR / name):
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


# ── .bib details and Chicago citations (the desktop's citation picker) ──
#
# The deck reads only citekeys (parse_bib_lightweight): a full parse of an
# 800-entry Zotero library is wasted work on a Pi Zero for a list that
# shows keys. The desktop shows titles, authors and years, and inserts
# notes and bibliography entries in Chicago notes-bibliography, 18th
# edition -- the edition of the bundled CSL that exports use.

_TEX_ACCENTS = {"'": "\u0301", "`": "\u0300", "^": "\u0302", '"': "\u0308", "~": "\u0303",
                "=": "\u0304", ".": "\u0307", "u": "\u0306", "v": "\u030c", "H": "\u030b",
                "c": "\u0327", "k": "\u0328", "r": "\u030a"}
_TEX_SYMBOLS = {"ss": "ß", "ae": "æ", "AE": "Æ", "oe": "œ", "OE": "Œ", "o": "ø", "O": "Ø",
                "aa": "å", "AA": "Å", "l": "ł", "L": "Ł", "i": "ı", "j": "ȷ"}


def _tex_to_text(s: str) -> str:
    """BibTeX field text as plain Unicode: accents composed, case-
    protecting braces and formatting commands dropped."""
    import unicodedata

    def accent(m):
        base = m.group(2) or m.group(3) or ""
        base = _TEX_SYMBOLS.get(base, base)
        return unicodedata.normalize("NFC", base + _TEX_ACCENTS[m.group(1)]) if base else ""
    s = re.sub(r"\\(?:emph|textit|textbf|textsc|textrm|textsf|texttt|mkbibquote|enquote|url)(?![A-Za-z])\s*", "", s)
    # \'e, \"{o}; a letter command (\c, \v) needs a brace or space after it.
    s = re.sub(r"\\(['`^\"~=.])\s*(?:\{\\?([A-Za-z]{1,2})\}|\\?([A-Za-z]))", accent, s)
    s = re.sub(r"\\([uvHckr])(?:\s*\{\\?([A-Za-z]{1,2})\}|\s+\\?([A-Za-z]))", accent, s)
    s = re.sub(r"\\(ss|ae|AE|oe|OE|aa|AA|o|O|l|L|i|j)(?![A-Za-z])\s*", lambda m: _TEX_SYMBOLS[m.group(1)], s)
    s = s.replace("\\&", "&").replace("\\%", "%").replace("\\$", "$").replace("\\_", "_").replace("\\#", "#")
    s = re.sub(r"\\[A-Za-z]+\s*", "", s)
    s = s.replace("{", "").replace("}", "").replace("~", "\u00a0")
    s = s.replace("---", "\u2014").replace("--", "\u2013").replace("``", "\u201c").replace("''", "\u201d")
    return re.sub(r"\s+", " ", s).strip()


def _bib_entry_fields(body: str) -> dict:
    """{field: raw value, braces and all} for one entry's source."""
    fields = {}
    m = re.match(r"@\s*[A-Za-z]+\s*[{(]\s*[^,\s}]*\s*,?", body)
    i = m.end() if m else 0
    n = len(body)
    while i < n:
        fm = re.compile(r"[\s,]*([A-Za-z][\w:.+-]*)\s*=\s*").match(body, i)
        if not fm:
            break
        name, j = fm.group(1).lower(), fm.end()
        parts = []
        while True:                       # value # value # ...
            end = _bib_value_end(body, j)
            if end is None:
                return fields
            v = body[j:end].strip()
            if v[:1] in "{\"" and len(v) >= 2:
                v = v[1:-1]
            parts.append(v)
            k = end
            while k < n and body[k] in " \t\r\n":
                k += 1
            if k < n and body[k] == "#":
                j = k + 1
                while j < n and body[j] in " \t\r\n":
                    j += 1
                continue
            break
        fields.setdefault(name, "".join(parts))
        i = end
    return fields


def _bib_names(raw: str) -> list:
    """[(first, last)] from a BibTeX name list. A braced name -- {World
    Health Organization} -- is one corporate name, kept whole as last."""
    names, depth, cur, i = [], 0, "", 0
    while i < len(raw):
        c = raw[i]
        depth += c == "{"
        depth -= c == "}"
        if depth == 0 and re.match(r"\s+and\s+", raw[i:], re.I) and cur.strip():
            names.append(cur)
            cur = ""
            i += re.match(r"\s+and\s+", raw[i:], re.I).end()
            continue
        cur += c
        i += 1
    if cur.strip():
        names.append(cur)
    out = []
    for nm in names:
        nm = nm.strip()
        if nm.startswith("{") and nm.endswith("}") and "," not in nm:
            out.append(("", _tex_to_text(nm)))
        elif "," in nm:
            parts = [p.strip() for p in nm.split(",")]
            out.append((_tex_to_text(parts[-1]), _tex_to_text(parts[0])))
        else:
            words = _tex_to_text(nm).split(" ")
            out.append((" ".join(words[:-1]), words[-1]))
    return [(f, l) for f, l in out if l or f]


def _full(n):
    return f"{n[0]} {n[1]}".strip()


def _inverted(n):
    return f"{n[1]}, {n[0]}" if n[0] else n[1]


def _join_list(items):
    if len(items) < 3:
        return " and ".join(items)
    return ", ".join(items[:-1]) + ", and " + items[-1]


def _note_names(names):
    """CMOS 18 (14.76): one or two authors in a note; three or more, the
    first and et al."""
    if len(names) >= 3:
        return _full(names[0]) + " et al."
    return _join_list([_full(n) for n in names])


def _short_names(names):
    if len(names) >= 3:
        return names[0][1] + " et al."
    return _join_list([n[1] for n in names])


def _bib_names_text(names):
    """Last, First, First Last, and First Last -- the first name inverted.
    CMOS 18 (13.78): up to six names; seven or more, the first three and
    et al."""
    if not names:
        return ""
    if len(names) > 6:
        return _inverted(names[0]) + ", " + ", ".join(_full(n) for n in names[1:3]) + ", et al."
    first = _inverted(names[0])
    if len(names) == 1:
        return first
    rest = [_full(n) for n in names[1:]]
    return first + ", " + "".join(r + ", " for r in rest[:-1]) + "and " + rest[-1]


def _ordinal_edition(ed: str) -> str:
    if ed.isdigit():
        n = int(ed)
        suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
        return f"{n}{suffix} ed."
    return ed if ed.lower().endswith("ed.") else f"{ed} ed."


def _quoted(title: str, punct: str) -> str:
    """“Title,” -- the punctuation inside, unless the title ends in its own."""
    return f"\u201c{title}\u201d" if title[-1:] in "?!" else f"\u201c{title}{punct}\u201d"


def _italic(title: str) -> str:
    return f"*{title}*" if title else ""


def _end(s: str) -> str:
    """Finish with one period, not two."""
    s = s.rstrip()
    return s if s.endswith((".", "?", "!", ".\u201d", "?\u201d", "!\u201d", "?*", "!*")) else s + "."


def _short_title(e: dict) -> str:
    if e.get("shorttitle"):
        return e["shorttitle"]
    t = re.split(r"[:?!]\s", e["title"] + " ", maxsplit=1)[0].strip()
    words = t.split(" ")
    return " ".join(words[:4]) if len(words) > 5 else t


_ARTICLE_TYPES = {"article"}
_PART_TYPES = {"incollection", "inbook", "inproceedings", "conference"}
_THESIS_TYPES = {"thesis", "phdthesis", "mastersthesis"}


def _thesis_kind(e, capital):
    """PhD diss., Master’s thesis or Thesis; lower case inside a note."""
    kind = {"phdthesis": "PhD diss.", "mastersthesis": "Master\u2019s thesis"}.get(e["type"], "")
    if not kind:
        t = (e.get("thesistype") or "").lower()
        kind = ("PhD diss." if "phd" in t or "doctor" in t
                else "Master\u2019s thesis" if "master" in t else "Thesis")
    if not capital and not kind.startswith("PhD"):
        kind = kind[0].lower() + kind[1:]
    return kind


def _pub(e) -> str:
    """Publisher, Year -- whichever there are. CMOS 18 drops the place of
    publication (14.129)."""
    return ", ".join(x for x in (e.get("publisher", ""), e.get("year", "")) if x)


def chicago_note(e: dict) -> str:
    """A full first note, CMOS 18 notes-bibliography."""
    who = _note_names(e["authors"])
    eds = e["editors"]
    if not who and eds and e["type"] not in _PART_TYPES:
        who = _note_names(eds) + (", eds." if len(eds) > 1 else ", ed.")
    lead = f"{who}, " if who else ""
    t = e["title"]
    if e["type"] in _ARTICLE_TYPES:
        s = lead + _quoted(t, ",")
        if e.get("journal"):
            s += f" {_italic(e['journal'])}"
            if e.get("volume"):
                s += f" {e['volume']}"
            if e.get("number"):
                s += f", no. {e['number']}"
            if e.get("year"):
                s += f" ({e['year']})"
            if e.get("pages"):
                s += f": {e['pages']}"
        elif e.get("year"):
            s += f" {e['year']}"
        return _end(s)
    if e["type"] in _PART_TYPES:
        s = lead + _quoted(t, ",")
        if e.get("booktitle"):
            s += f" in {_italic(e['booktitle'])}"
            if eds:
                s += f", ed. {_note_names(eds)}"
        if _pub(e):
            s += f" ({_pub(e)})"
        if e.get("pages"):
            s += f", {e['pages']}"
        return _end(s)
    if e["type"] in _THESIS_TYPES:
        inst = e.get("school") or e.get("institution") or e.get("publisher", "")
        bits = ", ".join(x for x in (_thesis_kind(e, False), inst, e.get("year", "")) if x)
        return _end(lead + f"\u201c{t}\u201d ({bits})")
    s = lead + _italic(t)
    if e.get("edition"):
        s += f", {_ordinal_edition(e['edition'])}"
    if _pub(e):
        s += f" ({_pub(e)})"
    if e.get("url") and not e.get("publisher"):
        s += f", {e['url']}"
    return _end(s)


def chicago_short_note(e: dict) -> str:
    """A shortened note: Last, *Short Title*."""
    names = e["authors"] or e["editors"]
    lead = f"{_short_names(names)}, " if names else ""
    st = _short_title(e)
    if e["type"] in _ARTICLE_TYPES | _PART_TYPES | _THESIS_TYPES:
        return lead + _quoted(st, ".")
    return _end(lead + _italic(st))


def chicago_bibliography(e: dict) -> str:
    """A bibliography entry, CMOS 18 notes-bibliography."""
    names = e["authors"]
    eds = e["editors"]
    if names:
        lead = _end(_bib_names_text(names)) + " "
    elif eds and e["type"] not in _PART_TYPES:
        lead = _bib_names_text(eds) + (", eds. " if len(eds) > 1 else ", ed. ")
    else:
        lead = ""
    t = e["title"]
    doi = f" https://doi.org/{e['doi']}." if e.get("doi") else (f" {e['url']}." if e.get("url") else "")
    if e["type"] in _ARTICLE_TYPES:
        s = lead + _quoted(t, ".")
        if e.get("journal"):
            s += f" {_italic(e['journal'])}"
            if e.get("volume"):
                s += f" {e['volume']}"
            if e.get("number"):
                s += f", no. {e['number']}"
            if e.get("year"):
                s += f" ({e['year']})"
            if e.get("pages"):
                s += f": {e['pages']}"
            s = _end(s)
        return s + doi
    if e["type"] in _PART_TYPES:
        s = lead + _quoted(t, ".")
        if e.get("booktitle"):
            s += f" In {_italic(e['booktitle'])}"
            if eds:
                s += f", edited by {_join_list([_full(n) for n in eds])}"
            if e.get("pages"):
                s += f", {e['pages']}"
            s = _end(s)
        if _pub(e):
            s += f" {_end(_pub(e))}"
        return s
    if e["type"] in _THESIS_TYPES:
        inst = e.get("school") or e.get("institution") or e.get("publisher", "")
        return lead + _quoted(t, ".") + " " + _end(", ".join(
            x for x in (_thesis_kind(e, True), inst, e.get("year", "")) if x))
    s = lead + _end(_italic(t))
    if e.get("edition"):
        s += f" {_ordinal_edition(e['edition'])}"
    if _pub(e):
        s += f" {_end(_pub(e))}"
    return s + (doi if not e.get("publisher") else "")


def parse_bib_details(text: str) -> list:
    """Every entry of a .bib with what the desktop's picker shows and
    inserts: {key, type, title, authors, year, note, short, bib}."""
    out = []
    for kind, key, body in _bib_blocks(text):
        if not key or kind in _BIB_GLOBALS or kind == "comment":
            continue
        f = _bib_entry_fields(body)
        clean = {k: _tex_to_text(v) for k, v in f.items() if k not in ("author", "editor", "url", "doi")}
        for k in ("url", "doi"):          # ~ and -- are literal in an address
            if k in f:
                clean[k] = re.sub(r"\\([_%#&~$])", r"\1", f[k]).replace("{", "").replace("}", "").strip()
        year = clean.get("year") or ""
        if not re.fullmatch(r"\d{4}", year):
            ym = re.search(r"\d{4}", year or clean.get("date", ""))
            year = ym.group(0) if ym else ""
        e = {
            "type": kind, "title": clean.get("title", "").rstrip("."),
            "authors": _bib_names(f.get("author", "")), "editors": _bib_names(f.get("editor", "")),
            "year": year,
            "journal": clean.get("journal") or clean.get("journaltitle", ""),
            "booktitle": clean.get("booktitle", ""), "publisher": clean.get("publisher", ""),
            "address": clean.get("address") or clean.get("location", ""),
            "volume": clean.get("volume", ""), "number": clean.get("number") or clean.get("issue", ""),
            "pages": re.sub(r"\s*(?:\u2013|-)+\s*", "\u2013", clean.get("pages", "")),
            "edition": clean.get("edition", ""), "url": clean.get("url", ""), "doi": clean.get("doi", ""),
            "school": clean.get("school", ""), "institution": clean.get("institution", ""),
            "thesistype": clean.get("type", ""), "shorttitle": clean.get("shorttitle", ""),
        }
        people = e["authors"] or e["editors"]
        out.append({
            "key": key, "type": kind, "title": e["title"] or key, "year": year,
            "authors": " and ".join(_inverted(n) for n in people),
            "note": chicago_note(e), "short": chicago_short_note(e), "bib": chicago_bibliography(e),
        })
    return out


def _find_bib_file(vault_dir: Path) -> Optional[Path]:
    """Find a .bib file: the one chosen in Settings (desktop) or Options
    (deck), else the first in the vault's sources/ folder, else anywhere
    in the vault.

    A chosen file is returned even if it has gone missing, so the picker
    says so rather than quietly using some other .bib.
    """
    chosen = str(_load_config().get("bib_file") or "").strip()
    if chosen:
        return Path(chosen).expanduser()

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


# ── Citation details, shared by the desktop's picker and the deck's ──


def fold_accents(s: str) -> str:
    """s without accents, for searching: "Abel" finds "Ábel"."""
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFKD", s)
                   if not unicodedata.combining(c))


def _bib_details_cache_path() -> Path:
    return _config_root("folio") / "bib-details.json"


def load_bib_details(bib_path: Path) -> list:
    """parse_bib_details for a .bib file, kept on disk until the file
    changes. A full parse of a Zotero library takes seconds on a Pi Zero;
    reading the saved result back takes a fraction of one."""
    st = bib_path.stat()
    stamp = [str(bib_path), st.st_mtime_ns, st.st_size, 1]
    cache = _bib_details_cache_path()
    try:
        saved = json.loads(cache.read_text(encoding="utf-8"))
        if saved.get("stamp") == stamp and isinstance(saved.get("entries"), list):
            return saved["entries"]
    except (OSError, ValueError, AttributeError):
        pass
    entries = parse_bib_details(bib_path.read_text(encoding="utf-8-sig", errors="replace"))
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache.with_suffix(".tmp")
        data = json.dumps({"stamp": stamp, "entries": entries}, ensure_ascii=False)
        tmp.write_text(data, encoding="utf-8")
        os.replace(tmp, cache)
    except OSError:
        pass                    # only a cache: the next open parses again
    return entries


def citation_history() -> list:
    """Citekeys inserted most recently, newest first."""
    h = _load_config().get("citation_history")
    return [k for k in h if isinstance(k, str)] if isinstance(h, list) else []


def record_citation_use(key: str) -> None:
    """Put a citekey at the front of the recent list (100 kept)."""
    cfg = _load_config()
    old = cfg.get("citation_history")
    old = old if isinstance(old, list) else []
    cfg["citation_history"] = [key] + [k for k in old if k != key][:99]
    _save_config(cfg)


def in_inline_note(text: str, pos: int) -> bool:
    """Whether pos is inside an inline footnote, ^[ ... ]."""
    depth = 0
    for i in range(pos - 1, -1, -1):
        c = text[i]
        if c == "\n" and i > 0 and text[i - 1] == "\n":
            return False                    # a paragraph break ends it
        if c == "]":
            depth += 1
        elif c == "[":
            if depth == 0:
                return i > 0 and text[i - 1] == "^"
            depth -= 1
    return False


def citation_text(kind: str, key: str, details: Optional[dict], text: str, pos: int) -> str:
    """What inserting a citation puts at pos: "key" the bare @key; "note"
    and "short" a full or short Chicago footnote, as an inline note unless
    pos is already inside one; "bib" a bibliography entry."""
    if kind == "key" or not details:
        return f"@{key}"
    if kind == "bib":
        return details["bib"]
    body = details["note" if kind == "note" else "short"]
    return body if in_inline_note(text, pos) else f"^[{body}]"


class NoteTitles:
    """Each note's frontmatter title, read from the head of its file and
    kept until the file changes."""

    def __init__(self):
        self._seen = {}             # path -> (mtime, title)

    def get(self, e: "Entry") -> str:
        key = str(e.path)
        hit = self._seen.get(key)
        if hit and hit[0] == e.modified:
            return hit[1]
        title = ""
        try:
            with open(_win_long(e.path), "r", encoding="utf-8",
                      errors="replace", newline="") as f:
                head = f.read(8192).replace("\r\n", "\n")
            title = parse_yaml_frontmatter(head).get("title", "").strip()
        except OSError:
            pass
        self._seen[key] = (e.modified, title)
        return title

    def filter(self, entries: list, query: str) -> list:
        """fuzzy_filter_entries, matching titles as well as names."""
        return _ranked(entries, query, lambda e: f"{self.get(e)} {e.name}".strip())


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


def _para_count(text):
    """Count paragraphs in text (excluding YAML frontmatter)."""
    body = re.sub(r"^---\n.*?\n---\n?", "", text, count=1, flags=re.DOTALL)
    return sum(1 for p in re.split(r"\n\s*\n", body) if p.strip())


_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_NOTE_DEF_RE = re.compile(r"^\[\^[^\]\s]+\]:[^\n]*(?:\n(?:[ \t]+\S[^\n]*|[ \t]*(?=\n[ \t]+\S)))*", re.M)


def _word_counts(text):
    """Words in the body and in the footnotes, leaving out the frontmatter
    and comments -- what a word limit counts, and what it usually doesn't.

    Footnotes are ^[inline notes] and [^label]: definitions (with their
    indented continuation lines); a [^label] reference counts as nothing.
    Returns (body, notes).
    """
    body = re.sub(r"^---\n.*?\n---\n?", "", text, count=1, flags=re.DOTALL)
    body = _COMMENT_RE.sub(" ", body)
    notes = []

    def take_def(m):
        notes.append(re.sub(r"^\[\^[^\]\s]+\]:", "", m.group()))
        return " "
    body = _NOTE_DEF_RE.sub(take_def, body)
    out, i, n = [], 0, len(body)
    while i < n:
        c = body[i]
        if c == "\\":
            out.append(body[i:i + 2]); i += 2; continue
        if c == "^" and i + 1 < n and body[i + 1] == "[":
            depth, j = 0, i + 1
            while j < n:
                if body[j] == "\\":
                    j += 2; continue
                if body[j] == "[":
                    depth += 1
                elif body[j] == "]":
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            if j < n:
                notes.append(body[i + 2:j])
                out.append(" ")
                i = j + 1
                continue
        out.append(c); i += 1
    body = re.sub(r"\[\^[^\]\s]+\]", "", "".join(out))
    return len(body.split()), sum(len(t.split()) for t in notes)


def _word_count(text):
    """Count words in text (excluding YAML frontmatter)."""
    body = re.sub(r"^---\n.*?\n---\n?", "", text, count=1, flags=re.DOTALL)
    return len(body.split())


def _list_continuation(line):
    """Smart-list-continuation rule for a logical line.

    Returns:
      None            -- not a list item; Enter should insert a plain newline.
      (True, keep)    -- an *empty* item or quote line (marker only); Enter
                         should replace the line with `keep` -- "" to leave
                         a list; "\n" to leave a quote, so a blank line
                         keeps the next paragraph out of it (Markdown would
                         run it into the quote); "> " to leave a list inside
                         a quote but stay in the quote.
      (False, prefix) -- a line with content; Enter should start the next
                         with `prefix` (indent + marker, number bumped,
                         tasks reset to unchecked, > kept for a quote).
    """
    # Block quote: "> text" continues with "> "; an empty "> " ends it. A
    # list inside the quote continues as a list, inside the quote.
    m = re.match(r"^(\s*(?:>[ \t]?)+)(.*)$", line)
    if m:
        quote, rest = m.groups()
        if not quote.endswith((" ", "\t")):
            quote += " "
        inner = _list_continuation(rest)
        if inner is None:
            return (True, "\n") if rest.strip() == "" else (False, quote)
        return (True, quote) if inner[0] else (False, quote + inner[1])
    # Task item (bullet + checkbox) -- check before the plain-bullet rule.
    m = re.match(r"^(\s*)([-*+])\s+\[[ xX]\]\s*(.*)$", line)
    if m:
        indent, bullet, content = m.groups()
        if content.strip() == "":
            return (True, "")
        return (False, f"{indent}{bullet} [ ] ")
    # Bullet item (requires whitespace after the marker, so "---" / "-" don't match).
    m = re.match(r"^(\s*)([-*+])\s+(.*)$", line)
    if m:
        indent, bullet, content = m.groups()
        if content.strip() == "":
            return (True, "")
        return (False, f"{indent}{bullet} ")
    # Numbered item ("1. " or "1) ").
    m = re.match(r"^(\s*)(\d+)([.)])\s+(.*)$", line)
    if m:
        indent, num, sep, content = m.groups()
        if content.strip() == "":
            return (True, "")
        return (False, f"{indent}{int(num) + 1}{sep} ")
    return None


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


# ════════════════════════════════════════════════════════════════════════
#  Application
# ════════════════════════════════════════════════════════════════════════


_FRONTMATTER_PROPS = ["title", "subtitle", "author", "instructor", "course", "date", "spacing", "style"]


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


def _open_externally(path) -> bool:
    """Hand a file to the desktop's default application."""
    if sys.platform == "darwin":
        cmd = ["open", str(path)]
    elif sys.platform == "win32":
        # os.startfile is the shell's own "open": no cmd.exe, so no console
        # window to take the keyboard from Folio and keep it.
        try:
            os.startfile(str(path))  # type: ignore[attr-defined]
            return True
        except OSError:
            return False
    else:
        cmd = ["xdg-open", str(path)]
    try:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, **_no_console())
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
                         stderr=subprocess.DEVNULL, **_no_console())
        return True
    except (OSError, ValueError):
        return False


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


async def export_note(storage, entry, content, export_format, pdf_engine_setting, notify,
                      export_font: str = "", pages_only: bool = False, preview: bool = False):
    """Export the note at entry, whose text is content, as "pdf" or "docx".

    Returns the exported file's path, or None when it did not export --
    in which case notify has been told why. notify(message, duration=None)
    reports progress and the outcome; a duration marks a progress message
    meant to stay up until the next one replaces it.

    pdf_engine_setting is the Options choice ("typst" or "libreoffice");
    _pdf_engine decides from it and the note's own frontmatter.

    pages_only lays the note out as its PDF would be and returns the
    number of pages instead, writing nothing to the exports folder and
    logging nothing -- for the desktop's page count. Always through
    typst; None if typst or pandoc can't do it.

    preview does the same, but returns the pages themselves, each as SVG
    -- the desktop's export preview.
    """
    pages_only = pages_only or preview
    if not entry:
        return None
    # Export to a flat file named only for the note itself, dropping
    # any subfolder path (entry.name may be "folder/sub/note"). This
    # keeps exports in the flat pdf/ and docx/ dirs the browser scans.
    safe_name = entry.path.stem or "export"
    loop = asyncio.get_running_loop()

    yaml = parse_yaml_frontmatter(content)
    pandoc = detect_pandoc()
    if not pandoc:
        notify("Pandoc not found. Install pandoc for export.")
        return None

    # PDF has two engines; docx only ever goes through pandoc. Both
    # land at the same export_dir, so only the middle of the pipeline
    # differs.
    engine = (_pdf_engine(yaml, pdf_engine_setting)
              if export_format == "pdf" else "libreoffice")
    if pages_only:
        # Counted as typst lays it out; a note that asks for LibreOffice
        # would come out differently, so it gets no count rather than a
        # wrong one.
        if engine != "typst":
            return None
    export_dir = (storage.pdf_dir if export_format == "pdf"
                  else storage.docx_dir)

    typst = libreoffice = ref_doc = template = None
    if engine == "typst":
        typst = detect_typst()
        if not typst:
            notify("typst not found for PDF export.")
            return None
        template = _TEMPLATES_DIR / _template_name(yaml)
        if not template.is_file():
            notify(f"Missing export template: {template.name}")
            return None
    else:
        # pandoc's docx writer needs the reference doc for styling,
        # whether the docx is the deliverable or just LibreOffice's input.
        ref_doc = resolve_reference_doc(yaml)
        if not ref_doc:
            notify("No reference .docx found in refs/ directory.")
            return None
        if export_format == "pdf":
            libreoffice = detect_libreoffice()
            if not libreoffice:
                notify("LibreOffice not found for PDF export.")
                return None

    def _fmt_dest(p):
        # Show where the export landed so it's findable. Prefer a
        # ~-relative path (shorter, recognizable); fall back to absolute.
        try:
            return "~/" + str(p.relative_to(Path.home()))
        except ValueError:
            return str(p)

    images_missing: list = []

    def _exported(path):
        left_out = ""
        if images_missing:
            k = len(images_missing)
            left_out = (f" — {k} image{'s' if k > 1 else ''} left out "
                        f"(couldn't be found or downloaded: {', '.join(images_missing[:3])})")
        notify(f"Exported: {_fmt_dest(path)}{left_out}")
        return path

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
        if pages_only:
            return None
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
            log_dir = storage.vault_dir / ".folio"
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
            return str(log.relative_to(storage.vault_dir))
        except OSError:
            return None

    # The export target dir must be writable. It can be read-only on
    # some setups (e.g. Syncthing-managed folders) -- LibreOffice/pandoc
    # then fail with an I/O access-denied error. Repair it, or report
    # clearly rather than failing deep in a subprocess.
    if not pages_only and not _ensure_writable(export_dir):
        notify(f"Export folder not writable: {_fmt_dest(export_dir)}")
        return None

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
            bib_src = (_resolve_bib_path(yaml, storage.vault_dir)
                       if "bibliography" in yaml else None)
            # A note that asks for a bibliography and does not get
            # one must not export anyway. Without --citeproc pandoc
            # emits bare #cite() calls, Typst rejects them with "the
            # document does not contain a bibliography", and that
            # message names neither the missing file nor the reason
            # -- after however long the export took to get there.
            if "bibliography" in yaml and not bib_src:
                notify("bibliography: not found — "
                    + str(yaml.get("bibliography", ""))[-46:])
                return None

            csl_src = _resolve_csl_path(yaml, storage.vault_dir)

            # Hand pandoc the body only. The template gets its metadata
            # from Journal's own parse, so pandoc has no need of the
            # frontmatter -- and feeding it the block only exposes the
            # export to pandoc's strict YAML parser, which rejects the
            # unquoted colons that academic titles are full of.
            body_md = Path(tmp_dir) / "body.md"
            body_text = _strip_frontmatter(content)
            if "![" in body_text:
                notify("Exporting… gathering images", duration=_PROGRESS_SHOWN)
                body_text, images_missing = await loop.run_in_executor(
                    None, _localise_images, body_text, entry.path.parent,
                    storage.vault_dir, Path(tmp_dir))
            await loop.run_in_executor(
                None, lambda: body_md.write_text(
                    _wrap_bibliography(body_text), encoding="utf-8"))

            body_path = Path(tmp_dir) / "body.typ"
            # Announced before the preparation, not after it. Reading
            # and filtering an 800-entry library takes a second on a
            # writerdeck, and a UI that goes quiet first looks frozen
            # rather than busy.
            notify("Exporting… (1/2) Running pandoc"
                + (" — bibliography, this can take a few minutes"
                   if bib_src else ""),
                duration=_PROGRESS_SHOWN)
            pandoc_args = [pandoc, str(body_md)]
            reader = _PANDOC_MARKDOWN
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
                reader += "-citations"
            pandoc_args += ["--from", reader]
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
                             else _PANDOC_TIMEOUT), **_no_console()))
            if rts and _rts_rejected(result):
                for f in rts:
                    pandoc_args.remove(f)
                result = await loop.run_in_executor(
                    None, lambda: subprocess.run(
                        pandoc_args, capture_output=True, text=True,
                        timeout=(_PANDOC_CITE_TIMEOUT if bib_src
                                 else _PANDOC_TIMEOUT), **_no_console()))
            if result.returncode != 0 or not body_path.exists():
                err = (result.stderr or result.stdout or "").strip()
                tail = err.splitlines()[-1][:70] if err else "no output file produced"
                log = _log_export_error("pandoc", pandoc_args, result)
                suffix = f" (see {log})" if log else ""
                if result.returncode == -9:
                    tail = "pandoc was killed (out of memory?)"
                notify(f"Export failed (pandoc): {tail}{suffix}")
                return None
            await loop.run_in_executor(None, _add_body_prelude, body_path)

            # Assemble a self-contained Typst project in the temp dir so
            # typst's default root confinement is satisfied without
            # granting it access to the vault.
            def _assemble():
                shutil.copy(template, Path(tmp_dir) / "folio.typ")
                main = _typst_wrapper(yaml, "body.typ", export_font)
                if pages_only and not preview:
                    # Every page marks itself; the highest mark is the
                    # page count, title page and notes pages included.
                    main = ("#set page(foreground: context [#metadata(here().page()) <folio-page>])\n"
                            + main)
                (Path(tmp_dir) / "main.typ").write_text(main, encoding="utf-8")

            await loop.run_in_executor(None, _assemble)
            # --font-path, so the bundled faces are found whether or
            # not the machine has any fonts of its own. Without it a
            # minimal writerdeck misses every family the template asks
            # for and typst quietly substitutes its own default.
            typst_args = [typst, "compile", "--root", tmp_dir]
            typst_args += await loop.run_in_executor(
                None, _typst_font_args, typst)
            if pages_only and not preview:
                q = [typst, "query", "--root", tmp_dir] + typst_args[4:] + [
                    str(Path(tmp_dir) / "main.typ"), "<folio-page>", "--field", "value"]
                result = await loop.run_in_executor(
                    None, lambda: subprocess.run(
                        q, capture_output=True, text=True,
                        timeout=(_RENDER_CITE_TIMEOUT if bib_src
                                 else _RENDER_TIMEOUT), **_no_console()))
                if result.returncode != 0:
                    return None
                try:
                    return max(json.loads(result.stdout) or [0])
                except (ValueError, TypeError):
                    return None
            if preview:
                out = Path(tmp_dir) / "preview"
                out.mkdir()
                svg = [typst, "compile", "--root", tmp_dir] + typst_args[4:] + [
                    "--format", "svg", str(Path(tmp_dir) / "main.typ"), str(out / "{0p}.svg")]
                result = await loop.run_in_executor(
                    None, lambda: subprocess.run(
                        svg, capture_output=True, text=True,
                        timeout=(_RENDER_CITE_TIMEOUT if bib_src
                                 else _RENDER_TIMEOUT), **_no_console()))
                if result.returncode != 0:
                    return None
                return [f.read_text(encoding="utf-8") for f in sorted(out.glob("*.svg"))]
            typst_args += [str(Path(tmp_dir) / "main.typ"), str(pdf_path)]
            notify("Exporting… (2/2) Rendering PDF", duration=_PROGRESS_SHOWN)
            result = await loop.run_in_executor(
                None, lambda: subprocess.run(
                    typst_args, capture_output=True, text=True,
                    timeout=(_RENDER_CITE_TIMEOUT if bib_src
                             else _RENDER_TIMEOUT), **_no_console()))
            if result.returncode != 0 or not pdf_path.exists():
                err = (result.stderr or result.stdout or "").strip()
                tail = _typst_error_summary(err, tmp_dir)
                log = _log_export_error("typst", typst_args, result)
                suffix = f" (see {log})" if log else ""
                notify(f"Export failed (typst): {tail}{suffix}")
                return None
            return _exported(pdf_path)

        lua_code = _generate_lua_filter(yaml)
        # Same reason as source.md: the filter interpolates title and
        # author straight from the note's frontmatter, so one accented
        # name is enough to fail on a cp1252 default.
        await loop.run_in_executor(
            None, lambda: lua_path.write_text(lua_code, encoding="utf-8"))

        if export_font:
            ref_doc = await loop.run_in_executor(
                None, _reference_doc_with_font, ref_doc, export_font, lua_path.parent)
        pandoc_args = [
            pandoc, str(md_path), "--standalone", "--from", _PANDOC_MARKDOWN,
            f"--reference-doc={ref_doc}", f"--lua-filter={lua_path}",
        ]
        if "bibliography" in yaml and not _resolve_bib_path(
                yaml, storage.vault_dir):
            # Same reasoning as the Typst path; here the citation
            # degrades to a literal [@key] in the finished document
            # rather than failing, which is quieter and worse.
            notify("bibliography: not found — "
                + str(yaml.get("bibliography", ""))[-46:])
            return None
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
            bib_src = _resolve_bib_path(yaml, storage.vault_dir)
            if bib_src:
                rts = list(_PANDOC_RTS)
                pandoc_args[1:1] = rts
                bib_use = await loop.run_in_executor(
                    None, lambda: _narrow_bib(bib_src, content, tmp_dir))
                pandoc_args.append(f"--bibliography={bib_use}")
            csl_src = _resolve_csl_path(yaml, storage.vault_dir)
            if csl_src:
                pandoc_args.append(f"--csl={csl_src}")
        if _wants_endnotes(yaml):
            endnotes_lua = Path(tmp_dir) / "endnotes.lua"
            await loop.run_in_executor(
                None, lambda: endnotes_lua.write_text(_LUA_ENDNOTES, encoding="utf-8"))
            # After --citeproc, which turns citations into notes first.
            pandoc_args.append(f"--lua-filter={endnotes_lua}")
        pandoc_args.extend(["-o", str(docx_path)])

        steps = "1/3" if export_format == "pdf" else "1/2"
        cite = "--citeproc" in pandoc_args
        tmo = _PANDOC_CITE_TIMEOUT if cite else _PANDOC_TIMEOUT
        result = await loop.run_in_executor(
            None, lambda: subprocess.run(
                pandoc_args, capture_output=True, text=True, timeout=tmo, **_no_console()))
        if cite and _rts_rejected(result):
            for f in _PANDOC_RTS:
                if f in pandoc_args:
                    pandoc_args.remove(f)
            result = await loop.run_in_executor(
                None, lambda: subprocess.run(
                    pandoc_args, capture_output=True, text=True,
                    timeout=tmo, **_no_console()))
        # Trust the output file, not just the exit code: a tool can
        # exit 0 yet write nothing. Surface the real error so silent
        # failures on minimal devices become visible.
        if result.returncode != 0 or not docx_path.exists():
            err = (result.stderr or result.stdout or "").strip()
            tail = err.splitlines()[-1][:70] if err else "no output file produced"
            log = _log_export_error("pandoc", pandoc_args, result)
            suffix = f" (see {log})" if log else ""
            notify(f"Export failed (pandoc): {tail}{suffix}")
            return None

        steps = "2/3" if export_format == "pdf" else "2/2"
        notify(f"Exporting\u2026 ({steps}) Post-processing", duration=_PROGRESS_SHOWN)
        try:
            await loop.run_in_executor(
                None, lambda: _postprocess_docx(str(docx_path), yaml))
        except Exception:
            pass

        if export_format == "docx":
            return _exported(docx_path)

        notify("Exporting\u2026 (3/3) Converting to PDF", duration=_PROGRESS_SHOWN)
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
                         else _RENDER_TIMEOUT), **_no_console()))
        if result.returncode != 0 or not pdf_path.exists():
            err = (result.stderr or result.stdout or "").strip()
            tail = (err.splitlines()[-1][:70] if err
                    else "LibreOffice ran but produced no PDF")
            log = _log_export_error("libreoffice", lo_args, result)
            suffix = f" (see {log})" if log else ""
            notify(f"Export failed (LibreOffice): {tail}{suffix}")
            return None
        return _exported(pdf_path)

    except subprocess.TimeoutExpired:
        notify("Export failed: timed out")
    except Exception as exc:
        notify(f"Export failed: {str(exc)[:80]}")
    finally:
        # Clean up temp dir
        try:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        except OSError:
            pass


# ── Editing behaviour ─────────────────────────────────────────────────────
#
# What the editor's own commands do to the text, as pure functions of the
# text and the cursor, so the deck's editor and a desktop one behave
# identically. Each returns (new_text, new_cursor); the caller applies it.
# selection is (start, end) with start <= end, or None.

def word_at(text: str, pos: int):
    """(start, end) of the word at pos, or None. Apostrophes, straight and
    curly, count as part of a word."""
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


def toggle_bold(text: str, cursor: int, selection=None):
    """Wrap the selection or the word at the cursor in **, or unwrap a word
    already wrapped; with neither, insert **** and sit between them."""
    if selection:
        start, end = selection
        selected = text[start:end]
        return text[:start] + f"**{selected}**" + text[end:], start + len(selected) + 4
    word = word_at(text, cursor)
    if word:
        ws, we = word
        # Toggle: remove bold if already wrapped
        if ws >= 2 and we + 2 <= len(text) and text[ws-2:ws] == "**" and text[we:we+2] == "**":
            return text[:ws-2] + text[ws:we] + text[we+2:], ws - 2
        return text[:ws] + f"**{text[ws:we]}**" + text[we:], we + 4
    return text[:cursor] + "****" + text[cursor:], cursor + 2


def toggle_italic(text: str, cursor: int, selection=None):
    """As toggle_bold, with single *; a word inside ** is not italic."""
    if selection:
        start, end = selection
        selected = text[start:end]
        return text[:start] + f"*{selected}*" + text[end:], start + len(selected) + 2
    word = word_at(text, cursor)
    if word:
        ws, we = word
        # Toggle: remove italic if wrapped in single * (but not **)
        before_ok = ws >= 1 and text[ws-1] == "*" and (ws < 2 or text[ws-2] != "*")
        after_ok = we < len(text) and text[we] == "*" and (we + 1 >= len(text) or text[we+1] != "*")
        if before_ok and after_ok:
            return text[:ws-1] + text[ws:we] + text[we+1:], ws - 1
        return text[:ws] + f"*{text[ws:we]}*" + text[we:], we + 2
    return text[:cursor] + "**" + text[cursor:], cursor + 1


FOOTNOTE_STYLES = ("inline", "reference")


def insert_footnote(text: str, cursor: int, style: str = "inline"):
    """A footnote at the cursor, by the Footnotes setting.

    inline: ^[], with the cursor inside the brackets.
    reference: [^n] at the cursor, n one more than the note's highest
    numbered footnote, and its "[^n]: " line added at the end of the note
    with the cursor there to write it -- as Obsidian does.
    """
    if style != "reference":
        return text[:cursor] + "^[]" + text[cursor:], cursor + 2
    used = [int(n) for n in re.findall(r"\[\^(\d+)\]", text)]
    n = max(used, default=0) + 1
    marker = f"[^{n}]"
    body = text[:cursor] + marker + text[cursor:]
    stripped = body.rstrip("\n")
    last = stripped.rsplit("\n", 1)[-1]
    # Straight under the last definition if the note ends with one;
    # otherwise after a blank line, which Markdown needs.
    sep = "\n" if re.match(r"\[\^[^\]]+\]:", last) else "\n\n"
    new = stripped + sep + marker + ": "
    return new, len(new)


def insert_comment(text: str, cursor: int):
    """A comment, <!---  --->, with the cursor between its spaces. Exports
    leave it out: pandoc drops HTML comments from PDF and Word."""
    return text[:cursor] + "<!---  --->" + text[cursor:], cursor + 6


def insert_frontmatter(text: str):
    """(new_text, message): add whichever of Folio's frontmatter properties
    the note lacks -- or a whole block if it has none -- leaving every
    existing line as it was. new_text is None when nothing was missing."""
    m = re.match(r"^---\n(.*?)\n---", text, re.DOTALL)
    if m:
        existing = set()
        for line in m.group(1).split("\n"):
            idx = line.find(":")
            if idx > 0:
                existing.add(line[:idx].strip())
        missing = [p for p in _FRONTMATTER_PROPS if p not in existing]
        if not missing:
            return None, "All frontmatter properties already present."
        new_lines = "\n".join(f"{p}: " for p in missing)
        end_pos = m.end(1)
        return text[:end_pos] + "\n" + new_lines + text[end_pos:], "Frontmatter inserted."
    block = "\n".join(f"{p}: " for p in _FRONTMATTER_PROPS)
    return f"---\n{block}\n---\n" + text, "Frontmatter inserted."


# ── Find and replace ──────────────────────────────────────────────────────

def find_matches(text: str, query: str) -> list:
    """Start of every case-insensitive occurrence of query in text,
    overlapping ones included, so stepping through finds each place the
    query begins."""
    if not query:
        return []
    lq, lt = query.lower(), text.lower()
    matches, start = [], 0
    while True:
        pos = lt.find(lq, start)
        if pos == -1:
            return matches
        matches.append(pos)
        start = pos + 1


def replace_one(text: str, pos: int, query: str, replacement: str):
    """Replace the occurrence of query at pos: (new_text, cursor after it)."""
    return text[:pos] + replacement + text[pos + len(query):], pos + len(replacement)


def replace_all(text: str, query: str, replacement: str):
    """(new_text, count): every case-insensitive occurrence replaced.

    The replacement is literal text. It used to go to re.sub as a template,
    so a backslash in it -- C:\\path, \\begin -- raised mid-keypress or
    turned into a control character, and the count came from the
    overlapping matches find_matches steps through rather than the
    replacements made.
    """
    if not query:
        return text, 0
    return re.subn(re.escape(query), lambda _m: replacement, text, flags=re.IGNORECASE)


# ── Updates ───────────────────────────────────────────────────────────────

def commits_behind(app_dir: Path):
    """How many commits this checkout's branch is behind its upstream, after
    fetching; None when that cannot be known (not a git checkout, offline,
    fetch failed)."""
    if not (app_dir / ".git").is_dir():
        return None
    try:
        r = subprocess.run(
            ["git", "-C", str(app_dir), "fetch", "--quiet"],
            capture_output=True, timeout=20, **_no_console())
        if r.returncode != 0:
            return None  # offline or fetch error: don't trust refs
        r = subprocess.run(
            ["git", "-C", str(app_dir), "rev-list", "--count",
             "HEAD..@{u}"],
            capture_output=True, text=True, timeout=10, **_no_console())
        if r.returncode == 0:
            return int((r.stdout or "0").strip() or "0")
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return None


# ── Frontmatter fields ────────────────────────────────────────────────────

def frontmatter_fields(text: str):
    """(fields, extra): Folio's own properties as a dict, every one present
    ("" when unset), and the other top-level keys the note's frontmatter
    holds, in order -- for a form that edits the first and leaves the
    second alone."""
    yaml = parse_yaml_frontmatter(text)
    fields = {p: yaml.get(p, "") for p in _FRONTMATTER_PROPS}
    m = re.match(r"^---\n(.*?)\n---", text, re.DOTALL)
    extra = []
    if m:
        for line in m.group(1).split("\n"):
            km = re.match(r"^([A-Za-z_][\w-]*):", line)
            if km and km.group(1) not in _FRONTMATTER_PROPS and km.group(1) not in extra:
                extra.append(km.group(1))
    return fields, extra


def set_frontmatter_fields(text: str, updates: dict) -> str:
    """Set the given frontmatter keys, changing nothing else in the note.

    A key the block has is rewritten on its line -- the last such line,
    which is the one parse_yaml_frontmatter reads; a key it lacks is added
    at the end of the block; a note with no block gets one, in Folio's
    property order. Lists, comments, quoting and unknown keys elsewhere in
    the block are left exactly as they were, so whatever the deck,
    Obsidian or a citation setup put there survives a form edit. A value
    cannot span lines: newlines become spaces. A value of None removes
    the key's line -- for keys whose mere presence means something, as
    bibliography: does to an export.
    """
    drop = [k for k, v in updates.items() if v is None]
    clean = {k: " ".join(str(v).splitlines()).strip()
             for k, v in updates.items() if v is not None}
    m = re.match(r"^---\n(.*?)\n---", text, re.DOTALL)
    if m and drop:
        kept = [line for line in m.group(1).split("\n")
                if not (line.find(":") > 0 and line[:line.find(":")].strip() in drop)]
        text = text[:m.start(1)] + "\n".join(kept) + text[m.end(1):]
        m = re.match(r"^---\n(.*?)\n---", text, re.DOTALL)
    if not clean:
        return text
    if not m:
        order = [p for p in _FRONTMATTER_PROPS if p in clean] + \
                [k for k in clean if k not in _FRONTMATTER_PROPS]
        block = "\n".join(f"{k}: {clean[k]}" for k in order)
        return f"---\n{block}\n---\n" + text
    lines = m.group(1).split("\n")
    for key, value in clean.items():
        hits = [i for i, line in enumerate(lines)
                if line.find(":") > 0 and line[:line.find(":")].strip() == key]
        if hits:
            i = hits[-1]
            indent = lines[i][:len(lines[i]) - len(lines[i].lstrip())]
            lines[i] = f"{indent}{key}: {value}"
        else:
            lines.append(f"{key}: {value}")
    return text[:m.start(1)] + "\n".join(lines) + text[m.end(1):]


# The Markdown reference both interfaces show (deck: palette > Markdown
# reference; desktop: the same, from the palette).
MARKDOWN_CHEAT_SHEET = """\
Markdown Cheat Sheet

Headings
  # H1
  ## H2
  ### H3            (down to ###### H6)

Emphasis
  **bold text**
  *italicized text*
  ***bold and italic***
  ~~strikethrough~~

Dashes
  1990--1995        en dash (–)
  a pause---here    em dash (—)

Lists
  - Unordered item
      - Nested item  (four spaces in)
  1. Ordered item    (renumbers itself)

Task List
  - [x] Done
  - [ ] Todo

Blockquote
  > blockquote
  > > nested blockquote

Footnotes
  Inline.^[The note, written in place.]
  Numbered.[^1]
  [^1]: The note, anywhere in the file.

Comments
  <!-- left out of every export -->

Citations          (needs a bibliography)
  [@key]
  [@key, p. 23]
  [see @key, 23; @other]
  @key argues...     (author in the text)

Code
  `inline code`

  ```
  fenced code block
  ```

Link & Image
  [link text](https://example.com)
  ![alt text](image.png)

Horizontal Rule
  ---               (on a line of its own)

Table
  | Header | Title |
  | ------ | ----- |
  | Cell   | Cell  |

Literal characters (a backslash first)
  \\*not italic\\*
  \\[not a citation\\]
"""
