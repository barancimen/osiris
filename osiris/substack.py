"""Every post of the Substacks named in lists, one per line.

A list is substack.txt at the top of a folder of tab backups, or a file of any name given with
--substacks. A line can be a Substack's name, its address (a custom domain too) or any link into it.
Each run that fetches web pages first asks each Substack's archive (/api/v1/archive) for its posts,
newest first, down to the newest post the last finished walk saw, and queues them in the generic
lane like any other link. The archive is asked the way Chrome would ask, because Substack's Cloudflare
refuses plain Python clients from some connections. The first walk lists the whole archive. How far each Substack has got is
kept in the manifest's substacks table.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from urllib.parse import urlsplit

from curl_cffi import CurlError
from curl_cffi.requests import AsyncSession

from . import accounts
from .generic import parse_retry_after
from .route import route
from .store import Store, now_iso

log = logging.getLogger(__name__)

LIST_NAME = "substack.txt"  # in a folder of tab backups, the one file read as a list, and only at its top
PAGE = 25  # posts per page: the most the archive gives at once
PAGE_DELAY = 1.0  # seconds between pages
TRIES = 4  # for a page that gets 429 or a server error
FIRST_WAIT = 10.0  # seconds before trying such a page again, doubled each time unless Retry-After says
NAME = re.compile(r"[a-z0-9][a-z0-9-]*", re.I)  # name.substack.com
HOST = re.compile(r"(?:[a-z0-9-]+\.)+[a-z]{2,63}", re.I)
APP_LINK = re.compile(r"/pub/([a-z0-9-]+)", re.I)  # open.substack.com/pub/name/p/post
CURL_WORDS = re.compile(r"^Failed to perform, curl: \(\d+\) |\.? See https://curl\.se\S* first for more details\.$")


def publication(line: str) -> str | None:
    """The host of the Substack a line names, or None if it doesn't name one."""
    if NAME.fullmatch(line):
        return f"{line.lower()}.substack.com"
    parts = urlsplit(line if "://" in line else f"https://{line}")
    try:
        host = (parts.hostname or "").lower()
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not HOST.fullmatch(host):
        return None
    if host == "open.substack.com":
        m = APP_LINK.match(parts.path)
        return f"{m.group(1).lower()}.substack.com" if m else None
    if host in ("substack.com", "www.substack.com"):  # the home page or someone's profile, not a publication
        return None
    return host


def parse_list(text: str) -> list[str]:
    """The hosts of the Substacks in a list. Every line has to name one, blank lines and # comments
    aside: NotAList names the first line that doesn't."""
    hosts = []
    for n, line in enumerate(text.splitlines(), 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        host = publication(line)
        if not host:
            what = "is someone's profile, not their Substack" if "substack.com/@" in line.lower() else "isn't a Substack"
            raise accounts.NotAList(f"line {n} {what}: {line[:60]}", len(hosts))
        hosts.append(host)
    return hosts


def read_list(path: Path) -> list[str]:
    return accounts.read_list(path, parse_list, "Substacks")


def listed(paths: list[Path], quiet: bool = False) -> list[str]:
    """The Substacks in every list under these paths, each once, with or without www."""
    hosts: dict[str, str] = {}
    for host in accounts.listed(paths, quiet, LIST_NAME, parse_list, "Substacks"):
        hosts.setdefault(host.removeprefix("www."), host)
    return list(hosts.values())


def _other_spelling(host: str) -> str | None:
    """The same domain with or without www, where a custom domain's archive may be instead: some
    answer only at www, and the bare name can redirect only the home page, or be parked elsewhere."""
    if host.endswith(".substack.com"):
        return None
    return host.removeprefix("www.") if host.startswith("www.") else f"www.{host}"


class Refused(Exception):
    """The archive answered with an HTTP error."""

    def __init__(self, status: int):
        super().__init__(f"HTTP {status}")
        self.status = status


def _busy(e: Exception) -> bool:
    return isinstance(e, Refused) and (e.status == 429 or e.status >= 500)


def _newest(store: Store, host: str) -> str | None:
    row = store.db.execute("SELECT newest FROM substacks WHERE host = ?", (host,)).fetchone()
    return row[0] if row else None


async def _page(session: AsyncSession, host: str, cursor: str | None) -> dict:
    params = {"sort": "new", "limit": PAGE, **({"cursor": cursor} if cursor else {})}
    for attempt in range(TRIES):
        resp = await session.get(f"https://{host}/api/v1/archive", params=params, allow_redirects=True)
        if (resp.status_code == 429 or resp.status_code >= 500) and attempt < TRIES - 1:
            wait = parse_retry_after(resp.headers.get("Retry-After")) or FIRST_WAIT * 2**attempt
            log.info("substack: %s: HTTP %d, trying again in %.0f seconds", host, resp.status_code, wait)
            await asyncio.sleep(wait)
            continue
        if resp.status_code >= 400:
            raise Refused(resp.status_code)
        try:
            data = json.loads(resp.content)
        except ValueError:
            data = None
        if not isinstance(data, dict) or not isinstance(data.get("posts"), list):
            raise ValueError("its archive sent something that isn't a page of posts")
        return data
    raise AssertionError("unreachable")


async def _walk(session: AsyncSession, host: str, newest: str | None, found: list[str]) -> str:
    """Add the addresses of the posts published after `newest` to `found`, newest first, and return
    the date of the newest post."""
    try:
        data = await _page(session, host, None)
    except (Refused, CurlError, ValueError) as e:
        other = _other_spelling(host)
        if not other or _busy(e):
            raise
        try:
            data = await _page(session, other, None)
        except (Refused, CurlError, ValueError):
            raise e from None
        host = other
    top = newest or ""
    while True:
        posts = [p for p in data["posts"] if isinstance(p, dict)]
        for post in posts:
            date = str(post.get("post_date") or "")
            if newest and date and date <= newest:
                return top
            top = max(top, date)
            url = post.get("canonical_url") or (f"https://{host}/p/{post['slug']}" if post.get("slug") else None)
            if url:
                found.append(url)
        cursor = data.get("nextCursor")
        if not posts or not cursor:
            return top
        await asyncio.sleep(PAGE_DELAY)
        data = await _page(session, host, cursor)


async def queue_posts(store: Store, hosts: list[str]) -> None:
    """Queue the posts of these Substacks that aren't in the manifest yet."""
    log.info("substack: listing the new posts of %d Substack%s", len(hosts), "" if len(hosts) == 1 else "s")
    async with AsyncSession(impersonate="chrome", headers={"Accept": "application/json"}, timeout=60) as session:
        for host in hosts:
            newest, found, top = _newest(store, host), [], None
            try:
                top = await _walk(session, host, newest, found)
            except Refused as e:
                if e.status in (404, 406):
                    log.warning("substack: %s has no Substack archive%s, so it may not be a Substack", host,
                                "" if host.endswith(".substack.com") else ", with or without www")
                else:
                    log.warning("substack: %s: its archive answered HTTP %d, so the next run tries again", host, e.status)
            except (CurlError, ValueError) as e:
                log.warning("substack: %s: its archive couldn't be read, so the next run tries again: %s",
                            host, CURL_WORDS.sub("", str(e)) or type(e).__name__)
            added = store.add(r for r in map(route, found) if r)[0] if found else 0
            if top is not None:
                store.db.execute("INSERT OR REPLACE INTO substacks (host, checked_at, newest) VALUES (?, ?, ?)",
                                 (host, now_iso(), top or newest))
            store.commit()
            posts = f"{len(found):,} post{'' if len(found) == 1 else 's'}"
            if found:
                log.info("substack: %s: %s, %s of them queued", host,
                         f"{posts} in its archive" if newest is None else f"{posts} published since the last run", f"{added:,}")
            elif top is not None:
                log.info("substack: %s: %s", host, "nothing in its archive" if newest is None else "nothing new")
