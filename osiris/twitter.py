"""Twitter lane: tweet text without scraping x.com (it serves an empty JS shell).

1. Scry's Twitter archive (it also holds some tweets deleted since), when a Scry key is
   configured (SCRY_API_KEY in .env). Scry lets about 35 KB of tweets out per query and
   charges for what a day takes past about 2,000 tweets, so tweets are asked for a few
   dozen at a time, and a run stops asking once it has spent --scry-tweets-max-dollars.
2. GetXAPI's batch lookup for the tweets Scry lacks, only when GETXAPI_KEY is set (it bills
   per request, whatever comes back). Without it those tweets are recorded as not_in_scry,
   ready for --retry-failed later.

Before either, the accounts listed with --twitter-accounts get all their tweets (accounts.py).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections.abc import AsyncIterator, Iterable

import aiohttp

from .route import route
from .scry import ScryClient, ScryError, load_key
from .store import Store

log = logging.getLogger(__name__)

BASE_URL = "https://api.getxapi.com"
LOOKUP = "/twitter/tweet/batch_detail"
LOOKUP_NANODOLLARS = 2_000_000  # $0.002 a request, for 1 tweet or 100
BATCH = 100  # the most it takes at once; more returns HTTP 400
MAX_RETRIES = 5
RETRY_BACKOFF = 2.0
MAX_WAIT = 60.0  # seconds: the longest wait it can ask for before a retry
# How it words an account's own limit, which free accounts have ("limited to 1 request every 2 seconds").
# Its other 429s, such as "Please try again shortly", are about the moment and set no pace.
RATE_LIMIT = re.compile(r"(\d+) requests? (?:every|per) (?:(\d+(?:\.\d+)?) )?(second|minute)", re.I)
RATE_MARGIN = 0.25  # seconds added to that pace, as requests don't all take equally long to get there
KEY_ENV = "GETXAPI_KEY"
SLICE = 2000  # waiting tweets asked of Scry at a time, before GetXAPI is asked for the ones it lacks
SCRY_DOLLARS = 1.0
SCRY_BATCH = 80  # tweets asked for at once: Scry refuses a result much over 35 KB of them
SCRY_NAMES = 300  # accounts' names asked for at once
SCRY_TOO_MUCH = "query_resource_limit_exceeded"
SCRY_SATURATED = "egress_budget_saturated"  # the account's tweets for the day are used up: about 2,000, refilling slowly
SCRY_REFUSALS = 3  # single tweets refused in a row before Scry is left alone for the run
# The newest observation of each tweet, from the raw relation: twitter.tweets_latest does the same
# fold but reads every column, which cost 13 times as much for the same tweets. A tweet's whole text
# and its author's name can be on different observations, so each column takes its own best one.
SCRY_FACTS = ("toString(tweet_id) AS id, toString(any(author_id)) AS author_id,"
              " argMax(author_handle, (author_handle != '', version)) AS author_handle,"
              " argMax(author_display_name, (author_display_name != '', version)) AS author_display_name,"
              " toString(argMax(original_timestamp, version)) AS created,"
              " toString(argMax(quoted_tweet_id, version)) AS quoted_id,"
              " argMax(article_title, (article_title != '', version)) AS article_title")
SCRY_TEXTS = {"text": "argMax(text, version)", "article_text": "argMax(article_text, (article_text != '', version))"}
SCRY_COLUMNS = SCRY_FACTS + "".join(f", {found} AS {name}" for name, found in SCRY_TEXTS.items())
SCRY_PIECE = 6000  # characters of one long text asked for at once: under 35 KB in any script


class GetxError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.message = message


class GetxApi:
    """GetXAPI, asked one thing at a time. Once it refuses the key or has no credit left, `refused` is
    set and nothing more should be asked of it in this run. Requests follow each other without a pause
    until it names a limit on the account, and are then spaced to fit it for the rest of the run, so a
    paid account, which has none, is never slowed down."""

    def __init__(self, session: aiohttp.ClientSession, key: str):
        self.session = session
        self.headers = {"Authorization": f"Bearer {key}"}
        self.refused = False
        self.gap = 0.0  # seconds from one request to the next
        self.next_at = 0.0  # when the next one may go, on the monotonic clock

    async def _turn(self) -> None:
        """Wait until the account's limit allows another request."""
        if (wait := self.next_at - time.monotonic()) > 0:
            await asyncio.sleep(wait)
        self.next_at = time.monotonic() + self.gap

    def _keep_to_limit(self, message: str) -> bool:
        """Space requests as the limit this 429 names asks, or further apart if they already were. True if
        it's the first in the run to name one."""
        if not (m := RATE_LIMIT.search(message)):
            return False
        first = not self.gap
        seconds = float(m.group(2) or 1) * (60 if m.group(3).lower() == "minute" else 1) / max(int(m.group(1)), 1)
        self.gap = min(max(seconds + RATE_MARGIN, self.gap * 1.5), MAX_WAIT)
        return first

    async def get(self, path: str, params: dict) -> dict:
        """One answer, asked for again after a 429, a 5xx or a network error, none of which are billed."""
        last_exc: Exception | None = None
        for attempt in range(1, MAX_RETRIES + 1):
            delay = RETRY_BACKOFF**attempt
            explained = False
            await self._turn()
            try:
                async with self.session.get(f"{BASE_URL}{path}", params=params, headers=self.headers,
                                            timeout=aiohttp.ClientTimeout(total=60)) as resp:
                    try:
                        data = json.loads(await resp.text())
                    except ValueError:
                        data = None
                    if resp.status == 200:
                        if not isinstance(data, dict):
                            raise ValueError("GetXAPI sent something that isn't an answer")
                        return data
                    data = data if isinstance(data, dict) else {}
                    e = GetxError(resp.status, str(data.get("error") or resp.reason or "no reason given"))
                    if resp.status in (401, 402):
                        self.refused = True
                        log.error("twitter: GetXAPI %s, so nothing more is asked of it in this run (%s)",
                                  f"doesn't accept the key in {KEY_ENV}" if resp.status == 401 else "has no credit left for this key", e)
                    if resp.status != 429 and resp.status < 500:
                        raise e
                    last_exc = e
                    asked_for = str(data.get("retry_after") or resp.headers.get("Retry-After") or "")
                    if asked_for.isdigit():
                        delay = max(delay, min(int(asked_for), MAX_WAIT))
                    if resp.status == 429:
                        explained = self._keep_to_limit(e.message)
                        delay = max(delay, self.gap)
                        if explained:
                            log.info("twitter: GetXAPI limits how often this account can ask, so requests are now %.1f seconds"
                                     " apart until the run ends. The one it refused is sent again (%s)", self.gap, e)
            except (aiohttp.ClientConnectionError, asyncio.TimeoutError) as e:
                last_exc = e
            if attempt < MAX_RETRIES:
                if not explained:
                    log.log(logging.WARNING if attempt > 1 else logging.INFO, "twitter: GetXAPI: retry %d/%d in %.0fs: %s",
                            attempt, MAX_RETRIES, delay, last_exc or "no answer")
                await asyncio.sleep(delay)
        raise last_exc  # type: ignore[misc]

    async def lookup(self, ids: list[str]) -> tuple[dict[str, dict], set[str]]:
        """(the tweets it has among up to BATCH ids, the ids it says it can't return: deleted, protected or suspended)."""
        body = (await self.get(LOOKUP, {"tweet_ids": ",".join(ids)})).get("data") or {}
        return {t["id"]: t for t in getx_tweets(body.get("tweets"))}, {str(tid) for tid in body.get("not_found") or []}


GETX_ERRORS = (GetxError, aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError, TypeError, AttributeError)


def getx_tweets(found) -> list[dict]:
    """The tweets in an answer from GetXAPI, whose fields are twitterapi.io's. X writes &, < and > as HTML."""
    def plain(t: dict) -> dict:
        text = str(t.get("text") or "").replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
        return {**t, "text": text, **{k: plain(t[k]) for k in ("retweeted_tweet", "quoted_tweet") if isinstance(t.get(k), dict)}}

    return [{**plain(t), "id": str(t["id"])} for t in found or [] if isinstance(t, dict) and str(t.get("id") or "").isdigit()]


def _tweet_markdown(t: dict) -> tuple[dict, str]:
    author = t.get("author") or {}
    user = author.get("userName") or "unknown"
    name = author.get("name")
    url = t.get("url") or f"https://x.com/{user}/status/{t['id']}"
    lines = [f"**{name} (@{user})**" if name else f"**@{user}**", "", t.get("text") or ""]
    for key, label in (("retweeted_tweet", "Retweeted"), ("quoted_tweet", "Quoting")):
        inner = t.get(key) or {}
        if inner.get("text"):
            inner_user = (inner.get("author") or {}).get("userName") or "unknown"
            quoted = "\n".join(f"> {ln}" for ln in inner["text"].splitlines())
            lines += ["", f"{label} @{inner_user}:", "", quoted]
    first_line = (t.get("text") or "").strip().splitlines()[0][:100] if (t.get("text") or "").strip() else ""
    meta = {
        "url": url,
        "source": "tweet",
        "title": f"@{user}: {first_line}",
        "author": f"{name} (@{user})" if name else f"@{user}",
        "date": t.get("createdAt"),
        "site": "x.com",
    }
    return meta, "\n".join(lines)


class Saver:
    """Writes tweets that come from somewhere other than a link you saved (a file, or an account's
    timeline), each once, keyed by its ID, so a username that changed later still finds the same
    document. A tweet already saved, or deleted on purpose, is left alone. One that's known but
    still waiting or failed (such as not_in_scry) gets the text."""

    def __init__(self, store: Store):
        self.store = store
        self.waiting: set[str] = set()
        self.settled: set[str] = set()
        for key, status in store.db.execute("SELECT doc_key, status FROM urls WHERE doc_key LIKE 'tweet:%'"):
            (self.waiting if status in ("pending", "failed") else self.settled).add(key)
        self.waiting -= self.settled

    def has(self, tweet_id: str) -> bool:
        return f"tweet:{tweet_id}" in self.settled

    def save(self, tweets: Iterable[dict], source: str) -> int:
        """Tweets in the shape _tweet_markdown reads, GetXAPI's. Returns how many were written."""
        tweets = [t for t in tweets if str(t.get("id") or "").isdigit()]
        new = []
        for t in tweets:
            key = f"tweet:{t['id']}"
            if key not in self.waiting and key not in self.settled:
                user = (t.get("author") or {}).get("userName")
                r = route(t.get("url") or f"https://x.com/{user or 'i/web'}/status/{t['id']}")
                if r is None or r.doc_key != key:  # an address that isn't this tweet's: use the plain one
                    r = route(f"https://x.com/i/web/status/{t['id']}")
                new.append(r)
        # into the manifest first, so each document below has its rows to record against. No tweet here is
        # in it yet, so they're queued without add's look through the whole manifest, which a timeline
        # saved a page at a time would repeat thousands of times
        self.store.queue(new)
        self.waiting.update(r.doc_key for r in new)
        written = 0
        for t in tweets:
            key = f"tweet:{t['id']}"
            if key in self.settled:
                continue
            meta, body = _tweet_markdown(t)
            meta["source"] = source
            chars = self.store.write_doc(key, meta, body)
            self.store.record(key, "ok", chars=chars, final_url=meta["url"], http_status=200)
            self.waiting.discard(key)
            self.settled.add(key)
            written += 1
        return written


def _ids_sql(ids) -> str:
    return ",".join(i for i in ids if i.isdigit())


class ScryTweets:
    """Scry's tweets, asked for a batch at a time until the run's money for them is spent or Scry's
    daily limit on tweets is reached."""

    def __init__(self, client: ScryClient, max_dollars: float = SCRY_DOLLARS):
        self.client = client
        self.max_dollars = max_dollars
        self.stop_at = ScryClient.spent_nanodollars + int(max_dollars * 1e9)
        self.batch = SCRY_BATCH
        self.refused = 0
        self.saturated = False

    @property
    def spent(self) -> bool:
        return self.saturated or ScryClient.spent_nanodollars >= self.stop_at

    @property
    def limit(self) -> str:
        """The limit that stopped Scry, for the log."""
        return "Scry's daily limit on tweets" if self.saturated else f"the ${self.max_dollars:g} limit for Scry"

    def saturates(self, e: ScryError) -> bool:
        """Whether the error is Scry's daily limit, which ends Scry's part in the run as the money running out does."""
        if e.code == SCRY_SATURATED:
            self.saturated = True
        return e.code == SCRY_SATURATED

    async def rows(self, ids: list[str], author_id: str | None = None) -> tuple[dict[str, dict], list[str]]:
        """(a row for each tweet Scry has, the ids not asked about because the money or the daily limit ran out).
        `author_id`: the ids are all this account's, which Scry then finds far more cheaply."""
        found: dict[str, dict] = {}
        todo = [i for i in ids if i.isdigit()]
        where = f"author_id = {author_id} AND " if author_id else ""
        while todo and not self.spent:
            batch = todo[: self.batch]
            try:
                got = await self.client.query(
                    f"SELECT {SCRY_COLUMNS} FROM twitter.tweets WHERE {where}tweet_id IN ({','.join(batch)})"
                    f" GROUP BY tweet_id LIMIT {len(batch)}", max_seconds=120)
            except ScryError as e:
                if self.saturates(e):
                    break
                if e.code != SCRY_TOO_MUCH:
                    raise
                if len(batch) > 1:  # too much text for one answer: ask for less
                    self.batch = len(batch) // 2
                    continue
                try:  # one tweet too long for an answer, as an X article can be
                    found.update((r["id"], r) for r in await self._in_pieces(batch[0], where))
                except ScryError as again:
                    if self.saturates(again):
                        break
                    self.refused += 1
                    if again.code != SCRY_TOO_MUCH or self.refused >= SCRY_REFUSALS:  # it isn't the size of one tweet, then
                        raise
                    log.warning("twitter: Scry won't send tweet %s; skipped", batch[0])
                todo = todo[1:]
                continue
            self.refused = 0
            self.batch = min(SCRY_BATCH, self.batch + 5)
            found.update((r["id"], r) for r in got)
            todo = todo[len(batch):]
        return found, todo

    async def _in_pieces(self, tweet_id: str, where: str) -> list[dict]:
        """A tweet too long for one answer: everything but its text and its article, then those a piece at a time."""
        one = f"FROM twitter.tweets WHERE {where}tweet_id IN ({tweet_id}) GROUP BY tweet_id LIMIT 1"
        rows = await self.client.query(f"SELECT {SCRY_FACTS} {one}", max_seconds=120)
        for name, found in SCRY_TEXTS.items() if rows else ():
            pieces: list[str] = []
            while not pieces or len(pieces[-1]) == SCRY_PIECE:
                got = await self.client.query(
                    f"SELECT substringUTF8({found}, {len(pieces) * SCRY_PIECE + 1}, {SCRY_PIECE}) AS piece {one}", max_seconds=120)
                pieces.append(got[0]["piece"] if got else "")
            rows[0][name] = "".join(pieces)
        return rows


async def _from_scry(scry: ScryTweets, ids: list[str],
                     author: tuple[str, str, str | None] | None = None) -> tuple[dict[str, dict], list[str]]:
    """(tweets from Scry's archive in GetXAPI's shape, so one renderer serves both; the ids
    not asked about because the money or the daily limit ran out). `author`: (id, username, name)
    when the ids are all one account's."""
    tweets, left = await scry.rows(ids, author[0] if author else None)
    quoted, unasked = await scry.rows(sorted({t["quoted_id"] for t in tweets.values() if t["quoted_id"] != "0"} - tweets.keys()))
    if unasked:  # Scry stopped between the two: a tweet waits rather than lose what it quotes
        cut = set(unasked)
        left = [*left, *(tid for tid, t in tweets.items() if t["quoted_id"] in cut)]
        tweets = {tid: t for tid, t in tweets.items() if t["quoted_id"] not in cut}
    everything = {**quoted, **tweets}
    # some observations carry the author's id but not the handle
    blank = sorted({t["author_id"] for t in everything.values() if not t["author_handle"]} - ({author[0]} if author else set()))
    names: dict[str, tuple[str, str]] = {}
    unnamed: set[str] = set()  # authors the daily limit came before
    for i in range(0, len(blank), SCRY_NAMES):
        if scry.saturated:
            unnamed = set(blank[i:])
            break
        try:
            names.update(await scry_names(scry.client, blank[i : i + SCRY_NAMES]))
        except ScryError as e:
            if not scry.saturates(e):
                raise
            unnamed = set(blank[i:])
            break
    if unnamed:  # and a tweet waits rather than lose who wrote it, or who wrote what it quotes
        held = {tid for tid, t in tweets.items()
                if t["author_id"] in unnamed or everything.get(t["quoted_id"], {}).get("author_id") in unnamed}
        left = [*left, *held]
        tweets = {tid: t for tid, t in tweets.items() if tid not in held}

    def who(t: dict) -> dict:
        if author and t["author_id"] == author[0]:
            handle, name = author[1], author[2] or t["author_display_name"]
        elif t["author_handle"]:
            handle, name = t["author_handle"], t["author_display_name"]
        else:
            handle, name = names.get(t["author_id"], ("", ""))
        return {"userName": handle or None, "name": name or None}

    out = {}
    for tid, t in tweets.items():
        text = t["text"]
        if t["article_title"]:  # an X article: keep its body, not just the link
            text += f"\n\n## {t['article_title']}\n\n{t['article_text']}".rstrip()
        a = who(t)
        q = everything.get(t["quoted_id"])
        out[tid] = {
            "id": tid,
            "text": text,
            "createdAt": (t["created"] or "")[:19] or None,  # drop the zero microseconds; a rare tweet has no time
            "url": f"https://x.com/{a['userName'] or 'i/web'}/status/{tid}",
            "author": a,
            "quoted_tweet": {"text": q["text"], "author": who(q)} if q else None,
        }
    return out, left


async def scry_names(client: ScryClient, author_ids: list[str]) -> dict[str, tuple[str, str]]:
    """{author id: (username, name)} as Scry last saw them."""
    return {r["author_id"]: (r["handle"], r["name"]) for r in await client.query(
        "SELECT toString(author_id) AS author_id, argMax(handle, observed_on) AS handle,"
        " argMax(display_name, observed_on) AS name FROM twitter.users"
        f" WHERE author_id IN ({_ids_sql(author_ids)}) AND handle != ''"
        f" GROUP BY author_id LIMIT {len(author_ids)}", max_seconds=120)} if author_ids else {}


async def _from_getxapi(api: GetxApi, ids: list[str]) -> AsyncIterator[tuple[dict[str, dict], set[str]]]:
    """Each answer as it comes, since it's paid for: (tweets found, ids GetXAPI says it can't return).
    An id in neither, in any of them, wasn't answered for, and waits."""
    todo = [ids[i : i + BATCH] for i in range(0, len(ids), BATCH)]
    while todo and not api.refused:
        batch = todo.pop(0)
        try:
            answer = await api.lookup(batch)
        except GETX_ERRORS as e:
            if "invalid id" not in getattr(e, "message", "").lower():
                if not api.refused:
                    log.error("twitter: GetXAPI couldn't look up %d tweets, so they wait: %s", len(batch), e)
            elif len(batch) > 1:  # one id it can't read fails the whole batch, unbilled: find it
                todo[:0] = [batch[: len(batch) // 2], batch[len(batch) // 2 :]]
            else:
                yield {}, set(batch)
            continue
        yield answer


async def run_twitter(store: Store, use_scry: bool = True, accounts: Iterable[str] = (),
                      scry_dollars: float = SCRY_DOLLARS, api_dollars: float = 5.0) -> None:
    """`accounts`: usernames whose every tweet is wanted, taken before the tweets that are waiting."""
    scry_key, api_key = load_key() if use_scry else None, os.environ.get(KEY_ENV)
    accounts = list(accounts)
    async with aiohttp.ClientSession() as session:
        scry = ScryTweets(ScryClient(session, scry_key), scry_dollars) if scry_key else None
        api = GetxApi(session, api_key) if api_key else None
        if accounts:
            from .accounts import run_accounts

            await run_accounts(store, accounts, scry, api, api_dollars)
        pending = store.pending("twitter")
        if not pending:
            return
        ids = [key.split(":", 1)[1] for key, _ in pending]
        if not scry and not api:
            log.warning("twitter: %s and %s not set; leaving %d tweets pending",
                        "Scry has no key" if use_scry else "Scry is turned off", KEY_ENV, len(ids))
            return
        await _look_up(store, ids, scry, api)


def _keep(store: Store, left: dict[str, None], tweets: dict[str, dict], source: str) -> int:
    """Save the tweets that are among those left to find, and take them off that list. Returns how many."""
    ids = [tid for tid in tweets if tid in left]
    for tid in ids:
        meta, body = _tweet_markdown(tweets[tid])
        meta["source"] = f"tweet:{source}"
        chars = store.write_doc(f"tweet:{tid}", meta, body)
        store.record(f"tweet:{tid}", "ok", chars=chars, final_url=meta["url"], http_status=200)
        del left[tid]
    store.commit()
    return len(ids)


async def _look_up(store: Store, ids: list[str], scry: ScryTweets | None, api: GetxApi | None) -> None:
    asked = in_scry = waiting = 0
    for start in range(0, len(ids), SLICE):
        part = ids[start : start + SLICE]
        if (api is None or api.refused) and (scry is None or scry.spent):
            waiting += len(ids) - start
            break
        left = dict.fromkeys(part)  # the tweets with no answer yet, in order
        unasked = set(part)  # what Scry wasn't asked about, or didn't answer
        if scry:
            try:
                tweets, not_asked = await _from_scry(scry, part)
                unasked = set(not_asked)
                asked += len(part) - len(unasked)
                in_scry += _keep(store, left, tweets, "scry")
            except ScryError as e:
                log.error("twitter: Scry lookup failed: %s", e)
                scry = None  # for the rest of the run
        if left and api and not api.refused:
            wanted, had, gone = len(left), 0, 0
            log.info("twitter: looking up %d tweets on GetXAPI, %d in each request", wanted, BATCH)
            async for tweets, cannot in _from_getxapi(api, list(left)):
                had += _keep(store, left, tweets, "getxapi")
                for tid in cannot & left.keys():
                    store.record(f"tweet:{tid}", "failed", "not_found")  # deleted, protected or suspended
                    del left[tid]
                    gone += 1
                store.commit()
            log.info("twitter: saved %d of these %d tweets from GetXAPI. It can't return %d, as they were deleted or their account"
                     " is protected or suspended%s", had, wanted, gone, f". It gave no answer about {len(left)}" if left else "")
        for tid in left:
            if not api and tid not in unasked:
                store.record(f"tweet:{tid}", "failed", "not_in_scry")
            else:
                waiting += 1
        store.commit()
    if asked:
        log.info("twitter: %d of %d tweets found in Scry's archive", in_scry, asked)
    if scry and scry.spent and waiting and not api:
        log.warning("twitter: reached %s; %d tweets wait for the next run", scry.limit, waiting)
    elif waiting:
        log.log(logging.WARNING if api else logging.INFO, "twitter: %d tweets wait for the next run", waiting)
    if in_scry < asked and not api:
        log.info("twitter: %d tweets not in Scry; set %s to look them up on GetXAPI", asked - in_scry, KEY_ENV)
