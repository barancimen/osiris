"""SQLite manifest (one row per input URL) and the markdown document store."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from fnmatch import fnmatch
from pathlib import Path
from urllib.parse import urlsplit

from . import clean
from .route import FORUM_LANES, Route, doc_id, safe_dedup_key

BUSY_FILE = ".osiris-busy"  # in the output folder: locked while a command writes to the archive (see archiving)


@contextmanager
def archiving(out_dir: str | os.PathLike) -> Iterator[None]:
    """Marks the archive as being written to, for as long as the block runs, so that a program that
    reads it, such as isis, can put off heavy work until osiris is done. The mark is a shared lock on
    BUSY_FILE: several osiris commands can hold it at once, a reader tests it with an exclusive lock
    that doesn't wait, and the system drops it when the process ends, however it ends. Where locks
    aren't available (Windows), nothing is marked."""
    try:
        import fcntl
    except ImportError:
        yield
        return
    path = Path(out_dir) / BUSY_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        fcntl.flock(f, fcntl.LOCK_SH)  # waits only while a reader is testing it, a moment
        yield


def is_archiving(out_dir: str | os.PathLike) -> bool:
    """Whether an osiris command is writing to the archive now (see archiving)."""
    try:
        import fcntl
        f = open(Path(out_dir) / BUSY_FILE)
    except (ImportError, OSError):
        return False
    with f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(f, fcntl.LOCK_UN)
        return False


SCHEMA = """
CREATE TABLE IF NOT EXISTS urls (
    url          TEXT PRIMARY KEY,
    lane         TEXT NOT NULL,
    doc_key      TEXT,
    doc_id       TEXT,
    status       TEXT NOT NULL,  -- pending | ok | thin | failed | skipped
    reason       TEXT,
    http_status  INTEGER,
    final_url    TEXT,
    content_type TEXT,
    chars        INTEGER,
    attempts     INTEGER NOT NULL DEFAULT 0,
    updated_at   TEXT,
    dedup_key    TEXT,  -- osiris.dedup.dedup_key of the URL as it appeared in the input
    raw_path     TEXT,  -- relative to the output dir, only with --keep-raw-pdfs
    title        TEXT,  -- as in the document; '' if it has none, NULL if nobody has looked yet
    tried        TEXT NOT NULL DEFAULT ''  -- fallback passes already run on it, e.g. ",impersonate,wayback"
);
CREATE INDEX IF NOT EXISTS urls_lane_status ON urls(lane, status);
CREATE INDEX IF NOT EXISTS urls_doc_key ON urls(doc_key);
CREATE TABLE IF NOT EXISTS imported_files (  -- saved pages `osiris import` has handled, by content
    sha1        TEXT PRIMARY KEY,
    name        TEXT,
    url         TEXT,
    imported_at TEXT
);
CREATE TABLE IF NOT EXISTS input_files (  -- tab backups whose URLs are all in this manifest, by content
    key     TEXT PRIMARY KEY,
    name    TEXT,
    read_at TEXT
);
CREATE TABLE IF NOT EXISTS twitter_accounts (  -- accounts whose every tweet is wanted (accounts.py), by lowercase username
    handle     TEXT PRIMARY KEY,
    checked_at TEXT,     -- when a run last got to the end of what its sources have
    api_newest INTEGER,  -- GetXAPI: the newest tweet of a walk down the timeline that finished; the next walk stops there
    api_cursor TEXT,     -- GetXAPI: where a walk that was cut short carries on
    api_top    INTEGER,  -- GetXAPI: the newest tweet that unfinished walk has seen
    api_low    INTEGER,  -- GetXAPI: the newest tweet on the last page it read, so everything above that is taken
    old_below  INTEGER,  -- GetXAPI: tweets from this id down are still to be searched for; NULL when there are none
    old_above  INTEGER,  -- GetXAPI: and the search can stop at this id, which an earlier walk began at
    old_found  INTEGER,  -- GetXAPI: 1 if the search itself gave the tweet just above old_below, so it should find it again
    scry_after INTEGER,  -- Scry: every tweet it has up to this id has been taken
    scry_count INTEGER   -- Scry: how many tweets it had up to there, to notice older ones turning up later
);
CREATE TABLE IF NOT EXISTS substacks (  -- Substacks whose every post is wanted (substack.py), by host
    host       TEXT PRIMARY KEY,
    checked_at TEXT,  -- when a run last got to the end of what's new in its archive
    newest     TEXT   -- the date of the newest post then: the next walk stops there
);
CREATE TABLE IF NOT EXISTS chats (  -- the copy of each conversation that chats.py saved, by doc key
    doc_key  TEXT PRIMARY KEY,
    newest   TEXT,     -- its newest message, in any branch
    updated  TEXT,     -- the conversation's own updated time
    messages INTEGER,  -- in every branch
    rank     INTEGER,  -- 1 if it knew the branch you were on, as the extension's copies do
    reader   INTEGER,  -- chats.READER when it was written
    model    TEXT      -- the model it named, kept for later copies that don't
);
CREATE TABLE IF NOT EXISTS chat_files (  -- chat exports read through, by chats.READER and content
    key     TEXT PRIMARY KEY,
    name    TEXT,
    read_at TEXT
);
CREATE TABLE IF NOT EXISTS chat_messages (  -- the messages on each saved session's branch, to tell a copy of one
    message TEXT NOT NULL,  -- <harness>:<the message's ID in the log>
    doc_key TEXT NOT NULL,
    PRIMARY KEY (message, doc_key)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS chat_messages_doc_key ON chat_messages(doc_key);
CREATE TABLE IF NOT EXISTS chat_ends (  -- each saved session's first and last message, as in chat_messages
    doc_key TEXT PRIMARY KEY,
    first   TEXT,
    last    TEXT
);
CREATE TABLE IF NOT EXISTS bookmark_folders (  -- where each bookmark is filed in your browser, from its bookmark exports
    dedup_key TEXT NOT NULL,  -- of the bookmarked link, as in urls
    path      TEXT NOT NULL,  -- its folders from the outermost in, as bookmarks.path_of writes them
    PRIMARY KEY (dedup_key, path)
) WITHOUT ROWID;
"""
MIGRATIONS = {"dedup_key": "ALTER TABLE urls ADD COLUMN dedup_key TEXT",
              "raw_path": "ALTER TABLE urls ADD COLUMN raw_path TEXT",
              "tried": "ALTER TABLE urls ADD COLUMN tried TEXT NOT NULL DEFAULT ''",
              "title": "ALTER TABLE urls ADD COLUMN title TEXT"}
ACCOUNT_COLUMNS = ("api_low", "old_below", "old_above", "old_found")  # added to twitter_accounts with GetXAPI and since

FRONT_MATTER_KEYS = ("id", "url", "final_url", "source", "title", "author", "date", "site", "model", "folder", "fetched_at", "raw")
FOLDERS_KEY = "bookmark_folders"  # after those: the one value that's a list, of the bookmark folders the document's links are in
DONE = ("ok", "thin")
SETTLED = "(status IN ('ok', 'thin') OR reason = 'deleted')"  # of a document that a new link to it mustn't have fetched again
SHARED_STATE = ("lane", "status", "reason", "http_status", "final_url", "chars", "title", "tried")  # what such a link takes from it
TMP_DIR = ".osiris-tmp"
REFRESH = "refresh"  # in `tried`: this PDF is done in a refresh that hasn't finished
REFRESH_FINISHED = "refresh finished"  # in the log, after which a lane's marks are cleared


def refreshed_pdf(url: str | None, content_type: str | None) -> bool:
    """Whether a refresh reads this again: by its type, or by a path ending in .pdf (not its query)."""
    return content_type == "application/pdf" or urlsplit(url or "").path.lower().endswith(".pdf")
log = logging.getLogger(__name__)


class RefreshProgress:
    """The log of a PDF refresh: when it starts, how far it is about every 30 seconds, and what it came to."""

    EVERY = 30.0

    def __init__(self, lane: str, what: str, total: int):
        self.lane, self.what, self.total = lane, what, total
        self.done = self.improved = self.failed = 0
        self.last = time.monotonic()
        log.info("%s: reading %d %s again; each keeps its text unless the new copy has more", lane, total, what)

    def _counts(self) -> str:
        return (f"{self.done:,} of {self.total:,} {self.what} read again, {self.improved:,} got more text"
                + (f", {self.failed:,} couldn't be read and kept their text" if self.failed else ""))

    def one(self) -> None:
        self.done += 1
        if time.monotonic() - self.last >= self.EVERY:
            self.last = time.monotonic()
            log.info("%s: refresh: %s", self.lane, self._counts())

    def finish(self) -> None:
        log.info("%s: %s: %s", self.lane, REFRESH_FINISHED, self._counts())


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


TITLE_BATCH = 500
TITLE_READ_CHARS = 65536
FRONT_MATTER_BYTES = 65536  # read first when only the front matter is wanted: it nearly always fits


def md_path(out: Path, did: str) -> Path:
    return out / "md" / did[:2] / f"{did}.md"


def read_doc_file(path: Path) -> tuple[dict, str] | None:
    """(front matter, body) of a stored document, or None if it isn't there."""
    try:
        return parse_doc(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def fill_missing_titles(out: Path, stop: threading.Event) -> int:
    """Titles of documents saved before the manifest held them, once, from their files. Returns how many."""
    db = sqlite3.connect(out / "manifest.sqlite", timeout=30)
    try:
        todo = [did for (did,) in db.execute("SELECT DISTINCT doc_id FROM urls WHERE title IS NULL"
                                             " AND status IN ('ok', 'thin') AND doc_id IS NOT NULL")]
        for start in range(0, len(todo), TITLE_BATCH):
            if stop.is_set():
                return start
            db.executemany("UPDATE urls SET title = ? WHERE doc_id = ?",
                           [(_title_in_file(md_path(out, did)), did) for did in todo[start : start + TITLE_BATCH]])
            db.commit()
        return len(todo)
    finally:
        db.close()


def _title_in_file(path: Path) -> str:
    try:
        with open(path, encoding="utf-8") as f:
            return parse_doc(f.read(TITLE_READ_CHARS))[0].get("title") or ""  # the front matter is at the start
    except (OSError, ValueError):
        return ""


def folders_line(paths: Iterable[str]) -> str:
    """The front matter line for these bookmark folders: a list on one line, which is YAML as well as JSON."""
    return f"{FOLDERS_KEY}: {json.dumps(sorted(set(paths)), ensure_ascii=False)}"


def with_folders(raw: bytes, paths: Iterable[str]) -> bytes:
    """A stored document with these bookmark folders as the last line of its front matter, or with
    no such line if there are none. Every other byte stays as it is, so the text and the lines it's
    on, counted from the end of the front matter, are the same as before. A file with no front
    matter is returned unchanged, and so is one that only starts with a rule, as front matter does."""
    end = raw.find(b"\n---\n", 3) if raw.startswith(b"---\n") else -1
    lines = raw[4:end].split(b"\n") if end >= 4 else []
    if not lines or not all(b": " in line for line in lines):
        return raw
    lines = [line for line in lines if not line.startswith(FOLDERS_KEY.encode() + b": ")]
    if paths := list(paths):
        lines.append(folders_line(paths).encode("utf-8"))
    return b"---\n" + b"\n".join(lines) + raw[end:]


def parse_doc(raw: str) -> tuple[dict, str]:
    """(front matter, body) of a stored document's text. Its lines end at line feeds alone: a value can
    hold other characters that str.splitlines breaks at, such as U+2028, as write_doc saves them."""
    meta: dict = {}
    if raw.startswith("---\n"):
        header, _, body = raw[4:].partition("\n---\n")
        for line in header.split("\n"):
            key, _, value = line.partition(": ")
            meta[key] = json.loads(value)
    else:
        body = raw
    return meta, body.strip()


class Store:
    def __init__(self, out_dir: str | os.PathLike):
        self.out = Path(out_dir)
        self.md_dir = self.out / "md"
        self.tmp_dir = self.out / TMP_DIR  # its own name: --out may be a folder with a tmp/ of yours
        self.md_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.out / "manifest.sqlite")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        self._migrate()
        self._last_commit = time.monotonic()
        self.only: set[str] | None = None  # doc keys: while set, the lanes see only these (carrying out fixes)

    def _only(self, rows: list) -> list:
        return rows if self.only is None else [row for row in rows if row[0] in self.only]

    def _migrate(self) -> None:
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(urls)")}
        for column, ddl in MIGRATIONS.items():
            if column not in columns:
                self.db.execute(ddl)
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(twitter_accounts)")}
        for column in ACCOUNT_COLUMNS:
            if column not in columns:
                self.db.execute(f"ALTER TABLE twitter_accounts ADD COLUMN {column} INTEGER")
        if ACCOUNT_COLUMNS[0] not in columns:
            # twitterapi.io, which has shut down, went all the way back, so the walks it finished still count; its cursors don't
            self.db.execute("UPDATE twitter_accounts SET api_cursor = NULL, api_top = NULL")
        missing = self.db.execute("SELECT url FROM urls WHERE dedup_key IS NULL").fetchall()
        self.db.executemany("UPDATE urls SET dedup_key = ? WHERE url = ?", ((safe_dedup_key(u), u) for (u,) in missing))
        self.db.execute("CREATE INDEX IF NOT EXISTS urls_dedup_key ON urls(dedup_key)")
        self.db.commit()

    # -- manifest -----------------------------------------------------------

    def add(self, routes: Iterable[Route]) -> tuple[int, int]:
        """Queue routes whose dedup key isn't in the manifest yet. Returns (added, already known).
        A link to a document already saved, or deleted on purpose, is recorded with that document's
        state rather than queued: fetching it again could only lose what's there. So is a link to a
        tweet in any state, under another username, or to a conversation imported from a chat export."""
        known = {key for (key,) in self.db.execute("SELECT dedup_key FROM urls")}
        shared = {row[0]: row[1:] for row in self.db.execute(
            f"SELECT doc_key, {', '.join(SHARED_STATE)} FROM urls WHERE doc_key != url"
            f" AND ({SETTLED} OR doc_key LIKE 'tweet:%' OR doc_key LIKE 'chat:%') GROUP BY doc_key")}
        rows, aliases, seen = [], [], 0
        for r in routes:
            if r.dedup_key in known:
                seen += 1
                continue
            known.add(r.dedup_key)
            if r.doc_key in shared:
                aliases.append((r.url, r.doc_key, r.doc_id, now_iso(), r.dedup_key, *shared[r.doc_key]))
                continue
            status = "skipped" if r.lane == "skip" else "pending"
            rows.append((r.url, r.lane, r.doc_key, r.doc_id, status, r.reason, now_iso(), r.dedup_key))
        self.db.executemany(
            f"INSERT OR IGNORE INTO urls (url, doc_key, doc_id, updated_at, dedup_key, {', '.join(SHARED_STATE)})"
            f" VALUES ({', '.join('?' * (5 + len(SHARED_STATE)))})",
            aliases,
        )
        before = self.db.total_changes
        self.db.executemany(
            "INSERT OR IGNORE INTO urls (url, lane, doc_key, doc_id, status, reason, updated_at, dedup_key)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        self.db.commit()
        added = self.db.total_changes - before
        return added, seen + len(aliases) + len(rows) - added  # INSERT OR IGNORE: same normalized URL, different key

    def settle_shared(self) -> tuple[int, int]:
        """Put right what earlier versions did when they fetched a document again for a new link to it.
        A document marked failed whose text is still here counts as saved again, and a waiting link to
        a document that's saved, or deleted on purpose, takes its state. Returns (documents, links)."""
        from .extract import MIN_CHARS

        restored = 0
        # a failure leaves the length of what was saved before, so these had text once
        for key, did in self.db.execute("SELECT doc_key, doc_id FROM urls WHERE status = 'failed' AND chars > 0"
                                        " AND doc_id IS NOT NULL GROUP BY doc_key").fetchall():
            if (doc := self.read_doc(did)) is None:
                continue
            ok = len(doc[1]) >= MIN_CHARS
            self.db.execute("UPDATE urls SET status = ?, reason = ?, http_status = NULL, chars = ?, title = ? WHERE doc_key = ?",
                            ("ok" if ok else "thin", None if ok else "short", len(doc[1]), str(doc[0].get("title") or ""), key))
            restored += 1
        waiting = self.db.execute("SELECT DISTINCT doc_key, doc_id FROM urls WHERE status = 'pending' AND doc_key IN"
                                  f" (SELECT doc_key FROM urls WHERE {SETTLED})").fetchall()
        links = 0
        for key, did in waiting:
            state = self.db.execute(f"SELECT {', '.join(SHARED_STATE)} FROM urls WHERE doc_key = ? AND {SETTLED} LIMIT 1", (key,)).fetchone()
            links += self.db.execute(f"UPDATE urls SET {', '.join(f'{c} = ?' for c in SHARED_STATE)}"
                                     " WHERE doc_key = ? AND status = 'pending'", (*state, key)).rowcount
            if state[1] in DONE and (folders := self.bookmark_folders(key)):
                self.write_folders_line(did, folders)
        self.db.commit()
        return restored, links

    def queue(self, routes: Iterable[Route]) -> None:
        """Queue routes the caller knows the manifest doesn't have, without reading it through to
        check as add does: for work that adds a few at a time, many times over."""
        self.db.executemany(
            "INSERT OR IGNORE INTO urls (url, lane, doc_key, doc_id, status, reason, updated_at, dedup_key)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [(r.url, r.lane, r.doc_key, r.doc_id, "skipped" if r.lane == "skip" else "pending", r.reason, now_iso(), r.dedup_key)
             for r in routes])

    def delete(self, did: str) -> bool:
        """Remove a document's saved text and osiris's own copies of its original. Its links stay in the
        manifest, marked deleted, so that no later run fetches them again from your tab backups. Your own
        files (local files, saved pages) are never touched. False if there's no such document."""
        rows = self.db.execute("SELECT raw_path FROM urls WHERE doc_id = ?", (did,)).fetchall()
        if not rows:
            return False
        ours = (self.out / "md").resolve(), (self.out / "raw").resolve()
        files = {self.md_path(did), *(self.out / "raw" / did[:2]).glob(f"{did}.*"), *(self.out / raw for (raw,) in rows if raw)}
        for path in files:
            if any(path.resolve().is_relative_to(folder) for folder in ours):
                path.unlink(missing_ok=True)
        self.db.execute("UPDATE urls SET lane = 'skip', status = 'skipped', reason = 'deleted', chars = NULL,"
                        " raw_path = NULL, title = '', updated_at = ? WHERE doc_id = ?", (now_iso(), did))
        self.db.commit()
        return True

    def mark_inputs_read(self, files: Iterable[tuple[str, str]]) -> None:
        self.db.executemany("INSERT OR REPLACE INTO input_files VALUES (?, ?, ?)",
                            ((key, name, now_iso()) for key, name in files))
        self.db.commit()

    def add_bookmark_folders(self, rows: Iterable[tuple[str, str]]) -> int:
        """Record (dedup key, folder path) of bookmarks. They're only ever added to: a bookmark moved
        or deleted since keeps the folders earlier exports had it in. Returns how many are new."""
        before = self.db.total_changes
        self.db.executemany("INSERT OR IGNORE INTO bookmark_folders VALUES (?, ?)", rows)
        self.db.commit()
        return self.db.total_changes - before

    def dedup_key_of(self, url: str) -> str | None:
        """The dedup key this URL's row has, or None if the manifest doesn't have the URL."""
        row = self.db.execute("SELECT dedup_key FROM urls WHERE url = ?", (url,)).fetchone()
        return row[0] if row else None

    def bookmark_folders(self, doc_key: str) -> list[str]:
        """The bookmark folders of every link that shares this document."""
        return [path for (path,) in self.db.execute(
            "SELECT DISTINCT b.path FROM urls u JOIN bookmark_folders b ON b.dedup_key = u.dedup_key"
            " WHERE u.doc_key = ? ORDER BY b.path", (doc_key,))]

    def bookmark_folders_by_doc(self) -> dict[str, list[str]]:
        """{doc id: its links' bookmark folders} for every stored document that has any."""
        found: dict[str, set[str]] = {}
        for did, path in self.db.execute(
                "SELECT u.doc_id, b.path FROM bookmark_folders b JOIN urls u ON u.dedup_key = b.dedup_key"
                " WHERE u.doc_id IS NOT NULL AND u.status IN ('ok', 'thin')"):
            found.setdefault(did, set()).add(path)
        return {did: sorted(paths) for did, paths in found.items()}

    def reroute(self, route_fn: Callable[[str], Route | None]) -> int:
        """Apply the current routing rules to URLs not yet archived: pending ones, and failed or
        thin ones whose lane changed (e.g. Reddit posts that failed in the generic lane before
        the Reddit lane existed), and GitHub links and local files skipped before their lane or
        format was supported. A link that turns out to lead to a document already saved, or deleted on
        purpose, takes that document's state, as in add().
        Finished documents, imported pages and imported chats are never touched."""
        changed = []
        for url, lane, doc_key, reason, status in self.db.execute(
            "SELECT url, lane, doc_key, reason, status FROM urls"
            " WHERE (status IN ('pending', 'failed', 'thin') AND lane NOT IN ('singlefile', 'chat'))"
            " OR (status = 'skipped' AND reason IN ('github', 'local_other'))"
        ).fetchall():
            r = route_fn(url)
            if r is None or (status in ("failed", "thin") and r.lane == lane):
                continue
            if status == "thin" and r.lane in FORUM_LANES:  # it has a file: --refetch-comments moves it safely
                continue
            if (r.lane, r.doc_key, r.reason) != (lane, doc_key, reason):
                new_status = "skipped" if r.lane == "skip" else "pending"
                changed.append((r.lane, r.doc_key, r.doc_id, new_status, r.reason, url))
        self.db.executemany(
            "UPDATE urls SET lane = ?, doc_key = ?, doc_id = ?, status = ?, reason = ?, tried = '' WHERE url = ?",
            changed,
        )
        state = ", ".join(SHARED_STATE)
        for _, doc_key, *_, url in changed:
            saved = doc_key and self.db.execute(
                f"SELECT {state} FROM urls WHERE doc_key = ? AND url != ? AND {SETTLED} LIMIT 1", (doc_key, url)).fetchone()
            if saved:
                self.db.execute(f"UPDATE urls SET ({state}) = ({', '.join('?' * len(saved))}) WHERE url = ?", (*saved, url))
        self.db.commit()
        return len(changed)

    def pending(self, lane: str) -> list[tuple[str, str]]:
        """(doc_key, url) for each pending document in a lane; one URL per doc_key."""
        return self._only(self.db.execute(
            "SELECT doc_key, MIN(url) FROM urls WHERE lane = ? AND status = 'pending'"
            " GROUP BY doc_key ORDER BY MIN(rowid)",
            (lane,),
        ).fetchall())

    def done_without(self, lane: str, pass_name: str) -> list[tuple[str, str]]:
        """(doc_key, url) for each finished document in a lane that this pass hasn't touched."""
        return self._only(self.db.execute(
            "SELECT doc_key, MIN(url) FROM urls WHERE lane = ? AND status = 'ok' AND instr(tried, ?) = 0"
            " GROUP BY doc_key ORDER BY MIN(rowid)",
            (lane, f",{pass_name}"),
        ).fetchall())

    def thin_for(self, lane: str, reason: str, pass_name: str) -> list[tuple[str, str]]:
        """(doc_key, url) for each document in a lane that's thin for this reason and that this pass hasn't touched."""
        return self._only(self.db.execute(
            "SELECT doc_key, MIN(url) FROM urls WHERE lane = ? AND status = 'thin' AND reason = ? AND instr(tried, ?) = 0"
            " GROUP BY doc_key ORDER BY MIN(rowid)",
            (lane, reason, f",{pass_name}"),
        ).fetchall())

    def archived_in(self, lane: str, route_fn: Callable[[str], Route | None],
                    fetched_before: str | None = None) -> dict[str, tuple[int, list[str]]]:
        """Finished documents that belong in this lane, whether it fetched them or the generic lane
        did before it existed: {doc_key in this lane: (longest text so far, URLs)}. Pages you saved
        yourself are left alone. With `fetched_before`, what this lane itself fetched since then
        is left out too; what the generic lane fetched never had this lane's treatment, so it stays."""
        found: dict[str, tuple[int, list[str]]] = {}
        for url, url_lane, chars, updated in self.db.execute(
            "SELECT url, lane, COALESCE(chars, 0), updated_at FROM urls WHERE status IN ('ok', 'thin')"
            " AND lane IN ('generic', ?)", (lane,)
        ).fetchall():
            if fetched_before and url_lane == lane and updated and updated >= fetched_before:
                continue
            r = route_fn(url)
            if r is not None and r.lane == lane and (self.only is None or r.doc_key in self.only):
                longest, urls = found.get(r.doc_key, (0, []))
                found[r.doc_key] = (max(longest, chars), [*urls, url])
        return found

    def adopt(self, doc_key: str, lane: str, urls: list[str]) -> set[str]:
        """Point URLs at a document just written in this lane, and remove the files it replaces.
        Returns the ids of those documents."""
        new_id = doc_id(doc_key)
        marks = ",".join("?" * len(urls))
        old = {did for (did,) in self.db.execute(f"SELECT DISTINCT doc_id FROM urls WHERE url IN ({marks})", urls)} - {new_id}
        self.db.execute(f"UPDATE urls SET lane = ?, doc_key = ?, doc_id = ?, tried = '', title = ? WHERE url IN ({marks})",
                        (lane, doc_key, new_id, self.title_of(new_id), *urls))
        self.commit()  # first: a crash now leaves a spare file, not a manifest row with no file
        self.write_folders_line(new_id, self.bookmark_folders(doc_key))  # written before these links were its own
        replaced = {did for did in old if did and not self.db.execute(
            "SELECT 1 FROM urls WHERE doc_id = ? LIMIT 1", (did,)).fetchone()}
        for did in replaced:
            self.md_path(did).unlink(missing_ok=True)
        return replaced

    def requeue(self, lanes: Iterable[str], statuses: Iterable[str] = ("failed",), hosts: Iterable[str] = ()) -> int:
        """Back to pending with no fallback passes tried; `hosts` (fnmatch globs) narrows it to those sites."""
        lanes, statuses, hosts = list(lanes), list(statuses), [h.lower() for h in hosts]
        where = f"lane IN ({','.join('?' * len(lanes))}) AND status IN ({','.join('?' * len(statuses))})"
        if not hosts:
            cur = self.db.execute(f"UPDATE urls SET status = 'pending', tried = '' WHERE {where}", (*lanes, *statuses))
            self.db.commit()
            return cur.rowcount
        urls = [(url,) for (url,) in self.db.execute(f"SELECT url FROM urls WHERE {where}", (*lanes, *statuses))
                if any(fnmatch(urlsplit(url).hostname or "", h) for h in hosts)]
        self.db.executemany("UPDATE urls SET status = 'pending', tried = '' WHERE url = ?", urls)
        self.db.commit()
        return len(urls)

    def start_refresh(self, lane: str) -> list[tuple[str, str, int]]:
        """Begin or resume refreshing every PDF in a lane. Failed ones go back to pending. Returns
        (doc_key, url, chars) for those that have text, which must only ever be replaced by more of
        it; a thin one also gets its fallback passes again."""
        docs: dict[str, tuple[str, str, int]] = {}
        requeue = set()
        for url, doc_key, status, content_type, chars, tried in self.db.execute(
            "SELECT url, doc_key, status, content_type, COALESCE(chars, 0), tried FROM urls"
            " WHERE lane = ? AND status IN ('ok', 'thin', 'failed') ORDER BY rowid", (lane,)
        ).fetchall():
            if not refreshed_pdf(url, content_type) or f",{REFRESH}" in tried:
                continue
            if status == "failed":
                requeue.add(doc_key)
            else:
                docs.setdefault(doc_key, (doc_key, url, chars))
        self.db.executemany("UPDATE urls SET status = 'pending', tried = ? WHERE doc_key = ?",
                            ((f",{REFRESH}", key) for key in requeue))
        self.db.executemany("UPDATE urls SET tried = '' WHERE doc_key = ?", ((key,) for key in docs))
        self.db.commit()
        return list(docs.values())

    def finish_refresh(self, lane: str) -> None:
        """So the next refresh starts over rather than resuming this one."""
        self.db.execute("UPDATE urls SET tried = replace(tried, ?, '') WHERE lane = ?", (f",{REFRESH}", lane))
        self.db.commit()

    def retry_candidates(self, lane: str, pass_name: str, eligible: Callable[[str], bool]) -> list[tuple[str, int]]:
        """(doc_key, chars so far; -1 if failed) for thin docs and failures whose reason is
        eligible, skipping those this fallback pass already tried."""
        rows = self._only(self.db.execute(
            "SELECT doc_key, status, reason, COALESCE(chars, -1) FROM urls WHERE lane = ?"
            " AND status IN ('thin', 'failed') AND instr(tried, ?) = 0 ORDER BY rowid",
            (lane, f",{pass_name}"),
        ).fetchall())
        return [(key, chars) for key, status, reason, chars in rows if status == "thin" or eligible(reason or "")]

    def mark_tried(self, doc_key: str, pass_name: str) -> None:
        self.db.execute("UPDATE urls SET tried = tried || ? WHERE doc_key = ? AND instr(tried, ?) = 0",
                        (f",{pass_name}", doc_key, f",{pass_name}"))

    def has_tried(self, doc_key: str, pass_name: str) -> bool:
        return self.db.execute("SELECT 1 FROM urls WHERE doc_key = ? AND instr(tried, ?) > 0 LIMIT 1",
                               (doc_key, f",{pass_name}")).fetchone() is not None

    def touch(self, doc_key: str) -> None:
        """It was fetched just now, though nothing about it changed."""
        self.db.execute("UPDATE urls SET updated_at = ? WHERE doc_key = ?", (now_iso(), doc_key))

    def record(self, doc_key: str, status: str, reason: str | None = None, **fields) -> None:
        """Set the outcome for every URL sharing doc_key. Commits at most once a second."""
        cols = {"status": status, "reason": reason, "updated_at": now_iso(), **fields}
        assignments = ", ".join(f"{c} = ?" for c in cols)
        self.db.execute(
            f"UPDATE urls SET {assignments}, attempts = attempts + 1 WHERE doc_key = ?",
            (*cols.values(), doc_key),
        )
        if log.isEnabledFor(logging.DEBUG):
            final = fields.get("final_url")
            facts = [f"{fields['chars']:,} characters" if fields.get("chars") is not None else "",
                     f"HTTP {fields['http_status']}" if fields.get("http_status") else "",
                     f"ended at {final}" if final and final != doc_key else ""]
            log.debug("manifest: %s → %s%s%s", doc_key, status, f" ({reason})" if reason else "",
                      "".join(f", {fact}" for fact in facts if fact))
        if time.monotonic() - self._last_commit > 1.0:
            self.commit()

    def find_url(self, r: Route) -> dict | None:
        """The manifest row for this page: same dedup key, same document or same URL."""
        row = self.db.execute(
            "SELECT url, lane, doc_key, status, chars FROM urls WHERE dedup_key = ? OR url = ?"
            " OR (doc_key IS NOT NULL AND doc_key = ?) LIMIT 1",
            (r.dedup_key, r.url, r.doc_key),
        ).fetchone()
        return dict(zip(("url", "lane", "doc_key", "status", "chars"), row)) if row else None

    def record_import(self, url: str, doc_key: str, dedup_key: str, status: str, reason: str | None, chars: int,
                      final_url: str | None, lane: str = "singlefile") -> None:
        """A saved page, or another file you imported, now holds this document, for every URL that shares it."""
        self.db.execute("INSERT OR IGNORE INTO urls (url, lane, status, dedup_key) VALUES (?, ?, ?, ?)",
                        (url, lane, status, dedup_key))
        self.db.execute(
            "UPDATE urls SET lane = ?, doc_key = ?, doc_id = ?, status = ?, reason = ?, chars = ?,"
            " final_url = ?, http_status = NULL, tried = '', updated_at = ?, attempts = attempts + 1, title = ?"
            " WHERE url = ? OR doc_key = ?",
            (lane, doc_key, doc_id(doc_key), status, reason, chars, final_url, now_iso(), self.title_of(doc_id(doc_key)),
             url, doc_key),
        )
        log.debug("manifest: %s → %s%s, %s characters, from your %s files", url, status, f" ({reason})" if reason else "",
                  f"{chars:,}", lane)
        if folders := self.bookmark_folders(doc_key):  # the document was written before this link was its own
            self.write_folders_line(doc_id(doc_key), folders)
        if time.monotonic() - self._last_commit > 1.0:
            self.commit()

    def imported_files(self) -> set[str]:
        return {sha for (sha,) in self.db.execute("SELECT sha1 FROM imported_files")}

    def mark_imported(self, sha1: str, name: str, url: str | None) -> None:
        self.db.execute("INSERT OR REPLACE INTO imported_files VALUES (?, ?, ?, ?)", (sha1, name, url, now_iso()))

    def commit(self) -> None:
        self.db.commit()
        self._last_commit = time.monotonic()

    def close(self) -> None:
        self.db.commit()
        self.db.close()

    # -- documents ----------------------------------------------------------

    def md_path(self, did: str) -> Path:
        return md_path(self.out, did)

    def write_doc(self, doc_key: str, meta: dict, body: str) -> int:
        """Write md/<id[:2]>/<id>.md with YAML front matter; returns body length. The text gets the
        repairs in clean.py: extraction workers have done them already, and the API lanes haven't."""
        did = doc_id(doc_key)
        meta = {"id": did, "fetched_at": now_iso(), **meta}
        raw = meta.get("raw") or self._kept_raw(doc_key)
        meta["raw"] = raw if raw and (self.out / raw).is_file() else None
        body = clean.clean_text(body.strip(), pdf=clean.is_pdf_source(meta.get("source")),
                                lexicon=clean.lexicon_at(self.out / clean.LEXICON_FILE))
        if isinstance(meta.get("title"), str):
            meta["title"] = clean.clean_title(meta["title"])
        lines = ["---"]
        for key in FRONT_MATTER_KEYS:
            value = meta.get(key)
            if value:
                # JSON strings are valid YAML scalars, so any title/author is safe
                lines.append(f"{key}: {json.dumps(str(value), ensure_ascii=False)}")
        if folders := self.bookmark_folders(doc_key):
            lines.append(folders_line(folders))
        lines.append("---")
        text = "\n".join(lines) + "\n\n" + body.strip() + "\n"

        path = self.md_path(did)
        path.parent.mkdir(exist_ok=True)
        tmp = path.with_suffix(".md.tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
        self.db.execute("UPDATE urls SET title = ? WHERE doc_key = ?", (str(meta.get("title") or ""), doc_key))
        return len(body)

    def write_folders_line(self, did: str, paths: list[str]) -> bool:
        """Make a stored document's front matter name these bookmark folders, changing nothing else
        in the file. A file that already does is only read, as far as its front matter, and not
        written, so that programs watching the archive for changed files see none. True if it changed."""
        path = self.md_path(did)
        try:
            with open(path, "rb") as f:
                raw = f.read(FRONT_MATTER_BYTES)
                if b"\n---\n" in raw[3:] and with_folders(raw, paths) == raw:
                    return False
                raw += f.read()
        except FileNotFoundError:
            return False
        new = with_folders(raw, paths)
        if new == raw:
            return False
        tmp = path.with_suffix(".md.tmp")
        tmp.write_bytes(new)
        os.replace(tmp, path)
        return True

    def title_of(self, did: str) -> str | None:
        """The title in this document's file, or None if there's no file."""
        doc = self.read_doc(did)
        return str(doc[0].get("title") or "") if doc else None

    def note_title(self, did: str, title: str | None) -> None:
        """For code that rewrites a document's file itself."""
        self.db.execute("UPDATE urls SET title = ? WHERE doc_id = ?", (title or "", did))

    def _kept_raw(self, doc_key: str) -> str | None:
        row = self.db.execute("SELECT raw_path FROM urls WHERE doc_key = ? AND raw_path IS NOT NULL LIMIT 1",
                              (doc_key,)).fetchone()
        return row[0] if row else None

    def save_raw(self, doc_key: str, ext: str, data: bytes | None = None, move_from: str | None = None) -> str:
        """Keep a fetched body under raw/<id[:2]>/<id>.<ext>, next to nothing else of that id; returns
        the path relative to the output dir. Bytes are zstd-compressed (ext should end in .zst), and
        move_from (a finished PDF download) is kept as-is."""
        did = doc_id(doc_key)
        path = self.out / "raw" / did[:2] / f"{did}.{ext}"
        path.parent.mkdir(parents=True, exist_ok=True)
        if move_from is not None:
            os.replace(move_from, path)
        else:
            import zstandard

            tmp = path.with_name(path.name + ".tmp")
            tmp.write_bytes(zstandard.ZstdCompressor(level=3).compress(data))
            os.replace(tmp, path)
        log.debug("kept the download of %s as %s", doc_key, path.relative_to(self.out))
        for other in path.parent.glob(f"{did}.*"):  # an earlier copy in another format
            if other != path:
                other.unlink(missing_ok=True)
        return str(path.relative_to(self.out))

    def move_raw(self, doc_key: str, urls: list[str]) -> str | None:
        """Rename the kept original of these URLs after the document taking them over, so the two
        still share an id. Of several copies (URL variants of one page), the largest stays."""
        marks = ",".join("?" * len(urls))
        rows = self.db.execute(f"SELECT DISTINCT raw_path FROM urls WHERE url IN ({marks}) AND raw_path IS NOT NULL", urls)
        files = [self.out / rel for (rel,) in rows.fetchall() if (self.out / rel).is_file()]
        if not files:
            return None
        files.sort(key=lambda f: f.stat().st_size, reverse=True)
        did = doc_id(doc_key)
        target = self.out / "raw" / did[:2] / f"{did}.{files[0].name.partition('.')[2]}"
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(files[0], target)
        for extra in files[1:]:
            if extra != target:
                extra.unlink(missing_ok=True)
        raw_path = str(target.relative_to(self.out))
        self.db.execute(f"UPDATE urls SET raw_path = ? WHERE url IN ({marks})", (raw_path, *urls))
        self.commit()
        return raw_path

    def read_doc(self, did: str) -> tuple[dict, str] | None:
        return read_doc_file(self.md_path(did))

    def done_docs(self) -> Iterator[tuple[str, str, list[str]]]:
        """(doc_id, lane, urls) for every document with status ok/thin."""
        rows = self.db.execute(
            "SELECT doc_id, lane, GROUP_CONCAT(url, char(10)) FROM urls"
            " WHERE status IN ('ok', 'thin') GROUP BY doc_id ORDER BY MIN(rowid)"
        )
        for did, lane, urls in rows:
            yield did, lane, urls.split("\n")
