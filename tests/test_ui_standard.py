"""One look for every back-office page: the shared pieces come from merchant-shell.css, not from the page."""

import re
from pathlib import Path

import pytest
from django.contrib.auth import get_user_model
from django.test import TestCase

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


class PlainWordsTests(TestCase):
    """People read the screens, not the code: no column or event names (2026-12-28)."""

    def test_integrations_page_names_events_in_indonesian(self):
        from pathlib import Path
        page = Path("templates/merchant/integrations.html").read_text()
        for topic in ("order.created", "order.status_changed", "order.refunded", "payment.received"):
            self.assertIn(f"event.topic == '{topic}'", page)

    def test_a_missing_cost_is_explained_without_a_column_name(self):
        from apps.catalog.models import Product
        from apps.orders.onboarding import books_setup_steps
        from apps.shops.models import Store
        owner = get_user_model().objects.create_user("kata-biasa", password="x")
        store = Store.objects.create(owner=owner, name="Kata Biasa", slug="kata-biasa")
        Product.objects.create(store=store, name="Topi", slug="topi", price=50000)
        hints = " ".join(step.hint for step in books_setup_steps(store))
        self.assertIn("belum punya harga pokok", hints)
        self.assertNotIn("cost_price", hints)

    def test_a_soft_button_rule_never_paints_a_primary_one(self):
        from pathlib import Path
        css = Path("static/css/merchant-shell.css").read_text().split("A secondary button is a soft blue fill")[1]
        for line in css.splitlines():
            if "#dcebf8 !important" in line:
                self.assertIn(":not(.btn-danger, .btn-primary)", line)
                break
        else:
            self.fail("soft button rule not found")
