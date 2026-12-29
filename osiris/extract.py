"""CPU-bound text extraction. Runs inside ProcessPoolExecutor workers."""

from __future__ import annotations

import asyncio
import ctypes
import logging
import re
import resource
import signal
import time
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool

from . import clean, safety, tuning

log = logging.getLogger(__name__)

MIN_CHARS = 200  # below this a page is "thin" (JS shell, paywall, bot wall, ...)
RECYCLE_AFTER = 500  # tasks per worker generation: freed address space never shrinks otherwise
TASK_TIMEOUT = 45  # seconds; a pathological document must not wedge the only worker
PDF_SECONDS_PER_PAGE = 0.25  # added to TASK_TIMEOUT, so a very long PDF has time to be read in full

try:
    _libc = ctypes.CDLL("libc.so.6")
except OSError:  # not glibc
    _libc = None


class ExtractionTimeout(Exception):
    pass


def _release_memory() -> None:
    """Hand freed heap back to the OS. Without this the worker keeps its high-water mark
    (~475 MB after a large PDF, ~240 MB after big HTML pages) for the rest of the run."""
    if _libc is not None:
        _libc.malloc_trim(0)


def _on_alarm(signum, frame):
    raise ExtractionTimeout()


MAX_FILE_MB = 50.0  # a larger file is skipped, on this computer or the web; 0 = no limit
OVER_LIMIT = "over_size_limit"


def over_limit(size: int | str | None) -> bool:
    """Whether a file of this many bytes is one to skip. Also takes a Content-Length header, which may be missing."""
    try:
        return bool(MAX_FILE_MB) and int(size or 0) > MAX_FILE_MB * 1e6
    except ValueError:
        return False


def init_worker(mem_mb: int = 0, constants: dict | None = None) -> None:
    safety.install_from_env()
    tuning.set_constants(constants or {})  # what this run was told to use
    # the parent handles Ctrl-C and shuts the pool down
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    # a forked worker starts with the parent's way of stopping on SIGTERM, which does nothing here. The pool
    # ends its workers with SIGTERM when one has died and waits for them, so ignoring it hangs the whole run
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    signal.set_wakeup_fd(-1)  # also the parent's: signals sent to a worker would be reported to it
    if mem_mb:
        # a pathological document then fails with MemoryError instead of swapping the machine
        cap = mem_mb * 2**20
        resource.setrlimit(resource.RLIMIT_DATA, (cap, cap))
    signal.signal(signal.SIGALRM, _on_alarm)
    for name in ("trafilatura", "htmldate", "courlan", "justext", "charset_normalizer", "readability"):
        logging.getLogger(name).setLevel(logging.CRITICAL)


def _trafilatura(data: bytes, url: str, fast: bool):
    import trafilatura

    return trafilatura.bare_extraction(
        data,
        url=url,
        output_format="python",
        include_formatting=True,  # markdown headings, lists, tables, emphasis
        with_metadata=True,
        fast=fast,
        include_comments=False,
        include_tables=True,
        include_links=False,
        include_images=False,
    )


END_OF_PAGE = re.compile(rb"</html\s*>", re.I)
BAD_TAG_NAME = re.compile(rb"""<(/?[a-z][a-z0-9:-]*)[<&"'][^\s/>]*""", re.I)


def repair_html(data: bytes) -> bytes:
    """The page without two mistakes that browsers put up with and that lose all of its text here: an
    </html> before the end, where the parser stops, and a tag name such as "cite<", from <cite<>, which
    makes trafilatura give up."""
    return BAD_TAG_NAME.sub(rb"<\1 ", END_OF_PAGE.sub(b"", data))


def html_to_doc(data: bytes, url: str) -> dict:
    """Main-content markdown + metadata. Repairs the page and falls back to slower extractors only for thin pages."""
    signal.alarm(TASK_TIMEOUT)
    try:
        doc = _trafilatura(data, url, fast=True)
        for fast in (True, False):
            if doc is not None and len(doc.text or "") >= MIN_CHARS:
                break
            if fast:
                data = repair_html(data)
            again = _trafilatura(data, url, fast=fast)
            if again is not None and len(again.text or "") > len((doc and doc.text) or ""):
                doc = again
    except ExtractionTimeout:
        return {"text": "", "error": "extract_timeout"}
    except Exception as e:  # malformed HTML can raise from deep inside lxml
        return {"text": "", "error": f"extract_error:{type(e).__name__}"}
    finally:
        signal.alarm(0)
        _release_memory()
    if doc is None:
        return {"text": ""}
    return {
        "text": doc.text or "",
        "title": doc.title,
        "author": doc.author,
        "date": doc.date,
        "site": doc.sitename,
    }


CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
UNREADABLE_SHARE = 0.05  # of a PDF's characters: real text has next to none, and the one known case had 22%


def pdf_to_doc(path: str) -> dict:
    """Plain text of every page, separated by blank lines."""
    import pypdfium2 as pdfium

    signal.alarm(TASK_TIMEOUT)
    pdf = None
    try:
        pdf = pdfium.PdfDocument(path)
        signal.alarm(TASK_TIMEOUT + int(len(pdf) * PDF_SECONDS_PER_PAGE))
        pages = []
        for i in range(len(pdf)):
            page = pdf[i]
            textpage = page.get_textpage()
            pages.append(textpage.get_text_range().replace("\r\n", "\n").strip())
            textpage.close()
            page.close()
        meta = pdf.get_metadata_dict(skip_empty=True)
    except ExtractionTimeout:
        return {"text": "", "error": "extract_timeout"}
    except Exception as e:  # encrypted, truncated or corrupt PDFs
        return {"text": "", "error": f"pdf_error:{type(e).__name__}"}
    finally:
        signal.alarm(0)
        if pdf is not None:
            pdf.close()
        _release_memory()
    text = "\n\n".join(p for p in pages if p)
    if len(text) - len(CONTROL.sub("", text)) > UNREADABLE_SHARE * len(text):
        # letters drawn as numbered pictures, with nothing saying which letter each is (old TeX papers run
        # through Ghostscript): what comes out is codes, not text, so it's a scan as far as reading goes
        return {"text": "", "producer": meta.get("Producer")}
    title = meta.get("Title") or next((ln.strip() for ln in text.splitlines() if ln.strip()), None)
    return {"text": text, "title": title, "author": meta.get("Author"), "producer": meta.get("Producer")}


pdf_to_doc.pdf_text = True  # its text gets the PDF repairs in clean.py


def decode_text(data: bytes, declared: str | None = None, lexicon: clean.Lexicon | None = None) -> str:
    """Bytes of a text file as text. A byte-order mark decides first, then UTF-8 if the bytes are
    valid UTF-8 (text in another encoding almost never is, by chance), then the declared charset,
    then encoding.guess. When nothing is sure, undecodable bytes become U+FFFD, which the garbage
    check flags, rather than letters that look right and aren't."""
    for bom, name in ((b"\xef\xbb\xbf", "utf-8-sig"), (b"\xff\xfe\x00\x00", "utf-32"), (b"\x00\x00\xfe\xff", "utf-32"),
                      (b"\xff\xfe", "utf-16"), (b"\xfe\xff", "utf-16")):
        if data.startswith(bom):
            try:
                return data.decode(name)
            except UnicodeDecodeError:
                break
    for name in ("utf-8", declared):
        if name:
            try:
                return data.decode(name)
            except (LookupError, UnicodeDecodeError):
                pass
    from .encoding import guess

    text = guess(data, lexicon or clean.lexicon_from_env())
    return text if text is not None else data.decode("utf-8", errors="replace")


def _cleaned(fn, *args) -> dict:
    """Run an extractor and repair its text in the same worker, so every comparison of lengths
    after it, and the manifest's character count, sees the text as it will be stored."""
    try:
        res = fn(*args)
        if res.get("text"):
            res["text"] = clean.clean_text(res["text"], pdf=getattr(fn, "pdf_text", False),
                                           producer=res.get("producer"), lexicon=clean.lexicon_from_env())
        if isinstance(res.get("title"), str):
            res["title"] = clean.clean_title(res["title"])
    except MemoryError:  # there's no limit on a document's size except the worker's memory
        return {"text": "", "error": "too_large"}
    return res


class WorkerPool:
    """Extraction processes that survive their workers. A worker that dies (OOM killer,
    memory cap, a crash inside lxml or pdfium) breaks the whole executor and every task in
    flight on it, so the pool is rebuilt and each of those tasks is retried alone in a
    one-off process: only the document that actually crashes is lost. Workers are also
    replaced every RECYCLE_AFTER tasks."""

    def __init__(self, workers: int, mem_mb: int = 0):
        self.workers = workers
        self.mem_mb = mem_mb
        self.executor = self._new(workers)
        self.submitted = 0

    def _new(self, workers: int) -> ProcessPoolExecutor:
        return ProcessPoolExecutor(max_workers=workers, initializer=init_worker, initargs=(self.mem_mb, tuning.chosen()))

    def _replace(self, old: ProcessPoolExecutor, cancel: bool) -> None:
        if old is self.executor:  # several failing tasks race to replace the same executor
            self.executor = self._new(self.workers)
            self.submitted = 0
            old.shutdown(wait=False, cancel_futures=cancel)

    async def run(self, fn, *args) -> dict:
        if not log.isEnabledFor(logging.DEBUG):
            return await self._run(fn, *args)
        started = time.monotonic()
        res = await self._run(fn, *args)
        what = " ".join(str(a) for a in args if isinstance(a, (str, int)) and not isinstance(a, bool))
        size = next((f", {len(a):,} bytes" for a in args if isinstance(a, (bytes, bytearray))), "")
        outcome = res.get("error") or f"{len(res.get('text') or ''):,} characters"
        log.debug("extract: %s %s%s → %s in %.1f s", fn.__name__, what, size, outcome, time.monotonic() - started)
        return res

    async def _run(self, fn, *args) -> dict:
        loop = asyncio.get_running_loop()
        if self.submitted >= RECYCLE_AFTER * self.workers:
            self._replace(self.executor, cancel=False)  # in-flight tasks still finish
        executor = self.executor
        self.submitted += 1
        try:
            return await loop.run_in_executor(executor, _cleaned, fn, *args)
        except BrokenProcessPool:
            if executor is self.executor:
                log.warning("an extraction worker died; restarting the pool")
            self._replace(executor, cancel=True)
        solo = self._new(1)
        try:
            return await loop.run_in_executor(solo, _cleaned, fn, *args)
        except BrokenProcessPool:
            log.warning("a document crashed its extraction worker twice; skipping it")
            return {"text": "", "error": "extract_crashed"}
        finally:
            solo.shutdown(wait=False)

    def shutdown(self) -> None:
        self.executor.shutdown(wait=True, cancel_futures=True)

    def kill(self) -> None:
        """Stop now, for work too long to wait for: shutdown() lets the running task finish."""
        for process in list((self.executor._processes or {}).values()):
            process.terminate()
        self.executor.shutdown(wait=False, cancel_futures=True)
