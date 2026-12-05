"""The folders your bookmarks are filed in. A browser's bookmark export (Chrome's bookmarks_*.html,
and the same format from Firefox, Edge, Brave and Safari) nests its links in folders. Each link's
folders are kept in the manifest, by the link's dedup key, and written into its document's front
matter as bookmark_folders, a list with one path for each folder the link was found in:

    bookmark_folders: ["Bookmarks bar / Papers / Retrieval", "Reading list"]

A document that several links share has the folders of all of them. Folders are only ever added:
a bookmark moved or deleted since keeps the folders earlier exports had it in.

Adding the line to a document that's already stored changes nothing else in its file (see
store.with_folders). isis sees that the file changed and reads it again, and since every passage
has the same text as before, it embeds nothing again."""

from __future__ import annotations

import html
import json
import logging
import re
import time
from collections.abc import Iterable
from pathlib import Path

from .dedup import keep, unwrap
from .route import route

log = logging.getLogger(__name__)

EXPORT_GLOB = "bookmarks_*.html"  # what Chrome calls its exports, and what extract_urls.py reads in a backup folder
SEPARATOR = " / "  # between the folders of a path
# A link, matched as extract_urls.py always has, anywhere and in capitals only, so the same links are found.
LINK = re.compile(r'HREF="([^"]*)"')
# A folder's name, or the start or end of a folder's contents. Each is looked for on its own, since
# both patterns start with fixed text, which is found many times faster than a choice between them
# in a file that is mostly icons.
FOLDER = re.compile(r"<(?:(?i:H3)\b[^>]*>(.*?)</(?i:H3)>|(/?)(?i:DL)\b)", re.S)
TAG = re.compile(r"<[^>]*>")
PROGRESS_EVERY = 5.0  # seconds


def unescape_attr(s: str) -> str:
    # html.unescape() also decodes legacy entities without a trailing ';'
    # (e.g. "&reg" in "&registerDownload" -> "®"), so only undo what the
    # bookmarks exporter actually escapes.
    return (s.replace('&quot;', '"').replace('&lt;', '<')
             .replace('&gt;', '>').replace('&#39;', "'").replace('&amp;', '&'))


def links(text: str) -> list[tuple[str, tuple[str, ...]]]:
    """(URL, the folders it's in, outermost first) for each link of a bookmark export, in the file's
    order. A link outside every folder has none: Chrome writes what is directly in Other bookmarks
    and Mobile bookmarks that way, and only gives the bookmarks bar a folder of its own."""
    found = []
    stack: list[str] = []  # the folders open here; '' for a list with no name, such as the outermost
    name = ""  # the folder name just read, whose contents come next
    here: tuple[str, ...] = ()  # the named folders in the stack
    marks = FOLDER.finditer(text)
    mark = next(marks, None)
    for link in LINK.finditer(text):
        while mark is not None and mark.start() < link.start():
            title, closing = mark.groups()
            if title is not None:
                name = " ".join(html.unescape(TAG.sub("", title)).split())  # on one line, whatever it holds
            else:
                if not closing:
                    stack.append(name)
                elif stack:
                    stack.pop()
                name = ""
                here = tuple(folder for folder in stack if folder)
            mark = next(marks, None)
        if url := unescape_attr(link.group(1)).strip():
            found.append((url, here))
    return found


def path_of(folders: Iterable[str]) -> str:
    """A link's folders as one path, the way the document says them. A folder's name is kept as it
    is, so one with a slash in it reads like two folders only if the slash has spaces around it."""
    return SEPARATOR.join(folders)


def read_export(path: str | Path) -> list[tuple[str, tuple[str, ...]]]:
    with open(path, encoding="utf-8", errors="replace") as f:
        return links(f.read())


def exports_in(paths: Iterable[str | Path]) -> list[Path]:
    """The bookmark exports named, and those in the folders named."""
    found = []
    for path in map(Path, paths):
        found += sorted(path.glob(EXPORT_GLOB)) if path.is_dir() else [path]
    return found


def read_list(path: str | Path) -> list[tuple[str, str]]:
    """(URL, folder path) pairs as `extract_urls.py --folders-out` wrote them, one JSON list a line."""
    with open(path, encoding="utf-8") as f:
        return [tuple(json.loads(line)) for line in f if line.strip()]


def record(store, pairs: Iterable[tuple[str, str]]) -> tuple[int, int]:
    """Keep each link's folder path in the manifest, whether or not the link is in it yet, under the
    key `osiris run` gives the link. A link the manifest has under another key, from the rules of
    the day it was added, is recorded under that one too, so its document is found either way.
    Returns (links in a folder, folder paths not recorded before)."""
    rows, links = set(), set()
    for url, path in pairs:
        target = unwrap(url)  # as extract_urls.py lists it
        if path and keep(target) and (r := route(target)) is not None:
            links.add(r.dedup_key)
            rows.add((r.dedup_key, path))
            if (stored := store.dedup_key_of(r.url)) and stored != r.dedup_key:
                rows.add((stored, path))
    return len(links), store.add_bookmark_folders(sorted(rows))


def write_into_documents(store) -> tuple[int, int]:
    """Make every stored document whose links are in bookmark folders say so in its front matter.
    Documents that already do aren't written, so running this again changes nothing. Returns
    (documents with folders, documents changed)."""
    folders = store.bookmark_folders_by_doc()
    changed, logged = 0, time.monotonic()
    for i, (did, paths) in enumerate(folders.items(), 1):
        changed += store.write_folders_line(did, paths)
        if time.monotonic() - logged > PROGRESS_EVERY:
            logged = time.monotonic()
            log.info("bookmark folders: %d of %d documents checked, %d changed", i, len(folders), changed)
    return len(folders), changed


def update(store, pairs: Iterable[tuple[str, str]]) -> str:
    """Record these links' folders and bring the stored documents up to date. Returns what was done, to be shown."""
    in_folders, _ = record(store, pairs)
    documents, changed = write_into_documents(store)
    return (f"Read the bookmark folders of {in_folders:,} link{'' if in_folders == 1 else 's'}. {documents:,} saved "
            f"{'document has' if documents == 1 else 'documents have'} bookmark folders, {changed:,} of them added or "
            "changed just now.")
