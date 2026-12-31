# Screens and design

The light grey canvas and the "Clean white layer" win wherever the older bubble rules differ.

## The one standard (2026-12-27)

Every page is built in this order, with these sizes. They are set once, at the end of `merchant-shell.css` ("One standard for
every page"); never set them on a page. `tests/test_ui_standard.py` refuses a page with its own title size or another blue.

| Part | Use | Size |
|---|---|---|
| Title row | `pg-head` with `pg-kicker` (list) or `dp-crumb` (form), actions in `dp-actions`, the primary button last | h1 24px |
| Figures | `tiles` / `tile` (`tile bad` for a problem); `tiles slim` above a table that matters more | 18px corners |
| Status tabs | `tabs`, or `bb-tabs` when they are radio buttons of a filter form; count in `.count` | underlined |
| Filter | `bb-filter`, or `toolbar` for one or two boxes | white card |
| Table | `panel` > `scroll-x` > `table.tbl` | titles 12px, rows 13.5px |
| Form | `panel` > `header` with `bb-bubble step`, `field` | boxes 40px (36px in a table row), 10px corners |
| Buttons | written with `{% action %}` (see **Actions**): `btn-primary` solid blue, the main action; `btn-main` solid blue, the likely choice in a row; `btn` white with a 1.5px `#0b6fb8` edge and blue text (`--btn-*` in the shell; pale ice blended in and a deeper ice fill was refused, 2026-12-29); `btn-quiet` white with a pale edge; `btn-danger` red on pale red | 36px, 32px in a table row |

**Boxes and sidebar (2026-12-28, user: "apple grade", "each of the sidebar more visible and can be differentiated").** Every box is
white with a hairline (`--ds-card-line`), 18px corners and one soft shadow (`--ds-shadow`). The sidebar is one plain
white column (2026-12-29, user: other accounting software "looks so simple"; it replaced the white boxes and coloured icon tiles):
line icons in one colour, a hairline between the parts (`nav-card`), and the open page as a solid blue row. Two groups never share
an icon (`tests/test_nav_simple.py`). One group is open at a time (`<details name="pd-nav">`). Part names show in the full menu
only, over two or more groups. The short menu fits a 900px high screen without scrolling while no group is open.

**Invoice penjualan's filter is one slim row** (2026-12-28, user: "take too much space while the content is much more important"):
status tabs, search, period, and "Toko, mitra & filter lain" with the number set inside; the panel (`#fx-panel`) opens on the
button and stays so per device (`localStorage` `pd-invoice-filter-open`). Its fields always submit, open or closed.

**Corners come from one family** (2026-12-28, end of `merchant-shell.css`): `--r-card` (panels, filters, summaries), `--r-tile` (figures, account and
report cards), `--r-in` (a box inside a card), `--r-ctl` (buttons, boxes), `--r-menu`, `--r-sheet` (dialogs), `--r-nav`. A new kind of card is added to
one of those lists; never type a radius on a page. Every `select` has the shell's own arrow. A rule for `.btn` must leave out `.btn-primary`: some
buttons carry both classes.

The section name above a title is the one of the sidebar; every stock page says "Persediaan". Channels are named, never coloured. On purpose different: the start page, the printed reports (`cr-table`, laporan keuangan
lengkap, tampilan invoice), the cash register and the sign-in page.

## Drawings (2026-12-28, user: "remove the AI slop… assets for each of the success… professional but yet fun and visible")

`static/img/art/*.svg` is one set: the logo's ice disc, one solid office object, and for success an ink stamp that lands on it. Only the
Glacier blues, 96 x 96, no outlines, no faces, no confetti. `{% art "calm" %}` writes one into the page. A new drawing needs its name in
`shops/success_art.NAMES`; `tests/test_success_art.py` checks files, colours and the rules below.

- **Success messages** (`merchant/_messages.html`): `shops/success_art.pick` reads the text and chooses the drawing, so a view only calls
  `messages.success`. Something undone (dibatalkan, dihapus, ditolak…) gets the grey undo stamp, never the check. The end of a job (month or
  year closed, import, opening balance, payroll posted, shop connected) is a *moment*: a dark banner in the page until the next one. Do not add
  moments for work done many times a day. Errors stay red, without a drawing, and stay until closed.
- **Nothing to show**: `.empty-box` with a `<strong>` or `<b>` gets the empty folder by itself; add `is-good` when empty is good news (the mug).
- **Three colours on every page** (2026-12-31, user: "more elegant, avoid too much blue ... apply it to all pages"):
  pearl (`--ds-pearl`, ice into warm white) behind the head of a document (`.dp-head`), a row of tabs (`.tabs`, `.bb-tabs`, `.vp`,
  `.order-tabs`), the guided import and a queue that waits (`.panel.is-pearl`); **navy** (`--ds-ink`, `--ds-deep`) for the chosen
  one: menu item, tab, chip, card, step; neutral grey (`#eef2f5`) for labels and icon circles; **blue only for what can be
  clicked**, chart bars and the "selesai" tick. A new chosen state uses navy, never blue. Buttons stay flat.
- **Not used**: emoji, "→" after a link or button, small capitals above a title, dots in status labels, tinted rows, gradient buttons.
  "→" stays where it means from–to ("Gudang → Toko"). Movement stops under `prefers-reduced-motion`.

## Actions (2026-12-29, user: "seems like blended in", "have the template action button for all")

Write actions with `{% load actions %}` (`apps/orders/templatetags/actions.py`; its docstring shows every form):

- `{% actions %}` … `{% endactions %}` around the buttons of a page or card, `{% actions row=True %}` at the end of a table row.
- `{% action "Hapus" post="delete" id=x.id kind="danger" confirm="…" ok="Hapus" %}`: a link (url), a dialog (`open=`) or a small form
  with its CSRF token (`post=`). A button with many `data-` attributes or an `idem` key may stay plain HTML with the same class.
- `{% more %}` … `{% endmore %}`: rare actions behind "Lainnya". At most three buttons beside it in a page header.
- In a row: quiet and danger first, the likely choice (`kind="main"`) last, at the edge.
- The look is in one place, "The five kinds of button" in `merchant-shell.css`. No size or colour on a single button; symbols are drawn icons,
  not typed `+ ← ▾ ✓`. `tests/test_actions.py` checks both.
- **The order page shows the order's way** (Dibayar, Dikemas, Dikirim, Diterima, Selesai) with one next step (`order_steps`, `next_order_step`
  in `orders/services.py`). `NOT_BY_HAND`: refund and return statuses come only from their documents. Marketplace orders follow the marketplace.

## Status marks and stamps (2026-12-28, user: "for lunas, belum dibayar maybe avoid the colouring")

**Icon colours (2026-12-29, user: "dibayar to green tick", "pending orange", "selesai can be blue tick")**: only the icon is
coloured, the word stays ink. No other green or orange.

| Colour | Means | Class |
|---|---|---|
| Green tick `--st-paid` | money is in or paid: dibayar, lunas, disetor, cair | `pill-paid`, nothing else |
| Blue tick `--st-done` | done or in order: selesai, diterima, disetujui, cocok, aktif, siap | `pill-ok`, `pill-completed`, `pill-delivered`… |
| Orange `--st-wait` | still waited for (belum dibayar, sebagian, sudah ditagih, menunggu) or to be checked | `pill-open`, `pill-partial`, `pill-pending`, `pill-warn`… |
| Ink | on its way (dikemas, dikirim), late or failed (solid ink) | `pill-shipped`…, `pill-overdue` |

Print the document's own code (`pill-{{ order.status }}`) instead of an `{% if %}` list per page: those lists had drifted apart.
"Sudah ditagih" is not paid. `tests/test_success_art.py` checks that every document status has a mark.

The **shape** says the status: full disc with a check = lunas (green) / selesai (blue), empty ring = belum dibayar / terbuka, half ring = sebagian,
clock = menunggu, ring with a dot = sedang jalan, slashed ring = dibatalkan, arrow back = diretur. Only what is late or failed is solid ink.
It reads the same on a black and white print and for someone who cannot tell green from red.

- Write `<span class="pill pill-{{ status }}">`: the mark comes from the class ("Status marks" at the end of `merchant-shell.css`). A new status
  code goes in that list. `pill-void`, `pill-draft`, `pill-info` and a bare `pill` are plain grey tags for words that are not a status.
  `{% mark "paid" %}` writes the mark alone (invoice tabs).
- `{% stamp "paid" %}` puts the ink stamp on a document: LUNAS, DIBATALKAN, DIRETUR, DITUKAR have a full frame; BELUM DIBAYAR, DIBAYAR SEBAGIAN and
  LEWAT JATUH TEMPO a broken one, and those three are not printed. The buyer's page (`/i/<token>/`) shows only the final ones.
- **No green, orange or yellow** in the back office apart from those two icon colours (`tests/test_success_art.py` checks the stylesheets). Blue and ink do that work;
  red is only for errors, late money and loss. The sidebar's icons have one colour.

## UI conventions

- A person is printed with `{{ user|person }}` (`books`): their name, not the address they sign in with.
- A small table (three or four short columns) gets `tbl-fit`, so a phone shows every column instead of scrolling.

- Shell: `templates/merchant/base.html` (`.pd-main` fills the width beside the sidebar, no max-width: decided 2026-12-04;
  `.pd-main [hidden]` is `display:none !important`, so a Tailwind `grid`/`flex` class never shows a hidden element);
  sidebar is defined once in
  `apps/orders/templatetags/merchant_nav.py` (also the "Buat baru" menu). Every sub page must
  light up its sidebar item: when you add a URL outside an existing link's prefix, add it to
  that link's `match=` (`SidebarStaysOnTheRightItemTests` pins this). The sidebar keeps its
  scroll position and the opened group across page loads (`pd-nav-state` in sessionStorage).
  Sidebar, topbar-menu and in-page links navigate softly (`merchant-ui.js`, "Soft navigation"):
  the response's `<main>` replaces the current one, so the sidebar never re-renders; opening a group
  folds the other one. Keep `#pd-nav` and `<main class="pd-main">` in `base.html`; scripts inside `<main>` re-run
  on every visit, so never add `document`/`window` listeners there (bind to elements). Opt a
  link out with `data-no-soft`. Links with `hx-*`, `data-confirm`, `onclick`, pdf/csv/print stay
  normal.
- **Menu ringkas / lengkap** (2026-11-26, `merchant_nav.CORE`, `FULL_MENU_ROLES`; tests `tests/test_nav_simple.py`): the sidebar
  starts short: only the links named in `CORE` (per group label), plus any link with a badge, plus the page you are on
  and its group. The rest carry `nav-extra` and are hidden by `.pd-nav.is-simple`; they stay in the DOM so the menu
  search finds them. "Tampilkan menu lengkap" at the foot switches per device (`localStorage` `pd-nav-mode`); accountant
  and finance start on the full menu. A new everyday page is added to `CORE`; anything else needs no change.
- Invoice lines carry optional enterprise columns: Kode (`code[]` → `InvoiceItem.sku` for
  services), Satuan (`unit[]`), Keterangan (`note[]`), Diskon Rp and a Diskon % helper. The form's
  "Kolom" menu shows them (remembered per device); detail and PDF show them when filled.
  Presentation-only fields stay editable after the amounts lock.
- New pages use the component classes in `merchant-shell.css`, not ad-hoc Tailwind:
  `pg-head`, `toolbar`, `tiles`, `panel`, `tbl`, `stmt` (statements), `editor` (line items),
  `dp-*` (detail/document pages), `pd-dialog`, `pill pill-{status}`, `btn`, `btn-primary`.
- **Dates in text** (messages, WhatsApp, warnings, labels built in Python): `apps.shops.dates.tgl(value, time=, year=,
  long=)` → "06 Des 2026". Never `%b` / `%B` in an f-string (English month names; a worker has no request locale).
- **The day of a stored moment**: `apps.shops.dates.local_day(value)` (2026-12-27), never `created_at.date()` / `.year` / `{x_at:%d}`: a
  stored moment is UTC, so anything done between 00:00 and 07:00 fell on the day before (stock card, mitra settlement).
  `JakartaDayTests` in `tests/test_architecture.py` fails on it.
- **Amounts in text** (messages, warnings, memos built in Python): `apps.shops.currency.angka(value, places=0)` →
  "1.663.000" / "1.234,50" (2026-12-23). Never `{x:,.0f}` alone, nor `.replace(",", ".")` over a sentence with commas;
  `IndonesianNumbersTests` in `tests/test_architecture.py` fails on both.
- **One of every transaction**: `tests/test_transactions_day.py` books a day (purchase, payment, cash and credit sale, returns
  good and damaged, void, rent, damaged stock, transfer, a register shift, refusals) and pins every account each step
  moves; `SHOW_TRANSACTIONS=1 pytest -s` prints the journals. Extend it when a posting changes.
- **Money boxes are text boxes** (2026-12-11, user: "you make mistakes on creating the product"; `MoneyBoxTests` in
  `tests/test_product_save.py`): a `data-rupiah` box must never be `type="number"`. Rows cloned after load (the
  product page's "+ Tambah varian" / "Buat varian sekaligus") were never wired, so typing 1250000 became "1.250.000",
  which a number box cannot hold: the browser emptied it and the save said "Isi harga jual varian". `ProductForm` /
  `ProductVariantRowForm` render text boxes, `merchant-ui.js` turns any number box it formats into text, and on submit
  an unwired box drops server cents ("60000.00") before taking the digits. Found by driving the real page in headless
  Chrome (simple product, builder, typed rows, prices over a million, stock without cost, splitting stock into
  variants, unchanged re-save, deleting a stocked variant): do the same after changing the product page.
- **Amounts typed in page scripts**: a `num()` that removes every dot reads a saved "60000.00" as 6.000.000 (found
  2026-12-06 on Penyesuaian stok and Beli tunai, where a pre-filled cost went in 100× too high). Use the robust `num`
  (comma after dot = decimal comma; several dots or `.ddd` at the end = thousands; otherwise a plain decimal);
  `AmountParserTests` in `tests/test_product_entry.py` fails on the naive form.
- **Per-company unique codes**: `StyledModelForm.validate_unique` checks every two-field `UniqueConstraint` with `store`
  (warehouse code, coupon code, …), which Django skips because `store` is not a form field; before, a repeated code
  ended in a database error page. Product SKU has its own check (`ProductForm.clean_sku`, case-insensitive, across
  products and sizes, skipped when unchanged).
- Amounts: `{% load books %}` then `{{ value|rp }}`, `|signed_rp`, `|abs`. They print in the company's **book currency**
  (`apps/shops/currency.py`, `Store.currency`, page Pengaturan › Mata uang): Rupiah today; USD and EUR are defined but not in
  `currency.ENABLED`. The currency is activated per request (`_staff_store`, `StoreResolverMiddleware`, `{% brand %}`), Excel
  uses `exports.money_format()`, scripts use `pdMoney(n)` (reads `<body data-currency-*>`). It can only be set before the
  books have a journal entry (`currency.can_change`). Never type "Rp" in new markup. Every template amount goes through `|rp` and every back-office script through `pdMoney` (2026-11-20); the only typed "Rp" left is the platform's own subscription fee (`_plan_banner`, `billing_demo_pay`), which is billed in Rupiah whatever the books use, and the storefront's cart script. This is a book currency only:
  foreign documents (bills, sales invoices) keep their own currency beside the book figures (`fx.py`, `foreign_sales.py`).
- Detail pages show the journal behind the document with `{% include "merchant/_journal_card.html" %}`.
- Dialogs use `<dialog class="pd-dialog">` with `data-open` / `data-close` and
  `{% include "merchant/_dialog_js.html" %}`.
- A template variable used as a filter *argument* (`|default:post.name`) raises if it is
  missing. Pass a `defaultdict(str)` for such values (see `_posted` in `tax/sales_views.py`).
- Tailwind config must come after the CDN script in `base.html`; preflight stays on. The
  Tailwind CDN and htmx stay as they are (decision: no build step); new pages use the shell
  classes, not utilities.
- **Shared behaviour is in `static/js/merchant-ui.js`; do not copy it into templates:**
  - `<input data-rupiah>` formats 1.250.000 while typing and posts plain digits.
  - `data-confirm="text"` on a `<form>` or `<button>` opens the styled confirm dialog
    (`data-confirm-ok="Label"`, `data-confirm-tone="neutral"` for a non-destructive action).
    Never use `confirm()`.
  - Django messages are shown as toasts (success disappears, errors stay); `pdToast(text, kind)`
    for client-side ones.
  - Submit buttons show a spinner and cannot be double-clicked (opt out with `data-no-loading`).
  - A thin progress bar runs on htmx requests and navigation.
  - `<form data-unsaved>` warns before leaving with unsaved edits (soft navigation and tab
    close). Put it on every data-entry form (invoice, quote, bill, journal, cash, credit note).
  - Rows of `table.tbl` and `table[data-rows-link]` open their first link when clicked anywhere
    (⌘/Ctrl-click opens a new tab); mark a cell `data-no-row` to opt out.
  - Keyboard: `/` or ⌘K search (empty box shows "Terakhir dibuka" and "Buat baru"), `n` Buat baru,
    `g`+`d/i/o/p/b/a/c/s` jump (map in `#pd-go` in `base.html`), `?` shortcut sheet.
  - Density "rapat/nyaman" lives in the user menu (`html[data-density=compact]`); size new
    table paddings so the compact rules in `merchant-shell.css` apply.
  - htmx filters push clean URLs (empty parameters dropped).
- **htmx pattern for filters and search:** the list page includes a partial
  (`_bills_table.html`); the form has `hx-get`, `hx-target="#list"`, `hx-push-url="true"`; the
  view returns the partial through `render_partial()` in `accounting/views.py` (full page on a
  normal or history-restore request). Copy `merchant_bills` for new lists.
- **Filter card** (reference: the invoice list, `sales_invoices.html`): a list's filters sit in one white `bb-filter`
  card: status tabs on top (`bb-track` scrolls with a fade instead of running off the page), then search and the pill
  menus (`bb-filter-top`), then labelled rows (`bb-filter-rows` > `bb-filter-row` = `bb-filter-label` + `bb-chips`)
  whose chips are `input.peer.sr-only + span.bb-chip` (solid blue when chosen). A date range is `bb-range` with
  visible "Dari" / "Sampai" labels, never bare date boxes. No per-channel colour dots (identity by label).
- **Document lists** (2026-12-27; `apps/shops/listing.py`, `merchant/_list_filter.html`, `_list_pager.html`; tests `tests/test_list_filters.py`):
  tagihan, nota kredit, penawaran, penerimaan, pesanan penjualan, surat jalan, pesanan pembelian, penerimaan barang, nota debit,
  penyesuaian stok, stok opname, biaya perolehan, uang muka, settlement and the bank's Semua mutasi share one filter (Cari, the page's
  own selects, Periode, Dari, Sampai) and one pager. The view calls `listing.narrow(request, rows, day=, search=, keep=, picks=)` then
  `listing.page`; figures and tabs that follow the filter sit in `<div id="lf-top">`, the table in `<div id="list">`. **Never cut a
  list with `[:300]`**: older documents were unreachable without a word about it. "Tahun lalu" is a preset everywhere.
- **Odd parameters** never give an error page: `OddParameterTests` opens every list with junk. `shops.dates.parse_date` reads a year
  outside 1900-2100 as no date (Chrome sends 0002 while a year is typed); NUL bytes are dropped from the query in `StoreResolverMiddleware`.
- Legacy pages (`.bo-card`, `.kpi-grid`, `.data-table`, entity forms) are restyled by the
  "Legacy bridge" block of `merchant-shell.css`. Rebuild them with the components above rather
  than adding to the bridge.
- **Brand per tab:** with several brands `<body data-store>` is set and `merchant-ui.js` adds
  `?store=` to back-office links, forms and htmx requests, so a tab keeps its brand whatever
  another tab switched to. `_staff_store` already validates it. Don't build URLs without it.
- Global search (`orders/search.py`, topbar) covers invoices, credit notes, quotes, orders,
  customers, products, bills, suppliers and journals; add a record type there.
- Beranda's "Perlu tindakan" gets finance rows from `accounting/todo.py`; add one there.

**Light grey canvas (user decision 2026-11-30, overrides "canvas #fff" below):** the page behind the cards is
`#f2f4f7`, so white cards, tables and forms stand out; sidebar, top bar and cards stay white, the page title row is
transparent. It is the last block of `merchant-shell.css`.

**Page sweep** (2026-12-25, user: "other pages that seems a bit off"; every page looked at 1440 / 820 / 390 px; last block of
`merchant-shell.css`): tick boxes are never stretched; `.field-row`s keep 14px apart; `.bb-filter` keeps its distance from what
follows; a `.notice` of plain text reads as a sentence (flex only when it holds an icon, `<span>`, `<div>` or button); content
of a `.panel` goes in `.dp-card-body` (a bare child touches the edge). `.tbl.tight` = many figures in one row, `.tbl.keep-first`
= a table that must scroll sideways keeps its first column. Riwayat stok has 8 columns (reason under the document, person under
the time, cost under the value). **Words, never codes** (`tests/test_plain_labels.py`): a new journal source gets a name in
`reports.SOURCE_LABELS`, a new audit action a group and verb in `shops/activity.py` (or `audit.LABELS`); a stock movement prints
`get_kind_display` / `reason_shown` (`InventoryMovement.SHOWN_KINDS` / `SHOWN_REASONS`), never `kind` or `reason`.
**Line scripts look for `input[data-price]`**: a product `<option>` carries `data-price` too, so the bare selector found the
option and quotes, sales orders and recurring invoices never filled a picked price and showed a wrong live total (fixed 2026-12-25).

### Clean white layer (decided 2026-11-26, overrides the bubble look below where they differ)

The user asked for a simpler, SAP-like screen: **white page background** and buttons the eye can tell apart. The
"Clean white layer" at the very end of `merchant-shell.css` does it centrally: canvas `#fff`; cards white with a 1px
`#d6e6f0` line, 14px radius, almost no shadow; **page headers (`pg-head`, `bo-heading`, `bb-hero`) are a plain title row
on white** with a bottom line (no blue banner, no circles); three button kinds: primary solid `#0b6fb8` with white text
(one per page), secondary white with a 1px blue outline (`.btn`), danger white with a red outline; buttons 8px radius;
tabs are an underline, never a filled pill; tables have a light grey header row `#f4f8fb` and straight rows; inputs
white with a visible `#9fbfd6` outline. New pages: use the shell classes and never hand-build a gradient header
(`sales_invoices.html` and `invoice_form.html` were rebuilt for this). The invoice paper is a printed form
(see "Invoice paper" below), black and white. Where the bubble rules below conflict (ice canvas, blue
header, pill buttons, floating shadows), this layer wins.

### Bubble style (the look every back-office page must share)

Reference pages: `templates/merchant/sales_invoices.html` (list) and `invoice_form.html` (form).
**Modern Blue & White Bubble Enterprise Dashboard.** The tokens live once, in the "Design system"
block at the end of `static/css/merchant-shell.css` (`--ds-*`); change the look there, never per page.

**Philosophy.** Structured enterprise data (KPIs, tables, filters) in friendly, tactile, rounded
geometry: generous radii, pill controls, soft elevation. A bright, high-trust canvas: pure-white
surfaces on an ice-blue canvas, sapphire and sky accents. Depth comes from tonal contrast
(`#FFFFFF` on `#F4F8FF`) and soft blue-tinted shadows, not from heavy grey borders.

**Tokens**
- Canvas `#F4F8FF`; card/bubble `#FFFFFF`; nested surface `#EBF3FF` (sub-cards `#F7FAFF`); hover/active pill `#DCEAFF`.
- Primary `#0066FF` (sapphire; `#1A73E8` allowed), hover `#0052CC`. Hero gradient (hero KPI card and
  insight cards only): `linear-gradient(135deg,#0066FF,#3898FF)`.
- Text: ink `#0F1E36` (never `#000`), muted `#526685`, placeholder `#8A9BB5`.
- Hairline `1px solid rgba(0,102,255,.08)`; shadow `0 8px 24px -4px rgba(15,30,54,.05), 0 2px 6px -1px rgba(0,102,255,.04)`.
- Status pills (soft pastel): positive `#0D7A3E` on `#E6F7EE`; warning `#B85D00` on `#FFF4E5`;
  critical `#C92A2A` on `#FFEBEB`; info `#0066FF` on `#EBF3FF`. Status colours only for meaning.
- Chart palette: `#0066FF`, `#4DA1FF`, `#8CC4FF`, `#0F1E36`.

**Shape and spacing**
- Main cards (bento containers) `rounded-3xl` (24px), padding 20-24px. Nested widgets `rounded-2xl`
  (16px) on `#F7FAFF`. Buttons, filter chips, search, tabs, badges and deltas are `rounded-full`
  (badges padding `4px 10px`). Grid gutter 20px (`gap-5`) so each card floats on the canvas.
- Inputs `h-11 rounded-xl`, soft fill, blue focus ring. Never a 0-4px corner on a card, button or input.

**Typography.** `'Plus Jakarta Sans','Inter',-apple-system,sans-serif`. `font-variant-numeric:
tabular-nums` on KPIs, money, dates and table columns. Page title 24px bold (`-0.02em`), card header
16px semibold, KPI hero number 32px bold, body/table 14px, micro labels and pills 12px medium.

**Layout**
1. Top bar: floating white pill (56px) or translucent header (`blur(12px)`, `rgba(255,255,255,.85)`);
   active navigation tab is a solid `#0066FF` pill with white text.
2. Filter and action strip: pill dropdowns (white, subtle blue border) + pill search + one solid
   `#0066FF` pill primary action.
3. KPI row: 3-4 `rounded-3xl` cards, at most one hero card in the gradient, each with a 40px circular
   `#EBF3FF` icon badge in the corner.
4. Tables inside a `rounded-3xl` white card: no vertical lines; header is a floating `#F4F8FF`
   `rounded-2xl` strip (12px semibold, `#526685`); rows 48-52px with a soft rounded hover; numbers
   right-aligned; statuses as pastel pills.
5. Charts: smooth curves (tension .4) with a soft blue gradient fill; bars with rounded tops (8px).

**One blue header per page (decided).** The page's blue header (`pg-head` / `bb-hero`) is the only blue bubble. The top bar is a
flat strip on the canvas (search, Buat baru, account), not a second floating card; the first KPI tile (`tile accent`) and
the form summary rail (`bb-summary`) are white with a blue figure and blue ring; a page never stacks a second `bb-hero`
under its `pg-head`. Blue gradient fills stay for the header and primary buttons only.

**Forbidden.** Dark mode, black or muddy grey surfaces (`#CCC`, `#888`), heavy dark shadows
(`rgba(0,0,0,.25)`), dense outer borders on cards, and any accent outside blue.

- **Page skeleton:** breadcrumb (`text-xs text-blue-700`) → `h1 text-2xl font-bold` + one-line
  help → content. Lists: hero with the single create button, KPI cards with icon bubbles, pill
  tabs, pill filters, avatar rows, status pills. Forms: left column of numbered sections, right
  sticky summary rail with the total and the save buttons.
- **Documents:** details show the journal card; columns that are optional (Kode, Satuan,
  Diskon, Keterangan) appear only when they hold data.
- **Optional columns pattern:** a "Kolom" menu with checkboxes, choice kept in `localStorage`
  (try/catch), a column holding data is never hidden.
- **Rules:** Indonesian text; every input has a label; one create button per page; no
  `confirm()`; amounts through `|rp`; rupiah inputs use `data-rupiah`; test at 390px width.
- **When touching a page, restyle it to this.** Do not mix the bubble style with
  `.bo-card` / `.kpi-grid` on one page. New pages never use the legacy bridge.
- **The "Bubble layer" at the end of `merchant-shell.css` is the single source of this look.**
  It restyles the shared components (`panel`, `dp-card`, `dp-paper`, `tile`, `tbl`, `stmt`,
  `btn`, `btn-primary`, `pill`, `field`, `tabs`, `pd-dialog`, `notice`), so any page built from
  them is already in the style: use those first. For new markup it also defines `bb-hero`,
  `bb-card`, `bb-bubble` (+ `step`/`ok`/`warn`/`bad`), `bb-avatar`, `bb-input`, `bb-btn`,
  `bb-btn-soft`, `bb-pill`, `bb-summary`. Change the look there, never per page. The Tailwind
  CDN has no `@apply`, so write plain CSS. Page-level Tailwind is for layout (grid, gap,
  spacing) only; when a utility string for colour/shape repeats a third time, add a `bb-*` class.

## Label & struk: print designs and printers (2026-12-27)

- Page Pengaturan › **Label & struk** (`/books/cetak/`, `shops/print_layouts.py`, `print_views.py`, permission `print.layouts`,
  tests `tests/test_print_layouts.py`). A `PrintLayout` is a design for `label`, `shipping` or `receipt`; one per kind is Utama.
  `options` go through `clean()` only. Without a design the prints look as before (`default_options`).
- **One page, three uses**: the page that prints is the preview and what a direct printer gets. `static/js/printer.js` draws
  that same page to dots, so never make a second layout for direct printing. An element with `data-screen` is not drawn.
- Product labels are free placement in mm (`print-editor.js`: drag, resize, arrows, undo, Rapikan otomatis); styles are built in
  Python (`label_parts`), because a template prints a decimal comma. Text shrinks to 60% to fit (`print-label.js`). A barcode
  narrower than two dots per bar at 203 dpi is named on the page (`barcode_too_dense`). A code of digits only uses Code 128 C.
- **Printers belong to the device** (`localStorage` `pd-printer:label|receipt`, per address: the cashier host has its own), chosen in
  the dialog any `[data-printer]` button opens: print window (always works), USB (WebUSB), serial / Bluetooth COM, Bluetooth LE.
  Languages: ESC/POS (receipts, cut, drawer), TSPL (most label printers), ZPL (Zebra). Chrome and Edge only.
- Position, darkness, 203/300 dpi, direction and the paper measuring command are per device too ("Hasil cetak belum pas?" in the
  same dialog), with a 1 mm frame as test print. Label pages print through `pdPrinter.job`: after a printer that stopped, the button
  goes on at the first label not sent. Product labels: `n_<key>=3` gives one SKU its own number, `mulai` starts a roll at a later
  label or an A4 sheet at its first free sticker (`product_labels.share`).
- Cashier: an outlet picks its receipt design in Pengaturan kasir (`PosOutletSettings.receipt_layout`); its own header and footer
  text go before the design's. `auto_print` prints when the sale is done; the drawer opens for cash only and never on a reprint.
  A printer that fails shows a message and never blocks the sale.
- Tested with a simulated USB printer only. **No real printer has been tried yet.**
- **Folded filters** (2026-12-28, user: "the theme for filter from the sales invoice, implement it on pesanan as well and others"):
  a list's filter is `form.bb-filter.fx[data-fold="<key>"]`: `.fx-row` (search, period, `_fold_button.html` with a label that
  names what is inside) and `.fx-panel[data-fold-panel]` for the rest. `merchant-ui.js` (`wireFolds`) opens it, remembers it per
  list on the device and counts what is set inside; `data-fold-skip` leaves out choices that always have a value. A list of 2-3
  fields stays one open row. `tests/test_folded_filters.py`.
- **Pesanan** (2026-12-31): the channel chips are always in view under the search box (words of `Order.SOLD_ON`, as on Invoice
  penjualan); the stage bar with its counts is the main navigation and the only place that counts waiting work (the three tiles
  counted hidden imports too and disagreed); "Tampilkan" (all / no marketplace / hidden imports too) is a field of the filter, so
  changing another filter keeps it. Label and picking buttons appear once an order is ticked. On a phone each order is a card.
- **Filter icons**: funnel (`filter`) for a filter button, `columns` for choosing columns, `close` to remove a chip, `copy` to
  copy. `sliders` is for settings only.
- **Beranda and Analisis** (2026-12-28): Beranda = how we are today and what to do (money, today, Perlu tindakan, then a glance
  at sales); Analisis (title "Analisis penjualan", before: "Dasbor analisis") = why: product, size, region, profit. The switch
  `_view_pair.html` says so on both pages. A new block goes to the page whose question it answers.
- **iPhone corners** (2026-12-28): sizes are the `--r-*` values at the end of `merchant-shell.css`; an inner corner is the outer
  one minus the gap. Browsers with `corner-shape` (Chrome, Edge) draw the continuous curve, Safari and Firefox a plain arc of a
  matching size. Pills, avatars and switches stay fully round.

## Invoice paper (2026-12-28, user: "more traditional", then "exactly 1:1 before and after it being printed")

- **One sheet, everywhere the same**: `tax/_invoice_paper.html` is the staff page, the buyer link, the print page and the PDF
  (`apps/tax/paper.py`). Nothing on it may depend on who is looking. What only staff need (HP, mitra, harga jual, photos, history)
  is under it in "Catatan untuk tim", which never prints. Penawaran and proforma share `tax/_quote_paper.html`.
- **1:1**: A4, margins 15/16/17 mm, 10.5 pt. `tax/_paper_css.html` is the form, all in em; `tax/_sheet_css.html` makes the type a
  fixed share of the sheet's width (`1.7639cqw`), so on any screen it is a photograph of the page and lines break where they
  break on paper. Arial on screen and Liberation Sans in the PDF have the same letter widths. Never use px inside the sheet.
- Below 640 px (a phone) the sheet folds: name and amount, "6 × Rp75.000" under the name. The preview in Tampilan invoice
  (`a4 whole`) never folds.
- **No colour theme**: black on white. Colour is only the logo, the LUNAS stamp (blue ink), DIBATALKAN and a late status (red).
  `TaxProfile.invoice_accent` stays in the table, unused.
- **Status comes from the figures**, never typed: `Invoice.paper_status`, `paper_stamp`, `is_settled`, `is_late`, `paid_shown`.
  Belum lunas, Dibayar sebagian (both with "lewat jatuh tempo"), Lunas, Dihapuskan (written off: no LUNAS stamp, no money came),
  Ditukar, Diretur, Dibatalkan. The print page said "LUNAS" on every invoice until this day. Every row between Subtotal and
  Sisa tagihan is printed, so they add up.
- An unpaid invoice prints the store's bank accounts (`{% pay_banks %}`), except a number already typed in the footer. "a.n."
  comes from `BankAccount.holder` (Pengaturan > Pembayaran, same number); the account's own label is never printed as its holder.
- Terbilang: `apps/shops/terbilang.py`, `|terbilang` (rupiah only). Page numbers only when there is more than one page.
- Signatures: the invoice has none (user, 2026-12-28: "does not need the sign from the owner or the PT"); penawaran "Disetujui oleh" and "Hormat kami"; surat jalan three; nota kredit,
  proforma and invoice gabungan none.
- Surat jalan, laporan rekening and bukti potong use `tax/_doc_css.html`, the same A4 scaling.

- **Sidebar parts** (2026-12-28): Analisis; Penjualan (Penjualan, Marketplace, Mitra, Toko online, Promosi, Pelanggan, Piutang &
  pembayaran); Pembelian & persediaan; Keuangan; Pengaturan. A page that is a tab of another gets `Link(inside=...)`: not drawn in
  the menu, but shown alone when the person may not open the parent.
  **Icons** (2026-12-29, "each menu need icon or not?"): only the main entries and groups have one, each its own shape, all in one colour; the
  100-odd pages under them are plain text, because an icon on every row makes none of them findable. A long group is cut in
  clusters with `Link(gap=True)` (a thin line, full menu only). Names are in sentence case and fit one line.
- **Tables on a phone** (2026-12-28): `<table class="tbl as-cards">` turns each row into a card under 640 px; the first cell is the title,
  the others get their column's name from merchant-ui.js (`labelCells`). Tabs that must not run off the screen: `tabs tabs-fit`.

## Calm pages (2026-12-29)

`tests/test_calm_pages.py` and `tests/test_actions.py` hold these rules.

- **Subtitle under the title: one short sentence** (at most 125 characters). What the page holds, not how it works. Longer
  explanation goes to `PAGE_HELP` or next to the field it is about.
- **Header:** title left, actions right, the solid blue action last. Filters use `btn` for Terapkan, never solid blue.
- **Tiles are equal.** `tile accent` no longer looks different; a figure is ink, and red only for a loss or a late amount.
- **Text:** muted `#4f6579`, faint `#5b7186` (both at least 4.5:1); nothing on screen below 12 px except chart ticks (11 px).
- **No small-caps labels, typed bullets, arrows or tinted boxes inside a card.** A list inside a card is rows with a line.
- **Impor data** is a list grouped by area (`channels/import_hub.py`): name, what, last run, Template, Impor.
- **Serif type** is only on the statement paper (`.cr-paper`); `.ipo` cards use the normal type in black.
- **Daftar pelanggan** (2026-12-31): contact, orders and spending come first, then source and details; every column stays. On a phone each
  customer is a card and empty fields (`td.nil`) are left out.
- **Halaman pelanggan** (2026-12-31): history on the left, the customer's data on the right (`dp-grid`). A card without data is left out;
  a customer with no purchases gets one empty message and the terms form (`_customer_terms.html`) beside their data.
  Everything opens its source (`orders/customer_activity.py`): a product its page and, under "2 invoice", every invoice it was
  bought on; "Dokumen lain" lists quotes, orders, payments and returns. Links are shown only to roles that may open them.

**Document lists on a phone** (2026-12-31): every document table has `as-cards`; `labelCells()` names each value from its header and hides
an empty cell ("—"). Tagihan supplier has stage tabs whose counts follow the search and the period (`merchant_bills`).
