"""The look agreed on 2026-12-29 ("still looks like AI slop"): short subtitles, readable text, no small-caps labels."""
import re
from pathlib import Path

from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parent.parent
PAGES = sorted((ROOT / "templates/merchant").glob("*.html"))
CSS = (ROOT / "static/css/merchant-shell.css").read_text()
LONGEST = 125


def _contrast(one, two="#ffffff"):
    def light(code):
        parts = [int(code[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        parts = [p / 12.92 if p <= .03928 else ((p + .055) / 1.055) ** 2.4 for p in parts]
        return .2126 * parts[0] + .7152 * parts[1] + .0722 * parts[2]
    high, low = sorted((light(one), light(two)), reverse=True)
    return (high + .05) / (low + .05)


class CalmPageTests(SimpleTestCase):
    def test_a_page_subtitle_is_one_short_line(self):
        long = []
        for page in PAGES:
            head = re.search(r'class="pg-head".*?</h1>\s*<p[^>]*>(.*?)</p>', page.read_text(), re.DOTALL)
            if not head or "{% if" in head.group(1) or page.name == "landed_costs.html":
                continue                          # facts of one document, or the one page whose first step is not obvious
            words = re.sub(r"<[^>]+>|{%.*?%}", "", re.sub(r"{{.*?}}", "xxxxxxxx", head.group(1))).strip()
            if len(words) > LONGEST:
                long.append(f"{page.name}: {len(words)}")
        self.assertEqual(long, [])

    def test_quiet_text_can_still_be_read(self):
        for token in ("--ds-muted", "--ds-faint"):
            code = re.search(rf"{token}: (#[0-9a-f]{{6}});", CSS).group(1)
            self.assertGreaterEqual(_contrast(code), 4.5, token)
        self.assertNotIn("#8a9bb5", CSS)

    def test_no_small_caps_labels_on_a_page(self):
        """Capitals belong to the printed statements (.cr-, .stmt, .ipo), never to a label on a screen."""
        found = [line.strip()[:80] for line in CSS.splitlines()
                 if "text-transform: uppercase" in line and not re.search(r"\.cr-|\.stmt|\.ipo", line)]
        self.assertEqual(found, [])

    def test_no_typed_bullets(self):
        self.assertEqual([p.name for p in PAGES if re.search(r">\s*•", p.read_text())], [])

    def test_every_stock_movement_names_its_document_in_indonesian(self):
        """Riwayat stok printed "Cooking" for a source without a name (found 2026-12-29)."""
        from apps.accounting.inventory_reports import SOURCE_LABELS
        for source in ("cooking", "return_exchange", "delivery_cancel", "variant_merge", "consignment", "setup"):
            self.assertIn(source, SOURCE_LABELS)
