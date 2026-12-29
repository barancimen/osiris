"""Keys in addresses stay out of the log."""

import logging
import sys

import pytest

from osiris import verbose


@pytest.mark.parametrize("formatter", [verbose.SafeFormatter, verbose.Formatter])
def test_no_log_line_shows_a_key(formatter):
    urls = ("https://a.com/x?page=2&apiKey=HIDEME&sort=up, HTTP 200",
            "https://b.com/f?X-Amz-Credential=HIDEME%2Fs3&X-Amz-Signature=HIDEME",
            "https://web.archive.org/cdx?url=https%3A%2F%2Fa.com%2Fx%3Fpage%3D2%26apiKey%3DHIDEME%26n%3D1&limit=1",
            "https://web.archive.org/cdx?url=https://a.com/x?page%3D2%26apiKey%3DHIDEME&limit=1")
    try:
        raise ValueError(urls[0])
    except ValueError:
        for level in (logging.DEBUG, logging.ERROR):
            for url in urls:
                record = logging.LogRecord("osiris", level, "", 0, "manifest: %s → done", (url,), sys.exc_info())
                line = formatter(verbose.FORMAT).format(record)
                assert "HIDEME" not in line and "→ done" in line
    assert verbose.hide_secrets(urls[0]) == "https://a.com/x?page=2&apiKey=…&sort=up, HTTP 200"
