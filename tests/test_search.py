"""`osiris search` on an archive that has never had a garbage check."""

import sys
from pathlib import Path

from osiris import __main__
from osiris.route import route
from osiris.store import Store


def test_search_works_before_any_garbage_check(tmp_path: Path, monkeypatch, capsys):
    store = Store(tmp_path / "data")
    url = "https://example.com/a"
    store.add([route(url)])
    store.record(url, "ok", chars=store.write_doc(url, {"url": url, "title": "A page"}, "a lazy dog slept " * 20))
    store.close()
    monkeypatch.setattr(sys, "argv", ["osiris", "search", "lazy", "--out", str(tmp_path / "data")])
    __main__.main()
    assert url in capsys.readouterr().out
