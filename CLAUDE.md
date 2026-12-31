# Patuhdata back office

Accounting backbone for Indonesian commerce and SMEs: sales from every channel (Shopee, Tokopedia/TikTok Shop, Lazada,
mitra, cash register, direct), stock, invoicing, purchasing, a double-entry ledger and Indonesian tax. Django 5.2,
server-rendered templates, htmx, Tailwind play CDN plus `static/css/merchant-shell.css`. PostgreSQL.

The standard is SAP / MYOB grade accounting with a modern screen in the **Glacier** theme (ice blue and white).
All user-facing text is Indonesian. Code, comments and tests are English.

**This file holds the rules. The details of each feature are in `docs/notes/`: read the matching note before changing
that area**, and update the note (not this file) when the feature changes. Add a rule here only when it applies to all work.

| Before you change | Read |
|---|---|
| Invoices, returns, exchanges, quotes, sales orders, surat jalan, customer payments | `docs/notes/sales.md` |
| Any import or template | `docs/notes/imports.md` |
| Marketplace orders, income, reconciliation, fees, API connectors, mitra | `docs/notes/marketplace.md` |
| Stock, warehouses, minus stock, adjustments, lots, units | `docs/notes/inventory.md` |
| Recipes, ingredients, cooking (rumah makan) | `docs/notes/kitchen.md` |
| Products, sizes, SKU, categories | `docs/notes/products.md` |
| Cash register, outlets, shifts | `docs/notes/pos.md` (design: `docs/pos-architecture.md`) |
| Purchase orders, bills, supplier advances, OCR | `docs/notes/purchasing.md` |
| Bank, giro, closing, accruals, rounding, payroll, foreign currency, groups, statements | `docs/notes/accounting.md` |
| PPN, PPh, Coretax, tax calendar | `docs/notes/tax.md` |
| Dashboards and analysis | `docs/notes/analysis.md` |
| Companies, plans, console, staff, access, security, onboarding, API | `docs/notes/platform.md` |
| Any screen | `docs/notes/ui.md` |
| Finding the service or view for an area | `docs/notes/where-things-live.md` |
| The reconciliation product: requirements and status | `docs/notes/reconciliation-brief.md`, `docs/reconciliation-audit.md` |
| Older reviews and the old backlog | `docs/notes/history.md` |

## Commands

```
.venv/bin/pytest -q -n 8                 # full suite: 4,411 passed on 2026-12-31, about 8 minutes on PostgreSQL
.venv/bin/ruff check <files>             # run --fix only on files you wrote or changed
.venv/bin/python manage.py makemigrations --check --dry-run
.venv/bin/python manage.py run_books     # daily worker: ledger backlog + recurring invoices + depreciation
.venv/bin/python manage.py post_ledger   # only the ledger backlog
.venv/bin/python manage.py run_recurring # only due recurring invoices
.venv/bin/python manage.py stock_audit   # stock vs movements; --fix
```

`RLS_TEST=1` with a PostgreSQL `DATABASE_URL` runs the suite with row-level security on; do that after touching code that
reads more than one company.

## Rules for every change

- **The ledger is the only place money is recorded.** Modules never write journal lines. They
  call `post_entry(store, date=, memo=, amounts={code: signed}, source=(type, id))` in
  `apps/accounting/ledger.py`. Positive is a debit, negative a credit.
- **One live entry per source document** (`unique_live_entry_per_source`). Posting twice returns
  the existing entry, so every poster is idempotent.
- **Entries are never edited or deleted.** Corrections use `reverse_entry` / `reverse_source`.
- **Closed periods** (`LedgerLock`): a posting with `strict=True` raises `LedgerLocked`; an
  automatic one moves to the first open day. Use `strict=True` whenever a person chose the date.
- **Every module registers a backlog poster** with `register_backlog`, so a document whose
  posting failed is picked up. Always call `post_everything()` (payments and refunds first, then
  the registered backlog), never `post_backlog()` alone.
- **New check = new function in `accounting/controls.py`** (ok / info / warn / fail with the two
  figures). When you add a ledger tie, add its check.
- **Stock changes go through `apps/orders/stock.py` or `inventory.py`** and always leave an
  `InventoryMovement`. Cost is moving average.
- **Services hold the logic, views stay thin.** A view parses the form, calls one service
  function, and turns its domain error (`BankError`, `CreditNoteError`, `ReceiptError`…) into a
  message. Services raise; they never swallow.
- **An invoice that asks for more than the shelf holds is refused** (`StockShortage` in
  `tax/sales.py`): stock leaves and HPP is booked in the same transaction, so the shelf and
  Persediaan cannot disagree. Products with no inventory level are untracked and not blocked.
  The one exception is stok minus (`docs/notes/inventory.md`).
- **One order, the same product on two lines**: loops over `InventoryAllocation` go through `inventory._sharing_levels`, else each
  line writes the shelf from its own old copy and one is lost (found 2026-12-24, `SameItemTwiceTests`).
- **A return is settled in one step** (`tax/returns.py`): inspection records the condition; settling
  creates the credit note (refund or customer credit) and moves stock together. Good goods go back
  on the shelf and to Persediaan at their cost; damaged goods stay out and their cost stays in HPP.
  An exchange takes the replacement variant off the shelf, returns the original if good, and books
  HPP against Persediaan when the original is damaged. Never flip a return to `refunded` by hand.
- **Refunds on marketplace orders** are `CreditNote.EXCESS_PLATFORM` ("dipotong dari pencairan"): the
  note credits Piutang marketplace (1300), not a bank, because the marketplace pays the buyer and
  takes it off the next payout. Only offered for shopee/tokopedia/tiktok_shop/lazada orders.
- **Buyer links** (`/i/<token>/`) are public and must stay in `ALWAYS_OPEN` (`shops/availability.py`):
  they work while the shop is in setup or closed. The token is the only key; never put a store
  admin action behind that URL.
- **Charts are drawn in HTML/CSS with one hue** (blue = magnitude; identity by label, not colour) and
  a hover tooltip (`data-tip`). Never put a Django float in `style="width:{{ x }}%"`: the Indonesian
  locale prints a decimal comma and the bar loses its width; use `|stringformat:"s"`.
- **Budgets and cost centres** (`accounting/budgets.py`): actuals are read from the ledger, cost-centre
  actuals from `JournalEntry.cost_center`, so a posting that should count for a centre must pass it.
- **Excel exports** (`accounting/exports.py`): a workbook uses the same service as its screen (never a
  second query) and writes real numbers with a rupiah format. A new report gets an entry in `REPORTS`.
- **Stock movements are append-only** (`InventoryMovement`): `save` on an existing row, `delete`, and the
  queryset `update`/`delete` raise `MovementImmutable`, and on PostgreSQL a trigger refuses raw UPDATE and
  DELETE too (migration `orders/0041`; only deleting a user may blank `actor`). A mistake is a new movement.
  `tests/test_movement_ledger.py` replays every level from its movements.
- **GRNI** (`accounting/receipts.py`): goods that arrive before the supplier's bill are a `GoodsReceipt`:
  stock up, Persediaan / GRNI (2350). The bill is made *from* the receipt (`bill_receipt`): it clears GRNI
  into Utang usaha and books only the price difference to Selisih harga pembelian (5150); voiding that bill
  reopens the receipt. The warehouse role may receive goods but not bill them. `controls.grni_tie` checks it.
- **Double submits**: forms that create money documents carry `<input name="idem" value="{{ idem_key }}">`
  and claim it. New code uses `with idempotency.once(store, scope, request.POST.get("idem")) as run:` (`run.repeat` /
  `run.earlier` on a resubmit, `run.finish(id)` on success; a refusal or exception frees the key so the corrected form
  goes through; no key = never blocked). Several forms on one page each get their own key (`{{ idem_key }}-r{{ n }}`).
  Until 2026-12-07 Terima pembayaran, Kas & bank, Nota kredit, Bayar tagihan, settlement payment, kredit pelanggan
  and POS kas masuk/keluar had none; `tests/test_architecture.py` now fails for any POST view that calls a money
  service (`MONEY_CALLS`) without `idempotency`, unless the service refuses a second run itself (`NATURALLY_ONCE`).
- **PostgreSQL is the production database**; develop and test on it too. `select_for_update` with
  `select_related` over a nullable relation needs `of=("self",)` (SQLite hides this). The customer key
  migration (`shops/0024`) rebuilds the key in SQL on PostgreSQL.
- **Roles come from one table** (`shops/permissions.py`: `MATRIX`, `roles("books.edit")`). A view never
  declares its own role set (`tests/test_permissions.py` fails if one does, and pins the matrix); the
  "Hak akses" page prints the same table. The accountant reads and never writes. **Segregation of duties:**
  `maker_may_not_check` stops the person who created a bill from paying it when someone else could; a
  one-person store is never locked out. Give a new action a permission key, not a new role set.
- **The system's name is one setting**: `PLATFORM_NAME` (default `Patuhdata`). Templates print `{{ platform_name }}`;
  never type the name into a template. The sign-in page (`registration/merchant_login.html`, `static/css/login.css`)
  is a standalone centered card: name, two labelled fields, show-password, one blue Masuk button, forgot-password.
  Domains (`lakuin.store`) and the `lakuin-*.svg` brand files are infrastructure and have not been renamed.
- Mitra stock is on consignment: it stays the store's property (account 1450) until sold.

### More rules that are easy to break

- **Invoices are created and changed only through `apps/tax/sales.py`**, from the one invoice form. An issued invoice is
  final: correct it with a credit note, or void and issue again. Never add a second invoice page or pricing path.
- **Every quantity change comes from a document** (receipt, invoice, transfer, stok opname, Penyesuaian stok), and the
  document moves Persediaan with it. Never write `variant.stock` or `on_hand` without `record_movement`.
- **One sold item has one SKU.** With sizes, only the size rows are sold and counted; the product's own SKU is hidden.
  A person types the SKU; it is never generated from the size.
- **Control accounts** 1250, 1350 and 2300 are posted only by their documents, never by a manual journal.
- **Amounts are rounded half up; every `.quantize` names its rounding.** PPN is whole rupiah, rounded down
  (`tax.services.vat_amount` is the one place).
- **One marketplace order is booked once**, from the order file or the sales sheet, never both. Orders carry the
  marketplace's own order time. Money an income report cannot explain is refused by name, never merged or dropped.
- **Never invent marketplace fee rates, API fields or tax rules.** Say "perlu dicek"; without a rate say it cannot be checked.
- **Row-level security**: back-office code touching two companies runs in `rls.companies([a, b])`; code going through all of
  them in `rls.system()`. A new table with a company's data goes in `rls.TABLES` / `CHILDREN` and `data_export.TABLES`.
- **Access**: a new page is closed to site-limited staff until it is in `SITE_LINKS` / `SITE_PAGES` with its list scoped.
  A new sidebar group is locked for Starter unless it is in `STARTER_GROUPS`. After adding a role or sidebar link run
  `WRITE_NAV_ACCESS=1 pytest tests/test_nav_access.py`.
- **Pages per person** (`shops/staff_menus.py`): a new `/books/` page under no sidebar link is open to limited staff; put it in `FOLLOWS`
  (`tests/test_staff_menus.py` fails otherwise). Staf & akses is only for an admin without limits.
- **A buyer's phone, email or address** is printed only with `{% contact %}`, and exported only through the masks in
  `shops/buyer_privacy.py` (`customers.contacts`).
- **A service that locks rows opens its own transaction** (`select_for_update` inside `atomic`).
- **Migrations never drop or rename a column or table**; stop using it instead. `RunPython` / `RunSQL` need a reverse.
- **Private pages load scripts only from ourselves** (`ContentPolicyMiddleware`): put a library in `static/vendor/`, never a CDN link.
- **Parsers in `apps/channels/parsers/` are pure**: no models, services or database.
- **No other accounting product is named on screen**; old systems are "pembukuan lama". Never write legal text in the app.
- **Real client files and buyer data never enter the repository** or a test.

## Account codes

1100–1199 cash and bank (one per `BankAccount`), 2175 utang komisi penjualan, 6220 komisi penjualan (penjual), 1200 gateway, 7300/8300 laba/rugi selisih kurs, 1250 piutang usaha,
1300 marketplace, 1350 uang muka pembelian, 1400 persediaan, 1450 persediaan di mitra, 1500 PPN masukan, 1520 PPh dibayar di muka, 1525 PPh 22 dipungut marketplace, 1600/1690 aset
tetap and akumulasi, 2100 PPN keluaran, 2155 utang PPh final, 2157 utang PPh badan (PPh 29), 1530 PPh 25 dibayar di muka, 1540 klaim lebih bayar PPh badan, 9100 beban pajak penghasilan, 2310 utang biaya (akrual), 2200 belum teridentifikasi, 2300 utang usaha,
2400 kredit pelanggan, 2500 pinjaman, 3100 modal, 3200 prive, 4100 penjualan, 4200 ongkir,
4800 retur, 4900 potongan, 4950 pembulatan kasir, 5100 HPP, 6100 biaya gateway, 6155 MDR EDC/QRIS,
62xx–69xx biaya operasional, 6410–6440 iklan per marketplace, 6250 sampel & promosi barang, 6950 penyusutan, 6960 selisih persediaan, 6965 persediaan rusak, 6990 beban PPh final, 6980 selisih kas kasir, 7100/7200 pendapatan lain,
7250 lebih kas kasir, 8100 biaya bank, 2160 utang BPJS, 2170 utang gaji, 6200 gaji, 6210 beban BPJS perusahaan, 1210 piutang EDC/QRIS (POS, `docs/pos-architecture.md`).

## Screens

- Glacier tokens are the `--ds-*` values in `merchant-shell.css`: primary `#0b6fb8`, hover `#095f9e`, ink `#012441`, ice
  `#bfe8fb`, frost `#eaf7fe`, muted `#4f6579`, line `#d6e6f0`. The page behind the cards is `#f2f4f7`; cards are white. One
  hue: blue, for what can be clicked; navy ink marks what is chosen. Status colours only for meaning. The sidebar is one plain white column with line icons in one colour. No dark mode. Logo and icons: `logo/glacier-disc/`, copied to
  `static/img/brand/`. Change the look there, never per page.
- Build from the shell classes (`pg-head`, `panel`, `tile`, `tbl`, `btn`, `btn-primary`, `pill`, `pd-dialog`, `notice`,
  `bb-*`). One primary button per page. Every input has a label. Test at 390 px and 1440 px.
- Money in templates: `{% load books %}` and `{{ value|rp }}`, never a typed "Rp"; in scripts `pdMoney(n)`; in Python text
  `shops.currency.angka(value)`. Rupiah boxes are **text** inputs with `data-rupiah`, never `type="number"`.
- Dates in Python text: `shops.dates.tgl(value)`. The day of a stored moment: `shops.dates.local_day(value)`, never
  `created_at.date()` (stored moments are UTC, so night-time work fell on the day before).
- Shared behaviour is in `static/js/merchant-ui.js` (`data-confirm`, `data-rupiah`, `data-unsaved`, toasts, row links): do not
  copy it into templates and never use `confirm()`. Links navigate softly, so scripts inside `<main>` bind to elements,
  never to `document` or `window`.
- Lists filter with htmx: a partial returned by `render_partial()` (copy `merchant_bills`). Channel and mitra filters are
  always visible.
- A new URL lights its sidebar item (`match=` in `merchant_nav.py`); a new link needs its `PAGE_HELP` text; a new journal
  source a name in `reports.SOURCE_LABELS`; a new audit action a label in `shops/activity.py`.
- Add a page-level test with a real document for every new detail page.

## What is still open (2026-12-29)

1. Buyer privacy is built (`docs/notes/platform.md`); still open: an export of one buyer's data, and the adviser's answer on the
   right period and on names in issued invoices.
2. Official marketplace fee rates by date, with versions and approval (needs the official fee pages).
3. PPh 22 check (needs the tax consultant's confirmation).
4. Marketplace, Brick, DOKU, Xendit and Textract connections have never run against the real services.
5. Reconciliation sold without the accounting app; journal export for other accounting systems.
6. Serial numbers, stock lots per warehouse, POS loyalty and prices per outlet, deferred tax.
   Rumah makan: tables, open bills, notes per dish, kitchen tickets, service charge, PBJT (needs the tax consultant).
7. Code debt: `Invoice.order` is still required; invoice views still live in `channels/views.py`; the old
   `JournalEntry.payment/refund/payout/expense` links remain.
