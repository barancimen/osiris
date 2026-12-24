"""What the page shows of a run: its log, and how much each source has saved in it."""

import asyncio
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from osiris import ui
from osiris.route import route
from osiris.store import Store


def with_page(out: Path, check):
    async def main():
        app = ui.make_app(out)
        async with TestClient(TestServer(app)) as client:
            return await check(client, app)
    return asyncio.run(main())


def test_the_whole_log_can_be_copied_though_a_page_is_sent_only_its_end(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(ui, "PAGE_LINES", 3)

    async def check(client, app):
        for n in range(10):
            app["job"].log(f"12:00:00 line {n}")
        shown = (await (await client.get("/api/state?since=0")).json())["job"]
        later = (await (await client.get("/api/state?since=9")).json())["job"]
        return shown, later, (await (await client.get("/api/log")).json())["lines"]

    shown, later, whole = with_page(tmp_path, check)
    assert shown["lines"] == [f"12:00:00 line {n}" for n in (7, 8, 9)] and shown["count"] == 10
    assert later["lines"] == ["12:00:00 line 9"]
    assert whole == [f"12:00:00 line {n}" for n in range(10)]


def test_saved_this_round_goes_up_with_saved_and_stays_after_the_run(tmp_path: Path):
    pages = [f"https://example.com/{n}" for n in range(5)]
    repo = "https://github.com/own/repo"
    store = Store(tmp_path)
    store.add([route(url) for url in (*pages, repo)])

    def save(url: str, status: str = "ok") -> None:
        store.record(route(url).doc_key, status, chars=900)
        store.commit()

    async def columns(client) -> dict:
        s = await (await client.get("/api/state")).json()
        return {lane: (c.get("ok", 0), s["saved_this_round"] and s["saved_this_round"][lane]) for lane, c in s["lanes"].items()}

    async def job(app, name: str, during) -> None:
        async def flow(_):
            await during()
        app["job"].start(name, flow)
        await app["job"].task

    async def first(client, app):
        save(pages[0])
        assert await columns(client) == {"generic": (1, None), "github": (0, None)}  # no run counted yet

        async def run():
            assert await columns(client) == {"generic": (1, 0), "github": (0, 0)}
            save(pages[1])
            assert await columns(client) == {"generic": (2, 1), "github": (0, 0)}
            save(pages[2], "thin")
            save(pages[0])  # fetched again: it was saved before, so neither number moves
            assert await columns(client) == {"generic": (2, 1), "github": (0, 0)}
            save(pages[2])  # a fallback got the rest of it
            save(repo)
            assert await columns(client) == {"generic": (3, 2), "github": (1, 1)}

        async def fix():
            save(pages[3])

        await job(app, "Archive", run)
        await job(app, "Fixes", fix)  # one may start by itself after a run, and isn't a round
        assert await columns(client) == {"generic": (4, 2), "github": (1, 1)}
        assert (await client.post("/api/config", json={"options": {"workers": 2}})).status == 200

    async def restarted(client, app):
        assert await columns(client) == {"generic": (4, 2), "github": (1, 1)}

        async def run():
            save(pages[4])

        await job(app, "Archive", run)
        assert await columns(client) == {"generic": (5, 1), "github": (1, 0)}

    with_page(tmp_path, first)
    with_page(tmp_path, restarted)
    store.close()


def test_a_run_cut_off_with_the_server_keeps_its_number(tmp_path: Path):
    store = Store(tmp_path)
    urls = [f"https://example.com/{n}" for n in range(3)]
    store.add([route(url) for url in urls])

    def save(url: str) -> None:
        store.record(url, "ok", chars=900)
        store.commit()

    async def cut_off(_, app):
        app["round"].start()
        save(urls[0])  # and the server is gone before the run ends

    async def restarted(client, app):
        save(urls[1])
        return (await (await client.get("/api/state")).json())["saved_this_round"]["generic"]

    with_page(tmp_path, cut_off)
    assert with_page(tmp_path, restarted) == 1
    store.close()
