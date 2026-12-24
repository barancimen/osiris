"""Collecting saved URLs from backups: the same page once, in the order first seen."""

import json
import sys
from pathlib import Path

import extract_urls
from osiris.store import Store


def backup(folder: Path, name: str, urls: list[str]) -> None:
    links = [{"url": u} for u in urls]
    (folder / name).write_text(json.dumps({"collections": [{"folders": [{"links": links}]}], "history": []}))


def collect(tmp_path: Path, monkeypatch, *more: str) -> list[str]:
    out = tmp_path / "urls.txt"
    monkeypatch.setattr(sys, "argv", ["extract_urls.py", "--input-dir", str(tmp_path / "in"), "--output", str(out), *more])
    extract_urls.main()
    return [line for line in out.read_text().splitlines() if line]  # an empty list is one empty line


def test_repeats_are_dropped_keeping_the_first_spelling_in_order(tmp_path: Path, monkeypatch, capsys):
    (tmp_path / "in").mkdir()
    backup(tmp_path / "in", "session-buddy-1.json", ["https://b.example/?utm_source=x", "chrome://settings", "https://a.example/"])
    backup(tmp_path / "in", "session-buddy-2.json", ["https://a.example/", "https://b.example/", "chrome://settings", "https://c.example/"])
    assert collect(tmp_path, monkeypatch) == ["https://b.example/?utm_source=x", "https://a.example/", "https://c.example/"]
    report = capsys.readouterr().err
    assert "session-buddy-1.json: 3 total, 1 filtered, 2 new, running unique 2" in report
    assert "session-buddy-2.json: 4 total, 1 filtered, 1 new, running unique 3" in report


def test_a_malformed_address_or_a_damaged_file_does_not_stop_the_rest(tmp_path: Path, monkeypatch, capsys):
    folder = tmp_path / "in"
    folder.mkdir()
    backup(folder, "session-buddy-1.json", ["https://a.example/", "http://[broken/x", "file://[broken/y"])
    (folder / "session-buddy-2.json").write_text('{"collections": [{"folders": [{"li')
    (folder / "more.txt").write_text("http://[broken/x\nhttps://b.example/\n")
    hashes = tmp_path / "hashes"
    more = ("--manifest", str(tmp_path / "none.sqlite"), "--hashes-out", str(hashes))
    assert collect(tmp_path, monkeypatch, *more) == ["https://a.example/", "https://b.example/"]
    report = capsys.readouterr().err
    assert "session-buddy-1.json: 3 total, 2 filtered" in report and "session-buddy-2.json: left out" in report
    assert [line.split("\t")[1] for line in hashes.read_text().splitlines()] == ["session-buddy-1.json", "more.txt"]  # so it's read again


SAVED, SEEN = ["https://saved.example/a", "https://saved.example/b"], ["https://seen.example/c", "https://saved.example/a"]


def session_buddy_files(folder: Path) -> None:
    """A backup and an export as Session Buddy 4 writes them: both hold the sessions you saved, as
    collections, and only the backup holds history, its own snapshots of your open windows."""
    folder.mkdir()
    collections = [{"id": "c1", "sourceType": "local-client", "title": "Reading",
                    "folders": [{"id": "f1", "state": "maximized", "links": [{"url": u, "title": "t", "id": u} for u in SAVED]}]}]
    history = [{"id": "h1", "type": "snapshot-scheduled", "created": 1, "instant": 1,
                "windows": [{"id": "w1", "state": "normal", "tabs": [{"url": u, "title": "t", "id": u, "active": False} for u in SEEN]}]}]
    (folder / "session-buddy-backup-2026-01-02-03-04-05.json").write_text(json.dumps(
        {"format": "nxs.json.v2", "backupId": "b", "created": "2026-01-02T03:04:05.000Z", "collections": collections, "history": history}))
    (folder / "session-buddy-export-2026-02-03-04-05-06.json").write_text(json.dumps(
        {"collections": [{"title": "Later", "folders": [{"state": "minimized", "links": [{"url": "https://saved.example/d", "title": "t"}]}]}]},
        indent=2))


def test_only_the_sessions_of_session_buddy_files_are_read_unless_history_is_asked_for(tmp_path: Path, monkeypatch, capsys):
    session_buddy_files(tmp_path / "in")
    sessions = [*SAVED, "https://saved.example/d"]
    assert collect(tmp_path, monkeypatch) == sessions
    assert "From Session Buddy files, sessions were read and history was left out." in capsys.readouterr().err
    assert collect(tmp_path, monkeypatch, "--session-buddy", "sessions", "history") == [*SAVED, "https://seen.example/c", "https://saved.example/d"]
    assert "From Session Buddy files, sessions and history were read." in capsys.readouterr().err
    assert collect(tmp_path, monkeypatch, "--session-buddy", "history") == SEEN  # the export has none
    assert "From Session Buddy files, history was read and sessions were left out." in capsys.readouterr().err
    assert collect(tmp_path, monkeypatch, "--session-buddy") == []  # neither: not an error, though nothing else is in the folder
    assert "2 Session Buddy files were left out, since neither sessions nor history is asked for." in capsys.readouterr().err


def test_a_session_buddy_file_already_read_is_read_again_when_history_is_asked_for(tmp_path: Path, monkeypatch, capsys):
    session_buddy_files(tmp_path / "in")
    (tmp_path / "in" / "bookmarks_1_2_26.html").write_text('<DL><p><DT><A HREF="https://marked.example/">m</A></DL><p>')
    store = Store(tmp_path / "data")
    manifest, hashes = tmp_path / "data" / "manifest.sqlite", tmp_path / "hashes.txt"

    def run(*parts: str) -> tuple[list[str], str]:
        """As the page's archive run: the files read are recorded once their links are in."""
        hashes.write_text("")
        urls = collect(tmp_path, monkeypatch, "--manifest", str(manifest), "--hashes-out", str(hashes), "--session-buddy", *parts)
        store.mark_inputs_read(line.split("\t", 1) for line in hashes.read_text().splitlines())
        return urls, capsys.readouterr().err

    urls, report = run("sessions")
    assert urls == ["https://marked.example/", *SAVED, "https://saved.example/d"] and "skipped 0 of 3 files" in report
    urls, report = run("sessions")
    assert urls == [] and "skipped 3 of 3 files" in report
    urls, report = run("sessions", "history")  # History ticked: the Session Buddy files again, the bookmarks not
    assert urls == [*SAVED, "https://seen.example/c", "https://saved.example/d"] and "skipped 1 of 3 files" in report
    urls, report = run("sessions", "history")
    assert urls == [] and "skipped 3 of 3 files" in report
    urls, report = run("sessions")  # and unticked again: nothing is new
    assert urls == [] and "skipped 3 of 3 files" in report
    store.close()
