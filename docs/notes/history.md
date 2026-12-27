# Older reviews and backlog

Kept for the record. **The open boxes below are not current**: many were built later. The current list is in `CLAUDE.md`.

## Architecture check against `architecture.md` (checked 2026-11-13, updated after purchasing work)

Verdict: sufficient for a company (or a few brands) trading goods through its own store and marketplaces,
with real books and warehouse control. Not yet the full ERP baseline: sales-side documents, units of
measure/lots and database-level isolation remain. Deliberately not adopted: React/Next.js, DRF as the main
interface, Celery/Redis, microservices, the `core/ master_data/ ...` folder layout.

**Met**
- Modular monolith on Django + PostgreSQL (dev, CI, production); suite passes on PostgreSQL and SQLite.
- Double-entry ledger as the only money record, reversal instead of edit, one live entry per source
  document, a backlog poster per module.
- Perpetual inventory, moving average cost, cost booked with the sale; append-only movement ledger
  (app + PostgreSQL trigger); balances replayable from movements; reservations; row locks.
- Hybrid negative stock with provisional cost and revaluation on receipt (store switch, admin/manager).
- Purchasing chain: purchase order → partial goods receipts (GRNI) → bill from the receipt, matched three
  ways (ordered / received / billed) with price differences to 5150; overdue orders in the checks.
- Supplier side: debit note (retur ke supplier: stock out, Utang usaha down, PPN masukan reversed),
  one payment over several bills, goods receipt before bill.
- Warehouse control: stok opname as a document (frozen system quantity, second-person approval, shrinkage
  journal to 6960); outlet/warehouse stock requests (request → approve → send → receive) with goods in
  transit and a loss in transit booked; transfers between brands with an entry in each book.
- Inventory reports: stock card per item (+Excel), slow-moving stock, "Penutupan persediaan" picture and a
  month-checklist step; reconciliation counts goods in transit, deficits and unreceived bills.
- Period control: `LedgerLock`, year-end closing to 3300, month-end checklist, reopen by admin only.
- Idempotency keys on every create form; audit log per document; maker-checker approvals; one role matrix
  with segregation of duties on bill payment, stock counts and stock requests.
- Reports from the ledger: P&L, neraca, arus kas, neraca saldo, buku besar, Excel, SAK EMKM, audit pack.
- Transactional outbox for integrations (`integrations.OutboxEvent`); ledger posting is in-transaction
  with the backlog as the safety net.

**Partly met**
- Negative stock policy: store level and role only; no warehouse/product rule, no "critical" approval tier,
  variants excluded, a manual stock edit does not cover a deficit.
- Valuation: one cost per product per store. No per-warehouse pool, no cost layers, no landed cost
  (freight, duty). A returned item leaves at the bill's price without recomputing the average.
- Debit note: above what is unpaid, the rest is a supplier credit (Uang muka pembelian, 2026-12-12). **Sizes too** (2026-12-10, `VariantDebitNoteTests` in `tests/test_supplier_notes.py` with the worked
  example): a bill line with `variant` leaves that size's shelf (its warehouse rows in priority order) and a void puts
  it back on that size; the form names the size and its SKU. **Void built 2026-12-06** (`supplier_notes.void_debit_note`, button
  "Batalkan nota debit" with a reason on the note page, permission `books.edit`, audit `debit_note.voided`, migration
  `accounting/0040`: `voided_at` / `voided_by` / `void_reason`): units back on the shelf as a
  `purchase_return` movement (source `debit_note_void`, no change to the average), entry reversed, bill reopens.
- Stock count and request flows: variants included (2026-11-23); lots are store-wide, not per warehouse.
- Idempotency: forms only; the JSON API and stock services have no key of their own.
- Isolation between stores: enforced in views and services; no composite keys or Row-Level Security.
- Fiscal periods: one lock date per store, not a period table; account codes are constants, not a
  configurable posting-rule table.
- Tests: example-based, including the architecture's worked examples; no property-based tests and no
  two-connection concurrency test for stock.

**Missing**
1. Sales order with partial fulfilment and backorder (an invoice takes all its stock at once; "incoming"
   and "backordered" are not tracked).
2. Goods issue / surat jalan as its own stock-moving document.
3. Units of measure and conversions (box/pcs), decimal quantities, lots/batches, serial numbers, bins.
4. ~~Variant stock per warehouse~~ (built 2026-11-22; stok opname and stock requests for variants 2026-11-23).
5. Database-level tenant isolation (RLS or composite keys); branches as an entity under a company.
6. Consolidation: group reports with intercompany elimination; PPN on intercompany sales.
7. Monitoring (Sentry needs a DSN; `ADMINS` error e-mails and the SNS alert topic (disk ≥ 85%, no backup in 26 h, from `deploy/aws/offsite-backup.sh`, hourly `lakuin-offsite.timer`; backups reach S3 daily, checked 2026-12-20) have no recipient yet, by decision 2026-11-30; HSTS is on in production since then). S3 media is
   in production. Backup restore drill: `docker/restore-drill.sh` (run in the backup container: restores the newest
   dump into a scratch database `restore_drill`, compares rows created up to the dump's time, drops it; passed on
   production 2026-11-30 with the 2026-11-29 dump, 181/181 tables, 0 differences).

**Suggested order**: 1 and 2 (sales side) → 4 → 3 only when a client needs it → 5 before hosting unrelated
clients in one database → 6.

## Accountant's quarter (built 2026-11-13)

What an accountant does at a quarter, and where it lives:
- **Adjusting entries** (`accounting/adjustments.py`, page "Jurnal penyesuaian"): prepaid expenses (1550)
  amortised monthly, accruals (2310) with automatic reversal on day one of the next period, recurring
  journals, and the receivable provision (1255 contra-asset, 6970 expense) trued up from the aging buckets with
  editable rates. All idempotent, run by `run_books`.
- **Quarter statements** (`reports.quarterly_profit / equity_statement / cash_flow_indirect`, page "Laporan
  kuartal", `exports.quarter_workbook`): Q1..Q4 side by side, laba rugi vs previous quarter, neraca, indirect
  cash flow (must equal the movement of the cash accounts: `difference` is shown and tested), changes in equity
  (closing taken from the neraca), Excel and print. Closing entries are excluded as everywhere else.
- **Quarter close** (`closing.quarter_checklist`, "Tutup kuartal" tab): the month checklist for the last month
  plus adjusting entries run, provision reviewed, statements tie out, three SPT Masa PPN checks, and a button
  that locks the books to the quarter end.
- **Loans** (`accounting/loans.py`, page "Pinjaman"): annuity or flat schedule, drawdown entry, installments
  paid in order and split into principal (2500) and interest (8200). Interest is booked when paid; accrue to
  period end with a recurring accrual journal.
- **Tax** (`tax/fiscal.py`, `tax/tax_calendar.py`): SPT Tahunan badan worksheet (commercial profit → manual
  koreksi fiskal and credits → PKP rounded down to thousands → PPh at 22% or the Pasal 31E reduction → PPh 29,
  PPh 25 estimate) for companies not on PPh Final; a tax calendar per month with amounts from the books and a
  filing tracker (NTPN/BPE); due and overdue duties appear on Beranda.

Still not built: statement of cash flows indirect is in; **bank loan interest accrual is manual**; no
foreign currency; no fiscal loss carry-forward ledger (it is a manual negative correction); no individual
(orang pribadi) annual computation; adjusting journals are not subject to maker-checker approval above a
threshold (only the one-off manual journal is).

Legacy pages still on the old markup (scan of `templates/merchant` for `bo-card`, `kpi-grid`, `data-table`,
`bo-heading`, `bo-button`, `entity-form`, Tailwind `bg-gray-*`): none since 2026-12-22 (Pesanan mitra, the demo payment page and the generic
`entity_list` / `entity_form` behind Kategori, Gudang & outlet, Lokasi stok, Pengiriman, Promosi and Toko online were rebuilt; their
wording, Indonesian labels and help live in `orders/setup_labels.py`, presentation only; a new field or section there needs its
label; tests `tests/test_setup_pages.py`). (Customers, customer detail, Pesanan list, order detail and order new were rebuilt 2026-11-19; the mitra sales list and entry form, Ringkasan penjualan (`sales`, service `channels/sales_summary.py`, bars `bb-bar-row`/`bb-cols`) and the payment-link page 2026-11-20.)
The whole Pengaturan menu (settings, payments, delivery, WhatsApp, integrations, tracking, staff, access, activity, billing)
is rebuilt. The rest work and take the blue palette; large ones need care: `sales` (htmx replaces the whole page).
The product page is its own template since 2026-11-30: `merchant/product_form.html` (numbered sections, sticky rail with
price, live margin, identity & stock, status, channels; fields through `merchant/_pf_field.html`; CSS block "Product form"
`pf-*` in `merchant-shell.css`); `entity_form.html` now serves only the generic sections. Price, harga coret and harga
pokok use `data-rupiah`; `Product.merged_into` is excluded from `ProductForm` (only the merge tool sets it).

## Backlog

### 1. Architecture debt

- [ ] `Invoice.order` is required. Make it optional so an invoice (service fee, deposit) needs
      no order, then drop the order created only to carry an invoice.
- [ ] Move invoice views out of `channels/views.py` (1,700 lines, many inline imports and
      `except Exception: pass`) into `tax/`. Keep URLs.
- [ ] Remove the legacy `JournalEntry.payment/refund/payout/expense` links; `source_type` +
      `source_id` replace them.
- [x] Payments: `InvoicePayment`, `BillPayment` and `Expense` all carry `bank_account` now.
      Marketplace/gateway `Payout`s and mitra `SettlementPayment`s carry it too (import forms and
      the settlement payment form ask for the receiving account); a bank statement line quoting a
      payout reference ranks that payout first. All money can now be reconciled per account.
- [ ] Supplier side has no multi-bill payment, supplier credit, debit note or purchase return. Mirror
      `tax/receipts.py` and `tax/credit_notes.py` in `accounting/`.
- [x] Voiding a receipt reverses the cash; "Lepas ke kredit pelanggan" now keeps the money as customer credit.
- [x] Marketplace payouts land in a chosen bank account and are matched to the statement line.
- [x] Year-end closing to Laba ditahan (3300) with lock, reopen and a monthly checklist (`accounting/closing.py`).
- [x] Product variants per warehouse (`VariantStock`, 2026-11-22); stok opname and stock requests for variants 2026-11-23.
- [x] One scheduled worker: `manage.py run_books` (ledger backlog, recurring invoices,
      monthly depreciation). It still has to be scheduled (cron) in deployment.
- [x] The suite passes on SQLite and PostgreSQL (CI has a `postgres` job). Local dev now runs on PostgreSQL too (`.env` `DATABASE_URL`); `db.sqlite3` is kept untouched as the fallback.
- [x] The four formerly failing test files pass.

### 2. Features still missing

Tax (first thing Indonesian clients ask for):
- [~] e-Faktur / Coretax export (partial: checked worksheet only, `tax/faktur.py`; XML needs the DJP template confirmed) for Faktur Pajak keluaran and nota retur (only a CSV register
      exists). Confirm the current Coretax import format before building.
- [x] PPh 21 (gaji), PPh 23 (jasa), PPh 4(2) (sewa): withholding on bills and expenses, bukti
      potong, and a utang PPh account.
- [x] SPT Masa PPN worksheet: masukan vs keluaran, kompensasi lebih bayar carried forward.

Sales and purchasing:
- [ ] Surat jalan (delivery order) and proforma from a quote or invoice.
- [x] Purchase order before the bill; partial receiving against the PO.
- [ ] Send invoice, quote and payment reminder by email and WhatsApp, with a public pay link.
- [ ] Price lists per customer group; payment terms stored on the customer.

Inventory:
- [x] Stok opname and warehouse/outlet transfer screens (stock count document, stock requests).
- [ ] Push bundle stock to marketplaces; live marketplace APIs (import is file-based).

Accounting:
- [x] Budgets vs actuals; cost centres or tags per brand/outlet.
- [x] Attachments on bills, cash transactions and journals; maker-checker approval.
- [x] Simple payroll posting to gaji and PPh 21 (`accounting/payroll.py`, TER tables and December recalculation in `pph21.py`).
- [ ] Multi-currency for sellers who buy in USD/CNY.
- [x] Excel export for every financial report, auditor pack and SAK EMKM PDF. (Other lists still CSV only.)
- [~] POS module: phases 0, 1 and 2 built 2026-11-17/18 (`apps/pos/`); phases 3 to 4 open, see the Kasir (POS) rule above. Architecture decided in `docs/pos-architecture.md`: outlet = `Warehouse.is_outlet`, register = drawer with its own cash account, shift with variance to 6980 (now with approval above threshold, §12), one invoice per receipt through `create_sales_invoice(warehouse=)`, tenders as `InvoicePayment` (EDC/QRIS to 1210), per-outlet cost centre; prerequisites in its §4.

Access:
- [x] Accountant role (read-only plus export), an audit-log viewer per document.

### 3. UI/UX: towards a premium, professional product

Bubble-style rollout (see "Bubble style"): the Bubble layer in `merchant-shell.css` gives every
sidebar page and sub page the blue hero (`.pg-head`, `.bo-heading`, `.bb-hero` are one header),
bubble cards, KPI tiles, pill buttons and pill tabs; checked by screenshot on all 66 sidebar pages
and 16 detail/form pages. Rebuilt in full: `dashboard`, `sales_overview`, `sales_invoices`,
`invoice_form`, `quote_form` (quote + recurring: same two-column layout with summary rail).
Rebuilt since: `tax` (PPN & PPh), `payouts`, `bill_new` (numbered sections + summary rail, keeps typed values after an error), `expenses`
(month pills, tiles, table, entry in a dialog), `stock` (one form per row). Remaining: rebuild the layout (not just the look) of
legacy-markup pages such as `settings`, `whatsapp`, `finance`, `orders`, `customers`; check `payout_detail`,
`settlement_detail`, `return_detail`, `channel_detail` (no demo data yet); move `bill_new` and
`credit_note_new` onto the two-column form layout.

Consistency (largest visible gain):
- [x] Rebuilt with the shell components: `bills`, `suppliers`, `trial_balance`,
      `chart_of_accounts`, `journal_new`, `receivables`, and the header and filters of the
      invoice list.
- [x] Every other legacy page now takes the shell palette, buttons, tables and bordered
      controls through the "Legacy bridge" CSS (`expenses`, `payouts`, `finance`, `tax`,
      `stock`, `orders`, `customers`, `dashboard`, returns, settlements…).
- [ ] Still to rebuild properly (the old invoice_new/edit/batch pages are gone): `bill_new`,
      `expenses`, `payouts`, `finance`, `tax`, `stock`, `orders`, `customers`, `dashboard`, and
      the detail pages `settlement_detail`, `payout_detail`, `return_detail`,
      `settlement_partner_detail`, `channel_detail`. Then delete the legacy bridge and the
      `.pd-main .bg-gray-900 { … !important }` overrides and unused `backoffice.css` / `admin.css`.
- [ ] (Deferred by decision) Replace the Tailwind play CDN with a compiled stylesheet.

Data entry:
- [ ] One line-item editor for invoice, quote, bill and credit note: searchable product
      picker (name or SKU, shows stock and price), keyboard add-row, live PPN and total.
- [x] Rupiah inputs that format while typing: `data-rupiah` (shared helper). Applied on the
      new money forms; add it to `invoice_new`, `bill_new`, `expenses`, the pay dialogs.
      Each template still has its own small `num()` for live totals; move it into
      `merchant-ui.js`.
- [ ] Searchable customer and supplier pickers with "tambah baru" inline.
- [ ] Inline validation and keeping the entered values after an error on every form.
- [ ] Autosave drafts for invoices and bills.

Lists and reports:
- [ ] Shared list pattern: sticky header, saved filters, column chooser, bulk actions bar,
      consistent pagination, row click opens the detail.
- [x] Invoice list filter bar cleaned (labelled dates, one "Lainnya" menu).
- [x] The invoice list filters live with htmx (search by invoice, name, phone, product/SKU; period
      presets and custom range; channel; status tabs with counts; amount; removable chips;
      per-device saved views). Any new export or report on invoices must call
      `invoice_filters.apply_filters` / `apply_tab`, never re-implement the filter.
- [ ] Real charts on Ringkasan keuangan and Laba rugi (follow the `dataviz` skill), with
      period comparison and drill-down.
- [ ] Empty states with one clear next action on every list.

Documents:
- [ ] Invoice templates per store: logo, accent colour, bank details, terms, signature;
      the same layout for screen, print and PDF.
- [ ] A public invoice page for the buyer: view, download, pay, confirm transfer.
- [ ] Activity timeline on every document (created, edited, sent, viewed, paid, by whom).

Navigation and feedback:
- [x] Global search across records (topbar, `/` or ⌘K), with recent records and quick actions.
- [x] Keyboard shortcuts, clickable rows, compact density, unsaved-changes guard.
- [x] Toasts, styled confirm dialogs, loading states, progress bar.
- [ ] Onboarding checklist: tax profile, bank accounts, opening balances, first import
      (Beranda has a store-setup checklist but nothing for the books).
- [x] Finance rows in Beranda's "Perlu tindakan": overdue invoices, bills due, bank lines to
      match, recurring invoices ready, unmapped SKUs, depreciation not posted.

Quality:
- [x] Phone layout: under 640px nothing widens the page; wide tables scroll inside their
      card, tiles go two per row. Headless Chrome cannot go below 500px, so test 390px inside
      an iframe. [ ] Turn long tables into cards on phones.
- [x] Focus rings on all controls. [ ] Labels on every input, contrast AA, dialog focus trap.
- [x] Dark mode: ruled out by the design system (light blue and white only).
- [ ] Page-size and query checks on the long lists (N+1 on invoice and bill lists).
