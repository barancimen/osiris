"""Every tweet of the accounts named in lists, one username per line.

A list is accounts.txt at the top of a folder of tweet files (tweetdb.py), or a file of any name given
with --twitter-accounts. Other .txt files in those folders are skipped. Each run of the twitter lane
takes what is new since the run before, from whichever of these is turned on:

1. Scry, when it has a key: the tweets its archive holds for the account, some of them deleted
   since, oldest first. Tweets already saved aren't asked for again, and a run stops asking once
   Scry has cost --scry-tweets-max-dollars.
2. GetXAPI, when GETXAPI_KEY is set, for the rest: first every account's timeline, replies and
   retweets included, newest first, down to where the last finished walk began or as far back as X
   shows it (about 3,200 tweets), then a search for everything older. It bills per request, so each
   page is saved before the next is asked for, and a run stops once it has spent about
   --getxapi-max-dollars. The next run carries on from there.

The search goes by tweet id (max_id), not by cursor: GetXAPI warns that X's own cursors repeat
themselves or stop early some ten pages into a search. A search that finds nothing has reached the
account's first tweet only if it still finds the last tweet it gave. If it doesn't, the next run
goes on from there. X's search leaves out retweets older than a week or so. Scry has those, often
with the original cut short, so with both on they're looked up whole on GetXAPI by their ids.

With Scry alone, what it holds of an account is whatever it happened to see, so it's also asked to
collect the account: it then walks back through the account's latest 3,200 or so tweets in its own
time and looks again every day, and later runs take what that adds. With neither, the accounts are
skipped. How far each account has got is kept in the manifest's twitter_accounts table.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import aiohttp

from .scry import ScryError, sql_list
from .store import Store, now_iso
from .twitter import (BATCH, GETX_ERRORS, KEY_ENV, LOOKUP_NANODOLLARS, GetxApi, GetxError, Saver, ScryTweets, _from_scry,
                      getx_tweets, scry_names)

log = logging.getLogger(__name__)

LIST_NAME = "accounts.txt"  # in a folder, the one file read as a list, and only at its top
LIST_MAX_BYTES = 1 << 20  # a longer file isn't a list of usernames
LINE = re.compile(r"(?:(?:https?://)?(?:www\.|mobile\.)?(?:x|twitter)\.com/)?@?([A-Za-z0-9_]{1,15})/?(?:\?\S*)?", re.I)
NOT_ACCOUNTS = {"home", "i", "search", "explore", "settings", "notifications", "messages", "compose", "intent",
                "share", "hashtag", "login", "signup"}  # x.com's own pages
STATE = ("checked_at", "api_newest", "api_cursor", "api_top", "api_low", "old_below", "old_above", "old_found",
         "scry_after", "scry_count")
API_DOLLARS = 5.0
TIMELINE = "/twitter/user/tweets_and_replies"
TIMELINE_NANODOLLARS = 1_000_000  # GetXAPI: $0.001 a page of up to 20 tweets, whatever is on it
SEARCH = "/twitter/tweet/advanced_search_v2"  # not advanced_search, which turned away 95% of requests in December 2026
SEARCH_NANODOLLARS = 1_500_000  # $0.0015 a page of up to 20
SEARCH_CHECK = "from:NASA"  # a search that always has tweets to find, unless searching itself isn't working
CUT = re.compile(r"…(\s*https://t\.co/\w+)?\s*$")  # how a text that Scry has only the beginning of ends
PROGRESS_EVERY = 30.0  # seconds between lines saying how far a long walk has got
SCRY_HANDLES = 200  # usernames looked up at once
SCRY_PAGE = 1000  # tweet ids listed at once: about 25 KB, inside what Scry lets out per query
SCRY_WATCH = "twitter_watch"  # Scry's tool for collecting accounts
SCRY_WATCH_BATCH = 100  # usernames it takes at once
SCRY_WATCH_EVERY = 86400  # seconds between Scry's own looks at an account, once it has walked its timeline


# -- the lists -----------------------------------------------------------------------------------

class NotAList(ValueError):
    def __init__(self, message: str, names: int = 0):
        super().__init__(message)
        self.names = names  # usernames read before the line that isn't one: some means a list with a slip in it


def parse_list(text: str) -> list[str]:
    """The usernames in a list, without the @. Every line has to be a username, an @username or a
    profile link, blank lines and # comments aside: NotAList names the first line that isn't."""
    names = []
    for n, line in enumerate(text.splitlines(), 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        m = LINE.fullmatch(line)
        if not m or m.group(1).lower() in NOT_ACCOUNTS:
            raise NotAList(f"line {n} isn't a username: {line[:60]}", len(names))
        names.append(m.group(1))
    return names


def read_list(path: Path, parse: Callable[[str], list[str]] = parse_list, what: str = "usernames") -> list[str]:
    """NotAList if the file isn't a list of usernames, or of what `parse` reads. A file with anything
    else in it, such as a README, is left alone as a whole rather than looked up at a price."""
    try:
        if path.stat().st_size > LIST_MAX_BYTES:
            raise NotAList(f"it's too long to be a list of {what}")
        return parse(path.read_text(encoding="utf-8-sig"))
    except UnicodeDecodeError:
        raise NotAList("it isn't text") from None
    except OSError as e:
        raise NotAList(e.strerror or str(e)) from None


def find_lists(paths: list[Path], name: str = LIST_NAME) -> list[Path]:
    """The files given, whatever their names, and accounts.txt (or `name`) at the top of each folder given."""
    found = set()
    for p in paths:
        f = p if p.is_file() else p / name
        if f.is_file():
            found.add(f)
    return sorted(found)


def listed(paths: list[Path], quiet: bool = False, list_name: str = LIST_NAME,
           parse: Callable[[str], list[str]] = parse_list, what: str = "accounts") -> list[str]:
    """The usernames (or what `parse` reads) in every list under these paths, each once, as first written."""
    names: dict[str, str] = {}
    for f in find_lists(paths, list_name):
        try:
            for name in read_list(f, parse, what):
                names.setdefault(name.lower(), name)
        except NotAList as e:
            if not quiet:  # loudly if it began as a list: a slip in one line leaves out everything in it
                log.log(logging.WARNING if e.names else logging.INFO, "%s: not read as a list of %s: %s", f, what, e)
    return list(names.values())


# -- how far each account has got ----------------------------------------------------------------

def _state(store: Store, handle: str) -> dict:
    row = store.db.execute(f"SELECT {', '.join(STATE)} FROM twitter_accounts WHERE handle = ?", (handle.lower(),)).fetchone()
    return dict(zip(STATE, row or (None,) * len(STATE)))


def _remember(store: Store, handle: str, **fields) -> None:
    store.db.execute("INSERT OR IGNORE INTO twitter_accounts (handle) VALUES (?)", (handle.lower(),))
    store.db.execute(f"UPDATE twitter_accounts SET {', '.join(f'{c} = ?' for c in fields)} WHERE handle = ?",
                     (*fields.values(), handle.lower()))


# -- GetXAPI -------------------------------------------------------------------------------------

class Budget:
    """What a run may spend on accounts at GetXAPI, counted from its prices."""

    def __init__(self, dollars: float):
        self.dollars = dollars
        self.used = 0  # nanodollars

    @property
    def spent(self) -> bool:
        return self.used >= int(self.dollars * 1e9)

    def charge(self, nanodollars: int) -> None:
        self.used += nanodollars


class Walk:
    """What GetXAPI has given of one account in this run, for the log and for where to stop."""

    def __init__(self, store: Store, saver: Saver, api: GetxApi, budget: Budget, handle: str):
        self.store, self.saver, self.api, self.budget, self.handle = store, saver, api, budget, handle
        self.read = self.saved = 0
        self.said_at = time.monotonic()

    def __str__(self) -> str:
        return f"{self.saved:,} tweets saved from GetXAPI, of {self.read:,} it sent"

    async def page(self, path: str, params: dict, price: int) -> tuple[list[dict], dict]:
        """(the account's own tweets on a page, the answer they came in)."""
        data = await self.api.get(path, params)
        self.budget.charge(price)
        tweets = [t for t in getx_tweets(data.get("tweets"))
                  if str((t.get("author") or {}).get("userName") or "").lower() == self.handle.lower()]
        self.read += len(tweets)
        return tweets, data

    def keep(self, tweets: list[dict], **state) -> None:
        """Write a page, then where the walk is."""
        self.saved += self.saver.save(tweets, "tweet:getxapi")
        _remember(self.store, self.handle, **state)
        self.store.commit()
        if tweets and time.monotonic() - self.said_at >= PROGRESS_EVERY:
            self.said_at = time.monotonic()
            log.info("twitter: @%s: %s so far, back to %s", self.handle, self, _day(tweets[-1]))

    def out_of_money(self) -> bool:
        if self.budget.spent and self.read:
            log.warning("twitter: @%s: reached the $%g limit for GetXAPI after %s; the next run carries on",
                        self.handle, self.budget.dollars, self)
        return self.budget.spent


def _day(tweet: dict) -> str:
    """The day a tweet was posted, for saying how far back a walk has got."""
    try:
        return datetime.strptime(tweet.get("createdAt") or "", "%a %b %d %H:%M:%S %z %Y").strftime("%Y-%m-%d")
    except ValueError:
        return str(tweet.get("createdAt") or "an unknown date")


def _day_of_id(tweet_id: int) -> str:
    """The day a tweet was posted, which its id holds since November 2010."""
    day = datetime.fromtimestamp(((tweet_id >> 22) + 1288834974657) / 1000, timezone.utc).strftime("%Y-%m-%d")
    return "November 2010" if day <= "2010-11-04" else day


async def _timeline(walk: Walk) -> bool:
    """Save what's new on the account's timeline. False if it had to stop before the end."""
    resumed = bool(_state(walk.store, walk.handle)["api_cursor"])
    done = await _down_the_timeline(walk)
    if done and resumed:  # that finished a walk an earlier run began: now what has been posted since it began
        done = await _down_the_timeline(walk)
    return done


async def _down_the_timeline(walk: Walk) -> bool:
    """One walk down the timeline: from the top, or from where a walk that was cut short stopped, to
    where the last finished walk began. If X stops showing it before that, what's below is left to
    _older. A page isn't in order, as a reply brings the tweets before it in its conversation, so what's
    certain after a page is only that everything above its newest tweet has been taken."""
    state = _state(walk.store, walk.handle)
    newest, top, low, cursor = state["api_newest"] or 0, state["api_top"] or 0, state["api_low"] or 0, state["api_cursor"] or ""
    cursors, sent = {cursor}, set()
    while not walk.out_of_money():
        try:
            tweets, data = await walk.page(TIMELINE, {"userName": walk.handle, **({"cursor": cursor} if cursor else {})},
                                           TIMELINE_NANODOLLARS)
        except GetxError as e:
            if not low or not cursor or e.status not in (400, 404):
                raise
            log.warning("twitter: @%s: GetXAPI no longer takes the place this walk had got to, so the rest comes from its "
                        "search, which has no old retweets", walk.handle)
            tweets, data = [], {}
        ids = {int(t["id"]) for t in tweets}
        fresh = ids - sent
        sent |= ids
        top, low = max([top, *ids]), max(ids, default=low)
        cursor = data.get("next_cursor") or ""
        if not low:  # nothing at all: an account that hasn't posted, or an answer gone wrong
            log.info("twitter: @%s: GetXAPI has no tweets of this account", walk.handle)
            return True
        finished = {"api_newest": max(newest, top), "api_cursor": None, "api_top": None, "api_low": None}
        if newest and low <= newest:  # the last finished walk has the rest
            walk.keep(tweets, **finished)
            return True
        if not fresh or not data.get("has_more") or not cursor or cursor in cursors:  # as far as X shows it
            above = min(newest, state["old_above"] or 0) if state["old_below"] else newest  # with what an earlier walk left
            walk.keep(tweets, **finished, old_below=low, old_above=above, old_found=None)
            return True
        cursors.add(cursor)
        walk.keep(tweets, api_cursor=cursor, api_top=top, api_low=low)
    return False


class SearchDown(ValueError):
    """The search finds nothing at all, for any account."""


async def _search(walk: Walk, below: int, above: int) -> list[dict]:
    """The account's newest tweets from id `below` down, but none as old as `above`."""
    tweets, _ = await walk.page(SEARCH, {"q": f"from:{walk.handle} max_id:{below}" + (f" since_id:{above}" if above else ""),
                                         "product": "Latest"}, SEARCH_NANODOLLARS)
    asked_for = [t for t in tweets if int(t["id"]) <= below]
    if tweets and not asked_for:
        raise ValueError("GetXAPI's search sent other tweets than it was asked for")
    return asked_for


async def _search_works(walk: Walk) -> bool:
    data = await walk.api.get(SEARCH, {"q": SEARCH_CHECK, "product": "Latest"})
    walk.budget.charge(SEARCH_NANODOLLARS)
    return bool(getx_tweets(data.get("tweets")))


async def _older(walk: Walk) -> bool:
    """Search for the account's tweets that its timeline didn't reach, newest first, each page asked for
    by the oldest id of the one before. False if it had to stop before the end."""
    state = _state(walk.store, walk.handle)
    below, above, found = state["old_below"] or 0, state["old_above"] or 0, state["old_found"]
    while below > above:
        if walk.out_of_money():
            return False
        tweets = await _search(walk, below, above)
        if not tweets:  # the end, or a search that isn't working: ask again, along with the tweet it gave last
            tweets = await _search(walk, below + 2 if found else below, above)  # that one is at below + 1
            if not tweets:
                if not await _search_works(walk):
                    raise SearchDown("its search finds nothing at the moment, whatever it's asked for")
                if found:  # that tweet may have been deleted, so the next run believes the same answer
                    walk.keep([], old_found=None)
                    raise ValueError("its search found no more tweets, nor the last one it gave, so there may be older ones")
        ids = [i for t in tweets if (i := int(t["id"])) <= below]
        if not ids:
            break
        below, found = min(ids) - 1, 1
        walk.keep(tweets, old_below=below, old_found=found)
    if not above:  # otherwise it got to where an earlier walk began
        log.info("twitter: @%s: X's search has nothing of this account from before %s", walk.handle, _day_of_id(below + 1))
    walk.keep([], old_below=None, old_above=None, old_found=None)
    return True


async def _whole(api: GetxApi, budget: Budget, tweets: dict[str, dict]) -> dict[str, dict]:
    """The tweets among these from Scry whose text was cut short, whole, as far as GetXAPI has them.
    Scry has most retweets that way, and never the original."""
    cut = [tid for tid, t in tweets.items() if CUT.search(t["text"])]
    whole: dict[str, dict] = {}
    for i in range(0, len(cut), BATCH):
        if api.refused or budget.spent:
            break
        try:
            found, _ = await api.lookup(cut[i : i + BATCH])
        except GETX_ERRORS as e:
            log.info("twitter: GetXAPI couldn't complete %d tweets that Scry has cut short: %s", len(cut) - i, e)
            break
        budget.charge(LOOKUP_NANODOLLARS)
        whole.update(found)
    return whole


# -- Scry ----------------------------------------------------------------------------------------

async def _scry_authors(scry: ScryTweets, handles: list[str]) -> dict[str, tuple[str, str, str | None]]:
    """{lowercase username: (account id, username, name)} for the accounts Scry has tweets from."""
    ids: dict[str, str] = {}
    shared = set()
    for i in range(0, len(handles), SCRY_HANDLES):
        batch = [h.lower() for h in handles[i : i + SCRY_HANDLES]]
        for r in await scry.client.query(
                "SELECT author_handle_lc AS handle, toString(author_id) AS author_id FROM twitter.author_handles"
                f" WHERE author_handle_lc IN ({sql_list(batch)}) ORDER BY last_seen DESC LIMIT {5 * len(batch)}"):
            if ids.setdefault(r["handle"], r["author_id"]) != r["author_id"]:
                shared.add(r["handle"])
    for handle in sorted(shared):
        log.info("twitter: more than one account has posted as @%s; taking the one that did so last", handle)
    names: dict[str, tuple[str, str]] = {}
    wanted = sorted(set(ids.values()))
    for i in range(0, len(wanted), SCRY_HANDLES):
        names.update(await scry_names(scry.client, wanted[i : i + SCRY_HANDLES]))
    typed = {h.lower(): h for h in handles}  # the name it goes by now, if Scry knows: a list can hold an earlier one
    return {handle: (aid, names.get(aid, ("", ""))[0] or typed[handle], names.get(aid, ("", ""))[1] or None)
            for handle, aid in ids.items() if handle in typed}


async def _collect(scry: ScryTweets, handles: list[str]) -> dict[str, dict]:
    """Ask Scry to collect the accounts it isn't collecting for this key yet. It only takes accounts
    it has met. Returns {lowercase username: how its collecting stands}, where history_walked_at is
    when the walk back through the timeline finished, and nothing while it's still going."""
    row = lambda found: (str(found.get("handle") or "").lower(), found)
    standing = dict(map(row, (await scry.client.tool(SCRY_WATCH, {"action": "list"})).get("rows") or []))
    new = [h for h in handles if h.lower() not in standing]
    for i in range(0, len(new), SCRY_WATCH_BATCH):
        answer = await scry.client.tool(SCRY_WATCH, {"action": "watch", "handles": new[i : i + SCRY_WATCH_BATCH],
                                                     "cadence_secs": SCRY_WATCH_EVERY})
        standing.update(map(row, answer.get("rows") or []))
    begun = sum(standing.get(h.lower(), {}).get("status") == "watching" for h in new)
    if begun:
        log.info("twitter: asked Scry to collect %s: it walks back through an account's latest 3,200 or so tweets in its "
                 "own time, and later runs take what that adds", _accounts(begun))
    if any(standing.get(h.lower(), {}).get("status") == "at_cap" for h in new):
        log.warning("twitter: Scry is collecting as many accounts for this key as it allows, so it took no more")
    return standing


async def _archive(store: Store, saver: Saver, scry: ScryTweets, handle: str, author: tuple[str, str, str | None],
                   api: GetxApi | None, budget: Budget) -> bool:
    """Save the tweets Scry's archive has for the account and that aren't saved yet, oldest first.
    False if the money for Scry or its daily limit on tweets ran out before the end."""
    aid = author[0]
    state = _state(store, handle)
    after, count = state["scry_after"] or 0, state["scry_count"] or 0
    if after:  # Scry finds older tweets as it goes on: if it has more up to there than last time, look again
        had = await scry.client.query(f"SELECT uniqExact(tweet_id) AS n FROM twitter.tweets_by_author"
                                      f" WHERE author_id = {aid} AND tweet_id <= {after} LIMIT 1")
        if int(had[0]["n"]) != count:
            after = count = 0
    saved = 0
    while not scry.spent:
        try:
            ids = [r["id"] for r in await scry.client.query(
                f"SELECT toString(tweet_id) AS id FROM twitter.tweets_by_author WHERE author_id = {aid}"
                f" AND tweet_id > {after} GROUP BY tweet_id ORDER BY tweet_id LIMIT {SCRY_PAGE}")]
        except ScryError as e:
            if not scry.saturates(e):
                raise
            break
        tweets, left = await _from_scry(scry, [i for i in ids if not saver.has(i)], author)
        if api:
            saved += saver.save((await _whole(api, budget, tweets)).values(), "tweet:getxapi")
        saved += saver.save(tweets.values(), "tweet:scry")  # leaves alone the ones just saved whole
        reached = min(map(int, left)) - 1 if left else int(ids[-1]) if ids else after
        count += sum(int(i) <= reached for i in ids)
        after = reached
        _remember(store, handle, scry_after=after, scry_count=count)
        store.commit()
        if left:
            break
        if len(ids) < SCRY_PAGE:
            log.info("twitter: @%s: %s tweets saved from Scry's archive, which has %s", handle, f"{saved:,}", f"{count:,}")
            return True
    log.warning("twitter: @%s: reached %s after %s tweets; the next run carries on", handle, scry.limit, f"{saved:,}")
    return False


# -- both ----------------------------------------------------------------------------------------

def _accounts(n: int) -> str:
    return f"{n:,} account{'' if n == 1 else 's'}"


async def run_accounts(store: Store, handles: list[str], scry: ScryTweets | None, api: GetxApi | None,
                       api_dollars: float = API_DOLLARS) -> None:
    if not scry and not api:
        log.warning("twitter: %s skipped: %s isn't set, and Scry has no key or is turned off", _accounts(len(handles)), KEY_ENV)
        return
    log.info("twitter: taking the tweets of %s from %s", _accounts(len(handles)),
             " and then ".join(name for name, on in (("Scry", scry), ("GetXAPI", api)) if on))
    saver = Saver(store)
    authors: dict[str, tuple[str, str, str | None]] = {}
    if scry:
        try:
            authors = await _scry_authors(scry, handles)
        except ScryError as e:
            log.error("twitter: Scry couldn't look the accounts up: %s", e)
            scry = None
    collecting: dict[str, dict] | None = None  # None: Scry wasn't asked to collect anything
    if scry and not api:  # Scry is all there is: have it collect the accounts, not only hand over what it has
        try:
            collecting = await _collect(scry, handles)
        except ScryError as e:
            log.info("twitter: Scry couldn't be asked to collect the accounts, so this run takes what it has: %s", e)
    budget = Budget(api_dollars)
    left: list[tuple[Walk, bool]] = []  # accounts with older tweets still to be searched for, and whether the rest is done
    unfinished = 0
    down = False  # GetXAPI didn't answer at all

    async def ask(step: Callable, walk: Walk) -> bool:
        """One step of a walk. False if it has to be carried on in the next run."""
        nonlocal down
        try:
            return await step(walk)
        except GETX_ERRORS as e:
            status = getattr(e, "status", None)
            if status in (403, 404, 410):  # no such account, or a protected or suspended one
                log.warning("twitter: @%s: GetXAPI says: %s", walk.handle, getattr(e, "message", e))
                return True
            down = isinstance(e, (aiohttp.ClientError, asyncio.TimeoutError, SearchDown)) or status == 429 or (status or 0) >= 500
            if not api.refused:
                log.error("twitter: @%s: GetXAPI failed, so the next run tries again: %s", walk.handle, e)
            return False

    try:
        for n, handle in enumerate(handles):
            if (not api or api.refused or budget.spent) and (not scry or scry.spent):
                unfinished += len(handles) - n
                break
            done = True
            if scry:
                author = authors.get(handle.lower())
                try:
                    if author:
                        done = await _archive(store, saver, scry, handle, author, api, budget)
                    elif not api:
                        log.info("twitter: @%s: Scry has never seen this account, so it has nothing of it and can't collect it", handle)
                    standing = (collecting or {}).get(handle.lower()) or {}
                    if not author or collecting is None:
                        pass
                    elif standing.get("status") != "watching":  # it has met the account, and still wouldn't
                        log.info("twitter: @%s: Scry has some of this account's tweets but wouldn't take it to collect (%s)",
                                 handle, str(standing.get("status") or "no answer").replace("_", " "))
                    elif not standing.get("history_walked_at"):
                        log.info("twitter: @%s: Scry is still walking back through this account, so later runs will find more", handle)
                except ScryError as e:
                    log.error("twitter: Scry failed on @%s, so it's left alone for the rest of this run: %s", handle, e)
                    scry, done = None, False
            if api:
                walk = Walk(store, saver, api, budget, handle)
                done = not api.refused and await ask(_timeline, walk) and done
                if walk.read:
                    log.info("twitter: @%s: %s", handle, walk)
                if _state(store, handle)["old_below"]:
                    left.append((walk, done))
                    continue
            if done:
                _remember(store, handle, checked_at=now_iso())
            unfinished += not done
            store.commit()
        # every account's newest tweets come before anyone's oldest, which can take a run's whole limit for one account
        down = False
        for n, (walk, done) in enumerate(left):
            if api.refused or budget.spent or down:  # its search can be down for days while its timelines work
                unfinished += len(left) - n
                break
            found = await ask(_older, walk)
            log.info("twitter: @%s: %s%s", walk.handle, walk, ", older ones included" if found else "")
            if found and done:
                _remember(store, walk.handle, checked_at=now_iso())
            unfinished += not (found and done)
            store.commit()
        if budget.used:
            log.info("twitter: the accounts cost about $%.4g at GetXAPI", budget.used / 1e9)
        if unfinished:
            log.warning("twitter: %s left for the next run", _accounts(unfinished))
    finally:
        store.commit()
