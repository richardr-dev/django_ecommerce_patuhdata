# Sales and invoices

Detailed notes: invoices, returns, exchanges, credit limits, quotes, sales orders, surat jalan, payments. The short rules are in `CLAUDE.md`. When a feature here changes, change its note.

- **Invoices are created and changed only through `apps/tax/sales.py`** (`create_sales_invoice`,
  `update_sales_invoice`). One form (`tax/invoice_form_views.py`) serves new, edit and duplicate;
  never add a second invoice page. Lines may be goods (stock + HPP) or services (revenue only).
  Editing goods returns the old stock, takes the new and swaps the order (the old order is kept,
  cancelled); amounts lock once paid, credited or imported, and are corrected by credit note.
  An invoice remembers where it was sold from (`Invoice.warehouse`, set by `create_sales_invoice(warehouse=)`, shown as
  "Dijual dari"); an edit takes the new goods from that location and keeps only the `rounding` of the new lines
  (`tests/test_invoice_edit.py`). `controls.invoice_open_balance` counts reversal entries for the document they reverse,
  so an edited invoice is not reported twice.
  **Variants on an invoice** (tests `tests/test_invoice_variants.py`, built 2026-11-23): a line may carry `variant` (its
  `product` is the parent); `InvoiceItem.variant` and `OrderItem.variant` keep it, so stock, the warehouse rows, HPP
  (the variant's cost), edit, void and credit-note restock all act on that size. The form's picker lists each active
  variant as its own entry (`product[]` = `v<id>`, `_catalog` / `_item` in `invoice_form_views.py`) and hides a parent
  that has variants; the batch takes a variant SKU or barcode and refuses a parent SKU. A variant sells short only when stok
  minus is on and the person may (`sales._check_stock` treats `_variant_shortages` like product shortages).
- **Draft invoice** (`tax/invoice_drafts.py`, model `InvoiceDraft`, list under the Buat invoice form, POST
  `/books/sales/invoices/draft/`; tests `tests/test_invoice_drafts.py`; built 2026-12-04): "Simpan draft & tambah invoice lain"
  keeps the form's fields as posted (unchecked: no number, stock or journal). `?draft=<id>` reopens it in the same form;
  saving it as an invoice deletes the draft. "Terbitkan" issues the ticked drafts one by one through the form's own
  `invoice_form_views.create_from_post` (→ `create_sales_invoice`), each in its own transaction with the draft deleted in it;
  a refused one stays with its reason in `error`. Never give a draft its own pricing or posting.
  **Banyak invoice** (same URL, `?banyak=1`; `invoice_form_views._multi`, `templates/merchant/invoice_multi.html`, switch
  `_invoice_modes.html`; tests `MultiTests` in `tests/test_invoice_drafts.py`): invoice cards stacked on the invoice page
  (max 50), "+ Tambah invoice", copy and remove per card. Card fields post as `c<k>-<field>`, `card` lists the keys in page
  order; channel, warehouse and "Harga sudah termasuk PPN" are once per page (`invoice_drafts.split_cards` copies them into
  each card). "Simpan semua" runs `create_from_post` per card in one transaction (all or none, idem scope
  `invoice_multi`; the refused card is named and outlined, every card kept). "Simpan sebagai draft" saves each card as an
  `InvoiceDraft` and reopens them at `?banyak=1&draft=1,2`; the draft list's "Buka di Banyak invoice" does the same.
  Cards take products, variants and services at base units (no Satuan, mitra or per-line notes: use Satu invoice).
  **Each card's customer section is the single form's** (user decision 2026-12-07, "mimic the single invoice"; test
  `test_each_card_picks_its_customer_like_the_single_invoice`): search box (nama, perusahaan, no. HP, kode; Enter picks
  the first), "+ Pelanggan baru" (one page dialog `mi-customer-dialog` → `merchant-customer-quick-add`, applied to the
  card that opened it), the chip "Terhubung ke pelanggan X" with Lepas, the fields Nama pembeli / Perusahaan / NPWP /
  No. HP / Alamat tagihan, the credit-limit line, and Penjual (`c<k>-salesperson`, picked from the customer). A typed
  name without picking stays unlinked, exactly as on the single form. Tanggal, Lunas/Tempo, lines (Enter on a line
  adds the next; Enter never submits), and "Detail lainnya" folded (referensi, catatan, diskon, ongkir).
  **Two pages, two names**: "Banyak invoice" (`?banyak=1`, typed cards) and "Impor penjualan dari Excel"
  (`merchant-invoice-batch`, upload / paste, in Buat baru); Banyak invoice opens from the invoice form's switch and the
  invoice list chip (Buat baru lists the invoice form once, pinned). Never call the upload page "banyak invoice".
  **Retur barang card** (`type=return`, "Tambah retur barang" or the card's Penjualan/Retur switch; tests
  `ReturnCardTests`): the customer's invoices with goods left to return come from `merchant-invoice-returnable`
  (`invoice_drafts.returnable`: by customer, number or id); each goods line takes Qty retur (never above what is left)
  and Kondisi (Baik = restock, Rusak = not). It becomes a nota kredit through `create_credit_note` (`create_return`,
  unit price = what the buyer paid per unit after the line discount, `unit_credit`), reason `return`, restocked to the
  page's warehouse; "Uang retur" = take off the bill / customer credit, or refund from a chosen account. Inside "Simpan
  semua" it is in the same all-or-nothing transaction as the sales; drafts and the draft list handle it
  (`issue_fields` dispatches; a return draft opens in Banyak invoice).
  **Autosave** (2026-12-04): the single form (new and duplicate, never edit) posts itself to
  `merchant-invoice-draft-autosave` 3 s after typing stops; the draft keeps the form's idem key (`InvoiceDraft.form_key`),
  the page's URL becomes `?draft=<id>` so a reload reopens it, and the invoice made from that form deletes every draft with
  its key or id (`invoice_drafts.drop_for_form`). An autosave arriving once the idem key is claimed, or for a deleted draft,
  answers 410 and never recreates the draft. The invoice list shows "Banyak invoice" and "Draft invoice (N)".
- **Penjual & komisi, Laporan penjualan rinci** (2026-12-07, user: "match Accurate / SAP"; tests
  `tests/test_salespeople.py` with the worked example). `tax.Salesperson` (name unique per company in any case, code,
  commission %, optional `accounting.Employee`; migration `tax/0028`), `Invoice.salesperson` and `Customer.salesperson`
  (`shops/0043`). `create_sales_invoice(salesperson=)` falls back to the customer's; the invoice form has "Penjual"
  (picking a customer selects theirs), an edit calls `salespeople.assign` (attribution only, allowed after the amounts
  lock, audit `invoice.salesperson_set`); the invoice page and the customer's Ketentuan penjualan show it. Page
  Penjualan › Penjual & komisi `/books/sales/penjual/` (`salesperson_views.merchant_salespeople`, `sales.edit` to
  change): commission = rate × net sales (`faktur`) or × the DPP part of money received in the period (`lunas`,
  `sales_detail.collected`, write-offs excluded); nothing is booked. **Laporan penjualan rinci**
  (`tax/sales_detail.build`, Laporan keuangan › Penjualan rinci & laba kotor `/books/sales/laporan-rinci/`, `?per=
  pelanggan|barang|penjual|bulan`, `?penjual=<id>|-`, CSV, Excel `REPORTS["penjualan-rinci"]`, `.ipo`): invoice lines
  before PPN with the invoice discount spread by value, shipping and rounding out, void and opening invoices out;
  credit notes on their own date (before PPN) as Retur; HPP = `OrderItem.unit_cost` less restocked cost; every grouping
  adds up to the same totals (pinned). Lines without a cost price are counted and warned.
  **Target penjualan** (2026-12-10, `SalesTarget` per salesperson per month (first day), migration `tax/0034`;
  `salespeople.set_targets` (all or nothing, typed amounts read by `forms.typed_amount`, whole rupiah, empty/0 removes,
  audit `salesperson.targets_set`), `targets` / `month_targets`; panel "Target bulanan" on Penjual & komisi
  (`?bulan=YYYY-MM`, POST `action=targets` with `target_<id>`), tests `tests/test_sales_targets.py` with the worked
  example). Measured on net sales (the commission report's `net`, before PPN, after returns); a period carries the full
  target of every month it touches; each row gets `target`, `achieved` %, `short`; a person with a target and no sales
  is listed; CSV has the columns. Books nothing.
- **Invoice form guards** (2026-12-10, user: "sales invoice, search for the flaws and fix"; tests
  `tests/test_invoice_form_guards.py`): numbers are read strictly (`invoice_form_views._number`: 1.250.000 / Rp 89.000 /
  89.000,50; "1e3" or "12abc" refused, the bank reader would make them 13 and 12); dates `_date` read 2026-12-31 or
  31/12/2026 and refuse anything else (before, it silently became today); a date more than 31 days ahead is refused;
  Tempo without a due date takes the customer's terms, else 30 days (`DEFAULT_TERMS_DAYS`; it used to have none and
  never went overdue); a goods line without a price takes mitra price → customer's price list → catalog price, a
  service line needs a typed price (0 allowed); a product with active variants cannot be sold from its parent.
  `sales.check_amounts` (create and edit): no negative discount or ongkir (a negative ongkir was a database error
  page), the invoice discount never above the lines, due date never before the invoice date.
  Second round (2026-12-10, `SecondRoundTests`): a date the person chose must be after `locked_through`
  (`_open_period`; before, the journal moved silently to the first open day), and `update_sales_invoice` refuses to
  rebook amounts or date of an invoice whose own date is in a closed period (credit note instead); an edit left without
  a date keeps the invoice's, an unpaid one left without a due date keeps its due date (else 30 days);
  `_update_from_post` is one transaction (a refused "Diterima di" move saves nothing); a refused line redraws every
  typed line as typed (`_raw_rows`; before, a new invoice came back empty); amounts with cents reach the form as
  33333.33 (`_plain`) and those boxes drop `data-rupiah` (whole rupiah only), so an untouched edit of an imported
  invoice no longer changes its price; a typed 0 price for a mitra stays 0.
- **The invoice is final once issued** (2026-12-11, user: "I wanted the sales invoice to be rigid like most ERP or
  Accounting system"; `tax/invoice_rules.py`, tests `tests/test_invoice_rules.py`). `Store.lock_issued_invoices`
  ("Kunci invoice setelah terbit", migration `shops/0046`: model default off so older tests keep editable invoices,
  switched **on** for every existing company by the migration and for new ones by `provisioning.install`; panel
  "Aturan invoice" on Tampilan invoice, permission `sales.rules` (admin), audit `invoice_rules.lock_on/off`). On:
  `invoice_locks` adds `LOCK_REASON`, so lines and amounts never change after issue, and `update_sales_invoice`
  refuses a change of date, buyer name/company, NPWP, address or linked customer (`refuse_identity_change`); the edit
  form shows them read-only and `_update_from_post` keeps the issued values. Still editable: due date, notes,
  reference, phone, salesperson, courier/resi, the cash sale's "Diterima di". **For every company**: a person's void
  goes through `void_by_person` (reason ≥ 5 letters kept on `Invoice.voided_at/voided_by/void_reason`, migration
  `tax/0037`, audit `invoice.voided` with the reason; the approval payload carries it) and is refused while
  `money_payments` exist (anything but the cash sale's automatic payment and marketplace/import payments): cancel the
  payment first with **Batalkan pembayaran** in the invoice's Riwayat (`void_payment`: reason, entry reversed strict,
  row removed like a voided receipt's allocations, customer credit that paid it restored, invoice reopens; refused for
  a receipt's allocation, a bank-matched or an fx-difference payment; also undoes a write-off; audit
  `invoice.payment_voided`). **Batalkan & terbitkan ulang** (Lainnya menu, dialog `void-dialog` with "Terbitkan
  ulang" ticked): void, then the duplicate form at `?replaces=<id>` with a hidden `replaces`; the new invoice sets the
  old one's `replaced_by` (`link_replacement`, audit `invoice.reissued`) and both pages say so (the import's own
  replacement wording is kept for `import_fingerprint` invoices). Automatic voids (imports, POS, marketplace
  lifecycle) still call `posting.void_invoice` directly. Not done: a typed buyer name still stays unlinked (decision of
  2026-12-07). **Second round** (2026-12-11, "please continue"): every edit logs `invoice.updated` with `changes`
  ("Jatuh tempo: … → … · Catatan: - → …", `invoice_rules.snapshot` / `describe_changes`), shown with any `reason` in
  `_audit_card.html`; **`controls.invoice_numbering`** warns when a number the invoice sequence (`InvoiceSequence`, or
  `DocumentSequence` "POS") gave out has no invoice (void ones count; opening invoices left out); a draft `Invoice`
  is never deleted any more (marked void, number kept); a credit note voided from its page needs a reason
  (`void_credit_note(reason=)`, `CreditNote.voided_at/voided_by/void_reason`, migration `tax/0038`, dialog `cn-void`;
  automatic voids pass none). **Third round** (2026-12-11, "what else is needed, continue"): **back-dating** —
  `Store.invoice_backdate_days` (migration `shops/0047`: 7 for every existing company, `provisioning.install` 7, model
  default empty = no limit) refuses an invoice dated more than N days back unless the person has `sales.backdate`
  (admin, manager, finance), logged `invoice.backdated` (`invoice_rules.check_backdate` in `create_from_post` and on a
  date edit); **a Tempo sale is on a customer account** while the lock is on: `customer_for_credit` links the typed
  name to the one customer of that name (any case), refuses when several share it, else creates one (audit
  `customer.created`, source `invoice_tempo`); cash sales stay unlinked as before (`create_from_post` is atomic, so a
  refused invoice leaves no customer); both set on Tampilan invoice › Aturan invoice (`set_backdate_days`);
  **Jejak audit invoice** (`/books/sales/invoices/jejak-audit/` `merchant-invoice-audit`,
  `salesperson_views.merchant_invoice_audit`, `invoice_rules.audit_rows` / `AUDIT_ACTIONS`, period + jenis filter,
  CSV, print; chip on the invoice list; `reports.view` or `sales.edit`; closed to site-limited people): edits with
  their changes, voids and payment voids with reasons, reissues, back-dates and every override.
  **Fourth round** (2026-12-11, "continue implementing this"): **approval before issue** — approval kind
  `invoice_issue` (migration `accounting/0048`, threshold on Persetujuan): `create_from_post(approved=False)` builds
  the invoice, then `invoice_rules.check_issue_approval` raises `ApprovalNeeded` above the threshold, which rolls the
  whole invoice back (number, stock, journal); the single form then parks the post as an `InvoiceDraft` ("Menunggu
  persetujuan sebelum terbit.") and submits `{"draft_id"}` (`submit_issue`); the approver's yes runs
  `issue_approved` (as the requester, `approved=True`, draft deleted, audit `invoice.created` approved); a rejection
  writes "Ditolak: <note>" on the draft; Banyak invoice and draft "Terbitkan" show the refusal (open it in Satu
  invoice to ask). **Setor PPN closes a masa for invoices** — `refuse_in_settled_masa` (an invoice with PPN whose
  old or new date is in a masa with a live `ppn_settlement`) blocks amount/date edits in `update_sales_invoice` and
  `void_by_person`; correct with a credit note in the running masa or unsettle first. **Customer terms** — Ketentuan
  penjualan logs `customer.terms_updated` with `changes` old → new (`segment_views._terms_snapshot`), shown in Jejak
  audit; a higher credit limit (or "no limit") above the approval kind `credit_limit` threshold is asked
  (`credit_limit.needs_approval` / `submit_raise`, executor `apply_limit`), the other terms save at once; lowering
  never waits. The Persetujuan list links the parked invoice / the customer. **Fifth round** (2026-12-11): draft "Terbitkan" (and so a Banyak invoice saved as drafts) no longer only refuses an invoice above the `invoice_issue` threshold: `invoice_drafts.issue` catches `ApprovalNeeded` and `invoice_rules.ask_for_draft` submits the draft (error `WAITING`, one pending request per draft, pressing again makes none); the void invoice PDF carries a DIBATALKAN watermark and a line with date, reason, replacement and "Tidak berlaku sebagai tagihan".
- **Komisi penjual in the books** (2026-12-10, user said "continue" without choosing, so the defaults: per month
  and salesperson, paid from Kas & bank; `tax/commissions.py`, model `SalesCommission` (migration `tax/0036`), panel
  "Komisi dibukukan" `#komisi` on Penjual & komisi (actions `commission_book` / `commission_pay` / `commission_void` /
  `commission_unpay`, idem scopes `commission_book` / `commission_pay`), permission `sales.commission` (admin, manager,
  finance); accounts **6220 Komisi penjualan (penjual)** and **2175 Utang komisi penjualan**; tests
  `tests/test_commissions.py` with the worked example). A finished month is booked on its last day as
  `("sales_commission", id)` 6220 / 2175 from `salespeople.commission` (strict; one live per salesperson and month;
  every month on the same basis, faktur or lunas, else refused). Paying is `("sales_commission_pay", id)`: Dr 2175,
  Cr the money account, Cr 2150 the PPh 21 bukan pegawai held back when chosen (a `Withholding`, source
  `sales_commission`, through Setor PPh and e-Bupot BP21; a salesperson has no NPWP field yet, so the slip asks for
  it); above the `commission_pay` approval threshold it waits (`payment_pending`, executor `_commission_pay`, reject
  clears it). Void the payment first (refused when matched in bank reconciliation or its PPh deposited), then the
  booking. `controls.commission_tie` compares 2175 with `open_amount`. Not built: an employee's commission in
  Penggajian's PPh 21 (the pay dialog says so; never add it again as a payroll bonus).
- **Batas diskon invoice** (2026-12-10, `tax/discount_limit.py`, `Store.max_invoice_discount_pct` (migration
  `shops/0045`, empty = no limit), panel "Batas diskon invoice" on Daftar harga (`action=discount_limit`), permission
  `sales.discount_override` (admin, manager) to set it and to go above it; tests `tests/test_discount_limit.py` with the
  worked example). Line discounts + invoice discount as a percent of qty x price; `create_from_post` /
  `_update_from_post` call `discount_limit.check` (so the single form, Banyak invoice and drafts), an edit only when it
  raises the discount past the limit and past what the invoice had; going above with say-so logs
  `invoice.discount_override`. The form warns live (`#discount-note`). Imports, marketplace, recurring and POS are not
  checked (POS has `max_discount_pct`).
- **Diterima di and daily entry** (2026-12-10, user: "continue the sales invoice, single and multiple, the client will
  use it the most"; tests `PaidIntoTests` and `test_a_sku_typed_*` in `tests/test_invoice_form_guards.py`): a Lunas
  invoice is paid into the money account chosen ("Diterima di" on the single form, "Uang invoice Lunas diterima di" in
  Banyak invoice's shared settings, `invoice_drafts.SHARED` has `paid_to`; last choice remembered per device
  `pd-paid-to`): `create_sales_invoice(paid_to=)` sets `posting.paid_into` around the issue, so the automatic
  "Lunas saat invoice diterbitkan" payment carries that `bank_account` and `method_for` (cash / transfer / qris);
  marketplace sales ignore it (1300). The edit form moves it (`sales.move_settled_payment`: reverse + post, refused once
  matched in bank reconciliation). Without it the payment still goes to Kas 1100. A line whose text is exactly a SKU
  or barcode is that product on the server (`_by_code`), and Banyak invoice's picker matches SKU/barcode too (it used to
  become a service line without stock or HPP). The single form's lines fit their card (container query `invlines`,
  two rows per line under 820px; Jumlah and × were off-screen at 1280-1440px); Enter in a line never submits (Barang →
  Qty → Harga → next line), picking a product jumps to Qty, an exact SKU/barcode is listed first, and Enter on an empty
  product box picks nothing (it used to add the first catalog item).
- **Layout of the invoice form, product page and Impor pesanan** (2026-12-10, user: "fix the layout or looks"): the invoice
  form is one column (no right rail): totals sit under the lines (`if-foot`, with "Harga sudah termasuk PPN" and the stock /
  discount notes), section 3 "Pembayaran & detail" is a grid of fields (`if-rail` / `if-fields`), and a sticky bar
  (`if-bar`, `#s-total-bar`, static on phones) holds the total and the save buttons. Product page: with variants the
  folded sections below the Varian table span the full width; "Buat varian sekaligus" is a `<details>` closed once rows
  exist, its button secondary; the photo picker is a dashed drop box. Impor pesanan: the marketplace marks are one hue
  (`pick-mark`, frost on primary; never a brand colour per marketplace), two cards per row, and the rare options
  (Tampil di Pesanan, impor historis) are folded in "Pilihan lain" (`imp-more`, open when not on the default).
- **The invoice form takes PPN-inclusive prices and a sales location**: "Harga sudah termasuk PPN"
  (`prices_include_tax=1`) runs `tax/sales.py:from_inclusive`, which backs each price and discount out to before PPN with
  `exclusive_price` and returns the leftover cents as `rounding` (Pembulatan 4950), so the total is what was typed. The
  invoice keeps `Invoice.prices_include_tax`; edit and duplicate show the prices with PPN again
  (`invoice_form_views._typed_with_tax`) and an edit passes `rounding=` / `prices_include_tax=` to `update_sales_invoice`
  (saved unchanged: nothing is rebooked). "Jual dari gudang" (new invoices, shown with two or more active warehouses) passes
  `warehouse=` to `create_sales_invoice`. Lists that show many sizes read their open minus once with
  `catalog.models.with_owed(store, variants)` (2026-12-23), never `stock_shown` / `available_shown` bare in a loop. The invoice list and
  receivables prefetch `payments` and `credit_notes` (`amount_due` reads both); `tests/test_invoice_query_counts.py` pins it.
- **Last price and early-payment terms** (2026-12-10, user: "sales module needs to have all this"; tests
  `tests/test_last_prices.py`, `tests/test_early_pay.py` with the worked example). **Last price**
  (`tax/last_prices.py:for_customer`, JSON `merchant-customer-last-prices`): the invoice form's line hint adds
  "terakhir Rp… (dd/mm)" from the customer's newest non-void, non-opening invoice line per product / size (price per base
  unit); a hint only, never fills the price. **Diskon bayar cepat** (`tax/early_pay.py`, `Customer.early_pay_percent/days`,
  `Invoice.early_pay_percent/days`, migrations `shops/0044`, `tax/0031`): the terms are a promise, nothing is booked at
  issue (`create_sales_invoice(early_pay_percent=, early_pay_days=)`, blank = the customer's, typed 0 = none; printed as
  "2/10 n/30 (diskon 2% bila lunas s.d. <date>)" on the invoice page, PDF and buyer link: `Invoice.early_pay_label`,
  `early_pay_percent_shown`, `early_pay_until`). "Terapkan diskon bayar cepat" on the invoice page (`action=early_pay`, `sales.edit`,
  audit `invoice.early_pay_taken`) makes one credit note "Diskon bayar cepat" (`receipt_import._discount_note`, PPN backed
  out) for the percent of what is still owed, once, up to the deadline. Pages for the terms: invoice form (new and
  duplicate) and the customer's Ketentuan penjualan.
- **Invoice mata uang asing** (2026-12-10, user: "make sure foreign currency runs well from the sales invoice on";
  `tax/foreign_sales.py`, the twin of `accounting/fx.py`; tests `tests/test_foreign_sales.py` with the worked example;
  migrations `tax/0032`, `accounting/0046`). The invoice form (new and duplicate) has Mata uang + Kurs (+ "Ekspor (PPN
  0%)" for a PKP); `create_sales_invoice(currency=, fx_rate=, is_export=)` converts the typed prices, discount and
  ongkir at the rate (`foreign_sales.convert`) and stores everything in the book currency, keeping
  `InvoiceItem.foreign_unit_price`, `Invoice.currency/fx_rate/foreign_total` (= total / rate), so aging, PPN, HPP,
  reports and checks are unchanged. PPN is computed in rupiah on the converted DPP (type the Kurs Pajak KMK for a taxed
  sale); an export has PPN 0, stays out of the faktur keluaran (tax 0) and is listed on SPT Masa PPN as penyerahan
  ekspor (`worksheet["exports"]`, PEB). Receiving: the invoice page asks Jumlah diterima (USD) + Kurs hari ini →
  `record_payment(foreign_amount=, fx_rate=)` settles the same share at the invoice's rate (the last payment clears
  what is left); `InvoicePayment.foreign_amount/fx_rate/fx_difference` (gain > 0), booked in the payment's entry to
  7300 / 8300. Month end: `fx.revalue` restates open foreign invoices with the bills (`FxRevaluation.invoice`, Piutang
  up = gain, reversed the next day); `controls.invoice_open_balance` counts them. Page Piutang & utang valas
  (`merchant-fx`, was "Utang mata uang asing") lists both sides. Buyer documents print the foreign price per line,
  the foreign total and the rate beside the rupiah figures. Refused on a foreign invoice: PPh withheld, the
  multi-invoice receipt, "harga termasuk PPN", rounding, and changing amounts on edit (`invoice_locks`: void and issue
  again). Credit notes, early-pay and write-off work in rupiah at the invoice's figures. Not built: foreign bank
  accounts, fetching rates, Banyak invoice / sheet imports in a foreign currency.
- **Issuing an invoice is one transaction** (2026-12-12, found driving the Shopee import in the browser):
  `issue_invoice_for_order` takes the number inside its own `atomic` block, because the sequence row is locked
  (`select_for_update`) and the page's import runs in autocommit; before, the import swallowed the error and the
  invoices waited for the worker (`InvoiceIssuedOutsideATransactionTests`, a `TransactionTestCase`: Django's
  `TestCase` hides this). A new service that locks rows must open its own transaction.
  **Now enforced for every test** (2026-12-12, `tests/conftest.py`): a `select_for_update` query that runs with no
  atomic block besides TestCase's own raises TransactionManagementError, as in production. It found "Tutup pesanan"
  on a sales order with reserved stock crashing on the page (`sales_orders.close_order` had no transaction;
  `CloseOrderOnThePageTests`). A crawl of every back-office page of three demo companies (1.731 pages, as owner) found
  no error page. The same crawl as each staff role found lists whose rows answered 404: the invoice page, its PDF, print-all,
  CSV and Excel admitted only admin/manager/ops/viewer while the invoice list admits `sales.view` (so finance saving
  an invoice landed on a 404 and could not record its payment); now `channels/views.INVOICE_READ_ROLES` (read) and
  `INVOICE_EDIT_ROLES` (`sales.edit`, actions), order detail adds `sales.view`, customer detail is `customers.view`
  (`tests/test_role_pages.py`). Ringkasan pembelian's bare "Nota debit" link now lands on the bill list. Submitting every
  POST form with junk (letters in amounts, 2026-13-45, 20-digit numbers) found error pages, now messages
  (`tests/test_typed_input.py`): the invoice form's `_date` and `sales_views._date` treat a well-shaped impossible date
  as unreadable; `post_entry` refuses a line of 10^12 or more (`ledger.MAX_LINE`, "Jumlah terlalu besar") so Saldo awal
  and every poster answer with a message; approval thresholds and budget cells refuse 10^14; a refund amount is read by
  `bank.parse_amount` (`RefundError` when unreadable); "Termin" on Tambah mitra reads "45 hari"; the trial-balance upload
  catches its date error. Left as is: text in a pick-list or hidden id field (a browser cannot send it). Junk in the
  **address** (`?start=2026-13-45`, `?year=99999999999999999999`, `?invoice=abc`; `AddressJunkTests`) opens the page with
  the default: `apps.shops.dates.parse_date` is Django's that returns None for an impossible day (import it instead
  of `django.utils.dateparse.parse_date`), a year outside 2000-2100 is unreadable, segment day filters are capped,
  and an id that is no UUID/number is 404 or ignored.
- **A cancelled order gets no invoice** (2026-12-12): `tax.services.NOT_INVOICED` (cancelled, payment_failed,
  returned); `issue_invoice_for_order` refuses them, the invoice list's "Belum diterbitkan" tab and "Terbitkan
  semua" leave them out, and the row shows "Pesanan dibatalkan" without a Terbitkan button (a cancelled Shopee
  order sat there and one press would have booked it as a sale). `CancelledOrderGetsNoInvoiceTests`.
- **The company address on buyer documents** is `TaxProfile.address` (the same field as "Alamat NPWP" on the tax
  page), set on **Tampilan invoice**, which lives in Pengaturan so every package (Starter too) reaches it; permission
  `invoice.style`. An invoice snapshots it as `seller_address`; templates print `invoice.seller_address_shown` (the
  snapshot, else today's address, so an invoice issued before the address was filled still shows it). The invoice
  page warns "Alamat perusahaan belum diisi" with a link. Tests `tests/test_seller_address.py`.
- **Buyer details on the invoice** (`tests/test_invoice_buyer_details.py`): templates print `invoice.buyer_address_shown`
  (comma parts containing `*` dropped, Shopee's trailing "ID" dropped; nothing left → the order's district/city/province,
  else the marketplace buyer's city/province; `buyer_address_masked` adds "Alamat lengkap disembunyikan marketplace")
  and `invoice.order_number` (`Order.order_number_shown`: `external_order_id` without a "~dibersihkan" tag, else the
  `ChannelOrder` number) as "No. pesanan" on the page, PDF, print, buyer link and list. The invoice page labels Alamat /
  No. HP / NPWP (`dp-buyer`) and says "Belum diisi" with an edit link when there is no address.
- **Every document a buyer sees takes its logo, accent colour and footer from `tax/branding.py`**
  (invoice logo from Tampilan invoice, else the shop logo, else the initial): invoice screen, print,
  PDF, buyer link, surat tagihan, surat jalan, quote, credit note. A new buyer-facing document must
  load `branding` and use `{% brand store obj as b %}`, never `merchant_store.logo` directly. PDFs
  embed the logo (`b.data_uri`); web pages use `b.logo_url`. Logos are PNG/JPG/WebP, verified with
  Pillow, max 2 MB and 4000 px (no SVG).
- **Tukar barang on an invoice** (`tax/exchanges.py:exchange_line`, `InvoiceExchange`, button and dialog on the invoice page,
  `tax/exchange_views.py`, route `merchant-invoice-exchange`, permission `sales.edit`, idem scope `invoice_exchange`;
  tests `tests/test_invoice_exchange.py`; built 2026-11-26). Works with sizes kept as separate SKUs (any SKU, variant SKU
  or barcode as the replacement). The original invoice is never edited or struck through. One transaction: a credit note
  takes the line back at what the buyer paid (restocked when "Baik", a damaged unit stays in HPP), a replacement invoice
  sells the new item through `create_sales_invoice` (same buyer, channel, mitra, location; price defaults to the
  original's, typed price otherwise), and customer credit left by the note pays it (`apply_credit`). Same price: nothing
  new to collect; dearer: the difference stays open on the replacement; cheaper: customer credit. The original shows
  "↳ Ditukar … dengan SKU · INV · nota kredit" under the line, a "Riwayat dokumen" block, status "Ditukar" / "Sebagian
  ditukar" and a grey DITUKAR stamp (screen, PDF, buyer link); the replacement shows "Pengganti dari …". Not for lines
  sold per dus (unit_factor > 1) or opening invoices. The old return-request exchange (variants only) is unchanged.
- **Where a return starts** (2026-11-30, `tests/test_return_entry.py`): the invoice page's "Retur barang" button (dialog,
  `templates/merchant/_return_form.html`, shared with the order page's "Catat retur"), the "Catat retur" button on Retur &
  penukaran (`merchant-return-start`, `/books/returns/catat/?q=`: finds the invoice by number, or by marketplace order
  number, and opens its dialog with `?retur=1`), and Buat baru › Retur barang. All post to `merchant-return-create`
  (`next=` brings a refusal back to the page it came from). Permission `returns.manage` (admin, manager, ops).
  **"Barang sudah saya terima"** (ticked by default for Retur & refund; 2026-12-01, `tests/test_return_received.py`):
  the goods are already in hand, so `tax/returns.record_received_return` records and settles in one transaction
  (status `inspected` with the chosen condition → `settle_refund`: credit note, restock when Layak jual, refund
  method credit / transfer from a bank / dipotong pencairan for marketplace orders); a refusal leaves no request
  behind; audit `return.settled_at_once`. Retur & penukaran has one "Retur / tukar" button (2026-12-01): its dialog searches invoices live
  (`merchant-return-lookup`, `/books/returns/cari/`: number, buyer, phone, marketplace order no.; the latest while empty)
  and a result opens that invoice's Retur / tukar dialog on the kind chosen. A finished return's page opens with a
  "Retur selesai" summary (credit note, stock, where the buyer's money went). `posting.status_for` keeps an invoice paid
  through the shop gateway or a marketplace (succeeded `PaymentTransaction`, no InvoicePayment) paid, so a return
  never reopens it (`tests/test_return_received.py`). An open return request (requested / approved / item_received) has a "Barang sudah di
  tangan?" card that settles it at once without photo or approval (`returns.settle_received`, action `settle_now`).
  The list's tabs are Semua / Perlu diproses / Selesai / Ditolak (`RETURN_TABS`; a single status key still filters).
  The invoice's return form offers only units not yet credited (`returns.units_left`). A third condition "Untuk promosi" (`ReturnRequest`
  condition `promo`, return_refund only, user decision 2026-12-01; migration `orders/0055`): the buyer gets the credit
  note as usual, the goods stay off the shelf, and `returns.post_promo` moves their sold cost from HPP 5100 to 6250 Sampel
  & promosi barang as `("credit_note_promo", note id)` (strict, same transaction; backlog poster; voiding the note
  reverses it). **Several items in one return** (2026-12-01): the return form is a checklist (`pick` = order line
  id, `qty_<id>`; old `order_item` + `quantity` still accepted) with a photo per line; with "Barang sudah saya terima"
  `returns.record_received_returns` makes one ReturnRequest per item and **one** credit note for the parcel (one condition
  for all); unticked, one request per item. `returns.units_returned` gives a return's own units on a shared note. The
  invoice list rows have a "Retur / tukar" icon (`?retur=1`). After a return, each invoice line shows "↳ Diretur n · nota kredit · Retur #"
  (credit-note items outside exchanges), and the invoice and credit note journal cards include the `credit_note_promo`
  entry; the credit note page lists its returns and has "Kirim lewat WhatsApp" (`sales_views._credit_note_text`). The photo is optional there (the seller inspected the goods); unticked it
  is the old five-step request. Credit and restock match the invoice line of the same size
  (`returns._invoice_items`), never another size of the product.
  **A return credits what the buyer paid** (2026-12-14, `tests/test_return_invoice_discount.py` with the worked
  example): `credit_notes.line_net(item)` = line total after its own discount less its share of the invoice discount
  (by value, half up, the last line takes the rest, so lines add up to subtotal − discount); `paid_per_unit` is it per
  unit rounded down. The invoice page's return, Banyak invoice's return card (`invoice_drafts.unit_credit`), marketplace
  partial returns and the credit-note form's starting price (`creditable` `paid_whole`) use it; the last units of a
  line take exactly `line_net − credited` (within Rp1 a unit). Before, the invoice discount was credited back too.
  The exchange keeps pricing the replacement at the original's line price (no invoice discount on either side).
  **Goods that come back join the average at their own cost** (2026-12-14, same test file): `orders/stock.follow_cost(
  product, variant, change, unit_cost)` recomputes the cost price as the average of what is held after units came
  back (+) or left (−) at a cost other than today's. Called by credit-note restock and its void, the exchange's
  original back, a voided/edited sale (`inventory.return_order_inventory` → `_back_at_sold_cost`, now atomic),
  surat jalan cancel / return / return void, and the debit note and its void. Before, a cost change between the sale
  and its return left Persediaan and units × cost apart (`inventory`, `inventory_by_item` warned). A new path that
  puts sold or bought units back at their old cost must call it. **A receipt covering stok minus** moves units x (receipt − provisional
  cost) from Persediaan to HPP (`stock_revalue`); `inventory_reports.value_by_item` (`_deficit_corrections`) and the
  Kartu stok (a value-only row on the `deficit_cover` movement) now count it, so the item card equals the shelf
  (`test_a_receipt_covering_stok_minus_*`).
- **Where an exchange starts** (2026-11-30, `tests/test_exchange_flow.py`): Retur & penukaran has "Tukar barang" next to
  "Catat retur" (one dialog with a Retur / Tukar choice; `merchant-return-start?jenis=tukar` opens the invoice with
  `?tukar=1`, which auto-opens its swap dialog), and Buat baru › Tukar barang. The swap dialog offers, per line, the
  other sizes of the same product grouped by varian with their stock (`exchanges._same_product_choices`), or any SKU
  typed. A replacement size may go into stok minus under the sale rule: the invoice swap through
  `create_sales_invoice(actor=)`, the return-request exchange through `returns._send_replacement` (what the shelf has
  leaves, the rest is `sell_variant_short` on the order line); without the switch it is refused with where to turn
  it on.
- **Retur & penukaran is one page** (2026-11-30): `merchant_returns` lists return requests and invoice exchanges
  (`InvoiceExchange`, "Tukar barang") together, newest first; an exchange row links its invoice, counts as "Selesai", and the
  type filter has "Tukar barang (invoice)" (`SWAP_TYPE`). The invoice band uses the company colour, so its text is white
  (CSS `.dp-paper-head[style*="background"]`).
- **A return needs a photo before it is approved** (buyer uploads it with the request; a seller can add
  it on the return page). An exchange can only ask for a size that is in stock now. Photos are
  verified with Pillow (PNG/JPG/WebP, max 5 MB). Seller-recorded returns start as `requested`.
- **Bayar online di link invoice** (2026-12-21, user: "continue the development of the business" after comparing
  with Paper.id; `tax/online_pay.py`, model `InvoicePayLink` (migration `tax/0039`, which also adds
  `InvoicePayment.METHOD_ONLINE` "Pembayaran online"), switch `StorePaymentSettings.invoice_online_pay` (Pengaturan ›
  Pembayaran, under the company's own gateway); tests `tests/test_online_invoice_pay.py` with the worked example).
  The buyer link `/i/<token>/` shows "Bayar Rp… sekarang" when the company's **own** DOKU account is ready and the
  switch is on (never the platform's account: the money must never pass through Patuhdata, Bank Indonesia rules);
  POST `/i/<token>/bayar/` (`invoice-public-pay`) opens a DOKU hosted checkout for what is due (whole rupiah up;
  a pending link for the same amount is reused; reference `PI…` = DOKU's invoice number) and returns to
  `?bayar=1`, which asks DOKU's status API (`refresh`) in case the notification is late. DOKU's signed notification
  on the company's keyed webhook (`integrations.views.doku_webhook`, branch for `online_pay.PREFIX`) →
  `handle_doku` (PaymentEvent per request id) → `settle`: amount must equal the link's; one `receive_payment`
  receipt, method online, into the "Saldo DOKU" e-wallet money account (made when missing), allocated up to what
  is still owed, the rest customer credit; audit `invoice.paid_online`. The share and reminder texts say "bayar
  online" (`sharing._how`). **Xendit too** (2026-12-21, `XenditPayTests`): with the company's own Xendit account
  `start` makes a payment session (`XenditPaymentProvider.create_session`, Idempotency-Key = the reference,
  `link.payload["session_id"]`); the keyed Xendit webhook sends `PI…` references to `handle_xendit` (callback token
  checked, same session, IDR, amount; `payment_session.expired` marks the link expired) into "Saldo Xendit"; no
  status lookup for Xendit. The invoice page's Riwayat lists unpaid attempts ("Pembeli membuka bayar online").
  Not built: the gateway's fee booked automatically (book it from Kas & bank or the statement). Never run against
  a DOKU or Xendit sandbox yet.
- **Foto column on invoices** (2026-11-30): the invoice form's "Kolom" menu has "Foto produk" (on by default; choice per
  device in `localStorage` `pd-invoice-columns-v2`), the line shows the picked product's or varian's photo; the invoice
  page has the same optional column (`InvoiceItem.photo_url`: varian photo, else the product's first). The form's
  "Stok tidak cukup … akan ditolak" note is shown only when the person may not sell short (`allow_minus` =
  `deficits.may_sell_short`). The product page no longer shows SEO: `seo_description` is excluded from `ProductForm`
  (saved text kept). **No slug anywhere on the product side** (2026-12-06, user decision): `slug` is excluded from
  `ProductForm` (a new product gets one from its name in `clean`, `_new_slug`; an edit keeps it; a posted slug is
  ignored) and from `CategoryForm` (made from the path). **Easy entry** (`tests/test_product_entry.py`): section 1 holds
  Nama, SKU (help: same as the marketplace SKU), Kategori ("Tanpa kategori"), Deskripsi; Dimensi & atribut and Detail
  marketplace (+ Waktu produksi) are folded `<details class="pf-fold">`, opened by themselves when they hold data or an
  error (`details_open` / `marketplace_open`); "Gudang awal" is hidden with one warehouse and preselects the first
  otherwise; digital file/link show only when "Produk digital" is ticked; "Produk unggulan" only with the storefront on.
  "Simpan & tambah produk lain" (`then=lagi`, new products) reopens a blank page keeping category and warehouse. SKU
  stays typed by the person, never generated (same rule as the varian SKU).
- **Invoice product picker with photos** (`invoice_form.html`, `#pp-menu`): our own dropdown instead of a datalist (a
  datalist cannot show pictures): photo, name, SKU, stock and price per entry, ↑ ↓ Enter, Esc; `_catalog` sends `img`
  (a size: its varian's photo, else the product's first photo).
- **Jatuh tempo** (`tax/posting.py:status_for`, `mark_overdue`): an invoice with an unpaid balance past its due date is
  `overdue` whether part paid or not; a payment keeps it overdue until paid in full, and moving the due date later puts it
  back to open or part paid. `run_books` sweeps every store daily (before reminders); the invoice list sweeps its store.
- **Batas kredit** (`tax/credit_limit.py`, `Customer.credit_limit`: empty no limit, 0 cash only; tests `tests/test_credit_limit.py`):
  `create_sales_invoice` / `update_sales_invoice(credit_check=True)` refuse a credit sale that takes the customer's open
  balance past the limit (`CreditLimitExceeded`). Only the invoice form passes it; kasir, imports, recurring and delivery
  invoicing never do. Permission `sales.credit` (admin, manager, finance) sets the limit on the customer page and may tick
  "Setujui melewati batas kredit" on the form, logged as `invoice.credit_limit_override`. The form's customer picker gets
  `credit_limit`/`credit_owed` and warns before saving; the server decides.
  **Tahan kredit** (`ReminderPolicy.credit_hold_days`, empty off; dialog on Piutang pelanggan, `merchant-credit-hold-policy`,
  permission `sales.credit`; tests `tests/test_credit_hold.py`): a customer with an open invoice more than N days past due
  gets no new credit invoice (`CreditHold`, raised by the same `credit_limit.check`), whatever the limit; cash sales and
  automatic flows are never held. The same "Setujui" tick overrides it, logged as `invoice.credit_hold_override`; the
  picker sends `credit_hold`, the customer page shows the pill, `held_customers(store)` lists who is held.
- **Laporan rekening pelanggan** (`tax/customer_statement.py:build`, `/books/customers/<id>/rekening/`, branded print page
  `tax/customer_statement.html`; tests `tests/test_customer_statement.py`): opening balance, invoices, payments, write-offs and
  credit notes (applied part) with a running balance, closing balance; void invoices left out; an invoice paid through a
  gateway or marketplace gets a "Lunas lewat" line. The closing balance equals `credit_limit.owed` (pinned). Unused customer
  credit is shown beside it, not netted. The open-item surat tagihan on Piutang pelanggan stays as it is.
- **Tukar faktur** (2026-12-29; `tax/handovers.py`, `tax/handover_views.py`, models `InvoiceHandover`, `InvoiceHandoverLine`,
  `/books/sales/tukar-faktur/`, numbers `TF/2026/000001`; tests `tests/test_handovers.py`): several unpaid invoices of one customer on
  one tanda terima with the day they promise to pay. **It books nothing** and moves no due date; reminders, aging, credit hold and
  Proyeksi kas do not read it. Settled or not is read from the invoices, never stored. An invoice is on one paper in force at a
  time (checked under a lock); void the paper to use it on another. The promised day may be empty (printed before the visit, a
  blank line on the paper) and filled in later; a new day keeps the old one in the audit trail. Piutang pelanggan lists broken
  promises and those of the next 7 days. Foreign-currency invoices are left out. Edit `sales.edit`, see `sales.view` or `books.view`.
- **Lepas ke kredit pelanggan** (`tax/receipts.py:release_to_credit`, button on the receipt page; tests
  `tests/test_receipt_release.py`): money put on the wrong invoices stays in the bank; each payment entry is reversed, the
  invoices reopen, and the receipt's `receipt_deposit` entry is booked again for the larger deposit with a `CustomerCredit`
  row. Refused for a voided receipt, one matched in bank reconciliation, or one with PPh withheld (void and re-record it).
- **Writing off a bad invoice** (`tax/writeoff.py:write_off_invoice`, button "Hapus piutang" on the invoice): the unpaid
  balance is an `InvoicePayment` of method `writeoff` (never money; `record_payment` refuses that method), so status, aging and
  voiding keep working. It debits Cadangan kerugian piutang 1255 as far as it holds a balance, the rest Beban piutang tak
  tertagih 6970, and credits Piutang usaha. Above the store's threshold it is an approval of kind `invoice_writeoff`. PPN on
  the written-off sale is not recovered. Control `invoice_open_balance` names each invoice whose Piutang in the books differs
  from its open balance (the `receivable` control only compares totals).
- **Harga grosir (quantity prices)** (`catalog.WholesalePrice`; `orders/wholesale.py`: `form_tiers`, `quantity_prices`;
  2026-12-27): a goods line whose price was not typed pays the lower of its normal price (customer list or catalog)
  and the tier its quantity reaches. All sizes of one product on the document are counted together, a dus counts its
  pieces, and a size with its own price drops by the same percentage. A mitra price and a typed price never change,
  but their units still count. Used by the invoice, quote, sales order and recurring forms, the invoice Excel (empty
  price) and the cashier. The server prices again; the script on screen only shows it. Marketplace orders keep the
  marketplace's price. Tests: `tests/test_quantity_prices.py`.
- **Price lists and payment terms** (`catalog.PriceList`/`PriceListItem`, `Customer.price_list`,
  `Customer.payment_terms_days`; service `tax/pricing.py`; pages Penjualan › Daftar harga): a customer's list prices
  the invoice form's lines in the browser (`_catalog` sends `lists` per product, `price_lists` the discounts; the
  mitra price list still wins when "Jual ke mitra" is chosen) and a credit invoice posted without a due date takes
  the customer's terms on the server (`due_date_for`). A product without a row sells at retail less the list's
  discount. **Quotes, recurring invoices and sales orders follow it too** (2026-12-10, `tests/test_doc_price_lists.py`):
  `sales_views._goods_items` gives each item `lists` (a size's own row before its product's), customer options carry
  `data-list`, and `merchant/_doc_pricing_js.html` (`pdDocPricing`) fills a picked line at the list price (else retail
  less the discount, half up in whole rupiah like `list_price`) and re-prices filled lines when the customer changes;
  a price typed by hand is kept. A blank price is still priced on the server by `_goods_lines(customer=)`.
- **Sending documents** (`tax/sharing.py`, `tax/share_views.py`): invoices and quotes have a buyer link
  (`/i/<token>/`, `/q/<token>/`, both in `ALWAYS_OPEN`), a WhatsApp link, email, and, when the store connected its
  own WhatsApp account (`StoreWhatsAppSettings.ready`), a direct send (kinds `invoice`, `invoice_reminder`,
  `quote` in `integrations/whatsapp.KINDS`). The buyer answers a quote on its link (accept/decline → status,
  `responded_at`, `response_note`) and presses "Saya sudah transfer" on an invoice (`transfer_claimed_at`,
  Beranda row "konfirmasi transfer dari pembeli"). **Automatic reminders** (`tax/reminders.py`, `ReminderPolicy`
  per store from Piutang pelanggan › Pengingat otomatis, `ReminderLog` one row per invoice/step/channel): run by
  `run_books`; email to the customer's address, WhatsApp through the store's account; never twice.
- **Email** (2026-12-28, `tax/mailing.py`, `templates/emails/document.html` and `.txt`, `tests/test_document_email.py`): one
  layout for the invoice, the reminder (by hand and automatic) and the quote. The invoice PDF is attached (the same sheet); a
  quote has only its link. It leaves from `DEFAULT_FROM_EMAIL` under the seller's name; replies go to `Store.support_email`,
  else to the person who sends. The window `merchant/_email_dialog.html` opens from Kirim, or by itself after "Simpan & kirim
  email" (`?kirim=1`). At most five addresses, one send per window (`idem`), draft and void refused, a failing mail service
  becomes one sentence and the invoice is not marked sent. The history keeps the address masked.
- **Proforma** (`merchant-quote-proforma`, `tax/proforma.html`): printed from a quote, numbered `PRO-<quote>`,
  says it is neither a faktur pajak nor a receipt, shows the bank accounts. Books nothing. Surat jalan prints from
  an invoice (`merchant-delivery-note`); a goods-issue document of its own is still missing (architecture item 2).
- **Tautan pesan** (2026-12-27; `tax/order_link.py`, `order_link_views.py`, public `/p/<token>/`, `tax/order_link*.html`;
  `Customer.order_token` `shops/0056`, `SalesOrder.via_link` and status `new` `tax/0041`; `tests/test_order_link.py`): a
  wholesale customer (reseller, shop) orders on their own secret page. Card "Tautan pesan" on the customer's page makes,
  replaces and closes the link (`sales.edit`, and the plan must include sales orders). Resellers **buy** the goods: prices
  are the customer's price list or retail, and harga grosir; mitra prices and consignment are not used. The page says
  Tersedia / Menunggu stok, never a count. Choose → check → send; all prices are worked out on the server and `seen` (the
  total shown) must still be right. The order arrives as "Menunggu diterima": books nothing, holds no stock, cannot be
  delivered. "Terima pesanan" (`accept_order`) makes it an ordinary open order and holds what the shelf has, the rest is
  backorder; "Tolak" cancels it. More than the stock may be ordered. At most 5 waiting orders per customer. Beranda
  lists waiting orders. No message is sent to the company or the customer yet.
- **Daftar ambil barang** (`orders/picking.py`, `picking_views.py`, `/books/orders/ambil-barang/`): one A4 sheet per
  warehouse with what to fetch, added up per product and size, the order numbers behind each figure and a box to tick.
  Opened from Pesanan (the whole tab "Perlu dikemas", or the ticked orders) and from Pesanan penjualan (`?so=<id>` /
  `?so=semua`: what is still to be delivered). It only reads: stock moves at packing or on the surat jalan. The warehouse
  follows the allocation, the reservation, or for a size the same location order as `variant_stock.apply`. Units sold
  short are a separate list; goods without a stock record too. Marketplace orders only when asked. No buyer data.
- **Sales order → surat jalan → invoice** (`tax/sales_orders.py`, `SalesOrder`/`Delivery`; pages Penjualan › Pesanan
  penjualan and Surat jalan): an order books nothing (goods only; services are invoiced directly) and **reserves** the
  free stock it promised (`reserve`, `SalesOrderReservation`, 2026-11-23, `tests/test_sales_order_reservation.py`): a
  product on its warehouse levels in priority order, a variant store-wide, each a `reserve` movement with source
  `sales_order`; short stock holds what there is and "Cadangkan stok" tops it up. A delivery releases its units before
  `stock_out`; closing releases the rest; cancelling a delivery holds the units again. The reorder forecast subtracts held
  units once (as reserved, not again as backorder). A delivery takes the units off the shelf (`stock_out`, movement kind `issue`) and posts
  1410 Barang terkirim belum ditagih / Persediaan at the product's cost. An invoice made from deliveries
  (`invoice_deliveries` → `create_sales_invoice(delivered_costs=…)`, `Invoice.from_deliveries`) books the sale and HPP
  against **1410**, takes no stock, locks its amounts, and when voided only releases its deliveries (the goods
  stay with the buyer). Cancelling a delivery needs it uninvoiced; it returns the stock and reverses the entry.
  Partial deliveries leave a backorder (`backorder()`), "Tutup pesanan" drops it. `controls.delivered_tie`
  checks 1410 against uninvoiced deliveries. A quote becomes an order with "Jadikan pesanan penjualan".
  Variants and locations (2026-11-23, `tests/test_sales_order_variants.py`): an order line may be a variant
  (`SalesOrderLine.variant`, form value `v<id>` from `sales_views._goods_items` / `_goods_lines`, shared with the quote form;
  parents with variants not offered);
  its surat jalan takes that variant's units at its cost (`DeliveryLine.variant`), and the invoice keys HPP by product and
  variant (`delivered_costs` accepts `(product_id, variant_id)`). "Kirim dari gudang" (`create_delivery(warehouse=)`,
  `Delivery.warehouse`, shown with two or more warehouses) ships from that location only; cancelling returns the units
  there. A quote line keeps its variant too (`QuoteItem.variant`, `pick_id` for the editor), so quote → invoice and
  quote → order → surat jalan → invoice carry the size. Recurring invoices stay product only (no variant field). Not
  built: picking which warehouse an order reserves in (it takes priority order; the delivery may ship from elsewhere).
  **Retur surat jalan** (2026-12-10, user: "what still missing please implement"; `sales_orders.return_delivery` /
  `void_delivery_return`, models `DeliveryReturn` / `DeliveryReturnLine`, `DeliveryLine.returned_quantity` /
  `kept_quantity` (migration `tax/0033`); "Retur barang" dialog and "Retur surat jalan" list on the surat jalan page,
  actions `return` / `void_return`, `sales.edit`, idem scope `delivery_return`, audit `delivery.returned` /
  `delivery.return_voided`; `/books/sales/deliveries/retur/<id>/` opens its surat jalan; tests
  `tests/test_delivery_returns.py` with the worked example). Only before the surat jalan is invoiced (after: credit note
  on the invoice). Numbered `RSJ/<year>/<n>`; date not before the surat jalan nor in the future (strict posting). Good
  units go back on the shelf at the delivery's cost and warehouse (movement `return`, source `delivery_return`) and post
  `("delivery_return", id)` 1400 / 1410; damaged ones stay out (`return_kept` movement) and post 6965 / 1410. The order
  line's `delivered_quantity` drops, so the order waits for them again (reserved again; "Tutup pesanan" if the buyer no
  longer wants them). `invoice_deliveries`, `release_invoice` and `delivered_not_invoiced` use `kept_quantity`; a fully
  returned surat jalan bills nothing and is left out of the invoice. Cancelling a surat jalan is refused while it has a
  live return. Void needs a reason, takes good units off the shelf again (releasing the order's hold first), reverses
  the entry; refused once invoiced or when the units were sent again.
  **Detail pages with real data**: the URL smoke test only reaches 404s for detail routes. On 2026-11-23 a diagnostic
  sweep (a pytest plugin that opened 48 detail/print/PDF routes for the documents every test had made, as owner,
  accountant and warehouse) found the surat jalan page broken (`entries_for` called wrongly, journal never shown) and
  `?store=<text>` raising a 500 in `_staff_store`; both fixed and pinned in `tests/test_detail_pages.py` /
  `test_sales_order_variants.py`. Add a page-level test with a real document whenever you add a detail page.

## Invoice screens tidied (2026-12-27)

- The form's section 3 shows payment, dates, channel, mitra, reference and note. Foreign currency, warehouse, courier and
  tracking number are under "Pilihan lain", which opens by itself when one is filled. Diskon bayar cepat shows only for Tempo.
- The list shows Total and Sisa tagihan ("dibayar" and "nota kredit" under the total explain the difference). On a phone each invoice is a card
  (`.inv-list` in `merchant-shell.css`).
