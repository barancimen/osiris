"""A mistake in a page that browsers put up with doesn't lose its text."""

import pytest

from osiris import extract

PARAGRAPHS = "".join(f"<p>Paragraph {n} has plenty of ordinary words to be kept as the text of a page.</p>" for n in range(10))
PAGE = f"<html><head><title>T</title></head><body><article>{PARAGRAPHS}<ul><li>By <cite>Book</cite></li></ul></article></body></html>"


@pytest.mark.parametrize("broken", [
    PAGE.replace("<cite>", "<cite<>"),
    PAGE.replace("</head>", "</head><x-stats></x-stats></html>"),
])
def test_a_mistake_browsers_put_up_with_does_not_lose_the_page(broken):
    assert "Paragraph 9 has" in extract.html_to_doc(broken.encode(), "https://example.com/")["text"]


def test_a_page_that_reads_well_is_not_repaired(monkeypatch):
    monkeypatch.setattr(extract, "repair_html", lambda data: pytest.fail("repaired"))
    assert "Paragraph 9 has" in extract.html_to_doc(PAGE.encode(), "https://example.com/")["text"]
