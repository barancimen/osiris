"""The detailed log: every web request, Scry query, outcome, retry and error, as it happens.

`osiris --verbose` (or OSIRIS_VERBOSE=1, which the page sets for its jobs) writes osiris's own debug
lines among the usual ones, each line of one starting "HH:MM:SS DEBUG ". The page shows every line
in its detailed log and leaves the debug lines out of the ordinary one. Web requests are logged in
one place for all of osiris, by hooking aiohttp and curl_cffi sessions, so no lane has to do it
itself. An error logged in one line while its exception is being handled gets its traceback added
as debug lines.
"""

from __future__ import annotations

import logging
import re
import sys
import time
import traceback
from urllib.parse import urlsplit

ENV = "OSIRIS_VERBOSE"
FORMAT, DATEFMT = "%(asctime)s %(levelname)s %(message)s", "%H:%M:%S"
DETAIL = re.compile(r"\d\d:\d\d:\d\d DEBUG ")  # how a detailed line starts
# the values of query parameters with names like these are never logged, also in an address inside another one's
# query, where ?, & and = are written %3F, %26 and %3D
SECRET = re.compile(r"""((?:[?&]|%3F|%26)(?:(?!%3F|%26|%3D)[^=?&#\s"'<>])*?
                        (?:key|token|secret|password|passwd|sig|auth|session|credential|redeem)
                        (?:(?!%3F|%26|%3D)[^=?&#\s"'<>])*(?:=|%3D))
                        (?:(?!%26)[^&#\s"'<>])+""", re.I | re.X)
URL_CHARS = 300

http = logging.getLogger("osiris.http")


class SafeFormatter(logging.Formatter):
    """Hides keys in the addresses of every line, whichever part of osiris logs it."""

    def format(self, record: logging.LogRecord) -> str:
        return hide_secrets(super().format(record))


class Formatter(SafeFormatter):
    """Every line of a debug record starts like its first, so it can be told apart line by line, and an
    error logged without its traceback while it's being handled gets the traceback as debug lines."""

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        extra = ""
        if record.levelno >= logging.WARNING and not record.exc_info and sys.exc_info()[0] is not None:
            extra = hide_secrets("".join(traceback.format_exception(*sys.exc_info())).rstrip())
        stamp = self.formatTime(record, self.datefmt)
        if record.levelno < logging.INFO:
            first, *rest = text.splitlines() or [""]
            text = "\n".join([first, *(f"{stamp} DEBUG   {line}" for line in rest)])
        if extra:
            text += "".join(f"\n{stamp} DEBUG   {line}" for line in extra.splitlines())
        return text


def setup(verbose: bool) -> None:
    """Logging for a command: osiris's info and above on stderr, with its debug lines too when verbose."""
    logging.basicConfig(level=logging.INFO, format=FORMAT, datefmt=DATEFMT, stream=sys.stderr)
    for handler in logging.getLogger().handlers:
        handler.setFormatter((Formatter if verbose else SafeFormatter)(FORMAT, DATEFMT))
    if not verbose:
        return
    logging.getLogger("osiris").setLevel(logging.DEBUG)
    hook_requests()


def hide_secrets(text: str) -> str:
    """The text without the values of query parameters that look like keys."""
    return SECRET.sub(r"\1…", text)


def safe_url(url) -> str:
    """The address without the values of query parameters that look like keys, and not too long."""
    url = hide_secrets(str(url))
    return url if len(url) <= URL_CHARS else url[:URL_CHARS] + "…"


def _size(n) -> str:
    try:
        n = int(n)
    except (TypeError, ValueError):
        return ""
    return f", {n:,} B" if n < 10_000 else f", {n / 1000:,.0f} KB" if n < 10_000_000 else f", {n / 1e6:,.0f} MB"


def _answer(status: int, content_type: str | None, length, seconds: float) -> str:
    kind = f" {content_type.split(';')[0]}" if content_type else ""
    return f"{status}{kind}{_size(length)} in {seconds:.1f} s"


_hooked = False


def hook_requests() -> None:
    """Log every request made through aiohttp or curl_cffi, whichever part of osiris makes it."""
    global _hooked
    if _hooked:
        return
    _hooked = True
    import aiohttp

    trace = aiohttp.TraceConfig()

    async def start(session, ctx, params) -> None:
        ctx.started = time.monotonic()

    async def redirect(session, ctx, params) -> None:
        r = params.response
        http.debug("%s %s → %d, to %s", params.method, safe_url(params.url), r.status, safe_url(r.headers.get("Location", "?")))

    async def end(session, ctx, params) -> None:
        r = params.response
        http.debug("%s %s → %s", params.method, safe_url(params.url),
                   _answer(r.status, r.headers.get("Content-Type"), r.headers.get("Content-Length"), time.monotonic() - ctx.started))

    async def failed(session, ctx, params) -> None:
        e = params.exception
        http.debug("%s %s → %s%s in %.1f s", params.method, safe_url(params.url), type(e).__name__,
                   f": {str(e)[:200]}" if str(e) else "", time.monotonic() - getattr(ctx, "started", time.monotonic()))

    trace.on_request_start.append(start)
    trace.on_request_redirect.append(redirect)
    trace.on_request_end.append(end)
    trace.on_request_exception.append(failed)
    plain_init = aiohttp.ClientSession.__init__

    def init(self, *args, trace_configs=None, **kwargs) -> None:
        plain_init(self, *args, trace_configs=[*(trace_configs or []), trace], **kwargs)

    aiohttp.ClientSession.__init__ = init

    _hook_requests_library()
    try:
        from curl_cffi.requests import AsyncSession
    except ImportError:
        return
    plain_request = AsyncSession.request

    async def request(self, method, url, *args, **kwargs):
        started = time.monotonic()
        try:
            resp = await plain_request(self, method, url, *args, **kwargs)
        except Exception as e:
            http.debug("%s %s as Chrome → %s in %.1f s", method, safe_url(url), str(e)[:200] or type(e).__name__,
                       time.monotonic() - started)
            raise
        http.debug("%s %s as Chrome → %s%s", method, safe_url(url),
                   _answer(resp.status_code, resp.headers.get("Content-Type"), resp.headers.get("Content-Length"),
                           time.monotonic() - started),
                   f", ended at {safe_url(resp.url)}" if urlsplit(str(resp.url))[:3] != urlsplit(str(url))[:3] else "")
        return resp

    AsyncSession.request = request


def _hook_requests_library() -> None:
    """The `requests` library, which YouTube's transcripts come through."""
    try:
        import requests
    except ImportError:
        return
    plain_request = requests.Session.request

    def request(self, method, url, *args, **kwargs):
        started = time.monotonic()
        try:
            resp = plain_request(self, method, url, *args, **kwargs)
        except Exception as e:
            http.debug("%s %s → %s in %.1f s", method, safe_url(url), str(e)[:200] or type(e).__name__, time.monotonic() - started)
            raise
        http.debug("%s %s → %s", method, safe_url(resp.url),
                   _answer(resp.status_code, resp.headers.get("Content-Type"), resp.headers.get("Content-Length"),
                           time.monotonic() - started))
        return resp

    requests.Session.request = request
