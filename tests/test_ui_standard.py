"""One look for every back-office page: the shared pieces come from merchant-shell.css, not from the page."""

import re
from pathlib import Path

import pytest

TEMPLATES = sorted(Path("templates/merchant").glob("*.html"))
# Pages with their own layout on purpose: the start page and the sheets printed on paper.
OWN_TITLE = {"dashboard.html"}


def _ids(path):
    return path.name


@pytest.mark.parametrize("path", TEMPLATES, ids=_ids)
def test_no_page_brings_its_own_title_size(path):
    for tag in re.findall(r"<h1[^>]*>", path.read_text()):
        assert not re.search(r"text-(xl|\dxl)", tag), f"{path.name}: use .pg-head, which sets the size of h1"


@pytest.mark.parametrize("path", TEMPLATES, ids=_ids)
def test_no_page_uses_another_blue(path):
    assert not re.search(r"\bbg-(indigo|violet|purple)-\d", path.read_text()), f"{path.name}: use .btn-primary"


@pytest.mark.parametrize("path", TEMPLATES, ids=_ids)
def test_stock_pages_share_one_section_name(path):
    """The menu says Persediaan; "Inventori" and "Stok & Produk" above a title made clients think of three places."""
    assert not re.search(r'pg-kicker">(Inventori|Stok (&amp;|&) Produk)', path.read_text()), f"{path.name}: write Persediaan"
