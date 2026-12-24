"""Every tweet of the accounts in a list, from Scry and from GetXAPI, each paid for once."""

import asyncio
import json
import logging
import re
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from osiris import accounts, review, scry as scry_api, twitter, ui
from osiris.route import doc_id, route
from osiris.scry import ScryClient, ScryError
from osiris.store import Store

ADA, BOB = "4001", "4002"  # account ids


@pytest.fixture
def store(tmp_path: Path):
    s = Store(tmp_path / "data")
    yield s
    s.close()


@pytest.fixture(autouse=True)
def no_real_services(monkeypatch):
    for key in ("SCRY_API_KEY", twitter.KEY_ENV):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(ScryClient, "spent_nanodollars", 0)
    monkeypatch.setattr(twitter, "RETRY_BACKOFF", 0)
    for service in ("BASE_URL", "API_URL", "TOOL_URL"):  # nothing listens there
        monkeypatch.setattr(twitter if service == "BASE_URL" else scry_api, service, "http://127.0.0.1:9")


def doc(store: Store, tid) -> tuple[dict, str] | None:
    return store.read_doc(doc_id(f"tweet:{tid}"))


def saved(store: Store) -> set[int]:
    return {int(key.split(":")[1]) for (key,) in store.db.execute("SELECT doc_key FROM urls WHERE status = 'ok'")}


def state(store: Store, handle: str) -> dict:
    return accounts._state(store, handle)


# -- the lists -----------------------------------------------------------------------------------

def test_a_list_is_usernames_one_per_line(tmp_path: Path):
    assert accounts.parse_list("# mine\n\nada\n@Bob  # a friend\nhttps://x.com/cy\ntwitter.com/Dee/\nhttps://twitter.com/eve?s=20\n") \
        == ["ada", "Bob", "cy", "Dee", "eve"]
    for line in ("ada lovelace", "https://example.com/ada", "a_name_longer_than_fifteen", "https://x.com/home", "ada/status/12345"):
        with pytest.raises(accounts.NotAList):
            accounts.parse_list(f"{line}\n")


def test_only_accounts_txt_at_the_top_of_a_folder_is_read(tmp_path: Path, caplog):
    (tmp_path / "sub").mkdir()
    (tmp_path / "accounts.txt").write_text("ada\nBob\nbob\n")
    (tmp_path / "people.txt").write_text("cy\n")
    (tmp_path / "sub" / "accounts.txt").write_text("dee\n")
    assert accounts.listed([tmp_path]) == ["ada", "Bob"]  # each once, whatever its capitals
    assert accounts.listed([tmp_path / "people.txt"]) == ["cy"]  # a list named outright can have any name
    (tmp_path / "accounts.txt").write_text("dee\neve adams\nfay\n")
    with caplog.at_level(logging.INFO):
        assert accounts.listed([tmp_path]) == []
    said = {r.levelname: r.getMessage() for r in caplog.records}
    assert "accounts.txt" in said["WARNING"] and "line 2" in said["WARNING"]


# -- GetXAPI, stood in for by a local server -------------------------------------------------------

def api_tweet(tid: int, user: str = "ada", text: str | None = None, **more) -> dict:
    return {"type": "tweet", "id": str(tid), "url": f"https://x.com/{user}/status/{tid}", "text": text or f"tweet {tid}",
            "createdAt": "Tue Dec 10 07:00:30 +0000 2024", "author": {"userName": user, "name": user.title()},
            "quoted_tweet": None, "retweeted_tweet": None, **more}


def tweets_of(user: str, newest: int, oldest: int) -> list[dict]:
    return [api_tweet(tid, user) for tid in range(newest, oldest - 1, -1)]


class Getxapi:
    """GetXAPI's timeline, search and lookup, `size` tweets a page. A timeline comes in the order its list is
    in and shows only the first `shown` tweets, and its cursor is the last tweet of the page before."""

    def __init__(self, timelines: dict[str, list[dict]], size: int = 3, shown: int = 10**6, repeats_at_the_end: bool = False):
        self.timelines, self.size, self.shown = timelines, size, shown
        self.repeats_at_the_end = repeats_at_the_end  # the last page comes back for ever, each time under a new cursor
        self.others: dict[str, dict] = {}  # tweets that only a lookup finds
        self.fails: dict[tuple, tuple[int, int]] = {}  # what is asked: (HTTP status, how many more times it fails)
        self.empty: list[str] = []  # searches that find nothing the next time they're made, whatever there is
        self.search_works = True  # if not, no search finds anything
        self.silent: set[str] = set()  # ids a lookup leaves out without saying it can't return them
        self.asked: list[tuple] = []
        self.limit = lambda: None  # what a request is refused with, if it comes too soon

    def _failed(self, *asked) -> web.Response | None:
        if too_soon := self.limit():
            return web.json_response({"error": too_soon}, status=429)
        self.asked.append(asked)
        for what in (asked, asked[:1]):
            status, times = self.fails.get(what, (0, 0))
            if times:
                self.fails[what] = (status, times - 1)
                return web.json_response({"error": "no", "retry_after": None}, status=status)
        return None

    async def timeline(self, request: web.Request) -> web.Response:
        assert request.headers["Authorization"] == "Bearer paid"
        assert request.query.get("cursor", "x")  # a first page is asked for without a cursor, not with an empty one
        handle, cursor = request.query["userName"].lower(), request.query.get("cursor", "")
        if failed := self._failed("timeline", handle, cursor):
            return failed
        if handle not in self.timelines:
            return web.json_response({"error": "User not found"}, status=404)
        timeline = self.timelines[handle][: self.shown]
        place, _, again = cursor.partition("r")
        start = next(n for n, t in enumerate(timeline, 1) if t["id"] == place) if place else 0
        tweets = timeline[start : start + self.size]
        more = len(timeline) > start + self.size
        following = tweets[-1]["id"] if tweets else ""
        if not more and self.repeats_at_the_end:
            tweets, more, following = timeline[-self.size:], True, f"{timeline[-1]['id']}r{int(again or 0) + 1}"
        return web.json_response({"userName": handle, "userId": "1", "tweet_count": len(tweets), "has_more": more,
                                  "next_cursor": following, "tweets": tweets})

    async def search(self, request: web.Request) -> web.Response:
        assert request.query["product"] == "Latest" and "cursor" not in request.query
        q = request.query["q"]
        if failed := self._failed("search", q):
            return failed
        if not self.search_works or q == accounts.SEARCH_CHECK:
            return web.json_response({"query": q, "tweets": [api_tweet(99, "NASA")] if self.search_works else []})
        m = re.fullmatch(r"from:(\w+) max_id:(\d+)(?: since_id:(\d+))?", q)
        found = sorted((t for t in self.timelines.get(m.group(1).lower(), ())
                        if int(m.group(3) or 0) < int(t["id"]) <= int(m.group(2)) and not t["retweeted_tweet"]), key=lambda t: -int(t["id"]))
        if q in self.empty:
            self.empty.remove(q)
            found = []
        return web.json_response({"query": q, "tweet_count": len(found[: self.size]), "has_more": bool(found), "next_cursor": "x",
                                  "tweets": found[: self.size]})

    async def lookup(self, request: web.Request) -> web.Response:
        ids = request.query["tweet_ids"].split(",")
        if failed := self._failed("lookup", tuple(ids)):
            return failed
        if len(ids) > 100 or any(int(tid) >= 2**63 for tid in ids):
            return web.json_response({"error": "Invalid id(s) in tweet_ids: 1 (numeric ids only)"}, status=400)
        has = {t["id"]: t for timeline in self.timelines.values() for t in timeline} | self.others
        return web.json_response({"status": "success", "msg": "success", "data": {
            "tweets": [has[tid] for tid in ids if tid in has and tid not in self.silent],
            "not_found": [tid for tid in ids if tid not in has and tid not in self.silent]}})


def run(store: Store, handles: list[str], api: Getxapi | None = None, monkeypatch=None, **options) -> None:
    async def main():
        server = None
        if api:
            app = web.Application()
            app.add_routes([web.get(accounts.TIMELINE, api.timeline), web.get(accounts.SEARCH, api.search),
                            web.get(twitter.LOOKUP, api.lookup)])
            server = TestServer(app)
            await server.start_server()
            monkeypatch.setattr(twitter, "BASE_URL", str(server.make_url("")).rstrip("/"))
            monkeypatch.setenv(twitter.KEY_ENV, "paid")
        try:
            await twitter.run_twitter(store, accounts=handles, **options)
        finally:
            if server:
                await server.close()
    asyncio.run(main())


PAGE, SEARCH = accounts.TIMELINE_NANODOLLARS / 1e9, accounts.SEARCH_NANODOLLARS / 1e9  # what each costs, in dollars


def test_getxapi_takes_the_timeline_then_everything_older_and_later_only_what_is_new(store: Store, monkeypatch):
    timeline = tweets_of("ada", 10012, 10001)
    timeline[4] = api_tweet(10008, text="RT @bob: cut sh…", retweeted_tweet=api_tweet(777, "bob", "all of what bob said, 1 &lt; 2 &amp;&amp; so on"))
    timeline[9] = api_tweet(10003, text="a &gt; b", quoted_tweet=api_tweet(778, "bob", "AT&amp;T"))
    api = Getxapi({"ada": timeline}, shown=6)
    run(store, ["Ada"], api, monkeypatch)
    assert api.asked == [("timeline", "ada", ""), ("timeline", "ada", "10010"), ("search", "from:Ada max_id:10009"),
                         ("search", "from:Ada max_id:10005"), ("search", "from:Ada max_id:10002"),  # each from below the one before
                         ("search", "from:Ada max_id:10000"), ("search", "from:Ada max_id:10002")]  # the end: it still finds 10001
    assert saved(store) == set(range(10001, 10013))
    meta, body = doc(store, 10008)
    assert meta["source"] == "tweet:getxapi" and body.endswith("RT @bob: cut sh…\n\nRetweeted @bob:\n\n> all of what bob said, 1 < 2 && so on")
    assert doc(store, 10003)[1].endswith("a > b\n\nQuoting @bob:\n\n> AT&T")
    now = state(store, "ada")
    assert now["api_newest"] == 10012 and now["checked_at"] and not now["api_cursor"] and now["old_below"] is None

    api.timelines["ada"] = [*tweets_of("ada", 10014, 10013), *timeline]
    api.asked.clear()
    run(store, ["Ada"], api, monkeypatch)
    assert saved(store) == set(range(10001, 10015)) and state(store, "ada")["api_newest"] == 10014
    assert api.asked == [("timeline", "ada", ""), ("timeline", "ada", "10012")]  # it stops at a page it has all of, and searches for nothing


def test_an_old_tweet_a_reply_brings_onto_a_page_does_not_hide_what_is_between(store: Store, monkeypatch):
    timeline = [api_tweet(t) for t in (10012, 10011, 10010, 10009, 10002, 10008)]  # 10009 answers the account's own 10002
    rest = [api_tweet(t) for t in (10007, 10006, 10005, 10004, 10003, 10001)]
    run(store, ["ada"], Getxapi({"ada": [*timeline, *rest]}, shown=6), monkeypatch)
    assert saved(store) == set(range(10001, 10013))


def test_every_account_gets_its_newest_tweets_before_any_gets_its_oldest(store: Store, monkeypatch, caplog):
    api = Getxapi({"ada": tweets_of("ada", 10012, 10001), "bob": tweets_of("bob", 20001, 20001)}, shown=6)
    with caplog.at_level(logging.WARNING):
        run(store, ["ada", "bob"], api, monkeypatch, api_dollars=3 * PAGE + 2 * SEARCH)
    assert [a[:2] for a in api.asked] == [("timeline", "ada"), ("timeline", "ada"), ("timeline", "bob"),
                                          ("search", "from:ada max_id:10009"), ("search", "from:ada max_id:10006")]
    assert saved(store) == {*range(10004, 10013), 20001}  # what was paid for is kept
    assert "@ada: reached the" in caplog.text and "2 accounts left for the next run" in caplog.text
    assert state(store, "ada")["old_below"] == 10003 and not state(store, "ada")["checked_at"] and not state(store, "bob")["checked_at"]

    api.timelines["ada"].insert(0, api_tweet(10013))
    api.asked.clear()
    run(store, ["ada", "bob"], api, monkeypatch)
    assert [a for a in api.asked if "ada" in a[1]] == [
        ("timeline", "ada", ""), ("timeline", "ada", "10011"),
        ("search", "from:ada max_id:10003"), ("search", "from:ada max_id:10000"), ("search", "from:ada max_id:10002")]
    assert saved(store) == {*range(10001, 10014), 20001} and state(store, "ada")["checked_at"] and state(store, "bob")["checked_at"]


def test_a_timeline_cut_short_is_carried_on_and_then_what_is_new_is_taken(store: Store, monkeypatch, caplog):
    api = Getxapi({"ada": tweets_of("ada", 10010, 10001)})
    with caplog.at_level(logging.WARNING):
        run(store, ["ada"], api, monkeypatch, api_dollars=2 * PAGE)
    assert saved(store) == set(range(10005, 10011)) and "limit for GetXAPI" in caplog.text  # each page is saved as it comes
    now = state(store, "ada")
    assert (now["api_cursor"], now["api_top"], now["api_low"], now["api_newest"], now["checked_at"]) == ("10005", 10010, 10007, None, None)

    api.timelines["ada"][:0] = tweets_of("ada", 10012, 10011)  # posted since that walk began
    api.asked.clear()
    run(store, ["ada"], api, monkeypatch)
    # the rest of the walk, without a page of it paid for twice, then what is new, down to where the walk began
    assert [a[2] for a in api.asked if a[0] == "timeline"] == ["10005", "10002", "", "10010"]
    assert saved(store) == set(range(10001, 10013)) and state(store, "ada")["api_newest"] == 10012 and state(store, "ada")["checked_at"]


def test_a_place_getxapi_no_longer_takes_is_carried_on_by_the_search(store: Store, monkeypatch):
    api = Getxapi({"ada": tweets_of("ada", 10010, 10001)})
    run(store, ["ada"], api, monkeypatch, api_dollars=2 * PAGE)
    api.fails["timeline", "ada", "10005"] = (400, 1)
    api.asked.clear()
    run(store, ["ada"], api, monkeypatch)
    assert [a[1:] for a in api.asked][:3] == [("ada", "10005"), ("ada", ""), ("from:ada max_id:10007",)]  # not from the top again
    assert saved(store) == set(range(10001, 10011)) and state(store, "ada")["checked_at"]


def test_more_new_tweets_than_the_timeline_shows_are_searched_for_too(store: Store, monkeypatch):
    api = Getxapi({"ada": tweets_of("ada", 10003, 10001)}, shown=3)
    run(store, ["ada"], api, monkeypatch)
    api.timelines["ada"] = tweets_of("ada", 10012, 10001)
    api.asked.clear()
    run(store, ["ada"], api, monkeypatch)
    assert api.asked[:2] == [("timeline", "ada", ""), ("search", "from:ada max_id:10012 since_id:10003")]
    assert saved(store) == set(range(10001, 10013)) and state(store, "ada")["old_above"] is None
    assert all("since_id:10003" in a[1] for a in api.asked[1:])


def test_a_timeline_that_ends_by_repeating_its_last_page_is_finished(store: Store, monkeypatch):
    api = Getxapi({"ada": tweets_of("ada", 10005, 10001)}, repeats_at_the_end=True)
    run(store, ["ada"], api, monkeypatch)
    assert [a[2] for a in api.asked if a[0] == "timeline"] == ["", "10003", "10001r1"]  # not page after page until the money is gone
    assert saved(store) == set(range(10001, 10006)) and state(store, "ada")["checked_at"]


def test_a_search_that_finds_nothing_is_made_again_before_that_is_believed(store: Store, monkeypatch):
    api = Getxapi({"ada": tweets_of("ada", 10010, 10001)}, shown=3)
    api.empty = ["from:ada max_id:10010", "from:ada max_id:10004"]
    run(store, ["ada"], api, monkeypatch)
    assert saved(store) == set(range(10001, 10011)) and not api.empty


def test_a_search_that_loses_the_tweet_it_gave_last_is_not_the_end(store: Store, monkeypatch, caplog):
    api = Getxapi({"ada": tweets_of("ada", 10010, 10001), "bob": tweets_of("bob", 20005, 20001)}, shown=3)
    api.empty = ["from:ada max_id:10004", "from:ada max_id:10006"]  # the second asks for 10005 too, which it has given
    with caplog.at_level(logging.INFO):
        run(store, ["ada", "bob"], api, monkeypatch)
    assert saved(store) == {*range(10005, 10011), *range(20001, 20006)}  # and the others go on
    assert state(store, "ada")["old_below"] == 10004 and not state(store, "ada")["checked_at"]
    assert "there may be older ones" in caplog.text and "1 account left for the next run" in caplog.text
    run(store, ["ada"], api, monkeypatch)
    assert saved(store) == {*range(10001, 10011), *range(20001, 20006)} and state(store, "ada")["checked_at"]


def test_a_tweet_deleted_since_the_search_gave_it_does_not_keep_an_account_unfinished(store: Store, monkeypatch):
    api = Getxapi({"ada": tweets_of("ada", 10008, 10001)}, shown=3)
    run(store, ["ada"], api, monkeypatch, api_dollars=PAGE + 2 * SEARCH)
    assert state(store, "ada")["old_below"] == 10002
    del api.timelines["ada"][-4:]  # 10003, the last it gave, and everything near it
    run(store, ["ada"], api, monkeypatch)
    assert not state(store, "ada")["checked_at"]
    run(store, ["ada"], api, monkeypatch)
    assert state(store, "ada")["checked_at"] and state(store, "ada")["old_below"] is None


def test_an_account_the_search_has_nothing_of_is_finished_only_while_the_search_works(store: Store, monkeypatch, caplog):
    only_retweets = [{**t, "retweeted_tweet": api_tweet(777, "cy", "what cy said")} for t in tweets_of("ada", 10003, 10001)]
    api = Getxapi({"ada": only_retweets, "bob": tweets_of("bob", 20005, 20001)}, shown=3)
    api.search_works = False
    with caplog.at_level(logging.WARNING):
        run(store, ["ada", "bob"], api, monkeypatch)
    assert [a[1] for a in api.asked if a[0] == "search"] == ["from:ada max_id:10003"] * 2 + [accounts.SEARCH_CHECK]  # and no more for bob
    assert "2 accounts left for the next run" in caplog.text and not state(store, "ada")["checked_at"]
    api.search_works = True
    run(store, ["ada", "bob"], api, monkeypatch)
    assert saved(store) == {*range(10001, 10004), *range(20001, 20006)}
    assert state(store, "ada")["checked_at"] and state(store, "bob")["checked_at"]


def test_a_search_that_is_down_costs_one_try_and_leaves_the_older_tweets_for_later(store: Store, monkeypatch, caplog):
    api = Getxapi({"ada": tweets_of("ada", 10010, 10001), "bob": tweets_of("bob", 20010, 20001)}, shown=3)
    api.fails["search",] = (429, 99)
    with caplog.at_level(logging.WARNING):
        run(store, ["ada", "bob"], api, monkeypatch)
    assert saved(store) == {10008, 10009, 10010, 20008, 20009, 20010}  # both timelines are still taken
    assert [a[0] for a in api.asked].count("search") == twitter.MAX_RETRIES and "2 accounts left" in caplog.text
    api.fails.clear()
    run(store, ["ada", "bob"], api, monkeypatch)
    assert saved(store) == {*range(10001, 10011), *range(20001, 20011)}


def test_an_account_getxapi_cannot_read_holds_up_nothing(store: Store, monkeypatch, caplog):
    api = Getxapi({"bob": tweets_of("bob", 20001, 20001), "shy": []})
    api.fails["timeline", "shy", ""] = (403, 1)
    with caplog.at_level(logging.WARNING):
        run(store, ["gone", "shy", "bob"], api, monkeypatch)
    assert saved(store) == {20001} and "@gone: GetXAPI says: User not found" in caplog.text and "@shy: GetXAPI says: no" in caplog.text
    assert "left for the next run" not in caplog.text


def test_once_the_credit_is_gone_nothing_more_is_asked_and_nothing_is_marked(store: Store, monkeypatch, caplog):
    api = Getxapi({"ada": tweets_of("ada", 10010, 10001), "bob": tweets_of("bob", 20001, 20001)})
    api.fails["timeline", "ada", "10008"] = (402, 9)
    store.add([route("https://x.com/cy/status/30001")])
    with caplog.at_level(logging.WARNING):
        run(store, ["ada", "bob"], api, monkeypatch)
    assert len(api.asked) == 2 and saved(store) == {10008, 10009, 10010}
    assert caplog.text.count("no credit left") == 1 and "1 tweets wait" in caplog.text
    assert store.db.execute("SELECT status FROM urls WHERE doc_key = 'tweet:30001'").fetchone() == ("pending",)


def test_a_walk_twitterapi_io_finished_still_counts_and_its_cursors_do_not(tmp_path: Path):
    Store(tmp_path / "data").close()
    db = sqlite3.connect(tmp_path / "data" / "manifest.sqlite")
    db.executescript("""DROP TABLE twitter_accounts; CREATE TABLE twitter_accounts (handle TEXT PRIMARY KEY, checked_at TEXT,
        api_newest INTEGER, api_cursor TEXT, api_top INTEGER, scry_after INTEGER, scry_count INTEGER);
        INSERT INTO twitter_accounts VALUES ('ada', '2026-12-01', 10005, 'DAAB', 10009, 10004, 4);""")
    db.close()
    for cursor in (None, "DAAC"):  # the second time, the cursor is GetXAPI's own and stays
        s = Store(tmp_path / "data")
        assert state(s, "ada") == {"checked_at": "2026-12-01", "api_newest": 10005, "api_cursor": cursor, "api_top": None, "api_low": None,
                                   "old_below": None, "old_above": None, "old_found": None, "scry_after": 10004, "scry_count": 4}
        accounts._remember(s, "ada", api_cursor="DAAC")
        s.commit()
        s.close()


def test_a_manifest_from_before_old_found_gets_it_and_keeps_its_place(tmp_path: Path):
    Store(tmp_path / "data").close()
    db = sqlite3.connect(tmp_path / "data" / "manifest.sqlite")
    db.executescript("ALTER TABLE twitter_accounts DROP COLUMN old_found;"
                     "INSERT INTO twitter_accounts (handle, api_newest, api_cursor, api_top, old_below) VALUES ('ada', 9, 'DAAC', 8, 7);")
    db.close()
    s = Store(tmp_path / "data")
    now = state(s, "ada")
    assert (now["api_cursor"], now["api_top"], now["old_below"], now["old_found"]) == ("DAAC", 8, 7, None)
    s.close()


# -- Scry, stood in for by its own queries ---------------------------------------------------------

class Scry:
    """Scry's Twitter relations, answering the queries osiris sends and charging for each."""

    def __init__(self, monkeypatch, price: int = 0, most: int = 1000, most_chars: int = 10**9):
        self.handles: dict[str, list[str]] = {}  # lowercase username: the accounts that have posted under it, latest first
        self.users: dict[str, tuple[str, str]] = {}
        self.tweets: dict[int, dict] = {}
        self.price, self.most = price, most  # nanodollars a query, and the most tweets it will send at once
        self.most_chars = most_chars  # the most text it will send in one answer
        self.asked: list[tuple[str, list[int]]] = []  # the tweets asked for, with the account they were asked of
        self.listed = 0
        self.collecting: dict[str, dict] = {}  # lowercase username: the account it was asked to collect, and how that stands
        self.collect_asked: list[list[str]] = []
        self.collects = True
        self.will_not_collect: set[str] = set()  # accounts it has tweets of and still says it doesn't know
        monkeypatch.setenv("SCRY_API_KEY", "key")
        monkeypatch.setattr(ScryClient, "query", lambda client, sql, max_seconds=60: self.query(sql))
        monkeypatch.setattr(ScryClient, "tool", lambda client, name, arguments: self.tool(name, arguments))

    async def tool(self, name: str, arguments: dict) -> dict:
        assert name == "twitter_watch"
        if not self.collects:
            raise ScryError("twitter_watch: not for this key")
        if arguments["action"] == "list":
            return {"rows": list(self.collecting.values())}
        assert arguments["action"] == "watch" and arguments["cadence_secs"] == 86400 and len(arguments["handles"]) <= 100
        self.collect_asked.append(arguments["handles"])
        rows = []
        for handle in arguments["handles"]:  # it takes only accounts it has met
            known = handle.lower() in self.handles and handle.lower() not in self.will_not_collect
            rows.append({"handle": handle.lower(), "status": "watching" if known else "unknown_handle", "history_walked_at": None})
            if known:
                self.collecting[handle.lower()] = rows[-1]
        return {"rows": rows}

    def account(self, aid: str, handle: str, name: str, tweets: dict[int, str | dict]) -> None:
        self.handles.setdefault(handle.lower(), []).insert(0, aid)
        self.users[aid] = (handle, name)
        for tid, text in tweets.items():
            self.tweets[tid] = {"author_id": aid, "author_handle": handle, **(text if isinstance(text, dict) else {"text": text})}

    async def query(self, sql: str) -> list[dict]:
        ScryClient.spent_nanodollars += self.price
        numbers = lambda text: [int(n) for n in re.findall(r"\d+", text)]
        if "FROM twitter.author_handles" in sql:
            wanted = re.findall(r"'(\w+)'", sql)
            return [{"handle": h, "author_id": aid} for h in wanted for aid in self.handles.get(h, ())]
        if "FROM twitter.users" in sql:
            ids = map(str, numbers(sql.split(" IN (")[1].split(")")[0]))
            return [{"author_id": aid, "handle": self.users[aid][0], "name": self.users[aid][1]} for aid in ids if aid in self.users]
        if m := re.search(r"FROM twitter.tweets_by_author WHERE author_id = (\d+) AND tweet_id (<=|>) (\d+)", sql):
            aid, bound = m.group(1), int(m.group(3))
            if m.group(2) == "<=":
                return [{"n": sum(t["author_id"] == aid and tid <= bound for tid, t in self.tweets.items())}]
            self.listed += 1
            limit = int(sql.rsplit("LIMIT ", 1)[1])
            return [{"id": str(tid)} for tid in sorted(self.tweets) if self.tweets[tid]["author_id"] == aid and tid > bound][:limit]
        m = re.search(r"FROM twitter.tweets WHERE (?:author_id = (\d+) AND )?tweet_id IN \(([\d,]+)\) GROUP BY tweet_id LIMIT (\d+)", sql)
        assert m, sql
        ids = numbers(m.group(2))
        assert int(m.group(3)) == len(ids)
        mine = [self.tweets[tid] for tid in ids if tid in self.tweets and (not m.group(1) or self.tweets[tid]["author_id"] == m.group(1))]
        if piece := re.search(r"substringUTF8\(argMax\((text|article_text), .*?\), (\d+), (\d+)\) AS piece", sql):
            start, length = int(piece.group(2)) - 1, int(piece.group(3))
            return [{"piece": t.get(piece.group(1), "")[start : start + length]} for t in mine]
        whole = " AS text" in sql  # with each tweet's text and article, not only the facts about it
        if len(ids) > self.most or (whole and sum(len(t["text"]) + len(t.get("article_text", "")) for t in mine) > self.most_chars):
            raise ScryError("query_resource_limit_exceeded: too much", "query_resource_limit_exceeded")
        if not whole:
            return [{"id": str(tid), "author_id": t["author_id"], "author_handle": t.get("author_handle", ""), "author_display_name": "",
                     "created": "2026-06-25 13:14:08.000000", "quoted_id": "0", "article_title": t.get("article_title", "")}
                    for tid in ids if (t := self.tweets.get(tid)) in mine and t]
        self.asked.append((m.group(1) or "", ids))
        return [{"id": str(tid), "author_id": t["author_id"], "author_handle": t.get("author_handle", ""), "author_display_name": "",
                 "created": "2026-06-25 13:14:08.000000", "text": t["text"], "quoted_id": str(t.get("quoted", 0)),
                 "article_title": t.get("article_title", ""), "article_text": t.get("article_text", "")}
                for tid in ids if (t := self.tweets.get(tid)) and (not m.group(1) or t["author_id"] == m.group(1))]


def test_scry_gives_what_it_has_of_an_account_and_is_asked_for_each_tweet_once(store: Store, monkeypatch):
    scry = Scry(monkeypatch)
    scry.account(BOB, "bob", "Bob B", {555: "what bob said"})
    scry.account(ADA, "Ada", "Ada L", {10001: "first", 10002: {"text": "seen without my name", "author_handle": ""},
                                      10003: {"text": "look", "quoted": 555}, 10004: {"text": "quoting one that's gone", "quoted": 556}})
    run(store, ["ada", "nobody"])
    assert saved(store) == {10001, 10002, 10003, 10004}  # bob's tweet is quoted, not saved as a document
    meta, body = doc(store, 10003)
    assert meta["source"] == "tweet:scry" and meta["url"] == "https://x.com/Ada/status/10003" and meta["date"] == "2026-06-25 13:14:08"
    assert body == "**Ada L (@Ada)**\n\nlook\n\nQuoting @bob:\n\n> what bob said"
    assert doc(store, 10002)[0]["author"] == "Ada L (@Ada)"
    assert scry.asked == [(ADA, [10001, 10002, 10003, 10004]), ("", [555, 556])]  # the account's own, read the cheap way
    assert state(store, "ada")["scry_after"] == 10004 and state(store, "ada")["scry_count"] == 4 and state(store, "nobody")["checked_at"]

    scry.asked.clear()
    run(store, ["ada"])
    assert scry.asked == []

    scry.tweets[10005] = {"author_id": ADA, "author_handle": "Ada", "text": "a new one"}
    run(store, ["ada"])
    assert scry.asked == [(ADA, [10005])] and saved(store) == {10001, 10002, 10003, 10004, 10005}

    scry.asked.clear()
    scry.tweets[9999] = {"author_id": ADA, "author_handle": "Ada", "text": "an old one Scry has only now found"}
    run(store, ["ada"])
    assert scry.asked == [(ADA, [9999])] and doc(store, 9999)[1].endswith("an old one Scry has only now found")
    assert state(store, "ada")["scry_count"] == 6


def test_with_scry_alone_it_is_asked_to_collect_each_account_once(store: Store, monkeypatch, caplog):
    scry = Scry(monkeypatch)
    scry.account(ADA, "ada", "Ada L", {10001: "the one tweet Scry happened to have"})
    scry.account(BOB, "bob", "Bob B", {20001: "from an account that has since gone"})
    scry.will_not_collect.add("bob")
    with caplog.at_level(logging.INFO):
        run(store, ["Ada", "newbie", "bob"])
    assert scry.collect_asked == [["Ada", "newbie", "bob"]] and set(scry.collecting) == {"ada"} and saved(store) == {10001, 20001}
    assert "asked Scry to collect 1 account" in caplog.text and "@Ada: Scry is still walking back" in caplog.text
    assert "@newbie: Scry has never seen this account" in caplog.text
    assert "@bob: Scry has some of this account's tweets but wouldn't take it to collect (unknown handle)" in caplog.text

    scry.collecting["ada"]["history_walked_at"] = "2026-11-25T03:00:00Z"  # its walk is done, and found an older tweet
    scry.tweets[10000] = {"author_id": ADA, "author_handle": "ada", "text": "found on the walk"}
    scry.collect_asked.clear()
    caplog.clear()
    with caplog.at_level(logging.INFO):
        run(store, ["Ada", "newbie"])
    assert scry.collect_asked == [["newbie"]]  # ada is being collected already; newbie may have turned up since
    assert saved(store) == {10000, 10001, 20001} and "still walking" not in caplog.text and "asked Scry to collect" not in caplog.text


def test_a_key_that_cannot_ask_scry_to_collect_still_takes_what_scry_has(store: Store, monkeypatch, caplog):
    scry = Scry(monkeypatch)
    scry.collects = False
    scry.account(ADA, "ada", "Ada L", {10001: "one"})
    with caplog.at_level(logging.INFO):
        run(store, ["ada"])
    assert saved(store) == {10001} and "couldn't be asked to collect" in caplog.text and state(store, "ada")["checked_at"]


def test_scry_stops_at_its_limit_and_the_next_run_carries_on(store: Store, monkeypatch, caplog):
    monkeypatch.setattr(twitter, "SCRY_BATCH", 2)
    scry = Scry(monkeypatch, price=1_000_000)
    scry.account(ADA, "ada", "Ada L", {tid: f"tweet {tid}" for tid in range(10001, 10010)})
    with caplog.at_level(logging.WARNING):
        run(store, ["ada"], scry_dollars=0.0045)  # the two lookups of the account, a listing, and two batches of tweets
    assert saved(store) == {10001, 10002, 10003, 10004} and "limit for Scry" in caplog.text
    assert state(store, "ada")["scry_after"] == 10004 and state(store, "ada")["scry_count"] == 4 and not state(store, "ada")["checked_at"]
    run(store, ["ada"], scry_dollars=1)
    assert saved(store) == set(range(10001, 10010)) and state(store, "ada")["checked_at"]
    assert sorted(tid for _, ids in scry.asked for tid in ids) == list(range(10001, 10010))  # none asked for twice


def test_an_answer_scry_calls_too_long_is_asked_for_in_smaller_parts(store: Store, monkeypatch):
    scry = Scry(monkeypatch, most=2)
    scry.account(ADA, "ada", "Ada L", {tid: f"tweet {tid}" for tid in range(10001, 10012)})
    run(store, ["ada"])
    assert saved(store) == set(range(10001, 10012)) and all(len(ids) <= 2 for _, ids in scry.asked)


def test_a_tweet_too_long_for_one_answer_comes_in_pieces(store: Store, monkeypatch):
    monkeypatch.setattr(twitter, "SCRY_PIECE", 100)
    article = "".join(f"Paragraph {n} of a long article, with ünïcödé in it.\n" for n in range(40))
    scry = Scry(monkeypatch, most_chars=150)
    scry.account(ADA, "ada", "Ada L", {10001: "short", 10002: {"text": "My article", "article_title": "On length", "article_text": article},
                                      10003: "x" * 300, 10004: "short again"})
    run(store, ["ada"])
    assert saved(store) == {10001, 10002, 10003, 10004}
    assert doc(store, 10002)[1] == "**Ada L (@ada)**\n\nMy article\n\n## On length\n\n" + article.rstrip()
    assert doc(store, 10003)[1].endswith("\n\n" + "x" * 300)  # a length that is exactly a number of pieces


def test_with_both_turned_on_scry_goes_first_and_getxapi_adds_the_rest(store: Store, monkeypatch):
    whole = api_tweet(10003, text="RT @bob: it goes o…", retweeted_tweet=api_tweet(777, "bob", "it goes on and on"))
    api = Getxapi({"ada": [api_tweet(10006), api_tweet(10005), api_tweet(10004)]})
    api.others["10003"] = whole  # a retweet too old for the timeline, which no search finds
    scry = Scry(monkeypatch)
    scry.account(ADA, "ada", "Ada L", {10001: "deleted since", 10002: "RT @bob: deleted, and cut sh…", 10003: "RT @bob: it goes o…", 10004: "still up"})
    run(store, ["ada"], api, monkeypatch)
    assert saved(store) == set(range(10001, 10007)) and scry.asked == [(ADA, [10001, 10002, 10003, 10004])]
    assert api.asked[0] == ("lookup", ("10002", "10003"))  # only what Scry has cut short
    assert doc(store, 10003)[1].endswith("Retweeted @bob:\n\n> it goes on and on") and doc(store, 10002)[1].endswith("deleted, and cut sh…")
    assert [doc(store, tid)[0]["source"].split(":")[1] for tid in range(10001, 10007)] == ["scry", "scry", "getxapi", "scry", "getxapi", "getxapi"]
    assert scry.collect_asked == []  # GetXAPI has the timeline, so Scry isn't asked to walk it too


def test_with_neither_turned_on_the_accounts_are_skipped(store: Store, monkeypatch, caplog):
    scry = Scry(monkeypatch)
    scry.account(ADA, "ada", "Ada L", {10001: "a tweet"})
    with caplog.at_level(logging.WARNING):
        run(store, ["ada"], use_scry=False)  # Scry has a key but is turned off, and GetXAPI has no key
    assert saved(store) == set() and "1 account skipped" in caplog.text and scry.listed == 0 and scry.collect_asked == []


# -- tweets you saved a link to --------------------------------------------------------------------

def test_saved_links_are_looked_up_in_scry_until_its_money_runs_out(store: Store, monkeypatch, caplog):
    monkeypatch.setattr(twitter, "SCRY_BATCH", 2)
    scry = Scry(monkeypatch, price=1_000_000)
    scry.account(ADA, "ada", "Ada L", {10001: "one", 10002: "two", 10004: "four"})
    store.add([route(f"https://x.com/ada/status/{tid}") for tid in range(10001, 10006)])
    with caplog.at_level(logging.WARNING):
        run(store, [], scry_dollars=0.0015)  # enough for two of the three batches
    status = lambda: dict(store.db.execute("SELECT CAST(substr(doc_key, 7) AS INTEGER), status || ':' || COALESCE(reason, '') FROM urls"))
    assert status() == {10001: "ok:", 10002: "ok:", 10003: "failed:not_in_scry", 10004: "ok:", 10005: "pending:"}
    assert "limit for Scry; 1 tweets wait" in caplog.text and scry.asked[0] == ("", [10001, 10002])
    run(store, [])
    assert status()[10005] == "failed:not_in_scry"


def test_an_error_never_marks_a_tweet_as_deleted(store: Store, monkeypatch, caplog):
    api = Getxapi({"ada": tweets_of("ada", 10003, 10001)})
    store.add([route(f"https://x.com/ada/status/{tid}") for tid in (10001, 10002, 10003)])
    for status in (400, 403, 404, 429, 500):
        api.fails["lookup",] = (status, 99)
        run(store, [], api, monkeypatch)
        assert store.db.execute("SELECT DISTINCT status FROM urls").fetchall() == [("pending",)]
    api.fails.clear()
    run(store, [], api, monkeypatch)
    assert saved(store) == {10001, 10002, 10003}


def test_getxapi_is_asked_a_hundred_at_a_time_for_what_scry_lacks(store: Store, monkeypatch, caplog):
    scry = Scry(monkeypatch)
    scry.account(ADA, "ada", "Ada L", {10001: "one", 10002: "RT @bob: Scry has this one, cut sh…"})
    api = Getxapi({"ada": tweets_of("ada", 10250, 10001)})
    api.silent.add("10249")
    ids = [*range(10001, 10252), 2**63]  # the last two: a tweet that's gone, and a link with an impossible id
    store.add([route(f"https://x.com/ada/status/{tid}") for tid in ids])
    with caplog.at_level(logging.WARNING):
        run(store, [], api, monkeypatch)
    assert all(kind == "lookup" for kind, _ in api.asked) and max(len(asked) for _, asked in api.asked) == 100
    assert not {"10001", "10002"} & {tid for _, asked in api.asked for tid in asked}  # Scry's copy is the one that's kept
    assert doc(store, 10001)[0]["source"] == "tweet:scry" and doc(store, 10003)[0]["source"] == "tweet:getxapi"
    status = dict(store.db.execute("SELECT substr(doc_key, 7), status || ':' || COALESCE(reason, '') FROM urls"))
    assert status.pop("10251") == status.pop(str(2**63)) == "failed:not_found"
    assert status.pop("10249") == "pending:" and set(status.values()) == {"ok:"}  # not answered for, so not taken for deleted
    assert "1 tweets wait" in caplog.text


class Clock:
    """Time that only passes when osiris waits, and a second for each request."""

    def __init__(self, monkeypatch):
        self.now, self.waits = 1000.0, []
        monkeypatch.setattr(twitter, "time", SimpleNamespace(monotonic=lambda: self.now))
        monkeypatch.setattr(twitter, "asyncio", SimpleNamespace(sleep=self.sleep, TimeoutError=asyncio.TimeoutError))

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.now += seconds


FREE = "Rate limit exceeded — free accounts are limited to 1 request every 2 seconds. Add credits to raise this limit."


@pytest.mark.parametrize("paid", [False, True])
def test_requests_are_spaced_only_once_getxapi_names_a_limit(store: Store, monkeypatch, caplog, paid):
    clock, taken, refused = Clock(monkeypatch), [], []
    api = Getxapi({"ada": tweets_of("ada", 10600, 10001)})

    def limit() -> str | None:
        came, clock.now = clock.now, clock.now + 1
        if not paid and taken and came - taken[-1] < 2:
            refused.append(came)
            return FREE
        taken.append(came)

    api.limit = limit
    store.add([route(f"https://x.com/ada/status/{tid}") for tid in range(10001, 10601)])
    with caplog.at_level(logging.INFO):
        run(store, [], api, monkeypatch)
    assert saved(store) == set(range(10001, 10601)) and len(api.asked) == 6
    if paid:
        assert not clock.waits and "limits how often" not in caplog.text
    else:
        assert len(refused) == 1 and caplog.text.count(FREE) == 1  # the one that says what the limit is
        assert max(b - a for a, b in zip(taken[1:], taken[2:])) < 2.5  # and no slower than it has to be


def test_a_busy_moment_at_getxapi_does_not_slow_the_rest_of_the_run(store: Store, monkeypatch):
    clock, api = Clock(monkeypatch), Getxapi({"ada": tweets_of("ada", 10300, 10001)})
    busy = ["Please try again shortly."]
    api.limit = lambda: busy.pop() if busy and api.asked else None
    store.add([route(f"https://x.com/ada/status/{tid}") for tid in range(10001, 10301)])
    run(store, [], api, monkeypatch)
    assert len(saved(store)) == 300 and len(clock.waits) == 1  # before asking for that one again


def test_what_was_answered_is_kept_when_the_run_is_stopped(store: Store, monkeypatch):
    api = Getxapi({"ada": tweets_of("ada", 10300, 10002)})  # 10001 is gone
    store.add([route(f"https://x.com/ada/status/{tid}") for tid in range(10001, 10301)])
    ask = twitter.GetxApi.lookup

    async def stopped_at_the_third(self, ids):
        if len(api.asked) == 2:
            raise asyncio.CancelledError
        return await ask(self, ids)

    monkeypatch.setattr(twitter.GetxApi, "lookup", stopped_at_the_third)
    with pytest.raises(asyncio.CancelledError):
        run(store, [], api, monkeypatch)
    asked = {int(tid) for _, ids in api.asked for tid in ids}
    assert len(asked) == 200 and saved(store) == asked - {10001}
    assert store.db.execute("SELECT status, COUNT(*) FROM urls GROUP BY status ORDER BY status").fetchall() \
        == [("failed", 1), ("ok", 199), ("pending", 100)]


def test_the_log_says_what_getxapi_had(store: Store, monkeypatch, caplog):
    api = Getxapi({"ada": tweets_of("ada", 10003, 10001)})
    api.silent.add("10003")
    store.add([route(f"https://x.com/ada/status/{tid}") for tid in range(10001, 10008)])
    with caplog.at_level(logging.INFO):
        run(store, [], api, monkeypatch)
    assert "saved 2 of these 7 tweets from GetXAPI. It can't return 4," in caplog.text and "no answer about 1" in caplog.text


# -- the page --------------------------------------------------------------------------------------

def test_what_was_set_and_queued_for_twitterapi_io_goes_to_getxapi(store: Store):
    (store.out / "ui.json").write_text(json.dumps({"options": {"twitterapi_dollars": 2}}))
    assert ui.load_config(store.out)["options"]["getxapi_dollars"] == 2
    db = review.connect(store.out)
    db.executemany("INSERT INTO decisions (doc_id, decision, method, applied_at) VALUES (?, 'refetch', 'twitterapi', ?)",
                   [("a", None), ("b", "2026-11-01")])
    db.commit()
    db.close()
    db = review.connect(store.out)
    assert db.execute("SELECT method FROM decisions ORDER BY doc_id").fetchall() == [("getxapi",), ("twitterapi",)]
    db.close()


def test_the_page_says_what_a_tweet_folder_holds_and_counts_its_accounts(store: Store, tmp_path: Path):
    folder = tmp_path / "tweets"
    folder.mkdir()
    assert ui._scan_folder(folder, "tweets") == {"ok": False, "summary": "No tweet files or lists of accounts here"}
    (folder / "accounts.txt").write_text("ada\nbob\n")
    (folder / "b.json").write_text(json.dumps([{"id": "20101", "screen_name": "ann", "name": "Ann", "full_text": "hello"}]))
    assert ui._scan_folder(folder, "tweets") == {"ok": True, "summary": "1 bookmarks file, 1 tweets, 2 accounts listed"}

    options = json.loads(json.dumps(ui.DEFAULT_CONFIG["options"]))
    assert "--scry-tweets-max-dollars" not in ui._run_args(options, Path("urls"))
    args = ui._run_args({**options, "scry_twitter_dollars": 0.25}, Path("urls"))
    assert args[args.index("--scry-tweets-max-dollars") + 1] == "0.25"

    plan = ui._plan(["twitter", "generic"], options, ["Ada", "bob"])
    left = lambda: next(s["left"] for s in ui._progress(store.out, plan, 0)["stages"] if s["stage"] == "accounts")
    assert left() == 2
    accounts._remember(store, "ada", checked_at="9999")  # this run got to the end of ada's tweets
    accounts._remember(store, "bob", checked_at="2000-01-01T00:00:00Z")  # an earlier run did bob's
    store.commit()
    assert left() == 1
    assert all(s["stage"] != "accounts" for s in ui._progress(store.out, ui._plan(["generic"], options, ["ada"]), 0)["stages"])
