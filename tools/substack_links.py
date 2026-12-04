#!/usr/bin/env python3
"""Lists the Substack links in the archive that aren't links to posts, for going through by hand.

    .venv/bin/python tools/substack_links.py > substack_links.tsv

These are profiles, notes, publications' home and archive pages, their other pages, and Substack's
own pages. osiris fetched each as one ordinary web page, so a home page was saved as that page, not
as the publication's posts. To get every post of a publication, add it to a substack.txt.

Links on custom domains count too. A custom domain is taken for a Substack when DNS says its
address, or that address with www in front, is an alias of target.substack-custom-domains.com,
which is how Substack serves them. That's one DNS lookup per site in the archive, and no request
to any site. A link counts as a post if it or the address it ended up at is a post's: /p/<slug>
on a publication, or substack.com/home/post/p-<id>, /inbox/post/<id> and /@<name>/p-<id>.

The output is tab-separated with a header line: kind, status (with the reason if it isn't ok),
publication, whether that publication is in a substack.txt, title and link, sorted by kind and
publication. The lists checked are those in the page's Tab backups folders and any --substacks
given. A count by kind goes to stderr. The manifest is only read.
"""

from __future__ import annotations

import argparse
import json
import re
import socket
import sqlite3
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from osiris import substack  # noqa: E402

CUSTOM_TARGET = "target.substack-custom-domains.com"
LOOKUPS = 32  # DNS lookups at once
PUBLICATION_POST = re.compile(r"/p/[^/]+")
APP_POST = re.compile(r"/(?:home/post/p-\d+|inbox/post/\d+|@[^/]+/p-\d+|app-link/post)")
APP_PUBLICATION = re.compile(r"/pub/([a-z0-9-]+)(/p/[^/]+)?", re.I)  # open.substack.com
PROFILE = re.compile(r"/(?:@([^/]+)|profile/\d+-([^/]+))", re.I)
NOTE = re.compile(r"/(?:@[^/]+/)?note/", re.I)
KINDS = ("profile", "note", "home page", "archive", "publication page", "Substack page", "other")


def is_substack_host(host: str) -> bool:
    return host == "substack.com" or host.endswith(".substack.com")


def custom_domain(host: str) -> bool:
    for name in (host,) if host.startswith("www.") else (host, f"www.{host}"):
        try:
            canonical, aliases, _ = socket.gethostbyname_ex(name)
        except (OSError, UnicodeError):
            continue
        if canonical == CUSTOM_TARGET or CUSTOM_TARGET in aliases:
            return True
    return False


def split(url: str | None) -> tuple[str, str]:
    try:
        parts = urlsplit(url or "")
        return (parts.hostname or "").lower(), parts.path
    except ValueError:
        return "", ""


def is_post(url: str | None, custom: set[str]) -> bool:
    host, path = split(url)
    if host == "open.substack.com":
        m = APP_PUBLICATION.match(path)
        return bool(m and m.group(2))
    if host == "substack.com":
        return bool(APP_POST.match(path))
    return (is_substack_host(host) or host in custom) and bool(PUBLICATION_POST.match(path))


def classify(url: str) -> tuple[str, str]:
    """(kind, publication) for a Substack link that isn't a post."""
    host, path = split(url)
    if host in ("substack.com", "www.substack.com"):
        if NOTE.match(path):
            m = PROFILE.match(path)
            return "note", f"@{m.group(1)}" if m and m.group(1) else ""
        if m := PROFILE.match(path):
            return "profile", f"@{m.group(1) or m.group(2)}"
        return "Substack page", ""
    if host == "open.substack.com":
        m = APP_PUBLICATION.match(path)
        return ("publication page", f"{m.group(1).lower()}.substack.com") if m else ("other", "")
    if host.endswith(".substack.com") and not host.startswith(("www.", "open.")) and host.count(".") > 2:
        return "other", host  # email.mg1.substack.com and the like: links that redirect
    if NOTE.match(path):
        return "note", host
    if path in ("", "/"):
        return "home page", host
    if path.rstrip("/") == "/archive":
        return "archive", host
    return "publication page", host


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", default=str(REPO / "data"), help="the archive's folder (default: %(default)s)")
    ap.add_argument("--substacks", action="append", default=[], metavar="PATH",
                    help="also check this list of Substacks, or the substack.txt in this folder (repeatable)")
    args = ap.parse_args()
    out = Path(args.out).expanduser()
    manifest = out / "manifest.sqlite"
    if not manifest.is_file():
        sys.exit(f"no manifest at {manifest}")
    db = sqlite3.connect(f"file:{manifest}?mode=ro", uri=True)
    rows = db.execute("SELECT url, final_url, status, reason, title FROM urls"
                      " WHERE url LIKE 'http%' AND lane IN ('generic', 'singlefile')").fetchall()

    hosts = {h for url, final, *_ in rows for h in (split(url)[0], split(final)[0]) if h and not is_substack_host(h)}
    print(f"checking {len(hosts):,} sites for Substacks on custom domains, by DNS", file=sys.stderr)
    with ThreadPoolExecutor(LOOKUPS) as pool:
        custom = {h for h, yes in zip(sorted(hosts), pool.map(custom_domain, sorted(hosts))) if yes}

    try:
        folders = json.loads((out / "ui.json").read_text(encoding="utf-8")).get("backups") or []
    except (OSError, ValueError):
        folders = []
    lists = [p for p in (Path(f).expanduser() for f in [*folders, *args.substacks]) if p.exists()]
    listed = {h.removeprefix("www.") for h in substack.listed(lists, quiet=True)}

    found = []
    for url, final, status, reason, title in rows:
        host = split(url)[0]
        if not (is_substack_host(host) or host in custom) or is_post(url, custom) or is_post(final, custom):
            continue
        kind, publication = classify(url)
        state = status if status == "ok" or not reason else f"{status}: {reason}"
        in_list = "yes" if publication and publication.removeprefix("www.") in listed else ""
        found.append((KINDS.index(kind), kind, state, publication, in_list, " ".join((title or "").split()), url))
    found.sort(key=lambda r: (r[0], r[3].removeprefix("www."), r[6]))

    print("kind\tstatus\tpublication\tin substack.txt\ttitle\tlink")
    for row in found:
        print("\t".join(row[1:]))
    counts = Counter(row[1] for row in found)
    print(f"{len(found):,} links that aren't posts: "
          + ", ".join(f"{kind} {counts[kind]:,}" for kind in KINDS if counts[kind])
          + f". {len(custom):,} sites in the archive are Substacks on custom domains", file=sys.stderr)


if __name__ == "__main__":
    main()
