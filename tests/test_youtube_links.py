"""Links to a video's transcript count as the video, and a video that can't be played says why."""

from pathlib import Path

import pytest
import youtube_transcript_api
from youtube_transcript_api._errors import VideoUnplayable

from osiris import youtube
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


@pytest.mark.parametrize("words, details, reason", [
    ("This video is private", ["If the owner of this video has granted you access, please ", "sign in", "."], "private"),
    ("This video has been removed for violating YouTube's Community Guidelines", [], "removed"),
    ("This video is no longer available because the YouTube account associated with this video has been terminated.", [], "account_terminated"),
    ("This video is available to this channel's members on level: Tier (or any higher priced level).", [], "members_only"),
    ("Please sign in", ["This helps protect our community. ", "Learn more"], "needs_sign_in"),
    ("Video unavailable", ["The uploader has not made this video available in your country"], "not_in_your_country"),
    ("Something new", [], "VideoUnplayable"),
    (None, [], "VideoUnplayable"),
])
def test_an_unplayable_video_says_why(monkeypatch, words, details, reason):
    def refuse(self, video_id):
        raise VideoUnplayable(video_id, words, details)

    monkeypatch.setattr(youtube_transcript_api.YouTubeTranscriptApi, "list", refuse)
    assert youtube.fetch_video("aaaaaaaaaaa") == {"status": "failed", "reason": reason}
