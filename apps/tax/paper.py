"""The invoice PDF. The sheet itself is tax/_invoice_paper.html, the same one the screens show, so what is seen is what
is printed. Page numbers appear only when an invoice runs over more than one page."""
from django.template.loader import render_to_string


def invoice_pdf(invoice, *, base_url="", request=None):
    from weasyprint import HTML

    def pages(numbered):
        html = render_to_string("merchant/invoice_pdf.html", {"invoices": [invoice], "numbered": numbered}, request=request)
        return HTML(string=html, base_url=base_url).render()

    document = pages(False)
    if len(document.pages) > 1:
        document = pages(True)
    return document.write_pdf()
