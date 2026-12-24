import argparse
import hashlib
import json
import pathlib
import re
import glob
import os
import sqlite3
import sys

REPO_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, REPO_DIR)  # works under python -I and from any cwd
import osiris.bookmarks  # noqa: E402
import osiris.dedup  # noqa: E402
from osiris.bookmarks import path_of, read_export  # noqa: E402
from osiris.dedup import keep, dedup_key, unwrap  # noqa: E402  (shared with the osiris manifest)

# Only explicitly saved links: bookmarks + Session Buddy + a hand-written more.txt list, web pages and local
# files (file://). htu_*.tsv (browser history) and twitter-Following-*.json are excluded.

# What a Session Buddy file holds. Sessions are the windows and tabs you saved, which Session Buddy
# calls collections: its backups and its exports both have them. History is the snapshots it takes
# by itself of the windows you have open, which only backups have. A snapshot lists every open tab,
# so history repeats most tabs many times and adds the pages that were open but never saved.
SESSION_BUDDY_PARTS = ('sessions', 'history')

def extract_bookmarks(path):
    """(URL, the path of the folders it's in, or '' if it's in none) for each bookmark."""
    return [(u, path_of(folders)) for u, folders in read_export(path)]

def extract_session_buddy(path, parts=('sessions',)):
    """The links of a Session Buddy backup or export, from the parts asked for (SESSION_BUDDY_PARTS)."""
    urls = []
    with open(path, encoding='utf-8', errors='replace') as f:
        data = json.load(f)
    if not isinstance(data, dict):
        return urls
    for col in (data.get('collections') or []) if 'sessions' in parts else []:
        if not isinstance(col, dict):
            continue
        for folder in (col.get('folders') or []):
            if not isinstance(folder, dict):
                continue
            for link in (folder.get('links') or []):
                if isinstance(link, dict) and link.get('url'):
                    urls.append(link['url'].strip())
    for h in (data.get('history') or []) if 'history' in parts else []:
        if not isinstance(h, dict):
            continue
        for win in (h.get('windows') or []):
            if not isinstance(win, dict):
                continue
            for tab in (win.get('tabs') or []):
                if isinstance(tab, dict) and tab.get('url'):
                    urls.append(tab['url'].strip())
    return urls

SCHEME = re.compile(r'^[a-z][a-z0-9+.-]*:', re.I)
BARE_LINK = re.compile(r'^[\w-]+(\.[\w-]+)*\.[a-z]{2,}(:\d+)?([/?#]\S*)?$', re.I)  # example.com/page

def extract_text(path):
    """A hand-written list: the first word of each line, if it's a link. One with no scheme, such as
    example.com/page or www.youtube.com/watch?v=..., is taken as https."""
    urls = []
    with open(path, encoding='utf-8-sig', errors='replace') as f:
        for line in f:
            words = line.split()
            if not words:
                continue
            u = words[0]
            if BARE_LINK.match(u):  # before SCHEME, which would read example.com:8080 as a scheme
                urls.append('https://' + u)
            elif SCHEME.match(u):
                urls.append(u)
    return urls

LINK_LIST = 'more.txt'  # the one hand-written list read in a backup folder; other .txt files are skipped
INPUT_DIR = os.path.normpath(os.path.join(REPO_DIR, '..', 'tab-backups'))
OUTPUT = os.path.join(REPO_DIR, 'all_urls.md')  # default input of `osiris run`

def refuse_to_overwrite(path, input_dir):
    """This rewrites its output, so that must never be one of your files: not in the backup folder,
    and if something's already there, only an earlier list of URLs."""
    if os.path.realpath(os.path.dirname(path) or '.') == os.path.realpath(input_dir):
        sys.exit(f'{path} is in the backup folder {input_dir}: choose another output path')
    if not os.path.exists(path):
        return
    try:
        with open(path, encoding='utf-8') as f:
            lines = [line for line in f if line.strip()]
    except (OSError, ValueError):
        lines = ['not a list']
    # Lists are one URL per line, with anything else ignored by `osiris run`.
    if not all(re.match(r'[a-z][a-z0-9+.-]*:', line.strip(), re.I) for line in lines):
        sys.exit(f"{path} exists and isn't a list of URLs, so it won't be overwritten. Choose another path.")

def rules_digest():
    """Changes with the rules for choosing URLs, so that files read under older rules get read again."""
    h = hashlib.sha256()
    for path in (__file__, osiris.dedup.__file__, osiris.bookmarks.__file__):
        with open(path, 'rb') as f:
            h.update(f.read())
    return h.digest()

def file_key(path, rules):
    h = hashlib.sha256(rules)
    with open(path, 'rb') as f:
        while chunk := f.read(2 ** 20):
            h.update(chunk)
    return h.hexdigest()

def already_read(manifest):
    """Keys of the backup files whose URLs are all in the manifest."""
    try:
        db = sqlite3.connect(pathlib.Path(manifest).resolve().as_uri() + '?mode=ro', uri=True, timeout=5)
        try:
            return {key for (key,) in db.execute('SELECT key FROM input_files')}
        finally:
            db.close()
    except sqlite3.Error:  # no manifest yet, or one from before files were recorded: read everything
        return set()

def main():
    ap = argparse.ArgumentParser(description='Collect unique saved URLs from bookmark and Session Buddy backups.')
    ap.add_argument('--input-dir', default=INPUT_DIR, help=f'backup directory (default: {INPUT_DIR})')
    ap.add_argument('--output', default=OUTPUT, help=f'URL list to write (default: {OUTPUT})')
    ap.add_argument('--manifest', help='skip backup files whose URLs this manifest already has')
    ap.add_argument('--hashes-out', help='add the files read here, for `osiris run --mark-inputs`')
    ap.add_argument('--folders-out', help='add the folders of the bookmarks read here, for `osiris run --bookmark-folders`')
    ap.add_argument('--session-buddy', nargs='*', choices=SESSION_BUDDY_PARTS, default=['sessions'], metavar='PART',
                    help='what to read from Session Buddy files: sessions (the ones you saved, which it calls collections), '
                         'history (its own snapshots of your open windows, in backups only), both, or with nothing after '
                         'it, neither (default: sessions)')
    args = ap.parse_args()

    d = args.input_dir
    refuse_to_overwrite(args.output, d)
    parts = [part for part in SESSION_BUDDY_PARTS if part in args.session_buddy]
    session_buddy = sorted(glob.glob(os.path.join(d, 'session-buddy-*.json')))
    files = []
    files += sorted(glob.glob(os.path.join(d, 'bookmarks_*.html')))
    files += session_buddy if parts else []
    if os.path.isfile(os.path.join(d, LINK_LIST)):
        files.append(os.path.join(d, LINK_LIST))
    if not files and not session_buddy:
        sys.exit(f'no bookmarks_*.html, session-buddy-*.json or {LINK_LIST} in {d}')
    # A Session Buddy file counts as read only for the parts read from it: ask for another part and it's read again.
    asked = ('session-buddy ' + ' '.join(parts)).encode()

    seen = set()
    ordered = []  # first-seen original spelling of each page
    keys = {}  # dedup key of each exact URL, or None if it's filtered out: backups repeat most of their URLs
    rules = rules_digest() if args.manifest else b''
    known = already_read(args.manifest) if args.manifest else set()
    unchanged = 0
    read = []  # (key, file name)
    folders = {}  # (URL as listed, folder path) of each bookmark that's in a folder, in the order first seen
    for path in files:
        name = os.path.basename(path)
        if args.manifest:
            key = file_key(path, rules + asked if path in session_buddy else rules)
            if key in known:
                unchanged += 1
                continue
            known.add(key)  # an identical copy further on needs no reading either
            read.append((key, name))
        filed = []
        if name.startswith('bookmarks_'):
            filed = extract_bookmarks(path)
            urls = [u for u, _ in filed]
        elif name == LINK_LIST:
            urls = extract_text(path)
        else:
            try:
                urls = extract_session_buddy(path, parts)
            except ValueError as e:  # cut short, say: the other files are still read, and this one again next time
                print(f"{name}: left out, because it isn't valid JSON ({e})", file=sys.stderr)
                if args.manifest:
                    read.pop()
                continue
        filtered = added = 0
        for u in urls:
            if u not in keys:
                target = unwrap(u)  # a Google redirect link: the page it leads to
                keys[u] = (dedup_key(target), target) if keep(target) else None
            k = keys[u]
            if k is None:
                filtered += 1
            elif k[0] not in seen:
                seen.add(k[0])
                ordered.append(k[1])
                added += 1
        for u, folder in filed:
            if folder and keys[u] is not None:
                folders[keys[u][1], folder] = None
        print(f'{name}: {len(urls)} total, {filtered} filtered, '
              f'{added} new, running unique {len(seen)}', file=sys.stderr)

    if session_buddy:
        were = {'sessions': 'sessions were', 'history': 'history was'}
        left_out = [part for part in SESSION_BUDDY_PARTS if part not in parts]
        n = len(session_buddy)
        print(f'From Session Buddy files, {were[parts[0]]} read and {were[left_out[0]]} left out.' if parts and left_out
              else 'From Session Buddy files, sessions and history were read.' if parts
              else f'{n} Session Buddy file{" was" if n == 1 else "s were"} left out, since neither sessions nor history '
                   'is asked for.', file=sys.stderr)
    out = args.output
    with open(out, 'w', encoding='utf-8') as f:
        f.write('\n'.join(ordered) + '\n')
    print(f'wrote {out}: {len(ordered)} unique urls', file=sys.stderr)
    if args.manifest:
        print(f'skipped {unchanged} of {len(files)} files, already read and unchanged', file=sys.stderr)
    if args.hashes_out:
        with open(args.hashes_out, 'a', encoding='utf-8') as f:
            f.writelines(f'{key}\t{name}\n' for key, name in read)
    if args.folders_out:
        with open(args.folders_out, 'a', encoding='utf-8') as f:
            f.writelines(json.dumps(pair, ensure_ascii=False) + '\n' for pair in folders)

if __name__ == '__main__':
    main()
