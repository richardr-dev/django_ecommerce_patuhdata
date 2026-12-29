"""The one way to write an action (docs/notes/ui.md, "Actions").

    {% actions %}                                                          the buttons of a page or a card
      {% action "Impor pelanggan" url icon="upload" %}                      a link
      {% action "Tambah pelanggan" open="customer-dialog" icon="plus" kind="primary" %}   opens a dialog
      {% more %}{% action "Sinkron pesanan" post="sync_customers" icon="swap" %}{% endmore %}  behind "Lainnya"
    {% endactions %}

    {% actions row=True %}                                                 the buttons at the end of a table row
      {% action "Setujui" post="approve" customer_id=c.id kind="main" %}    a small form: action=approve, customer_id=…
      {% action "Hapus" post="delete" id=c.id kind="danger" confirm="Hapus X?" ok="Hapus" %}
    {% endactions %}

Kinds: "primary" (solid blue, one per page), "main" (solid blue: the likely choice in a row), "" (glacier ice), "quiet" (white
with an edge), "danger" (red on pale red). Every other keyword of a `post` action is a hidden field; `data_x=` becomes the attribute data-x."""
from django import template
from django.middleware.csrf import get_token
from django.utils.html import format_html, format_html_join
from django.utils.safestring import mark_safe

from .icons import icon as draw

register = template.Library()
KINDS = {"": "btn", "primary": "btn-primary", "main": "btn btn-main", "quiet": "btn btn-quiet", "danger": "btn btn-danger"}
IN_MENU = "_actions_in_menu"


@register.simple_tag(takes_context=True)
def action(context, label, url="", *, kind="", icon="", post="", open="", confirm="", ok="", tone="", title="",
        new_tab=False, download=False, **fields):
    if kind not in KINDS:
        raise template.TemplateSyntaxError(f"{{% action %}}: unknown kind {kind!r}")
    if context.get(IN_MENU):
        look = mark_safe(' class="danger"') if kind == "danger" else ""
    else:
        look = format_html(' class="{}"', KINDS[kind])
    attrs = [("title", title)] if title else []
    attrs += [("data-" + name[5:].replace("_", "-"), value) for name, value in fields.items() if name.startswith("data_")]
    hidden = [(name, value) for name, value in fields.items() if not name.startswith("data_")]
    asked = [(name, value) for name, value in (("data-confirm", confirm), ("data-confirm-ok", ok), ("data-confirm-tone", tone))
        if value]
    if open:
        attrs.append(("data-open", open))
    words = format_html("{}{}", format_html("{} ", draw(icon)) if icon else "", label)
    if post:
        request = context.get("request")
        return format_html('<form method="post"{}{}><input type="hidden" name="csrfmiddlewaretoken" value="{}">{}'
            '<button type="submit" name="action" value="{}"{}{}>{}</button></form>',
            format_html(' action="{}"', url) if url else "", _attrs(asked), get_token(request) if request else "",
            format_html_join("", '<input type="hidden" name="{}" value="{}">', hidden), post, look, _attrs(attrs), words)
    if hidden:
        raise template.TemplateSyntaxError(f"{{% action %}}: {hidden[0][0]!r} needs post=")
    if url:
        extra = mark_safe((' target="_blank" rel="noopener"' if new_tab else "") + (" data-no-soft" if new_tab or download else ""))
        return format_html('<a href="{}"{}{}{}>{}</a>', url, look, _attrs(attrs), extra, words)
    return format_html('<button type="button"{}{}>{}</button>', look, _attrs(attrs), words)


def _attrs(pairs):
    return format_html_join("", ' {}="{}"', pairs)


@register.simple_block_tag
def actions(content, row=False):
    return format_html('<div class="acts{}"{}>{}</div>', " is-row" if row else "", mark_safe(" data-no-row") if row else "",
        content)


class MoreNode(template.Node):
    def __init__(self, nodes, label):
        self.nodelist, self.label = nodes, label

    def render(self, context):
        with context.push(**{IN_MENU: True}):
            inside = self.nodelist.render(context)
        if not inside.strip():      # the role sees none of them: no empty menu
            return ""
        return format_html('<details class="dp-more"><summary class="btn">{} {}</summary><div class="menu-panel">{}</div></details>',
            self.label.resolve(context), draw("caret"), mark_safe(inside))


@register.tag
def more(parser, token):
    """{% more %}…{% endmore %} or {% more "Ekspor" %}: the actions people rarely need, folded."""
    bits = token.split_contents()
    label = parser.compile_filter(bits[1] if len(bits) > 1 else '"Lainnya"')
    nodes = parser.parse(("endmore",))
    parser.delete_first_token()
    return MoreNode(nodes, label)
