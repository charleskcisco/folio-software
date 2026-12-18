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
from prompt_toolkit.input.ansi_escape_sequences import ANSI_SEQUENCES
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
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
from prompt_toolkit.layout.processors import (
    AfterInput, BeforeInput, ConditionalProcessor, Processor, Transformation,
)
from prompt_toolkit.lexers import Lexer as PtLexer
from prompt_toolkit.styles import DynamicStyle, Style as PtStyle
from prompt_toolkit.utils import get_cwidth
from prompt_toolkit.widgets import Button, Dialog, Label, TextArea

from folio_core import (  # noqa: F401  -- re-exported for the app and its tests
    export_note, frontmatter_fields, set_frontmatter_fields, commits_behind, find_matches, replace_all, replace_one,
    insert_comment, insert_footnote, insert_frontmatter, toggle_bold, toggle_italic, word_at,
    _APP_DIR, _aspell_argv, _aspell_dicts, _aspell_run, _atomic_write_text,
    MARKDOWN_CHEAT_SHEET,
    _author_lastname, _autofit_tables, _bib_blocks, _BIB_GLOBALS,
    _BIB_HEADING_RE, _BIB_NOISE_FIELDS, _BIB_NOISE_RE, _bib_openers,
    _bib_value_end, BibEntry, _bundled_bin, _CELL_PAD_TWIPS, _cell_text_rows,
    _CHAR_TWIPS, _cited_keys, _CITEKEY_RE, _column_widths, _config_path,
    _config_root, _CSL_DIR, _default_csl_path, _DEFAULT_CSLS,
    _DEFAULT_SPACING, _DEFAULT_TEMPLATE, _default_vault, detect_libreoffice,
    detect_pandoc, detect_typst, _EMPTY_FOOTER_XML, _EMPTY_HEADER_XML,
    _ensure_writable, Entry, _env, _env_bin, _extract_headings, _filter_bib,
    _find_bib_file, _FONTS_DIR, _format_export_date, _friendly_time,
    _FRONTMATTER_PROPS, fuzzy_filter, fuzzy_filter_entries,
    _generate_lua_filter, _ILLEGAL_CHARS, _initial_pdf_engine, _is_desktop,
    _legacy_config_path, _list_continuation, _load_bib_entries, _load_config,
    _lua_basic_filter, _lua_bib_entry_xml, _lua_coverpage_filter,
    _lua_header_filter, _match_rank, _migrate_config, _MONTH_NAMES,
    _narrow_bib, _no_console, NoteHistory, _open_externally,
    _PANDOC_CITE_TIMEOUT, _PANDOC_RTS, _PANDOC_TIMEOUT, _para_count,
    parse_bib_lightweight, parse_yaml_frontmatter, _pdf_engine, PDF_ENGINES,
    _postprocess_docx, _PROGRESS_SHOWN, _ranked, _REFS_DIR,
    _RENDER_CITE_TIMEOUT, _RENDER_TIMEOUT, _RESERVED_NAMES, _resolve_bib_path,
    _resolve_csl_path, resolve_reference_doc, _reveal_in_file_manager,
    _rts_rejected, _safe_component, safe_entry_name, _save_config,
    _spell_check, SpellCheckError, _strip_bib_noise, _strip_frontmatter,
    _template_name, _TEMPLATES, _TEMPLATES_DIR, _TEXT_WIDTH_TWIPS,
    _typst_flag_cache, _typst_font_args, _TYPST_SPACINGS, _typst_str,
    _typst_supports, _typst_wrapper, VaultStorage, _WIN_LONG, _win_long,
    _win_long_str, _win_plain, _win_plain_str, _WIN_PREFIX, _word_count,
    _wrap_bibliography, citation_history, citation_text, fold_accents,
    NoteTitles, record_citation_use, typst_font_families,
)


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
_SCREENSHOTS_DIR = _APP_DIR / "screenshots"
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


# ── Tables ──────────────────────────────────────────────────────────────
# A Markdown table is drawn as a grid while the cursor is outside it --
# cells padded into columns, "│" between them, "─┼─" for the delimiter
# row, the header bold -- and as its raw Markdown while the cursor is in
# it. Only the drawing changes; the note stays ordinary Markdown. A table
# wider than the editor shrinks its widest columns and ends cut-off cells
# in "…", so a row never wraps.

_TABLE_DELIM_CELL_RE = re.compile(r'^:?-+:?$')
_TABLE_SEP = " │ "


def _table_cells(line):
    """(start, end) spans of a table row's cells, trimmed of spaces;
    an optional leading and trailing pipe, and escaped pipes (\\|)."""
    pipes = [i for i, c in enumerate(line)
             if c == '|' and (i == 0 or line[i - 1] != '\\')]
    points = [-1] + pipes + [len(line)]
    segs = [(points[k] + 1, points[k + 1]) for k in range(len(points) - 1)]
    if pipes and not line[:pipes[0]].strip():
        segs = segs[1:]                     # leading pipe
    if pipes and segs and not line[pipes[-1] + 1:].strip():
        segs = segs[:-1]                    # trailing pipe
    out = []
    for a, b in segs:
        while a < b and line[a] == ' ':
            a += 1
        while b > a and line[b - 1] == ' ':
            b -= 1
        out.append((a, b))
    return out


def _table_delim_aligns(line):
    """Column alignments ("l", "c", "r") if `line` is a table's delimiter
    row ("| --- | :-: | --: |"), else None."""
    if '|' not in line or '-' not in line:
        return None
    cells = _table_cells(line)
    if not cells:
        return None
    aligns = []
    for a, b in cells:
        c = line[a:b].replace(' ', '')
        if not _TABLE_DELIM_CELL_RE.match(c):
            return None
        aligns.append("c" if c.startswith(':') and c.endswith(':')
                      else "r" if c.endswith(':') else "l")
    return aligns


def _find_tables(text):
    """Every table in `text`, outside code fences: a list of dicts with
    the table's first and last line, column alignments, natural column
    widths, and each row's cell spans (row 1 is the delimiter)."""
    if '|' not in text:
        return []
    lines = text.split('\n')
    tables = []
    in_fence = False
    i = 0
    while i < len(lines) - 1:
        ln = lines[i]
        if ln.lstrip().startswith(('```', '~~~')):
            in_fence = not in_fence
            i += 1
            continue
        if in_fence or '|' not in ln:
            i += 1
            continue
        aligns = _table_delim_aligns(lines[i + 1])
        header = _table_cells(ln) if aligns else None
        if not header or len(header) != len(aligns):
            i += 1
            continue
        rows = [header, None]
        j = i + 2
        while j < len(lines) and '|' in lines[j] and lines[j].strip():
            rows.append(_table_cells(lines[j]))
            j += 1
        n = len(aligns)
        widths = [1] * n
        for r, cells in enumerate(rows):
            if cells is None:
                continue
            for k, (a, b) in enumerate(cells[:n]):
                widths[k] = max(widths[k], get_cwidth(lines[i + r][a:b]))
        tables.append({"first": i, "last": j - 1, "aligns": aligns,
                       "widths": widths, "rows": rows, "fit": {}})
        i = j
    return tables


def _table_fit(table, width):
    """Column widths that fit `width` columns: the widest column gives up
    a cell at a time, down to 3."""
    fit = table["fit"].get(width)
    if fit is None:
        w = list(table["widths"])
        room = width - len(_TABLE_SEP) * (len(w) - 1)
        while sum(w) > room and max(w) > 3:
            k = w.index(max(w))
            w[k] -= 1
        fit = table["fit"][width] = w
    return fit


def _table_row_fragments(line, fragments, table, r, width):
    """Draw row `r` of `table` (source `line`, styled `fragments`) as a
    grid row; returns (fragments, source_to_display, display_to_source)."""
    w = _table_fit(table, width)
    n = len(w)
    border = 'class:md.table-border'
    L = len(line)
    if table["rows"][r] is None:        # the delimiter row
        out = [(border, "─┼─".join("─" * x for x in w))]
        total = sum(w) + 3 * (n - 1)
        disp = [min(i, total) for i in range(L + 1)]
    else:
        # The style of each source character, as the lexer left it.
        styles = []
        for st, t, *_ in fragments:
            styles.extend([st] * len(t))
        styles.extend([''] * (L - len(styles)))
        cells = table["rows"][r][:n]
        out = []
        disp = [0] * (L + 1)
        d = 0
        prev = 0
        for k in range(n):
            if k:
                out.append((border, _TABLE_SEP))
                d += len(_TABLE_SEP)
            a, b = cells[k] if k < len(cells) else (prev, prev)
            text = line[a:b]
            shown = text
            if get_cwidth(text) > w[k]:
                shown = text[:max(0, w[k] - 1)]
                while shown and get_cwidth(shown) > w[k] - 1:
                    shown = shown[:-1]
            m = len(shown)
            cut = shown != text
            vis = get_cwidth(shown) + (1 if cut else 0)
            gap = w[k] - vis
            left = (gap if table["aligns"][k] == "r"
                    else gap // 2 if table["aligns"][k] == "c" else 0)
            for i in range(prev, a):
                disp[i] = d + left
            for i in range(a, b):
                disp[i] = d + left + min(i - a, m)
            prev = max(prev, b)
            if left:
                out.append(('', ' ' * left))
            hdr = ' bold' if r == 0 else ''
            for i, c in enumerate(shown):
                out.append(((styles[a + i] + hdr).strip(), c))
            if cut:
                out.append(((styles[a + m - 1] if m else '') + hdr, '…'))
            if gap - left:
                out.append(('', ' ' * (gap - left)))
            d += w[k]
        for i in range(prev, L + 1):
            disp[i] = d
    last = L

    def source_to_display(i):
        return disp[min(max(i, 0), last)]

    def display_to_source(j):
        k = bisect.bisect_right(disp, j) - 1
        return max(k, 0)

    return out, source_to_display, display_to_source


class TableProcessor(Processor):
    """Draws Markdown tables as grids (see _find_tables), except the one
    the cursor, a selection, or a find/spelling highlight is in."""

    def __init__(self, active_range=None, follow_cursor=True):
        self._active_range = active_range   # () -> (start, end) or None
        self._follow_cursor = follow_cursor
        self._text = None
        self._tables = []
        self._by_line = {}

    def _tables_for(self, text):
        if text is not self._text:
            self._text = text
            self._tables = _find_tables(text)
            self._by_line = {}
            for t in self._tables:
                for ln in range(t["first"], t["last"] + 1):
                    self._by_line[ln] = t
        return self._by_line

    def _raw(self, doc, table):
        if not self._follow_cursor:
            return False
        rows = range(table["first"], table["last"] + 1)
        if doc.cursor_position_row in rows:
            return True
        spans = []
        if doc.selection is not None:
            spans.append(doc.selection_range())
        rng = self._active_range() if self._active_range else None
        if rng:
            spans.append(rng[:2])
        for a, b in spans:
            ra = doc.translate_index_to_position(a)[0]
            rb = doc.translate_index_to_position(b)[0]
            if ra <= table["last"] and rb >= table["first"]:
                return True
        return False

    def apply_transformation(self, ti):
        by_line = self._tables_for(ti.document.text)
        table = by_line.get(ti.lineno)
        if table is None or not ti.width or self._raw(ti.document, table):
            return Transformation(ti.fragments)
        line = ti.document.lines[ti.lineno]
        # One column spare: a row exactly the window's width would wrap
        # an empty row under it.
        frags, s2d, d2s = _table_row_fragments(
            line, ti.fragments, table, ti.lineno - table["first"],
            ti.width - 1)
        return Transformation(frags, s2d, d2s)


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
            room = width - len(right) - 2
            if get_cwidth(left) > room and room > 4:
                # Too long for the row: shorten the name, not the date.
                while left and get_cwidth(left) > room - 1:
                    left = left[:-1]
                left += "\u2026"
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
        # Notes grouped under their folders, as the desktop's sidebar
        # does (its setting, shared): on unless turned off. Folders closed
        # this session are remembered until Folio quits.
        self.group_folders = True
        self.closed_folders = set()
        # Set by ^O / ^T: Esc on the list goes back to the note.
        self.list_return = False
        self.list_titles = False   # list notes by frontmatter title
        self.citations = False     # Insert citation / ^R (Options)
        self.note_titles = NoteTitles()
        self.color_scheme = "dark"
        self.style = None  # active PtStyle, swapped live via DynamicStyle
        self.line_width = "full"   # the desktop's line_width, see LINE_WIDTH_COLUMNS
        self.editor_width = 0      # its column count; 0 = full width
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
        # Up to two notes open as tabs. The active one lives in the
        # editor; the other keeps its text, cursor and undo history here
        # (saved to disk when it was left). tab_index is the active one,
        # also while the list is showing.
        self.tabs: list[dict] = []
        self.tab_index = 0
        self.pick_for_tab = False  # ^T: next note chosen opens beside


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


# ════════════════════════════════════════════════════════════════════════
#  Dialogs
# ════════════════════════════════════════════════════════════════════════


class InputDialog:
    """Text input dialog (new entry, rename)."""

    def __init__(self, title="", label_text="", initial="", ok_text="OK",
                 password=False, allow_empty=False):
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
                # None is Cancel; allow_empty lets a blank answer mean
                # something (clearing a setting).
                self.future.set_result(val if val or allow_empty else None)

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


# Words an Options row answers to beyond its own label, as the desktop's
# Settings search finds a setting by its note too.
_OPTION_WORDS = {
    "vault": "folder notes", "bib": "bibtex zotero", "scheme": "color colour dark light",
    "font": "text size", "titles": "names", "folders": "group",
    "width": "column wrap", "autosave": "save", "footnotes": "notes",
    "spell": "dictionary language spelling", "pdfengine": "typst libreoffice",
    "exportfont": "pdf docx word", "wifi": "network internet", "trash": "deleted",
}


class OptionsDialog:
    """Options menu (journal screen). Resolves with the chosen setting
    key, or None when dismissed. The caller applies the change and
    re-opens the dialog so updated values are visible immediately.

    Typing filters it, as the desktop's Settings search does: a row stays
    if it holds every word typed, and a section whose name matches stays
    whole. Esc clears a search before it closes Options."""

    def __init__(self, items, initial_index=0, query=""):
        self.future = asyncio.Future()
        self.all_items = items
        self.list = SelectableList(on_select=self._select)
        self.search_buf = Buffer(multiline=False, document=Document(query, len(query)))
        self._filter()
        if self.list.items:
            self.list.selected_index = min(initial_index, len(self.list.items) - 1)
            self.list.snap()
        self.search_buf.on_text_changed += lambda _b: self._filter(reset=True)
        # The search takes focus only once typed into, so Options opens
        # (and re-opens after each change) on the list, as it always has.
        self._searching = False

        @self.list._kb.add("escape", eager=True)
        def _esc(event):
            if self.search_buf.text:
                self.search_buf.text = ""
            else:
                self.cancel()

        # A letter typed on the list goes to the search.
        @self.list._kb.add("<any>")
        def _type(event):
            ch = event.data
            if len(ch) == 1 and ch.isprintable():
                self._searching = True
                event.app.layout.focus(self.search_window)
                self.search_buf.insert_text(ch)

        search_kb = KeyBindings()

        @search_kb.add("escape", eager=True)
        def _search_esc(event):
            if self.search_buf.text:
                self.search_buf.text = ""
                event.app.layout.focus(self.list.window)
            else:
                self.cancel()

        @search_kb.add("down")
        @search_kb.add("enter")
        def _to_list(event):
            event.app.layout.focus(self.list.window)

        self.search_window = Window(
            BufferControl(buffer=self.search_buf, key_bindings=search_kb,
                          focusable=Condition(lambda: self._searching),
                          input_processors=[
                              BeforeInput("Search: ", style="class:hint"),
                              ConditionalProcessor(
                                  AfterInput("type to filter", style="class:hint"),
                                  Condition(lambda: not self.search_buf.text)),
                          ]),
            height=1)
        self.dialog = Dialog(
            title="Options",
            body=HSplit([self.search_window, Window(height=1), self.list]),
            buttons=[Button(text="Close", handler=self.cancel)],
            modal=True,
            width=D(preferred=58, max=72),
        )

    @property
    def query(self):
        return self.search_buf.text

    def _filter(self, reset=False):
        words = self.search_buf.text.lower().split()

        def has(text):
            t = text.lower()
            return all(w in t for w in words)

        shown, header, header_match, section = [], None, False, []

        def end_section():
            if section:
                shown.extend(([header] if header else []) + section)

        for key, label in self.all_items:
            if key is None:
                end_section()
                header, header_match, section = (key, label), has(label), []
            elif not words or header_match or has(f"{label} {_OPTION_WORDS.get(key, '')}"):
                section.append((key, label))
        end_section()
        self.list.set_items(shown or [(None, "No options match.")])
        if reset:
            self.list.selected_index = 0
            self.list.snap()
        get_app().invalidate()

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
    """Search the .bib's citekeys and pick one to insert as @key.

    Citekeys only: reading every entry's title, author and year made
    the picker too slow to use on a Pi Zero. Recently used keys come
    first, then the file's order.
    """

    def __init__(self, bib_entries, recent=()):
        self.future = asyncio.Future()
        rank = {k: i for i, k in enumerate(recent)}
        keys = [e.citekey for e in bib_entries]
        self.keys = sorted(keys, key=lambda k: rank.get(k, len(rank)))
        self.filtered = list(self.keys)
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
                self._choose(self.filtered[min(self.results.selected_index,
                                               len(self.filtered) - 1)])

        self.results = SelectableList(on_select=self._choose)

        @self.results._kb.add("escape", eager=True)
        def _escape_list(event):
            self.cancel()

        self.search_control = BufferControl(
            buffer=self.search_buf, key_bindings=search_kb,
        )
        self.search_window = Window(
            content=self.search_control, height=1, style="class:input",
        )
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
        self.filtered = _ranked(self.keys, query, lambda k: k)
        self.results.set_items([(k, f"@{k}") for k in self.filtered])
        self.results.selected_index = 0

    def _choose(self, key):
        if not self.future.done():
            self.future.set_result(key)

    def cancel(self):
        if not self.future.done():
            self.future.set_result(None)

    def __pt_container__(self):
        return self.dialog


class CommandPaletteDialog:
    """Command palette with fuzzy search."""

    def __init__(self, commands, title="Command Palette"):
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
            title=title,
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
        # Each command's key, if it has one, at the right, as on the
        # desktop.
        self.results.set_items([
            (str(i), cmd[0], (cmd[1] + " ") if cmd[1] else "")
            for i, cmd in enumerate(self.filtered)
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
        self.matches = find_matches(self.editor_buf.text, query)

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
        new_text, cursor = replace_one(self.editor_buf.text, pos, query, replacement)
        self.editor_buf.set_document(Document(new_text, cursor), bypass_readonly=True)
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
        new_text, count = replace_all(self.editor_buf.text, query, replacement)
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

# ── Style ────────────────────────────────────────────────────────────────

APP_STYLE = {
    "":                       "#e0e0e0 bg:#2a2a2a",
    "title":                  "#e0e0e0",
    "status":                 "#777777 bg:#333333",
    "status.front":           "#e0e0e0 bg:#333333 bold",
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
    "md.table-border":         "#4a4a4a",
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
    "status.front":           "#26241f bg:#ece8df bold",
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
    "md.table-border":         "#b0a999",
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
    "status.front":           "#16c60c bg:#0d140d bold",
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
    "md.table-border":         "#094d09",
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
    "status.front":           "#ffb000 bg:#1a1305 bold",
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
    "md.table-border":         "#5c3f05",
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
    state.group_folders = cfg.get("sidebar_folders") is not False
    # Citations: off until turned on, as on the desktop (the same setting).
    # A deck from before the setting existed keeps them if it already has
    # a .bib to cite from, decided once and saved; the desktop's classic
    # window, which shares the desktop's config, never guesses.
    if "citations" in cfg:
        state.citations = cfg["citations"] is True
    elif not _is_desktop():
        state.citations = _find_bib_file(storage.vault_dir) is not None
        cfg["citations"] = state.citations
        _save_config(cfg)
    state.list_titles = cfg.get("sidebar_label") == "title"
    scheme = cfg.get("color_scheme", "dark")
    if scheme == "white":           # the desktop's white scheme; nearest here
        scheme = "light"
    state.color_scheme = scheme if scheme in COLOR_SCHEMES else "dark"
    state.style = PtStyle.from_dict(COLOR_SCHEMES[state.color_scheme])
    _emit_terminal_colors(state.color_scheme)
    state.line_width = _line_width_from(cfg)
    state.editor_width = LINE_WIDTH_COLUMNS[state.line_width]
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
            ("class:hint", "(c) copy  (d) delete  (n) new  (p) pin  (r) rename  (t) tab"),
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
            ("class:hint", "(c) copy  (d) delete  (n) new  (p) pin  (r) rename  (t) tab"),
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
            input_processors=[TableProcessor(follow_cursor=False),
                              WordWrapProcessor()],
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
        if path_str == "__empty__" or path_str.startswith(FOLDER_ROW):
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

    def _filter_entries(query):
        if state.list_titles:
            return state.note_titles.filter(state.entries, query)
        return fuzzy_filter_entries(state.entries, query)

    def _render_entries(query=""):
        # Render the list from the cached state.entries -- no disk scan.
        # (state.entries is kept mtime-sorted so an updated note re-sorts.)
        _preview_cache["path"] = None
        state.entries.sort(key=lambda e: e.modified, reverse=True)
        filtered = _filter_entries(query)
        if not state.entries:
            entry_list.set_items([
                ("__empty__", "No entries yet \u2014 press n to create one.")])
        elif not filtered:
            entry_list.set_items([("__empty__", "No matching entries.")])
        else:
            pinned = [e for e in filtered if e.name in state.pinned_paths]
            unpinned = [e for e in filtered if e.name not in state.pinned_paths]

            def row(e, indent="", leaf=False):
                try:
                    mod = datetime.fromtimestamp(e.modified).strftime(
                        "%Y-%m-%d %H:%M")
                except (ValueError, TypeError, OSError):
                    mod = ""
                pin = "* " if e.name in state.pinned_paths else "  "
                # Display-only: everything keys off the full path, so
                # pin/rename/delete/open are unaffected.
                name_part = _note_parts(e)[-1] if leaf else e.name.replace("\\", "/")
                if state.list_titles:
                    name_part = state.note_titles.get(e) or name_part
                return (str(e.path), f"{pin}{indent}{name_part}", mod)

            items = [row(e) for e in pinned]
            if query or not state.group_folders:
                items += [row(e) for e in unpinned]
            else:
                items += _folder_rows(unpinned, row)
            entry_list.set_items(items)

    def _note_parts(e):
        return e.name.replace("\\", "/").split("/")

    def _folder_rows(entries, row):
        """Folders first, by name, each a row that opens and closes
        (Enter, or right / left); then the notes at that level, newest
        first. As the desktop's sidebar."""
        tree = {"folders": {}, "notes": []}
        for e in entries:            # already newest first
            node = tree
            for part in _note_parts(e)[:-1]:
                node = node["folders"].setdefault(part, {"folders": {}, "notes": []})
            node["notes"].append(e)

        def count(node):
            return len(node["notes"]) + sum(count(n) for n in node["folders"].values())

        out = []

        def draw(node, path, depth):
            for name in sorted(node["folders"], key=str.casefold):
                full = f"{path}/{name}" if path else name
                sub = node["folders"][name]
                is_open = full not in state.closed_folders
                out.append((FOLDER_ROW + full,
                            f"{'  ' * depth}{'▾' if is_open else '▸'} {name}",
                            f"{count(sub)} "))
                if is_open:
                    draw(sub, full, depth + 1)
            for e in node["notes"]:
                out.append(row(e, "  " * depth, leaf=True))

        draw(tree, "", 0)
        return out

    def _set_folder_open(full, is_open):
        if is_open:
            state.closed_folders.discard(full)
        else:
            state.closed_folders.add(full)
        _render_entries(entry_search.text)
        # Keep the folder's own row selected.
        for i, it in enumerate(entry_list.items):
            if it[0] == FOLDER_ROW + full:
                entry_list.selected_index = i
                break
        update_preview()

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

    MAX_TABS = 2

    def open_entry(path_str, new_tab=False, slot=None):
        """Open a note in the editor: in the active tab, or with new_tab
        beside it (replacing the other tab once two are open). A note
        already open in a tab is switched to, cursor and all."""
        if path_str == "__empty__":
            return
        new_tab = new_tab or state.pick_for_tab
        state.pick_for_tab = False
        state.list_return = False
        if slot is None:
            for i, rec in enumerate(state.tabs):
                if str(rec["entry"].path) == path_str:
                    switch_to_tab(i)
                    return
            if not state.tabs:
                slot = 0
            elif new_tab:
                slot = (len(state.tabs) if len(state.tabs) < MAX_TABS
                        else 1 - state.tab_index)
            else:
                slot = min(state.tab_index, len(state.tabs) - 1)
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
        rec = {"entry": entry, "document": None}
        if slot < len(state.tabs):
            state.tabs[slot] = rec
        else:
            state.tabs.append(rec)
        state.tab_index = slot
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

    def _on_list_select(path_str):
        if path_str.startswith(FOLDER_ROW):
            full = path_str[len(FOLDER_ROW):]
            _set_folder_open(full, full in state.closed_folders)
        else:
            open_entry(path_str)

    entry_list.on_select = _on_list_select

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

    _active_highlight = ActiveHighlightProcessor(state)
    editor_area = TextArea(
        text="",
        multiline=True,
        wrap_lines=True,
        scrollbar=False,
        style="class:editor",
        focus_on_click=True,
        lexer=MarkdownLexer(),
        input_processors=[
            TableProcessor(lambda: _active_highlight._get_range()),
            WordWrapProcessor(), _active_highlight],
    )
    editor_area.buffer.on_text_changed += lambda buf: setattr(state, 'editor_dirty', True)

    # Numbered lists keep counting 1, 2, 3 when an item is added, deleted
    # or pasted, as on the desktop. Only lists at the cursor are looked
    # at, and only when the cursor's line or a neighbour is a numbered
    # item, so typing elsewhere costs one regex match per line. Notes
    # opened from disk are left as written (Buffer.reset fires no event).
    _renumbering = [False]

    def _renumber_lists(buf):
        if _renumbering[0]:
            return
        doc = buf.document
        lines = doc.lines
        row = doc.cursor_position_row
        near = range(max(0, row - 1), min(len(lines), row + 2))
        if not any(_ORDERED_ITEM.match(lines[i]) for i in near):
            return
        lo = max(0, row - 400)
        edits = renumber_edits(lines[lo:row + 401], [i - lo for i in near])
        if not edits:
            return
        new_lines = list(lines)
        col = doc.cursor_position_col
        for j, a, b, t in edits:
            j += lo
            new_lines[j] = new_lines[j][:a] + t + new_lines[j][b:]
            if j == row and a < col:
                col += len(t) - (b - a)
        cursor = sum(len(x) + 1 for x in new_lines[:row]) + max(0, col)
        _renumbering[0] = True
        try:
            buf.set_document(Document("\n".join(new_lines), cursor), bypass_readonly=True)
        finally:
            _renumbering[0] = False

    editor_area.buffer.on_text_changed += _renumber_lists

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

    def _tab_label(rec):
        if "label" not in rec:     # once per tab: titles read the file
            name = rec["entry"].name.replace("\\", "/").rsplit("/", 1)[-1]
            if state.list_titles:
                name = state.note_titles.get(rec["entry"]) or name
            rec["label"] = name
        return rec["label"]

    def get_status_text():
        """Left: a notice, else the count (words, paragraphs or none)."""
        if state.notification:
            return [("class:status", f" {state.notification}")]
        if not state.current_entry:
            return [("class:status", "")]
        if state.show_word_count == 0:
            return [("class:status", f" {_counted(0)} words")]
        if state.show_word_count == 1:
            return [("class:status", f" {_counted(1)} \u00b6")]
        return [("class:status", "")]

    def get_status_tabs():
        """Right: the open note, or both tabs in order, the one in front
        bright."""
        if not state.current_entry:
            return [("class:status", "")]
        if len(state.tabs) < 2:
            name = (_tab_label(state.tabs[state.tab_index]) if state.tabs
                    else state.current_entry.name)
            return [("class:status", f" {name} ")]
        out = [("class:status", " ")]
        for i, rec in enumerate(state.tabs):
            if i:
                out.append(("class:status", "  │  "))
            out.append(("class:status.front" if i == state.tab_index
                        else "class:status", _tab_label(rec)))
        out.append(("class:status", " "))
        return out

    status_bar = VSplit([
        Window(FormattedTextControl(get_status_text), height=1, style="class:status"),
        Window(FormattedTextControl(get_status_tabs), height=1,
               align=WindowAlign.RIGHT, style="class:status", dont_extend_width=True),
    ])

    # Ctrl+Tab and Ctrl+1/2 need foot's help (support/foot-keys.ini), so
    # only a deck lists them; in the desktop's classic window it's ^PgUp/Dn.
    _TAB_KEYS = ([("^pg", "Switch tab")] if _is_desktop()
                 else [("^tab", "Switch tab"), ("^1/2", "Go to tab")])
    # The count's key, like the tab keys, is foot's (a terminal can't tell
    # Ctrl+Shift+W from ^W), and on the desktop ⌘⇧W closes the window.
    _COUNT_KEYS = [] if _is_desktop() else [("^⇧w", "Count")]
    _KB_ALL = _keys([
        ("esc", "Folio"), ("^p", "Commands"), ("^q", "Quit"), ("^s", "Save"),
        ("^b", "Bold"), ("^i", "Italic"), ("^k", "Footnote"), ("^/", "Comment"),
        ("^r", "Cite"), ("^f", "Find/Replace"), ("^l", "Outline"), ("^z", "Undo"),
        ("^y", "Redo"),
    ] + _COUNT_KEYS + [
        ("^n", "New note"), ("^o", "Open note"),
        ("^t", "Open in tab"), ("^w", "Close tab"),
    ] + _TAB_KEYS)
    _KB_SECTIONS = [
        _keys([("esc", "Folio"),
               ("^p", "Commands"), ("^q", "Quit"), ("^s", "Save")]),
        _keys([("^b", "Bold"), ("^i", "Italic"), ("^k", "Footnote"),
               ("^/", "Comment"), ("^r", "Cite"), ("^f", "Find/Replace")]),
        _keys([("^l", "Outline"), ("^z", "Undo"), ("^y", "Redo")] + _COUNT_KEYS),
        _keys([("^n", "New note"), ("^o", "Open note"),
               ("^t", "Open in tab"), ("^w", "Close tab")] + _TAB_KEYS),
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
        ("↵", "Continue list"),
        ("^g", "Keybindings"),
    ] + ([] if _is_desktop() else [
        ("^s", "Shut down"), ("F12", "Screenshot"),
    ]))

    def _kb_shown(rows):
        return [r for r in rows if state.citations or r[1] != "Cite"]

    def get_keybindings_text():
        cols = shutil.get_terminal_size().columns
        if cols >= 100:
            kb_all = _kb_shown(_KB_ALL)
            mid = (len(kb_all) + 1) // 2
            left, right = kb_all[:mid], kb_all[mid:]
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
                for key, desc in _kb_shown(section):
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
        n = await loop.run_in_executor(None, commits_behind, _APP_DIR)
        if n and n > 0:
            state.update_available = True
            state.update_count = n
            get_app().invalidate()
        return n

    # ── Export pipeline ──────────────────────────────────────────────

    async def run_export(export_format):
        def notify(message, duration=None):
            if duration is None:
                show_notification(state, message)
            else:
                show_notification(state, message, duration=duration)

        path = await export_note(state.storage, state.current_entry,
                                 editor_area.text, export_format,
                                 state.pdf_engine, notify,
                                 # Settings > Export font, or Options.
                                 export_font=str(_load_config().get("export_font") or ""))
        # On a laptop the export is usually wanted straight away -- to
        # read over, or to upload -- so offer to open it or show where it
        # went. Scheduled rather than awaited: the export's own cleanup has
        # run, and the dialog then waits on the student without holding
        # the export open.
        if path is not None and _is_desktop():
            asyncio.ensure_future(_offer_to_open(path))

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

    def _leave_note():
        """Save the open note on the way out of it (to the list or the
        other tab) and keep its place in its tab. Returns a message if
        it had to go to a conflict copy instead."""
        conflict_msg = None
        if state.current_entry and _disk_changed():
            # Never force-overwrite and never drop the buffer on the way
            # out: park it in a sibling conflict copy. The on-disk file
            # keeps the external (synced) content.
            conflict_name = state.storage.save_conflict_copy(
                state.current_entry, editor_area.text)
            conflict_msg = f"Sync conflict — saved as '{conflict_name}'."
        else:
            do_save(notify=False)
            # Saves snapshot at most every few minutes; leaving always
            # records, so each session's last text is in the history.
            if state.current_entry:
                state.storage.snapshot(state.current_entry, editor_area.text)
        if state.current_entry and state.tab_index < len(state.tabs):
            buf = editor_area.buffer
            state.tabs[state.tab_index].update(
                entry=state.current_entry, document=buf.document,
                undo=list(buf._undo_stack), redo=list(buf._redo_stack),
                mtime=state.editor_disk_mtime)
        if state.auto_save_task:
            state.auto_save_task.cancel()
            state.auto_save_task = None
        if state.show_find_panel and state.find_panel:
            state.last_find_query = state.find_panel.search_buf.text
        state.show_find_panel = False
        state.show_spell_panel = False
        return conflict_msg

    def switch_to_tab(i):
        """Show tab i: as it was left if its file hasn't changed since,
        else fresh from disk. A tab whose note has gone is closed."""
        rec = state.tabs[i]
        entry = rec["entry"]
        try:
            mtime = entry.path.stat().st_mtime
        except OSError:
            del state.tabs[i]
            state.tab_index = 0
            show_notification(
                state, f"'{entry.name}' is no longer in the notes folder"
                " — its tab is closed.", duration=5.0)
            if state.screen == "editor" and not state.tabs:
                return_to_journal()
            return
        if rec.get("document") is None or rec.get("mtime") != mtime:
            open_entry(str(entry.path), slot=i)
            return
        state.tab_index = i
        state.current_entry = entry
        buf = editor_area.buffer
        buf.reset(document=rec["document"])
        buf._undo_stack = list(rec.get("undo") or [])
        buf._redo_stack = list(rec.get("redo") or [])
        state.editor_dirty = False
        state.editor_disk_mtime = mtime
        state.save_overwrite_pending = 0.0
        state.autosave_conflict_notified = False
        state.screen = "editor"
        get_app().layout.focus(editor_area.window)
        if state.auto_save_task:
            state.auto_save_task.cancel()
        state.auto_save_task = asyncio.ensure_future(auto_save_loop())
        get_app().invalidate()

    def switch_tab():
        if len(state.tabs) < 2:
            show_notification(
                state, "Only one note is open — (t) on the list opens"
                " another beside it.", duration=4.0)
            return
        msg = _leave_note()
        switch_to_tab(1 - state.tab_index)
        if msg:
            show_notification(state, msg, duration=6.0)

    def close_tab():
        """Close the note in front: the other tab comes forward, or with
        none, back to the list."""
        if len(state.tabs) < 2:
            return_to_journal()
            state.tabs = []
            state.tab_index = 0
            return
        msg = _leave_note()
        del state.tabs[state.tab_index]
        state.tab_index = 0
        switch_to_tab(0)
        if msg:
            show_notification(state, msg, duration=6.0)

    def _tabs_follow_rename(old_path, new_entry):
        for rec in state.tabs:
            if rec["entry"].path == old_path:
                rec["entry"] = new_entry

    def _tabs_forget(path):
        before = len(state.tabs)
        state.tabs = [r for r in state.tabs if r["entry"].path != path]
        if len(state.tabs) != before:
            state.tab_index = 0

    def return_to_journal():
        conflict_msg = _leave_note()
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

    def _selection(buf):
        """The buffer's selection as (start, end), or None."""
        if not buf.selection_state:
            return None
        start = buf.selection_state.original_cursor_position
        end = buf.cursor_position
        return (start, end) if start <= end else (end, start)

    def _apply_edit(buf, edit):
        new_text, cursor = edit
        buf.set_document(Document(new_text, cursor), bypass_readonly=True)

    def do_bold():
        buf = editor_area.buffer
        _apply_edit(buf, toggle_bold(buf.text, buf.cursor_position, _selection(buf)))

    def do_italic():
        buf = editor_area.buffer
        _apply_edit(buf, toggle_italic(buf.text, buf.cursor_position, _selection(buf)))

    def do_footnote():
        buf = editor_area.buffer
        style = str(_load_config().get("footnote_style") or "inline")
        _apply_edit(buf, insert_footnote(buf.text, buf.cursor_position, style))

    def do_comment():
        buf = editor_area.buffer
        _apply_edit(buf, insert_comment(buf.text, buf.cursor_position))

    def do_insert_table():
        """A small empty table at the cursor, on lines of its own with a
        blank line either side (pandoc needs them), the cursor on the
        first header cell."""
        buf = editor_area.buffer
        doc = buf.document
        text, pos = doc.text, doc.cursor_position
        line_start = pos - doc.cursor_position_col
        line_end = pos + len(doc.current_line_after_cursor)
        at = line_end if doc.current_line.strip() else line_start
        before = text[:at]
        after = text[at:]
        if doc.current_line.strip():
            after = after[1:] if after.startswith('\n') else after
        lead = '' if not before or before.endswith('\n\n') else (
            '\n' if before.endswith('\n') else '\n\n')
        table = ("| Column 1 | Column 2 | Column 3 |\n"
                 "| --- | --- | --- |\n"
                 "|  |  |  |\n")
        tail = '' if after.startswith('\n') or not after else '\n'
        new = before + lead + table + tail + after
        buf.set_document(Document(new, len(before) + len(lead) + 2),
                         bypass_readonly=True)

    def do_insert_frontmatter():
        new_text, message = insert_frontmatter(editor_area.text)
        if new_text is not None:
            editor_area.buffer.set_document(Document(new_text, 0), bypass_readonly=True)
        show_notification(state, message)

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
            try:
                copy = state.storage.save_version_copy(entry, when, text)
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
        show_notification(state, f"Sharing notes at {state.share_url}", duration=6)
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
            elif not back_to_note():
                event.app.layout.focus(entry_search.window)

    def back_to_note():
        """After ^O or ^T: Esc goes back to the note it came from, opening
        nothing. False if the list wasn't reached that way."""
        if not (state.list_return and state.tabs):
            state.list_return = False
            return False
        state.pick_for_tab = False
        open_entry(str(state.tabs[state.tab_index]["entry"].path))
        return True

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
    def new_note():
        """Ask for a name, then open the new note in the tab in front."""
        async def _do():
            dlg = InputDialog(title="New Entry", label_text="Name:",
                              ok_text="Create")
            name = await show_dialog_as_float(state, dlg)
            if name:
                entry = state.storage.create_entry(name)
                open_entry(str(entry.path))

        asyncio.ensure_future(_do())

    @kb.add("n", filter=entry_list_focused)
    @kb.add("c-n", filter=entry_list_focused)
    def _(event):
        if state.showing_exports:
            return
        new_note()

    @kb.add("c-n", filter=is_editor & no_float)
    def _(event):
        new_note()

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

    def _selected_folder():
        idx = entry_list.selected_index
        if state.showing_exports or idx >= len(entry_list.items):
            return None
        key = entry_list.items[idx][0]
        return key[len(FOLDER_ROW):] if key and key.startswith(FOLDER_ROW) else None

    @kb.add("right", filter=entry_list_focused)
    def _(event):
        full = _selected_folder()
        if full is not None:
            _set_folder_open(full, True)

    @kb.add("left", filter=entry_list_focused)
    def _(event):
        full = _selected_folder()
        if full is not None:
            _set_folder_open(full, False)

    @kb.add("t", filter=entry_list_focused)
    def _(event):
        # Open the highlighted note in a tab beside the one already open.
        if state.showing_exports:
            return
        entry = _selected_entry()
        if entry:
            open_entry(str(entry.path), new_tab=True)

    @kb.add("c-pagedown", filter=is_editor & no_float)
    @kb.add("c-pageup", filter=is_editor & no_float)
    @kb.add(_KEY_CTRL_TAB, filter=is_editor & no_float)
    @kb.add(_KEY_CTRL_SHIFT_TAB, filter=is_editor & no_float)
    def _(event):
        switch_tab()

    # Ctrl+Shift+W: words, paragraphs, no count, as the palette's Toggle
    # count does.
    @kb.add(_KEY_CTRL_SHIFT_W, filter=is_editor & no_float)
    def _(event):
        state.show_word_count = (state.show_word_count + 1) % 3
        event.app.invalidate()

    # Ctrl+1 / Ctrl+2: straight to a tab, as ⌘1/⌘2 on the desktop.
    @kb.add(_KEY_CTRL_1, filter=is_editor & no_float)
    @kb.add(_KEY_CTRL_2, filter=is_editor & no_float)
    def _(event):
        i = 0 if event.key_sequence[0].key == _KEY_CTRL_1 else 1
        if i >= len(state.tabs):
            show_notification(
                state, "Only one note is open — (t) on the list opens"
                " another beside it.", duration=4.0)
        elif i != state.tab_index:
            switch_tab()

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
                try:
                    renamed = state.storage.rename_entry(entry, new_name)
                except FileExistsError:
                    show_notification(state, f"There's already a note called '{new_name}'.")
                    return
                _tabs_follow_rename(entry.path, renamed)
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
                _tabs_forget(entry.path)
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
        copy_name = state.storage.duplicate_entry(entry)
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
        """The desktop's Settings, in its sections and order, less what
        a terminal can't do; then the deck's own (Wi-Fi, Trash)."""
        cfg = _load_config()
        items = [
            (None, "General"),
            ("vault", f"Directory: {state.storage.vault_dir}"),
            ("citations", f"Citations: {'on' if state.citations else 'off'}"),
        ]
        if state.citations:
            items.append(("bib", "Bibliography: " + (Path(cfg.get("bib_file") or "").name
                                                     or "found in the directory")))
        if _is_desktop():
            items.append(("trash", f"Trash ({len(state.storage.list_trash())})"))
        items += [
            (None, "Interface"),
            ("scheme", f"Theme: {SCHEME_NAMES.get(state.color_scheme, state.color_scheme)}"),
        ]
        # Font size is read from and written to foot.ini, the deck's
        # terminal emulator. In the wrapper the terminal is xterm.js and
        # this setting would change nothing at all.
        if not _is_desktop():
            font = _get_foot_font_size()
            items.append(
                ("font",
                 f"Font size: {font if font is not None else 'default'}"
                 "  (applies on restart)"))
        items += [
            ("titles",
             f"List labels: {'title' if state.list_titles else 'file name'}"),
            ("folders",
             f"List folders: {'on' if state.group_folders else 'off'}"),
        ]
        # The preview pane does nothing on a narrow display (list-only
        # layout), so only offer it where it has an effect.
        if not _is_narrow():
            items.append(
                ("preview",
                 f"Preview pane: {'on' if state.show_preview else 'off'}"))
        if _is_desktop():
            items.append(("interface", "Switch to the new desktop interface"))
        items += [
            (None, "Editing"),
            ("width", f"Line width: {state.line_width.capitalize()}"),
            ("autosave",
             f"Save automatically: {'on' if state.autosave_secs else 'off'}"),
            ("footnotes", "Footnotes: "
             + ("reference [^1]" if cfg.get("footnote_style") == "reference"
                else "inline ^[ ]")),
            ("spell",
             f"Spelling language: {state.spell_lang or 'default'}"),
            (None, "Exporting"),
            ("pdfengine", f"PDF engine: {state.pdf_engine}"),
            ("exportfont", "Export font: "
             + (cfg.get("export_font") or f"{DEFAULT_EXPORT_FONT} (default)")),
        ]
        if not _is_desktop():
            items += [(None, "Device"), ("wifi", "Wi-Fi…"),
                      ("trash", f"Trash ({len(state.storage.list_trash())})")]
        return items

    @kb.add("o", filter=entry_list_focused)
    def _(event):
        if state.showing_exports:
            return

        async def _flow():
            idx, query = 0, ""
            while True:
                dlg = OptionsDialog(_options_items(), idx, query)
                choice = await show_dialog_as_float(state, dlg)
                if choice is None:
                    return
                idx, query = dlg.list.selected_index, dlg.query
                if choice == "folders":
                    state.group_folders = not state.group_folders
                    cfg = _load_config()
                    cfg["sidebar_folders"] = state.group_folders
                    _save_config(cfg)
                    _render_entries(entry_search.text)
                    update_preview()
                elif choice == "titles":
                    # Titles come from each note's frontmatter; a note
                    # without one keeps its file name. Reading them the
                    # first time takes about a second on a Pi Zero.
                    state.list_titles = not state.list_titles
                    cfg = _load_config()
                    cfg["sidebar_label"] = "title" if state.list_titles else "name"
                    _save_config(cfg)
                    _render_entries(entry_search.text)
                    update_preview()
                elif choice == "citations":
                    state.citations = not state.citations
                    cfg = _load_config()
                    cfg["citations"] = state.citations
                    _save_config(cfg)
                elif choice == "bib":
                    cur = _load_config().get("bib_file") or ""
                    d = InputDialog(
                        title="Bibliography",
                        label_text="Path to a .bib file (blank: find one in the directory):",
                        initial=cur, ok_text="Save", allow_empty=True)
                    val = await show_dialog_as_float(state, d)
                    if val is None:
                        continue
                    p = Path(val).expanduser() if val else None
                    if p and (p.suffix.lower() != ".bib" or not p.is_file()):
                        show_notification(state, "Not a .bib file \u2014 bibliography unchanged.")
                        continue
                    cfg = _load_config()
                    if p:
                        cfg["bib_file"] = str(p.resolve())
                    else:
                        cfg.pop("bib_file", None)
                    _save_config(cfg)
                    # Read again on the next citation.
                    state.bib_path, state.bib_entries = None, []
                elif choice == "preview":
                    state.show_preview = not state.show_preview
                    cfg = _load_config()
                    cfg["show_preview"] = state.show_preview
                    _save_config(cfg)
                    get_app().invalidate()
                elif choice == "width":
                    order = list(LINE_WIDTH_COLUMNS)
                    state.line_width = order[(order.index(state.line_width) + 1) % len(order)]
                    state.editor_width = LINE_WIDTH_COLUMNS[state.line_width]
                    cfg = _load_config()
                    cfg["line_width"] = state.line_width
                    _save_config(cfg)
                    get_app().invalidate()
                elif choice == "autosave":
                    # On or off, as on the desktop: on saves 30 seconds
                    # after typing stops (or the seconds set before).
                    state.autosave_secs = 0 if state.autosave_secs else 30
                    cfg = _load_config()
                    cfg["autosave_secs"] = state.autosave_secs
                    _save_config(cfg)
                elif choice == "footnotes":
                    cfg = _load_config()
                    cfg["footnote_style"] = ("inline" if cfg.get("footnote_style") == "reference"
                                             else "reference")
                    _save_config(cfg)
                elif choice == "exportfont":
                    families = await asyncio.get_running_loop().run_in_executor(
                        None, typst_font_families)
                    if not families:
                        show_notification(state, "typst not found — it lists the"
                                          " fonts an export can use.")
                        continue
                    cur = _load_config().get("export_font") or DEFAULT_EXPORT_FONT
                    names = [DEFAULT_EXPORT_FONT] + [
                        f for f in families if f != DEFAULT_EXPORT_FONT
                        and not f.startswith("De Gruyter Sans Math")]
                    chosen = await show_dialog_as_float(state, CommandPaletteDialog(
                        [(f + (" (default)" if f == DEFAULT_EXPORT_FONT else ""),
                          "current" if f == cur else "", f) for f in names],
                        title="Export font"))
                    if chosen:
                        cfg = _load_config()
                        cfg["export_font"] = "" if chosen == DEFAULT_EXPORT_FONT else chosen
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
                    # As desktop Settings says beside it.
                    show_notification(
                        state, "Legacy option. Only change this if you"
                        " know what you're doing.", duration=4.0)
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
                        title="Directory",
                        label_text="The folder in which notes reside:",
                        initial=str(state.storage.vault_dir),
                        ok_text="Save")
                    val = await show_dialog_as_float(state, d)
                    if val:
                        p = Path(val).expanduser()
                        if not p.is_dir():
                            show_notification(
                                state, "Not a folder — directory unchanged.")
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
                elif choice == "interface":
                    # Desktop only. The wrapper relaunches on exit code 43
                    # and, finding interface=gui, opens the new interface;
                    # its Settings switch back. No note is open here.
                    cfg = _load_config()
                    cfg["interface"] = "gui"
                    _save_config(cfg)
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
        if not back_to_note():
            event.app.layout.focus(entry_list.window)

    @kb.add("down", filter=search_focused)
    def _(event):
        if state.showing_exports:
            event.app.layout.focus(export_list.window)
        else:
            event.app.layout.focus(entry_list.window)

    @kb.add("enter", filter=search_focused)
    def _(event):
        filtered = _filter_entries(entry_search.text)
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
        elif cont[0]:  # empty item or quote line -> leave the list or quote
            buf.delete_before_cursor(
                count=len(buf.document.current_line_before_cursor))
            buf.insert_text(cont[1])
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

    # Footnote: ^K. (While Find is open, ^K is its "next match".)
    @kb.add("c-k", filter=editor_focused & ~find_panel_open)
    def _(event):
        do_footnote()

    # ^/ -- a terminal sends Ctrl+/ as ^_ .
    @kb.add("c-_", filter=editor_focused)
    def _(event):
        do_comment()

    @kb.add("c-w", filter=is_editor & no_float)
    def _(event):
        close_tab()

    @kb.add("c-o", filter=is_editor & no_float)
    def _(event):
        # Open: back to the list to choose a note for this tab. Esc there
        # goes back to this note.
        return_to_journal()
        state.list_return = True
        show_notification(state, "Choose a note to open (esc: back).", duration=3.0)

    @kb.add("c-t", filter=is_editor & no_float)
    def _(event):
        # Open in a new tab: the next note chosen on the list opens
        # beside this one.
        name = state.current_entry.name if state.current_entry else ""
        return_to_journal()
        state.pick_for_tab = True
        state.list_return = True
        show_notification(
            state, f"Choose a note to open beside '{name}' (esc: back).", duration=4.0)

    @kb.add("c-g", filter=is_editor & no_float)
    def _(event):
        toggle_keybindings()

    @kb.add("c-l", filter=is_editor & no_float)
    def _(event):
        open_outline()

    def open_outline():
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

    async def _insert_citation():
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
        key = await show_dialog_as_float(
            state, CitePickerDialog(state.bib_entries, citation_history()))
        if not key:
            return
        editor_area.buffer.insert_text(f"@{key}")
        try:
            record_citation_use(key)
        except OSError:
            pass

    @kb.add("c-r", filter=editor_focused)
    def _(event):
        if not state.citations:
            show_notification(state, "Citations are off: turn them on in"
                              " Options ((o) on the list).", duration=4.0)
            return
        asyncio.ensure_future(_insert_citation())

    @kb.add("c-p", filter=no_float)
    def _(event):
        async def _do_full():
            if state.screen == "editor":

                async def cmd_export_pdf():
                    await run_export("pdf")

                async def cmd_export_docx():
                    await run_export("docx")

                async def cmd_cite():
                    await _insert_citation()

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

                def cmd_word_count():
                    state.show_word_count = (state.show_word_count + 1) % 3
                    get_app().invalidate()

                # The desktop's palette, in its order and with its names;
                # the hint is the command's key, if it has one. Then what
                # the desktop does with a click or its own form instead:
                # front matter (Document details), the count (the status
                # bar), and the tabs.
                cmds = [
                    ("Export as PDF", "", cmd_export_pdf),
                    ("Export as Word document", "", cmd_export_docx),
                    ("Find and replace", _key("^F"), cmd_find),
                ] + ([("Insert citation", _key("^R"), cmd_cite)] if state.citations else []) + [
                    ("Insert comment", _key("^/"), do_comment),
                    ("Insert footnote", _key("^K"), do_footnote),
                    ("Insert frontmatter", "", do_insert_frontmatter),
                    ("Insert table", "", do_insert_table),
                    ("Spell check", "", cmd_spell_check),
                    ("Version history", "", cmd_version_history),
                    ("Outline", _key("^L"), open_outline),
                    ("Keybindings", _key("^G"), toggle_keybindings),
                    ("Markdown reference", "", cmd_markdown_help),
                    ("Toggle count", "" if _is_desktop() else "^⇧W", cmd_word_count),
                ]
                if len(state.tabs) > 1:
                    cmds += [("Switch tab", "^PgUp" if _is_desktop()
                              else "^Tab", switch_tab)]
                cmds += [("Close tab", _key("^W"), close_tab)]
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


# Line width: the desktop's setting (line_width), as a column count here.
# Full is the whole screen.
LINE_WIDTH_COLUMNS = {"narrow": 70, "medium": 90, "wide": 110, "full": 0}


def _line_width_from(cfg) -> str:
    """The line width setting; before there was one, what the deck's old
    Editor width (a column count, 0 for full) comes closest to, so
    nothing moves. A desktop with neither opens at Medium, as its own
    window does."""
    lw = cfg.get("line_width")
    if lw in LINE_WIDTH_COLUMNS:
        return lw
    if "editor_width" not in cfg:
        return "medium" if _is_desktop() else "full"
    try:
        cols = int(cfg.get("editor_width") or 0)
    except (TypeError, ValueError):
        cols = 0
    if not cols:
        return "full"
    return "narrow" if cols <= 75 else "medium" if cols <= 95 else "wide"


# The export font when none is chosen: the templates' own first choice.
DEFAULT_EXPORT_FONT = "De Gruyter Serif"


# How the desktop names the color schemes ("light" is the sepia one,
# which it calls Warm; its white Light is shown here as Warm).
SCHEME_NAMES = {"dark": "Dark", "light": "Warm", "green": "Green", "amber": "Amber"}


# The id of a folder's row on the note list: never a real path.
FOLDER_ROW = "\x00folder:"

_ORDERED_ITEM = re.compile(r"^(\s*)(\d{1,9})([.)])(?=\s|$)")


def _indent_width(s: str) -> int:
    return len(s[:len(s) - len(s.lstrip())].replace("\t", "    "))


def renumber_edits(lines, touched):
    """The desktop's renumberEdits (desktop/src/gui/rules.ts): renumber the
    numbered lists the touched lines (0-based) are in, counting on from
    each list's first number. Returns (line, start, end, text) edits to
    the numbers. Only the list at a touched item's own depth; a list ends
    at a line less indented than its items that is not one of them."""
    edits, done = {}, set()
    for at in touched:
        m = _ORDERED_ITEM.match(lines[at]) if 0 <= at < len(lines) else None
        if not m:
            continue
        ind, sep = _indent_width(m.group(1)), m.group(3)

        def is_item(t, ind=ind, sep=sep):
            x = _ORDERED_ITEM.match(t)
            return bool(x) and _indent_width(x.group(1)) == ind and x.group(3) == sep

        def inside(t, ind=ind):
            return not t.strip() or _indent_width(t) > ind

        first = at
        for j in range(at - 1, -1, -1):
            if is_item(lines[j]):
                first = j
            elif not inside(lines[j]):
                break
        if (first, ind) in done:
            continue
        done.add((first, ind))
        n = int(_ORDERED_ITEM.match(lines[first]).group(2))
        for j in range(first, len(lines)):
            t = lines[j]
            if is_item(t):
                x = _ORDERED_ITEM.match(t)
                if x.group(2) != str(n):
                    a = len(x.group(1))
                    edits[j] = (j, a, a + len(x.group(2)), str(n))
                n += 1
            elif not inside(t):
                break
    return list(edits.values())


# Keys a terminal can't tell apart from others (Ctrl+Tab is Tab, Ctrl+1 is
# 1), which the deck's foot sends as "CSI u" sequences instead -- see
# support/foot-keys.ini, which run.sh hooks into the deck's foot.ini.
# Elsewhere these sequences never arrive and the keys do what they did.
_KEY_CTRL_TAB, _KEY_CTRL_SHIFT_TAB, _KEY_CTRL_1, _KEY_CTRL_2 = (
    Keys.F21, Keys.F22, Keys.F23, Keys.F24)
_KEY_CTRL_SHIFT_W = Keys.F20
ANSI_SEQUENCES.update({
    "\x1b[9;5u": _KEY_CTRL_TAB, "\x1b[9;6u": _KEY_CTRL_SHIFT_TAB,
    "\x1b[49;5u": _KEY_CTRL_1, "\x1b[50;5u": _KEY_CTRL_2,
    "\x1b[119;6u": _KEY_CTRL_SHIFT_W,
})


def main() -> None:
    # The desktop interface runs the same program as a service instead of
    # a terminal UI; the deck never passes this.
    if "--serve" in sys.argv[1:]:
        from folio_service import serve
        sys.exit(serve())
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
            # Added to what is there, not in place of it: settings saved
            # before a vault was ever chosen are kept.
            cfg["vault"] = str(data_dir)
            _save_config(cfg)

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
