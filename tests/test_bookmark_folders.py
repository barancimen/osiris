"""The folders bookmarks are filed in: read from a bookmark export, kept in the manifest, and written
into the front matter of documents, new ones and those already stored."""

import argparse
import json
import re
import sys
from pathlib import Path

import pytest

import extract_urls
from osiris import bookmarks
from osiris.__main__ import cmd_bookmark_folders
from osiris.route import doc_id, route
from osiris.store import Store, parse_doc

# As Chrome writes it (bookmark_html_writer.cc): the bookmarks bar is a folder, and what is directly
# in Other bookmarks and Mobile bookmarks follows it with no folder of its own.
EXPORT = "\r\n".join([
    "<!DOCTYPE NETSCAPE-Bookmark-file-1>",
    "<!-- This is an automatically generated file.", "     It will be read and overwritten.", "     DO NOT EDIT! -->",
    '<META HTTP-EQUIV="Content-Type" CONTENT="text/html; charset=UTF-8">',
    "<TITLE>Bookmarks</TITLE>", "<H1>Bookmarks</H1>", "<DL><p>",
    '    <DT><H3 ADD_DATE="1" LAST_MODIFIED="2" PERSONAL_TOOLBAR_FOLDER="true">Bookmarks bar</H3>', "    <DL><p>",
    '        <DT><A HREF="https://example.com/top" ADD_DATE="1" ICON="data:image/png;base64,AAAA">On the bar</A>',
    '        <DT><H3 ADD_DATE="1" LAST_MODIFIED="2">Papers &amp; notes</H3>', "        <DL><p>",
    '            <DT><A HREF="https://example.com/paper?a=1&amp;b=2" ADD_DATE="1">A paper</A>',
    '            <DT><H3 ADD_DATE="1" LAST_MODIFIED="2">AI/ML: 2026</H3>', "            <DL><p>",
    '                <DT><A HREF="https://example.com/deep" ADD_DATE="1">Deep</A>',
    "            </DL><p>",
    '            <DT><A HREF="https://example.com/after" ADD_DATE="1">After the subfolder</A>',
    "        </DL><p>",
    '        <DT><H3 ADD_DATE="1" LAST_MODIFIED="2">Empty</H3>', "        <DL><p>", "        </DL><p>",
    "    </DL><p>",
    '    <DT><A HREF="https://example.com/other" ADD_DATE="1">Directly in Other bookmarks</A>',
    '    <DT><H3 ADD_DATE="1" LAST_MODIFIED="2">Okunacaklar</H3>', "    <DL><p>",
    '        <DT><A HREF="https://example.com/paper?a=1&amp;b=2&amp;utm_source=x" ADD_DATE="1">The paper again</A>',
    '        <DT><A HREF="chrome://settings" ADD_DATE="1">Settings</A>',
    "    </DL><p>",
    "</DL><p>", ""])
BAR, PAPERS, DEEP, READING = ("Bookmarks bar", "Bookmarks bar / Papers & notes", "Bookmarks bar / Papers & notes / AI/ML: 2026",
                              "Okunacaklar")
TEXT = "A paragraph of the page, long enough to be worth keeping.\n\n---\n\nAnother one, after a rule.   \n" * 5
# isis leaves a document's front matter out of its passages only if every line of it looks like YAML
# (YAML_LINE in isis/engine/chunker.py). A line that doesn't would make it index the front matter as text.
ISIS_YAML_LINE = re.compile(r"^(\s|#|-\s|[\w.-]+(?: [\w.-]+){0,3}:(\s|$))")


def test_each_link_has_the_folders_it_is_in():
    assert bookmarks.links(EXPORT) == [
        ("https://example.com/top", ("Bookmarks bar",)),
        ("https://example.com/paper?a=1&b=2", ("Bookmarks bar", "Papers & notes")),
        ("https://example.com/deep", ("Bookmarks bar", "Papers & notes", "AI/ML: 2026")),
        ("https://example.com/after", ("Bookmarks bar", "Papers & notes")),
        ("https://example.com/other", ()),
        ("https://example.com/paper?a=1&b=2&utm_source=x", ("Okunacaklar",)),
        ("chrome://settings", ("Okunacaklar",)),
    ]
    # the links themselves are found as they were before folders were read
    assert [u for u, _ in bookmarks.links(EXPORT)] == [bookmarks.unescape_attr(u) for u in re.findall(r'HREF="([^"]*)"', EXPORT)]


def test_a_damaged_export_still_gives_its_links():
    text = '</DL><A HREF="https://a.example/">a</A><h3>One\n  &lt;two&gt;</h3><dl><A HREF="https://b.example/">b</A>'
    assert bookmarks.links(text) == [("https://a.example/", ()), ("https://b.example/", ("One <two>",))]


def collect(tmp_path: Path, monkeypatch) -> tuple[list[str], list[tuple[str, str]]]:
    (tmp_path / "in").mkdir(exist_ok=True)
    (tmp_path / "in" / "bookmarks_1_2_26.html").write_text(EXPORT, encoding="utf-8", newline="")
    out, folders = tmp_path / "urls.txt", tmp_path / "folders.jsonl"
    monkeypatch.setattr(sys, "argv", ["extract_urls.py", "--input-dir", str(tmp_path / "in"), "--output", str(out),
                                      "--folders-out", str(folders)])
    extract_urls.main()
    return out.read_text().splitlines(), bookmarks.read_list(folders)


def test_the_url_list_comes_with_each_bookmarks_folders(tmp_path: Path, monkeypatch):
    urls, filed = collect(tmp_path, monkeypatch)
    paper = "https://example.com/paper?a=1&b=2"
    assert urls == ["https://example.com/top", paper, "https://example.com/deep", "https://example.com/after",
                    "https://example.com/other"]
    # every bookmark that is a page and in a folder, however its link is spelled
    assert filed == [("https://example.com/top", BAR), (paper, PAPERS), ("https://example.com/deep", DEEP),
                     ("https://example.com/after", PAPERS), (paper + "&utm_source=x", READING)]


def saved(store: Store, url: str, body: str = TEXT) -> Path:
    """A document as a lane saves it."""
    r = route(url)
    store.add([r])
    store.record(r.doc_key, "ok", chars=store.write_doc(r.doc_key, {"url": url, "source": "html", "title": "A: page"}, body))
    store.commit()
    return store.md_path(doc_id(r.doc_key))


def front_matter(path: Path) -> list[str]:
    raw = path.read_text(encoding="utf-8")
    return raw[4:raw.index("\n---\n")].splitlines()


def test_stored_documents_get_their_folders_and_nothing_else_changes(tmp_path: Path, monkeypatch):
    _, filed = collect(tmp_path, monkeypatch)
    store = Store(tmp_path / "data")
    paper, top, other = (saved(store, f"https://example.com/{page}") for page in ("paper?a=1&b=2", "top", "other"))
    before = {path: path.read_bytes() for path in (paper, top, other)}

    assert bookmarks.record(store, filed) == (4, 5)
    assert bookmarks.write_into_documents(store) == (2, 2)
    line = 'bookmark_folders: ["Bookmarks bar / Papers & notes", "Okunacaklar"]'  # of both spellings of the link
    assert front_matter(paper)[-1] == line and front_matter(top)[-1] == 'bookmark_folders: ["Bookmarks bar"]'
    assert paper.read_bytes() == before[paper].replace(b"\n---\n", f"\n{line}\n---\n".encode(), 1)  # one line more, that's all
    assert other.read_bytes() == before[other]
    meta, body = parse_doc(paper.read_text(encoding="utf-8"))
    assert meta["bookmark_folders"] == [PAPERS, READING] and meta["title"] == "A: page"
    assert body == parse_doc(before[paper].decode())[1]
    assert all(ISIS_YAML_LINE.match(ln) for path in (paper, top) for ln in front_matter(path))

    files = {path: (path.stat().st_ino, path.stat().st_mtime_ns) for path in before}
    assert bookmarks.record(store, filed) == (4, 0)
    assert bookmarks.write_into_documents(store) == (2, 0)  # a second time, no file is written
    assert {path: (path.stat().st_ino, path.stat().st_mtime_ns) for path in before} == files

    # a later export has the page in one more folder
    assert bookmarks.update(store, [("https://example.com/top", "Mobile / Later")]).endswith(", 1 of them added or changed just now.")
    assert front_matter(top)[-1] == 'bookmark_folders: ["Bookmarks bar", "Mobile / Later"]'
    assert top.read_bytes().endswith(before[top].split(b"\n---\n", 1)[1])
    store.close()


def test_documents_saved_later_have_their_folders_from_the_start(tmp_path: Path, monkeypatch):
    _, filed = collect(tmp_path, monkeypatch)
    store = Store(tmp_path / "data")
    bookmarks.record(store, filed)  # the links aren't in the manifest yet
    deep = saved(store, "https://example.com/deep")
    assert front_matter(deep)[-1] == f"bookmark_folders: {json.dumps([DEEP])}"
    plain = saved(store, "https://example.com/elsewhere")
    assert not any(ln.startswith("bookmark_folders") for ln in front_matter(plain))
    saved(store, "https://example.com/deep", "Fetched again, with other text. " * 20)  # as a refetch, OCR or a fix writes it
    assert front_matter(deep)[-1] == f"bookmark_folders: {json.dumps([DEEP])}"
    assert bookmarks.write_into_documents(store) == (1, 0)
    store.close()


def test_links_pointed_at_a_document_after_it_was_written_bring_their_folders(tmp_path: Path):
    store = Store(tmp_path / "data")
    url = "https://example.com/thread"
    old = saved(store, url)
    bookmarks.record(store, [(url, "Forums")])
    store.write_doc("thread:1", {"url": url, "source": "forum"}, TEXT)  # as a lane taking over a page the generic lane saved
    store.adopt("thread:1", "hackernews", [route(url).url])
    assert not old.exists()
    assert front_matter(store.md_path(doc_id("thread:1")))[-1] == 'bookmark_folders: ["Forums"]'
    store.close()


def test_a_link_the_manifest_keyed_under_older_rules_still_gets_its_folders(tmp_path: Path):
    store = Store(tmp_path / "data")
    url = "https://example.com/slides"
    path = saved(store, url)
    store.db.execute("UPDATE urls SET dedup_key = 'https://example.com/slides#/1' WHERE url = ?", (route(url).url,))
    store.commit()
    assert bookmarks.record(store, [(url, "Talks")]) == (1, 2)  # one link, under the key it gets now and the one it has
    assert bookmarks.write_into_documents(store) == (1, 1)
    assert front_matter(path)[-1] == 'bookmark_folders: ["Talks"]'
    saved(store, url, "Fetched again. " * 30)
    assert front_matter(path)[-1] == 'bookmark_folders: ["Talks"]'
    store.close()


def test_a_file_with_no_front_matter_is_left_alone(tmp_path: Path):
    store = Store(tmp_path / "data")
    path = store.md_path("0123456789abcdef")
    path.parent.mkdir(parents=True)
    for raw in (b"Just text.\n\n---\n\nMore.\n", b"---\n\nA rule first, then text.\n\n---\n\nMore.\n", b"---\n---\n\nText.\n"):
        path.write_bytes(raw)
        assert store.write_folders_line("0123456789abcdef", ["Folder"]) is False and path.read_bytes() == raw
    assert store.write_folders_line("fedcba9876543210", ["Folder"]) is False  # no such file
    store.close()


def test_the_command_reads_exports_or_the_folders_set_on_the_page(tmp_path: Path, capsys):
    out, backups = tmp_path / "data", tmp_path / "backups"
    backups.mkdir()
    (backups / "bookmarks_1_2_26.html").write_text(EXPORT, encoding="utf-8", newline="")
    store = Store(out)
    top = saved(store, "https://example.com/top")
    store.close()

    cmd_bookmark_folders(argparse.Namespace(paths=[str(backups)], out=str(out)))
    assert capsys.readouterr().out == ("Read the bookmark folders of 4 links. 1 saved document has bookmark folders, "
                                       "1 of them added or changed just now.\n")
    assert front_matter(top)[-1] == 'bookmark_folders: ["Bookmarks bar"]'

    (out / "ui.json").write_text(json.dumps({"backups": [str(backups)]}))
    cmd_bookmark_folders(argparse.Namespace(paths=[], out=str(out)))
    assert capsys.readouterr().out.endswith("bookmark folders, 0 of them added or changed just now.\n")
    (out / "ui.json").write_text("{}")
    with pytest.raises(SystemExit, match="no tab backup folders are set"):
        cmd_bookmark_folders(argparse.Namespace(paths=[], out=str(out)))
    with pytest.raises(SystemExit, match="no bookmarks_"):
        cmd_bookmark_folders(argparse.Namespace(paths=[str(out)], out=str(out)))
