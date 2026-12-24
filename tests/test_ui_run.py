"""What the page shows of a run: its log."""

import asyncio
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from osiris import ui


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
