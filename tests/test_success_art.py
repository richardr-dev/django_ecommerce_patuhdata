"""Success messages carry a drawing (static/img/art): the right one, never a check stamp on something undone."""
import ast
import colorsys
import re
from pathlib import Path
from xml.etree import ElementTree

from django.contrib.auth.models import User
from django.contrib.messages import constants
from django.contrib.messages.storage.base import Message
from django.template import Context, Template
from django.test import SimpleTestCase
from django.utils.safestring import mark_safe

from apps.orders.templatetags.icons import STAMPS
from apps.shops import success_art

ART = Path("static/img/art")
BLUES = {"#012441", "#0b6fb8", "#7fbde6", "#c5e6f8", "#fff", "#5b7186", "none"}


def shown(*messages):
    rows = [Message(getattr(constants, level), text) for level, text in messages]
    return Template('{% include "merchant/_messages.html" %}').render(Context({"messages": rows}))


class PickTests(SimpleTestCase):
    def test_the_subject_of_the_message_decides(self):
        for text, name in (("Pembayaran berhasil dicatat.", "money"), ("Invoice INV/2026/1 berhasil diterbitkan.", "invoice"),
                ("Barang diterima dan masuk stok gudang tujuan.", "box"), ("Mutasi dicocokkan.", "match"),
                ("Pesanan #12 dikirim dengan resi JNE1.", "truck"), ("Surat jalan SJ-1 dibuat; stok keluar.", "truck"),
                ("Pelanggan Budi ditambahkan.", "person"), ("Setor PPN masa 01/2026 dicatat di pembukuan.", "calendar"),
                ("Jurnal dicatat.", "book"), ("Shift ditutup.", "book"), ("Paket disimpan.", "done")):
            self.assertEqual(success_art.pick(text)["name"], name, text)

    def test_undoing_never_gets_the_check_stamp(self):
        for text in ("Invoice INV/1 dibatalkan.", "Pembayaran dibatalkan dan jurnalnya dibalik.", "Produk X dihapus.",
                "Permintaan ditolak."):
            picked = success_art.pick(text)
            self.assertEqual((picked["name"], picked["moment"]), ("undone", False), text)

    def test_the_end_of_a_job_is_a_moment_with_its_first_sentence_as_title(self):
        for text, name in (("Pembukuan sampai 30/11/2026 ditutup.", "book"), ("Tahun 2026 ditutup. Laba dipindahkan.", "book"),
                ("Impor selesai: 3 pelanggan baru, 1 diperbarui.", "import"),
                ("Penggajian diposting: gaji, BPJS, dan PPh 21 masuk buku besar.", "money"),
                ("Toko Shopee terhubung. Pesanan dan stok kini disinkronkan otomatis.", "shop")):
            picked = success_art.pick(text)
            self.assertEqual((picked["name"], picked["moment"]), (name, True), text)
        self.assertEqual((picked["title"], picked["detail"]),
            ("Toko Shopee terhubung", "Pesanan dan stok kini disinkronkan otomatis."))

    def test_every_message_in_the_code_finds_a_drawing(self):
        texts = []
        for path in Path("apps").rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                if (isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "success"
                        and getattr(getattr(node.func, "value", None), "id", "") == "messages" and len(node.args) > 1):
                    texts.append("".join(n.value for n in ast.walk(node.args[1])
                        if isinstance(n, ast.Constant) and isinstance(n.value, str)))
        self.assertGreater(len(texts), 300)
        for text in texts:
            self.assertIn(success_art.pick(text)["name"], success_art.NAMES, text)


class DrawingTests(SimpleTestCase):
    def test_the_files_are_the_names_and_use_only_the_glacier_blues(self):
        self.assertEqual({p.stem for p in ART.glob("*.svg")}, success_art.NAMES)
        for path in ART.glob("*.svg"):
            text = path.read_text()
            self.assertEqual(ElementTree.fromstring(text).get("viewBox"), "0 0 96 96", path.name)
            self.assertLessEqual(set(re.findall(r'(?:fill|stroke)="([^"]+)"', text)), BLUES, path.name)

    def test_a_note_a_moment_and_an_error(self):
        page = shown(("SUCCESS", "Pembayaran dicatat."), ("SUCCESS", "Impor selesai: 3 produk dibuat."), ("ERROR", "Gagal <b>"))
        self.assertEqual((page.count('class="pd-message '), page.count('class="pd-moment"'), page.count('class="art"')), (2, 1, 2))
        self.assertIn('role="alert"', page)
        self.assertIn("Gagal &lt;b&gt;", page)

    def test_text_is_escaped_and_a_link_is_kept_whole(self):
        page = shown(("SUCCESS", "Impor selesai: <script>. Lanjut."),
            ("SUCCESS", mark_safe('Impor selesai. <a href="/x/">Buka</a>')))
        self.assertNotIn("<script>", page)
        self.assertIn('<a href="/x/">Buka</a>', page)


class QuietChromeTests(SimpleTestCase):
    def test_no_emoji_and_no_arrow_after_a_link_in_the_back_office(self):
        emoji = re.compile("[\U0001F300-\U0001FAFF\u23F0-\u23FA\u2600-\u26A9]")
        arrow = re.compile(r" →\s*</(?:a|button)>")
        for folder in ("merchant", "platform"):
            for path in Path("templates", folder).glob("*.html"):
                text = path.read_text()
                self.assertIsNone(arrow.search(text), path.name)
                if path.name not in {"settings.html", "feeds_qr.html"}:         # previews of the online shop
                    self.assertIsNone(emoji.search(text), path.name)


class StatusMarkTests(SimpleTestCase):
    """The shape says the status; the icon's colour only helps (docs/notes/ui.md, "Status marks and stamps")."""
    CSS = Path("static/css/merchant-shell.css").read_text()

    def test_every_status_with_a_mark_finds_its_shape(self):
        shapes = set(re.findall(r"--m-(\w+): url\(", self.CSS))
        used = set(re.findall(r"--mark: var\(--m-(\w+)\)", self.CSS))
        self.assertEqual(used - shapes, set())
        shown = re.search(r"\.st-mark, :is\((.*?)\)::before", self.CSS)[1].split(", ")
        for name in shown:   # shown without a shape it would be a solid square
            self.assertRegex(self.CSS, re.escape(name) + r"[^{]*\{ --mark:")

    def test_the_settled_and_the_open_status_differ_by_shape(self):
        def shape(name):
            return re.search(rf"\.pill-{name}[ ,][^{{}}]*\{{ --mark: var\(--m-(\w+)\)", self.CSS)[1]
        self.assertEqual([shape(n) for n in ("paid", "issued", "partial", "overdue", "pending", "cancelled", "returned")],
            ["paid", "open", "partial", "late", "wait", "stop", "back"])

    def ink(self, name):
        for names, token in re.findall(r"^([^{}\n]*)::before \{ background: var\(--st-(\w+)\)", self.CSS, re.MULTILINE):
            if re.search(rf"\.pill-{name}(?![\w-])", names):
                return token
        return ""

    def test_paid_is_green_done_is_blue_and_waiting_is_orange(self):
        """User, 2026-12-29: "dibayar to green tick", "pending also needs orange", "selesai can be blue tick"."""
        self.assertEqual([self.ink(n) for n in ("paid", "completed", "ok", "delivered", "pending", "issued", "partial", "warn")],
            ["paid", "done", "done", "done", "wait", "wait", "wait", "wait"])
        self.assertEqual([self.ink(n) for n in ("billed", "invoiced", "unbilled", "partially_paid")], ["wait"] * 4)  # not paid yet
        self.assertEqual(re.findall(r"([^{}\n]*)::before \{ background: var\(--st-paid", self.CSS), [".pill-paid"])

    def test_every_status_a_document_can_have_has_its_mark(self):
        from apps.accounting.models import Bill
        from apps.orders.models import Order, ReturnRequest
        from apps.settlements.models import Settlement
        from apps.tax.models import Invoice, SalesOrder
        marked = set(re.findall(r"\.pill-(\w+)", re.search(r"\.st-mark, :is\((.*?)\)::before", self.CSS)[1]))
        fields = [(m, "status") for m in (Order, ReturnRequest, Settlement, Invoice, SalesOrder, Bill)]
        for model, field in [*fields, (Order, "abshop_billing_status")]:
            codes = {code for code, _label in model._meta.get_field(field).choices if code}
            self.assertEqual(codes - marked - {"draft", "void", "none", "not_applicable"}, set(), model.__name__)

    def test_the_green_tick_is_only_for_money(self):
        """`pill-paid` typed beside a word: the word is about money. Active, matched or received is `pill-ok`."""
        for path in Path("templates/merchant").glob("*.html"):
            for word in re.findall(r'pill-paid"[^>]*>\s*([^<]{1,30})', path.read_text()):
                self.assertRegex(word, r"^(Dibayar|Lunas|Disetor|Sudah cair|Masuk saldo|\{\{ s\.ntpn)", path.name)

    def test_no_other_green_or_orange_in_the_merchant_stylesheets(self):
        for path in ("merchant-shell", "orders", "print-pages", "login", "pos", "platform-admin"):
            for r, g, b in re.findall(r"#([0-9a-fA-F]{2})([0-9a-fA-F]{2})([0-9a-fA-F]{2})\b", 
                    re.sub(r"--st-(?:paid|wait): #\w{6};", "", Path(f"static/css/{path}.css").read_text())):
                hue, _light, _full = colorsys.rgb_to_hls(*(int(x, 16) / 255 for x in (r, g, b)))
                spread = max(int(x, 16) for x in (r, g, b)) - min(int(x, 16) for x in (r, g, b))
                self.assertFalse(spread > 10 and 15 <= hue * 360 <= 172, f"{path}: #{r}{g}{b}")

    def test_stamps(self):
        def drawn(kind):
            return Template('{% load icons %}{% stamp kind %}').render(Context({"kind": kind}))
        self.assertIn(">LUNAS</text>", drawn("paid"))
        self.assertIn("stroke-dasharray", drawn("open"))       # not final: a broken frame
        self.assertNotIn("stroke-dasharray", drawn("void"))
        self.assertEqual(drawn("draft"), "")
        for kind in STAMPS:
            ElementTree.fromstring(drawn(kind))

    def test_the_mark_does_not_take_the_class_of_the_seller_initial(self):
        """`.mark` is the round initial in a document header; a status mark on that class hid it (found 2026-12-28)."""
        self.assertIn('class="st-mark st-mark-paid"', Template('{% load icons %}{% mark "paid" %}').render(Context()))
        self.assertNotRegex(self.CSS, r"\.mark[^{}]*\{[^}]*mask:")


class RetailDayTests(SimpleTestCase):
    """What the retailer day on a tablet and a phone found (2026-12-28)."""

    def test_a_person_is_shown_by_name(self):
        def shown(user):
            return Template('{% load books %}{{ u|person|default:"—" }}').render(Context({"u": user}))
        self.assertEqual(shown(User(username="sari@toko.id", first_name="Sari", last_name="Dewi")), "Sari Dewi")
        self.assertEqual(shown(User(username="sari@toko.id")), "sari@toko.id")
        self.assertEqual(shown(None), "—")

    def test_a_kasir_card_never_squeezes_the_product_name(self):
        """On a tablet the rows were shorter than their content: only "Hitam / L" was left, not of what."""
        css = Path("static/css/pos.css").read_text()
        self.assertIn(".pos-item > *{flex:none}", css)
        self.assertIn("grid-auto-rows:max-content", css)
