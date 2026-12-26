#!/usr/bin/env python3
"""
Tests for Folio data models, .bib parsing, and export helpers.
"""

import os
import tempfile
import zipfile
from pathlib import Path

# Add source paths for imports
import sys
sys.path.insert(0, str(Path(__file__).parent))

import folio
import folio_core
from folio import (
    Entry, BibEntry, VaultStorage, fuzzy_filter, fuzzy_filter_entries,
    parse_bib_lightweight, _find_bib_file, _load_bib_entries,
    parse_yaml_frontmatter, resolve_reference_doc,
    detect_pandoc, detect_libreoffice, detect_typst,
    _generate_lua_filter, _lua_basic_filter,
    _lua_coverpage_filter, _lua_header_filter,
    _postprocess_docx, _REFS_DIR,
    _author_lastname, _format_export_date, _typst_str, _typst_wrapper,
    _pdf_engine, _resolve_bib_path, _bundled_bin, _TEMPLATES_DIR, _initial_pdf_engine, _strip_frontmatter, _resolve_csl_path,
    _list_continuation, _ensure_writable, MarkdownLexer,
    _get_foot_font_size, _set_foot_font_size, COLOR_SCHEMES,
    _env_bin, _config_path, _default_vault, _normalise_pasted,
    _detect_clipboard, _no_console, safe_entry_name, _ILLEGAL_CHARS,
    _load_config, _env, _legacy_config_path,
    _template_name, _DEFAULT_TEMPLATE, _default_csl_path, _CSL_DIR,
    _column_widths, _cell_text_rows, _autofit_tables, _TEXT_WIDTH_TWIPS,
    _bib_blocks, _filter_bib, _cited_keys, _narrow_bib,
    _wrap_bibliography,
    _PANDOC_RTS, _rts_rejected, _PANDOC_TIMEOUT, _PANDOC_CITE_TIMEOUT,
    _FONTS_DIR,
    _strip_bib_noise, _bib_value_end, _bib_openers,
)


def test_vault_storage():
    with tempfile.TemporaryDirectory() as tmpdir:
        storage = VaultStorage(Path(tmpdir))

        # Directories created
        assert (Path(tmpdir) / "pdf").is_dir()
        assert (Path(tmpdir) / "docx").is_dir()

        # Create entry
        entry = storage.create_entry("Test Note")
        assert entry.name == "Test Note"
        assert entry.path.exists()
        assert entry.path.suffix == ".md"

        # Save and read
        storage.save_entry(entry, "# Hello\n\nWorld.")
        content = storage.read_entry(entry)
        assert content == "# Hello\n\nWorld."

        # List entries
        entries = storage.list_entries()
        assert len(entries) == 1
        assert entries[0].name == "Test Note"

        # Rename
        renamed = storage.rename_entry(entry, "Renamed Note")
        assert renamed.name == "Renamed Note"
        assert renamed.path.exists()
        assert not entry.path.exists()

        # Read renamed
        content = storage.read_entry(renamed)
        assert content == "# Hello\n\nWorld."

        # Delete
        storage.delete_entry(renamed)
        assert len(storage.list_entries()) == 0

    print("  VaultStorage OK")


def test_entry_dataclass():
    p = Path("/tmp/test.md")
    e = Entry(path=p, name="test", modified=1234567890.0)
    assert e.path == p
    assert e.name == "test"
    assert e.modified == 1234567890.0
    print("  Entry dataclass OK")


def test_bib_entry_dataclass():
    b = BibEntry(citekey="smith2020")
    assert b.citekey == "smith2020"
    print("  BibEntry dataclass OK")


def test_parse_bib_lightweight():
    bib_text = """
@book{fitzgerald1925,
  author = {Fitzgerald, F. Scott},
  title = {The Great Gatsby},
  year = {1925},
  publisher = {Scribner},
}

@article{smith2020,
  author = {Smith, John},
  title = {The Symbolism of the Green Light},
  journal = {American Literature Quarterly},
  year = {2020},
  volume = {45},
}

@misc{web2023,
  title = {Understanding Gatsby},
  year = {2023},
}
"""
    entries = parse_bib_lightweight(bib_text)
    assert len(entries) == 3

    assert entries[0].citekey == "fitzgerald1925"
    assert entries[1].citekey == "smith2020"
    assert entries[2].citekey == "web2023"

    print("  parse_bib_lightweight OK")


def test_find_bib_file():
    with tempfile.TemporaryDirectory() as tmpdir:
        vault = Path(tmpdir)

        # No sources dir
        assert _find_bib_file(vault) is None

        # Empty sources dir
        (vault / "sources").mkdir()
        assert _find_bib_file(vault) is None

        # With a .bib file
        bib = vault / "sources" / "refs.bib"
        bib.write_text("@book{test, author={A}, title={B}}", encoding="utf-8")
        result = _find_bib_file(vault)
        assert result is not None
        assert result.name == "refs.bib"

    print("  _find_bib_file OK")


def test_load_bib_entries():
    with tempfile.TemporaryDirectory() as tmpdir:
        vault = Path(tmpdir)
        (vault / "sources").mkdir()
        bib = vault / "sources" / "library.bib"
        bib.write_text('@book{doe2021, author={Doe, Jane}, title={A Book}}', encoding="utf-8")

        entries, path, mtime, error = _load_bib_entries(vault)
        assert len(entries) == 1
        assert entries[0].citekey == "doe2021"
        assert path is not None
        assert mtime > 0
        assert error == ""

    print("  _load_bib_entries OK")


def test_fuzzy_filter():
    entries = [
        BibEntry(citekey="fitzgerald1925"),
        BibEntry(citekey="smith2020"),
        BibEntry(citekey="hemingway1952"),
    ]

    results = fuzzy_filter(entries, "fitzgerald")
    assert len(results) >= 1
    assert results[0].citekey == "fitzgerald1925"

    results = fuzzy_filter(entries, "")
    assert len(results) == 3

    results = fuzzy_filter(entries, "smith2020")
    assert len(results) >= 1
    assert results[0].citekey == "smith2020"

    print("  Fuzzy filter OK")


def test_fuzzy_filter_entries():
    entries = [
        Entry(path=Path("/tmp/essay.md"), name="essay", modified=100.0),
        Entry(path=Path("/tmp/notes.md"), name="notes", modified=200.0),
        Entry(path=Path("/tmp/draft.md"), name="draft", modified=300.0),
    ]

    results = fuzzy_filter_entries(entries, "essay")
    assert len(results) >= 1
    assert results[0].name == "essay"

    results = fuzzy_filter_entries(entries, "")
    assert len(results) == 3

    print("  Fuzzy filter entries OK")


def test_parse_yaml_frontmatter():
    # Basic extraction
    content = "---\ntitle: My Essay\nauthor: John Smith\ndate: 2025-03-07\n---\n\nBody text."
    yaml = parse_yaml_frontmatter(content)
    assert yaml["title"] == "My Essay"
    assert yaml["author"] == "John Smith"
    assert yaml["date"] == "2025-03-07"
    print("  Basic frontmatter OK")

    # Quoted values
    content2 = '---\ntitle: "My Quoted Title"\nauthor: \'Jane Doe\'\n---\n\nBody.'
    yaml2 = parse_yaml_frontmatter(content2)
    assert yaml2["title"] == "My Quoted Title"
    assert yaml2["author"] == "Jane Doe"
    print("  Quoted values OK")

    # No frontmatter
    yaml3 = parse_yaml_frontmatter("Just some text without frontmatter.")
    assert yaml3 == {}
    print("  No frontmatter OK")

    # Empty frontmatter
    yaml4 = parse_yaml_frontmatter("---\n\n---\n\nBody.")
    assert yaml4 == {}
    print("  Empty frontmatter OK")


def test_resolve_reference_doc():
    with tempfile.TemporaryDirectory() as tmpdir:
        import folio
        orig_refs = folio_core._REFS_DIR

        # Create a fake refs dir
        fake_refs = Path(tmpdir) / "refs"
        fake_refs.mkdir()
        folio_core._REFS_DIR = fake_refs

        try:
            # No docs at all
            assert resolve_reference_doc({}) is None
            print("  Missing refs dir OK")

            # Create default
            (fake_refs / "double.docx").write_bytes(b"fake")
            result = resolve_reference_doc({})
            assert result is not None
            assert result.name == "double.docx"
            print("  Default fallback OK")

            # Explicit ref
            (fake_refs / "single.docx").write_bytes(b"fake")
            result = resolve_reference_doc({"spacing": "single"})
            assert result is not None
            assert result.name == "single.docx"
            print("  Explicit spacing OK")

            # Explicit spacing that doesn't exist falls back to default
            result = resolve_reference_doc({"spacing": "nonexistent"})
            assert result is not None
            assert result.name == "double.docx"
            print("  Missing explicit spacing fallback OK")
        finally:
            folio_core._REFS_DIR = orig_refs


def test_lua_filter_generation():
    # Basic filter
    basic = _lua_basic_filter()
    assert "function Pandoc" in basic
    assert "pageBreakBefore" in basic
    assert "Bibliography" in basic
    assert "w:hanging" in basic
    print("  Basic filter OK")

    # Coverpage filter
    yaml = {"title": "Test", "author": "Smith", "style": "chicago"}
    cover = _lua_coverpage_filter(yaml)
    assert "function Meta" in cover
    assert "function Pandoc" in cover
    assert "pageBreakBefore" in cover
    assert "w:hanging" in cover
    assert '"Test"' in cover or "Test" in cover
    print("  Coverpage filter OK")

    # Header filter
    yaml2 = {"title": "Essay", "author": "Doe", "style": "mla"}
    header = _lua_header_filter(yaml2)
    assert "function Meta" in header
    assert "function Pandoc" in header
    assert "w:hanging" in header
    assert "MLA" in header
    print("  Header filter OK")

    # Dispatcher
    assert _generate_lua_filter({"style": "chicago"}) == _lua_coverpage_filter({})
    assert _generate_lua_filter({"style": "mla"}) == _lua_header_filter({})
    assert _generate_lua_filter({}) == _lua_basic_filter()
    print("  Dispatcher OK")


def test_author_lastname():
    # Explicit lastname wins over a derived one.
    assert _author_lastname({"author": "Jane Doe", "lastname": "Smith"}) == "Smith"
    assert _author_lastname({"author": "Jane Doe"}) == "Doe"
    assert _author_lastname({"author": "Jane van der Berg"}) == "Berg"
    assert _author_lastname({"author": "Prince"}) == "Prince"
    assert _author_lastname({}) == ""
    assert _author_lastname({"author": "   "}) == ""
    print("  Lastname derivation OK")


def test_format_export_date():
    # Turabian and MLA render the same date differently; both drop the
    # zero padding, matching the two Lua format_date functions.
    turabian = {"date": "2026-01-05", "style": "chicago"}
    mla = {"date": "2026-01-05", "style": "mla"}
    assert _format_export_date(turabian) == "January 5, 2026"
    assert _format_export_date(mla) == "5 January 2026"
    # No style: behaves like Turabian, as the basic Lua filter does.
    assert _format_export_date({"date": "2026-12-31"}) == "December 31, 2026"
    # Anything unparseable passes through untouched.
    assert _format_export_date({"date": "Spring 2026"}) == "Spring 2026"
    assert _format_export_date({"date": "2026-13-01"}) == "2026-13-01"
    assert _format_export_date({}) == ""
    print("  Export date formatting OK")


def test_typst_str():
    assert _typst_str("plain") == '"plain"'
    # Quotes and backslashes must not break out of the literal -- these
    # come from user frontmatter, so they are the injection surface.
    assert _typst_str('say "hi"') == '"say \\"hi\\""'
    assert _typst_str("back\\slash") == '"back\\\\slash"'
    print("  Typst string quoting OK")


def test_typst_wrapper():
    y = {"title": "T", "author": "Jane Doe", "course": "C",
         "instructor": "I", "date": "2026-01-05", "style": "mla",
         "spacing": "single"}
    src = _typst_wrapper(y, "body.typ")
    assert '#import "folio.typ": conf' in src
    assert '#show: conf.with(' in src
    assert '#include "body.typ"' in src
    assert 'title: "T",' in src
    assert 'spacing: "single",' in src
    # Derived fields, not raw frontmatter.
    assert 'lastname: "Doe",' in src
    assert 'date: "5 January 2026",' in src
    # The bibliography is pandoc's job now, so the wrapper must not try to
    # hand Typst one -- that path renders note-style citations as nested
    # footnotes and loses them.
    assert "bib:" not in src and "csl:" not in src

    # Absent frontmatter still produces every parameter, so the template
    # never sees a missing argument.
    bare = _typst_wrapper({}, "body.typ")
    for key in ("title", "subtitle", "author", "course", "instructor",
                "date", "style", "spacing", "lastname"):
        assert f"{key}: " in bare, key
    # spacing falls back to the default rather than an empty string.
    assert 'spacing: "double",' in bare
    # An export font is passed only when one is chosen: a deck's main.typ
    # stays exactly as it was.
    assert "font:" not in bare
    assert 'font: "Baskerville",' in _typst_wrapper({}, "body.typ", "Baskerville")
    print("  Typst wrapper OK")


def test_templates_accept_every_wrapper_argument():
    # The wrapper passes every field to whichever template the style picks,
    # and Typst rejects an argument a template does not declare -- so a
    # field added to the wrapper but missed in one template fails that
    # style's every export, and only at export time.
    import re
    keys = re.findall(r"^  (\w+): ", _typst_wrapper({}, "body.typ", "Some Font"), re.M)
    assert "subtitle" in keys
    for tpl in sorted(_TEMPLATES_DIR.glob("*.typ")):
        src = tpl.read_text(encoding="utf-8")
        conf = src[src.index("#let conf("):]
        params = conf[:conf.index(") = {")]
        for key in keys:
            assert re.search(rf"^\s+{key}:", params, re.M), (tpl.name, key)
    print("  Templates accept every wrapper argument OK")


def test_subtitle_in_docx_filters():
    y = {"title": "Men Without Chests",
         "subtitle": "Lewis on the Emotions"}
    for style in ("chicago", "mla"):
        lua = _generate_lua_filter(dict(y, style=style))
        assert 'local meta_subtitle = "Lewis on the Emotions"' in lua, style
        # Removed from the metadata, or pandoc prints it a second time in
        # the reference document's Subtitle style.
        assert "meta.subtitle = nil" in lua, style
    # No subtitle: nothing to place, and the title is emitted as before.
    lua = _generate_lua_filter({"title": "T", "style": "chicago"})
    assert 'local meta_subtitle = ""' in lua
    print("  Subtitle in docx filters OK")


def test_typst_template_exists():
    # The wrapper imports this by name; a rename would only surface at
    # export time otherwise.
    assert (_TEMPLATES_DIR / "folio.typ").is_file()
    print("  Typst template present OK")


def test_template_selection():
    # style: is the single key. No style -- or no frontmatter at all --
    # is folio.typ, the docx-derived template, which is Turabian minus
    # the cover page.
    assert _template_name({}) == _DEFAULT_TEMPLATE == "folio.typ"
    assert _template_name({"style": ""}) == "folio.typ"
    assert _template_name({"style": None}) == "folio.typ"
    assert _template_name({"title": "no style key"}) == "folio.typ"

    # The two style-guide templates, tolerant of case and whitespace.
    assert _template_name({"style": "mla"}) == "mla.typ"
    assert _template_name({"style": "  MLA "}) == "mla.typ"
    assert _template_name({"style": "chicago"}) == "turabian.typ"
    assert _template_name({"style": "turabian"}) == "turabian.typ"

    # A typo must not cost a student their export.
    assert _template_name({"style": "mla-9"}) == "folio.typ"

    # template: was the old key and is gone; it must not still work.
    assert _template_name({"template": "mla"}) == "folio.typ"
    print("  Template selection OK")


def test_new_templates_exist():
    # Selected by name at export time, so a rename or a missing file only
    # surfaces when a student presses export.
    for name in ("folio.typ", "mla.typ", "turabian.typ"):
        assert (_TEMPLATES_DIR / name).is_file(), name
    print("  Style-guide templates present OK")


def test_new_templates_expose_conf():
    # _typst_wrapper emits `#import "folio.typ": conf` against whichever
    # file was copied in, so every template must expose conf() with the
    # same parameters or the wrapper fails to compile.
    required = ("title", "author", "course", "instructor", "date",
                "style", "spacing", "lastname")
    for name in ("mla.typ", "turabian.typ"):
        src = (_TEMPLATES_DIR / name).read_text(encoding="utf-8")
        assert "#let conf(" in src, name
        for param in required:
            assert f"{param}:" in src, (name, param)
    print("  Template conf() signatures OK")


def test_mla_date_keys_off_style():
    # MLA writes the day first. Everything else, including no style at
    # all, gets the month-first form.
    assert _format_export_date(
        {"date": "2026-08-14", "style": "mla"}) == "14 August 2026"
    assert _format_export_date({"date": "2026-08-14"}) == "August 14, 2026"
    assert _format_export_date(
        {"date": "2026-08-14", "style": "chicago"}) == "August 14, 2026"
    # The retired key must not smuggle MLA formatting back in.
    assert _format_export_date(
        {"date": "2026-08-14", "template": "mla"}) == "August 14, 2026"
    print("  MLA date keys off style OK")


def test_folio_template_untouched_by_new_ones():
    # The docx-derived template is the reference the LibreOffice chain is
    # compared against. If MLA fixes ever get applied to it by mistake,
    # that comparison silently stops meaning anything -- so pin the two
    # properties that make it docx-derived rather than style-guide-derived.
    src = (_TEMPLATES_DIR / "folio.typ").read_text(encoding="utf-8")
    # What actually separates the docx-derived template from the
    # style-guide ones: a paragraph gap and the docx top margin. MLA has
    # neither.
    #
    # Note this does NOT include the first-line indent. An earlier version
    # of this test asserted folio.typ had none, which pinned a bug in
    # place: refs/*.docx carries w:ind w:firstLine="720" and the template
    # had simply never transcribed it, so the two engines wrapped their
    # lines in different places. Both templates indent; they differ on
    # margin and paragraph gap.
    assert "para-extra" in src, "folio.typ lost its docx paragraph gap"
    assert "1.531in" in src, "folio.typ lost its docx top margin"
    mla = (_TEMPLATES_DIR / "mla.typ").read_text(encoding="utf-8")
    assert "para-extra" not in mla, "mla.typ gained a docx paragraph gap"
    assert "1.531in" not in mla, "mla.typ gained the docx top margin"
    print("  folio.typ still docx-derived OK")


def test_first_line_indent_matches_reference_docx():
    # refs/*.docx sets w:ind w:firstLine="720" on BodyText -- half an inch
    # on every paragraph. folio.typ exists to mirror those documents, so
    # if one grows an indent the other has to have it too.
    import zipfile, re as _re
    for ref in ("double.docx", "single.docx"):
        xml = zipfile.ZipFile(_REFS_DIR / ref).read(
            "word/styles.xml").decode("utf-8")
        m = _re.search(
            r'<w:style [^>]*w:styleId="BodyText".*?</w:style>', xml, _re.S)
        assert m and 'w:firstLine="720"' in m.group(0), ref
    src = (_TEMPLATES_DIR / "folio.typ").read_text(encoding="utf-8")
    assert "first-line-indent" in src and "0.5in" in src
    print("  First-line indent matches reference docx OK")


def test_line_box_pinned_explicitly():
    # text.top-edge: "ascender" resolves to the font's *typo* ascender --
    # 0.693em for real Times New Roman, not the 0.891em the leading
    # constants are derived against. Using the keyword silently shrinks
    # the line box to 0.907em and puts double spacing at 2.10em where
    # LibreOffice renders 2.30em. Every template must pin it by length.
    for name in ("folio.typ", "mla.typ", "turabian.typ"):
        src = (_TEMPLATES_DIR / name).read_text(encoding="utf-8")
        assert 'top-edge: "ascender"' not in src, name
        assert 'bottom-edge: "descender"' not in src, name
        assert "box-top = 0.891em" in src, name
        assert "box-bottom = -0.216em" in src, name
        assert "top-edge: box-top" in src, name
    print("  Line box pinned by length OK")


def test_folio_typ_has_no_style_branches():
    # folio.typ is now reached only by notes with no style: or an
    # unrecognised one -- mla and chicago have templates of their own. It
    # therefore renders its front matter unconditionally, and carries no
    # running head, which belonged to those styles. Its footer is the page
    # number alone, centred, as the Word export's reference document has.
    #
    # The unconditional part matters: the front matter used to be guarded
    # on `style == "" or style == "basic"`, so a note whose style: was a
    # typo fell back to this template and then silently lost its title,
    # author and date.
    src = (_TEMPLATES_DIR / "folio.typ").read_text(encoding="utf-8")
    code = "\n".join(l for l in src.splitlines()
                     if not l.lstrip().startswith("//"))
    assert "style ==" not in code, "folio.typ regained a style branch"
    assert "header:" not in code, "folio.typ regained a running head"
    assert code.count("footer:") == 1 and "counter(page).display" in code, \
        "folio.typ's footer should be the page number"

    # The parameter itself has to stay: _typst_wrapper passes the same
    # arguments to every template, so dropping it breaks the import.
    assert "style:" in code
    for param in ("title", "author", "course", "instructor", "date",
                  "spacing", "lastname"):
        assert f"{param}:" in code, param
    print("  folio.typ is the unstyled template OK")


def test_default_csl_by_style():
    # Without this, pandoc falls back to its built-in chicago-author-date
    # and a Turabian note asking for footnotes silently renders
    # "(Smith 2020)" -- a plausible document in the wrong style.
    assert _default_csl_path({"style": "chicago"}).name == \
        "chicago-notes-bibliography.csl"
    assert _default_csl_path({"style": "turabian"}).name == \
        "chicago-notes-bibliography.csl"
    assert _default_csl_path({"style": "MLA "}).name == \
        "modern-language-association.csl"
    # No style, and unknown styles, stay on pandoc's default.
    assert _default_csl_path({}) is None
    assert _default_csl_path({"style": "apa"}) is None
    print("  Default CSL by style OK")


def test_explicit_csl_wins_over_default():
    with tempfile.TemporaryDirectory() as td:
        vault = Path(td)
        (vault / "sources").mkdir()
        own = vault / "sources" / "house.csl"
        own.write_text("<style/>", encoding="utf-8")

        # A vault that curated its own style keeps it.
        got = _resolve_csl_path({"style": "chicago", "csl": "sources/house.csl"}, vault)
        assert got == own, got

        # Named but missing -- an absolute path from another machine, say.
        # Better the style's default than pandoc's unrelated one.
        got = _resolve_csl_path(
            {"style": "chicago", "csl": "/gone/elsewhere.csl"}, vault)
        assert got is not None and got.name == "chicago-notes-bibliography.csl"

        # Still nothing to fall back to when the style implies no default.
        assert _resolve_csl_path({"csl": "/gone/elsewhere.csl"}, vault) is None
    print("  Explicit csl: wins over the default OK")


def test_bundled_csls_are_the_right_class():
    # class="note" is what makes Chicago render footnotes rather than
    # author-date; "in-text" is what MLA needs. Swapping the files for
    # the wrong variant would look fine until someone read the output.
    chicago = (_CSL_DIR / "chicago-notes-bibliography.csl").read_text(
        encoding="utf-8")
    assert 'class="note"' in chicago
    mla = (_CSL_DIR / "modern-language-association.csl").read_text(
        encoding="utf-8")
    assert 'class="in-text"' in mla
    # Redistributed under CC BY-SA; keep the rights element intact.
    for src in (chicago, mla):
        assert "creativecommons.org/licenses/by-sa" in src
    print("  Bundled CSLs are the right class OK")


def test_column_widths_fit_the_page():
    rows = [["Date", "Period", "Class", "Notes"],
            ["26 Aug", "1", "Rhetoric", "Lesson: Intro to thesis project"],
            ["14 Sep", "1", "Rhetoric",
             "Lesson: relationship and circumstance; speech 01 proposal work"]]
    w = _column_widths(rows)
    assert len(w) == 4
    assert sum(w) <= _TEXT_WIDTH_TWIPS, sum(w)
    # The prose column takes the slack; the narrow ones stay narrow.
    assert w[3] > sum(w[:3]), w
    # And none is squeezed below its longest word. pandoc's dash-derived
    # widths gave "Date" 5% of the page and wrapped it to three lines.
    for i, col in enumerate(("Date", "Period", "Class")):
        assert w[i] >= len(col) * 100, (col, w[i])
    print("  Column widths fit the page OK")


def test_column_widths_edge_cases():
    # A table of nothing must not divide by zero or emit a negative width.
    assert _column_widths([]) == []
    assert _column_widths([[]]) == []
    # Ragged rows: size to the widest row rather than crashing.
    w = _column_widths([["a"], ["a", "b", "c"]])
    assert len(w) == 3 and all(x > 0 for x in w)
    # Every column wanting more than its share still fits the page.
    long = "x" * 400
    w = _column_widths([[long, long, long]])
    assert sum(w) <= _TEXT_WIDTH_TWIPS and all(x > 0 for x in w), w
    print("  Column width edge cases OK")


def test_autofit_rewrites_table_widths():
    doc = (b'<w:document><w:body><w:tbl><w:tblGrid>'
           b'<w:gridCol w:w="392"/><w:gridCol w:w="6610"/></w:tblGrid>'
           b'<w:tr><w:tc><w:tcW w:type="dxa" w:w="392"/><w:p><w:r>'
           b'<w:t>Date</w:t></w:r></w:p></w:tc>'
           b'<w:tc><w:tcW w:type="dxa" w:w="6610"/><w:p><w:r>'
           b'<w:t>Notes about the lesson</w:t></w:r></w:p></w:tc></w:tr>'
           b'</w:tbl></w:body></w:document>')
    out = _autofit_tables(doc).decode("utf-8")
    assert 'w:w="392"' not in out, "pandoc's dash-derived width survived"
    assert out.count("<w:gridCol") == 2
    print("  Autofit rewrites table widths OK")


def test_cell_text_rows():
    tbl = ('<w:tbl><w:tr><w:tc><w:p><w:r><w:t>A</w:t></w:r>'
           '<w:r><w:t xml:space="preserve"> B</w:t></w:r></w:p></w:tc>'
           '<w:tc><w:p><w:r><w:t>C</w:t></w:r></w:p></w:tc></w:tr></w:tbl>')
    # Runs within a cell must join: pandoc splits a cell across runs at
    # every formatting change, and measuring only the first would size
    # the column to a fragment.
    assert _cell_text_rows(tbl) == [["A B", "C"]]
    print("  Cell text extraction OK")


BIB_SAMPLE = """@string{jbl = {Journal of Biblical Literature}}

@article{alpha2020,
  title = {A Title (with an unclosed paren},
  abstract = {Prose (like this one has stray parens},
  journal = jbl,
}

@book{beta2021,
  title = {Another {{Braced}} Title},
  note = {He said "quoted" here},
}

@incollection{gamma2022,
  crossref = {beta2021},
  title = {Depends on beta},
}

@book{delta2023,
  title = {Unused},
}
"""


def test_bib_blocks_survive_unbalanced_parens():
    # The failure that made this necessary: a real 800-entry library has
    # abstracts with "(" and no ")", and counting parens as delimiters
    # made one entry swallow the remaining 710KB. BibTeX only treats
    # parens as delimiters when the entry opened with one.
    blocks = _bib_blocks(BIB_SAMPLE)
    keys = [k for _, k, _ in blocks if k]
    assert keys == ["alpha2020", "beta2021", "gamma2022", "delta2023"], keys
    kinds = [kind for kind, _, _ in blocks]
    assert kinds[0] == "string"
    print("  Bib parsing survives unbalanced parens OK")


def test_bib_blocks_paren_delimited_entry():
    # The other delimiter still has to work.
    blocks = _bib_blocks("@article(paren2020, title = {T})")
    assert [k for _, k, _ in blocks] == ["paren2020"], blocks
    print("  Paren-delimited entries OK")


def test_filter_bib_keeps_what_is_cited():
    out = _filter_bib(BIB_SAMPLE, {"alpha2020"})
    assert out and "alpha2020" in out
    assert "delta2023" not in out, "kept an uncited entry"
    # @string macros must survive: an entry referencing one renders
    # wrongly without it.
    assert "@string" in out
    print("  Filter keeps what is cited OK")


def test_filter_bib_follows_crossref():
    out = _filter_bib(BIB_SAMPLE, {"gamma2022"})
    assert out and "gamma2022" in out
    assert "beta2021" in out, "crossref target dropped"
    print("  Filter follows crossref OK")


def test_filter_bib_gives_up_rather_than_lose_a_source():
    # Nothing recognisable: better to hand pandoc the original than to
    # silently drop every citation.
    assert _filter_bib("not a bibliography at all", {"x"}) is None
    # A key that is not in the file at all cannot be satisfied by
    # filtering, so there is nothing to gain and a fallback is right.
    assert _filter_bib(BIB_SAMPLE, {"nosuchkey"}) is None
    print("  Filter gives up rather than lose a source OK")


def test_narrow_bib_falls_back_when_unhelpful():
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        bib = d / "refs.bib"
        bib.write_text(BIB_SAMPLE, encoding="utf-8")
        # A note citing nothing keeps the original path.
        assert _narrow_bib(bib, "no citations here", d) == bib
        # A note citing something gets a smaller file.
        out = _narrow_bib(bib, "text [@alpha2020]", d)
        assert out != bib and out.exists()
        assert len(out.read_text(encoding="utf-8")) < len(BIB_SAMPLE)
        # A missing file is not fatal.
        assert _narrow_bib(d / "gone.bib", "[@alpha2020]", d) == d / "gone.bib"
    print("  Narrow-bib fallbacks OK")


def test_cited_keys_extraction():
    keys = _cited_keys("See [@a2020; @b2021] and @c2022 plus [-@d2023].")
    assert {"a2020", "b2021", "c2022", "d2023"} <= keys, keys
    # Trailing punctuation is not part of a key.
    assert "e2024" in _cited_keys("as noted by @e2024.")
    print("  Citekey extraction OK")


def test_rts_rejection_detected():
    # A pandoc built without -rtsopts fails when handed +RTS rather than
    # ignoring it, so the export retries without the flags. Recognising
    # that specific failure is what makes the retry safe: a real error
    # must not be mistaken for it and silently retried.
    class R:
        def __init__(self, rc, err): self.returncode, self.stderr = rc, err

    assert _rts_rejected(R(1, "pandoc: Most RTS options are disabled."))
    assert not _rts_rejected(R(0, ""))
    assert not _rts_rejected(R(1, "pandoc: source.md: does not exist"))
    assert not _rts_rejected(R(1, None))
    print("  RTS rejection detection OK")


def test_rts_flags_are_removable():
    # The retry strips the flags from the built argument list, so every
    # one of them must be an exact element rather than a fused token.
    args = ["pandoc", "body.md"]
    args[1:1] = list(_PANDOC_RTS)
    for f in _PANDOC_RTS:
        args.remove(f)
    assert args == ["pandoc", "body.md"], args
    assert _PANDOC_RTS[0] == "+RTS" and _PANDOC_RTS[-1] == "-RTS"
    print("  RTS flags removable OK")


def test_cite_timeout_is_larger():
    # The GC flags are several times slower, on hardware that is already
    # slow. A citing export must not be capped at the plain budget.
    assert _PANDOC_CITE_TIMEOUT > _PANDOC_TIMEOUT * 5
    print("  Citeproc timeout headroom OK")


def test_strip_bib_noise_removes_only_noise():
    src = """@article{a2020,
  title = {Kept},
  abstract = {Dropped, with {nested} braces and a stray ( paren},
  shorttitle = {Kept Too},
  file = {/path/with:colons/x.pdf},
  keywords = {one, two},
  year = {2020},
}
"""
    out, n = _strip_bib_noise(src)
    assert n == 3, n
    for gone in ("abstract", "file =", "keywords"):
        assert gone not in out, gone
    # shorttitle is what Chicago's shortened notes render; losing it
    # silently changes every repeat citation.
    for kept in ("title", "shorttitle", "Kept Too", "year", "a2020"):
        assert kept in out, kept
    # Still parses as one entry afterwards.
    assert [k for _, k, _ in _bib_blocks(out) if k] == ["a2020"]
    print("  Bib noise stripping OK")


def test_strip_bib_noise_leaves_unterminated_fields_alone():
    # A value that never closes cannot be removed safely; truncating the
    # file is worse than leaving one abstract in place.
    src = "@article{a, abstract = {never closes and never will\n"
    out, n = _strip_bib_noise(src)
    assert n == 0, n
    assert out == src, "input was modified despite the field being unusable"
    print("  Unterminated field left alone OK")


def test_bib_value_end_forms():
    assert _bib_value_end("{abc}", 0) == 5          # braced
    assert _bib_value_end('"abc"', 0) == 5          # quoted
    assert _bib_value_end("abc,", 0) == 3           # bare
    assert _bib_value_end("{a{b}c}", 0) == 7        # nested
    assert _bib_value_end("{unclosed", 0) is None
    print("  Bib value delimiters OK")


def test_bib_openers_is_independent_of_block_parsing():
    # This scan exists to check _bib_blocks' work, so it must not share
    # its brace matching -- including on the unbalanced-paren case that
    # broke that parser.
    src = "@book{x, title = {A ( paren}}\n@book{y, title = {B}}\n"
    assert _bib_openers(src) == ["x", "y"]
    print("  Independent opener scan OK")


def _app_sources(separate=False):
    """The app's source -- the terminal app and its core -- for the tests
    that read code rather than run it. Both files, so a guard does not go
    quiet because what it guards moved from one to the other."""
    here = Path(__file__).parent
    texts = [(here / f).read_text(encoding="utf-8") for f in ("folio.py", "folio_core.py")]
    return texts if separate else "\n".join(texts)


def test_typst_writer_disables_native_citations():
    # The Typst writer emits #cite(<key>) when it can, which needs a
    # #bibliography() the templates deliberately do not declare -- so the
    # export must ask for citeproc's rendered text instead. Whether a
    # given pandoc does this by default varies by version; 3.1.11.1 on a
    # writerdeck does, 3.10 does not, and the export cannot depend on it.
    src = _app_sources()
    assert '"--to", "typst-citations"' in src, "typst writer may emit #cite()"
    assert '"--to", "typst",' not in src, "a bare typst writer target remains"
    print("  Typst native citations disabled OK")


def test_turabian_heading_levels():
    # Headings follow the CMOS presentation the Purdue OWL sample paper
    # shows -- flush left, bold then italic -- rather than Turabian's
    # prescribed centred scheme. Chicago does not prescribe one; it asks
    # for a consistent hierarchy. Nothing may be centred, and nothing may
    # grow: the hierarchy is placement and weight, never size.
    src = (_TEMPLATES_DIR / "turabian.typ").read_text(encoding="utf-8")
    body = "\n".join(l for l in src.splitlines()
                     if not l.lstrip().startswith("//"))
    heads = body[body.index("show heading"):body.index("show quote")]
    assert "align(center)" not in heads, "a heading is centred again"
    for bad in ("20pt", "16pt", "14pt"):
        assert bad not in heads, bad

    # Level 1 bold, level 2 italic, and both as set rules so they keep
    # their own line -- a content rule yields inline material and runs
    # the heading into the paragraph below.
    for lvl, prop in ((1, 'weight: "bold"'), (2, 'style: "italic"')):
        i = heads.index(f"heading.where(level: {lvl})")
        seg = heads[i:i + 90]
        assert "set text" in seg and prop in seg, (lvl, seg)

    # Level 5 is the exception: it must be inline, because the heading
    # and the sentence after it are one paragraph.
    j = heads.index("heading.where(level: 5)")
    assert "box(" in heads[j:j + 90]

    # An extra line space above, none below, per the same guidance.
    i = heads.index("set block(")
    assert "line-advance" in heads[i:i + 90], heads[i:i + 90]
    print("  CMOS heading levels OK")


def test_bundled_fonts_present_and_licensed():
    # The bundle is what makes output identical everywhere: without it a
    # minimal writerdeck matches none of the families the templates name
    # and typst silently substitutes its own default.
    for f in ("De-Gruyter-Serif-Regular.otf", "De-Gruyter-Serif-Bold.otf",
              "De-Gruyter-Serif-Italic.otf", "De-Gruyter-Serif-Bold-Italic.otf",
              "De-Gruyter-Sans-Math-Regular.otf"):
        assert (_FONTS_DIR / f).is_file(), f

    # OFL requires its text to travel with the font. Shipping the font
    # without it is a licence violation, not an oversight.
    lic = (_FONTS_DIR / "LICENSE").read_text(encoding="utf-8")
    assert "SIL Open Font License" in lic and "1.1" in lic
    print("  Bundled fonts and licence OK")


def test_templates_name_the_bundled_face_first():
    # First in the list is the one guaranteed to resolve. If a system
    # face were listed ahead of it, output would differ per machine --
    # which is the problem the bundle exists to remove.
    for name in ("folio.typ", "mla.typ", "turabian.typ"):
        src = (_TEMPLATES_DIR / name).read_text(encoding="utf-8")
        i = src.index("#let body-fonts = (")
        head = src[i:i + 120]
        assert head.split("(", 1)[1].lstrip().startswith('"De Gruyter Serif"'), name
        assert "math-fonts" in src, name
    print("  Templates prefer the bundled face OK")


def test_rts_is_bound_before_it_is_read():
    # An export *without* a bibliography died on "cannot access local
    # variable 'rts'": it was bound only inside the citing branch and
    # read unconditionally after it, so the common case -- a note with no
    # citations -- raised every time.
    #
    # This is a narrow guard for one variable, and deliberately so. Two
    # broader approaches were tried and dropped: pyflakes does not detect
    # conditional binding at all, and a hand-written AST pass produced
    # false positives on every if/else nested inside a loop, because
    # deciding what is "read afterwards" needs real control-flow
    # analysis rather than line numbers.
    #
    # export_note itself is now run end to end by test_export_note.
    import ast
    trees = [ast.parse(t) for t in _app_sources(separate=True)]
    for fn in (n for tree in trees for n in ast.walk(tree)):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        binds, reads = [], []
        for node in ast.walk(fn):
            if isinstance(node, ast.Name) and node.id == "rts":
                (binds if isinstance(node.ctx, ast.Store) else reads).append(
                    node.lineno)
        if not reads:
            continue
        assert binds and min(binds) < min(reads), (
            "rts is read at line %d before any binding" % min(reads))
    print("  rts bound before read OK")


def test_wrap_bibliography():
    # A hand-typed reference list is the normal case for a student, and
    # it arrives as ordinary paragraphs -- so it inherits the body's
    # half-inch *first-line* indent where it needs a *hanging* one. The
    # fence gives the template something it can select.
    md = ("Body text.\n\n## Bibliography\n\n"
          "Augustine. *Teaching Christianity*. 1996.\n\n"
          "Plato. *The Republic*. 1991.\n")
    out = _wrap_bibliography(md)
    # Both attributes: the id is the Typst label, custom-style names the
    # docx paragraph style. One fence, two engines.
    assert "#bibentries" in out and 'custom-style="Bibliography"' in out
    assert out.rstrip().endswith(":::")
    assert "Body text." in out and "## Bibliography" in out
    # The heading itself stays outside the fence -- it is styled by the
    # heading rule, not the entry rule.
    assert out.index("## Bibliography") < out.index("#bibentries")

    for title in ("# Works Cited", "### references", "## REFERENCES"):
        assert "#bibentries" in _wrap_bibliography(
            "Body.\n\n%s\n\nEntry one.\n" % title), title
    print("  Bibliography wrapping OK")


def test_wrap_bibliography_leaves_things_alone():
    # No such heading: untouched.
    plain = "Body text.\n\n## Discussion\n\nMore body.\n"
    assert _wrap_bibliography(plain) == plain

    # Already fenced by the writer: their markup wins.
    fenced = "## Bibliography\n\n::: {#custom}\nEntry.\n:::\n"
    assert _wrap_bibliography(fenced) == fenced

    # Empty section: nothing to wrap.
    empty = "## Bibliography\n"
    assert _wrap_bibliography(empty) == empty

    # Stops at the next heading rather than swallowing the rest.
    two = ("## Bibliography\n\nEntry one.\n\n## Appendix\n\nNot an entry.\n")
    out = _wrap_bibliography(two)
    assert out.index(":::\n") < out.index("## Appendix"), out
    print("  Bibliography wrapping declines correctly OK")


def test_templates_handle_typed_bibliographies():
    # Every template must break the page and style the entries, because
    # the citeproc <refs> path only fires for notes with a .bib -- which
    # a student will not have.
    for name in ("turabian.typ", "mla.typ"):
        src = (_TEMPLATES_DIR / name).read_text(encoding="utf-8")
        assert "_BIB_TITLES" in src, name
        assert "pagebreak(weak: true)" in src, name
        assert "<bibentries>" in src, name
        assert "hanging-indent" in src, name
    # Page numbers bottom centre, not top right.
    tur = (_TEMPLATES_DIR / "turabian.typ").read_text(encoding="utf-8")
    assert "footer:" in tur and "align(center)" in tur
    print("  Templates handle typed bibliographies OK")


def test_reference_docs_style_bibliography_entries():
    # The docx writer applies the Bibliography paragraph style to the
    # fenced entries, so the reference documents have to define it with
    # a hanging indent -- otherwise a typed reference list inherits
    # BodyText's first-line indent, which is the wrong way round.
    import zipfile, re as _re
    for ref in ("single.docx", "double.docx", "dg.single.docx",
                "dg.double.docx", "quiz.docx"):
        xml = zipfile.ZipFile(_REFS_DIR / ref).read(
            "word/styles.xml").decode("utf-8")
        m = _re.search(
            r'<w:style [^>]*w:styleId="Bibliography".*?</w:style>', xml, _re.S)
        assert m, ref
        assert 'w:hanging="720"' in m.group(0), ref
    print("  Reference docs style bibliography entries OK")


def test_pdf_engine_routing():
    saved = os.environ.pop("JOURNAL_PDF_ENGINE", None)
    try:
        have_typst = detect_typst() is not None

        # The setting is honoured when nothing overrides it.
        assert _pdf_engine({}, "libreoffice") == "libreoffice"
        if have_typst:
            assert _pdf_engine({}, "typst") == "typst"
            assert _pdf_engine({"spacing": "single"}, "typst") == "typst"
            assert _pdf_engine({"spacing": "double"}, "typst") == "typst"
        else:
            # Never route to an engine whose binary is missing.
            assert _pdf_engine({}, "typst") == "libreoffice"

        # A spacing the template cannot express names a reference .docx,
        # so those notes must keep going through LibreOffice.
        for spacing in ("quiz", "dg.double", "dg.single", "whatever"):
            assert _pdf_engine({"spacing": spacing}, "typst") == "libreoffice"

        # The env var outranks both the setting and the spacing rule.
        os.environ["JOURNAL_PDF_ENGINE"] = "libreoffice"
        assert _pdf_engine({"spacing": "single"}, "typst") == "libreoffice"
        if have_typst:
            os.environ["JOURNAL_PDF_ENGINE"] = "typst"
            assert _pdf_engine({"spacing": "quiz"}, "libreoffice") == "typst"
        # An unrecognised value is ignored rather than obeyed.
        os.environ["JOURNAL_PDF_ENGINE"] = "nonsense"
        assert _pdf_engine({}, "libreoffice") == "libreoffice"
    finally:
        os.environ.pop("JOURNAL_PDF_ENGINE", None)
        if saved is not None:
            os.environ["JOURNAL_PDF_ENGINE"] = saved
    print("  PDF engine routing OK")


def test_resolve_bib_path():
    with tempfile.TemporaryDirectory() as tmpdir:
        vault = Path(tmpdir)
        named = vault / "sources.bib"
        named.write_text("@book{a, title={A}}\n", encoding="utf-8")

        # bibliography: resolves relative to the vault.
        assert _resolve_bib_path({"bibliography": "sources.bib"}, vault) == named
        # An absolute path is honoured as given.
        assert _resolve_bib_path({"bibliography": str(named)}, vault) == named
        # A name that does not exist falls back to the vault-wide search,
        # which finds the one .bib present.
        assert _resolve_bib_path({"bibliography": "missing.bib"}, vault) == named

    with tempfile.TemporaryDirectory() as tmpdir:
        # Nothing to find at all.
        assert _resolve_bib_path({"bibliography": "x.bib"}, Path(tmpdir)) is None
    print("  Bib path resolution OK")


def test_initial_pdf_engine():
    # Devices already in the field must not have their export engine
    # swapped by an update. Some of them belong to people we cannot
    # reach, so a silent switch is a device that simply stops working.
    import folio as J
    with tempfile.TemporaryDirectory() as tmpdir:
        cfgp = Path(tmpdir) / "config.json"
        orig = folio_core._config_path
        orig_host = os.environ.pop("FOLIO_HOST", None)
        folio_core._config_path = lambda: cfgp
        try:
            # Everything below the wrapper block is deck behaviour, so the
            # host must be unset explicitly -- otherwise running the suite
            # from a shell that happens to export FOLIO_HOST would quietly
            # assert the wrong thing.
            # No config file at all -> genuinely fresh install.
            assert not cfgp.exists()
            assert _initial_pdf_engine({}) == "typst"

            # Config exists but predates the setting -> leave it alone.
            cfgp.write_text('{"vault": "/home/x/Documents"}', encoding="utf-8")
            assert _initial_pdf_engine({"vault": "/home/x/Documents"}) == "libreoffice"

            # An explicit choice always wins, either way.
            assert _initial_pdf_engine({"pdf_engine": "typst"}) == "typst"
            assert _initial_pdf_engine({"pdf_engine": "libreoffice"}) == "libreoffice"

            # A junk value is not an explicit choice.
            assert _initial_pdf_engine({"pdf_engine": "nonsense"}) == "libreoffice"

            # The wrapper has no field history to protect, bundles typst,
            # and does not bundle LibreOffice. The "config exists" tell
            # means nothing there: a config file appears as soon as anyone
            # picks a vault, so honouring it would start a fresh install on
            # typst and silently switch it to LibreOffice on second launch.
            os.environ["FOLIO_HOST"] = "desktop"
            assert cfgp.exists()
            assert _initial_pdf_engine({"vault": "/home/x/Documents"}) == "typst"
            assert _initial_pdf_engine({"pdf_engine": "nonsense"}) == "typst"
            # An explicit choice still wins, wrapper or not.
            assert _initial_pdf_engine({"pdf_engine": "libreoffice"}) == "libreoffice"
        finally:
            folio_core._config_path = orig
            os.environ.pop("FOLIO_HOST", None)
            if orig_host is not None:
                os.environ["FOLIO_HOST"] = orig_host
    print("  Initial PDF engine OK")


def test_strip_frontmatter():
    # An unquoted colon in a title is valid to Journal's parser and fatal
    # to pandoc's. The Typst path does not need pandoc to read metadata,
    # so the block is removed before it can be rejected.
    doc = ("---\n"
           "title: Freedom in Galatians: Conclusion\n"
           "author: Charles Cisco\n"
           "---\n"
           "# Heading\n\nBody text.\n")
    body = _strip_frontmatter(doc)
    assert body.startswith("# Heading")
    assert "title:" not in body and "Charles Cisco" not in body
    # Journal's own parser still gets the colon title right.
    assert parse_yaml_frontmatter(doc)["title"] == "Freedom in Galatians: Conclusion"

    # No frontmatter: unchanged.
    plain = "# Just a heading\n\nText.\n"
    assert _strip_frontmatter(plain) == plain

    # A --- rule in the body must not be mistaken for a fence.
    mid = "Text.\n\n---\n\nMore text.\n"
    assert _strip_frontmatter(mid) == mid

    # Empty frontmatter still strips.
    assert _strip_frontmatter("---\n\n---\nBody\n") == "Body\n"
    print("  Frontmatter stripping OK")


def test_resolve_csl_path():
    with tempfile.TemporaryDirectory() as tmpdir:
        vault = Path(tmpdir)
        (vault / "sources").mkdir()
        csl = vault / "sources" / "chicago.csl"
        csl.write_text("<style/>", encoding="utf-8")

        # Absolute path as written.
        assert _resolve_csl_path({"csl": str(csl)}, vault) == csl
        # Vault-relative.
        assert _resolve_csl_path({"csl": "sources/chicago.csl"}, vault) == csl
        # An absolute path from the *other* machine still resolves by name:
        # frontmatter is written on whichever device the note was edited on.
        assert _resolve_csl_path(
            {"csl": "/home/charles/Documents/vault/sources/chicago.csl"},
            vault) == csl
        # Absent or unfindable.
        assert _resolve_csl_path({}, vault) is None
        assert _resolve_csl_path({"csl": "nope.csl"}, vault) is None
    print("  CSL path resolution OK")


def test_bundled_bin():
    # Nothing is bundled in a source checkout, so this must not invent a
    # path -- otherwise detect_* would return a binary that cannot run.
    assert _bundled_bin("definitely-not-a-real-tool") is None
    print("  Bundled binary lookup OK")


def test_env_bin():
    # An unset or empty variable must fall through to the other lookups
    # rather than returning "" and short-circuiting them.
    os.environ.pop("JOURNAL_TEST_BIN", None)
    assert _env_bin("JOURNAL_TEST_BIN") is None
    os.environ["JOURNAL_TEST_BIN"] = ""
    assert _env_bin("JOURNAL_TEST_BIN") is None

    # A path that does not exist is worse than useless: honouring it
    # would report a tool as present and then fail at export time.
    os.environ["JOURNAL_TEST_BIN"] = "/nonexistent/pandoc"
    assert _env_bin("JOURNAL_TEST_BIN") is None

    with tempfile.NamedTemporaryFile(suffix="-pandoc") as tf:
        os.environ["JOURNAL_TEST_BIN"] = tf.name
        assert _env_bin("JOURNAL_TEST_BIN") == tf.name
    os.environ.pop("JOURNAL_TEST_BIN", None)
    print("  Env-var binary override OK")


def test_env_bin_wins_in_detectors():
    # The whole point of the override: a Tauri sidecar stored under a
    # target-triple name must beat anything found on PATH.
    with tempfile.NamedTemporaryFile(suffix="-aarch64-apple-darwin") as tf:
        os.environ["JOURNAL_PANDOC"] = tf.name
        os.environ["JOURNAL_TYPST"] = tf.name
        try:
            assert detect_pandoc() == tf.name
            assert detect_typst() == tf.name
        finally:
            os.environ.pop("JOURNAL_PANDOC", None)
            os.environ.pop("JOURNAL_TYPST", None)
    print("  Sidecar override beats PATH OK")


class _as_home:
    """Run a block with HOME pointed at a temporary directory."""

    def __enter__(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._saved = {k: os.environ.get(k)
                       for k in ("HOME", "USERPROFILE", "APPDATA")}
        home = Path(self._tmp.name)
        os.environ["HOME"] = str(home)
        os.environ["USERPROFILE"] = str(home)
        os.environ["APPDATA"] = str(home / "AppData" / "Roaming")
        return home

    def __exit__(self, *exc):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()
        return False


def test_config_path():
    p = _config_path()
    assert p.name == "config.json"
    assert p.parent.name == "folio"
    if sys.platform != "win32":
        assert p == Path.home() / ".config" / "folio" / "config.json"
    print("  Config path OK")


def test_config_migrates_from_journal():
    # A device configured before the rename must not be treated as a
    # fresh install: that creates an empty vault beside the real one and
    # the writer has no way to know their work is still on disk.
    with _as_home():
        # Ask the code where the files belong rather than assuming the
        # POSIX layout: on Windows these are under %APPDATA%, and
        # hardcoding ~/.config made this pass on a Mac and fail there.
        old = _legacy_config_path()
        old.parent.mkdir(parents=True, exist_ok=True)
        old.write_text('{"vault": "/home/x/Documents", "pdf_engine": "typst"}',
                       encoding="utf-8")
        cfg = _load_config()
        assert cfg["vault"] == "/home/x/Documents", cfg
        assert cfg["pdf_engine"] == "typst", cfg

        new = _config_path()
        assert new.is_file(), "config was read but not migrated"
        # The old file is never touched, so an older build still finds
        # its configuration if this device rolls back.
        assert old.is_file(), "the pre-rename config was removed"

        # Second launch reads the new file, not the old one.
        new.write_text('{"vault": "/changed"}', encoding="utf-8")
        assert _load_config()["vault"] == "/changed"
    print("  Config migration from journal OK")


def test_config_survives_an_unwritable_new_location():
    # If the copy cannot be written, the old file is still read directly
    # rather than the device silently reverting to a first run.
    with _as_home():
        old = _legacy_config_path()
        old.parent.mkdir(parents=True, exist_ok=True)
        old.write_text('{"vault": "/home/x/Documents"}', encoding="utf-8")
        # A file where the new directory needs to be, so mkdir fails.
        target = _config_path().parent
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("not a directory", encoding="utf-8")
        assert _load_config()["vault"] == "/home/x/Documents"
    print("  Config survives an unwritable target OK")


def test_env_accepts_both_spellings():
    # FOLIO_* is the name now, JOURNAL_* still works. These live in shell
    # profiles and launcher scripts, where a rename is silent: the
    # variable simply stops being read.
    for k in ("FOLIO_VAULT", "JOURNAL_VAULT"):
        os.environ.pop(k, None)
    assert _env("VAULT") == ""
    os.environ["JOURNAL_VAULT"] = "/old"
    assert _env("VAULT") == "/old"
    os.environ["FOLIO_VAULT"] = "/new"
    assert _env("VAULT") == "/new", "the new spelling must win"
    for k in ("FOLIO_VAULT", "JOURNAL_VAULT"):
        os.environ.pop(k, None)
    print("  Env var spellings OK")


def test_default_vault():
    v = _default_vault()
    assert v.name == "Journal"
    assert v.parent == Path.home() / "Documents"
    # Must not create anything as a side effect of being asked.
    print("  Default vault location OK")


def test_normalise_pasted():
    # POSIX pastes must pass through untouched -- pbpaste and
    # wl-paste --no-newline already return exactly the right bytes.
    if sys.platform != "win32":
        assert _normalise_pasted("a\r\nb\n") == "a\r\nb\n"
        print("  Paste normalisation is POSIX no-op OK")
        return
    assert _normalise_pasted("a\r\nb\r\n") == "a\nb"
    assert _normalise_pasted("plain") == "plain"
    assert _normalise_pasted("") == ""
    print("  Paste normalisation OK")


def test_no_console():
    kwargs = _no_console()
    if sys.platform == "win32":
        assert "creationflags" in kwargs
    else:
        # Must be empty on POSIX: passing creationflags there is a
        # TypeError, so every shell-out would break at once.
        assert kwargs == {}
    print("  No-console subprocess kwargs OK")


def test_detect_clipboard_shape():
    copy_cmd, paste_cmd = _detect_clipboard()
    # Detection is allowed to find nothing (headless CI, no wl-copy), but
    # it must never return a half-pair -- _try_paste guards on the paste
    # command alone and would then run a copy command as a paste.
    assert (copy_cmd is None) == (paste_cmd is None)
    if copy_cmd is not None:
        assert isinstance(copy_cmd, list) and isinstance(paste_cmd, list)
    print("  Clipboard detection shape OK")


class _as_platform:
    """Run a block as though on another OS.

    The Windows branches are the reason this phase exists, and a Mac can
    never reach them otherwise -- so they would ship having never once
    been executed. Every shim reads sys.platform at call time, which is
    what makes this possible; keep it that way.
    """

    def __init__(self, name, **env):
        self.name = name
        self.env = env

    def __enter__(self):
        self._real = sys.platform
        self._saved = {k: os.environ.get(k) for k in self.env}
        sys.platform = self.name
        for k, v in self.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        return self

    def __exit__(self, *exc):
        sys.platform = self._real
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        return False


def test_config_path_windows():
    with _as_platform("win32", APPDATA=r"C:\Users\Kid\AppData\Roaming"):
        p = _config_path()
        assert p.parts[-2:] == ("folio", "config.json"), p
        assert "Roaming" in str(p), p

    # A missing APPDATA must not put config in ~/.config on Windows or
    # crash on Path(None) -- it falls back to the standard location.
    with _as_platform("win32", APPDATA=None):
        p = _config_path()
        assert "Roaming" in str(p), p
        assert ".config" not in str(p), p
    print("  Windows config path OK")


def test_normalise_pasted_windows():
    with _as_platform("win32"):
        # CRLF would otherwise leave stray \r rendering as control chars.
        assert _normalise_pasted("a\r\nb\r\n") == "a\nb"
        # Bare CR too, which some apps still put on the clipboard.
        assert _normalise_pasted("a\rb") == "a\nb"
        # Only ONE trailing newline is PowerShell's; a deliberate blank
        # line at the end of a copied passage must survive.
        assert _normalise_pasted("a\r\n\r\n") == "a\n"
        assert _normalise_pasted("plain") == "plain"
        assert _normalise_pasted("") == ""
    print("  Windows paste normalisation OK")


def test_no_console_windows():
    with _as_platform("win32"):
        kwargs = _no_console()
        assert "creationflags" in kwargs
        # Zero would silently mean "no flag", so a console could still
        # flash; the constant must actually have been found.
        assert kwargs["creationflags"] != 0
    print("  Windows no-console flag OK")


def test_powershell_paste_command():
    # Both halves matter and neither is obvious, so pin them: -Raw keeps
    # the clipboard as one string instead of an array of lines, and the
    # UTF-8 line stops the console codepage mangling curly quotes.
    joined = " ".join(folio._PS_PASTE)
    assert "-Raw" in joined
    assert "UTF8" in joined
    assert "-NoProfile" in joined
    print("  PowerShell paste command OK")


def test_safe_entry_name():
    # The motivating case: a colon in an essay title is completely
    # natural and is illegal in a Windows filename.
    assert ":" not in safe_entry_name("Chapter 1: The Beginning")
    assert safe_entry_name("Chapter 1: The Beginning") == "Chapter 1- The Beginning"

    # Every illegal character must go, backslash included -- on Windows
    # it is a separator, so leaving it would silently create a directory.
    cleaned = safe_entry_name("a" + _ILLEGAL_CHARS + "b")
    assert not any(c in cleaned for c in _ILLEGAL_CHARS), cleaned

    # Forward slash is meaningful (rename into a subfolder) and must
    # survive, while its components are still cleaned.
    assert safe_entry_name("notes/Chapter: One") == "notes/Chapter- One"

    # Reserved device names are refused by Windows whatever the
    # extension, so NUL.md is not a file that can exist.
    for reserved in ("CON", "nul", "COM1", "LPT9"):
        out = safe_entry_name(reserved)
        assert out.upper() not in ("CON", "NUL", "COM1", "LPT9"), out

    # Trailing dots and spaces are silently dropped by Windows, so the
    # file written is not the file looked for afterwards.
    assert safe_entry_name("draft.") == "draft"
    assert safe_entry_name("draft ") == "draft"

    # A typed name must never escape the vault.
    assert ".." not in safe_entry_name("../../etc/passwd")
    assert safe_entry_name("../../etc/passwd") == "etc/passwd"

    # Control characters are illegal on Windows and useless everywhere.
    assert "\x01" not in safe_entry_name("a\x01b")

    # Ordinary names must come through completely untouched.
    for ok in ("Monday", "notes/2026-08-14", "A Room of One's Own"):
        assert safe_entry_name(ok) == ok, ok
    print("  Filename sanitisation OK")


def test_create_entry_sanitises():
    with tempfile.TemporaryDirectory() as td:
        storage = VaultStorage(Path(td))
        entry = storage.create_entry("Chapter 1: The Beginning")
        # The file must actually exist under the cleaned name -- this is
        # the assertion that would fail on Windows before the fix.
        assert entry.path.exists()
        assert ":" not in entry.path.name

        # A name that sanitises away entirely still has to produce a file
        # rather than creating ".md" or throwing.
        blank = storage.create_entry("...")
        assert blank.path.exists()
        assert blank.path.stem
    print("  create_entry sanitisation OK")


def test_export_writes_utf8():
    # The export path wrote source.md with no encoding=, which on Windows
    # means cp1252 until Python 3.15. That fails two different ways, and
    # the quieter one is the more damaging.

    # 1. Silent corruption. cp1252 *can* hold curly quotes and em dashes
    #    (0x91-0x97), so nothing raises -- but pandoc reads UTF-8, so it
    #    sees different characters than the student typed.
    smart = "He said “hello” — then left."
    as_cp1252 = smart.encode("cp1252")
    try:
        round_tripped = as_cp1252.decode("utf-8")
        assert round_tripped != smart, "expected mojibake, got clean text"
    except UnicodeDecodeError:
        pass  # also fine: pandoc would reject the file outright

    # 2. Hard failure. Anything outside cp1252's 256 characters cannot be
    #    written at all -- Greek in a classics essay, any CJK, an arrow.
    for hostile in ("λόγος", "日本語", "a → b"):
        try:
            hostile.encode("cp1252")
            raise AssertionError(f"expected cp1252 to reject {hostile!r}")
        except UnicodeEncodeError:
            pass

    # With an explicit encoding both cases round-trip exactly.
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "source.md"
        text = smart + " λόγος 日本語 a → b"
        p.write_text(text, encoding="utf-8")
        assert p.read_text(encoding="utf-8") == text
    print("  UTF-8 export round-trip OK")


def test_no_default_encoding_io():
    # A regression guard for the whole class: any text I/O without an
    # explicit encoding is locale-dependent, and the locale is only
    # UTF-8 on the machines we happen to develop on.
    src = _app_sources()
    offenders = []
    for i, line in enumerate(src.splitlines(), 1):
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        for call in ("read_text()", ".write_text("):
            if call in stripped and "encoding=" not in stripped:
                # write_text spanning lines is checked by the suite run
                # under -X warn_default_encoding in CI.
                if call == ".write_text(" and stripped.endswith("("):
                    continue
                offenders.append(f"{i}: {stripped[:70]}")
    assert not offenders, "text I/O without encoding=:\n" + "\n".join(offenders)
    print("  No default-encoding text I/O OK")


def test_postprocess_docx():
    with tempfile.TemporaryDirectory() as tmpdir:
        docx_path = os.path.join(tmpdir, "test.docx")

        # Create a minimal DOCX zip with a header containing {{LASTNAME}}
        header_xml = b"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:hdr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:p><w:r><w:t>{{LASTNAME}} </w:t></w:r></w:p>
</w:hdr>"""
        footer_xml = b"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:ftr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:p><w:r><w:t>Page footer</w:t></w:r></w:p>
</w:ftr>"""
        with zipfile.ZipFile(docx_path, "w") as zf:
            zf.writestr("word/header1.xml", header_xml)
            zf.writestr("word/footer1.xml", footer_xml)
            zf.writestr("word/document.xml", b"<w:document/>")

        # Test coverpage format: strips headers, keeps footers, replaces lastname
        _postprocess_docx(docx_path, {"author": "John Smith", "style": "chicago"})
        with zipfile.ZipFile(docx_path, "r") as zf:
            header = zf.read("word/header1.xml").decode("utf-8")
            footer = zf.read("word/footer1.xml").decode("utf-8")
            # Header should be stripped (empty)
            assert "{{LASTNAME}}" not in header
            assert "Smith" not in header  # stripped, not replaced
            assert "Header" in header  # has the empty header style
            # Footer should be preserved
            assert "Page footer" in footer
        print("  Coverpage postprocess OK")

        # Rebuild for header format test
        with zipfile.ZipFile(docx_path, "w") as zf:
            zf.writestr("word/header1.xml", header_xml)
            zf.writestr("word/footer1.xml", footer_xml)
            zf.writestr("word/document.xml", b"<w:document/>")

        # Test header format: keeps headers (with replacement), strips footers
        _postprocess_docx(docx_path, {"author": "Jane Doe", "style": "mla"})
        with zipfile.ZipFile(docx_path, "r") as zf:
            header = zf.read("word/header1.xml").decode("utf-8")
            footer = zf.read("word/footer1.xml").decode("utf-8")
            # Header should have lastname replaced
            assert "Doe " in header
            assert "{{LASTNAME}}" not in header
            # Footer should be stripped
            assert "Page footer" not in footer
            assert "Footer" in footer  # has the empty footer style
        print("  Header postprocess OK")

        # Rebuild for no-author test
        with zipfile.ZipFile(docx_path, "w") as zf:
            zf.writestr("word/header1.xml", header_xml)
            zf.writestr("word/document.xml", b"<w:document/>")

        _postprocess_docx(docx_path, {"style": "mla"})
        with zipfile.ZipFile(docx_path, "r") as zf:
            header = zf.read("word/header1.xml").decode("utf-8")
            # No author: placeholder removed, not replaced
            assert "{{LASTNAME}}" not in header
        print("  No-author postprocess OK")


def test_detect_tools():
    # These should return str or None, never raise
    pandoc = detect_pandoc()
    assert pandoc is None or isinstance(pandoc, str)
    print(f"  detect_pandoc: {pandoc or '(not found)'}")

    lo = detect_libreoffice()
    assert lo is None or isinstance(lo, str)
    print(f"  detect_libreoffice: {lo or '(not found)'}")


def test_list_continuation():
    cases = {
        "- item": (False, "- "),
        "* item": (False, "* "),
        "+ item": (False, "+ "),
        "1. item": (False, "2. "),
        "3) item": (False, "4) "),
        "- [ ] task": (False, "- [ ] "),
        "- [x] done": (False, "- [ ] "),
        "  - nested": (False, "  - "),
        "   1. deep": (False, "   2. "),
        "- ": (True, ""),
        "1. ": (True, ""),
        "- [ ] ": (True, ""),
        "  - ": (True, ""),
        "> quoted": (False, "> "),
        ">quoted": (False, "> "),
        "> > nested": (False, "> > "),
        "> ": (True, "\n"),
        ">": (True, "\n"),
        "> - item": (False, "> - "),
        "> 2. item": (False, "> 3. "),
        "> - ": (True, "> "),
        "plain text": None,
        "---": None,
        "-": None,
        "# heading": None,
        "": None,
    }
    for line, expected in cases.items():
        got = _list_continuation(line)
        assert got == expected, f"{line!r}: {got!r} != {expected!r}"
    print("  List continuation OK")


def test_iter_md_paths():
    with tempfile.TemporaryDirectory() as tmpdir:
        v = Path(tmpdir)
        storage = VaultStorage(v)
        (v / "a.md").write_text("x", encoding="utf-8")
        (v / "sub").mkdir()
        (v / "sub" / "b.md").write_text("x", encoding="utf-8")
        (v / ".stversions").mkdir()
        (v / ".stversions" / "old.md").write_text("x", encoding="utf-8")
        (v / ".trash").mkdir()
        (v / ".trash" / "t.md").write_text("x", encoding="utf-8")
        (v / ".hidden.md").write_text("x", encoding="utf-8")
        (v / "pdf" / "p.md").write_text("x", encoding="utf-8")
        names = sorted(p.relative_to(v).as_posix()
                       for p in storage.iter_md_paths())
        assert names == ["a.md", "sub/b.md"], names
    print("  Hidden/trash/export dirs excluded OK")


def test_soft_delete():
    with tempfile.TemporaryDirectory() as tmpdir:
        storage = VaultStorage(Path(tmpdir))
        e = storage.create_entry("Note")
        e.path.write_text("body", encoding="utf-8")
        storage.delete_entry(e)
        assert not e.path.exists()
        assert (Path(tmpdir) / ".trash" / "Note.md").read_text(encoding="utf-8") == "body"
        # Collision bumps instead of overwriting the trashed copy
        e2 = storage.create_entry("Note")
        e2.path.write_text("body2", encoding="utf-8")
        storage.delete_entry(e2)
        assert (Path(tmpdir) / ".trash" / "Note 2.md").read_text(encoding="utf-8") == "body2"
    print("  Soft delete to .trash OK")


def test_ensure_writable():
    if getattr(os, "geteuid", lambda: 1)() == 0:
        print("  (skipped: running as root)")
        return
    with tempfile.TemporaryDirectory() as tmpdir:
        # The repair path is POSIX-only by nature: Windows carries the
        # read-only bit on files, not directories, so os.chmod cannot
        # make one unwritable and the precondition simply cannot be set
        # up. Permissions there are ACLs, which chmod does not touch --
        # so _ensure_writable's mkdir half is all that runs, and that is
        # exercised by the nested case below.
        if sys.platform != "win32":
            d = Path(tmpdir) / "ro"
            d.mkdir()
            os.chmod(d, 0o555)
            assert not os.access(d, os.W_OK)
            assert _ensure_writable(d) is True
            assert os.access(d, os.W_OK)
            os.chmod(d, 0o755)
        # Missing directories are created
        nested = Path(tmpdir) / "new" / "nested"
        assert _ensure_writable(nested) is True
        assert nested.is_dir()
    print("  Read-only dir repair OK")


def test_detect_printers():
    class R:
        def __init__(self, rc, out):
            self.returncode = rc
            self.stdout = out

    orig = folio.subprocess.run

    def via_e(args, **kw):
        if args[:2] == ["lpstat", "-e"]:
            return R(0, "P_One\nP_Two\n")
        return R(1, "")

    def via_a(args, **kw):
        if args[:2] == ["lpstat", "-e"]:
            return R(1, "")
        return R(0, "HP accepting requests since now\n")

    def none(args, **kw):
        return R(1, "")

    try:
        folio.subprocess.run = via_e
        assert folio._detect_printers() == ["P_One", "P_Two"]
        folio.subprocess.run = via_a
        assert folio._detect_printers() == ["HP"]
        folio.subprocess.run = none
        assert folio._detect_printers() == []
    finally:
        folio.subprocess.run = orig
    print("  lpstat -e primary, -a fallback OK")


def test_markdown_lexer():
    from prompt_toolkit.document import Document
    doc = "\n".join([
        "---", "tags: x", "---",
        "# H",
        "- [ ] task",
        "see [[Wiki]]",
        "> quote",
        "---",
        "-",
    ])
    gl = MarkdownLexer().lex_document(Document(doc))
    assert gl(0) == [("class:md.frontmatter", "---")]
    assert gl(1) == [("class:md.frontmatter", "tags: x")]
    assert gl(2) == [("class:md.frontmatter", "---")]
    assert gl(3)[0][0] == "class:md.heading-marker"
    assert gl(4)[0] == ("class:md.list-marker", "- [ ]")
    assert any(s == "class:md.wikilink" for s, _ in gl(5))
    assert gl(6)[0] == ("class:md.quote-marker", "> ")
    assert gl(7) == [("", "---")]   # mid-document HR is not frontmatter
    assert gl(8) == [("", "-")]     # lone dash is not a list
    # Leading --- with no closing fence is not treated as frontmatter
    gl2 = MarkdownLexer().lex_document(Document("---\nno close"))
    assert gl2(0) == [("", "---")]
    # Footnote highlight is only terminated by an UNESCAPED ]
    gl3 = MarkdownLexer().lex_document(
        Document("x ^[whole \\[Mosaic\\] law, see \\[ὅλον\\]] after"))
    fn = [t for s, t in gl3(0) if s == "class:md.footnote"]
    assert fn == ["^[whole \\[Mosaic\\] law, see \\[ὅλον\\]]"], fn
    print("  Wikilink/quote/frontmatter lexing OK")


def test_clipboard_paste_no_clobber():
    orig_cmds = (folio._CLIP_COPY_CMD, folio._CLIP_PASTE_CMD)
    orig_detect = folio._detect_clipboard
    calls = {"detect": 0}

    def spy_detect():
        calls["detect"] += 1
        return (["false"], ["false"])

    try:
        folio._detect_clipboard = spy_detect
        # Paste cmd configured but failing: must NOT re-detect (the probe
        # writes "" to the clipboard and would wipe what we're reading).
        folio._CLIP_COPY_CMD = ["false"]
        folio._CLIP_PASTE_CMD = ["false"]
        assert folio._clipboard_paste() is None
        assert calls["detect"] == 0
        # No paste tool at all: nothing to clobber, re-detect once.
        folio._CLIP_PASTE_CMD = None
        folio._clipboard_paste()
        assert calls["detect"] == 1
    finally:
        folio._detect_clipboard = orig_detect
        folio._CLIP_COPY_CMD, folio._CLIP_PASTE_CMD = orig_cmds
    print("  Paste retry without clipboard clobber OK")


def test_run_power():
    import folio
    real = folio.subprocess.Popen
    try:
        calls = []
        def fake(cmd, *a, **k):
            calls.append(cmd)
            if cmd[0] == "/sbin/shutdown":   # simulate /sbin not on PATH
                raise FileNotFoundError(2, "No such file", cmd[0])
            return object()
        folio.subprocess.Popen = fake
        assert folio._run_power(reboot=True) is True
        assert calls[0][0] == "/sbin/shutdown"          # tried first
        assert calls[1][0] == "/usr/sbin/shutdown"      # fell through
        assert "-r" in calls[1]                         # reboot flag
        # All candidates missing -> False, no exception
        folio.subprocess.Popen = lambda cmd, *a, **k: (
            _ for _ in ()).throw(FileNotFoundError(2, "x", cmd[0]))
        assert folio._run_power() is False
    finally:
        folio.subprocess.Popen = real
    print("  Power command fallback OK")


def test_extract_headings():
    from folio import _extract_headings
    t = ("# Title\n\nintro\n\n## Section A\nbody\n\n"
         "```\n# not a heading\n```\n\n### Sub B\nx\n## Section C\n")
    h = _extract_headings(t)
    assert [lvl for _, lvl, _ in h] == [1, 2, 3, 2]      # fence # skipped
    assert [title for _, _, title in h] == \
        ["Title", "Section A", "Sub B", "Section C"]
    assert [i for i, _, _ in h] == [0, 4, 11, 13]
    assert _extract_headings("no headings here\njust text") == []
    # '#' without a space is not a heading; trailing space title trims
    assert _extract_headings("#nospace\n#  spaced  ") == [(1, 1, "spaced")]
    print("  Heading extraction OK")


def test_nmcli_parse():
    from folio import (_parse_nmcli_terse, _parse_wifi_list,
                         _wifi_signal_bars)
    # Escaped colon in an SSID survives the terse split
    assert _parse_nmcli_terse(r"*:My\:SSID:WPA2:72") == \
        ["*", "My:SSID", "WPA2", "72"]
    assert _parse_nmcli_terse(r":Plain\\Net::55") == \
        ["", r"Plain\Net", "", "55"]
    sample = "\n".join([
        "*:HomeFiber:WPA2:80",
        " :HomeFiber:WPA2:40",     # weaker dup -> merged away
        " :Cafe Open::55",          # open network
        " ::WPA2:90",               # hidden -> skipped
        r" :NETGEAR\:guest:WPA2:30",
    ])
    nets = _parse_wifi_list(sample)
    assert len(nets) == 3                       # hidden skipped, dup merged
    assert nets[0]["ssid"] == "HomeFiber" and nets[0]["active"]  # active first
    assert nets[0]["signal"] == 80              # strongest dup kept
    cafe = [n for n in nets if n["ssid"] == "Cafe Open"][0]
    assert cafe["secured"] is False
    assert any(n["ssid"] == "NETGEAR:guest" for n in nets)
    assert _wifi_signal_bars(80).count("▮") == 4
    assert _wifi_signal_bars(5).count("▮") == 1
    print("  nmcli terse/wifi parsing OK")


def test_trash_roundtrip():
    with tempfile.TemporaryDirectory() as tmpdir:
        storage = VaultStorage(Path(tmpdir))
        e = storage.create_entry("Note")
        e.path.write_text("body", encoding="utf-8")
        storage.delete_entry(e)
        trashed = storage.list_trash()
        assert [p.name for p in trashed] == ["Note.md"]
        # Restore returns it to the vault root
        dest = storage.restore_trashed(trashed[0])
        assert dest == Path(tmpdir) / "Note.md" and dest.read_text(encoding="utf-8") == "body"
        assert storage.list_trash() == []
        # Restore collision bumps
        e2 = storage.create_entry("Note2")
        e2.path.write_text("x", encoding="utf-8")
        storage.delete_entry(e2)
        (Path(tmpdir) / "Note2.md").write_text("occupied", encoding="utf-8")
        dest2 = storage.restore_trashed(storage.list_trash()[0])
        assert dest2.name == "Note2 2.md"
        # Empty trash
        for name in ("a", "b"):
            en = storage.create_entry(name)
            en.path.write_text(name, encoding="utf-8")
            storage.delete_entry(en)
        assert storage.empty_trash() == 2
        assert storage.list_trash() == []
    print("  Trash list/restore/empty OK")


def test_foot_font_size():
    with tempfile.TemporaryDirectory() as tmpdir:
        ini = Path(tmpdir) / "foot.ini"
        # Existing size= gets replaced, other params preserved
        ini.write_text("[main]\nfont=Noto Sans Mono:size=13:antialias=true\n", encoding="utf-8")
        assert _set_foot_font_size(16, ini) is True
        assert "font=Noto Sans Mono:size=16:antialias=true" in ini.read_text(encoding="utf-8")
        assert _get_foot_font_size(ini) == 16
        # Font line without size= gets one appended
        ini.write_text("[main]\nfont=Noto Sans Mono\n", encoding="utf-8")
        _set_foot_font_size(14, ini)
        assert _get_foot_font_size(ini) == 14
        # [main] without a font line
        ini.write_text("[main]\npad=2x2\n", encoding="utf-8")
        _set_foot_font_size(12, ini)
        assert _get_foot_font_size(ini) == 12
        assert "pad=2x2" in ini.read_text(encoding="utf-8")
        # Missing file gets created
        ini2 = Path(tmpdir) / "sub" / "foot.ini"
        assert _set_foot_font_size(15, ini2) is True
        assert _get_foot_font_size(ini2) == 15
    print("  foot.ini font-size rewrite OK")


def test_color_schemes():
    schemes = list(COLOR_SCHEMES)
    assert schemes == ["dark", "light", "green", "amber"], schemes
    dark_keys = set(COLOR_SCHEMES["dark"])
    for name, style in COLOR_SCHEMES.items():
        assert set(style) == dark_keys, (
            f"{name} keys differ: {set(style) ^ dark_keys}")
        for key, val in style.items():
            assert isinstance(val, str), f"{name}/{key} not a string"
    print("  Scheme key parity across dark/light/green/amber OK")


def test_aspell_argv():
    # The deck runs whatever aspell the system has. Only a build that
    # ships aspell/ beside the script redirects to the bundled copy and its
    # dictionaries. Both always say UTF-8: see _aspell_argv.
    import folio as J
    orig = folio_core._APP_DIR
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            folio_core._APP_DIR = Path(tmpdir)
            assert J._aspell_argv("list", "--lang=en_US") == [
                "aspell", "--encoding=utf-8", "list", "--lang=en_US"]

            name = "aspell.exe" if sys.platform == "win32" else "aspell"
            exe = Path(tmpdir) / "aspell" / "bin" / name
            exe.parent.mkdir(parents=True)
            exe.write_text("")
            argv = J._aspell_argv("list", "--lang=en_US")
            data = Path(tmpdir) / "aspell" / "lib" / "aspell-0.60"
            assert argv[0] == str(exe)
            assert f"--data-dir={data}" in argv
            assert f"--dict-dir={data}" in argv
            assert f"--home-dir={Path.home()}" in argv
            assert "--encoding=utf-8" in argv
            # Options before the command, the command and its arguments
            # last and in order.
            assert argv[-2:] == ["list", "--lang=en_US"]
    finally:
        folio_core._APP_DIR = orig


def _bundled_aspell_root():
    """A directory holding aspell/ as a build ships it, or None.

    FOLIO_TEST_APP_DIR names a frozen build's _internal folder -- CI sets
    it after freezing, which is the only way the Windows copy is ever
    exercised. Otherwise a local toolchain's, if there is one.
    """
    env = os.environ.get("FOLIO_TEST_APP_DIR")
    candidates = [Path(env)] if env else [
        Path(__file__).parent / "builds" / t
        for t in ("arm64-toolchain", "intel-toolchain")]
    for root in candidates:
        name = "aspell.exe" if sys.platform == "win32" else "aspell"
        if (root / "aspell" / "bin" / name).is_file():
            return root
    if env:
        raise AssertionError(f"FOLIO_TEST_APP_DIR={env} has no aspell/")
    return None


def test_spell_check_with_bundled_aspell():
    # The bundled aspell, run exactly as the app runs it, under the
    # conditions a student's machine has and a build machine does not: no
    # UTF-8 locale; installed under a path with spaces, like Program
    # Files; and on Windows nothing on PATH but Windows itself, so none of
    # Git's or MSYS2's DLLs can stand in for one the bundle forgot.
    import asyncio, shutil as sh
    root = _bundled_aspell_root()
    if root is None:
        return
    saved = {k: os.environ.get(k) for k in ("LANG", "LC_ALL", "LC_CTYPE", "PATH")}
    orig = folio_core._APP_DIR
    try:
        with tempfile.TemporaryDirectory() as td:
            app = Path(td) / "Program Files" / "Folio App"
            sh.copytree(root / "aspell", app / "aspell")
            folio_core._APP_DIR = app
            for k in ("LANG", "LC_ALL", "LC_CTYPE"):
                os.environ.pop(k, None)
            os.environ["LC_ALL"] = "C"
            if sys.platform == "win32":
                windir = os.environ.get("SystemRoot", r"C:\Windows")
                os.environ["PATH"] = os.pathsep.join(
                    [os.path.join(windir, "System32"), windir])

            text = "She said “recieve” — a naïve café error.\n"
            misspelled, sugg = asyncio.run(folio._spell_check(text, "en_US"))
            assert "recieve" in misspelled, misspelled
            assert "receive" in sugg.get("recieve", []), sugg
            # Accents come back intact, not as broken bytes.
            assert all("\ufffd" not in w for w in misspelled), misspelled

            # A failure is reported, never mistaken for a clean document.
            try:
                asyncio.run(folio._spell_check(text, "xx_XX"))
            except folio.SpellCheckError as exc:
                assert str(exc).startswith("Spell check failed"), exc
            else:
                raise AssertionError("a missing dictionary went unreported")
    finally:
        folio_core._APP_DIR = orig
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    print("  Bundled aspell spell check OK")


def test_spell_check_without_aspell():
    import asyncio
    orig, path = folio_core._APP_DIR, os.environ.get("PATH", "")
    try:
        with tempfile.TemporaryDirectory() as td:
            folio_core._APP_DIR = Path(td)
            os.environ["PATH"] = td
            try:
                asyncio.run(folio._spell_check("anything", "en_US"))
            except folio.SpellCheckError as exc:
                assert "aspell not found" in str(exc)
            else:
                raise AssertionError("no aspell, yet no error")
    finally:
        folio_core._APP_DIR, os.environ["PATH"] = orig, path
    print("  Spell check without aspell OK")


def test_typst_font_args():
    # Deck: bundled fonts only, when typst knows the flag. Desktop: system
    # fonts stay (Aptos headings). Old typst: no flag, export still works.
    saved_host = os.environ.pop("FOLIO_HOST", None)
    saved_cache = dict(folio._typst_flag_cache)
    try:
        fonts = ["--font-path", str(folio._FONTS_DIR)]
        folio._typst_flag_cache[("t", "--ignore-system-fonts")] = True
        assert folio._typst_font_args("t") == fonts + ["--ignore-system-fonts"]
        folio._typst_flag_cache[("old", "--ignore-system-fonts")] = False
        assert folio._typst_font_args("old") == fonts
        os.environ["FOLIO_HOST"] = "desktop"
        assert folio._typst_font_args("t") == fonts
        # A typst that cannot even be run is treated as not supporting it.
        folio._typst_flag_cache.clear()
        assert not folio._typst_supports("/nonexistent/typst", "--ignore-system-fonts")
    finally:
        folio._typst_flag_cache.clear()
        folio._typst_flag_cache.update(saved_cache)
        if saved_host is None:
            os.environ.pop("FOLIO_HOST", None)
        else:
            os.environ["FOLIO_HOST"] = saved_host
    print("  Typst font args OK")


def test_memoized_layout_division():
    # The remembered answer must be exactly prompt_toolkit's own, first
    # time and every time after, across arbitrary pane sizes and weights.
    import random
    from prompt_toolkit.layout import containers as ptc
    from prompt_toolkit.layout.containers import HSplit, VSplit, Window
    from prompt_toolkit.layout.dimension import Dimension as D
    from prompt_toolkit.layout.screen import WritePosition
    vw, hh = ptc.VSplit._divide_widths, ptc.HSplit._divide_heights
    if not getattr(vw, "_folio_memo", False):
        return   # not patched on this prompt_toolkit version
    rnd = random.Random(7)

    def dim():
        lo = rnd.randint(0, 5)
        kind = rnd.random()
        if kind < 0.3:
            return D.exact(lo)
        if kind < 0.6:
            return D(weight=rnd.randint(1, 4))
        return D(min=lo, preferred=lo + rnd.randint(0, 30),
                 max=lo + rnd.randint(30, 200), weight=rnd.randint(1, 3))

    for _ in range(300):
        n = rnd.randint(1, 6)
        cols = VSplit([Window(width=dim()) for _ in range(n)])
        rows = HSplit([Window(height=dim()) for _ in range(n)])
        w, h = rnd.randint(1, 200), rnd.randint(1, 60)
        wp = WritePosition(0, 0, w, h)
        for _ in range(2):   # first call fills the memo, second reads it
            assert vw(cols, w) == vw._original(cols, w)
            assert hh(rows, wp) == hh._original(rows, wp)
    print("  Memoized layout division OK")


def test_core_has_no_terminal_ui():
    # The core is what a desktop interface shares with the deck; it must
    # stay usable without prompt_toolkit.
    import subprocess, sys
    code = ("import sys, folio_core; "
            "sys.exit(any(m.startswith('prompt_toolkit') for m in sys.modules))")
    r = subprocess.run([sys.executable, "-c", code], cwd=str(Path(__file__).parent))
    assert r.returncode == 0, "folio_core imported prompt_toolkit"
    print("  Core free of terminal UI OK")


def test_body_prelude():
    # Section breaks: pandoc 3.10 and older write #horizontalrule, 3.11
    # #divider(); Folio's templates define neither, and the note is its
    # own file -- so the note's typst starts with both.
    with tempfile.TemporaryDirectory() as td:
        body = Path(td) / "body.typ"
        body.write_text("Para.\n\n#horizontalrule\n\n#divider()\n", encoding="utf-8")
        folio_core._add_body_prelude(body)
        text = body.read_text(encoding="utf-8")
        assert text.startswith(folio_core._BODY_PRELUDE) and text.endswith("#divider()\n")
        typst = detect_typst()
        if typst:
            (Path(td) / "main.typ").write_text('#include "body.typ"\n', encoding="utf-8")
            import subprocess
            r = subprocess.run([typst, "compile", "--root", td, str(Path(td) / "main.typ"),
                                str(Path(td) / "out.pdf")], capture_output=True, text=True)
            assert r.returncode == 0, r.stderr
    print("  body prelude OK")


def test_typst_error_summary():
    # typst ends with the line that included the note; the message must
    # show the error itself, with the export's temporary folder removed.
    tmp = str(Path(tempfile.gettempdir()) / "tmpabc")
    err = (f"error: file not found (searched at {tmp}{os.sep}pic.png)\n"
           "  ┌─ body.typ:3:11\n  │\n3 │ #box(image(\"pic.png\"))\n  │            ^^^^^^^^^\n\n"
           "  while including `body.typ` at main.typ:1:1\n    include \"body.typ\"\n")
    assert folio_core._typst_error_summary(err, tmp) == "file not found: pic.png"
    err = "error: unknown variable: foo\n  ┌─ body.typ:2:2\n\n    include \"body.typ\"\n"
    assert folio_core._typst_error_summary(err, tmp) == "unknown variable: foo"
    assert folio_core._typst_error_summary("", tmp) == "typst ran but produced no PDF"
    assert folio_core._typst_error_summary("odd output", tmp) == "odd output"
    print("  typst error summary OK")


def test_localise_images():
    # typst reads only the export folder: a note's images are copied (or
    # downloaded, or decoded) into it, and one that can't be is left out
    # rather than stopping the export.
    import base64
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
    with tempfile.TemporaryDirectory() as td:
        v = Path(td) / "vault"
        (v / "notes" / "img").mkdir(parents=True); (v / "attachments").mkdir(); (v / ".trash").mkdir()
        (v / "notes" / "img" / "beside.png").write_bytes(png)
        (v / "attachments" / "pasted image.png").write_bytes(png)
        (v / ".trash" / "binned.png").write_bytes(png)
        out = Path(td) / "out"; out.mkdir()
        data = "data:image/png;base64," + base64.b64encode(png).decode()
        md = ("![one](img/beside.png \"A title\") ![[pasted image.png|200]] ![[binned.png]] "
              f"![two](<attachments/pasted%20image.png>) ![three]({data}) ![four](img/nothing.png)")
        new, missing = folio_core._localise_images(md, v / "notes", v, out)
        assert '![one](folio-image-1.png "A title")' in new
        assert "![two](folio-image-" in new and "![three](folio-image-" in new and "![](folio-image-" in new
        assert "binned" not in new and "nothing" not in new and "data:" not in new
        assert missing == ["nothing.png", "binned.png"], missing
        assert all(p.read_bytes() == png for p in out.iterdir()) and len(list(out.iterdir())) == 4
        # Offline or a dead link: left out, quickly, never an exception.
        new, missing = folio_core._localise_images("x ![w](https://example.invalid/a.png%22) y", v, v, out)
        assert new == "x  y" and missing == ["a.png%22"]
    print("  localise images OK")


def test_trash_exports():
    # The desktop trashes exports into the same .trash as notes; restoring
    # puts one back in its exports folder. The deck's trash lists notes only.
    import asyncio
    import folio_service as fs
    with _as_home() as td:
        svc = fs.Service(Path(td) / "vault")
        st = svc.storage
        st.create_entry("essay")
        st.pdf_dir.mkdir(parents=True, exist_ok=True)
        pdf = st.pdf_dir / "essay.pdf"
        pdf.write_bytes(b"%PDF-1.7 x")
        asyncio.run(svc.notes_trash(str(st.vault_dir / "essay.md")))
        asyncio.run(svc.exports_trash(str(pdf)))
        assert not pdf.exists()
        assert [p.name for p in st.list_trash()] == ["essay.md"]
        names = sorted(t["name"] for t in asyncio.run(svc.trash_list()))
        assert names == ["essay", "essay.pdf"], names
        back = [t for t in asyncio.run(svc.trash_list()) if t["name"] == "essay.pdf"][0]
        asyncio.run(svc.trash_restore(back["path"]))
        assert pdf.read_bytes() == b"%PDF-1.7 x"
        # Only an export can be trashed this way.
        try:
            asyncio.run(svc.exports_trash(str(st.vault_dir / ".trash" / "essay.md")))
            assert False, "trashed a non-export"
        except fs.ServiceError:
            pass
        asyncio.run(svc.exports_trash(str(pdf)))
        assert asyncio.run(svc.trash_empty()) == {"deleted": 2}
    print("  trash exports OK")


def test_export_note():
    # The export pipeline, run end to end through the core -- possible
    # since it left the terminal UI. Skipped where pandoc or typst is not
    # installed.
    import asyncio
    if not (detect_pandoc() and detect_typst()):
        return
    with tempfile.TemporaryDirectory() as td:
        storage = VaultStorage(Path(td) / "vault")
        entry = storage.create_entry("essay")
        text = ("---\ntitle: Test Essay\nauthor: A. Student\nstyle: chicago\n---\n\n"
                "A first paragraph with “curly quotes” and a footnote.[^1]\n\n"
                "[^1]: The footnote.\n")
        storage.save_entry(entry, text)
        said = []
        notify = lambda message, duration=None: said.append(message)

        pdf = asyncio.run(folio_core.export_note(storage, entry, text, "pdf", "typst", notify))
        assert pdf is not None and pdf.suffix == ".pdf", said
        assert pdf.read_bytes()[:5] == b"%PDF-" and pdf.parent == storage.pdf_dir
        assert said[-1].startswith("Exported:"), said

        said.clear()
        docx = asyncio.run(folio_core.export_note(storage, entry, text, "docx", "typst", notify))
        assert docx is not None and docx.suffix == ".docx", said
        assert zipfile.is_zipfile(docx) and docx.parent == storage.docx_dir

        # A failure is reported and returns None, never a stale file.
        said.clear()
        broken = text.replace("style: chicago", "style: chicago\nbibliography: missing.bib")
        assert asyncio.run(folio_core.export_note(
            storage, entry, broken, "pdf", "typst", notify)) is None
        assert any("bibliography" in m for m in said), said
    print("  export_note OK")


def test_footnote_that_is_only_a_citation():
    import subprocess
    # "[^1]: @key." used to be read as one of pandoc's example lists: the
    # footnote became an empty numbered item and the citation vanished,
    # with or without a bibliography.
    import asyncio
    pandoc = detect_pandoc()
    if not pandoc:
        return
    note = "Text.[^1]\n\n[^1]: @jones2019.\n"
    out = subprocess.run([pandoc, "--from", folio_core._PANDOC_MARKDOWN + "-citations",
                          "--to", "typst-citations"], input=note,
                         capture_output=True, text=True).stdout
    assert "jones2019" in out and "enum" not in out, out
    with tempfile.TemporaryDirectory() as td:
        storage = VaultStorage(Path(td) / "vault")
        (storage.vault_dir / "refs.bib").write_text(
            "@book{jones2019, author = {Jones, Ann}, title = {A Book},"
            " publisher = {Press}, year = {2019}}\n")
        entry = storage.create_entry("cited")
        text = "---\nbibliography: refs.bib\n---\n\n" + note
        storage.save_entry(entry, text)
        notify = lambda message, duration=None: None
        docx = asyncio.run(folio_core.export_note(storage, entry, text, "docx", "typst", notify))
        assert docx is not None
        with zipfile.ZipFile(docx) as z:
            assert "Jones" in z.read("word/footnotes.xml").decode()
    print("  footnote that is only a citation OK")


def test_folders_and_moving_notes():
    with tempfile.TemporaryDirectory() as td:
        storage = VaultStorage(Path(td) / "vault", history=folio_core.NoteHistory(Path(td) / "hist"))
        v = storage.vault_dir
        a = storage.create_entry("essay")
        storage.save_entry(a, "text")
        storage.create_entry("Latin/caesar")
        (v / "images").mkdir()
        (v / "images" / "pic.png").write_bytes(b"x")
        (v / ".obsidian").mkdir()
        storage.pdf_dir.mkdir(exist_ok=True)
        # Folders with notes, and empty ones; not images-only, hidden or exports.
        assert storage.create_folder("History/Greek") == "History/Greek"
        assert storage.list_folders() == ["History", "History/Greek", "Latin"]
        for bad in ("", ".hidden", "pdf", "pdf/inner"):
            try:
                storage.create_folder(bad)
                assert False, bad
            except ValueError:
                pass
        try:
            storage.create_folder("Latin")
            assert False
        except FileExistsError:
            pass
        # Moving keeps the name and the text; back to the top with "".
        moved = storage.move_entry(a, "History/Greek")
        assert moved.name == os.path.join("History", "Greek", "essay")
        assert moved.path.read_text() == "text" and not (v / "essay.md").exists()
        back = storage.move_entry(moved, "")
        assert back.name == "essay" and (v / "essay.md").exists()
        # Neither a move nor a rename lands on another note.
        other = storage.create_entry("Latin/essay")
        storage.save_entry(other, "other")
        for go in (lambda: storage.move_entry(back, "Latin"),
                   lambda: storage.rename_entry(back, "Latin/essay")):
            try:
                go()
                assert False
            except FileExistsError:
                pass
        assert (v / "Latin" / "essay.md").read_text() == "other"
        assert (v / "essay.md").read_text() == "text"
        # Renaming a folder takes its notes, and their history, along.
        storage.save_entry(storage.create_entry("Latin/Vergil/aeneid"), "arma")
        hist_before = len(storage.history.versions(v / "Latin" / "Vergil" / "aeneid.md"))
        new, moved = storage.rename_folder("Latin", "Roman")
        assert new == "Roman" and not (v / "Latin").exists()
        assert sorted(e.name.replace(os.sep, "/") for _, e in moved) == [
            "Roman/Vergil/aeneid", "Roman/caesar", "Roman/essay"]
        assert len(storage.history.versions(v / "Roman" / "Vergil" / "aeneid.md")) == hist_before > 0
        for bad, err in (("History", FileExistsError), ("", ValueError), ("Roman/Vergil/x", ValueError)):
            try:
                storage.rename_folder("Roman", bad)
                assert False, bad
            except err:
                pass
        # Trashing a folder trashes its notes and leaves other files be.
        (v / "Roman" / "Vergil" / "map.png").write_bytes(b"x")
        n, gone = storage.trash_folder("Roman")
        assert n == 3 and not gone
        assert (v / "Roman" / "Vergil" / "map.png").exists() and not (v / "Roman" / "caesar.md").exists()
        assert {p.stem for p in storage.list_trash()} >= {"aeneid", "caesar", "essay"}
        assert storage.trash_folder("History/Greek") == (0, True)
    print("  folders and moving notes OK")


def test_editing_commands():
    c = folio_core
    # Bold: wrap the word at the cursor, unwrap it, or open an empty pair.
    assert c.toggle_bold("a word here", 4) == ("a **word** here", 10)
    assert c.toggle_bold("a **word** here", 6) == ("a word here", 2)
    assert c.toggle_bold("a  b", 2) == ("a **** b", 4)
    assert c.toggle_bold("abc def", 0, (0, 3)) == ("**abc** def", 7)
    # Italic: single stars, and bold is not italic.
    assert c.toggle_italic("a word", 3) == ("a *word*", 8)
    assert c.toggle_italic("a *word*", 4) == ("a word", 2)
    assert c.toggle_italic("a **word**", 5) == ("a ***word***", 10)
    # Apostrophes, straight and curly, are part of a word.
    assert c.word_at("don’t stop", 2) == (0, 5)
    assert c.word_at("it's", 4) == (0, 4)
    assert c.word_at("a  b", 2) is None
    assert c.insert_footnote("ab", 1) == ("a^[]b", 3)
    # Frontmatter: only what is missing, every existing line kept.
    new, msg = c.insert_frontmatter("---\ntags:\n  - a\ntitle: T\n---\nbody")
    assert new.startswith("---\ntags:\n  - a\ntitle: T\n") and new.endswith("---\nbody")
    assert "subtitle: " in new and new.count("title: ") == 2 and msg == "Frontmatter inserted."
    full = "---\n" + "".join(f"{p}: x\n" for p in c._FRONTMATTER_PROPS) + "---\n"
    assert c.insert_frontmatter(full) == (None, "All frontmatter properties already present.")
    assert c.insert_frontmatter("body")[0].startswith("---\ntitle: \n")
    print("  Editing commands OK")


def test_find_and_replace():
    c = folio_core
    assert c.find_matches("Word word WORD", "word") == [0, 5, 10]
    assert c.find_matches("aaa", "aa") == [0, 1]          # every place it begins
    assert c.find_matches("text", "") == []
    assert c.replace_one("a word b", 2, "word", "line") == ("a line b", 6)
    # Literal replacement text: backslashes used to crash or turn into
    # control characters.
    assert c.replace_all("a Word here", "word", r"C:\path") == (r"a C:\path here", 1)
    assert c.replace_all("x", "x", r"\begin") == (r"\begin", 1)
    # The count is what was replaced.
    assert c.replace_all("aaa", "aa", "b") == ("ba", 1)
    assert c.replace_all("abc", "", "z") == ("abc", 0)
    print("  Find and replace OK")


def test_conflict_copy():
    with tempfile.TemporaryDirectory() as td:
        storage = VaultStorage(Path(td) / "vault")
        entry = storage.create_entry("essay")
        storage.save_entry(entry, "on disk")
        assert storage.save_conflict_copy(entry, "mine") == "essay (conflict)"
        assert storage.save_conflict_copy(entry, "mine again") == "essay (conflict 2)"
        assert entry.path.read_text(encoding="utf-8") == "on disk"
        assert (storage.vault_dir / "essay (conflict 2).md").read_text(encoding="utf-8") == "mine again"
    print("  Conflict copy OK")


def test_commits_behind():
    import shutil as sh, subprocess as sp
    if not sh.which("git"):
        return
    def g(cwd, *a):
        sp.run(["git", "-C", str(cwd), *a], check=True, capture_output=True)
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        assert folio_core.commits_behind(td) is None                # not a checkout
        g(td, "init", "-q", "--bare", "origin.git")
        g(td, "clone", "-q", "origin.git", "dev")
        g(td / "dev", "config", "user.email", "t@t"); g(td / "dev", "config", "user.name", "t")
        for msg in ("one", "two", "three"):
            (td / "dev" / "f").write_text(msg, encoding="utf-8")
            g(td / "dev", "add", "f"); g(td / "dev", "commit", "-qm", msg)
            if msg == "one":
                g(td / "dev", "push", "-q", "origin", "HEAD:main")
                g(td, "clone", "-q", "origin.git", "deck")
        assert folio_core.commits_behind(td / "deck") == 0
        g(td / "dev", "push", "-q", "origin", "HEAD:main")
        assert folio_core.commits_behind(td / "deck") == 2
        g(td / "deck", "remote", "set-url", "origin", str(td / "gone.git"))
        assert folio_core.commits_behind(td / "deck") is None       # offline
    print("  commits_behind OK")


class _ServiceClient:
    """folio --serve in a subprocess, spoken to as the desktop app will."""

    def __init__(self, home, vault):
        import subprocess
        env = dict(os.environ, HOME=str(home), APPDATA=str(home / "AppData"),
                   FOLIO_VAULT=str(vault))
        env.pop("FOLIO_HOST", None)
        self.proc = subprocess.Popen(
            [sys.executable, str(Path(__file__).parent / "folio.py"), "--serve"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=env)
        self.next_id = 0
        self.notifications = []
        ready = self._read()
        assert ready["method"] == "ready", ready

    def _read(self):
        import json
        line = self.proc.stdout.readline()
        assert line, self.proc.stderr.read().decode()
        return json.loads(line)

    def call(self, method, **params):
        import json
        self.next_id += 1
        self.proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": self.next_id,
                                           "method": method, "params": params}) + "\n").encode())
        self.proc.stdin.flush()
        while True:
            msg = self._read()
            if msg.get("id") == self.next_id:
                return msg
            self.notifications.append(msg)

    def ok(self, method, **params):
        reply = self.call(method, **params)
        assert "result" in reply, reply
        return reply["result"]

    def close(self):
        self.proc.stdin.close()
        assert self.proc.wait(timeout=30) == 0
        self.proc.stderr.close(); self.proc.stdout.close()


def test_service():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        vault = td / "vault"
        vault.mkdir()
        svc = _ServiceClient(td, vault)
        try:
            info = svc.ok("app.info")
            assert info["protocol"] == 1 and Path(info["vault"]) == vault
            # Create, save, read; the list ranks by the core's rules.
            note = svc.ok("notes.create", name="essay")
            svc.ok("notes.create", name="messy")
            text = "---\ntitle: T\ntags:\n  - a\n---\nBody text here."
            saved = svc.ok("notes.save", path=note["path"], text=text)
            got = svc.ok("notes.read", path=note["path"])
            assert got["text"] == text and got["mtime_ns"] == saved["mtime_ns"]
            assert [n["name"] for n in svc.ok("notes.list", query="ess")] == ["essay", "messy"]
            # A note that changed underneath is not overwritten unasked.
            assert isinstance(saved["mtime_ns"], str)     # exact in JavaScript too
            later = int(saved["mtime_ns"]) + 10**9
            os.utime(note["path"], ns=(later, later))
            stale = svc.call("notes.save", path=note["path"], text="mine", base_mtime_ns=saved["mtime_ns"])
            assert stale["error"]["code"] == -32001, stale
            svc.ok("notes.save", path=note["path"], text=text, base_mtime_ns=saved["mtime_ns"], force=True)
            # Frontmatter form: fields in, everything else kept.
            fm = svc.ok("frontmatter.get", text=text)
            assert fm["fields"]["title"] == "T" and fm["extra"] == ["tags"]
            new = svc.ok("frontmatter.set", text=text, fields={"title": "New", "style": "mla"})["text"]
            assert "tags:\n  - a" in new and "title: New" in new and "style: mla" in new
            assert svc.ok("edit.bold", text="a word", cursor=3) == {"text": "a **word**", "cursor": 10}
            assert svc.ok("replace.all", text="a\\b a", query="a", replacement="\\") == {"text": "\\\\b \\", "count": 2}
            # History: reading recorded the note; restore as a copy.
            versions = svc.ok("history.list", path=note["path"], text=text)
            assert versions and versions[0]["same_as_text"]
            copy = svc.ok("history.restore_copy", path=note["path"], version=versions[0]["version"])
            assert copy["name"].startswith("essay (version from ")
            assert svc.ok("history.read", version=versions[0]["version"])["text"] == text
            # Pins, rename, duplicate, trash and restore.
            assert svc.ok("notes.pin", path=note["path"], pinned=True) == {"pinned": True}
            assert [n["pinned"] for n in svc.ok("notes.list") if n["name"] == "essay"] == [True]
            renamed = svc.ok("notes.rename", path=note["path"], name="final")
            assert renamed["name"] == "final" and renamed["pinned"]       # the pin follows
            assert svc.call("notes.rename", path=renamed["path"], name="messy")["error"]["code"] == -32003
            # Folders: made, listed when empty, moved into and out of.
            assert svc.ok("folders.create", name="Class/Week 1") == {"name": "Class/Week 1"}
            assert svc.ok("folders.list") == ["Class", "Class/Week 1"]
            assert svc.call("folders.create", name="Class")["error"]["code"] == -32003
            inside = svc.ok("notes.move", path=renamed["path"], folder="Class/Week 1")
            assert inside["name"] == "Class/Week 1/final" and inside["pinned"]
            inside = svc.ok("folders.rename", folder="Class", name="Term")
            assert inside["name"] == "Term" and [m["note"]["name"] for m in inside["moved"]] == ["Term/Week 1/final"]
            assert inside["moved"][0]["note"]["pinned"]
            renamed = svc.ok("notes.move", path=inside["moved"][0]["note"]["path"], folder="")
            assert renamed["name"] == "final" and Path(renamed["path"]) == vault / "final.md"
            assert svc.ok("folders.trash", folder="Term") == {"trashed": 0, "removed": True}
            assert svc.ok("notes.duplicate", path=renamed["path"]) == {"name": "final (copy)"}
            svc.ok("notes.trash", path=renamed["path"])
            trashed = svc.ok("trash.list")
            assert [t["name"] for t in trashed] == ["final"]
            assert Path(svc.ok("trash.restore", path=trashed[0]["path"])["path"]) == vault / "final.md"
            # Refusals.
            assert svc.call("notes.read", path=str(td / "outside.md"))["error"]["code"] == -32003
            assert svc.call("no.such")["error"]["code"] == -32601
            assert svc.call("config.set", key="vault", value=str(td / "missing"))["error"]["code"] == -32003
            assert svc.call("config.set", key="vault", value="relative/dir")["error"]["code"] == -32003
            assert svc.call("config.set", key="bib_file", value=str(vault / "nope.md"))["error"]["code"] == -32003
            assert svc.call("config.set", key="citations", value="yes")["error"]["code"] == -32003
            # A chosen .bib wins over the vault's own; "" goes back to searching.
            (vault / "sources").mkdir(exist_ok=True)
            (vault / "sources" / "vault.bib").write_text("@book{inside2020,\n  title = {In},\n}\n")
            elsewhere = td / "zotero.bib"
            elsewhere.write_text("@book{outside1999,\n  title = {Out},\n}\n")
            assert svc.ok("bib.list")["citekeys"] == ["inside2020"]
            svc.ok("config.set", key="bib_file", value=str(elsewhere))
            assert svc.ok("bib.list")["citekeys"] == ["outside1999"]
            svc.ok("config.set", key="bib_file", value="")
            assert svc.ok("bib.list")["citekeys"] == ["inside2020"]
            svc.ok("config.set", key="vault", value=str(td))
            assert svc.ok("config.get")["vault"] == str(td)
            assert svc.ok("config.set", key="autosave_secs", value=60) == {"autosave_secs": 60}
            # Export, with progress, when the tools are here.
            if detect_pandoc() and detect_typst():
                out = svc.ok("export.run", path=str(vault / "final.md"), text=text, format="pdf")
                assert Path(out["path"]).read_bytes()[:5] == b"%PDF-"
                assert any(n.get("method") == "export.progress" for n in svc.notifications)
        finally:
            svc.close()
    print("  Service OK")


def _stamp(dt):
    return dt.astimezone(folio.timezone.utc).strftime(folio.NoteHistory._STAMP)


def test_note_history_record_and_interval():
    with tempfile.TemporaryDirectory() as td:
        h = folio.NoteHistory(Path(td) / "hist")
        note = Path(td) / "vault" / "a.md"
        note.parent.mkdir()
        note.write_text("one")
        # A fresh, empty note has nothing worth keeping.
        assert not h.record(note, "")
        assert h.record(note, "one")
        # Unchanged text is never recorded twice.
        assert not h.record(note, "one")
        # While saving, snapshots are spaced out...
        assert not h.record(note, "one two", min_interval=300)
        # ...but opening and leaving record regardless.
        assert h.record(note, "one two")
        vs = h.versions(note)
        assert [f.read_text() for _, f in vs] == ["one two", "one"]
        # Once the latest is old enough, a save records again. Both are
        # backdated, keeping their order, or the older would become the
        # latest and still be seconds old.
        now = folio.datetime.now(folio.timezone.utc)
        for (_, f), mins in zip(vs, (10, 20)):
            f.rename(f.with_name(_stamp(now - folio.timedelta(minutes=mins)) + ".md"))
        assert h.record(note, "one two three", min_interval=300)
    print("  NoteHistory record/interval OK")


def test_note_history_retention():
    # Ten newest always; beyond those, the newest of each of the last 14
    # days; everything else goes.
    with tempfile.TemporaryDirectory() as td:
        h = folio.NoteHistory(Path(td) / "hist")
        note = Path(td) / "a.md"
        note.write_text("x")
        assert h.record(note, "seed")
        note_id = next(iter(h._load()))
        d = Path(td) / "hist" / note_id
        now = folio.datetime.now(folio.timezone.utc)
        # Three snapshots a day for 20 days, noon-ish local, oldest first.
        for day in range(20, 0, -1):
            for hour in (9, 12, 15):
                t = (now - folio.timedelta(days=day)).astimezone().replace(
                    hour=hour, minute=0, second=0, microsecond=0)
                (d / f"{_stamp(t)}.md").write_text(f"d{day}h{hour}")
        assert h.record(note, "latest")
        kept = sorted(f.read_text() for f in d.glob("*.md"))
        # Ten newest: latest, seed, then the 1-2-3-day-old ones.
        assert "latest" in kept and "seed" in kept
        # Newest of each of the last 14 days survives...
        for day in range(1, 14):
            assert f"d{day}h15" in kept, day
        # ...but not an older snapshot from a day already represented,
        # unless it is among the ten newest.
        assert "d10h9" not in kept
        # And nothing from beyond the 14-day window.
        assert not any(k.startswith(("d15h", "d16h", "d20h")) for k in kept)
    print("  NoteHistory retention OK")


def test_note_history_renames():
    with tempfile.TemporaryDirectory() as td:
        vault = Path(td) / "vault"
        storage = VaultStorage(vault, history=folio.NoteHistory(Path(td) / "hist"))
        entry = storage.create_entry("draft")
        storage.save_entry(entry, "first draft")
        # Renamed in Folio: the history moves with it.
        moved = storage.rename_entry(entry, "essay")
        assert [f.read_text() for _, f in storage.history.versions(moved.path)] \
            == ["first draft"]
        # Renamed elsewhere (Obsidian, Finder): found again by its text.
        elsewhere = vault / "final.md"
        moved.path.rename(elsewhere)
        assert storage.history.versions(elsewhere) == []   # no text given
        vs = storage.history.versions(elsewhere, "first draft")
        assert [f.read_text() for _, f in vs] == ["first draft"]
        # ...and stays found afterwards without the hint.
        assert len(storage.history.versions(elsewhere)) == 1
    print("  NoteHistory renames OK")


def test_history_failure_never_blocks_save():
    with tempfile.TemporaryDirectory() as td:
        blocker = Path(td) / "hist"
        blocker.write_text("a file where the history directory should be")
        storage = VaultStorage(Path(td) / "vault",
                               history=folio.NoteHistory(blocker))
        entry = storage.create_entry("note")
        storage.save_entry(entry, "still saved")
        assert entry.path.read_text() == "still saved"
    print("  History failure isolation OK")


def test_vault_storage_without_history_writes_none():
    # Tests and tools open vaults without a history; nothing may be
    # written to the real config directory on their behalf.
    with tempfile.TemporaryDirectory() as td:
        storage = VaultStorage(Path(td) / "vault")
        assert storage.history is None
        entry = storage.create_entry("n")
        storage.save_entry(entry, "text")
        storage.snapshot(entry, "text")
        assert entry.path.read_text() == "text"
    print("  VaultStorage without history OK")


def test_atomic_write_text():
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        p = d / "note.md"
        p.write_text("old")
        folio._atomic_write_text(p, "new ✓")
        assert p.read_text(encoding="utf-8") == "new ✓"
        # No temporary sibling left behind for Obsidian or Syncthing.
        assert sorted(x.name for x in d.iterdir()) == ["note.md"]
        # A symlinked note is written through, not replaced.
        real = d / "real.md"
        real.write_text("r")
        link = d / "link.md"
        try:
            link.symlink_to(real)
        except (OSError, NotImplementedError):
            return    # no symlinks here (Windows without privilege)
        folio._atomic_write_text(link, "through")
        assert link.is_symlink() and real.read_text() == "through"
    print("  Atomic write OK")


def test_palette_rank():
    cmds = ["Export", "Find", "Insert blank footnote", "Insert citation",
            "Save", "Spell check", "Version history"]
    def order(q):
        hits = [(folio._match_rank(q, c), i, c) for i, c in enumerate(cmds)]
        return [c for r, _, c in sorted(h for h in hits if h[0] is not None)]
    # A prefix beats a match inside a word, whatever the alphabet says.
    assert order("ve") == ["Version history", "Save"]
    # A later word's start, and initials, find the command too.
    assert order("hi") == ["Version history"]
    assert order("vh") == ["Version history"]
    assert order("ib") == ["Insert blank footnote"]
    # No near-misses: letters that are not there match nothing.
    assert order("xyz") == []
    assert order("sq") == []
    print("  Palette ranking OK")


def test_note_and_citation_search_ranking():
    E = lambda name, mod: Entry(path=Path(f"/tmp/{name}.md"), name=name, modified=mod)
    notes = [E("2627.h.12.syllabus", 5), E("commonplace.barfield.theory", 4),
             E("essay", 3), E("classes/syllabus draft", 2), E("messy", 1)]
    names = lambda q: [e.name for e in fuzzy_filter_entries(notes, q)]
    # Word starts across dots and folders, in the list's own order.
    assert names("syl") == ["2627.h.12.syllabus", "classes/syllabus draft"]
    # A prefix outranks the same letters inside a word.
    assert names("ess") == ["essay", "messy"]
    # Spaces: every part must match, wherever it falls.
    assert names("barfield theory") == ["commonplace.barfield.theory"]
    assert names("barfield essay") == []
    # No near-misses.
    assert names("sylabus") == []
    bib = [BibEntry(citekey=k) for k in
           ("smith2020", "lewis1943abolition", "abolitionists1990")]
    keys = lambda q: [b.citekey for b in fuzzy_filter(bib, q)]
    assert keys("abol") == ["abolitionists1990", "lewis1943abolition"]
    assert keys("1943") == ["lewis1943abolition"]
    # The year starts a word, so it outranks the same digits mid-number.
    bib.append(BibEntry(citekey="jones21943"))
    assert keys("1943") == ["lewis1943abolition", "jones21943"]
    print("  Note and citation search ranking OK")


def test_win_long_path_strings():
    # Pure string logic, so it is checked on every platform.
    short = "C:\\Users\\G\\Vault\\note.md"
    assert folio._win_long_str(short) == short
    long_ = "C:\\Users\\G\\OneDrive - School\\" + "folder\\" * 40 + "note.md"
    assert len(long_) >= folio._WIN_LONG
    ext = folio._win_long_str(long_)
    assert ext.startswith("\\\\?\\C:\\") and folio._win_plain_str(ext) == long_
    # Already extended: left alone. Forced: extended even when short.
    assert folio._win_long_str(ext) == ext
    assert folio._win_long_str(short, force=True) == "\\\\?\\" + short
    # Network shares take the UNC form, and come back the same.
    unc = "\\\\server\\share\\" + "x" * 250
    assert folio._win_long_str(unc).startswith("\\\\?\\UNC\\server\\share\\")
    assert folio._win_plain_str(folio._win_long_str(unc)) == unc
    print("  Windows long path strings OK")


def test_list_entries_survives_unreadable_note():
    # One note that cannot be examined used to stop the listing -- and
    # with it the app, before it drew a screen. A dangling link stands in
    # for Windows' path-too-long failure, which raises the same way.
    with tempfile.TemporaryDirectory() as td:
        vault = Path(td) / "vault"
        storage = VaultStorage(vault)
        (vault / "fine.md").write_text("ok")
        try:
            (vault / "broken.md").symlink_to(vault / "missing-target.md")
        except (OSError, NotImplementedError):
            return    # no symlinks here
        names = [e.name for e in storage.list_entries()]
        assert names == ["fine", "broken"]
    print("  Listing survives an unreadable note OK")


def test_windows_long_note_round_trip():
    # Only Windows has MAX_PATH. CI runs this on its Windows job; the
    # case is a OneDrive vault, where one deeply filed note was enough to
    # stop Folio starting at all.
    if sys.platform != "win32":
        return
    with tempfile.TemporaryDirectory() as td:
        vault = Path(td) / "OneDrive - A School With A Long Name" / "Vault"
        storage = VaultStorage(vault)
        folder = vault
        while len(str(folder)) < 230:
            folder = folder / "Readings from class with notes"
        folio._win_long(folder, force=True).mkdir(parents=True, exist_ok=True)
        note = folder / ("My Father's Game, common topic of comparison" * 2 + ".md")
        assert len(str(note)) > 260
        folio._win_long(note).write_text("draft", encoding="utf-8")

        entries = storage.list_entries()
        assert len(entries) == 1
        e = entries[0]
        assert e.modified > 0
        assert storage.read_entry(e) == "draft"
        storage.save_entry(e, "revised")
        assert storage.read_entry(e) == "revised"
        renamed = storage.rename_entry(e, "short name")
        assert storage.read_entry(renamed) == "revised"
        back = storage.rename_entry(renamed, e.name)
        storage.delete_entry(back)
        assert storage.list_entries() == []
        assert len(storage.list_trash()) == 1
    print("  Windows long note round trip OK")


def test_word_wrap_hanging_space():
    # A word that ends exactly at the margin must not jump down a line
    # when the space after it is typed: that space hangs, undrawn.
    import types
    W = 10

    def rows(text):
        ti = types.SimpleNamespace(width=W, fragments=[("", text)])
        t = folio.WordWrapProcessor().apply_transformation(ti)
        shown = "".join(f[1] for f in t.fragments)
        return [shown[k:k + W] for k in range(0, len(shown), W)], t

    assert rows("aaaa bbbbb")[0] == ["aaaa bbbbb"]
    assert rows("aaaa bbbbb ")[0] == ["aaaa bbbbb"]      # no jump
    r, t = rows("aaaa bbbbb cc")
    assert r == ["aaaa bbbbb", "cc"]
    # Cursor after the hanging space sits at the start of the next row,
    # and that spot maps back to it.
    assert t.source_to_display(11) == 10 and t.display_to_source(10) == 11
    # A word that does not fit still wraps, padded, as before.
    r, t = rows("aaaa bbbbbb cc")
    assert r == ["aaaa      ", "bbbbbb cc"]
    assert t.display_to_source(7) == 5      # inside the padding
    # Visual-line starts agree with what is drawn.
    starts, _ = folio._word_wrap_boundaries("one two three four five six", W)
    assert starts == [0, 8, 19]
    print("  Word wrap hanging space OK")


if __name__ == "__main__":
    print("Testing data models...")
    test_entry_dataclass()
    test_bib_entry_dataclass()
    print("  \u2713 Data model tests passed\n")

    print("Testing vault storage...")
    test_vault_storage()
    print("  \u2713 Storage tests passed\n")

    print("Testing .bib parsing...")
    test_parse_bib_lightweight()
    test_find_bib_file()
    test_load_bib_entries()
    print("  \u2713 Bib parsing tests passed\n")

    print("Testing fuzzy filter...")
    test_fuzzy_filter()
    test_fuzzy_filter_entries()
    print("  \u2713 Fuzzy filter tests passed\n")

    print("Testing YAML frontmatter parsing...")
    test_parse_yaml_frontmatter()
    print("  \u2713 YAML frontmatter tests passed\n")

    print("Testing reference doc resolution...")
    test_resolve_reference_doc()
    print("  \u2713 Reference doc tests passed\n")

    print("Testing Lua filter generation...")
    test_lua_filter_generation()
    print("  \u2713 Lua filter tests passed\n")

    print("Testing DOCX post-processing...")
    test_postprocess_docx()
    print("  \u2713 DOCX post-processing tests passed\n")

    print("Testing Typst export path...")
    test_author_lastname()
    test_format_export_date()
    test_typst_str()
    test_typst_wrapper()
    test_typst_font_args()
    test_memoized_layout_division()
    test_core_has_no_terminal_ui()
    test_export_note()
    test_editing_commands()
    test_find_and_replace()
    test_conflict_copy()
    test_commits_behind()
    test_service()
    test_templates_accept_every_wrapper_argument()
    test_subtitle_in_docx_filters()
    test_typst_template_exists()
    test_pdf_engine_routing()
    test_resolve_bib_path()
    test_resolve_csl_path()
    test_strip_frontmatter()
    test_initial_pdf_engine()
    test_bundled_bin()
    test_template_selection()
    test_new_templates_exist()
    test_new_templates_expose_conf()
    test_mla_date_keys_off_style()
    test_default_csl_by_style()
    test_explicit_csl_wins_over_default()
    test_bundled_csls_are_the_right_class()
    test_column_widths_fit_the_page()
    test_column_widths_edge_cases()
    test_autofit_rewrites_table_widths()
    test_cell_text_rows()
    test_bib_blocks_survive_unbalanced_parens()
    test_bib_blocks_paren_delimited_entry()
    test_filter_bib_keeps_what_is_cited()
    test_filter_bib_follows_crossref()
    test_filter_bib_gives_up_rather_than_lose_a_source()
    test_narrow_bib_falls_back_when_unhelpful()
    test_cited_keys_extraction()
    test_wrap_bibliography()
    test_wrap_bibliography_leaves_things_alone()
    test_templates_handle_typed_bibliographies()
    test_reference_docs_style_bibliography_entries()
    test_rts_rejection_detected()
    test_rts_flags_are_removable()
    test_cite_timeout_is_larger()
    test_rts_is_bound_before_it_is_read()
    test_typst_writer_disables_native_citations()
    test_turabian_heading_levels()
    test_bundled_fonts_present_and_licensed()
    test_templates_name_the_bundled_face_first()
    test_strip_bib_noise_removes_only_noise()
    test_strip_bib_noise_leaves_unterminated_fields_alone()
    test_bib_value_end_forms()
    test_bib_openers_is_independent_of_block_parsing()
    test_folio_template_untouched_by_new_ones()
    test_line_box_pinned_explicitly()
    test_first_line_indent_matches_reference_docx()
    test_folio_typ_has_no_style_branches()
    print("  \u2713 Typst export tests passed\n")

    print("Testing tool detection...")
    test_detect_tools()
    print("  \u2713 Tool detection tests passed\n")

    print("Testing cross-platform shims...")
    test_env_bin()
    test_env_bin_wins_in_detectors()
    test_config_path()
    test_config_migrates_from_journal()
    test_config_survives_an_unwritable_new_location()
    test_env_accepts_both_spellings()
    test_default_vault()
    test_normalise_pasted()
    test_no_console()
    test_detect_clipboard_shape()
    test_config_path_windows()
    test_normalise_pasted_windows()
    test_no_console_windows()
    test_powershell_paste_command()
    test_safe_entry_name()
    test_create_entry_sanitises()
    test_export_writes_utf8()
    test_no_default_encoding_io()
    print("  \u2713 Cross-platform shim tests passed\n")

    print("Testing list continuation...")
    test_list_continuation()
    print("  \u2713 List continuation tests passed\n")

    print("Testing vault path filtering...")
    test_iter_md_paths()
    print("  \u2713 Vault path filtering tests passed\n")

    print("Testing soft delete...")
    test_soft_delete()
    print("  \u2713 Soft delete tests passed\n")

    print("Testing writable-dir repair...")
    test_ensure_writable()
    print("  \u2713 Writable-dir repair tests passed\n")

    print("Testing printer detection...")
    test_detect_printers()
    print("  \u2713 Printer detection tests passed\n")

    print("Testing markdown lexer...")
    test_markdown_lexer()
    print("  \u2713 Markdown lexer tests passed\n")

    print("Testing clipboard paste retry...")
    test_clipboard_paste_no_clobber()
    print("  \u2713 Clipboard paste tests passed\n")

    print("Testing power command fallback...")
    test_run_power()
    print("  ✓ Power command tests passed\n")

    print("Testing heading extraction...")
    test_extract_headings()
    print("  ✓ Heading extraction tests passed\n")

    print("Testing nmcli parsing...")
    test_nmcli_parse()
    print("  ✓ nmcli parse tests passed\n")

    print("Testing trash round-trip...")
    test_trash_roundtrip()
    print("  ✓ Trash tests passed\n")

    print("Testing foot.ini font size...")
    test_foot_font_size()
    print("  \u2713 foot.ini tests passed\n")

    print("Testing color schemes...")
    test_color_schemes()
    print("  \u2713 Color scheme tests passed\n")

    print("Testing note history...")
    test_note_history_record_and_interval()
    test_note_history_retention()
    test_note_history_renames()
    test_history_failure_never_blocks_save()
    test_vault_storage_without_history_writes_none()
    test_atomic_write_text()
    print("  \u2713 Note history tests passed\n")

    print("Testing Windows paths and unreadable notes...")
    test_win_long_path_strings()
    test_list_entries_survives_unreadable_note()
    test_windows_long_note_round_trip()
    print("  \u2713 Path robustness tests passed\n")

    print("Testing word wrap...")
    test_word_wrap_hanging_space()
    print("  \u2713 Word wrap tests passed\n")

    print("Testing palette ranking...")
    test_palette_rank()
    test_note_and_citation_search_ranking()
    print("  \u2713 Palette tests passed\n")

    print("Testing aspell command line...")
    test_aspell_argv()
    test_spell_check_with_bundled_aspell()
    test_spell_check_without_aspell()
    print("  \u2713 aspell tests passed\n")

    print("=" * 50)
    print("All tests passed!")
    print("=" * 50)


def test_desktop_rules_match_core():
    """desktop/src/gui/rules.ts repeats two core rules the editor needs as
    you type. Run the TypeScript and the Python on the same cases."""
    import json, random, shutil, subprocess
    import pytest
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    rules = Path(__file__).parent / "desktop" / "src" / "gui" / "rules.ts"
    rng = random.Random(7)
    lines = ["- a", "- ", "-", "* [ ] task", "+ [x] ", "  - nested", "1. one",
             "9) nine", "10. ", "  3. x", "---", "-x", "1.x", "text", "", "\t- tab",
             "- [X] done", "12) ", "  ", "-  two spaces", "> q", ">q", "> ", ">",
             "> > deep", "> - item", "> 3) x", "> - ", ">\t- [ ] t", "  > spaced"]
    for _ in range(400):
        lines.append("".join(rng.choice([" ", "\t", "-", "*", "+", "1", "9", ".", ")",
                                         "[", "]", "x", " ", "a"]) for _ in range(rng.randint(0, 9))))
    names = ["Version history", "Save", "2627.h.12.syllabus", "commonplace.barfield.theory",
             "lewis1943abolition", "Insert blank footnote", "essay", "messy"]
    queries = ["ve", "hi", "vh", "ib", "syl", "ess", "1943", "abol", "barfield theory",
               "xyz", "", "sylabus", "s", "e h"]
    script = f"""
import('{rules.as_uri()}').then(m => {{
  const lines = {json.dumps(lines)}, names = {json.dumps(names)}, qs = {json.dumps(queries)};
  const cont = lines.map(l => {{ const c = m.listContinuation(l);
    return c === null ? null : c.exit ? [true, c.keep] : [false, c.prefix]; }});
  const ranks = qs.map(q => names.map(n => m.rank(q, n)));
  console.log(JSON.stringify({{cont, ranks}}));
}});"""
    out = json.loads(subprocess.run([node, "--input-type=module", "-e", script],
                                    capture_output=True, text=True, check=True).stdout)
    want = [None if c is None else list(c) for c in map(folio_core._list_continuation, lines)]
    assert out["cont"] == want
    assert out["ranks"] == [[folio_core._match_rank(q, n) for n in names] for q in queries]


def test_default_vault_keeps_other_settings(tmp_path, monkeypatch):
    """Choosing the first-run vault adds it to the config; it used to
    replace the file, losing anything saved before a vault was chosen."""
    import folio_service
    monkeypatch.setattr(folio_core, "_config_path", lambda: tmp_path / "config.json")
    monkeypatch.setattr(folio_core, "_default_vault", lambda: tmp_path / "Journal")
    monkeypatch.delenv("FOLIO_VAULT", raising=False)
    monkeypatch.delenv("JOURNAL_VAULT", raising=False)
    folio_core._save_config({"pinned": ["a"], "interface": "gui"})
    assert folio_service._default_vault_dir() == tmp_path / "Journal"
    assert folio_core._load_config() == {
        "pinned": ["a"], "interface": "gui", "vault": str(tmp_path / "Journal")}


def test_chicago_citations_from_bib():
    """The desktop's picker: entries parsed with braces, accents and
    abstracts intact, and Chicago notes and bibliography entries."""
    bib = r"""
@book{abel2019,
  title = {Freedom in {{Christ}} in {{Galatians}}: {{A Matter}} of {{Identity}}},
  author = {{\'A}bel, Franti{\v s}ek},
  year = {2019}, publisher = {Mohr Siebeck}, address = {T{\"u}bingen}, edition = {2},
  abstract = {An abstract with an (unbalanced paren, a \$ and an @ sign},
}
@article{wright2015,
  title = {Paul and the Faithfulness of God?},
  author = {Wright, N. T. and Bird, Michael F. and Gorman, Michael J. and Hays, Richard B.},
  date = {2015-03}, journaltitle = {Journal for the Study of Paul},
  volume = {4}, number = {2}, pages = {101--120}, doi = {10.1000/x_y~z},
}
@incollection{agamben2017,
  title = {The Sacred Man}, author = {Agamben, Giorgio},
  editor = {Heller-Roazen, Daniel and Attell, Kevin},
  booktitle = {Homo {{Sacer}}}, publisher = {Stanford University Press},
  address = {Stanford}, year = 2017, pages = {71-74},
}
@book{who2010,
  title = {World Health Report}, author = {{World Health Organization}},
  shorttitle = {Health Report}, year = {2010},
}
"""
    e = {x["key"]: x for x in folio_core.parse_bib_details(bib)}
    assert list(e) == ["abel2019", "wright2015", "agamben2017", "who2010"]
    a = e["abel2019"]
    assert (a["title"], a["year"], a["authors"]) == (
        "Freedom in Christ in Galatians: A Matter of Identity", "2019", "Ábel, František")
    # CMOS 18: no place of publication.
    assert a["note"] == ("František Ábel, *Freedom in Christ in Galatians: A Matter of Identity*, "
                         "2nd ed. (Mohr Siebeck, 2019).")
    assert a["short"] == "Ábel, *Freedom in Christ in Galatians*."
    assert a["bib"] == ("Ábel, František. *Freedom in Christ in Galatians: A Matter of Identity*. "
                        "2nd ed. Mohr Siebeck, 2019.")
    w = e["wright2015"]
    assert w["note"] == ("N. T. Wright et al., “Paul and the Faithfulness of God?” "
                         "*Journal for the Study of Paul* 4, no. 2 (2015): 101–120.")
    assert w["bib"].startswith("Wright, N. T., Michael F. Bird, Michael J. Gorman, and Richard B. Hays. ")
    assert w["bib"].endswith("https://doi.org/10.1000/x_y~z.")
    g = e["agamben2017"]
    assert g["note"] == ("Giorgio Agamben, “The Sacred Man,” in *Homo Sacer*, ed. Daniel Heller-Roazen "
                         "and Kevin Attell (Stanford University Press, 2017), 71–74.")
    assert g["short"] == "Agamben, “The Sacred Man.”"
    assert e["who2010"]["short"] == "World Health Organization, *Health Report*."
    # CMOS 18: three authors in a note is "First et al."; seven or more in
    # a bibliography, the first three and et al.
    three = folio_core.parse_bib_details(
        "@book{t, title={T}, author={A, Ann and B, Bob and C, Cy}, year={2000}}")[0]
    assert three["note"].startswith("Ann A et al., *T*") and three["short"].startswith("A et al.")
    assert three["bib"].startswith("A, Ann, Bob B, and Cy C. *T*.")
    seven = folio_core.parse_bib_details("@book{s, title={T}, author={"
        + " and ".join(f"L{i}, F{i}" for i in range(7)) + "}, year={2000}}")[0]
    assert seven["bib"].startswith("L0, F0, F1 L1, F2 L2, et al. *T*.")


def test_export_font():
    """A chosen export font reaches the PDF and the Word file; the
    default leaves both exactly as before."""
    import zipfile
    families = folio_core.typst_font_families()
    assert "De Gruyter Serif" in families
    with tempfile.TemporaryDirectory() as td:
        ref = folio_core.resolve_reference_doc({})
        out = folio_core._reference_doc_with_font(ref, 'Baskerville & "Co"', td)
        with zipfile.ZipFile(out) as z:
            styles = z.read("word/styles.xml").decode()
            theme = z.read("word/theme/theme1.xml").decode()
            assert "De Gruyter Serif" not in styles and '"Aptos' not in styles + theme
            assert 'w:ascii="Baskerville &amp; &quot;Co&quot;"' in styles
            assert "Consolas" in styles                       # code keeps its font
            assert sorted(z.namelist()) == sorted(zipfile.ZipFile(ref).namelist())
        # A real typst run with the font set: the PDF names it.
        other = next((f for f in ("Georgia", "Times New Roman", "Liberation Serif", "DejaVu Serif")
                      if f in families), None)
        if other and folio_core.detect_typst() and folio_core.detect_pandoc():
            vault = Path(td) / "v"
            vault.mkdir()
            storage = folio_core.VaultStorage(vault)
            entry = storage.create_entry("fonty")
            text = "---\ntitle: Fonty\n---\n\nBody text.\n"
            storage.save_entry(entry, text)
            pdf = asyncio.run(folio_core.export_note(storage, entry, text, "pdf", "typst",
                                                     lambda *a, **k: None, export_font=other))
            assert pdf and other.replace(" ", "").encode() in Path(pdf).read_bytes()


def test_service_note_titles():
    """notes.list with titles: each note's frontmatter title, matched by
    search; a note without one has an empty title."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        vault = td / "vault"
        vault.mkdir()
        (vault / "2627.h.12.essay.md").write_text("---\ntitle: \"The Abolition of Man\"\nauthor: A\n---\n\nText\n")
        (vault / "plain.md").write_text("No frontmatter here.\n")
        svc = _ServiceClient(td, vault)
        try:
            notes = {n["name"]: n for n in svc.ok("notes.list", titles=True)}
            assert notes["2627.h.12.essay"]["title"] == "The Abolition of Man"
            assert notes["plain"]["title"] == ""
            assert [n["name"] for n in svc.ok("notes.list", query="abolition", titles=True)] == ["2627.h.12.essay"]
            assert "title" not in svc.ok("notes.list")[0]
            assert svc.call("config.set", key="sidebar_label", value="heading")["error"]["code"] == -32003
            for level in ("minimal", "mixed", "maximal"):
                svc.ok("config.set", key="markdown_level", value=level)
                assert svc.ok("config.get")["markdown_level"] == level
            for shown in ([], ["headings", "boxes"], ["lists", "text", "links", "footnotes", "comments"]):
                svc.ok("config.set", key="markdown_shown", value=shown)
                assert svc.ok("config.get")["markdown_shown"] == shown
            for key, bad in (("markdown_level", "medium"), ("markdown_level", True),
                             ("markdown_shown", ["body"]), ("markdown_shown", "headings")):
                assert svc.call("config.set", key=key, value=bad)["error"]["code"] == -32003
            svc.ok("config.set", key="hide_marks", value=["footnotes", "comments"])
            assert svc.ok("config.get")["hide_marks"] == ["footnotes", "comments"]
            svc.ok("config.set", key="hide_marks", value=["links"])
            assert svc.ok("config.get")["hide_marks"] == ["links"]
            svc.ok("config.set", key="hide_links", value=True)
            assert svc.ok("config.get")["hide_links"] is True
            assert svc.call("config.set", key="hide_links", value="yes")["error"]["code"] == -32003
            svc.ok("config.set", key="hide_marks", value=[])
            assert svc.ok("config.get")["hide_marks"] == []
            for bad in (["tables"], True, "body"):
                assert svc.call("config.set", key="hide_marks", value=bad)["error"]["code"] == -32003
        finally:
            svc.close()


def test_citation_insertion_and_details_cache():
    """The pieces the deck's and desktop's citation pickers share."""
    from folio_core import citation_text, in_inline_note, load_bib_details, NoteTitles
    d = {"note": "Full note.", "short": "Short.", "bib": "Entry."}
    assert citation_text("key", "k", d, "", 0) == "@k"
    assert citation_text("note", "k", None, "", 0) == "@k"       # details not read yet
    assert citation_text("note", "k", d, "Text ", 5) == "^[Full note.]"
    assert citation_text("short", "k", d, "x ^[See ", 8) == "Short."  # already in a note
    assert citation_text("bib", "k", d, "", 0) == "Entry."
    assert in_inline_note("a ^[b [c] d", 11) and not in_inline_note("a ^[b] c", 8)
    assert not in_inline_note("^[a\n\nb", 6)

    with _as_home() as td:
        td = Path(td)
        bib = td / "lib.bib"
        bib.write_text("@book{a1, title={Alpha}, author={Ábel, F}, year={2001}, publisher={P}}\n",
                       encoding="utf-8")
        first = load_bib_details(bib)
        assert first[0]["title"] == "Alpha"
        cache = folio_core._bib_details_cache_path()
        assert cache.is_file() and str(cache).startswith(str(td))
        # Read back from the cache, not parsed again.
        orig = folio_core.parse_bib_details
        folio_core.parse_bib_details = lambda t: (_ for _ in ()).throw(AssertionError("parsed"))
        try:
            assert load_bib_details(bib) == first
        finally:
            folio_core.parse_bib_details = orig
        # A changed file is parsed again.
        bib.write_text("@book{b2, title={Beta}, year={2002}}\n", encoding="utf-8")
        os.utime(bib, ns=(1, 1))
        assert [e["key"] for e in load_bib_details(bib)] == ["b2"]

        v = td / "v"
        v.mkdir()
        (v / "one.md").write_text("---\ntitle: 'Of Other Things'\n---\nx\n", encoding="utf-8")
        (v / "two.md").write_text("plain\n", encoding="utf-8")
        storage = folio_core.VaultStorage(v)
        entries = storage.list_entries()
        t = NoteTitles()
        assert {e.name: t.get(e) for e in entries} == {"one": "Of Other Things", "two": ""}
        assert [e.name for e in t.filter(entries, "other")] == ["one"]
        assert [e.name for e in t.filter(entries, "two")] == ["two"]


def test_frontmatter_key_removal_and_bundled_csl():
    t = "---\ntitle: X\nbibliography: refs.bib\ncsl: apa.csl\n---\nbody\n"
    assert folio_core.set_frontmatter_fields(t, {"bibliography": None}) == "---\ntitle: X\ncsl: apa.csl\n---\nbody\n"
    assert folio_core.set_frontmatter_fields(t, {"bibliography": None, "csl": "mla.csl"}) == \
        "---\ntitle: X\ncsl: mla.csl\n---\nbody\n"
    assert folio_core.set_frontmatter_fields("body\n", {"bibliography": None}) == "body\n"
    # Every bundled style is present, and a note finds one by file name
    # wherever its vault is.
    assert [f for f, _ in folio_core.bundled_csls()] == [f for f, _ in folio_core.BUNDLED_CSLS]
    for f, _ in folio_core.BUNDLED_CSLS:
        assert folio_core._resolve_csl_path({"csl": f}, Path("/nonexistent")) == folio_core._CSL_DIR / f


def test_empty_cover_and_first_page_numbers():
    # A Chicago note with nothing for a cover page gets none, in the PDF
    # template and in the Word filter; and only a real cover page leaves
    # the first page unnumbered.
    src = (_TEMPLATES_DIR / "turabian.typ").read_text(encoding="utf-8")
    assert "if has-title-page {" in src
    lua = folio_core._lua_coverpage_filter({"style": "chicago"})
    assert "local page_break_inserted = not has_cover" in lua
    mla = folio_core._lua_header_filter({"style": "mla", "spacing": "single"})
    assert 'w:line="240"' in mla and 'w:line="480"' not in mla.split("function Pandoc")[1]


def test_endnotes_only_for_chicago():
    # notes: endnotes reaches the Chicago template, and only it: the other
    # templates take no notes argument and would refuse one.
    chi = {"style": "chicago", "notes": "endnotes"}
    assert 'notes: "endnotes"' in folio_core._typst_wrapper(chi, "body.typ")
    for y in ({"style": "mla", "notes": "endnotes"}, {"notes": "endnotes"},
              {"style": "chicago"}, {"style": "chicago", "notes": "footnotes"}):
        assert "notes:" not in folio_core._typst_wrapper(y, "body.typ"), y
    src = (_TEMPLATES_DIR / "turabian.typ").read_text(encoding="utf-8")
    assert 'notes: "footnotes"' in src and "notes-section()" in src
    # The Word filter runs after citeproc and places Notes before the
    # bibliography, typed or generated.
    assert "Note = function" in folio_core._LUA_ENDNOTES
    assert 'block.identifier == "refs"' in folio_core._LUA_ENDNOTES


def test_service_note_names_use_slashes(monkeypatch, tmp_path):
    """The desktop sidebar groups notes into folders by "/", and renaming
    treats "/" as a folder under the notes directory. On Windows names
    are built with "\\", so the service must hand them over with "/":
    Grant's sidebar listed "Lectures\\Cap 6 ..." ungrouped. Pins keep the
    platform's own form, as they are saved."""
    import folio_core
    import folio_service as fs
    monkeypatch.setattr(fs.os, "sep", "\\")
    e = folio_core.Entry(path=tmp_path / "Lectures" / "Cap 6.md",
                name="CAP Course\\Lectures\\Cap 6", modified=0.0)
    out = fs.Service._note_json(e, {"CAP Course\\Lectures\\Cap 6"})
    assert out["name"] == "CAP Course/Lectures/Cap 6"
    assert out["pinned"] is True
    assert fs._slashed("Essay") == "Essay"
    monkeypatch.setattr(fs.os, "sep", "/")
    assert fs._slashed("a\\b") == "a\\b"   # a backslash in a Mac file name stays


def test_find_tables():
    text = ("Intro | not a table\n\n"
            "| Author | Work | Year |\n"
            "| :-- | :-: | --: |\n"
            "| Lewis | *Abolition* | 1943 |\n"
            "| Barfield | Saving \\| Appearances | 1957 |\n"
            "\nAfter.\n"
            "```\n| a | b |\n| - | - |\n```\n"
            "a | b\n--- | ---\n1 | 2\n")
    tables = folio._find_tables(text)
    assert [(t["first"], t["last"]) for t in tables] == [(2, 5), (12, 14)]
    t = tables[0]
    assert t["aligns"] == ["l", "c", "r"]
    assert t["widths"] == [8, 21, 4]
    # A lone rule under a line with a pipe is not a table.
    assert folio._find_tables("a | b\n---\n") == []


def test_table_row_fragments_fit_and_align():
    text = ("| Name | Note |\n| --- | --: |\n| Lewis | A very long note here |\n")
    t = folio._find_tables(text)[0]
    lines = text.split("\n")
    def draw(r, width):
        frags, s2d, d2s = folio._table_row_fragments(
            lines[r], [("", lines[r])], t, r, width)
        return "".join(x[1] for x in frags), s2d
    assert draw(0, 80)[0] == "Name  │                  Note"
    assert draw(1, 80)[0] == "──────┼──────────────────────"
    body, s2d = draw(2, 80)
    assert body == "Lewis │ A very long note here"
    assert s2d(lines[2].index("Lewis")) == 0
    # Too narrow: the widest column gives way and ends in an ellipsis.
    narrow, _ = draw(2, 20)
    assert len(narrow) <= 20 and narrow.endswith("…")
    assert narrow.startswith("Lewis │ ")


def test_line_width_from_old_editor_width(monkeypatch):
    """The deck's old Editor width (columns) maps onto the desktop's
    line width without moving anything; the new setting wins."""
    from folio import _line_width_from, LINE_WIDTH_COLUMNS
    monkeypatch.delenv("FOLIO_HOST", raising=False)
    assert _line_width_from({}) == "full"                       # a deck as it was
    assert _line_width_from({"editor_width": 0}) == "full"
    assert _line_width_from({"editor_width": 60}) == "narrow"
    assert _line_width_from({"editor_width": 90}) == "medium"
    assert _line_width_from({"editor_width": 120}) == "wide"
    assert _line_width_from({"editor_width": "x"}) == "full"
    assert _line_width_from({"line_width": "wide", "editor_width": 60}) == "wide"
    assert LINE_WIDTH_COLUMNS["medium"] == 90 and LINE_WIDTH_COLUMNS["full"] == 0
    monkeypatch.setenv("FOLIO_HOST", "desktop")
    assert _line_width_from({}) == "medium"                     # as the desktop's window


def test_paragraph_after_block_quote_is_flush_left():
    typ = ("Intro.\n\n#quote(block: true)[\nQuoted text.\n]\n\nCarries on\nover two lines.\n\n"
           "Next paragraph.\n\n#quote(block: true)[\nQ.\n]\n\n= Heading\n")
    out = folio_core._flush_after_quotes(typ)
    assert "#par(first-line-indent: 0pt)[Carries on\nover two lines.]" in out
    assert "\nNext paragraph.\n" in out          # only the one right after
    assert "#par(first-line-indent: 0pt)[= Heading" not in out
    xml = ('<w:p><w:pPr><w:pStyle w:val="BlockText" /></w:pPr></w:p>'
           '<w:p><w:pPr><w:pStyle w:val="FirstParagraph" /></w:pPr></w:p>'
           '<w:p><w:pPr><w:pStyle w:val="BodyText" /></w:pPr></w:p>')
    out = folio_core._flush_after_block_text(xml)
    assert out.count('<w:ind w:firstLine="0"/>') == 1
    assert out.index('<w:ind w:firstLine="0"/>') < out.index('BodyText')


def test_renumber_edits_matches_the_desktop():
    from folio import renumber_edits

    def apply(txt, touched):
        L = txt.split("\n")
        for j, a, b, t in renumber_edits(L, touched):
            L[j] = L[j][:a] + t + L[j][b:]
        return "\n".join(L)
    cases = [
        ("1. a\n3. b\n4. c", [1], "1. a\n2. b\n3. c"),
        ("1. a\n2. new\n2. b\n3. c", [1], "1. a\n2. new\n3. b\n4. c"),
        ("5. a\n9. b", [1], "5. a\n6. b"),
        ("1. a\n   1. x\n   3. y\n2. b", [2], "1. a\n   1. x\n   2. y\n2. b"),
        ("1. a\n\n3. b", [2], "1. a\n\n2. b"),
        ("1. a\npara\n\n1. b", [3], "1. a\npara\n\n1. b"),
        ("1) a\n1. b\n5) c", [2], "1) a\n1. b\n5) c"),
        ("1. a\n2. b\n10. c", [2], "1. a\n2. b\n3. c"),
    ]
    for txt, touched, want in cases:
        assert apply(txt, touched) == want, (txt, apply(txt, touched))


def test_reference_footnotes_and_comments():
    from folio_core import insert_comment, insert_footnote
    t, c = insert_footnote("Hello world.", 5)
    assert (t, c) == ("Hello^[] world.", 7)
    t, c = insert_footnote("Hello world.", 5, "reference")
    assert t == "Hello[^1] world.\n\n[^1]: " and c == len(t)
    t, c = insert_footnote("A[^1] b.\n\n[^1]: One.\n", 8, "reference")
    assert t == "A[^1] b.[^2]\n\n[^1]: One.\n[^2]: " and c == len(t)
    t, c = insert_comment("ab", 1)
    assert t == "a<!---  --->b" and t[c - 1:c + 1] == "  "


def test_word_counts_split_body_and_footnotes():
    # The status bar's body / footnotes / total: frontmatter and comments
    # count as nothing, an inline note's words (brackets and all) and a
    # [^label]: definition's (with its indented continuation) as notes,
    # and a [^label] reference as nothing.
    text = ("---\ntitle: T\n---\n\n"
            "One two three.^[Note one [nested] here.] Four five "
            "<!--- not counted at all ---> six.[^a]\n\nSeven.\n\n"
            "[^a]: Def words here\n    and a continuation.\n")
    assert folio_core._word_counts(text) == (7, 10)
    assert folio_core._word_counts("Just body words.") == (3, 0)
    # An escaped ^[ is text, not a note.
    assert folio_core._word_counts("A \\^[not a note] b") == (5, 0)


def test_image_data_url_stays_inside_the_vault(tmp_path):
    # The desktop editor draws a note's images through the core: beside
    # the note or found by name in the vault, never a file outside it.
    vault = tmp_path / "vault"; (vault / "sub").mkdir(parents=True)
    (vault / "sub" / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
    (tmp_path / "secret.png").write_bytes(b"\x89PNG\r\n\x1a\nnope")
    url = folio_core.image_data_url("pic.png", vault / "sub", vault)
    assert url and url.startswith("data:image/png;base64,")
    assert folio_core.image_data_url("pic.png", vault, vault)          # found by name
    assert folio_core.image_data_url("../secret.png", vault, vault) is None
    assert folio_core.image_data_url("missing.png", vault, vault) is None
