"""A DNS server that doesn't answer says nothing about the site, so its links are tried again."""

import asyncio
from collections import Counter
from types import SimpleNamespace

import aiohttp
import pytest

from osiris import generic
from osiris.generic import Fetched
from osiris.route import route
from osiris.store import Store


@pytest.mark.parametrize("code, reason", [(12, "dns_timeout"), (11, "dns_timeout"), (4, "dns")])
def test_a_dns_server_that_does_not_answer_is_not_a_missing_site(code, reason):
    os_error = OSError(None, "lookup failed")
    os_error.__cause__ = Exception(code, "lookup failed")

    def get(url, **kwargs):
        raise aiohttp.ClientConnectorDNSError(SimpleNamespace(host="a.com", port=443, ssl=True), os_error)

    assert asyncio.run(generic.aiohttp_get(SimpleNamespace(get=get), None, "https://a.com/")).error == reason


def outcomes(tmp_path, monkeypatch, links: int, answer) -> tuple[Counter, Counter]:
    monkeypatch.setattr(generic, "MAX_COOLDOWN", 0.0)
    store = Store(tmp_path / "data")
    routes = [route(f"https://a.com/{n}") for n in range(links)]
    store.add(routes)
    asked = Counter()

    class Client:
        async def fetch(self, url):
            asked[url] += 1
            return answer(asked[url])

    work = generic.GenericPass(store, Client(), SimpleNamespace(release_pdf=lambda f: None), None, 1)
    asyncio.run(work.run([r.doc_key for r in routes], 4, 1))
    return Counter(reason for reason, in store.db.execute("SELECT reason FROM urls")), asked


def test_an_unanswered_lookup_is_tried_again(tmp_path, monkeypatch):
    reasons, asked = outcomes(tmp_path, monkeypatch, 6, lambda n: Fetched(error="dns_timeout") if n < 3 else Fetched(status=404, error="http_404"))
    assert reasons == {"http_404": 6} and set(asked.values()) == {3}


def test_a_site_whose_lookups_never_answer_is_given_up_in_the_end(tmp_path, monkeypatch):
    reasons, _ = outcomes(tmp_path, monkeypatch, 30, lambda n: Fetched(error="dns_timeout"))
    assert reasons["host_down"] and reasons["dns_timeout"] == generic.HOST_DOWN_AFTER
