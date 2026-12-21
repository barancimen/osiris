"""Batch lookups of saved tweet links, with a local stand-in for twitterapi.io."""

import asyncio

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from osiris import twitter
from osiris.route import route
from osiris.store import Store


@pytest.mark.parametrize("code, expected", [
    ("service_discontinued", [10001, 10002]),
    ("other_error", [10001, 10002, 10003, 10004]),
])
def test_saved_links_after_a_gone_response(tmp_path, monkeypatch, code, expected):
    monkeypatch.setattr(twitter, "BATCH", 1)
    monkeypatch.setattr(twitter, "SLICE", 3)
    monkeypatch.setattr(twitter, "PAGE_DELAY", 0)
    monkeypatch.setenv(twitter.KEY_ENV, "test")
    calls = []

    async def lookup(request):
        tid = int(request.query["tweet_ids"])
        calls.append(tid)
        if tid == 10002:
            return web.json_response({"code": code}, status=410)
        return web.json_response({"tweets": [{"id": str(tid), "text": "saved"}]})

    async def run():
        app = web.Application()
        app.router.add_get("/twitter/tweets", lookup)
        async with TestServer(app) as server:
            monkeypatch.setattr(twitter, "BASE_URL", str(server.make_url("")).rstrip("/"))
            await twitter.run_twitter(store, use_scry=False)

    store = Store(tmp_path / "data")
    try:
        store.add([route(f"https://x.com/ada/status/{tid}") for tid in range(10001, 10005)])
        asyncio.run(run())
        assert calls == expected
        states = dict(store.db.execute("SELECT doc_key, status FROM urls"))
        for tid in range(10001, 10005):
            saved = tid in expected and tid != 10002
            assert states[f"tweet:{tid}"] == ("ok" if saved else "pending")
    finally:
        store.close()
