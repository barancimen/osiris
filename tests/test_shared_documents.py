"""Links that share a document, such as every link into one GitHub repo: a new one never harms what's saved."""

import asyncio
import json
from pathlib import Path

import pytest

from osiris import github
from osiris.route import doc_id, route
from osiris.store import Store

REPO, ISSUE = "https://github.com/Own/Repo", "https://github.com/own/repo/issues/5"
THREADS = [  # a link to a document, another link to it, and its key
    (REPO, ISSUE, "github:own/repo"),
    ("https://www.reddit.com/r/sub/comments/abc123/title/", "https://redd.it/abc123", "reddit:abc123"),
    ("https://stackoverflow.com/questions/1/a", "https://stackoverflow.com/questions/1/a/99", "se:stackoverflow.com:1"),
    ("https://www.lesswrong.com/posts/CEGnJBHmkcwPTysb7/lonely-dissent",
     "https://www.lesswrong.com/posts/CEGnJBHmkcwPTysb7/lonely-dissent?commentId=abc", "lw:CEGnJBHmkcwPTysb7"),
]


@pytest.fixture
def store(tmp_path: Path):
    s = Store(tmp_path / "data")
    yield s
    s.close()


def save(store: Store, url: str, text: str = "words " * 100, **state) -> str:
    """The document of this link, as its lane saved it."""
    r = route(url)
    store.add([r])
    store.record(r.doc_key, "ok", chars=store.write_doc(r.doc_key, {"url": url, "title": "T"}, text), http_status=200, **state)
    store.commit()
    return r.doc_id


def states(store: Store) -> list[tuple]:
    return store.db.execute("SELECT status, reason, chars FROM urls ORDER BY rowid").fetchall()


@pytest.mark.parametrize("first, second, key", THREADS)
def test_a_new_link_to_a_saved_document_is_not_fetched(store: Store, first: str, second: str, key: str):
    did = save(store, first)
    store.mark_tried(key, "comments")
    assert store.add([route(second)]) == (0, 1)
    assert not store.pending(route(first).lane)
    assert len(set(states(store))) == 1 and store.db.execute("SELECT DISTINCT tried FROM urls").fetchall() == [(",comments",)]
    assert [(found, len(urls)) for found, _, urls in store.done_docs()] == [(did, 2)]


def test_a_new_link_does_not_bring_back_a_deleted_document(store: Store):
    store.delete(save(store, REPO))
    store.add([route(ISSUE)])
    assert [s[:2] for s in states(store)] == [("skipped", "deleted")] * 2


def test_a_new_link_to_a_document_that_failed_gets_it_tried_again(store: Store):
    store.add([route(REPO)])
    store.record("github:own/repo", "failed", "network")
    assert store.add([route(ISSUE)]) == (1, 0) and len(store.pending("github")) == 1


def test_what_an_earlier_version_left_is_put_right(store: Store):
    """It queued the second link, and a failed download then marked both failed, or left the second waiting."""
    kept = save(store, THREADS[1][0], "a whole thread " * 50)
    store.record("reddit:abc123", "failed", "not_found", http_status=404)
    waiting = save(store, REPO)
    r = route(ISSUE)
    store.db.execute("INSERT INTO urls (url, lane, doc_key, doc_id, status, dedup_key) VALUES (?, ?, ?, ?, 'pending', ?)",
                     (r.url, r.lane, r.doc_key, r.doc_id, r.dedup_key))
    store.add_bookmark_folders([(r.dedup_key, "Bar / Code")])
    store.add([route("https://github.com/gone/repo")])  # never saved, so it stays failed
    store.record("github:gone/repo", "failed", "not_found")
    assert store.settle_shared() == (1, 1)
    assert store.db.execute("SELECT status, reason FROM urls WHERE doc_key = 'reddit:abc123'").fetchall() == [("ok", None)]
    assert {did for did, *_ in store.done_docs()} == {kept, waiting}
    assert store.read_doc(waiting)[0]["bookmark_folders"] == ["Bar / Code"]
    assert store.db.execute("SELECT status FROM urls WHERE doc_key = 'github:gone/repo'").fetchall() == [("failed",)]
    assert store.settle_shared() == (0, 0)
