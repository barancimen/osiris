"""Long documents are read to the end, and one bad page or file costs only itself."""

import asyncio
import subprocess
import sys
from pathlib import Path

import pytest

from osiris import extract, generic, localfile, ocr, ui
from osiris.route import doc_id, route
from osiris.store import Store

PAGES = 450


def long_pdf(path: Path, pages: int = PAGES) -> None:
    objects = {1: b"<< /Type /Catalog /Pages 2 0 R >>",
               3: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"}
    kids = []
    for n in range(pages):
        page, content = 4 + 2 * n, 5 + 2 * n
        kids.append(f"{page} 0 R")
        stream = f"BT /F1 6 Tf 2 20 Td (Page{n}) Tj ET".encode()
        objects[page] = (f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 40 40] /Contents {content} 0 R"
                         " /Resources << /Font << /F1 3 0 R >> >> >>").encode()
        objects[content] = b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream)
    objects[2] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {pages} >>".encode()
    out, offsets = bytearray(b"%PDF-1.4\n"), {}
    for number in sorted(objects):
        offsets[number] = len(out)
        out += b"%d 0 obj\n%s\nendobj\n" % (number, objects[number])
    start = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for number in sorted(objects):
        out += b"%010d 00000 n \n" % offsets[number]
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, start)
    path.write_bytes(out)


def test_every_page_of_a_long_pdf_is_read(tmp_path: Path):
    long_pdf(tmp_path / "long.pdf")
    text = extract.pdf_to_doc(str(tmp_path / "long.pdf"))["text"]
    assert f"Page{PAGES - 1}" in text and "Page0" in text


def scanned_book(tmp_path: Path, pages: int) -> tuple[Store, str]:
    pdf = tmp_path / "scan.pdf"
    long_pdf(pdf, pages)
    store = Store(tmp_path / "data")
    r = route(pdf.as_uri())
    store.add([r])
    store.record(r.doc_key, "failed", "no_text")
    store.commit()
    return store, r.doc_key


class InProcessPool:
    """The real work, without separate processes, counting how much runs at once."""
    running = most = 0

    def __init__(self, workers, mem_mb):
        pass

    async def run(self, fn, *args):
        cls = InProcessPool
        cls.running += 1
        cls.most = max(cls.most, cls.running)
        await asyncio.sleep(0.001)
        cls.running -= 1
        return extract._cleaned(fn, *args)

    def shutdown(self):
        pass

    kill = shutdown


def test_ocr_reads_every_page_in_order_using_every_core_on_a_single_book(tmp_path: Path, monkeypatch):
    store, key = scanned_book(tmp_path, 40)
    numbers = iter(range(40))
    monkeypatch.setattr(ocr, "_page_text", lambda image, lang, orient=False: f"Words of a scanned page number {next(numbers)}, long enough to keep. " * 2)
    monkeypatch.setattr(extract, "WorkerPool", InProcessPool)
    InProcessPool.most = 0
    asyncio.run(ocr.run_ocr(store, "eng", 4, 0))
    meta, body = store.read_doc(doc_id(key))
    store.close()
    assert InProcessPool.most == 4  # one PDF, and still four cores busy
    assert body.count("Words of a scanned page") == 80 and body.index("number 0,") < body.index("number 39,")
    assert meta["source"] == "file:pdf:ocr"


def test_one_bad_ocr_page_does_not_cost_the_book(tmp_path: Path, monkeypatch):
    store, key = scanned_book(tmp_path, 6)

    def page_text(image, lang, orient=False, seen=[]):
        seen.append(1)
        if len(seen) == 3:
            raise RuntimeError("tesseract fell over")
        return "A perfectly ordinary scanned page of words that came out fine. " * 2

    monkeypatch.setattr(ocr, "_page_text", page_text)
    monkeypatch.setattr(extract, "WorkerPool", InProcessPool)
    asyncio.run(ocr.run_ocr(store, "eng", 2, 0))
    body = store.read_doc(doc_id(key))[1]
    store.close()
    assert body.count("perfectly ordinary") == 10


def test_ocr_stops_a_document_once_its_time_is_used_up_and_keeps_what_it_read(tmp_path: Path, monkeypatch):
    store, key = scanned_book(tmp_path, 8)
    monkeypatch.setattr(ocr, "_page_text", lambda image, lang, orient=False: "A perfectly ordinary scanned page of words that came out fine. " * 2)
    monkeypatch.setattr(extract, "WorkerPool", InProcessPool)
    monkeypatch.setattr(ocr, "DOC_TIMEOUT", -1)
    monkeypatch.setattr(ocr, "DOC_SECONDS_PER_PAGE", 0)
    asyncio.run(ocr.run_ocr(store, "eng", 1, 0))
    body = store.read_doc(doc_id(key))[1]
    store.close()
    assert 1 <= body.count("perfectly ordinary") / 2 < 8


def test_running_out_of_memory_fails_only_that_file():
    def too_big(*_):
        raise MemoryError
    assert extract._cleaned(too_big) == {"text": "", "error": "too_large"}


WORKER_DIES = """
import asyncio, os, signal, sys, time
import uvloop
from osiris import extract, ocr
from osiris.__main__ import stop_on_signals

def read(seconds):
    time.sleep(seconds)
    return {"text": "read"}

def die():
    time.sleep(0.3)
    os._exit(127)  # as glibc does when the memory cap leaves no room for a thread's data

def slow_page(*_):
    while True:
        time.sleep(0.05)

async def main():
    pool = extract.WorkerPool(3, 1536)
    stop_on_signals()  # before the workers start, as in a run
    if sys.argv[1] == "ocr":
        ocr.djvu.is_djvu, ocr.djvu.render_page = lambda path: True, slow_page
        page = asyncio.create_task(pool.run(ocr.read_page, "x.djvu", 0, "eng"))
        await asyncio.sleep(0.1)
        died = await pool.run(die)
        assert died["error"] == "extract_crashed", died
        page.cancel()
        print("carried on", flush=True)
        os.killpg(0, signal.SIGKILL)  # the page is being read again and never ends
    died, *others = await asyncio.gather(pool.run(die), *(pool.run(read, 0.2) for _ in range(9)))
    assert died["error"] == "extract_crashed", died
    assert all(res["text"] == "read" for res in others), others
    pool.shutdown()
    print("carried on", flush=True)

uvloop.run(main())
"""


@pytest.mark.parametrize("others", ["extract", "ocr"])
def test_a_run_carries_on_after_a_worker_dies(others: str):
    # a process of its own, because the failure this guards against is a hang
    done = subprocess.run([sys.executable, "-c", WORKER_DIES, others], capture_output=True, text=True, timeout=30,
                          cwd=Path(__file__).parent.parent, start_new_session=True)
    assert "carried on" in done.stdout, done.stderr


@pytest.mark.parametrize("kind", ["application/pdf", "text/html"])
@pytest.mark.parametrize("says_its_size", [True, False])
def test_a_web_file_over_the_limit_is_dropped(tmp_path: Path, monkeypatch, kind: str, says_its_size: bool):
    monkeypatch.setattr(extract, "MAX_FILE_MB", 0.01)
    sent = []

    async def chunks():
        for _ in range(100):
            sent.append(1)
            yield b"%PDF" + b"x" * 996

    async def main():
        slots = asyncio.Semaphore(1)
        headers = {"Content-Type": kind} | ({"Content-Length": "100000"} if says_its_size else {})
        f = await generic.Reader(tmp_path, slots).read(200, "https://a.example/f", headers, chunks())
        return f, slots.locked()

    f, held = asyncio.run(main())
    assert (f.error, f.kind, f.body, f.pdf_path) == ("over_size_limit", None, None, None)
    assert len(sent) == (0 if says_its_size else 11)
    assert not held and not list(tmp_path.iterdir())


def test_a_local_file_over_the_limit_is_skipped_until_the_limit_is_raised(tmp_path: Path, monkeypatch):
    big = tmp_path / "big.txt"
    big.write_text("A sentence of a long book. " * 1000)
    store = Store(tmp_path / "data")
    r = route(big.as_uri())
    store.add([r])
    row = lambda: store.db.execute("SELECT status, reason FROM urls").fetchone()
    monkeypatch.setattr(extract, "MAX_FILE_MB", 0.01)
    asyncio.run(localfile.run_localfile(store, InProcessPool(1, 0), 1))
    assert tuple(row()) == ("failed", "over_size_limit")
    monkeypatch.setattr(extract, "MAX_FILE_MB", 0)
    store.record(r.doc_key, "pending", None)
    asyncio.run(localfile.run_localfile(store, InProcessPool(1, 0), 1))
    assert row()[0] == "ok"


def test_ocr_leaves_a_scan_over_the_limit_for_later(tmp_path: Path, monkeypatch, capsys):
    store, key = scanned_book(tmp_path, 3)
    monkeypatch.setattr(ocr, "can_orient", lambda: False)
    monkeypatch.setattr(extract, "WorkerPool", InProcessPool)
    monkeypatch.setattr(extract, "MAX_FILE_MB", 0.0001)
    asyncio.run(ocr.run_ocr(store, "eng", 1, 0))
    assert "over_size_limit" in capsys.readouterr().out and not store.has_tried(key, ocr.TRIED)


def test_the_page_passes_the_size_limit_on():
    args = lambda value: ui._run_args({**ui.DEFAULT_CONFIG["options"], "max_file_mb": value}, Path("urls.txt"))
    assert ui.DEFAULT_CONFIG["options"]["max_file_mb"] == 50 and "--max-file-mb" not in args(50)
    assert args(200)[args(200).index("--max-file-mb") + 1] == "200" and args(0)[args(0).index("--max-file-mb") + 1] == "0"
