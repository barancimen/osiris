"""Read PDFs and local DjVu files that have no text layer, usually scans.

`osiris run` does this on its own once its generic and local-file lanes are done, and `osiris ocr`
does it alone. OCR takes seconds per page, so a long scan must not hold up anything else. It works
through PDFs recorded with no usable text: a local file is read where it is and never changed, and
a web PDF is downloaded again, since only its text was kept, to a temporary file that is then
deleted. A DjVu file's pages are drawn by DjVuLibre's ddjvu (see djvu.py). Each file is tried once,
unless --retry is given. The unit of work is a page, so every core stays busy even when only one
long book is left.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import signal
import subprocess
import time
import uuid
from collections.abc import Iterable
from io import BytesIO
from pathlib import Path
from urllib.parse import unquote, urlsplit

import aiohttp

from . import djvu, extract
from .localfile import candidate_paths
from .route import doc_id
from .store import Store

log = logging.getLogger(__name__)

DEFAULT_LANG = "eng"
DPI = 200
PAGE_TIMEOUT = 180  # seconds for one page
DOC_TIMEOUT = 3 * 3600  # a whole book; what's read by then is kept
DOC_SECONDS_PER_PAGE = 30  # a book too long for DOC_TIMEOUT gets this long for each page
RENDER_SECONDS = 60  # on top of PAGE_TIMEOUT, for drawing a page before tesseract sees it
TRIED = "ocr"
LANES = ("generic", "localfile")  # the lanes whose PDFs can come back with no text
# the manifest rows OCR can read: PDFs from either lane, and DjVu files on this computer
READABLE = ("(content_type = 'application/pdf' OR lower(url) LIKE '%.pdf%'"
            " OR (lane = 'localfile' AND (lower(url) LIKE '%.djvu' OR lower(url) LIKE '%.djv')))")


def _page_text(image: bytes, lang: str, orient: bool = False) -> str:
    # orient: find which way up the page is first (tesseract's osd), so a sideways or upside-down
    # page is turned before it's read, as scanned slides often are; an upright page reads the same
    mode = ["--psm", "1"] if orient else []
    # one thread per tesseract: the workers are the unit of parallelism
    result = subprocess.run(["tesseract", "stdin", "stdout", "-l", lang, *mode], input=image, capture_output=True,
                            timeout=PAGE_TIMEOUT, env={**os.environ, "OMP_THREAD_LIMIT": "1"})
    if result.returncode:
        raise RuntimeError(result.stderr.decode("utf-8", "replace")[-200:])
    return result.stdout.decode("utf-8", "replace").replace("\f", "").strip()


def pdf_info(path: str) -> dict:
    """Runs in an OCR worker: how many pages to read, and what the PDF or DjVu file says about itself."""
    import pypdfium2 as pdfium

    signal.alarm(PAGE_TIMEOUT)
    pdf = None
    try:
        if djvu.is_djvu(path):
            return djvu.info(path)
        pdf = pdfium.PdfDocument(path)
        meta = pdf.get_metadata_dict(skip_empty=True)
        return {"pages": len(pdf), "title": meta.get("Title"), "author": meta.get("Author")}
    except Exception as e:
        return {"error": f"ocr_error:{type(e).__name__}:{str(e)[:80]}"}
    finally:
        signal.alarm(0)
        if pdf is not None:
            pdf.close()


def read_page(path: str, index: int, lang: str, orient: bool = False) -> dict:
    """Runs in an OCR worker. The PDF is only opened for reading. The text comes back as "page", not
    "text", because repairs that rejoin words have to see the whole document."""
    import pypdfium2 as pdfium

    def stop(*_):  # raising lets subprocess.run kill the tesseract it's waiting on
        raise SystemExit(1)

    signal.signal(signal.SIGTERM, stop)
    signal.alarm(PAGE_TIMEOUT + RENDER_SECONDS)
    started = time.monotonic()
    pdf = None
    try:
        if djvu.is_djvu(path):
            image = djvu.render_page(path, index, DPI, RENDER_SECONDS)
        else:
            pdf = pdfium.PdfDocument(path)
            page = pdf[index]
            buffer = BytesIO()
            page.render(scale=DPI / 72, grayscale=True).to_pil().save(buffer, "PNG")
            page.close()
            image = buffer.getvalue()
        text = _page_text(image, lang, orient)
    except subprocess.TimeoutExpired:
        text = ""  # one bad page shouldn't cost the rest of the book
    except SystemExit:
        os._exit(1)  # the pool would catch it and keep the worker, while waiting for it to end
    except Exception as e:
        return {"error": f"ocr_error:{type(e).__name__}:{str(e)[:80]}", "seconds": time.monotonic() - started}
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        if pdf is not None:
            pdf.close()
    return {"page": text, "seconds": time.monotonic() - started}


def pages_to_doc(pages: list[str], title: str | None, author: str | None, error: str | None) -> dict:
    """Runs in an OCR worker, so the repairs to a whole book don't hold up the main process."""
    text = "\n\n".join(p for p in pages if p)
    title = title or next((ln.strip() for ln in text.splitlines() if ln.strip()), None)
    return {"text": text, "title": title, "author": author, "error": error}


pages_to_doc.pdf_text = True  # tesseract breaks words at line ends like a typesetter: clean.py rejoins them


def _languages() -> set[str]:
    listed = subprocess.run(["tesseract", "--list-langs"], capture_output=True, text=True, timeout=30)
    return set((listed.stdout + listed.stderr).split())


def can_orient() -> bool:
    """Whether tesseract can tell which way up a page is: its osd data comes with most installs."""
    return bool(shutil.which("tesseract")) and "osd" in _languages()


def unavailable(lang: str) -> str | None:
    """Why OCR can't run in these languages, if so. Checked up front because a page that fails for
    this reason would otherwise count as the PDF's one try."""
    if not shutil.which("tesseract"):
        return ("tesseract isn't installed. On Debian/Ubuntu: apt install tesseract-ocr "
                "(and tesseract-ocr-tur etc. for other languages); on macOS: brew install tesseract")
    have = _languages()
    missing = [code for code in lang.split("+") if code not in have]
    if missing:
        return (f"tesseract has no language pack for {', '.join(missing)}. On Debian/Ubuntu: "
                + " ".join(f"apt install tesseract-ocr-{code}" for code in missing))
    return None


def candidates(store: Store, retry: bool = False, lanes: Iterable[str] = LANES) -> list[tuple]:
    """(doc_key, url, final_url, lane, chars so far) for PDFs recorded with no usable text."""
    tried = "" if retry else f" AND instr(tried, ',{TRIED}') = 0"
    lanes = tuple(lanes)
    rows = store.db.execute(
        "SELECT doc_key, MIN(url), MAX(final_url), lane, COALESCE(MAX(chars), 0) FROM urls"
        f" WHERE lane IN ({', '.join('?' * len(lanes))})"
        " AND ((status = 'failed' AND reason = 'no_text') OR status = 'thin')"
        f" AND {READABLE}{tried}"
        " GROUP BY doc_key ORDER BY MIN(rowid)",
        lanes,
    ).fetchall()
    return store._only(rows)


def forced_rows(store: Store, keys: list[str]) -> list[tuple]:
    """The same row as candidates(), for PDFs you've chosen to OCR whatever their status."""
    rows = []
    for key in keys:
        row = store.db.execute(
            "SELECT doc_key, MIN(url), MAX(final_url), lane, COALESCE(MAX(chars), 0) FROM urls WHERE doc_key = ?"
            " AND lane IN ('generic', 'localfile') GROUP BY doc_key", (key,)
        ).fetchone()
        if row:
            rows.append(row)
    return rows


async def _download(session: aiohttp.ClientSession, url: str, path: Path) -> str | None:
    """None when the PDF is on disk, else why it isn't."""
    try:
        async with session.get(url) as resp:
            if resp.status != 200:
                return f"http_{resp.status}"
            if extract.over_limit(resp.headers.get("Content-Length")):
                return extract.OVER_LIMIT
            first = True
            with open(path, "wb") as f:
                async for chunk in resp.content.iter_chunked(2**16):
                    if first and not chunk.startswith(b"%PDF"):
                        return "not_a_pdf"
                    first = False
                    f.write(chunk)
                    if extract.over_limit(f.tell()):
                        return extract.OVER_LIMIT
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
        return f"network:{type(e).__name__}"
    return None


READING: dict[str, list] = {}  # address of a file being read with OCR: [its name, pages read, pages]
COUNT = [0, 0]  # files read with OCR so far this run, and to read


def progress() -> str:
    """What OCR is reading now, for a run's progress line, or "" while it isn't reading anything."""
    if not READING:
        return ""
    files = "; ".join(f"{name}, {done:,} of {pages:,} pages read" for name, done, pages in READING.values())
    return f"OCR: {files}; {COUNT[0]:,} of {COUNT[1]:,} files done"


def _name(url: str) -> str:
    name = unquote(urlsplit(url).path).rstrip("/").rsplit("/", 1)[-1] or url
    return name if len(name) <= 60 else name[:59] + "…"


async def run_ocr(store: Store, lang: str, workers: int, mem_mb: int, retry: bool = False, limit: int | None = None,
                  lanes: Iterable[str] = LANES, forced: list[str] | None = None) -> None:
    """With `forced` (doc keys, the fixes you asked for), only those are read, and any text that differs
    from the document's replaces it: review kept the earlier version, and you choose between them."""
    todo = forced_rows(store, forced) if forced is not None else candidates(store, retry, lanes)[:limit]
    log.info("ocr: %d PDFs and DjVu files with no usable text, language %s, %d pages at a time", len(todo), lang, workers)
    if not todo:
        return
    orient = await asyncio.to_thread(can_orient)
    if not orient:
        log.info("ocr: tesseract has no osd data, so sideways or upside-down pages will come out garbled. "
                 "On Debian/Ubuntu: apt install tesseract-ocr-osd")
    pool = extract.WorkerPool(workers, mem_mb)
    READING.clear()
    COUNT[:] = [0, len(todo)]
    open_pdfs = asyncio.Semaphore(workers)  # downloaded or being read
    page_slots = asyncio.Semaphore(workers)  # one core each; first come first served, so PDFs finish in turn
    outcome: dict[str, int] = {}
    finished = 0
    headers = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36"}

    async def read(path: Path, url: str) -> dict:
        async with page_slots:
            info = await pool.run(pdf_info, str(path))
        if "pages" not in info:
            return {"text": "", "error": info.get("error")}
        log.info("ocr: reading %s, %d page%s, file %d of %d", _name(url), info["pages"], "s" * (info["pages"] != 1),
                 COUNT[0] + len(READING) + 1, COUNT[1])
        READING[url] = [_name(url), 0, info["pages"]]
        spent, problem = 0.0, None  # seconds of work, which is what the limit is on: waiting for a core doesn't count
        limit = max(DOC_TIMEOUT, info["pages"] * DOC_SECONDS_PER_PAGE)

        async def page(index: int) -> str:
            nonlocal spent, problem
            async with page_slots:
                if spent > limit:
                    problem = "ocr_timeout"  # what's read by then is kept
                    return ""
                res = await pool.run(read_page, str(path), index, lang, orient)
            READING[url][1] += 1
            spent += res.get("seconds", 0.0)
            problem = problem or res.get("error")
            return res.get("page") or ""

        try:
            pages = await asyncio.gather(*(page(i) for i in range(info["pages"])))
            async with page_slots:
                return await pool.run(pages_to_doc, pages, info.get("title"), info.get("author"), problem)
        finally:
            READING.pop(url, None)

    async def one(session: aiohttp.ClientSession, doc_key: str, url: str, final_url: str | None, lane: str, chars: int) -> None:
        nonlocal finished
        async with open_pdfs:
            temp = None
            if lane == "localfile":
                path = next((p for p in candidate_paths(url) if p.is_file()), None)
                if path is None:
                    outcome["file_missing"] = outcome.get("file_missing", 0) + 1
                    return  # not tried: it may just be on another machine
                if extract.over_limit(path.stat().st_size):
                    outcome[extract.OVER_LIMIT] = outcome.get(extract.OVER_LIMIT, 0) + 1
                    return  # not tried: the limit may be raised
                if djvu.is_djvu(path) and djvu.missing():
                    outcome[djvu.MISSING] = outcome.get(djvu.MISSING, 0) + 1
                    return  # not tried either: it can be once DjVuLibre is installed
            else:
                temp = path = store.tmp_dir / f"{uuid.uuid4().hex}.pdf"
                problem = await _download(session, final_url or url, temp)
                if problem:
                    temp.unlink(missing_ok=True)
                    outcome[problem] = outcome.get(problem, 0) + 1
                    if not problem.startswith("network") and problem != extract.OVER_LIMIT:
                        store.mark_tried(doc_key, TRIED)
                    return
            try:
                res = await read(path, url)
            finally:
                if temp is not None:  # only ever a download of ours, never one of your files
                    temp.unlink(missing_ok=True)
        store.mark_tried(doc_key, TRIED)
        text = (res.get("text") or "").strip()
        finished += 1
        COUNT[0] = finished
        if forced is not None:
            old = store.read_doc(doc_id(doc_key))
            improved = bool(text) and (old is None or text != old[1].strip())
        else:
            improved = len(text) > chars
        if not improved:
            key = res.get("error") or "no_more_text"
            outcome[key] = outcome.get(key, 0) + 1
            log.info("ocr: %d of %d, nothing new from %s", finished, len(todo), url[:90])
            store.commit()
            return
        meta = {"url": url, "final_url": final_url if final_url != url else None,
                "source": f"file:{'djvu' if djvu.is_djvu(path) else 'pdf'}:ocr" if lane == "localfile" else "pdf:ocr",
                "title": res.get("title"), "author": res.get("author")}
        written = store.write_doc(doc_key, meta, text)
        ok = written >= extract.MIN_CHARS
        store.record(doc_key, "ok" if ok else "thin", None if ok else "short", chars=written)
        store.commit()
        outcome["read"] = outcome.get("read", 0) + 1
        log.info("ocr: %d of %d, %d characters from %s", finished, len(todo), written, url[:90])

    timeout = aiohttp.ClientTimeout(total=300, sock_connect=20)
    try:
        async with aiohttp.ClientSession(headers=headers, timeout=timeout) as session:
            await asyncio.gather(*(one(session, *row) for row in todo))
    except asyncio.CancelledError:
        pool.kill()  # the PDF in progress is tried again next run; pool.shutdown() would wait it out
        raise
    else:
        pool.shutdown()
    finally:
        READING.clear()
        store.commit()
        for key, n in sorted(outcome.items(), key=lambda kv: -kv[1]):
            print(f"{n:>7}  {key}")
