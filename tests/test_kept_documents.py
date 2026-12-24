"""What's saved is never harmed: by a new link to the same document, such as another issue in a GitHub
repo, or by a source that can't be reached halfway through."""

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from osiris import github, reddit, singlefile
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


# -- a source that can't be reached halfway through a document ---------------------------------------

@pytest.fixture
def gh(monkeypatch):
    """What GitHub answers for a repo and for its README: (status, body)."""
    answers = {"repo": (200, json.dumps({"full_name": "own/repo", "html_url": REPO, "owner": {"login": "own"}})),
               "readme": (200, "what it does " * 40)}

    async def get(self, url, raw=False):
        return answers["readme" if url.endswith("/readme") else "repo"]

    monkeypatch.setenv(github.TOKEN_ENV, "token")
    monkeypatch.setattr(github.GitHub, "get", get)
    return answers


def test_a_readme_that_could_not_be_fetched_is_not_a_repo_without_one(store: Store, gh: dict):
    store.add([route(REPO)])
    gh["readme"] = (0, "")
    asyncio.run(github.run_github(store))
    assert states(store) == [("failed", "network", None)] and store.read_doc(doc_id("github:own/repo")) is None
    store.requeue(["github"])
    gh["readme"] = (404, "")
    asyncio.run(github.run_github(store))
    assert states(store)[0][:2] == ("thin", "no_readme")


@pytest.mark.parametrize("repo, readme, reason", [
    (200, 200, None), (200, 404, "no_readme"), (200, 0, "no_readme"), (404, 404, "no_readme"), (0, 0, "no_readme")])
def test_a_repo_saved_without_a_readme_is_looked_up_once_more(store: Store, gh: dict, repo: int, readme: int, reason: str | None):
    did = save(store, REPO, "# own/repo")
    store.record("github:own/repo", "thin", "no_readme", chars=10)  # as earlier versions said of any README they didn't get
    gh.update(repo=(repo, gh["repo"][1]), readme=(readme, gh["readme"][1]))
    asyncio.run(github.run_github(store))
    assert states(store)[0][1] == reason and store.read_doc(did)[1].startswith("# own/repo")
    assert bool(store.thin_for("github", "no_readme", github.README_CHECKED)) == (0 in (repo, readme))  # not answered: asked again


class Reddit:
    """Both archives of Reddit: what each gives as a thread's comments, or None when it can't be reached."""

    def __init__(self, monkeypatch, scry: int | None, arctic: int | None, count: int = 3):
        self.scry, self.arctic, self.count = scry, arctic, count
        monkeypatch.setenv("SCRY_API_KEY", "key")
        for source, name in ((reddit.ScrySource, "scry"), (reddit.ArcticShiftSource, "arctic")):
            monkeypatch.setattr(source, "posts", self.posts)
            monkeypatch.setattr(source, "comments", lambda _, post, name=name: self.comments(getattr(self, name)))

    async def posts(self, ids: list[str]) -> dict:
        when = datetime(2024, 1, 1, tzinfo=timezone.utc)
        return {pid: reddit.Post(pid, "sub", "me", when, "Title", "Body " * 60, 5, self.count, "", True) for pid in ids}

    async def comments(self, n: int | None) -> list[dict]:
        if n is None:
            raise reddit.SourceError("unreachable")
        return [{"id": f"c{i}", "parent": None, "author": "ann", "body": f"comment {i}", "score": 1} for i in range(n)]


THREAD = THREADS[1][0]


@pytest.mark.parametrize("scry, arctic, count, saved", [
    (3, None, 3, True), (None, 3, 3, True), (0, 3, 3, True), (0, 0, 3, True), (0, None, 0, True), (None, 0, 0, True),
    (None, None, 3, False), (0, None, 3, False), (None, None, 0, False)])
def test_a_thread_waits_until_its_comments_can_be_asked_for(store: Store, monkeypatch, scry, arctic, count, saved):
    store.add([route(THREAD)])
    archives = Reddit(monkeypatch, scry, arctic, count)
    asyncio.run(reddit.run_reddit(store))
    assert [s[0] for s in states(store)] == ["ok" if saved else "pending"]
    archives.scry = count
    asyncio.run(reddit.run_reddit(store))
    assert store.read_doc(doc_id("reddit:abc123"))[1].count("**u/ann**") == (max(scry or 0, arctic or 0) if saved else count)


def test_a_thread_saved_without_its_comments_gets_them_later(store: Store, monkeypatch):
    archives = Reddit(monkeypatch, None, None)
    post = asyncio.run(archives.posts(["abc123"]))["abc123"]
    did = save(store, THREAD, reddit.thread_markdown(post)[1])  # as earlier versions saved it
    asyncio.run(reddit.run_reddit(store))
    assert states(store)[0][0] == "ok" and "**u/ann**" not in store.read_doc(did)[1]  # still out of reach: it keeps what it has
    archives.scry = 3
    asyncio.run(reddit.run_reddit(store))
    assert store.read_doc(did)[1].count("**u/ann**") == 3 and not store.done_without("reddit", reddit.WITH_COMMENTS)


# -- pages of a GitHub repo that you saved yourself --------------------------------------------------

def page(store: Store, n: int, words: int) -> str:
    """Import a saved page of issue n, this many words long."""
    res = {"text": f"issue{n} " * words, "url": f"https://github.com/Own/Repo/issues/{n}", "singlefile": True, "saved_at": None, "title": f"Issue {n}"}
    outcome = singlefile._store_page(store, Path(f"{n}.html"), f"{n}" * 40, res)
    store.mark_imported(f"{n}" * 40, f"{n}.html", res["url"])
    store.commit()
    return outcome


def titles(store: Store) -> dict[str, str]:
    """{link: the title of its document}"""
    return {url: store.read_doc(did)[0]["title"] for did, _, urls in store.done_docs() for url in urls}


def test_each_saved_page_of_a_repo_has_its_own_document(store: Store):
    save(store, REPO)
    store.add([route("https://github.com/own/repo/issues/1?utm_source=x")])  # leads to the README, until the page is saved
    assert [page(store, 1, 200), page(store, 2, 100), page(store, 3, 900), page(store, 1, 50)] \
        == ["saved", "saved", "saved", "kept existing, it has more text"]
    assert titles(store) == {REPO: "T", "https://github.com/own/repo/issues/1?utm_source=x": "Issue 1",
                             "https://github.com/Own/Repo/issues/2": "Issue 2", "https://github.com/Own/Repo/issues/3": "Issue 3"}
    assert store.add([route("https://github.com/own/repo/issues/2")]) == (0, 1) and not store.pending("github")


def test_the_readme_stays_when_its_only_link_was_to_a_page_you_saved(store: Store):
    save(store, ISSUE)
    page(store, 5, 100)
    assert sorted(titles(store).values()) == ["Issue 5", "T"]


def test_pages_an_earlier_version_filed_as_their_repo_are_read_again(store: Store):
    page(store, 1, 100)
    store.db.execute("DELETE FROM urls")
    url = "https://github.com/Own/Repo/issues/1"
    store.write_doc("github:own/repo", {"url": url, "title": "Issue 3"}, "issue3 " * 900)  # the longest of three
    store.record_import(url, "github:own/repo", route(url).dedup_key, "ok", None, 6000, url)
    store.mark_imported("3" * 40, "3.html", "https://github.com/Own/Repo/issues/3")
    assert singlefile._filed_as_their_repo(store) == {"1" * 40, "3" * 40}
    page(store, 1, 100)
    page(store, 3, 900)
    assert singlefile._filed_as_their_repo(store) == set()
    assert sorted(titles(store).values()) == ["Issue 1", "Issue 3", "Issue 3"]  # nothing is thrown away
