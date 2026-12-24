"""Review: find documents that are probably garbage, and remember what you decided about each one.

Every document gets a badness score from cheap text signals. The score only ranks a list for a
person to read: nothing here deletes or rewrites a document. Results and decisions live in their
own database, review.sqlite, so reviewing never competes with a run for the manifest.

A decision holds for the exact text it was made about. When a document's text changes, its decision
is dropped and it's scored afresh. A fix that was tried and changed nothing comes back as `bad`, so
it can't be forgotten.

Fetching again and OCR never decide for you. A document's file and manifest rows are kept before
the fix runs. If it gives different text, the next check keeps both versions and the document waits
under Choose version until you pick one; until then it's left out of exports. A fetch that failed
puts the earlier document back as it was, with its earlier status, and it comes back as Bad.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import time
from pathlib import Path
from urllib.parse import urlsplit

from . import clean
from .route import doc_id
from .store import Store, now_iso, parse_doc

log = logging.getLogger(__name__)

FLAGGED = 0.35  # at or above this, a document is on the review list
SAVE_EVERY = 1.0  # seconds a check holds review.sqlite before letting another writer in
YIELD = 0.15  # seconds it then leaves the lock free
SAMPLE = 60_000  # characters read from each of three places in a long document
OUTSIDE_LIST = ("fine", "unfixable")
CHOOSE = "choose"  # set by the check, never by hand: fetching again or OCR gave different text, and you pick
FIXED = "fixed"  # set by the check, never by hand: a fix you queued changed the text, for you to look over
EXCLUDED = ("bad", "unfixable", CHOOSE)  # left out of `osiris export` and review-exclude.txt
DECISIONS = ("fine", "bad", "ocr", "refetch", "unfixable")
EXCLUDE_FILE = "review-exclude.txt"
DB_FILE = "review.sqlite"
OLD_NAMES = ("audit.sqlite", "audit-exclude.txt")  # before review was called review everywhere
CANNOT_REFETCH = {"singlefile": "A saved page can only be imported again",  # lane: why, as the note says
                  "chat": "A chat can only come from a newer export or session log"}

# The most frequent words of the languages expected here. Ordinary prose is around 40% these; text
# from a broken PDF font map is close to none.
COMMON = frozenset("""
the of and to in a is that for it as was with be by on not he his but at are this have from or had an they
which one you were her all she there would their we him been has when who will more no if out so said what
up its about into than them can only other new some could time these two may then do first any my now such
like our over me even most made after also did many before must through back years where much your way well
down should because each just those people how too little very make still see own work long get here between
both being under never day same another know while last might us great old year off come since against go
came right used take three few use during without again place however found thought say part once high upon
every does got left number always something fact though less think almost far yet better set why find going
look later next give let using data model results paper based shown value case problem function example
bir ve bu için ile de da olarak daha çok en gibi ama ancak ya kadar olan ne var sonra her hem ki mi ise veya
tarafından göre büyük ilk iki ben sen biz siz o onun bunu şu çünkü nasıl değil
der die das und ist von zu den mit nicht ein eine auf für sich dem des im
le la les et est des une un dans pour que qui sur par pas au du
el los las y es en un una que por con para del se al lo como
""".split())

ENCODING_DAMAGE = re.compile(r"�|\(cid:\d+\)|Ã[\u0080-¿]|â€|Â[\u0080-¿]|[\x00-\x08\x0b\x0e-\x1f]|[-]")
BLOCK_PAGE = re.compile(
    r"enable javascript|javascript is (?:disabled|required)|unusual traffic|are you (?:a )?human|not a robot"
    r"|access denied|verify you are|checking your browser|just a moment|captcha|403 forbidden|404 not found"
    r"|page not found|sign in to continue|log in to continue|subscribe to (?:continue|read)|enable cookies",
    re.I,
)
WORD = re.compile(r"[^\W\d_]+")
MIXED_TOKEN = re.compile(r"\b[^\W\d_]+\d+[^\W\d_]+\b|\b\w*[a-zçğıöşü][A-ZÇĞİÖŞÜ][a-zçğıöşü]\w*\b")
VOWELS = frozenset("aeiouyıöüäéèêàáíóúâîûAEIOUYIÖÜÄÉÈÊÀÁÍÓÚÂÎÛİ")
CODE_LANES = ("github", "stackexchange", "chat")  # code is meant to look like this

SCHEMA = """
CREATE TABLE IF NOT EXISTS scores (
    doc_id  TEXT PRIMARY KEY,
    doc_key TEXT, url TEXT, lane TEXT, status TEXT, source TEXT, host TEXT, title TEXT, chars INTEGER,
    mtime   REAL, size INTEGER,
    hash    TEXT,
    score   REAL NOT NULL,
    signals TEXT NOT NULL,  -- JSON {signal: 0-1}
    excerpt TEXT
);
CREATE INDEX IF NOT EXISTS scores_score ON scores(score);
CREATE TABLE IF NOT EXISTS decisions (
    doc_id     TEXT PRIMARY KEY,
    decision   TEXT NOT NULL,  -- fine | bad | ocr | refetch | unfixable | choose | fixed
    method     TEXT,           -- ocr: the languages; refetch: how (fixes.METHODS); NULL for the usual way
    note       TEXT,
    hash       TEXT,           -- the text this decision was about
    decided_at TEXT,
    applied_at TEXT            -- ocr and refetch: when the fix was attempted
);
CREATE TABLE IF NOT EXISTS refetch_kept (
    doc_id   TEXT PRIMARY KEY,
    original BLOB,             -- the document's file before fetching again, zstd; NULL if it had none
    rows     TEXT NOT NULL,    -- JSON: its manifest rows then, to put back if you keep the earlier version
    fix      TEXT              -- ocr | refetch: the fix it was kept for
);
"""


def _rename_old(out: Path) -> None:
    """Archives from before the rename keep their decisions: audit.sqlite becomes review.sqlite."""
    old = out / OLD_NAMES[0]
    if old.exists() and not (out / DB_FILE).exists():
        for suffix in ("-wal", "-shm", ""):  # the database last, so it's never there without its journal
            if (out / f"{OLD_NAMES[0]}{suffix}").exists():
                os.replace(out / f"{OLD_NAMES[0]}{suffix}", out / f"{DB_FILE}{suffix}")


def exists(out: str | Path) -> bool:
    out = Path(out)
    return (out / DB_FILE).exists() or (out / OLD_NAMES[0]).exists()


def connect(out: str | Path) -> sqlite3.Connection:
    _rename_old(Path(out))
    db = sqlite3.connect(Path(out) / DB_FILE, timeout=10)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    if "method" not in {row[1] for row in db.execute("PRAGMA table_info(decisions)")}:  # from before fix methods
        db.execute("ALTER TABLE decisions ADD COLUMN method TEXT")
    if "fix" not in {row[1] for row in db.execute("PRAGMA table_info(refetch_kept)")}:  # from before OCR kept it too
        db.execute("ALTER TABLE refetch_kept ADD COLUMN fix TEXT")
    old = " WHERE method = 'twitterapi' AND applied_at IS NULL"  # queued before that service shut down: its successor does it
    if db.execute(f"SELECT 1 FROM decisions{old} LIMIT 1").fetchone():
        db.execute(f"UPDATE decisions SET method = 'getxapi'{old}")
        db.commit()
    return db


def text_hash(body: str) -> str:
    return hashlib.blake2b(body.encode("utf-8", "replace"), digest_size=16).hexdigest()


def _sample(text: str) -> str:
    if len(text) <= 3 * SAMPLE:
        return text
    mid = len(text) // 2
    return "\n".join((text[:SAMPLE], text[mid - SAMPLE // 2:mid + SAMPLE // 2], text[-SAMPLE:]))


def _ramp(value: float, low: float, high: float) -> float:
    return max(0.0, min(1.0, (value - low) / (high - low)))


def signals(text: str) -> dict[str, float]:
    """Each signal runs from 0 (looks fine) to 1 (looks broken)."""
    sample = _sample(text)
    size = max(len(sample), 1)
    found: dict[str, float] = {"encoding": _ramp(len(ENCODING_DAMAGE.findall(sample)) * 1000 / size, 0.2, 5.0)}

    words = WORD.findall(sample)
    latin = [w for w in words if w[0].isascii() or w[0] in "çğıöşüÇĞİÖŞÜäéèêàáíóúñ"]
    letters = sum(map(len, words)) or 1
    # the word checks only mean something for scripts these lists were written for
    if len(latin) >= 50 and sum(map(len, latin)) / letters >= 0.5:
        common = sum(w.lower() in COMMON for w in latin) / len(latin)
        found["few common words"] = 1.0 - _ramp(common, 0.05, 0.22)
        odd = sum(len(w) >= 3 and not VOWELS.intersection(w) for w in latin) + len(MIXED_TOKEN.findall(sample))
        found["odd words"] = _ramp(odd / len(latin), 0.08, 0.30)

    if size >= 200:
        symbols = sum(not (c.isalnum() or c.isspace()) for c in sample)
        found["symbols"] = _ramp(symbols / size, 0.14, 0.35)
        tokens = sample.split()
        found["no spaces"] = _ramp(sum(len(t) for t in tokens if len(t) > 30) / size, 0.10, 0.50)

    lines = [ln.strip() for ln in sample.splitlines() if ln.strip()]
    if len(lines) >= 30:
        found["repeated lines"] = _ramp(1.0 - len(set(lines)) / len(lines), 0.40, 0.90)

    # a long article may well mention a captcha; a short page that does is probably the wall itself
    if len(text) < 4000 and BLOCK_PAGE.search(text):
        found["block page"] = 1.0
    return {name: round(value, 3) for name, value in found.items() if value > 0}


WEIGHTS = {"encoding": 1.0, "few common words": 0.8, "odd words": 0.7, "symbols": 0.6, "no spaces": 0.7,
           "repeated lines": 0.4, "block page": 0.9}


def score(found: dict[str, float], lane: str = "") -> float:
    """Combined so that any one strong signal is enough, and weak ones add up."""
    remaining = 1.0
    for name, value in found.items():
        weight = WEIGHTS[name]
        if lane in CODE_LANES and name in ("few common words", "odd words", "symbols", "no spaces"):
            weight /= 2
        remaining *= 1.0 - weight * value
    return round(1.0 - remaining, 3)


def score_text(text: str, lane: str = "") -> float:
    return score(signals(text), lane)


def _excerpt(body: str) -> str:
    """From the middle: the start of a document is often front matter that reads fine."""
    if len(body) <= 700:
        return body
    start = len(body) // 2 - 350
    return body[start:start + 700]


def scan(store: Store, out: str | Path) -> dict[str, int]:
    """Score new and changed documents, then settle decisions against the current text."""
    db = connect(out)
    known = {did: rest for did, *rest in db.execute("SELECT doc_id, mtime, size, status, lane FROM scores")}
    rows = store.db.execute(
        "SELECT doc_id, MIN(doc_key), MIN(url), lane, status, MAX(chars) FROM urls"
        " WHERE status IN ('ok', 'thin') GROUP BY doc_id"
    ).fetchall()
    log.info("review: checking %d documents", len(rows))
    current, scored, missing = set(), 0, 0
    logged = saved = time.monotonic()
    for i, (did, key, url, lane, status, chars) in enumerate(rows, 1):
        now = time.monotonic()
        if now - saved > SAVE_EVERY:  # the page writes decisions here too: never make it wait long
            if db.in_transaction:
                db.commit()
                time.sleep(YIELD)  # a writer waiting for the lock retries every few dozen ms: give it the gap
            saved = time.monotonic()
        if now - logged > 5:
            logged = now
            log.info("review: %d of %d checked, %d scored", i, len(rows), scored)
        path = store.md_path(did)
        try:
            stat = path.stat()
        except OSError:
            missing += 1
            continue
        current.add(did)
        mtime, size, was_status, was_lane = known.get(did, (None, None, None, None))
        if (mtime, size) == (stat.st_mtime, stat.st_size):
            if (was_status, was_lane) != (status, lane):  # an unchanged document costs no write at all
                db.execute("UPDATE scores SET status = ?, lane = ? WHERE doc_id = ?", (status, lane, did))
            continue
        doc = store.read_doc(did)
        if doc is None:
            missing += 1
            current.discard(did)
            continue
        _insert_score(db, (did, key, url, lane, status), doc, stat)
        scored += 1
    db.commit()

    settled = _settle(db, store, current)
    # a document that's gone keeps its row only while a decision still refers to it
    db.execute("CREATE TEMP TABLE here (doc_id TEXT PRIMARY KEY)")
    db.executemany("INSERT INTO here VALUES (?)", ((d,) for d in current))
    db.execute("DELETE FROM scores WHERE doc_id NOT IN (SELECT doc_id FROM here)"
               " AND doc_id NOT IN (SELECT doc_id FROM decisions)")
    db.commit()
    write_exclude(db, store)
    result = {"documents": len(current), "scored": scored, "missing": missing, **settled, **counts(db)}
    db.close()
    return result


def _insert_score(db: sqlite3.Connection, row: tuple, doc: tuple[dict, str] | None, stat) -> None:
    """row: (doc_id, doc_key, url, lane, status). With no document (one that failed), a row with no
    score, so a fix can still be queued for it."""
    did, key, url, lane, status = row
    meta, body = doc or ({}, "")
    found = signals(body) if doc else {}
    db.execute(
        "INSERT OR REPLACE INTO scores VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (did, key, url, lane, status, meta.get("source"), urlsplit(url).hostname or "local file",
         meta.get("title"), len(body), stat.st_mtime if stat else None, stat.st_size if stat else None,
         text_hash(body) if doc else None, score(found, lane) if doc else 0.0, json.dumps(found),
         _excerpt(body) if doc else ""),
    )


def ensure_scored(db: sqlite3.Connection, store: Store, doc_ids: list[str]) -> None:
    """Score documents the check hasn't seen yet, so a decision can be recorded for any of them."""
    known = {did for (did,) in db.execute(f"SELECT doc_id FROM scores WHERE doc_id IN ({','.join('?' * len(doc_ids))})",
                                          doc_ids)} if doc_ids else set()
    for did in doc_ids:
        if did in known:
            continue
        row = store.db.execute("SELECT doc_id, MIN(doc_key), MIN(url), lane, status FROM urls WHERE doc_id = ?"
                               " GROUP BY doc_id", (did,)).fetchone()
        if row is None:
            continue
        path = store.md_path(did)
        doc = store.read_doc(did) if path.is_file() else None
        _insert_score(db, row, doc, path.stat() if doc else None)
    db.commit()


def _settle(db: sqlite3.Connection, store: Store, current: set[str]) -> dict[str, int]:
    hashes = dict(db.execute("SELECT doc_id, hash FROM scores"))
    changed = no_change = waiting = 0
    for did, decision, note, old_hash, applied in db.execute(
        "SELECT doc_id, decision, note, hash, applied_at FROM decisions"
    ).fetchall():
        if decision == CHOOSE:  # yours to settle
            continue
        label = "OCR" if decision == "ocr" else "Fetching again"
        fixed = (FIXED, "; ".join(filter(None, (note, f"{label} changed the text"))), hashes.get(did), did)
        kept = db.execute("SELECT original, rows FROM refetch_kept WHERE doc_id = ?", (did,)).fetchone()
        # an OCR run stopped before it was marked done may still have read this one
        reached = applied or (decision == "ocr" and did in current and hashes.get(did) != old_hash)
        if decision in ("ocr", "refetch") and reached and kept:
            outcome = _judge_refetch(db, store, did, kept, did in current, label)
            if outcome == CHOOSE:  # both versions stay until you pick one
                db.execute("UPDATE decisions SET decision = ?, hash = ?, applied_at = NULL WHERE doc_id = ?",
                           (CHOOSE, hashes.get(did), did))
                waiting += 1
                continue
            if outcome is None:  # nothing to compare it with: what came is all there is
                db.execute("UPDATE decisions SET decision = ?, note = ?, hash = ?, applied_at = NULL WHERE doc_id = ?", fixed)
                changed += 1
            else:
                db.execute("UPDATE decisions SET decision = 'bad', note = ?, applied_at = NULL WHERE doc_id = ?",
                           ("; ".join(filter(None, (note, outcome))), did))
                no_change += 1
                current.add(did)
            db.execute("DELETE FROM refetch_kept WHERE doc_id = ?", (did,))
            continue
        if did in current and hashes.get(did) != old_hash:
            if applied and decision in ("ocr", "refetch"):  # stays in view, however well it scores now
                db.execute("UPDATE decisions SET decision = ?, note = ?, hash = ?, applied_at = NULL WHERE doc_id = ?", fixed)
            else:
                db.execute("DELETE FROM decisions WHERE doc_id = ?", (did,))  # new text gets a new look
            changed += 1
        elif applied and decision in ("ocr", "refetch"):
            result = "changed nothing" if did in current else "failed"
            db.execute("UPDATE decisions SET decision = 'bad', note = ?, applied_at = NULL WHERE doc_id = ?",
                       ("; ".join(filter(None, (note, f"{label} {result}"))), did))
            no_change += 1
    db.commit()
    return {"text_changed": changed, "fix_did_nothing": no_change, "to_choose": waiting}


def carry_decision(db: sqlite3.Connection, did: str, old_hash: str, new_hash: str) -> None:
    """A document's text was repaired in place, not replaced: what was decided about it still holds."""
    db.execute("UPDATE decisions SET hash = ? WHERE doc_id = ? AND hash = ?", (new_hash, did, old_hash))


def rescore(db: sqlite3.Connection, did: str, title: str | None, body: str, path: Path) -> None:
    """Score a document rewritten in place now, so the next check doesn't take it for a new text."""
    row = db.execute("SELECT lane FROM scores WHERE doc_id = ?", (did,)).fetchone()
    if row is None:  # never scored: the next check does it
        return
    stat, found = path.stat(), signals(body)
    db.execute("UPDATE scores SET title = ?, chars = ?, mtime = ?, size = ?, hash = ?, score = ?, signals = ?,"
               " excerpt = ? WHERE doc_id = ?", (title, len(body), stat.st_mtime, stat.st_size, text_hash(body),
                                                 score(found, row[0]), json.dumps(found), _excerpt(body), did))


ROW_FIELDS = ("url", "status", "reason", "http_status", "final_url", "content_type", "chars", "raw_path", "tried",
              "updated_at")


def _keep_for_refetch(store: Store, db: sqlite3.Connection, key: str, fix: str = "refetch") -> None:
    """The document as it is, to put back if fetching it again or OCR doesn't give anything better."""
    import zstandard

    did = doc_id(key)
    try:
        original = zstandard.ZstdCompressor(level=6).compress(store.md_path(did).read_bytes())
    except FileNotFoundError:
        original = None
    rows = [dict(zip(ROW_FIELDS, r)) for r in store.db.execute(
        f"SELECT {', '.join(ROW_FIELDS)} FROM urls WHERE doc_key = ?", (key,))]
    # the first copy is the one to keep: fetching again twice before a check mustn't keep the second try
    db.execute("INSERT OR IGNORE INTO refetch_kept VALUES (?, ?, ?, ?)", (did, original, json.dumps(rows), fix))


def _judge_refetch(db: sqlite3.Connection, store: Store, did: str, kept: tuple, here: bool,
                   label: str = "Fetching again") -> str | None:
    """What fetching again or OCR came to: CHOOSE if it gave different text. Otherwise a note saying
    what happened, or None if there's no earlier document to compare it with."""
    import zstandard

    original, rows = kept
    if original is None:  # nothing to go back to: whatever came is all there is
        return None if here else f"{label} failed"
    old_raw = zstandard.ZstdDecompressor().decompress(original)
    if here:
        return CHOOSE if store.read_doc(did)[1] != parse_doc(old_raw.decode("utf-8"))[1] \
            else f"{label} changed nothing"
    _put_back(db, store, did, old_raw, json.loads(rows))
    return f"{label} failed, so the earlier text was put back"


def _put_back(db: sqlite3.Connection, store: Store, did: str, old_raw: bytes, rows: list[dict]) -> None:
    path = store.md_path(did)
    tmp = path.with_suffix(".md.tmp")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_bytes(old_raw)
    os.replace(tmp, path)
    for r in rows:
        store.db.execute(f"UPDATE urls SET {', '.join(f'{k} = ?' for k in ROW_FIELDS[1:])} WHERE url = ?",
                         (*(r[k] for k in ROW_FIELDS[1:]), r["url"]))
    meta, body = store.read_doc(did)
    store.note_title(did, meta.get("title"))
    store.commit()
    rescore(db, did, meta.get("title"), body, path)


def earlier_version(db: sqlite3.Connection, did: str) -> dict | None:
    """The text a document waiting for your choice had before it was fetched again or OCR'd."""
    import zstandard

    row = db.execute("SELECT k.original, s.lane, k.fix FROM refetch_kept k JOIN decisions d USING (doc_id)"
                     " JOIN scores s USING (doc_id) WHERE k.doc_id = ? AND d.decision = ?", (did, CHOOSE)).fetchone()
    if row is None or row[0] is None:
        return None
    meta, body = parse_doc(zstandard.ZstdDecompressor().decompress(row[0]).decode("utf-8"))
    return {"body": body, "length": len(body), "score": score_text(body, row[1]), "source": meta.get("source"),
            "fix": row[2] or "refetch"}


def choose(store: Store, db: sqlite3.Connection, did: str, keep_new: bool) -> None:
    """Settle a document waiting between two versions. The one not kept is deleted. Either way it's
    undecided again, so the text you kept gets a look like any other."""
    import zstandard

    kept = db.execute("SELECT k.original, k.rows, k.fix FROM refetch_kept k JOIN decisions d USING (doc_id)"
                      " WHERE k.doc_id = ? AND d.decision = ?", (did, CHOOSE)).fetchone()
    if kept is None:
        raise ValueError(did)
    if not keep_new:
        rows = json.loads(kept[1])
        if kept[2] == "ocr":  # OCR was tried: a later run's OCR pass mustn't replace the text you kept
            for r in rows:
                r["tried"] = (r["tried"] or "") + ("" if ",ocr" in (r["tried"] or "") else ",ocr")
        _put_back(db, store, did, zstandard.ZstdDecompressor().decompress(kept[0]), rows)
    db.execute("DELETE FROM decisions WHERE doc_id = ?", (did,))
    db.execute("DELETE FROM refetch_kept WHERE doc_id = ?", (did,))
    db.commit()
    write_exclude(db, store)


def counts(db: sqlite3.Connection) -> dict[str, int]:
    decided = dict(db.execute("SELECT decision, COUNT(*) FROM decisions GROUP BY decision"))
    to_review = db.execute(
        "SELECT COUNT(*) FROM scores s LEFT JOIN decisions d USING (doc_id) WHERE s.score >= ? AND d.doc_id IS NULL",
        (FLAGGED,),
    ).fetchone()[0]
    scored = db.execute("SELECT COUNT(*) FROM scores").fetchone()[0]
    return {"to_review": to_review, "scored_total": scored,
            **{name: decided.get(name, 0) for name in (*DECISIONS, CHOOSE, FIXED)}}


def decide(db: sqlite3.Connection, doc_ids: list[str], decision: str | None, note: str | None = None,
           method: str | None = None) -> int:
    """Record a decision, or clear it with None. Nothing happens to the document itself, and a
    document waiting between two versions stays waiting: only choose() can settle it."""
    waiting = {did for (did,) in db.execute("SELECT doc_id FROM decisions WHERE decision = ?", (CHOOSE,))}
    doc_ids = [d for d in doc_ids if d not in waiting]
    if decision not in ("ocr", "refetch"):  # a copy kept for a fix that was stopped and then given up
        db.executemany("DELETE FROM refetch_kept WHERE doc_id = ?", ((d,) for d in doc_ids))
    if decision is None:
        db.executemany("DELETE FROM decisions WHERE doc_id = ?", ((d,) for d in doc_ids))
    else:
        if decision not in DECISIONS:
            raise ValueError(decision)
        db.executemany(
            "INSERT OR REPLACE INTO decisions (doc_id, decision, method, note, hash, decided_at)"
            " SELECT doc_id, ?, ?, ?, hash, ? FROM scores WHERE doc_id = ?",
            ((decision, method, note, now_iso(), d) for d in doc_ids),
        )
    db.commit()
    return len(doc_ids)


def excluded(out: str | Path) -> dict[str, str]:
    """doc_id -> the text hash a bad or unfixable decision was made about."""
    if not exists(out):
        return {}
    db = connect(out)
    rows = dict(db.execute(f"SELECT doc_id, hash FROM decisions WHERE decision IN {EXCLUDED}"))
    db.close()
    return rows


def write_exclude(db: sqlite3.Connection, store: Store) -> Path:
    """Paths of bad and unfixable documents, for indexers that read data/md directly."""
    path = store.out / EXCLUDE_FILE
    ids = [did for (did,) in db.execute(f"SELECT doc_id FROM decisions WHERE decision IN {EXCLUDED} ORDER BY doc_id")]
    path.write_text("".join(f"{store.md_path(did)}\n" for did in ids), encoding="utf-8")
    (store.out / OLD_NAMES[1]).unlink(missing_ok=True)  # replaced by the file above
    return path


is_pdf_source = clean.is_pdf_source


def forget(store: Store, doc_ids: set[str]) -> None:
    """These documents were replaced under a new id. The new text gets a new look, like any changed text."""
    if not doc_ids or not exists(store.out):
        return
    db = connect(store.out)
    try:
        for table in ("decisions", "scores", "refetch_kept"):
            db.executemany(f"DELETE FROM {table} WHERE doc_id = ?", ((d,) for d in doc_ids))
        db.commit()
        write_exclude(db, store)
    finally:
        db.close()


def queued_fixes(db: sqlite3.Connection) -> list[tuple[str, str, str, str | None]]:
    """(doc_key, lane, ocr or refetch, method) for each fix queued and not yet carried out."""
    return db.execute(
        "SELECT s.doc_key, s.lane, d.decision, d.method FROM decisions d JOIN scores s USING (doc_id)"
        " WHERE d.decision IN ('ocr', 'refetch') AND d.applied_at IS NULL"
    ).fetchall()


def prepare_refetch(store: Store, db: sqlite3.Connection, fixes: list[tuple[str, str, str]],
                    fetched_like_new: set[str]) -> list[tuple[str, str, str]]:
    """Keep each document as it is, to compare with or put back, and send back to waiting those whose
    method fetches them from scratch. Returns the (doc_key, lane, method) that can go ahead."""
    ready = []
    for key, lane, method in fixes:
        if lane in CANNOT_REFETCH:  # no source to go back to, so queueing it would only strand it
            db.execute("UPDATE decisions SET decision = 'bad', note = ? WHERE doc_id = ?", (CANNOT_REFETCH[lane], doc_id(key)))
            continue
        _keep_for_refetch(store, db, key)
        if method in fetched_like_new:
            # its old length too: every pass, OCR included, keeps what it gets only if it's longer than that
            store.db.execute("UPDATE urls SET status = 'pending', tried = '', chars = NULL WHERE doc_key = ?", (key,))
        db.execute("UPDATE decisions SET applied_at = ? WHERE doc_id = ?", (now_iso(), doc_id(key)))
        ready.append((key, lane, method))
    store.commit()
    db.commit()
    return ready


def keep_before_ocr(store: Store, db: sqlite3.Connection, keys: list[str]) -> None:
    """Keep each document as it is, so you can compare it with what OCR reads, or go back to it."""
    for key in keys:
        _keep_for_refetch(store, db, key, "ocr")
    db.commit()


def mark_ocr_applied(db: sqlite3.Connection, keys: list[str]) -> None:
    db.executemany("UPDATE decisions SET applied_at = ? WHERE doc_id = ?", ((now_iso(), doc_id(k)) for k in keys))
    db.commit()
