"""Links to a video's transcript count as the video."""

from pathlib import Path

import pytest

from osiris.route import Route, route
from osiris.store import Store

VIDEO = "https://www.youtube.com/watch?v=aaaaaaaaaaa"
TRANSCRIPT = "https://youtubetotranscript.com/transcript?v=aaaaaaaaaaa"
KEY = "youtube:video:aaaaaaaaaaa"


def rows(store: Store) -> dict:
    return {url: rest for url, *rest in store.db.execute("SELECT url, lane, doc_key, status, chars FROM urls")}


def test_a_transcript_link_is_its_video():
    assert (route(TRANSCRIPT).lane, route(TRANSCRIPT).doc_key) == ("youtube", KEY)
    assert route(TRANSCRIPT).dedup_key == route(VIDEO).dedup_key
    for other in ("https://youtubetotranscript.com/", "https://youtubetotranscript.com/transcript?v=short"):
        assert route(other).lane == "generic"


@pytest.mark.parametrize("state, expected", [("ok", "ok"), ("failed", "pending")])
def test_a_transcript_link_that_failed_as_a_page_takes_a_saved_video_or_waits_for_it(tmp_path: Path, state, expected):
    store = Store(tmp_path)
    store.add([route(VIDEO), Route(TRANSCRIPT, "generic", doc_key=TRANSCRIPT, dedup_key=TRANSCRIPT)])
    store.record(TRANSCRIPT, "failed", "http_403")
    store.record(KEY, state, None if state == "ok" else "unavailable", chars=900)
    assert store.reroute(route) == 1
    assert rows(store)[TRANSCRIPT][:3] == ["youtube", KEY, expected]
    assert rows(store)[VIDEO] == ["youtube", KEY, state, 900]
    assert bool(store.pending("youtube")) == (expected == "pending")
    assert store.reroute(route) == 0
    store.close()


def test_a_new_transcript_link_to_a_saved_video_is_not_fetched(tmp_path: Path):
    store = Store(tmp_path)
    store.add([route(VIDEO)])
    store.record(KEY, "ok", chars=900)
    store.add([route(TRANSCRIPT)])
    assert not store.pending("youtube") and not store.pending("generic")
    store.close()
