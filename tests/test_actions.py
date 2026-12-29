"""Every button comes from one place: the {% action %} tags and the five button classes (docs/notes/ui.md, "Actions")."""
import re
from pathlib import Path

from django.contrib.auth.models import User
from django.template import Context, Template, TemplateSyntaxError
from django.test import Client, RequestFactory, SimpleTestCase, TestCase

from apps.orders.models import Order
from apps.shops.models import Store

PAGES = sorted(Path("templates/merchant").glob("*.html"))


def draw(text, **context):
    request = RequestFactory().get("/")
    return Template("{% load actions %}" + text).render(Context({"request": request, **context}))


class ActionTagTests(SimpleTestCase):
    def test_a_link_a_dialog_and_a_small_form(self):
        self.assertIn('<a href="/x/?a=1&amp;b=2" class="btn">', draw('{% action "Buka" url %}', url="/x/?a=1&b=2"))
        self.assertEqual(draw('{% action "Ubah" open="d-1" kind="main" %}'),
            '<button type="button" class="btn btn-main" data-open="d-1">Ubah</button>')
        form = draw('{% action "Hapus" post="delete" id=7 kind="danger" confirm=ask ok="Hapus" %}', ask='Hapus "Budi"?')
        for part in ('method="post"', "csrfmiddlewaretoken", 'name="id" value="7"', 'name="action" value="delete"',
                'class="btn btn-danger"', 'data-confirm="Hapus &quot;Budi&quot;?"', 'data-confirm-ok="Hapus"'):
            self.assertIn(part, form)

    def test_words_are_escaped(self):
        self.assertIn("&lt;b&gt;", draw("{% action name url='/x/' %}", name="<b>"))

    def test_a_typing_mistake_is_not_silent(self):
        for text in ('{% action "X" kind="blue" %}', '{% action "X" url="/x/" id=3 %}'):
            with self.assertRaises(TemplateSyntaxError):
                draw(text)

    def test_the_menu_draws_items_and_hides_when_the_role_sees_none(self):
        menu = draw('{% more %}{% action "Hapus" post="x" kind="danger" %}{% endmore %}{% action "Luar" "/y/" %}')
        self.assertIn('<button type="submit" name="action" value="x" class="danger">', menu)
        self.assertIn('<a href="/y/" class="btn">', menu)       # after the menu a button is a button again
        self.assertEqual(draw("{% more %}{% if no %}x{% endif %} {% endmore %}"), "")


class OneLookTests(SimpleTestCase):
    def test_a_button_has_no_size_of_its_own(self):
        for path in PAGES:
            if path.name == "pack_check_invoice.html":    # the small −1 beside a count
                continue
            for tag in re.findall(r'<(?:a|button)\b[^>]*class="btn[^>]*style="[^"]*"', path.read_text()):
                self.assertNotRegex(tag.split('style="')[1], r"(?:^|;)\s*(?:height|padding|font-size|border-radius|background)", path.name)

    def test_symbols_are_drawn_not_typed(self):
        for path in PAGES:
            for words in re.findall(r'<(?:a|button|summary)\b[^>]*class="btn[^>]*>\s*(.*?)\s*</(?:a|button|summary)>', path.read_text(), re.DOTALL):
                self.assertNotRegex(words, r"^(?:\+ |←|→|✓)|[▾▼→]$", path.name)


class OrderPageTests(TestCase):
    """The order page offers the next real step; it used to offer statuses the server refuses."""

    def setUp(self):
        self.owner = User.objects.create_user("owner")
        self.store = Store.objects.create(owner=self.owner, name="Toko", slug="toko", support_phone="0811")
        self.client = Client()
        self.client.force_login(self.owner)

    def page(self, status, channel="manual"):
        self.order = Order.objects.create(store=self.store, customer_name="Budi", phone="0812", shipping_address="-", subtotal=1,
            total=1, status=status, channel=channel, idempotency_key=f"{status}-{channel}")
        self.url = f"/books/orders/{self.order.pk}/"
        return self.client.get(self.url).content.decode()

    def test_one_next_step_per_status(self):
        for status, words in (("paid", "Kemas pesanan"), ("packed", "Nomor resi"), ("shipped", "Tandai diterima"),
                ("delivered", "Selesaikan pesanan")):
            page = self.page(status)
            self.assertIn(words, page)
            self.assertEqual(page.count('aria-current="step"'), 1, status)
            self.assertNotIn("Refund diajukan", page)

    def test_a_finished_order_has_no_step_and_a_marketplace_order_follows_the_marketplace(self):
        self.assertNotIn("ot-next", self.page("completed"))
        page = self.page("paid", "shopee")
        self.assertIn("Status mengikuti Shopee", page)
        self.assertNotIn("Kemas pesanan", page)

    def test_a_cancelled_or_cash_register_order_has_no_way_to_draw(self):
        self.assertNotIn("ot-steps", self.page("cancelled"))
        self.assertNotIn("ot-steps", self.page("completed", "pos"))

    def test_a_return_is_never_only_a_status(self):
        self.page("completed")
        self.client.post(f"{self.url}update/", {"status": "returned"})
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "completed")
