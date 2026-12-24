"""`osiris clean` on a small archive: what changes, what mustn't, and that review decisions survive."""

import json
from pathlib import Path

import pytest

from osiris import bookmarks, cleanup, review
from osiris.route import doc_id, route
from osiris.store import Store

WINDOWS = ("It’s a “test” – really, don’t worry. We’re sure that’s fine, isn’t it? You’ll see… "
           "they’ve said so, and we’d agree.\n") * 4  # English typed on Windows: cp1252, not UTF-8


def old_doc(store: Store, url: str, meta: dict, body: str) -> str:
    """A document as an earlier version stored it, before any cleaning."""
    r = route(url)
    body = body.strip()
    store.add([r])
    did = doc_id(r.doc_key)
    path = store.md_path(did)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["---", f"id: {json.dumps(did)}", f"url: {json.dumps(url)}"]
    lines += [f"{k}: {json.dumps(v, ensure_ascii=False)}" for k, v in meta.items()]
    lines += ['fetched_at: "2026-01-02T03:04:05Z"', "---"]
    path.write_text("\n".join(lines) + "\n\n" + body + "\n", encoding="utf-8")
    store.record(r.doc_key, "ok", None, chars=len(body))
    store.commit()
    return did


@pytest.fixture
def archive(tmp_path: Path):
    out = tmp_path / "data"
    store = Store(out)
    original = tmp_path / "notes.txt"
    original.write_bytes(WINDOWS.encode("cp1252"))
    docs = {
        "pdf": old_doc(store, "https://example.com/paper.pdf", {"source": "pdf", "title": "Eﬃcient retrieval"},
                       "Infor-\nmation retrieval. " * 5 + "We study information and its retrieval at length here."),
        "web": old_doc(store, "https://example.com/page", {"source": "html", "title": "A page"},
                       "Some infor­mation on a web page, written at length so it isn't thin. " * 4),
        "plain": old_doc(store, "https://example.com/plain", {"source": "html", "title": "Nothing to do"},
                         "Ordinary text with nothing to repair in it, long enough to count as a document. " * 4),
        "text": old_doc(store, original.as_uri(), {"source": "file:text", "title": "notes.txt"},
                        WINDOWS.encode("cp1252").decode("utf-8", errors="replace").strip()),
    }
    review.scan(store, out)
    db = review.connect(out)
    review.decide(db, [docs["pdf"]], "bad")
    review.decide(db, [docs["web"]], "fine")
    review.write_exclude(db, store)
    db.close()
    yield store, out, docs
    store.close()


def body(store: Store, did: str) -> str:
    return store.read_doc(did)[1]


def head(store: Store, did: str) -> list[str]:
    return [line for line in store.md_path(did).read_text(encoding="utf-8").split("\n---\n")[0].splitlines()
            if not line.startswith("title:")]


def decisions(out: Path) -> dict:
    db = review.connect(out)
    try:
        return dict(db.execute("SELECT doc_id, decision FROM decisions"))
    finally:
        db.close()


def test_clean(archive):
    store, out, docs = archive
    plain_mtime = store.md_path(docs["plain"]).stat().st_mtime_ns
    heads = {k: head(store, d) for k, d in docs.items()}
    exclude = (out / "review-exclude.txt").read_text()

    totals = cleanup.clean_archive(store)

    assert totals.changed == 3
    assert body(store, docs["pdf"]).startswith("Information\nretrieval. Information")
    assert store.read_doc(docs["pdf"])[0]["title"] == "Efficient retrieval"
    assert "information on a web page" in body(store, docs["web"])
    assert body(store, docs["text"]) == WINDOWS.strip()  # read again from the original, as cp1252
    assert store.md_path(docs["plain"]).stat().st_mtime_ns == plain_mtime  # untouched files aren't rewritten
    assert {k: head(store, d) for k, d in docs.items()} == heads  # fetched_at and the rest as they were
    chars = dict(store.db.execute("SELECT doc_id, chars FROM urls"))
    assert all(chars[d] == len(body(store, d)) for d in docs.values())

    # review decisions hold for the repaired text, through the next garbage check and into export
    assert decisions(out) == {docs["pdf"]: "bad", docs["web"]: "fine"}
    result = review.scan(store, out)
    assert result["text_changed"] == 0 and result["scored"] == 0
    assert decisions(out) == {docs["pdf"]: "bad", docs["web"]: "fine"}
    assert (out / "review-exclude.txt").read_text() == exclude
    assert review.excluded(out)[docs["pdf"]] == review.text_hash(body(store, docs["pdf"]))

    report = (out / cleanup.REPORT_FILE).read_text(encoding="utf-8")
    assert "join: same document" in report and "text re-read with its encoding detected" in report

    assert cleanup.clean_archive(store).changed == 0  # cleaning twice changes nothing


def test_dry_run_changes_nothing(archive):
    store, out, docs = archive
    files = {d: store.md_path(d).read_bytes() for d in docs.values()}
    totals = cleanup.clean_archive(store, dry_run=True)
    assert totals.changed == 3
    assert {d: store.md_path(d).read_bytes() for d in docs.values()} == files
    assert "join: same document" in (out / cleanup.REPORT_FILE).read_text(encoding="utf-8")


def test_undo(archive):
    store, out, docs = archive
    files = {d: store.md_path(d).read_bytes() for d in docs.values()}
    cleanup.clean_archive(store)
    restored, skipped = cleanup.undo(store)
    assert (restored, skipped) == (3, 0)
    assert {d: store.md_path(d).read_bytes() for d in docs.values()} == files
    assert decisions(out) == {docs["pdf"]: "bad", docs["web"]: "fine"}
    result = review.scan(store, out)
    assert result["text_changed"] == 0
    assert decisions(out) == {docs["pdf"]: "bad", docs["web"]: "fine"}


def test_undo_still_works_once_documents_have_their_bookmark_folders(archive):
    store, out, docs = archive
    pdf, web = store.md_path(docs["pdf"]), store.md_path(docs["web"])
    files = {d: store.md_path(d).read_bytes() for d in docs.values()}
    bookmarks.update(store, [("https://example.com/paper.pdf", "Papers")])  # before cleaning
    cleanup.clean_archive(store)
    bookmarks.update(store, [("https://example.com/page", "Reading / Later")])  # and after it
    for path, line in ((pdf, b'\nbookmark_folders: ["Papers"]\n---\n'), (web, b'\nbookmark_folders: ["Reading / Later"]\n---\n')):
        assert line in path.read_bytes()
    assert cleanup.clean_archive(store).changed == 0
    assert cleanup.undo(store) == (3, 0)
    for path, line in ((pdf, b'\nbookmark_folders: ["Papers"]\n---\n'), (web, b'\nbookmark_folders: ["Reading / Later"]\n---\n')):
        assert path.read_bytes() == files[path.stem].replace(b"\n---\n", line, 1)  # the original, with its folders
    assert store.md_path(docs["text"]).read_bytes() == files[docs["text"]]
    assert review.scan(store, out)["text_changed"] == 0  # the files changed and their text didn't
    assert decisions(out) == {docs["pdf"]: "bad", docs["web"]: "fine"}


def test_undo_leaves_newer_text_alone(archive):
    store, out, docs = archive
    cleanup.clean_archive(store)
    path = store.md_path(docs["web"])
    path.write_text(path.read_text(encoding="utf-8") + "fetched again\n", encoding="utf-8")
    assert cleanup.undo(store) == (2, 1)
    assert path.read_text(encoding="utf-8").endswith("fetched again\n")


def test_interrupted_bookkeeping_is_finished(archive):
    store, out, docs = archive
    did = docs["pdf"]
    before = body(store, did)
    cleanup.clean_archive(store)
    # as if the run stopped right after replacing the file
    store.db.execute("UPDATE urls SET chars = ? WHERE doc_id = ?", (len(before), did))
    store.commit()
    db = review.connect(out)
    db.execute("UPDATE decisions SET hash = ? WHERE doc_id = ?", (review.text_hash(before), did))
    db.commit()
    db.close()
    totals = cleanup.clean_archive(store)
    assert totals.changed == 0 and totals.finished == 1
    assert dict(store.db.execute("SELECT doc_id, chars FROM urls"))[did] == len(body(store, did))
    assert review.scan(store, out)["text_changed"] == 0
    assert decisions(out)[did] == "bad"


@pytest.mark.parametrize("mark", ["\u2028", "\u2029", "\x85"])
def test_a_line_break_character_in_a_title_stops_nothing(tmp_path: Path, mark: str):
    """A header line ends only at a line feed: str.splitlines breaks at these too, which cut the title in two."""
    title = f"One{mark}Eﬃcient"
    store = Store(tmp_path / "data")
    did = old_doc(store, "https://example.com/a", {"source": "html", "title": title},
                  "Ordinary text with nothing to repair in it, long enough to count as a document. " * 4)
    assert store.read_doc(did)[0]["title"] == title
    review.scan(store, store.out)
    cleanup.clean_archive(store)
    meta, _ = store.read_doc(did)
    assert "Efficient" in meta["title"] and meta["fetched_at"] == "2026-01-02T03:04:05Z"
    store.write_doc("https://example.com/a", {"url": "https://example.com/a", "title": title}, "text " * 100)
    assert store.read_doc(did)[0]["url"] == "https://example.com/a"
    store.close()
