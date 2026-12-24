"""The DOI pass when OpenAlex doesn't answer: the run goes on, and the papers are looked up again."""

import asyncio
from pathlib import Path

import aiohttp
import pytest

from osiris import doi
from osiris.route import route
from osiris.store import Store

URL = "https://doi.org/10.1000/xyz123"
PAPER = {"results": [{"doi": URL, "display_name": "A paper", "abstract_inverted_index": {f"word{n}": [n] for n in range(60)}}]}


class Answer:
    def __init__(self, status: int, data: dict):
        self.status, self.data = status, data

    async def json(self, content_type=None):
        return self.data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


@pytest.mark.parametrize("trouble", [asyncio.TimeoutError(), aiohttp.ClientError("gone"), Answer(503, {}), Answer(429, {})])
def test_a_lookup_openalex_did_not_answer_is_made_again(tmp_path: Path, monkeypatch, trouble):
    monkeypatch.delenv("SCRY_API_KEY", raising=False)
    answers = [trouble, Answer(200, PAPER)]

    def get(*_args, **_kwargs):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(aiohttp.ClientSession, "get", get)
    store = Store(tmp_path / "data")
    store.add([route(URL)])
    store.record(URL, "failed", "http_403")
    asyncio.run(doi.run_doi_pass(store, None))
    assert not store.has_tried(URL, "doi")
    asyncio.run(doi.run_doi_pass(store, None))
    assert store.has_tried(URL, "doi") and store.db.execute("SELECT status FROM urls").fetchone() == ("ok",)
    store.close()


def test_a_paper_openalex_lacks_is_looked_up_once(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("SCRY_API_KEY", raising=False)
    monkeypatch.setattr(aiohttp.ClientSession, "get", lambda *_a, **_k: Answer(200, {"results": []}))
    store = Store(tmp_path / "data")
    store.add([route(URL)])
    store.record(URL, "failed", "http_403")
    asyncio.run(doi.run_doi_pass(store, None))
    assert store.has_tried(URL, "doi")
    store.close()
