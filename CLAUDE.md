# Patuhdata back office (formerly Lakuin)

Accounting backbone for Indonesian commerce and SMEs: sales from every channel (own store,
Shopee, Tokopedia/TikTok Shop, Lazada, mitra konsinyasi), inventory, invoicing, purchasing, a
double-entry ledger, and Indonesian tax. Django 5.2, server-rendered templates, htmx, Tailwind
play CDN plus `static/css/merchant-shell.css`.


Make sure this is SAP Grade, MYOB Accounting with Modern UI/UX with the **Glacier** (ice blue and white) theme.
Glacier tokens (from `logo/glacier-disc/colors.css`): primary `#0b6fb8`, hover `#095f9e`, deep ink `#012441`, ice `#bfe8fb`, frost `#eaf7fe`, muted `#5b7186`, line `#d6e6f0`. Logo and icons: `logo/glacier-disc/` (copied to `static/img/brand/`). The hex values below written as sapphire `#0066FF` etc. are now these glacier values (tokens live in `merchant-shell.css` `--ds-*`).

All user-facing text is Indonesian. Code, comments and tests are English.

## Commands

```
.venv/bin/pytest -q                      # tests use db.sqlite3 settings from .env
.venv/bin/ruff check <files>             # run --fix only on files you wrote or changed
.venv/bin/python manage.py makemigrations --check --dry-run
.venv/bin/python manage.py run_books     # daily worker: ledger backlog + recurring invoices + depreciation
.venv/bin/python manage.py post_ledger   # only the ledger backlog
.venv/bin/python manage.py run_recurring # only due recurring invoices
.venv/bin/python manage.py stock_audit   # stock vs movements; --fix
```

The full suite passes (2763 tests, 2026-12-24; `.venv/bin/pytest -q -n 8` runs it in about 5 minutes with
pytest-xdist installed in the venv, single-threaded it takes hours); the four files that used to fail (`test_digital_products`,
`test_segments`, `test_smoke_urls`, `test_stock_editing`) are green.

## Architecture rules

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
- **Variant stock per warehouse** (`orders/variant_stock.py`, model `catalog.VariantStock`, `InventoryMovement.warehouse`;
  tests `tests/test_variant_warehouse.py`; built 2026-11-22). `ProductVariant.stock` / `reserved` stay the store-wide
  total and reservation that every screen and the storefront read; `VariantStock` rows say where the units are and always
  add up to `stock`. Only `record_movement` changes them (`variant_stock.apply`): units added go to the named warehouse
  (else the first active one), units taken leave the named warehouse (refused if short) or the warehouses in priority order,
  one movement per location touched, each with its `warehouse`. `stock_in`/`stock_out`/`receive_goods(warehouse=)`,
  `transfer_stock(variant=)`, `deduct_invoice_stock(warehouse=)` (commits the variant line at that location at once) and
  Penyesuaian stok act per location; a returned order line goes back to the warehouses its commit movements name. Variants
  stocked before this have no rows: `heal` puts unlocated units in the first warehouse before the first change, so no data
  migration. Kelola stok shows one variant row per location and has "Pindah gudang" (product or variant, `stock.send`, no
  journal). `controls.stock_movements` warns when rows do not add up (`variant_stock.drift`). Never write `variant.stock`
  without `record_movement`. Stok opname (`StockCountLine.variant`, one line per variant row in the warehouse counted) and
  stock requests (`StockRequestLine.variant`, sent from the source's row, received into the target's) handle variants too
  (2026-11-23, `tests/test_count_request_variants.py`); an approved count moves stock at the warehouse counted only.
  `deduct_invoice_stock` rolls its own savepoint back when anything is short (its one caller refuses the invoice).
- **Standard inventory flow: every quantity comes from a document, and every document moves Persediaan with it**
  (receipt/bill/Beli tunai → Persediaan; invoice/surat jalan/POS → HPP; transfer and stock request → no entry; stok
  opname → 6960; **Penyesuaian stok** for everything else). Penyesuaian stok (`accounting/stock_adjustments.py`,
  `StockAdjustment`/`StockAdjustmentLine`, pages Persediaan › Penyesuaian stok at `/books/accounting/penyesuaian-stok/`,
  `views_stock_adjust.py`; permissions `stock.adjust`, `stock.adjust_void`; tests `tests/test_stock_adjustments.py` with
  the worked example) is numbered `PS/<year>/0001`, has one reason per document and each reason one direction and
  account (`REASONS`): rusak 6965, hilang 6960, sampel 6250, diambil pemilik 3200, ditemukan 6960, stok lama belum
  tercatat 3100, koreksi 6960 (both ways). Units leaving are valued at the moving average; units added at the typed cost,
  which joins the average. No cost price is refused. Posting is `("stock_adjustment", id)`, strict, in the same
  transaction as the `adjust` movements (source `stock_adjustment`); above the threshold it is an approval of kind
  `stock_adjustment`. Void puts the stock back and reverses the entry (refused if the units already left again).
  **Before the books start** (`books_started`: no journal entry yet) Kelola stok, the product form, variant rows, Lokasi
  stok and the CSV import set quantities with a movement only (source `setup` / `product_import`), and Saldo awal books
  the stock (`inventory.opening_stock`: shelf value less what Persediaan already holds, so nothing is booked twice).
  **Afterwards** each of them goes through `set_quantity` / `book_moved` and makes a Penyesuaian (Kelola stok asks the
  reason; first stock of a product is "stok lama belum tercatat", a later change "koreksi"). `controls.stock_changes_booked`
  warns about any `adjust`/`opname` movement without a document after the first entry, and any penyesuaian whose
  Persediaan line differs from its value. New code that changes a quantity must use one of these documents.
- **Services hold the logic, views stay thin.** A view parses the form, calls one service
  function, and turns its domain error (`BankError`, `CreditNoteError`, `ReceiptError`…) into a
  message. Services raise; they never swallow.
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
- **Buat banyak invoice** (`tax/invoice_batch.py`, page `/books/sales/invoices/banyak/`, `tax/batch_views.py`,
  `templates/merchant/invoice_batch.html`; tests `tests/test_invoice_batch.py`; built 2026-11-22). Not a second invoice
  form: it has no pricing or posting of its own. Two ways in: paste from Excel (`No. ref; pelanggan; tanggal; jatuh tempo;
  SKU atau jasa; jumlah; harga; diskon; telepon; alamat; saluran; ongkir ditagih; ongkir dibayar`; "ongkir ditagih" is
  the invoice's `shipping` (4200, outside PPN; Accurate's expense rows fill it), "ongkir dibayar" is the courier cost the
  company paid: one `Expense` 6700 per invoice from the "Ongkir dibayar dari" account (approval as any expense);
  **Settlement by channel** (2026-12-02, user decision "fee, not discount"; `tests/test_sheet_settlement.py` with the
  worked example): paste column 15 is Penjualan bersih (`sheet_import` no longer folds it into the discount). A
  marketplace sale (`Planned.marketplace`: channel shopee/tokopedia/tiktok_shop/lazada and no mitra) stays at the full
  price (revenue and PPN keluaran on it), is paid through the marketplace at once (`InvoicePayment` method
  `marketplace` → 1300), and what the marketplace kept, Penjualan − Penjualan bersih (returned lines excluded) plus its
  ongkir, is a `MarketplaceSaleCost` booked `("mp_sale_cost", id)` 6110 / 6700 against 1300 (`tax/marketplace_costs.py`,
  migration `tax/0024`, reversed by `void_invoice`, backlog poster); no bank Expense; a Retur on it is a credit note
  `EXCESS_PLATFORM`. A mitra's or own sale takes the cut as a line discount and stays on credit, or is paid into the
  page's "Penjualan selain marketplace" account (`create_all(paid_account=)`; its Retur refunded from that account).
  The money arriving later is a Kas & bank receipt on 1300 (or a bank line matched to 1300); `controls.held_by_providers`
  adds `marketplace_costs.owed_on_invoices` (marketplace-paid invoices − costs − platform returns − 1300 receipts).
  **Pencairan penjualan dari Excel** (`/books/payouts/penjualan-excel/`, `views_mp_adjust.merchant_sheet_payouts`, link on
  Pencairan dana): per marketplace sold / kept / returned / received / owed (`marketplace_costs.owed_by_marketplace`), and
  "Catat dana cair" (`marketplace_costs.receive`: a Kas & bank receipt on 1300 with the marketplace's name as contact;
  more than is owed is refused; idem scope `sheet_payout`).
  **Unknown SKUs and stock in Periksa** (2026-12-02, `tests/test_batch_sku_stock.py`): every code that looks like a SKU
  (`_looks_like_sku`: one word with a digit or - _ . /) but is not in the catalog is listed once ("SKU belum dikenal",
  `unknown_rows` with `suggest_sku`: same letters/digits, else the longest catalog SKU it starts with); "Samakan dengan"
  saves a `catalog.SkuAlias` (migration `catalog/0033`, never a parent with sizes) read by `_products` for every later
  paste or file, a real SKU always winning. `stock_check` counts the whole file against the shelf (product levels and
  sizes, `warehouse` honoured) in Periksa: without stok minus each invoice holding a short item gets an error; with it,
  a warning list. a row
  with only ongkir adds to the invoice above; the same ongkir repeated on item rows of one ref counts once
  (`Planned.fees_seen`, marketplace sheets repeat order-level figures); a Saluran text containing a mitra's name passes `partner=` (the text goes
  to notes). The upload template (`template-penjualan.xlsx`, Indonesian headers Tanggal / No. Pesanan / SKU / Jumlah / Nama
  Pelanggan / Alamat / No. HP / Kecamatan / Provinsi / Saluran Penjualan / Status / Penjualan / Penjualan Bersih / Ongkir,
  mapped to the English ones by `sheet_import.SALES_ALIASES`; sheet Penjualan + Petunjuk) is the owner's own sales sheet:
  Sales = line total at retail, Net Sales → line discount (invoice worth Net Sales), Ongkir → ongkir dibayar. A Status
  "Retur" row is invoiced and then credited (`invoice_batch._credit_returns`: one credit note, restocked, on the invoice date; paste
  column 14 "Status"); other non-Sales statuses are skipped. Rows sharing a No. Pesanan are one invoice (user decision). The order column is found by `sheet_import.ORDER_HEADERS`
  (No. Pesanan, No. Order, ID Pesanan, Order SN, Ref…, compared letters/digits only; without one, a note says every row
  is its own invoice). **No. Pesanan is the key; a re-upload replaces** (user decision 2026-12-07: "if there is
  duplicated id it should be replaced with the new one and the new customer name"; `invoice_batch._already_invoiced`,
  `_locked`, `_retire`; tests `test_the_same_rows_*`, `test_a_no_pesanan_uploaded_with_other_rows_*`,
  `test_a_marketplace_sale_with_a_return_*`, `test_an_invoice_paid_or_changed_since_*`). Every invoice made by an
  upload keeps `Invoice.import_fingerprint` (sha1 of buyer, date, channel, lines, amounts, returns; migration
  `tax/0029`). A No. Pesanan with a live invoice and the **same** rows is "sudah ada" and skipped (so re-uploading a
  file, or finishing a stopped background run, changes nothing); with **other** rows it is "ganti": at Buat the old
  invoice's import retur notes are voided, then the invoice (`void_invoice`: stock back, sale, payment and
  marketplace cost reversed), and a new invoice is made with the new buyer, items and date under the same No.
  Pesanan (new number; `Invoice.replaced_by` links them, audit `invoice.replaced_by_import` / `replaces_by_import`,
  both invoice pages say so; `controls.voids_after_payment` leaves replaced invoices out). **Not replaced** (skipped
  with the reason, `_locked`): an invoice from a marketplace order file (`channel_order`), a payment other than the
  import's own (method marketplace or note `IMPORT_PAYMENT_NOTE`), a payment matched in bank reconciliation, a credit
  note other than the import's retur, an exchange, or an ongkir expense booked at another amount (same amount: the
  expense stays and is not made again). A void above the `invoice_void` approval threshold stops Buat and says to
  void on the invoice page. Rows without No. Pesanan get `AUTO-` numbers from date + customer + channel, so a changed
  buyer name there is a new order, not a replacement. **Merged cells** (`tabular.read_rows(merges={})`, full workbook load only then): a cell merged
  over an order's item rows gives its text to every row (date, buyer, status: a merged "Retur" returns every item);
  a merged Penjualan / Penjualan Bersih / Diskon is the order's figure, shared over the items by catalog price x qty
  (`sheet_import._split_merged`, last item takes the rest, note shown); a merged ongkir stays on the first row.
  "Harga sudah termasuk PPN" applies to the whole paste, rows sharing a ref are one invoice, the ref becomes Referensi; a SKU is a goods
  line, other text a service line that needs a price; one word with a digit that is not in the catalog is refused as an unknown SKU
  (`_looks_like_sku`: a sheet always has a price, so it would otherwise slip in as a service without stock or HPP); empty price = customer's price list else retail; empty due = the
  customer's terms), or the same lines ticked to many customers. "Periksa" plans without writing (`parse_paste` /
  `for_customers` → `Planned` with errors per invoice); "Buat" plans again on the server and `create_all` makes every
  invoice through `create_sales_invoice(on_credit=True, credit_check=…)` in one transaction, or none (numbers roll back
  too). Unknown customer names are added. **One customer rule for every import** (2026-12-17, user: "maybe check from the phone number?", then "name and the
  address maybe, so yeah please connect them"; `apps/shops/customer_match.py`: `phone_key` (digits, +62/62 as 0,
  under 9 digits or masked = none), `text_key` (case, dots, commas, spaces ignored), `Matcher(store).find(name, phone,
  address, by_name=)`; tests `test_the_phone_number_names_the_customer_in_any_spelling`,
  `test_two_customers_of_one_name_are_told_apart_by_address`, `test_a_customer_is_found_by_phone_in_any_spelling_or_by_name_and_address`):
  phone in any spelling → name + address → the name alone (the sales sheet only; **Impor pelanggan** passes
  `by_name=False`, so a shared name at another address is a new customer, and its duplicate-phone check uses the key).
  In the sales sheet two new rows sharing a number become one customer under the first row's name (PT Sinar: "H Aman
  SP" / "H. Aman SP"). A new import that finds customers uses `Matcher`. Idempotency scope `invoice_batch`; up to `DIRECT_LIMIT` (40) made in the request; permission `sales.edit`.
  **The standard template** (2026-12-07, user decision: "it should be a standardized template", not a reader bent to
  each person's own sheet; the special reader for one client's hand-kept book was reverted; `tax/sales_template.py`,
  tests in `tests/test_sheet_imports.py`): `build(store)` makes `template-penjualan.xlsx`: sheet Penjualan empty
  (examples only on Petunjuk) with 2000 formatted rows, required headers dark blue with a comment each, Excel data
  validation (SKU from sheet "Daftar SKU" = `catalog_rows`: products without sizes and every size, with price and stock;
  Saluran Penjualan and Status from sheet "Pilihan" = `channel_choices`: marketplaces, own channels, each mitra and
  "<marketplace> <mitra>"; Status Penjualan / Retur / Batal; Tanggal typed text d/m/y; Jumlah whole ≥ 1; amounts ≥ 0). The Tanggal rule is a **warning** that takes a real date or 6-10 characters of text (2026-12-15: a plain 6-10
  character rule stopped a person whose Excel stored the typed date as its 5-digit serial, "Tanggal tidak benar"; the reader
  turns a real date into d/m/y either way).
  **Suitable for every case** (2026-12-07, user: "make sure the template is suitable for everything"): required
  columns are only Tanggal, SKU, Jumlah, Nama Pelanggan, Saluran Penjualan (`SALES_COLUMNS`). **Every sheet** of the
  workbook is read (`tabular.read_sheets`; one sheet per month works; sheets without SKU/Jumlah titles such as a recap,
  and the template's Petunjuk / Daftar SKU / Pilihan, are left out; a sheet with some titles but not all is skipped with a note (refused only when no sheet is usable), named by
  name); errors name the **Excel row** ("Baris 15", "Sheet Agustus baris 15"). **No. Pesanan optional**: rows without
  one are grouped per date + customer + channel into `AUTO-yymmdd-<sha1 6>` (`_number_orders`, deterministic, so a
  re-upload is skipped as already invoiced). **Penjualan optional** (user decision "use catalog price"): priced by
  `parse_paste` at the customer's price list else retail × Jumlah, with a note. **Status is not refused**: empty =
  Penjualan, any other word is listed under "Status di file" for the person to choose (Sample → Dibatalkan / lewati).
  Accepted as typed: d/m/yy and doubled separators (`sales_template._date`, never month/day; the template's Tanggal
  column is **text** so an Excel set to month/day cannot swap it); a hint line or a total row under the titles is not a
  sale (`is_sales_row`); text in Ongkir ("COD") is a remark, not an amount (note lists the rows). Still refused, row by
  row (`sales_template.check`, all or nothing): empty or unreadable or future date, empty SKU / Jumlah / Nama
  Pelanggan / Saluran, a non-number in Penjualan / Penjualan Bersih. The owner's "Stock Keluar" titles ("Adress",
  "Sales Chanel (Pilih Salah Satu)", "No Order") are read. **Headers lower case with "_"** (2026-12-07, user
  decision): the template writes `sales_template.HEAD` = `snake(TITLES)` (tanggal, no_pesanan, sku, jumlah,
  nama_pelanggan, alamat, no_hp, kecamatan, provinsi, saluran_penjualan, status, penjualan, penjualan_bersih, ongkir;
  Petunjuk and the Contoh sheet use them too; module code keeps the `TITLES`); `_sales_headers` reads "_" as a space,
  so old files with "Nama Pelanggan" still import; missing-column messages use the snake names. **Sheet "Contoh"** (2026-12-07, user: "generate the example
  for the new template"; `sales_template.examples`, second sheet of the download): one row per case (marketplace order
  of two items with Penjualan Bersih + ongkir, own sale without No. Pesanan / Status / Penjualan, a second row grouped
  with it, a mitra's sale, Retur, Batal) with a "Penjelasan contoh" column, built from the company's own SKUs (repeated
  when it has fewer than three; `SAMPLE_SKUS` only for an empty catalog) and channels; the upload never reads it
  (`TEMPLATE_SHEETS`), and a template uploaded with only Contoh filled says "Sheet Penjualan masih kosong". Tests in
  `tests/test_sheet_imports.py` (`test_the_contoh_rows_read_as_the_template_promises`). Accurate's invoice file is the
  other accepted layout.
  **Easy to get right** (2026-12-18, user: "make sure the user can be easily for this";
  `test_the_template_is_easy_to_get_right`): the page opens on three steps (Unduh template · Isi sheet Penjualan ·
  Unggah dan periksa, `ib-steps`), column rules folded ("Aturan kolom lengkap"), the 15-column paste box folded
  ("Cara lain", `ib-paste-fold`; the settings rail hides until a file or paste is there, `ib-idle`); after an upload the
  reader's notes are a "Catatan dari file Anda" panel (`file_notes`, no longer toasts), status and channel choices a
  "Pilihan untuk file ini" panel, and a refused file lists each row on the page (`sales_template.TemplateProblems.problems`
  → `file_problems`). The Contoh sheet prices each SKU at its own catalog price × Jumlah; a phone Excel stored as a
  number gets its leading 0 back (`sheet_import._phone`).
  **Not on Pesanan unless ticked** (2026-12-18, user: imported sales showed on Pesanan as "Menunggu pembayaran";
  `test_imported_sales_stay_off_pesanan_unless_ticked`): the rail's "Tampilkan juga di Pesanan" (unticked by default,
  `create_all(show_in_orders=)`, job option `show_in_orders`) leaves `Order.show_in_orders` False (migration
  `orders/0057`, which also set it False for every earlier sheet sale: invoice with `import_fingerprint`, no
  ChannelOrder). `orders/scope.kept_out` (that flag, or a marketplace batch imported with "Tidak") is what Pesanan
  hides behind "Tampilkan juga" (`?sumber=semua`) and what Beranda's queue counts (to_ship, pending) leave out.
  **Status Sample, no_hp before alamat** (2026-12-18, user: Excel refused "Sample" in Status, "switch the position for
  alamat and no hp"; `test_a_sample_row_takes_the_goods_out_of_stock_without_an_invoice`): Status choices are Penjualan
  / Retur / Sample / Batal and the Status validation is only a warning. `status_choice.SAMPLE` (`SAMPLE_WORDS`: sample,
  sampel, promosi, endorse, hadiah, gift, giveaway) makes `Planned.sample` (key `<ref>~sampel`, `sample_ref`): no
  invoice, `create_all` posts a Penyesuaian stok reason "sample" (6250 at cost, units out of the page's warehouse,
  else the first active one) with notes `[impor <ref>]` (`sample_mark`); the same ref again is "sampel ini sudah
  dicatat" (`SAMPLE_DONE`, `_samples_recorded`); a sample needs a SKU; above the stock_adjustment approval threshold
  Buat is refused. Samples are not counted as invoices or in the total (`summary["samples"]`), never left out by the
  channel choice, and not in the "tanpa Penjualan" note. A saved status map choosing "lewati" for Sample still wins.
  Template columns: ... nama_pelanggan, no_hp, alamat, kecamatan ... (old files read by header name either way).
  **Partial runs, date range, new products, catalog prices** (2026-12-19, user: "continue improving this" after
  FUFUFAFA's June-October file was held back by 14 unknown SKUs in 26 of 320 orders; tests `tests/test_batch_partial.py`):
  "Tanggal yang diimpor" Dari / Sampai (`parse_paste(dates=)`, reason `OUT_OF_RANGE`, job option `dates`; the panel says
  the file's first and last date, `summary["first_date"/"last_date"]`); **"Buat n yang siap, lewati m"** (action
  `create_ready`, `invoice_batch.leave_bad`: orders still with errors get `LEFT_TO_FIX` and wait; the corrected file
  uploaded again makes them, the made ones skipped as "isinya sama"; job option `skip_bad` re-runs `stock_check` +
  `leave_bad` in the worker); the "SKU belum dikenal" table adds a new product per code (nama, harga jual, optional
  harga pokok; `add_products`, all or nothing; codes that read as one model's sizes, M2602-36 … M2602-41, are
  offered first as **one product with sizes** (`size_groups` via `variant_merge.split_sku`, `add_sized_products`:
  product SKU = the model, varian "Standar", each size's SKU = the file's code; one name and price per model), SKU unique across products and sizes, an empty `InventoryLevel` at the
  first warehouse so it is counted, audit `product.created` source `invoice_batch`; only with `catalog.edit`); "Harga
  dari katalog" lists per SKU the price used where the file had none (`Planned.catalog_priced`, `price_rows`). Reasons
  left out this time (`NOT_THIS_TIME`) never count as invoiced or locked. With stok minus on, `stock_check` also marks an invoice whose
  item sold beyond the shelf has no harga pokok (`no_cost`; Buat used to refuse the whole file after Periksa said ready). **A mitra's sale without a price takes the mitra
  price** (`settlements.pricing.partner_price`: the mitra's own, else the size's / product's Harga mitra; then the
  customer's list, then retail), as "Jual ke mitra" on the invoice form; "Harga dari katalog" shows each SKU per
  "Dasar harga" (`Planned.price_basis`). FUFUFAFA's sheet has no Penjualan, so its ABShop orders were at retail. A mitra's sale that still falls to retail (no mitra price at all) gets basis `MITRA_AT_RETAIL` and Periksa
  shows "n SKU dijual ke mitra dengan harga jual" (`#ib-mitra-retail`, 2026-12-22,
  `test_a_mitra_sale_at_retail_because_no_mitra_price_is_flagged`). The invoice page shows "Mitra: <name> · harga mitra · rekening mitra" and the
  invoice list a "Mitra <name>" pill (`consignment_partner` joined in the list query); the template's Contoh mitra row
  has no Penjualan (priced from Harga mitra), `test_a_mitra_sale_is_named_on_the_invoice_*`. **Harga jual beside harga mitra**
  (2026-12-22, `tax/mitra_lines.annotate`, `test_a_mitra_invoice_shows_harga_jual_beside_harga_mitra`): a mitra's
  invoice page has columns Harga jual (today's catalog price × unit factor, `no-print`) and Harga mitra (the charged
  price), a pill "harga mitra belum diisi" on a line no mitra price covers, and "Selisih dari harga jual (mitra)"
  under Subtotal; display only, PDF and buyer link unchanged. The invoice form's line hint adds "harga jual … · harga
  mitra …" while "Jual ke mitra" is chosen. Daftar SKU of the sales template has "Harga mitra <mitra>" per active
  mitra (`sales_template.mitra_columns`).
  **Large runs in the background** (2026-12-03, `tests/test_invoice_batch_jobs.py`): an invoice takes ~0,2 s and gunicorn
  allows 60 s, so above 40 new invoices "Buat" queues an `InvoiceBatchJob` (migration `tax/0025`: rows, options,
  status, made/skipped) and shows `/books/sales/invoices/banyak/proses/<id>/` (htmx refresh every 3 s). The worker
  (`process_outbox` step `invoice_batches` → `invoice_batch.run_jobs(seconds=45)`) re-plans the rows and makes them
  `CHUNK` (25) per transaction; a refusal stops the job (`failed`, what was made stays) and uploading the same rows again
  finishes it because orders already invoiced are skipped, so every row needs a No. Pesanan in this mode (an upload's AUTO- numbers count; refused
  otherwise); a running job idle for `STALE_AFTER` (120 s) is taken over. Max `MAX_JOB` (5000) per upload; the "same
  lines to many customers" mode stays at 40.
- **Rekonsiliasi penjualan** (2026-12-19, user: "how do I reconcile … marketplace … mitra … manual sales. The mitra
  have special price", then "add this to the financial and also the sales dashboard"; `channels/sales_recon.py`,
  `report_views.merchant_sales_recon`, `/books/sales/rekonsiliasi/` `merchant-sales-recon` (`?bulan=YYYY-MM`, CSV),
  sidebar Penjualan (CORE), card `_sales_recon_card.html` (`sales_recon.card`, this month, no books checks) on
  Ringkasan penjualan and Akuntansi › Ringkasan for `reports.view`; tests `tests/test_sales_recon.py` with the worked
  example). One month's live invoices (void and opening out) in three groups by `source_of`: **marketplace** (channel
  shopee/tokopedia/tiktok_shop/lazada, no mitra: sold, retur, kept = income-report fees + `MarketplaceSaleCost`,
  released, at marketplace = net − kept − released − still open on the invoice, orders waiting for their income
  report; the sheet's all-time `owed_by_marketplace` below), **mitra** (`consignment_partner`: sold at the mitra price,
  `retail` = goods at today's catalog price, `given` = retail − line totals; lines above `partner_price` and products
  without one are named and listed in "Yang perlu dicek"; open Rekening mitra), **langsung** (every other channel:
  received, owed, overdue). With full books, "Cocok dengan pembukuan?" runs `BOOK_CHECKS` from `controls` (1250, 1300,
  per invoice, unposted, marketplace). Starter sees no links to locked pages. Reads only.
  **Monthly email to the owner** (2026-12-20, user: "can it be scheduled email to the user if it turned on? so
  summary for the monthly sales"; test `test_the_monthly_email_carries_the_sales_by_source_and_where_the_money_is`):
  the Ringkasan analisis email (`channels/digest.py`, `AnalysisDigest`) now opens with `digest.sales` from
  `sales_recon.build` for its period: net per source and per channel / mitra (top 5), change vs the span before
  (`_before`: the month before for a whole month), and "Uangnya ada di mana" (received = buyers' payments + what a
  marketplace released; belum dibayar, lewat jatuh tempo, masih di marketplace, dipotong marketplace: they add up to
  the net; the mitra's whole open account) and up to 5 "Perlu dicek"; the analysis figures follow as "Analisis
  (sebelum PPN)". Subject "Ringkasan penjualan bulanan|mingguan · <company>". An unsaved setting starts monthly to
  the owner's email; Ringkasan penjualan has a panel `#email-ringkasan` (status, "Aktifkan email bulanan" →
  Ringkasan analisis `#ringkasan-mingguan`) for `analysis.digest`. Nothing is sent until someone saves it switched on.
- **Penjual & komisi, Laporan penjualan rinci** (2026-12-07, user: "match Accurate / SAP"; tests
  `tests/test_salespeople.py` with the worked example). `tax.Salesperson` (name unique per company in any case, code,
  commission %, optional `accounting.Employee`; migration `tax/0028`), `Invoice.salesperson` and `Customer.salesperson`
  (`shops/0043`). `create_sales_invoice(salesperson=)` falls back to the customer's; the invoice form has "Penjual"
  (picking a customer selects theirs), an edit calls `salespeople.assign` (attribution only, allowed after the amounts
  lock, audit `invoice.salesperson_set`); the invoice page and the customer's Ketentuan penjualan show it. Page
  Penjualan › Penjual & komisi `/books/sales/penjual/` (`salesperson_views.merchant_salespeople`, `sales.edit` to
  change): commission = rate × net sales (`faktur`) or × the DPP part of money received in the period (`lunas`,
  `sales_detail.collected`, write-offs excluded); nothing is booked. **Laporan penjualan rinci**
  (`tax/sales_detail.build`, Laporan Keuangan › Penjualan rinci & laba kotor `/books/sales/laporan-rinci/`, `?per=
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
- **An invoice that asks for more than the shelf holds is refused** (`StockShortage` in
  `tax/sales.py`): stock leaves and HPP is booked in the same transaction, so the shelf and
  Persediaan cannot disagree. Products with no inventory level are untracked and not blocked.
  The one exception is stok minus, below.
- **Stok minus (negative stock) is a per-store switch** (`Store.allow_negative_stock`; the model default stays off so
  tests are unchanged, but `provisioning.install` switches it **on** for every newly installed company, and the page is
  open to Starter too: user decision 2026-11-30, "stock can be minus, it is replenished later"; size chips show
  `ProductVariant.stock_shown`, e.g. -2;
  page "Stok minus", service `orders/deficits.py`). Decided rules: the switch is per store only (not per
  product or warehouse); only admin and manager may sell short (`stock.oversell`), automatic jobs never
  do; open minus is a warning at month-end (control `negative_stock`, a Tutup buku step), not a block.
  - The shelf figure never goes below zero. A sale beyond it takes what is there and records the rest as
    a `StockDeficit` at the cost known then (provisional), with a `deficit` movement, so the full
    quantity is traceable. HPP for the full quantity is booked with the invoice as always, so Persediaan
    runs below the shelf value by the open deficits (`inventory.reconciliation` subtracts them).
  - The next goods receipt (`receive_goods`: bill "Terima barang", Penerimaan barang, intercompany)
    covers open deficits first, oldest first: a `deficit_cover` movement takes those units off again and
    `("stock_revalue", cover id)` posts units x (receipt cost - provisional cost) to HPP against
    Persediaan. Only the rest of the receipt joins the moving average.
  - Worked example (pinned by `tests/test_negative_stock.py`): 100 units at Rp60.000, sell 120 → shelf 0,
    minus 20, HPP Rp7.200.000. Receive 50 at Rp65.000 → 20 cover the minus, HPP +Rp100.000 (final
    Rp7.300.000), shelf 30 at Rp65.000 = Rp1.950.000.
  - Refused, never guessed: an item with no cost price (a variant uses its own cost, else the product's).
    The online storefront never sells short.
  - **Variants sell short too** (2026-11-30, user decision "inventory can be minus"; `deficits.take_variant_short`,
    `StockDeficit.variant` / `.warehouse` with `inventory_level` empty, migration `orders/0053`; worked example
    `test_stok_minus_on_a_size_worked_example` in `tests/test_invoice_variants.py`): what the size's shelf (or the
    chosen warehouse) holds is reserved and committed at once, the rest is a deficit at the variant's cost; the
    reserve/commit/release loops skip such lines (`inventory._short_lines`). `receive_goods(variant=)` covers the
    variant's open minus first (`deficits.cover(variant=, warehouse=)`), and void/edit releases it. A marketplace import does (the sale already happened) when the switch
    is on. Voiding or editing the sale releases its deficit; units a receipt already gave it return to
    the shelf and the correction is reversed. A manual stock edit on Kelola stok does not cover a deficit (its figure
    is a count of the shelf). **A Penyesuaian stok document does** (2026-12-10, `post_adjustment(cover_minus=True)` from
    its page and carried through approval; `CoverMinusTests` in `tests/test_stock_adjustments.py` with the worked
    example): units added go to open minus first through `deficits.cover` (movement reason names the PS number, HPP
    corrected at the typed cost), only the rest joins the average, and the message says how many covered; such a
    penyesuaian cannot be voided once those units went to the sale.
- **Minus stock is shown, and counted, as a real figure** (2026-11-30, user decision; tests `tests/test_minus_ledger.py`).
  Back-office screens show `stock_shown` (free stock less open deficits): `catalog.annotate_stock_shown` (product list
  column "Stok", invoice picker), `ProductVariant.stock_shown` / `available_shown`, `InventoryLevel.available_shown`,
  red via `.stock-minus` (e.g. -10); the storefront keeps `stock_available` (never below zero). The stock card and
  Mutasi persediaan count with `inventory_reports.LEDGER_DELTA` / `ledger_moves`: `deficit` = −quantity on the invoice
  date, `deficit_release` (new kind, migration `orders/0054`, written by `deficits.release` for the open part of a voided
  or edited sale) = +quantity, `deficit_cover` = 0 (the receipt already added its units), everything else = shelf delta.
  **Stok gudang page** (2026-12-08 redesign, user: "not appealing"; `orders/stock_overview.build`, `templates/merchant/stock.html`,
  CSS block "Stok gudang" `sg-*`): one table, one row per sellable SKU (a product without variants, or each variant
  under its product's header row with photo and totals), columns Lokasi (units per warehouse) / Fisik / Reservasi /
  Pengaman / Tersedia (fisik − reservasi − pengaman − open minus) / Nilai (at cost) / Status (Tersedia, Menipis = at or
  under safety stock or the `ReorderRule` minimum, Habis, Minus); tiles and chips filter by status and warehouse
  (`?gudang=&status=&q=`), 25 products per page. Products never stocked are ordinary rows (stock 0). "Ubah" opens one
  dialog (warehouse picker, count, safety stock for products, reason) posting the old `target_type` product/variant
  (+`warehouse`; a product's first stock anywhere is "opening", a later one "correction"); "Hitung semua ukuran"
  posts `action=varian_stock` with `product=` (every size, one warehouse); ⋯ has Pindah gudang, Terima barang, Kartu
  stok, Riwayat stok. Earlier description, still true for the actions:
  **Kelola stok is a view first**: figures only; changing stock is a separate step per row: "Ubah stok" (opens the count
  boxes + reason → Penyesuaian stok), "Terima barang" (Penerimaan barang, shown when `full_books` and `stock.receive`),
  "Pindah" (other warehouse). **Terima barang** (`goods_receipt_new.html`, `views_receipts._receipt_catalog`) has the
  photo picker on every SKU box (name, varian · size, stock incl. minus, cost fills the price) and one supplier search
  box: pick one, or a typed new name becomes a supplier on save (an existing name in any case is reused).
- **A sale can be made from one chosen location** (`create_sales_invoice(warehouse=)`, `stock_out(warehouse=)`,
  `stock_shortages(store, wants, warehouse)`; tests `tests/test_sale_from_warehouse.py`): the units come from that
  warehouse's shelf only, what another branch holds does not count, a tracked product with no row there is short
  (0 available, not untracked), and stok minus, when allowed, is recorded on that location's level. Without
  `warehouse` the store's locations are drawn in priority order as before. Variants follow the same rule
  through their per-warehouse rows (see "Variant stock per warehouse"). This is POS phase 0 (`docs/pos-architecture.md`),
  together with: `create_sales_invoice(number_series="POS")` (own gapless `POS/<year>/000001` series through
  `numbering.next_number`, never the INV series), `tax/services.py:exclusive_price` (PPN backed out of a shelf price
  that includes it), the register accounts 1210 / 4950 / 6155 / 6980 / 7250 in every chart, role `cashier`
  (screen role `viewer`; `pos.sell`, `pos.shift`, `pos.void`; refunds, variance approval, discount override and
  settings need manager or above) pinned to one outlet by `StoreStaff.outlet`, and `Warehouse.cost_center` so POS
  postings land in the outlet's cost centre.
- **Kasir (POS)** (`apps/pos/`: `services.py`, `views.py`; pages Penjualan › Kasir (POS) at `/books/pos/`; design and
  phases in `docs/pos-architecture.md`; tests `tests/test_pos.py`). Phase 0 and phase 1 are built.
  - An outlet is a `Warehouse` with `is_outlet`. A **register** (`PosRegister`) is a cash drawer, not a device, and
    owns a cash account ("Kas kasir <outlet> <code>", created by `create_register`). One open **shift** per register.
  - A **receipt** (`PosSale`) is one ordinary invoice: `pos.sell` calls `create_sales_invoice(channel="pos",
    warehouse=outlet, number_series="POS", rounding=, cost_center=outlet.cost_center, on_credit=True)` and then
    `record_payment` once per tender. POS never writes journal lines and has no lines of its own: the invoice's
    lines are the lines; `PosSale.cart` is only the shelf-price snapshot the receipt prints.
  - Tenders: cash → the register's cash account; `edc` and `qris_pos` (`InvoicePayment.CLEARING_METHODS`) → 1210
    Piutang EDC / QRIS whatever bank account is named, settled later in bank reconciliation; transfer → the bank
    account named. Change comes off the cash tender; non-cash can never exceed the total.
  - **The drawer's expected cash is the ledger balance of the register's account** (`drawer_balance`), never a
    separate tally. Opening a shift with a count that differs from the books needs `fund_from` (the difference is a
    transfer) or is refused. Closing posts counted − expected as `("pos_shift", shift.id)`: short to 6980, over to
    7250, with the outlet's cost centre, then transfers everything above `keep_float` to `deposit_to`.
  - Shelf prices include PPN when `PosOutletSettings.prices_include_tax` and the store is PKP: `pos.quote` backs
    PPN out per line (`exclusive_price`) and the cents left over, plus any Rp100/Rp500 rounding, go to
    `Invoice.rounding` → 4950 (`post_invoice` takes it out of Penjualan). `Invoice.cost_center` is passed to the
    invoice and payment entries.
  - A cashier sells at the shelf price and discounts up to `max_discount_pct`; more needs `pos.discount_override`.
    A cashier (`StoreStaff.outlet`) reaches only that outlet's registers (`registers_for`), lands on `/books/pos/`
    instead of Beranda, and sees only the Kasir link in the sidebar (`merchant_nav.CASHIER_LINKS`).
  - The selling screen (`templates/merchant/pos_sell.html`, `static/js/pos.js`, `static/css/pos.css`) is standalone
    (no sidebar, no Tailwind, no htmx). It posts JSON with a client `idem` key; the same key returns the first
    receipt. The server is the authority on price, stock and total; the script only mirrors the arithmetic.
  - The buyer's e-receipt is `/struk/<token>/` (in `ALWAYS_OPEN`; `/s/` is the campaign short link).
  - Controls `pos_receipts` (every receipt is a paid, posted invoice; 1210 older than 3 days is an info row),
    `pos_shifts` (a shift left open overnight), `pos_voids` (3+ struk voided by one cashier in a day) and
    `pos_variance_trend` (3+ shortage shifts by one cashier in 30 days). `apps/orders/nav_access.py` is generated:
    after adding a role or a sidebar link run `WRITE_NAV_ACCESS=1 pytest tests/test_nav_access.py`.
  - **`/kasir/` is the outlet's own app, separate from the back office** (decided 2026-11-17): its own sign-in
    (`PosLoginView`, `pos/login.html`, the same email-or-WhatsApp account), its own register picker
    (`kasir_home`, `pos/home.html`), and the shift report (`merchant_pos_shift`, now a standalone page, not
    `merchant/base.html`) — no sidebar or topbar at any step, so a tablet bookmarked to `/kasir/` never shows
    the books. It posts to the same endpoints as the admin panel (`merchant_pos_open`, `merchant_pos_sell`,
    `merchant_pos_shift`), so there is one set of business logic, not two apps that could drift. Signing in at
    `/login/` still sends a cashier to `/kasir/` too; `pos-login` ignores `?next=` on purpose. `/books/pos/`
    (the register list) is now admin-only (`pos.settings` or `pos.shift_approve`: admin, manager, finance) for
    creating registers and outlet settings; a plain cashier or `ops` hand gets 404 there and uses `/kasir/`.
  - **Phase 2 built 2026-11-18**: void in the open shift (`pos.void_sale`, reverses the invoice via
    `tax/posting.void_invoice`; a cashier only their own ticket, `pos.refund` any), refund at the register
    (`pos.refund_sale`, a credit note paid from `register.cash_account`, restocking to the outlet via
    `create_credit_note(warehouse=)`), paid-out (`pos.record_paid_out`, an `Expense` off the register's cash
    account) and paid-in (`pos.record_paid_in`, a named-account transfer), approval of a shift variance above
    the store's threshold (`accounting.approvals`, kind `pos_shift_variance`: `PosShift.variance_pending_approval`
    / `variance_request`; the backlog never auto-posts a pending or rejected one), and SPT digunggung with POS
    invoices left out of the Coretax XML (`tax/faktur.is_pos_digunggung`, used by both `tax/spt.py` and
    `tax/faktur.xml_document`).
  - **Sizes at the register** (2026-12-17, user: "connected to the warehouse inventory to the pos retail"; tests
    `tests/test_pos_variants.py` with the worked example): `pos.catalog` lists each active size as its own entry
    (`id` `"v<pk>"`, `variant` name, stock = the outlet's `VariantStock` row capped by the size's free stock,
    `codes` = barcode + SKU aliases) and never a product that has sizes; `_clean_cart` takes `variant` (a parent
    with active sizes is refused "pilih ukurannya"; shelf price = `effective_price`), the line goes to
    `create_sales_invoice` with its variant, so the size leaves the outlet's own row at the size's cost, and void /
    refund put it back there. The screen (`pos.js`) shows the size as a chip and Enter on a scanned SKU, barcode
    or alias adds that exact size.
  - **Kasir per outlet** (2026-12-18, user: "each company have their own cashier and each outlet have their own
    cashier"; `apps/pos/cashiers.py`, tests `tests/test_pos_cashiers.py`): a cashier is a `StoreStaff` of role
    `cashier` with `outlet` set (sites cleared: the outlet is their one location). The Kasir (POS) page has
    "Kasir per outlet" (`#kasir`, owner or every-site admin only, `_cashier_context`): each outlet with its registers
    and cashiers, "+ Kasir" (`merchant-pos-cashier-new` → `cashiers.add_cashier`: name, email or WhatsApp, optional
    password, else the invite link is shown once from the session) and "Pindah" (`merchant-staff-update`
    `action=outlet`, `next=pos`). Staf & akses asks "Outlet kasir" when the role is Kasir (required when the company
    has outlets), shows "Kasir · <outlet>" with Atur outlet, and a role change away from Kasir clears the outlet (to
    Kasir with one outlet sets it). Cashiers sign in at `/kasir/` (`staff_views.sign_in_url`); the invite link lands
    a cashier-only account in `/kasir/`. Kasir home leaves every outlet's drawer out of "Rekening asal modal".
    **The cashier app at its own address** (2026-12-18, user: "make the cashier separated to pos.patuhdata.id, later
    commerce.patuhdata.id only manage the back office"; `apps/pos/hosts.py`, setting `POS_HOST` (empty = unchanged,
    the app stays at `/kasir/`), `PosHostMiddleware` right after WhiteNoise; tests `tests/test_pos_host.py`). On that
    host only `SELLING` (`/kasir/…`, a register's open / sell) and `ALSO` (shift, receipt incl. refund / void / tukar,
    `/struk/`, static, media, healthz, tls-ask) are served; `/` → `/kasir/`, `/login/` → `/kasir/login/`, any other GET
    → the same path on the back office (`books_url`), any other POST 404. The back office redirects `SELLING` GETs to
    the cashier host (`pos_url`); Kasir (POS) links "Masuk kasir" / "Buka shift di kasir" there (no open-shift dialog
    on the back office), `sign_in_url("cashier")` is the cashier host, and a cashier-only invite ends signed out on
    the books and sent to the cashier host's sign-in. Each host has its own session (cookie per host, never shared
    with `.patuhdata.id`). Templates get `books_base` / `pos_base` (`hosts.context`) for cross-host links. The host
    counts as `platform_host` (never a shop, never `subdomain_slug`, certificate approved by tls-ask) and is added to
    `ALLOWED_HOSTS` by settings. The Tukar page is standalone now (no sidebar), like shift and receipt.
  - **Tukar barang di kasir** (2026-12-18, "continue what else is missing"; `pos.exchange_sale`, page
    `/books/pos/receipt/<id>/tukar/` `merchant-pos-exchange` (`merchant/pos_exchange.html`, "Tukar" on the receipt and
    the shift list), permission `pos.refund`, needs the register's open shift; tests `tests/test_pos_exchange.py` with
    the worked example). One line of a paid receipt (any qty left) for another size (chips of the product's other
    sizes with the outlet's stock) or any SKU / barcode / alias: a credit note at what the buyer paid (`paid_per_unit`,
    good units back to the outlet's row, damaged kept out) leaves customer credit, and a new POS receipt
    (`PosSale.exchanged_from`, migration `pos/0003`, invoice in the POS series at the shelf price) is paid first by
    it (`PosTender` method `exchange`, "Barang ditukar", never typed). The difference is judged at the shelf
    (`_shelf_paid`: the receipt line less its share of the receipt discount): same price = no money; dearer = paid
    with one tender (change from cash); cheaper = `refund_credit` from the drawer (`change` on the new receipt). An
    `InvoiceExchange` ties them, so the invoice pages show the swap. Neither half can be voided (`void_sale` refuses:
    use retur). `refund_sale` now credits `paid_per_unit` too (it credited the price before the receipt discount).
    **Second round** (2026-12-18, "make sure this is working"; tests `test_a_size_swap_keeps_the_discount_*`,
    `test_rounded_receipts_*`, `test_the_drawer_never_*`): another size of the same article at the same shelf price
    keeps the receipt discount (line discount carried, nothing to pay); a register refund or swap credits what was
    paid in **whole rupiah** (`create_credit_note(gross=)`: the PPN takes the cents), so a drawer never holds cents;
    a receipt rounded down (Rp100/Rp500, also any invoice with negative `rounding`) can be credited in full (the
    finishing note was refused as "melebihi nilai invoice"; it now credits `invoice.total`, and for a register
    receipt rounded up too); a cheaper swap's change is rounded up to the outlet's step; a swap or refund needing
    more cash than the drawer holds is refused (nothing left behind). A swap of a swap and a refund of a
    replacement work.
  - **Selling without internet** (2026-12-23; `static/js/pos.js`, `static/js/pos-sw.js` served at `kasir/sw.js`
    (`pos-worker`), tests `tests/test_pos_offline.py` with the worked example). When the server cannot be reached a paid
    receipt stays in the browser (`localStorage` `pd-pos-queue:<register>`) with its `idem` key and goes out again every
    20 s, on `online`, on load, or by "Kirim sekarang", so it is booked **once**. The buyer gets "Struk sementara
    SMT-…"; the real number comes on arrival. It is booked on the day it arrives, in the shift open then, note
    "Dijual saat offline <time> oleh <cashier>". A receipt the server refuses (price changed, stock gone, no open shift)
    stays with its reason; a manager (`pos.refund`) may drop one with a reason (audit `pos.offline_dropped`). The
    service worker keeps the selling page and its static files (cache `pd-pos-1`, network first), so the page reopens
    offline once it was opened online; `pd-pos-last:<register>` holds the newest stock and shift figures. "Tutup shift"
    is stopped while receipts wait on that device (the server cannot know about them). The kasir sign-in page forgets
    the kept page, never the queue. Still needs a connection: signing in, opening / closing a shift, refund, void, tukar.
    Changing the set of files the page needs → raise the cache name in `pos-sw.js`, `pos.js` and `pos/login.html`.
  - **The buyer at the register** (2026-12-23, `pos.find_customers` / `pos.customer_for`, `customer_match.by_phone`, JSON
    `/books/pos/<register>/pelanggan/` `merchant-pos-customers` (also on the cashier host); tests
    `tests/test_pos_customer.py` with the worked example): the payment sheet finds a customer by name or ≥ 4 digits of
    the number (3 characters typed, 6 rows, only the last four digits shown, blocked ones left out); a new number makes
    a customer inside the sale's own transaction (`sell(phone=)`, audit `customer.created` source `kasir`), the same
    number in any spelling is the same customer, a name alone makes none. The number travels with the receipt, so it
    works offline too. "Kirim struk lewat WhatsApp" is a wa.me link with the e-receipt (done dialog, receipt page).
    **Customer prices** (2026-12-23, `PosOutletSettings.customer_prices`, migration `pos/0004`, off by default, "Pakai
    daftar harga pelanggan" in Pengaturan kasir; `CustomerPriceTests` with the worked example): on, a customer **picked**
    in the sheet pays their active price list (`pos.price_list_for`; a number only typed pays the shelf price, so the
    screen always shows what is booked). `?harga=<customer>` gives the screen `pricing.list_prices` (the whole catalog,
    same rule as `list_price`, pinned); the list price replaces the shelf price in `_clean_cart`, so a cashier still
    cannot type a price. The cart keeps `price_list`, and an exchange prices the replacement from it
    (`sale_price_list`). Audit `pos.sale` names the customer and the list.
  - Not built (phases 3 to 4): prices per outlet, loyalty, printer agent, device pairing
    (today it is account login, not a paired tablet), kiosk mode (disabling the browser chrome itself).
- **An outlet asking the warehouse for goods is a transfer, not a sale** (`orders/stock.py:transfer_stock`):
  one `transfer_out` movement at the warehouse and one `transfer_in` at the outlet, same quantity. No
  journal entry: the goods stay the same company's Persediaan at the same average cost, so total stock,
  stock value and the books are unchanged; each location's own count changes. A transfer is refused when
  the source lacks free stock (it never creates stok minus). Outlets are `Warehouse` rows with
  `is_outlet`. Not built yet: a request → approve → send → receive screen (only the service exists) and
  variant stock per location. Goods moving to a *different brand* are an intercompany transfer instead.
- **Migration from Accurate on a cut-off date** (user decision 2026-12-02: cut-off, history stays in Accurate; first client
  PT SINAR LANGKAH MAKMUR, only after development). Page Saldo awal › Neraca saldo awal (was "Neraca saldo Accurate"; see Our own import templates)
  (`/books/accounting/opening/neraca-saldo/`, `views_opening.merchant_opening_trial_balance`, service
  `accounting/trial_balance.py`, models `TrialBalanceImport` / `TrialBalanceRow` (migration `accounting/0035`); tests
  `tests/test_trial_balance_import.py` with the worked example; Impor data card `trial_balance`). Shows the migration order
  (pelanggan, supplier, produk + stok + harga pokok **before** posting, piutang per invoice, utang per tagihan, neraca
  saldo). `parse` reads Accurate's Neraca Saldo / account list loosely (`HEADERS`), leaves out parents (Akun Induk) and
  total rows, signs a one-sided Saldo by the code's first digit, and refuses a file that does not balance. `suggest` maps
  each account (Kas & Bank → new BankAccount `bank`/`cash`, fixed assets / accumulated depreciation / unknown → `new`
  account in `NEW_RANGES`, else a chart account by `KEYWORDS`); choices are kept per code on re-upload. `post` makes one
  Saldo awal entry through `opening.post_opening(lines=)` (now takes any account's signed balance): Piutang usaha and
  Utang usaha are the old figure less what was entered per document (booked as a total), Persediaan is the stock per item
  (`inventory.opening_stock`), never the old figure (a difference is warned and lands in Modal pemilik). `compare` lists
  every account, Accurate vs the books on the cut-off date. **Not yet checked against a real Accurate export.**
  Fixed assets map to 1600 and accumulated depreciation to 1690 (the register's accounts); old assets are then
  registered with **Aset tetap › Aset dari saldo awal** (`assets.register_opening` / `parse_opening` / `import_opening`,
  paste `nama; tanggal perolehan; harga perolehan; akumulasi per tanggal saldo awal; masa manfaat (bulan); nilai sisa`;
  `FixedAsset.opening_on` / `opening_accumulated`, migration `accounting/0036`): no purchase entry, depreciation only for
  the life left after the cut-off (`_elapsed` / `_remaining`; `assets.booked` = posted here, `accumulated` = opening +
  booked, `due` for the reminders). `controls.fixed_assets_tie` compares 1600 − 1690 with the register's book value.
  **Stok per gudang** (`accounting/opening_stock.py`, page `/books/accounting/opening/stok/`, `views_opening.merchant_opening_stock`,
  Impor data card `opening_stock`; tests `tests/test_opening_stock.py`): rows `SKU; gudang; jumlah; harga pokok` (paste or
  Excel, Accurate's quantity-per-warehouse headers read), product, size or SkuAlias (a parent with sizes refused),
  warehouse by name or code (made when new), each row through `stock_adjustments.set_quantity` (movement `setup` before
  the books start, Penyesuaian "opening" after; cost set only before), all or nothing; replaces the product import's
  stock column for companies with several warehouses or sizes.
  **Balances with their own details** (`trial_balance.add_opening_credits` / `add_opening_withholdings` / `details`,
  forms on the migration page after posting; migration `accounting/0037` adds withholding kind `lainnya`): Uang muka
  pelanggan 2400 becomes `CustomerCredit` rows (kind deposit, no entry), Utang PPh 2150 becomes `Withholding` rows
  (`source_type="opening"`, deposited through Setor PPh); Utang gaji / BPJS at the cut-off are counted by
  `controls._opening_payroll_left` (opening credit less Kas & bank payments on 2160/2170) until paid.
  **End to end** (`tests/test_end_to_end_books.py`): install a PKP company → imports → opening invoices/bills → trial
  balance → opening asset → a month of purchases, sales sheet (Shopee + WhatsApp + retur), receipts, rent, depreciation,
  Shopee payout → every check clean, balance sheet balanced, stock = Persediaan, PPN and P&L pinned, month checklist
  open only on the SPT step. Extend it when a flow changes.
  **PKP means a PPN rate** (`tax/services.ensure_vat_rate`, 2026-12-02): installing a PKP company or ticking PKP on the
  PPN page sets a 0% store rate to 11% (`DEFAULT_VAT_RATE`); before, a PKP company charged no PPN until the rate was
  typed on Brand & konten.
**Saldo awal piutang per invoice** (`tax/opening_invoices.py`, page Saldo awal › Piutang per invoice at
  `/books/accounting/opening/piutang/`, `accounting/views_opening.py`; tests `tests/test_opening_invoices.py`): an
  unpaid invoice from the old system is an ordinary `Invoice` (old number kept, one line, tax 0) carried by an order of
  `order_type="opening"`. `posting.post_invoice` books only Piutang usaha / Modal pemilik (3100), on the Saldo awal
  date (else its own date); no sale, PPN, stock or HPP. It is paid, aged, reminded, written off and on the customer
  statement like any invoice; edit, duplicate, credit note and surat jalan are refused or hidden (a wrong amount is
  voided and entered again). Dated after the Saldo awal date it is refused (that is a new sale). Pesanan, sales
  summary, analytics, `sales_report`, the channel recap and the sales export exclude `order_type="opening"`; SPT and
  faktur skip it because tax is 0. A new order-based sales report must exclude it too. Paste from Excel (tab or `;`,
  `pelanggan, nomor, tanggal, jatuh tempo, sisa`) is all-or-nothing and adds unknown customers by name. The
  Piutang total typed on Saldo awal is only for what is not itemised; the page warns when both exist. Opening payables have the same twin: **Saldo awal utang per tagihan** (`accounting/opening_bills.py`, page
  `/books/accounting/opening/utang/`, `Bill.is_opening`; tests `tests/test_opening_bills.py`): `payables.post_bill` books only
  Modal pemilik / Utang usaha on the Saldo awal date; no purchase, stock or PPN masukan; paid and aged like any bill; debit
  note refused; same supplier + number refused unless voided. Both pastes share `accounting/opening_paste.py`, and
  `controls.backdated_entries` ignores both kinds of opening document.
- **Marketplace order files, 2026-12-04 round** (tests `tests/test_marketplace_import_fixes.py`):
  - **Shopee prices**: a line is booked at **Harga Awal** and the order's discount is the sum of **Diskon Dari Penjual**
    over every row (it was the first row only, and Harga Setelah Diskon counted the seller's discount twice and dropped
    Shopee's subsidy). Without discount columns, Harga Awal − Harga Setelah Diskon is the seller's. Same rule as TikTok
    (original price − SKU Seller Discount). Not yet checked against a real Shopee file with discounts.
  - **Partial returns** (`OrderLine.returned`: Shopee "Returned quantity", TikTok "Sku Quantity of return";
    `lifecycle.apply_partial_returns`, run on every import of the order): units back on an order that stands become one
    credit note `EXCESS_PLATFORM` at what the buyer paid per unit (line discount and its share of the order discount off),
    restocked when the sale took stock; units already credited are never credited again; every unit back = returned
    order. Bundle lines are flagged on `ChannelOrder.attention` instead.
  - Files: both parsers read .xlsx or .csv through `parsers/_sheet.rows_of` (a whole number stays whole; Excel itself
    holds only 15 digits, TikTok writes IDs as text); TikTok's description row is skipped only when it is one
    (`_is_description`). A CSV that is neither is read as the Patuhdata template.
  - **SKU matching** (`services._catalog_item`): exact SKU, then case/space-insensitive, then barcode, then `SkuAlias`;
    `find_mapping` is case-insensitive too. `mapping.map_sku` (Pemetaan SKU) also saves a store-wide `SkuAlias`
    (`remember_alias`), so one match serves every shop and Buat banyak invoice.
  - **Periksa dulu** (`channels/import_check.check`, the old "Periksa status file" endpoint
    `merchant-import-statuses`, partial `_import_status_map.html`): writes nothing; uses `services.decide` /
    `import_rule` (the same filter `import_orders` applies) and reports new / updated / skipped / cancelled, value,
    partial returns, unknown SKUs with a suggestion (`invoice_batch.suggest_sku`, or the one product of that name for a
    `[Tanpa SKU: …]` line), SKUs of parents with sizes, and items short. "Simpan pencocokan" (`?match=1`) saves
    `match_from`/`match_to` through `invoice_batch.save_aliases`; the import form saves them too.
  - **Large files in the background** (`channels/order_jobs.py`, `OrderImportJob`, migration `channels/0015`, page
    `merchant-import-jobs` `/books/marketplace/import/proses/?id=…`, htmx every 3 s): above `DIRECT_LIMIT` (150) orders
    the upload is queued per file; worker step `order_imports` in `process_outbox` imports `CHUNK` (50) at a time into
    one `ImportBatch` (`import_orders(batch=, summary=)`), a running job idle `STALE_AFTER` (180 s) is taken over, and
    re-uploading the file finishes a stopped one (orders import once).
- **One marketplace sale is booked once** (2026-12-14, user: "do what is necessary for recon for marketplace";
  tests `tests/test_marketplace_once.py` with both worked examples). The client's sales sheet ("Stock Keluar") has
  order number, SKU, qty and channel but **no prices**, and the income file settles only orders that came from the
  marketplace's own order file, so marketplace sales must come from the order files and the sheet only for mitra and
  direct sales. The guard, both ways: (1) **Sheet after order file**: `invoice_batch._from_marketplace_files` skips
  any No. Pesanan a `ChannelOrder` of the company holds, invoiced or not (reason `FROM_ORDER_FILE`, also what
  `_locked` now says for an invoice from an order file); (2) **channel choice on the sheet page**
  (`channels_in`, `Planned.channel_key` = channel or `mitra:<id>`, form `channel_key` + `channel_on`, `parse_paste(
  skip_channels=)`, reason `SKIPPED_CHANNEL`, carried into background jobs as `options["skip_channels"]`): a
  marketplace whose order files the company imports, **or whose rows carry no price** (`Planned.priced`, `channels_in` `no_prices` /
  `leave_out`; a stock-out book such as Devan's, 758 of 892 orders, would book them at catalog price and never meet the
  payout), starts unticked on the first check; (3) **Order file after
  sheet**: `import_order_outcome` finds the sheet's live invoice (`sheet_invoice`: same order number, no
  ChannelOrder) and refuses the order naming it, or with "Ganti invoice dari impor Excel" (`import_orders(
  replace_sheet=)`, shown on Impor pesanan when `_sheet_sales` > 0, ticked by default) voids it by reversal
  (`invoice_batch._retire`) in the same transaction before the order takes its stock, links `replaced_by`, audit
  `invoice.replaced_by_order_file` / `invoice.voided_by_order_file` (a cancelled order in the file voids the sheet
  sale and books none); refused when the sheet's own replace rule refuses (`_locked`: a person's payment, a credit
  note, a bank match, an ongkir expense). "Periksa dulu" counts `from_sheet`. **Orders sold before the books
  start** (`services.sold_before_books`: placed before the Saldo awal date): imported as `order_type="opening"`,
  no stock, and `ledger.post_payment` books only 1300 Piutang marketplace / 3100 Modal pemilik on the start date
  (`apply_marketplace_dates` never redates it), so the payout in the income or wallet file settles it like any
  order; the faktur worksheet leaves them out; a partial return on one is flagged for Selisih & klaim. The import
  says not to type the same Piutang marketplace in Saldo awal. Fees of such an order land in the release month.
- **Sinkron produk** (2026-12-12, user: "and also sync products"; `channels/product_sync.py`, `sync_views.py`, page
  Marketplace › Sinkron produk `/books/marketplace/sinkron-produk/` `merchant-product-sync` (`?toko=`, `status`, `q`,
  `hal`, `format=csv`), `channels.manage` to change, viewers read; audit `channel.listings_refreshed` /
  `channel.stock_pushed` / `channel.stock_file`; tests `tests/test_product_sync.py`). Per shop, one row per
  `ChannelListing`: stock to show now (`flash_sales.pushed_stock`: free stock less other shops' running campaign
  quota; **an item switched off in the catalog is 0**, also for the worker's push) vs last pushed, status `gagal` /
  `belum_cocok` / `menunggu` / `sinkron` / `file` (no API) / `nonaktif`. "Perbarui daftar SKU" (`refresh`: adds active
  SKUs through `match_listings`, follows a SKU renamed in the catalog keeping the marketplace ids; listings used to be
  made only when the shop was created, so the page warns with `not_listed`); "Kirim stok sekarang" for a connected
  shop (`push_now` → `services.push_listings`, the worker's loop); "Unduh file stok" (SKU; Nama; Harga; Stok) for
  Seller Center's mass update; unresolved `UnmappedSku` of the shop link Pemetaan SKU.
- **Impor produk dari Shopee / TikTok Shop** (`catalog/marketplace_products.py`, `marketplace_product_views.py`, page
  `/books/products/import/marketplace/` `merchant-product-import-marketplace`, Impor data card `marketplace_products`,
  permission `catalog.edit`, audit `products.marketplace_imported`): the Seller Center product file (header row found
  among the first 15 rows, Indonesian/English `HEADERS`, instruction rows skipped) → products; a variation "Hitam,41"
  (or Variasi 1 / 2 columns) is varian + size (`split_variation`: one part = size when it looks like one, else a varian
  in "All Size"), made through `variant_groups` and keeping the file's SKU. Matched by SKU Induk, a size's SKU, then name;
  a match gets prices and new sizes, never a stock change. Stock is set for new items only (`set_quantity` "opening"
  before the books start; after, no cost price → no stock, said in the plan). A row without SKU gets one, and its order
  code `[Tanpa SKU: …]` is saved as `SkuAlias`. `plan` writes nothing; `apply` is all or nothing. Not yet checked against
  a real downloaded product file.
- **Rekonsiliasi marketplace and Saldo penjual** (2026-12-04; `channels/recon.py`, `channels/wallet.py`,
  `channels/recon_views.py`, pages Marketplace › Rekonsiliasi marketplace `/books/marketplace/rekonsiliasi/` (`?toko=`,
  `?month=`) and `.../rekonsiliasi/<channel>/saldo/` (wallet history import; `.../saldo/buat/` makes the account);
  permission `channels.income` to change, `books.view` to read; audit `channel.wallet_set` / `channel.wallet_imported`;
  Impor data card `wallet`; tests `tests/test_marketplace_recon.py` with the worked example). A marketplace releases an
  order's money into the seller wallet, not the bank, so each shop gets its own e-wallet money account "Saldo <platform> ·
  <shop>" (`wallet.ensure_wallet`, set as `SalesChannel.payout_bank_account`; the income import now defaults to that
  account when none is chosen). The wallet history file (keyword headers, Indonesian/English; failed/pending rows
  skipped) is planned without writing (`plan`) then booked (`apply`, all or nothing): order income → `import_income` into
  the wallet (fees = paid − released; "sudah" when the income report already booked it), withdrawal → Kas & bank
  **transfer** wallet → chosen bank (what bank reconciliation matches 1:1), ads → 6410–6440, fee/penalty → 6130,
  compensation → 7200, anything else waits for a chosen account. Each non-income row is booked once
  (`CashTransaction.reference` `mw-<hash>`). The file's last balance is compared with the wallet's book balance. The
  recon page shows per shop Terjual → Dana dilepas → Belum cair → Saldo penjual → Ditarik ke bank (with "cocok di
  mutasi bank"), Dana belum cair (days waited to today), withdrawals and fees above 30% of the order.
  `controls.marketplace_unreleased` warns about orders sold `LATE_DAYS` (14) ago with no release. **Not yet checked
  against a real Shopee or TikTok wallet export.**
  **Ads** (2026-12-04, `AdsTests`): an income-file column with "iklan" / ads / GMV Max is the deduction
  `ChannelOrderIncome.ads` (migration `channels/0016`; in `FEE_FIELDS`, so gross released, the tax pack and the sales
  export stay whole) and is booked to the marketplace's Iklan account 6410–6440 (`income._fee_breakdown(platform)`),
  never to a fee account. `sales_report` sums `FEES_WITHOUT_ADS` because its `ads` comes from the ledger (never twice);
  the "biaya tidak wajar" list uses `fees_without_ads`. The recon page's Iklan panel (`recon.shop_ads`, `_ads_panel`):
  ads taken out of releases + paid from the shop's wallet + the rest of the Iklan account (bank, card; the shop's when it
  is the marketplace's only shop, else shown as shared), % of sales, ROAS, dana dilepas setelah iklan.
  With one shop chosen (`?toko=`) the panel adds "Iklan 6 bulan terakhir" (`recon.ads_trend`, `build` per month).
  **Cocokkan otomatis** (`bank.auto_match`, `AutoMatchTests`): a statement line is matched only when it has exactly
  one open ledger line of the same amount within `AUTO_DAYS` (3) and that ledger line has no other candidate; anything
  ambiguous stays for a person. Run by the bank page button (action `auto`, audit `bank_statement.auto_matched`), after
  every statement import, and by `wallet.apply` for the withdrawals it books (`done["matched"]`).
  **For UMKM on Starter** (2026-12-04, `StarterTests`): every page of the flow is in the Marketplace group, so Starter
  opens it; the pages link to no locked page (`full_books` hides the Kas & bank links; the withdrawal list then says
  matching is in Akuntansi lengkap), and a test scans the Marketplace pages' links with `path_open`. "Cara pakai"
  (`recon.guide`: pesanan → penghasilan → akun saldo → riwayat saldo, ticked from data, gone when all done) heads the
  page. "Catat iklan yang dibayar sendiri" (dialog, `merchant-marketplace-ads`, `recon.record_ads`: Kirim uang from the
  chosen account to the marketplace's Iklan account, idem scope `marketplace_ads`, audit `channel.ads_recorded`) replaces
  any trip to Biaya operasional. The wallet import offers "+ Rekening bank baru…" (made on booking) and asks for it at
  once when the company has no bank but "Kas & bank utama" (1100).
  **Saldo from the Shopee API** (2026-12-04, `ShopeeWalletApiTests`; **not yet run against Shopee**): a connected Shopee
  shop (`wallet.api_ready`) gets "Ambil dari Shopee" (dates, max 90 days) on the wallet import:
  `ShopeeAdapter.fetch_wallet` reads `get_wallet_transaction_list` in 15-day windows, `shopee_api.wallet_transactions`
  keeps completed rows, drops a withdrawal created and cancelled, and words the type (`WALLET_TYPES`) so
  `wallet.classify` reads it like a file; then the same `plan` / `apply`. Rows carry Shopee's transaction id
  (`extra["txid"]` → the `mw-` key), so the API never books one twice; mixing API and file for the same days could,
  so use one source per shop. A connected TikTok Shop / Tokopedia shop gets the same button
  (`TikTokAdapter.fetch_wallet`: `/finance/202309/withdrawals`, successful WITHDRAW rows only, id `tw-<id>`; its
  settled orders reach the balance through the income sync). `wallet.api_ready` / `api_label` go through
  `connectors.for_channel`.
  **Rekonsiliasi per pesanan** (2026-12-12, user: "continue the development for … reconciliation";
  `channels/order_recon.py:build`, page `/books/marketplace/rekonsiliasi/<channel>/pesanan/` `merchant-order-recon`
  (`?month=`, `dasar=jual|cair`, `status=masalah|<status>`, `q`, `hal`, `format=csv`), "Cocokkan per pesanan" on each
  shop card; tests `tests/test_order_recon.py` with the worked example). One row per order of the shop sold (by order
  time) or released in the month: dibayar pembeli, retur (credit notes), seharusnya cair = paid − returns − the
  Kalkulator harga table's `fee_pct` on the goods value − fixed fee − the buyer's ongkir − PPh 22, dana cair =
  `net_released` + ads taken out of it, selisih. Status worst first: `batal` (released for a cancelled / fully returned
  / voided order), `kurang` (gap below −max(Rp1.000, 3% of goods)), `telat` (unreleased ≥ `LATE_DAYS`), `belum`,
  `lebih`, `cocok`. Reads only; the estimate guides a claim in Seller Center.
  **Beranda** (`recon.todo_items`, added to "Perlu tindakan" for anyone with `channels.income`, Starter too): marketplace
  orders not released after `LATE_DAYS`, and (full books only, since matching needs Kas & bank) withdrawals not on
  the bank statement after `LATE_TRANSFER` days, both linking Rekonsiliasi marketplace.
- **Shopee "Income sudah dilepas" file** (2026-12-10, read against the real Sept/Oct 2026 downloads, which stay out of
  the repo because they hold buyer names; tests `ShopeeIncomeFileTests` in `tests/test_marketplace_income.py`):
  `parsers/income.parse_income` reads every sheet and takes the first with income headers (the file opens on Summary;
  Penghasilan has two group-label rows above the titles, `_header`), keeps only "Order" rows of "Lihat berdasarkan"
  (`LEVEL_WORDS`; the "Sku" rows repeat the order's figures), nets Shopee's shipping credits off the courier cost
  (`SHIPPING_CREDIT_WORDS`), reads "Isi Saldo Otomatis" as ads, ignores Kode Voucher / Pro-rata columns, and refuses a
  file whose Total Penghasilan does not equal Summary "Total yang Dilepas" (`_control`). **A refund to the buyer is a
  return, never a fee**: `IncomeRow.refund`; `income.import_income` refuses the order until its `EXCESS_PLATFORM` credit
  notes cover it (`_platform_credits`), then settles only payment − returned (payout line `returned`, accepted by
  `payouts._match`), so 1300 is credited once by the note and once by the payout for the rest.
  The refused orders are also `summary["refunds"]` (order, refund, recorded, missing, invoice): the upload page lists
  them in `#refund-waiting` with "Catat retur" (`merchant-return-start?q=<order>`) instead of an error line each
  (2026-12-14; Devan's October file had 2 of 64 orders with a refund). **Rekonsiliasi marketplace's Cara pakai**
  (`recon.guide(store, full_books=)`) now starts with "Tentukan tanggal mulai" (Saldo awal; full books only) and has
  "Cocokkan SKU" after the orders (no unresolved `UnmappedSku`).
- **What an income report says is booked exactly, or refused by name** (2026-12-24, audit steps 1-2, `docs/reconciliation-audit.md`;
  tests `tests/test_payout_safety.py` with made-up data). `parse_income` keeps the sign (`_charge_signs`: the column's usual sign
  is a charge, the odd one a fee given back); `import_income`: owed = net + fees + PPh 22 always (`other_fee` may be negative:
  released above the sale, or itemised above what was kept, both warned), a release below zero is booked
  (`payouts._match` line `exact`), one order's rows of one day are added, two identical rows refuse that order, and a
  settlement that cannot be booked on its order (a second one on another day, or money for a cancelled / returned order) is an
  error (`_extra`) until a `MarketplaceAdjustment` with the order number as `reference` and the same amount exists. An
  order's figures are saved only with their payout. **Several shops on one marketplace**: Impor pesanan asks which
  (`services.channel_for_import`, field `shop`, `?toko=` preselects). **Return photos are private** (`ReturnRequest.photo` in
  `private_storage_callable`, streamed by `merchant-return-photo`); on S3 private files sit under `private/` without an ACL
  (the bucket refuses ACLs) and the server's role needs `private/*`. An import job that ends or stops keeps no rows
  (`OrderImportJob.orders`, `InvoiceBatchJob.rows`). A new table holding a company's data goes in `rls.TABLES` / `CHILDREN`.
  **Second round, same day**: Rekonsiliasi per pesanan never judges a cut from the built-in guess (`rates.source == "default"` →
  status `tarif` "Belum bisa dicek", no expected / gap) and weighs each item's category fee (`order_recon._fee_pct`); the wallet
  import counts identical rows of a day (the n-th is booked when n are in the books) and lets a second settlement of an order wait
  for an account; `import_income(seconds=)` stops in time (`summary["left"]`, the same file goes on); Tokopedia and TikTok Shop
  share one file, so `services.shops_on` treats them as one family; error alert emails back off an hour when refused, and
  `integrations.email.reachable` drops reserved domains (.test, example.com). **Penjualan per outlet** (`pos/outlet_report.py`,
  `/books/pos/laporan/`, tests `tests/test_pos_outlet_report.py`): register sales per outlet, cashier, payment method and day.
- **File impor** (2026-12-24, audit M1; `channels/import_files.py`, `import_file_views.py`, models `ImportedFile` / `ImportedRow`
  (migration `channels/0024`), `/books/marketplace/import/file/`; tests `tests/test_import_files.py`): every order and income file
  is kept as uploaded in private storage (one per shop, kind and sha256; a re-upload only counts `uploads`), with one row per
  file row (sheet, number, order number, no buyer data). Parsers fill `MarketplaceOrder.rows` / `IncomeRow.sheet` + `line`; a new
  parser must too. `sources(channel, numbers)` feeds the links on Rekonsiliasi per pesanan. Order files are seen with
  `channels.manage`, income files with `channels.income`. "Hapus isi file" deletes the contents and keeps the rows; downloads and
  removals are logged. A storage failure is logged and never stops the import. Not kept yet: wallet files, the sales sheet.
- **Settlement lines** (2026-12-24, audit M2; `channels/settlement_lines.py`, `ChannelOrderIncome.lines` JSON (migration
  `channels/0025`, `None` = settled before lines were kept); tests `tests/test_settlement_lines.py` with the worked example): every
  deduction keeps the report's own name and sign (`IncomeRow.lines`: name, kind, amount; files and API). A money column no word
  list knows (`MONEY_WORDS`) is kind `unknown`: still booked in `other_fee`, but named in an import warning and shown as
  "Belum dikenal". Lines + "Tidak dirinci di laporan" = fees + PPh 22, always. Shown per order and per name (`#potongan`) on
  Rekonsiliasi per pesanan and in its CSV. Lines never change what is booked. A new income source must fill `lines`.
- **One order, the same product on two lines**: loops over `InventoryAllocation` go through `inventory._sharing_levels`, else each
  line writes the shelf from its own old copy and one is lost (found 2026-12-24, `SameItemTwiceTests`).
- **Kartu stok & persediaan, roadmap phase "Now"** (2026-12-10, user: "make sure the transaction is correct"; tests
  `tests/test_stock_value_by_item.py` with the worked example, `PostgresInvoiceStockRaceTests` in
  `tests/test_postgres_concurrency.py`): **every movement carries its cost**. A sale's commit freezes the line's cost
  (`inventory.frozen_cost`: the size's own, else the product's, saved on `OrderItem.unit_cost`) and stamps it on the movement,
  so the HPP `cost_of_goods` books and the card's keluar value are one figure; opening stock typed before the books
  (`set_quantity` "setup", Impor produk CSV, `record_opening_balances`, `stock.count_item` opname) carries the cost price
  known then (before, the card valued it at today's average and drifted by the difference). New checks:
  `controls.inventory_by_item` (`inventory_reports.value_by_item`: each item's movements at their cost against its count at
  average cost, listing the items that differ; movements older than this change are valued at today's cost, shown as INFO)
  and `controls.sale_cost_tie` (a sale's movement cost equals its line's HPP). Two invoices for the last unit: exactly one
  is made (PostgreSQL test). Background jobs that move stock are already idempotent by their own key (recurring by template
  and date, holds by order, imports by order number). Not built yet: phases Next (Posisi stok at book value, drill from
  Neraca, card per warehouse; nota debit for sizes and Penyesuaian covering minus were built 2026-12-10) and Later (cost pool per warehouse).
- **Inventory roadmap "Next" and sales fixes** (2026-12-10; tests `PositionAtBookValueTests` and `QuotePriceTests` in
  `tests/test_stock_value_by_item.py`, `tests/test_recurring_variants.py`): **Posisi stok per tanggal is worth what its
  movements were worth** (`stock_position` sums `ledger_delta x MOVE_COST`, the Kartu stok figure, so a later change of the
  cost price no longer moves a past date; `cost` is the average on that date). The Buku besar of 1400 / 1450 links Per
  barang, Mutasi persediaan and Kartu stok. **Quotes and sales orders fill a blank price** like the invoice form
  (`sales_views._goods_lines(customer=)`: the customer's price list, else the size's or product's catalog price; a typed 0
  stays 0), before they saved Rp0. **Recurring invoices may repeat a size** (`RecurringInvoiceItem.variant`, migration
  `tax/0030`; each run takes that size's stock and cost through `create_sales_invoice`). Still not built in sales: a
  serial number chosen on a sale (a lot is chosen since 2026-12-10), POS phases 3-4.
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
- **A hand-kept sales book goes in as the person meant it** (2026-12-10, user: "the product needs to be working… do not
  make the client troublesome"; read against the owner's real `docs/Stock Keluar.xlsx`, which was refused whole
  before; tests `test_a_hand_kept_book_goes_in_as_the_person_meant_it`, `test_a_sale_word_typed_wrong_is_still_a_sale`).
  `sheet_import._fill_gaps` per sheet, each change listed in the notes after upload (`FIX_NOTES`): a row with an item
  but no buyer and no channel (same date or none) is the next item of the order above; in a sheet named after a month
  (`sheet_months`: "November", "Juni-Juli") a date Excel turned around (02/11 → 11 Feb) is swapped back, a year the
  fill handle counted up (14/11/2027) goes back, and a date still outside the sheet takes Shopee's yymmdd from the No.
  Pesanan; an empty or "00:00:00" date takes the row above's (a date typed wrong is still refused); empty Jumlah = 1;
  channel but no name → "Pembeli <saluran>"; no buyer and no channel, or no name and a remark "ke gudang" / "kirim
  ke" → status "Tanpa pembeli" (skipped, listed: goods sent to a warehouse or mitra); a name without channel →
  status "Tanpa saluran" (skipped unless chosen); a remark row without SKU, Jumlah or amount is left out. A sale word
  typed wrong ("Slaes", "Penjulan") is a sale (`status_choice.sheet_guess`: same letters, or one off on 7+ letters;
  "Sample" never). Unknown SKUs get a clearer message, and a code missing its first letters is suggested when only
  one catalog SKU ends that way (`suggest_sku`). Checked: the raw file read this way matches the hand-corrected
  `Stock Keluar - rapi.xlsx` on 937 of 938 lines (the last is a "Shopee x" channel the person held back).
  **Background runs no longer stall**: a Buat banyak invoice or marketplace import job that runs out of its 45 s goes
  back to `queued` (it stayed `running` and waited `STALE_AFTER` between passes).
- **Mesin rekonsiliasi bank & Pusat rekonsiliasi** (2026-12-20, user: "the reconciliation engine number 1";
  `accounting/recon_engine.py`, `recon_center.py`, models `BankMatchLine` / `BankRule` (migration `accounting/0051`),
  page Kas & bank › Pusat rekonsiliasi `/books/accounting/rekonsiliasi/` `merchant-recon-center` (`books.view`), tab
  "Aturan mutasi" on each rekening's reconciliation; tests `tests/test_recon_engine.py` with the worked example).
  A statement line may now stand for **several ledger lines** (`bank.match_group`: `matched_line` = the first, the
  rest `BankMatchLine`; they must add up exactly). **Every "refused once matched in bank reconciliation" check calls
  `bank.is_matched(**JournalLine lookup)`**, never `BankStatementLine.objects.filter(matched_line…)`, so a grouped
  line counts too; `open_ledger_lines` leaves both out. The reconciliation page offers per line, besides the
  one-line suggestions: groups of 2-4 open ledger lines adding up (`ledger_groups`, ±7 days, nearest 18), open
  **invoices** (`invoice_candidates`: numbers quoted in the description, one owing exactly the amount, or 2-4 of
  one buyer adding up) → "Terima & cocokkan" (`receive`: one `receive_payment` receipt, oldest first, the rest as
  customer credit, matched in the same transaction), open **bills** likewise → "Bayar & cocokkan" (`pay`: `pay_bill`
  per bill; more than owed refused; the `bill_payment` approval threshold and maker-checker refuse it), a manual
  tick list "Gabungkan beberapa baris pembukuan", and **rules** (`BankRule`: every word in the description,
  direction, account (never a control or money account), auto or only offered; "Ingat untuk mutasi berikutnya" on
  "Catat & cocokkan" saves one). Foreign-currency invoices and bills are left to their pages. `auto_reconcile`
  (Cocokkan otomatis and every statement import / feed import through the page) does only what needs no choice:
  unique ledger pairs, then a quoted invoice or bill (bills only with a person, never from the Brick feed worker,
  which also runs it) owing exactly the amount when no recorded ledger line of that
  amount is near (a recorded payment is never paid twice), then auto rules. **Pusat rekonsiliasi**: per money
  account the last bank balance, books, unmatched on each side since statements started and the **selisih belum
  terjelaskan** = bank balance − (books + unmatched bank lines − unmatched book lines) on the statement date (≠ 0 =
  a missing or doubled line), the `RECON_CHECKS` from `controls`, a score, links to the marketplace and sales recon.
  **Short and long payments** (2026-12-20, "go"; tests `test_pph_held_back_*`, `test_a_transfer_fee_*`,
  `test_the_bank_fee_on_a_bill_payment`): `_gaps` offers one invoice paid short by **PPh the buyer held back**
  (the gap equals `PPH_RATES` x (subtotal − discount) to the rupiah: 2%, 1,5%, 10%, 0,5%, 4%; `receive(withheld=)`
  → the receipt's `withheld`, booked to 1520) or by a **transfer fee** (gap ≤ `fee_cap` = min(Rp30.000, a quarter
  of what is owed), only for a quoted document or the only one that close; `receive(fee=)` records the receipt for
  the whole and a Kirim uang to 8100 Biaya administrasi bank, both matched to the bank line), and a bill paid with
  the bank's fee on top (`pay(fee=)`). These are never done by `auto_reconcile`; the server re-checks that what is
  owed − PPh − fee equals the bank line. **Running balance**: `recon_center.running_breaks` walks the bank's own
  balances (previous + lines since = this balance, both orders within a day tried) and lists each break (a missing
  line or a file imported twice): a fail on Pusat rekonsiliasi, a notice on the rekening's page and a Beranda row
  (`todo.py`; the unmatched-lines row now opens Pusat rekonsiliasi).
  **Excel statements** (2026-12-20, `ExcelStatementTests`): `bank.parse_statement` reads an .xlsx (`_statement_rows`:
  the first sheet with the statement's titles; real dates and numbers turned into the CSV text the reader expects,
  `_excel_cell`) as well as a CSV; titles are compared without "(IDR)" and trailing colons (`_head`); an old .xls is
  refused with "simpan sebagai .xlsx".
- **Posisi uang** (2026-12-10, user: "calculate the cash on hand"; `accounting/money_position.py:build`, page Kas & bank ›
  Posisi uang `/books/accounting/bank/posisi-uang/` `views_money.merchant_money_position`, `books.view`; tests
  `tests/test_money_position.py` with the worked example). Reads only: Kas & bank (money accounts that are neither a POS
  drawer nor a shop's wallet), Laci kasir (`PosRegister.cash_account`), Saldo penjual marketplace (a money account set as
  `SalesChannel.payout_bank_account`), Tertahan di marketplace & gateway (ledger 1300 + 1200, itemised by
  `payouts.outstanding_by_provider`, `marketplace_costs.owed_by_marketplace`, open selisih; any rest shows as "Belum
  terinci"), EDC/QRIS 1210, Piutang (aging, overdue part), Utang (open bills, due ≤ 7 days). `in_hand`, `soon` (without
  chasing a customer) and `net`.
- **Laba per pesanan** (2026-12-10, user: "reconcile all the shopee, tiktokshop margin"; `channels/order_profit.py`,
  page Marketplace › Laba per pesanan `/books/marketplace/laba/` `profit_views.merchant_order_profit` (`?period=`,
  `start/end`, `channel`, `status=rugi|tipis|untung`, `q`, `sort=tanggal`, `format=csv`), open to Starter; tests
  `tests/test_order_profit.py` with the worked example). One row per invoice issued in the period (void and opening
  out), every channel on one basis: penjualan bersih (lines − invoice discount) + ongkir ditagih − retur (credit notes
  on that invoice, whenever issued, before PPN) − HPP (`OrderItem.unit_cost` less restocked cost) − potongan
  marketplace (income report without ads, else the sheet's `MarketplaceSaleCost`, else **estimated** from
  `margin_guard.rates_for` and marked *) − ongkir dibayar (the sheet's Expense "Ongkir <number> · …"). `channels` sums
  the rows per channel (so channel = sum of its orders) and takes ads from the ledger (`reporting.ad_spend`), worst
  margin first. A sale with both an income report and a sheet cost is flagged `double` (cut booked twice). Losses
  first; tipis = margin < `THIN_PCT` (5%). `reporting.sales_report` now also counts a sheet sale's
  `MarketplaceSaleCost` as fees (it showed sheet marketplace sales without a cut). Note: `sales_report` is
  order-based and leaves out orders still `pending` (credit invoices); Laba per pesanan is invoice-based.
  **Fees in the month of the sale** (2026-12-10; `MarketplaceFeeAccrualTests` in the same file): `period_accruals.
  accrue_marketplace_fees` (in `run`, so `run_books`) books at each open month end from `ACCRUE_FROM`
  `("mp_fee_accrual", "YYYY-MM")` 6110 / 2310 for `order_profit.unbooked_cut` (marketplace sales of the month with no
  sheet cost and no income released by the month end, estimated on the sale less returns credited by then) and
  reverses it the next day (`mp_fee_accrual_reversal`), so the real cut on release is never counted twice; trued up
  (both reversed, posted again) when the estimate changes while the month is open. **`controls.marketplace_double`**
  warns when one marketplace order number has two live invoices (sheet and order file; `AUTO-` and `~` numbers
  ignored) or a sheet sale's `MarketplaceSaleCost` sits beside an income report (cut booked twice).
- **Kalkulator harga marketplace** (2026-12-06, user: "to retain their margin and avoid going bankrupt";
  `channels/margin_guard.py`, `margin_views.py`, page Marketplace › Kalkulator harga `/books/marketplace/harga/` (`?mp=`,
  `?status=loss|thin|nocost|ok`, `?format=csv`), model `MarketplaceFeeProfile` (migration `channels/0018`), permission
  `channels.income` to change, `books.view` to read, audit `marketplace.fees_saved`; tests `tests/test_margin_guard.py`
  with the worked example). Platforms Shopee, TikTok Shop, Tokopedia, Lazada, Blibli (Blibli has no import yet). The
  cut per marketplace: admin/komisi, program & layanan, transaksi, afiliasi, iklan (% of the price), a fixed fee per
  order, PPh %, target margin; from the company's table, else rough `DEFAULTS` shown as "perkiraan". **Tarif nyata**
  (`real_rates`): what released orders of the last 90 days actually lost (`ChannelOrderIncome` / goods value =
  order total − shipping), shown beside the table, "Pakai tarif nyata" copies it. Price = (HPP + fixed) ÷ ((1 − PPh −
  margin) ÷ (1 + PPN) − cut), rounded up to Rp100 (`price_for`; margin 0 = harga impas); PKP: price includes PPN, margin
  on the DPP. Every active product / size is checked at its average price actually sold on that marketplace (else the
  catalog price): Rugi / Tipis / Tanpa HPP / Aman, losses first. Beranda (`recon.todo_items`) warns about products that
  **sold at a loss** in the last 90 days (`losing_sales`, only what sold, so it stays quick). The quick calculator's
  script mirrors `price_for`. **Tarif acuan** (2026-12-07, `MarketplaceFeeDefault`, migration `channels/0019`, page Konsol partner › Tarif
  marketplace `/platform/tarif-marketplace/` `platform-marketplace-fees`, superuser only, platform log
  `settings.marketplace_fees`): the partner's table per marketplace; `rates_for` = company's own → partner's (source
  `partner`) → `DEFAULTS`. A company whose own table is older than the partner's change sees it
  (`partner_newer`) and "Pakai tarif acuan" (`action=use_partner`, keeps its PPh and target). **Biaya admin per
  kategori** (`MarketplaceCategoryFee`, panel `#kategori`, `action=categories` with `cat_<id>`, empty = follow the
  table): `for_product` takes the nearest category up the tree with a fee; `check_catalog` and `losing_sales` use it.
  Tests `PartnerTableTests`, `CategoryFeeTests`. Not built: pushing prices to the API, a Blibli import.
- **Flash sale & kampanye marketplace** (2026-12-11, user: "cater the needs if there is a flash sale from the shopee
  tiktokshop and others"; `channels/flash_sales.py`, `flash_views.py`, models `MarketplaceFlashSale` /
  `MarketplaceFlashSaleItem` (migration `channels/0020`), pages Marketplace › Flash sale & kampanye
  `/books/marketplace/flash-sale/` and `.../flash-sale/<id>/`, `channels.income` to change, `books.view` to read, audit
  `flash_sale.*`; tests `tests/test_flash_sales.py` with the worked example). A campaign is one shop, a window, an extra
  programme fee % and items pasted as `SKU; harga flash sale; kuota` (variant SKU / barcode / alias; a parent with sizes
  refused; all or nothing). It **books nothing**: its orders come through the usual import / API. **Before**: `check`
  prices each item against the Kalkulator harga table + the programme fee (category admin fee too): laba per unit,
  margin, harga impas, Rugi / Tipis / Aman / Tanpa HPP; and the quota against free stock (less reservations and open
  minus) **plus every other live campaign whose window overlaps** (any shop), "kurang n". **During**: with "Jaga kuota
  dari toko lain" on, `push_stock_updates` tells the company's *other* API shops free stock less the running campaign's
  unsold quota (`held_for_campaigns`, `pushed_stock`); its own shop gets the full stock; a cancel or the end gives it
  back. **After**: `results` = that shop's order lines of the items with the marketplace order time in the window
  (cancelled/refunded out, API holds shown as "diproses"): units vs quota, average price vs campaign price, HPP,
  estimated cut + PPh, profit, margin, per day before (14 days) vs during; the real per-order cut is on Laba per pesanan
  (linked). A past campaign may be entered afterwards to see its results; a cancelled one is closed. Beranda
  (`recon.todo_items`) warns about campaigns starting within 7 days or running with items under harga impas or quota
  over stock. **On the Dasbor analisis and in the short menu** (2026-12-12, user: "what about the flash sale, what
  happened to the latest"): "Flash sale & kampanye" is in `CORE["Marketplace"]`, and the Dasbor's Penjualan section
  has a card `#flash-sale` from `flash_sales.latest` (campaigns running now with results so far, else the one that
  ended last, plus the next one with its price check; cancelled never; `LatestCampaignTests`). Separate from the storefront's own "Produk flash sale" (`catalog.FlashSaleProduct`, Promosi). Not built:
  pushing campaign prices or quotas to the marketplace API. **Campaign file** (2026-12-12, `parsers/campaign.py`
  `parse_campaign_items`, pure; "Baca file" on the campaign page, action `upload`, max 5 MB; `CampaignFileTests`): a
  Seller Center campaign sheet or the seller's own (.xlsx/.csv, titles found in the first 15 rows, Indonesian/English:
  SKU variasi before SKU induk, harga flash sale / deal price, stok kampanye / promotion stock; "Batas pembelian",
  "Stok saat ini" and "Harga normal" never taken) fills the paste box for checking; nothing is saved until "Simpan &
  periksa"; rows without SKU or price are skipped and counted. **Not yet checked against a real campaign file.**
  **Campaign tools** (2026-12-12, `CampaignToolTests`): "Salin kampanye" (`flash_sales.copy`, action `copy`: shop,
  fee, Jaga kuota, note and every item with price and quota into a new window; normal price = today's; audit
  `flash_sale.copied`); "Naikkan ke harga impas" in the loss notice (`raise_to_break_even`, action `break_even`, upcoming
  or running only, items without a cost left alone; audit `flash_sale.raised_to_break_even` with old → new; the
  marketplace price is still changed by the person); "Unduh CSV" (`?format=csv`, `_campaign_csv`: SKU; Harga kampanye;
  Kuota first, as a Seller Center sheet asks, then the check and, once started, the results).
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
- **A payment key belongs to one company** (2026-12-12, found driving the Shopee import into a second company):
  `PaymentTransaction` is unique on (provider, external_id, kind) across companies, and `confirm_payment` used
  `update_or_create`, so the same marketplace order number imported into a second company moved the first
  company's payment (sale entry, payout) into the other's books. `reconciliation.own_external_id` gives the second
  company's payment the key `<id>~<store id>`; `payouts._match` looks for both. Test
  `SameOrderNumberInTwoCompaniesTests`. Any new lookup of a payment by `external_id` must try both keys.
- **A cancelled order gets no invoice** (2026-12-12): `tax.services.NOT_INVOICED` (cancelled, payment_failed,
  returned); `issue_invoice_for_order` refuses them, the invoice list's "Belum diterbitkan" tab and "Terbitkan
  semua" leave them out, and the row shows "Pesanan dibatalkan" without a Terbitkan button (a cancelled Shopee
  order sat there and one press would have booked it as a sale). `CancelledOrderGetsNoInvoiceTests`.
- **Marketplace orders are dated by the marketplace's order time** (`MarketplaceOrder.placed_at` /
  `paid_at`, read by each parser; applied in `channels/services.py:apply_marketplace_dates`), never
  by the import day: the order, its payment, its journal entry (`ledger.redate_payment`) and its
  invoice follow it, and re-importing the same file corrects older imports. A new parser must set
  `placed_at`. Marketplace fees are split by charge into accounts 6110–6150 (`ledger.FEE_ACCOUNTS`,
  `Payout.fee_breakdown`); a missing invoice is issued later by the books worker.
- **PPh 22 collected by a marketplace (PMK 37/2025, 0,5% of gross turnover) is tax, never a fee**: the income-report parser
  reads it into `ChannelOrderIncome.pph22` (headers "PPh 22", "pajak penghasilan", "withholding tax"; such a column is
  never taken as the amount released) and `income.pph22_account` books it in the payout entry to 6990 Beban PPh final
  under PPh Final UMKM (it settles part of the month's 0,5%: `MonthlyTax.marketplace_pph22`, `pph_to_deposit`, used by
  the tax page and the tax calendar) or to 1525 PPh 22 dipungut marketplace under the general rates (a credit in the SPT
  Tahunan, `fiscal.worksheet["marketplace_withheld"]`). `controls.marketplace_pph22_tie` checks 1525.
  **Paket pajak marketplace** (`channels/marketplace_tax.py:build`, page Pajak › Pajak marketplace at `/books/tax/marketplace/`,
  Excel `exports.marketplace_tax_workbook`; tests `tests/test_marketplace_tax.py`): per shop, sales by invoice date (DPP,
  PPN, retur) and payouts by release date (fees by kind, PPh 22, money to the bank), what was sold but not yet released,
  every order, and what to fix before handing the month over (orders without invoice, invoices without income report,
  unmapped SKUs, products without cost, month not closed).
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
- **Pesanan is the website's queue** (online shop, manual, POS, TV, reseller). Orders imported from a
  marketplace file or sold on shopee/tokopedia/tiktok_shop/lazada are hidden there
  (`orders/scope.py`) because they already live in Invoice penjualan, the channel recap and the
  books; a switch shows them. New lists of "orders to fulfil" must use `website_orders(store)`.
  `manage.py clean_orders` reports empty import batches, duplicate imports and look-alike orders
  (`--apply` removes only the empty batches, never orders).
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
- **Impor supplier and Impor tagihan pembelian** (built 2026-11-27; both are cards on Impor data).
  - Where: `accounting/supplier_import.py`, `bill_import.py`, `views_imports.py`; pages `/books/accounting/suppliers/impor/`
    and `/books/accounting/bills/impor/`; permission `books.edit`; idem scope `bill_import`; migration `accounting/0034`
    (`Supplier.code`, `Supplier.payment_terms_days`); tests `tests/test_purchase_imports.py`.
  - Suppliers: columns `kode_supplier, nama, kontak, telepon, email, alamat, npwp, termin_hari, catatan` (Accurate's
    vendor list names are mapped by `ALIASES`). Matched by code (Accurate "V.00001"), else by name, and updated, never
    doubled; an empty cell keeps what is saved. One bad row stops the whole file.
  - Bills: rows `no. tagihan; supplier; tanggal; jatuh tempo; SKU atau keterangan; jumlah; harga; diskon; PPN; catatan`;
    one bill per supplier + number, made by `create_bill`. A SKU line is goods (1400); any other text is a cost line on
    the account chosen on the page. "Terima barang" (ticked by default) runs `receive_bill`, so the goods reach the shelf
    with the bill. PPN is per bill, or 11% when asked; an empty due date comes from the supplier's terms.
  - Refused: a bill number the supplier already has. Unknown supplier names are added.
  - Accurate's purchase invoice layout (VENDOR NO continuing rows, EXPENSE columns as cost lines) is read by column name.
    **Not yet checked against a real Accurate file.**
- **Accurate receipts and "biaya lain"** (built 2026-11-27).
  - Settlement discount: Accurate's TOTAL DISCOUNT (one per receipt) or our 9th paste column "Diskon" (per row) becomes a
    credit note per invoice, reason `discount` "Diskon pelunasan" (`receipt_import._discount_note`, PPN backed out of the
    amount). It is spread over the receipt's invoices in order, up to each balance; more than the balance is refused.
  - Expenses on item rows: in Accurate's invoice file an expense may share a row with an item, so `invoice_rows` reads
    it on every row. A name matching `SHIPPING_WORDS` is the invoice's ongkir (4200); any other becomes an invoice line
    under that name. The imported total therefore equals Accurate's.
- **Impor buku kas** (2026-12-03, user priority: records from simple apps before Accurate; `accounting/cash_import.py`,
  page Kas & bank › Impor buku kas `/books/accounting/bank/impor/`, `views_cash_import.py`, model `CashCategory`
  (migration `accounting/0038`), Impor data card `cash_book`, idem scope `cash_import`; tests `tests/test_cash_import.py`).
  A cash book from a simple app or Excel (columns by name: Tanggal, Keterangan/Catatan, Masuk/Pemasukan, Keluar/
  Pengeluaran or Jumlah + Jenis/sign, Kategori, Rekening, Kontak; paste `tanggal; keterangan; masuk; keluar; kategori;
  rekening; kontak`) becomes Terima uang / Kirim uang through `bank.record_cash_transaction`. Each (direction, category)
  is mapped once to a non-cash account (`suggest` by code, name, then `KEYWORDS`) and remembered; nothing is made while a
  category has no account. A row already imported (same account, date, direction, amount, note, contact:
  `CashTransaction.reference` = `bk-<hash>`) is skipped. Money in mapped to 4100 is warned (no invoice, stock or HPP).
  **Transfers** (`CashTransferTests`): a category may point at another money account ("Transfer ↔ BCA", choices from
  `account_choices`; suggested by `_transfer_suggestion` from words like tarik tunai / setor / top up, never the rows'
  own account). Such a row is a Kas & bank Transfer (out: from its account; in: into it), fingerprinted by the pair of
  accounts, date and amount, so the same transfer written on both accounts is one transfer and the second row shows
  "sisi lain transfer".
- **Our own import templates; no other product named on screen** (user decision 2026-12-13: "remove the name
  accurate, generate and differentiate the template as our own"; `apps/shops/import_templates.py`, tests
  `tests/test_import_templates.py`). Every import downloads one Excel workbook built by `import_templates.workbook`:
  the import's own sheet first (titles in row 1, **empty** below, 2000 rows formatted: text for SKU / NPWP / phone /
  dates, `#,##0` for amounts; required titles `#0b6fb8` white, optional `#bfe8fb`, a comment each), then "Contoh"
  (examples, never read) and "Petunjuk" (`{PLATFORM_NAME} · Template …`, version, rules, column table); workbook
  properties carry the system's name. `TEMPLATES`: suppliers, customers, bills, receipts, products, trial_balance
  (No. Akun, Nama Akun, Tipe Akun, Debit, Kredit), opening_stock, opening_ar / opening_ap (paste pages: fill, copy,
  paste; the title row is skipped by `opening_paste`), cash_book. Download `merchant-import-template`
  `/books/impor/template/<key>/` (permission per template; `?format=csv` = titles + examples); the old named template
  URLs call it. The penjualan template stays `tax/sales_template.py`. Impor data cards say "Template Excel
  {platform} · …" (`import_hub` formats `{platform}`; `"@key"` in a card = our template) and the badge "Template" is
  shown as "Template <PLATFORM_NAME>". **No screen, message or template names Accurate** (or any other product):
  old systems are "pembukuan lama" / "sistem lama"; the readers still accept those systems' column names silently
  (aliases stay), and code comments may still name them. A new import adds a `Template` here.
- **Impor data and Bulan marketplace** (2026-11-26; `channels/import_hub.py`, `channels/marketplace_month.py`,
  `channels/hub_views.py`, pages `/books/impor/` and `/books/marketplace/bulan/`; tests `tests/test_marketplace_month.py`).
  Each card has its own line icon (`import_hub.ICONS`, drawn for Patuhdata, 24 × 24 stroke) and source badges
  (`SOURCES`, `source_badges`): a badge shows the official logo only when the file is put in
  `static/img/marketplaces/<name>.svg|png|webp` (e.g. shopee.svg, tiktok-shop.svg; see the README there), else the name.
  Impor data lists every import as a card (what it does, files accepted incl. Accurate, template, last run from
  `AuditLog` / `ImportBatch.imported_at`), only those the person may use and the plan opens; a new import gets a card in
  `import_hub.CARDS`. Bulan marketplace shows per active shop five steps (pesanan, invoice, penghasilan, cek selisih,
  tutup bulan) with ok/warn/todo and the button that fixes each, figures from `marketplace_tax.build`. Reads only.
  **Shopee API connector** (`channels/shopee_api.py`, built 2026-12-02, tests `tests/test_shopee_api.py`; **not yet run
  against Shopee**: needs the platform's partner app keys, sandbox first). **Partner keys live on the dashboard**
  (2026-12-02, `channels/partner_keys.py`, page Platform › Integrasi `/platform/integrasi/`, superuser only, fields on
  `PlatformSettings` (migration `shops/0040`), secrets encrypted with `integrations.secrets`, shown only as "…1234", an
  empty box keeps the saved one; "Uji kunci ke Shopee" calls `get_shops_by_partner`; tests
  `tests/test_platform_integrations.py`). Shopee: Partner ID + key + Live tick (sandbox/live host); TikTok Shop: App key,
  App secret, Service ID (stored only, connector not built). Nothing typed there falls back to `SHOPEE_PARTNER_ID` /
  `SHOPEE_PARTNER_KEY` / `SHOPEE_API_HOST` / `TIKTOK_*` in settings. Never read `settings.SHOPEE_*` directly: use
  `partner_keys.shopee()`. Pengaturan › Integrasi lists each company's marketplace shops with their connection
  (Terhubung / Siap dihubungkan / Menunggu kunci / Impor file) and a Hubungkan link to the channel page's `#api` card. Open Platform API v2, HMAC-SHA256 signing. A company
  connects its shop on the channel page ("Hubungkan Shopee" → Shopee → `merchant-shopee-callback` with a signed
  `state`), tokens encrypted on `SalesChannel.credentials` and refreshed before expiry. The worker
  (`process_outbox`: `pull_channel_orders`, `push_stock_updates`) pulls by update time through
  `services.pull_one_channel`, which imports with `states=IMPORT_FINISHED` (same rule as files: Selesai = sale,
  batal/retur takes it back, in progress waits; TO_RETURN waits, a return is recorded with Retur / tukar). "Ambil
  produk Shopee" (`match_items`) fills `ChannelListing.external_item_id` / `external_sku_id` by SKU so stock can be
  pushed (`update_stock`). Shopee field names are read only in `order_from_detail`. **Income from the API** (2026-12-02): the
  shop picks "Dana cair Shopee masuk ke" (`SalesChannel.payout_bank_account`, migration `channels/0013`);
  `services.pull_income` (hourly from the worker, at once on "Sinkron sekarang"; cursor `last_income_sync_at`, 2-day
  overlap) reads `get_escrow_list` + `get_escrow_detail` (`shopee_api.ESCROW_FEES` maps Shopee's fee names; anything
  unnamed lands in other_fee) and books through the same `income.import_income` as the Penghasilan file (idempotent
  per order). **Holding stock for orders in progress** (`channels/holds.py`, `MarketplaceHold`, migration
  `channels/0014`): a paid, unfinished order seen through the API reserves its free units (`reserve` movements,
  source `marketplace_hold`; no money, no on-hand change); finishing (the import then takes the stock), cancelling or
  returning releases them, and any import of the order (file too) releases first.
  **Returns from the API** (2026-12-04, `services.pull_returns`, `SalesChannel.last_return_sync_at`, migration
  `channels/0017`; tests `test_accepted_returns_are_credited_once` (Shopee) and
  `test_returns_the_marketplace_finished_are_credited_once` (TikTok); **not yet run against either**): hourly from the
  worker, at once on "Sinkron sekarang", the last 30 days of returns are read (`ShopeeAdapter.fetch_returns`:
  `get_return_list`, statuses ACCEPTED / COMPLETED / REFUND_PAID; `TikTokAdapter.fetch_returns`: `returns/search`,
  finished statuses, one line item per unit) as `{order: {sku: units}}` and each imported order goes through
  `lifecycle.apply_partial_returns`, the file's rule: one `EXCESS_PLATFORM` credit note at what the buyer paid,
  restocked when the sale took stock, units already credited never again. An order not imported yet waits; if the
  order later turns "returned", `take_back_sale` voids the note before the invoice. Not built yet: webhooks (push).
  **TikTok Shop API connector, also for Tokopedia** (2026-12-04, `channels/tiktok_api.py`, `channels/connectors.py`,
  tests `tests/test_tiktok_api.py`; **not yet run against TikTok Shop**: needs the app's keys). Partner API 202309:
  sign = HMAC-SHA256(secret, secret + path + sorted params (no sign/access_token) + JSON body + secret), the exact
  signed body is sent (`encoded_payload`), token in header `x-tts-access-token`, `shop_cipher` on every shop call.
  "Hubungkan TikTok Shop" → `services.tiktokshop.com/open/authorize?service_id=&state=` (signed state, salt
  `tiktok-connect`) → the app's fixed Redirect URL `merchant-tiktok-callback` (`/books/marketplace/tiktok/callback/`,
  shown on Platform › Integrasi) → `connect` trades the code and takes the ID-region shop's id and cipher. Orders:
  `orders/search` by update time (`order_from_api`: one line per SKU from TikTok's per-unit line items, original price,
  seller discount = order discount, buyer shipping after discount: the file import's rule); income: statements →
  statement transactions (`STATEMENT_FEES` → the income fields incl. ads and PPh 22) into `payout_bank_account`;
  stock: `products/{id}/inventory/update`; "Ambil produk TikTok Shop" (`match_items`). `adapter_for` gives
  `TikTokAdapter` to tiktok_shop and tokopedia shops; the channel page's API card and actions (`api_*`, old `shopee_*`
  still accepted) serve both through `connectors.for_channel`.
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
- **A reseller is a mitra** (a `ConsignmentPartner`, added by the person in Mitra; no partner is built in), not a sales channel. Its prices live in
  `PartnerProductPrice` ("Harga mitra" on a product) and are read through
  `settlements/pricing.py:partner_price` (own list, then the general `ab_shop_price` field, shown as "Harga mitra", then retail);
  `OrderItem.effective_ab_shop_price`, settlements and the invoice form all use it. On the one invoice
  form, "Jual ke mitra" prices the lines from that list, fills the mitra's contact, and records an
  order with `consignment_partner`, type `reseller_sell_in`, billed on this invoice (so a settlement
  never bills it again). A settlement only takes that mitra's unbilled orders. Courier and resi are
  stored on the order and print on every invoice document.
  **Rekening mitra and one payment for many documents** (built 2026-11-27).
  - Where: `settlements/partner_account.py`; pages `/books/mitra/<id>/rekening/` (`partner-statement`, reuses
    `tax/customer_statement.html` with `doc_title`) and `/books/mitra/<id>/terima/` (`partner-receive`,
    `partner_receive.html`); tiles and a "Tagihan terbuka" table on the mitra page; permission `settlement.manage`; idem
    scope `partner_payment`; audit `partner.payment_received`; tests `tests/test_partner_account.py`.
  - What a mitra owes: invoices whose order carries `consignment_partner` (any end buyer; opening invoices excluded),
    plus settlements from "Sudah ditagih" on. `open_items` lists both, oldest due first (`OpenItem.key` is `i<id>` or
    `s<id>`).
  - Statement: `customer_statement.invoice_events` (pass `events=` to `build`) plus the settlements and their payments.
    Its closing balance equals the open total (pinned by the tests).
  - One payment (`receive`): one transfer, with allocations that must add up to it exactly and never exceed a balance
    (no credit is left with a mitra). The invoice part is one ordinary `CustomerReceipt` (payer = the mitra's name,
    `keep_rest=False`), so voiding it reopens those invoices. Each settlement part is a `SettlementPayment` with the same
    reference and `SettlementPayment.receipt` set, and `tax/receipts.void_receipt` voids those parts too (same
    transaction; any refusal stops the whole void).
  - Voiding a settlement payment (`settlements/services.void_payment`, button "Batalkan" in Riwayat pembayaran on the
    settlement page; migration `settlements/0005`; audit `settlement.payment_voided`): the row stays with `voided_at`,
    `voided_by`, `void_reason`; its `("settlement_payment", id)` entry is reversed (strict); `amount_paid` is summed
    again from the live payments and the status follows (Lunas → Dibayar sebagian → Sudah ditagih). Refused on a
    Closed settlement or when the entry is matched in bank reconciliation. A part linked to a receipt is voided only
    through that receipt. The backlog poster skips voided payments (else it would book them again), and the
    statement leaves them out.
- **Customer segments filter by where they buy and where they live** (`channel`, `location` in the
  segment, so broadcasts can use them too). A place is the order's city/province, else the marketplace
  buyer's (Tokopedia hides addresses but gives city and province), else the address text; every typed
  word must match. Marketplace buyers waiting for approval are included whenever those filters are on.
- **Charts are drawn in HTML/CSS with one hue** (blue = magnitude; identity by label, not colour) and
  a hover tooltip (`data-tip`). Never put a Django float in `style="width:{{ x }}%"`: the Indonesian
  locale prints a decimal comma and the bar loses its width; use `|stringformat:"s"`.
- **Ad spend per marketplace** (2026-12-03, `tests/test_sales_overview.py` `AdSpendTests`): expense categories 6410 Iklan
  Shopee, 6420 Iklan Tokopedia, 6430 Iklan TikTok Shop, 6440 Iklan Lazada (in every chart through `EXPENSE_CATEGORIES`;
  6400 Iklan & promosi stays for ads not tied to a channel). `reporting.ad_spend` reads them from the ledger for the
  period (closing entries left out); `sales_report` adds `ads`, `after_ads`, `after_ads_pct` per channel (a channel with
  ads and no sales gets a row) and `totals["general_ads"]` / `after_all_ads`; Laporan semua channel shows Iklan and
  Setelah iklan, the CSV too. Under the Ke mitra filter own ads are left out. The cash book import suggests them
  ("iklan shopee", "topads", "tiktok ads", "lazada ads").
- **Mitra vs bukan mitra** (2026-12-01, `tests/test_mitra_split.py`): the invoice filter takes `jenis=mitra|non`
  (`invoice_filters.MITRA_KINDS`: order has / has no `consignment_partner`), combined with `channel` ("Shopee + Ke mitra"),
  shown as the "Penjualan" chip row on Invoice penjualan (counts follow the chosen channels; exports and Pesanan share
  it). Filters only, no comparison panel (user decision): the same Semua / Ke mitra / Bukan mitra choice is on Rekap
  per channel (`invoice_recap(jenis=)`, kept by `_period_bar.html keep_jenis` and the CSV), Laporan semua channel
  (`sales_report(jenis=)`) and Analitik penjualan (`apply_filters` + `_margin(jenis)`); shown once the company has a
  mitra sale (`report_views._has_mitra`).
  **On Invoice penjualan the rows are always there** (2026-12-15, user: "the user wanted to see the channel, mitra with
  the channel"; `test_the_list_always_offers_channel_and_mitra_and_hides_the_rare_shortcuts`): Channel lists Shopee,
  TikTok Shop, Tokopedia, Manual and the company's channels even at 0; Penjualan and Mitra show once the company has
  any mitra, each mitra counted within the chosen channels. The shortcut row keeps Banyak invoice, Draft, Impor Excel,
  Impor pesanan marketplace and Ekspor; the rest (Rekap per channel, Piutang, Nota kredit, penawaran, berulang, Jejak
  audit) sit under "Lainnya".
- **Analisis › Ukuran & varian terlaris** (2026-12-11, user: "which size 42, 41, 40 has the most sales… like Power BI
  or Metabase… toggle daily, weekly, monthly… below the dashboard"; `channels/size_analysis.py:analyze`,
  `report_views.merchant_size_analysis`, `/books/analisis/ukuran/` `merchant-size-analysis`, templates
  `size_analysis.html` + `_size_analysis_body.html` (htmx), CSS block "Analisis ukuran & varian" `sa-*`, `reports.view`;
  tests `tests/test_size_analysis.py` with the worked example). A sidebar section **Analisis** right under Beranda (in
  `CORE` and `STARTER_GROUPS`; new analysis pages go there). Reads issued invoice lines of every channel (draft, void and
  opening invoices out); units in base units, omzet before PPN and before the invoice discount; returns = credit-note
  lines dated in the period. Lihat per Ukuran (variant `attributes["Ukuran"]`, else the last part of an older
  "Hitam / 41" name, else `Product.size`, else "Tanpa ukuran") / Warna-varian / Produk / Channel; Hitung unit or omzet;
  trend Harian / Mingguan (Monday) / Bulanan (a daily view over 92 days becomes weekly); clicking a row focuses the
  trend on that key (`pilih`); ranking with porsi, harga rata-rata, retur, vs the same span before, stok now and
  "stok cukup" (days at this pace); a key × time heatmap (top 15, one blue ramp); "Urutan ukuran" sorts 39 < 40 … and
  S < M < L (`size_order`); CSV. One hue only (blue = magnitude). Books nothing.
- **Analisis suite** (2026-12-11, user: "create functions for analysis as a whole so I can sell this as SaaS";
  `channels/insights.py`, `report_views.merchant_analysis(page)` + `ANALYSIS_TABS` (tab strip
  `_analysis_tabs.html`, tag `analysis_tabs` keeps period and channel), shared `_analysis_filter.html` /
  `_analysis_script.html`, CSV on each; tests `tests/test_insights.py` with the worked example). Pages under
  `/books/analisis/`: **produk/** (ABC by net sales A 80% / B 15% / C, gross profit from
  `sales_detail.build(group="barang", channel=)`, change vs the span before, stock and days of cover, "stok tidak laku"
  at cost), **pelanggan/** (RFM quintiles over the whole history to the end date → Juara, Setia, Potensial, Baru,
  Perlu perhatian, Berisiko, Tertidur, Hilang with advice; 12-month cohort retention), **waktu/** (weekday x hour; the
  hour is the marketplace order time, else when the invoice was typed, only if on the sale's date: an order made by
  `create_sales_invoice` sits at 12:00 of its date, so never read `Order.created_at` as an hour), **keranjang/**
  (product pairs on one invoice, min 2 together, invoices over 30 products left out, A→B %, lift). "Analitik penjualan"
  moved into the Analisis group. `sales_detail.invoices` now also leaves draft invoices out and takes `channel=`.
  **Ringkasan analisis** `/books/analisis/` (`insights.overview`: one figure from each page, cards linking to it,
  weekly chart with the 4-week forecast) and **Prakiraan & restock** `/books/analisis/restock/` (`insights.restock`,
  `?dasar=28|56|91&lead=&cover=&status=habis|segera|aman|berlebih`: speed per item net of returns, stock + open
  purchase-order units, run-out date, order = ceil(speed x (lead + cover)) − stock − on order, valued at cost; trend =
  second half of the base vs the first; weekly forecast = the base's average, seasonal when possible (below); items without a stock
  record are left out); worked examples in `tests/test_insights.py`. Links to full-package pages (Usulan pembelian,
  Penjualan rinci) show only with `full_books`. **Seasonality** (2026-12-11, `insights.seasonality`, `?musim=1|0`,
  default on, chip "Musim" shown only with a year of history; test `test_restock_follows_last_years_pattern` with
  the worked example): with sales a year ago (52 weeks, same weekdays) the coming lead + cover days use the base speed
  x last year's ratio of those days to its base (`factor`, 0,3-3, two decimals), so "Saran pesan" and "Habis sekitar"
  follow Harbolnas / Lebaran peaks; each of the 4 forecast weeks is the base average x that week's ratio a year ago
  (Ringkasan's and the email's "perkiraan 4 minggu" too). One ratio for the whole company (per item is too sparse).
  A new analysis page: service in `insights.py`, entry in `ANALYSIS_PAGES` / `ANALYSIS_TABS`, a URL, a sidebar link.
  **Laba per channel** `/books/analisis/channel/` (`insights.channel_profit`: `order_profit.channels` now vs the span
  before; kept sales, HPP, marketplace cut, ongkir, profit, ads from the ledger, after ads, margin, ROAS; `?pilih=<code>`
  shows the waterfall penjualan → setelah iklan). **Ringkasan mingguan** (`channels/digest.py`, model `AnalysisDigest`,
  migration `channels/0021`, panel `#ringkasan-mingguan` on Ringkasan analisis, permission `analysis.digest` (admin,
  manager), audit `analysis.digest_set` / `analysis.digest_sent`; email `emails/analysis_digest.html`, max 10
  recipients, the 7 days before the send day; `run_books` sends due ones once a day (`digest.run_all`); "Bagikan lewat
  WhatsApp" is a wa.me link with the same text). **Monthly and with the pack attached** (2026-12-11, migration
  `channels/0022`: `AnalysisDigest.frequency` weekly/monthly, `attach_xlsx`, `attach_pdf`; panel "Ringkasan lewat
  email"): monthly is sent on the 1st for the whole month before (`digest.month_before`, `is_due`); the Paket analisis
  Excel / PDF of the same period is attached (`digest.attachments` → `analysis_export.collect/workbook/pdf`); test
  `test_monthly_digest_with_the_analysis_pack_attached`. **Tampilan tersimpan** (`_analysis_views.html`, in the shared filter):
  filters saved per page in the browser (`localStorage` `pd-analysis-views:<path>`, max 20). Tests in `tests/test_insights.py`.
  **Paket analisis** (Ringkasan analisis `?format=xlsx|pdf`, `channels/analysis_export.py`: `collect` reads every page's
  service once, `workbook` = 8 sheets, `pdf` = weasyprint of `merchant/analysis_pack_pdf.html`; audit
  `analysis.pack_exported`; download links take the live filters through `[data-an-export]`).
  **One Analisis page** (2026-12-11, user: "combine within the one page of analisis page"): the sidebar shows one entry
  "Analisis" under Beranda (`Group(single=True)`: renders the first link only, no section heading; the other links stay
  in `NAV` so nav_access, the plan lock and sites still judge them, are rendered as hidden `.nav-find` for the menu
  search, and light the one entry). **Five subjects** (2026-12-11, user: "rangkum all the analisis even from the sales
  analisis… simplified"): `ANALYSIS_TABS` = Ringkasan · Penjualan (Tren & channel = Analitik penjualan, Laba per
  channel, Jam & hari ramai) · Produk (ABC & margin, Ukuran & varian, Dibeli bersamaan) · Pelanggan (Segmen & retensi)
  · Stok (Prakiraan & restock); a subject with several analyses shows them as pills (`sa-subtabs`). Analitik penjualan
  uses the shared analysis filter (`_analysis_filter.html`, with the Ke mitra / Bukan mitra row) and the analysis
  periods: `report_views._analytics_params` turns 7/30/90 hari, 12 bulan into dates for `analytics.analyze` (its Excel
  too); "Filter aktif" leaves out what the filter card already shows. Ringkasan analisis has one card per analysis in
  tab order, including channel terbaik (`channel_profit` best after ads, channels at a loss) and asal pembeli
  (`insights._top_province`, share of all omzet). A new analysis page goes in the group's links and in a subject of
  `ANALYSIS_TABS`.
  **Dasbor analisis** (2026-12-11, user: "one dashboard analytic for all… find the variant product that sells a lot…
  filters that can be toggled"; `channels/dashboard.build` via `insights.variant_dashboard`, `/books/analisis/dasbor/`
  `merchant-analysis-dashboard`, templates `analysis_dashboard.html` + `_analysis_dashboard_body.html` +
  `_dash_bars.html`, CSS block `dash-*`; tests `VariantDashboardTests` in `tests/test_size_analysis.py`). The first tab
  ("Dasbor") and what the sidebar's Analisis entry opens. One row per sold SKU (variant, else product): tiles, trend,
  Ukuran / Warna / Produk / Channel bars, a warna × ukuran matrix, "Perlu diisi ulang" (under 14 days of stock), and
  Varian terlaris (top 25, CSV has all). **Every filter is on the dashboard** (2026-12-11, user: "the customer can just
  filter from this"): search produk/SKU (`q`), Kategori, Produk, Warna / varian and Ukuran (dropdowns listing only
  what sold under the other filters: `colour_choices` / `size_choices`, applied after reading the lines), Pelanggan
  (buyer name or customer, typed), Dijual dari (`gudang` = `Invoice.warehouse`, shown with 2+ warehouses), Penjualan
  Ke mitra / Bukan mitra (`jenis`, shown when the company has a mitra sale), Stok (`stok` = menipis < 14 days / habis
  / aman: narrows the variant table and its CSV only, tiles keep every variant), Periode, Channel, unit/omzet, grain;
  all except Stok also narrow the returns. "n saringan aktif" + Reset (`active`). The filter card is not redrawn by
  htmx, so the body sends `_dash_picks.html` (Warna, Ukuran) and `_dash_state.html` again with `hx-swap-oob` on an
  htmx request only. **Laba kotor and provinsi** (2026-12-11, user: "improve the product to become go-to SaaS"): each
  line's HPP is the cost booked with the sale (`OrderItem.unit_cost` of its order, same product and size;
  `dashboard._with_cost`, order ids in chunks of 2000), so every row, bar, cell and tile has `cost` / `profit` /
  `margin`; "Laba kotor" is a third measure (`dashboard.MEASURES`, `WEIGHTS`) that ranks by profit; "Untung atau rugi
  per varian" lists variants sold below cost; units sold without a cost price are counted (`no_cost`) and warned.
  Before the marketplace cut, courier and ads (those are on Laba per channel). Provinsi pembeli = the order's
  province, else the marketplace buyer's (`_province`: one spelling, "DKI Jakarta"; empty = "Tanpa provinsi"),
  filtered in Python like warna / ukuran, with its own bars. **The Produk dropdown lists only products sold under
  the other filters** (`_product_choices`), never the whole catalogue (a client with thousands of SKUs got a huge
  page); Produk, Warna, Ukuran and Provinsi are all in `_dash_picks.html`. The table shows the SKU under the product
  name and the average price as the Omzet cell's tooltip (CSV keeps both, plus HPP, Laba kotor, Margin, Unit tanpa
  harga pokok), so it fits 1440px. A company with no sale yet (`first_sale`, `_ever_sold`) sees a start guide (Impor
  pesanan marketplace, Impor penjualan dari Excel, Buat invoice) instead of zero tiles; on phones the dropdowns sit two
  per row. The query count does not grow with the number of sales (pinned by
  `test_queries_do_not_grow_with_sales_and_a_new_company_gets_a_start_guide`). **Metabase-style layout** (2026-12-11, user: "I don't understand your analytics… like Metabase, dropdown
  filters… show the data for most sales and the most analytics"): every filter is one dropdown in one grid (Periode
  is a select of the presets with "Pilih tanggal…" showing Dari / Sampai, Channel, Kategori, Produk, Warna, Ukuran,
  Provinsi, Pelanggan, Dijual dari, Penjualan, Urutkan dari = measure); "Per" (grain) and "Stok" sit in their
  panels' headers and join the form with `form="an-form"` (`_analysis_script.html` finds fields through
  `form.elements`). Body: five tiles (Omzet, Unit, Laba kotor, Transaksi with rata-rata per transaksi, Pembeli with
  how many came back; each with ▲/▼ vs the span before, `changes`), "Yang perlu Anda tahu" (`dashboard._findings`:
  up to seven sentences), **1. Penjualan terbanyak** (eight ranked cards, top 6 each: produk, varian, ukuran by
  value, warna, pelanggan (`breakdowns["buyer"]`: customer, else the typed buyer name; clicking sets `pelanggan`),
  channel, kategori, provinsi), **2. Analisis** (trend, untung/rugi, matrix, perlu diisi ulang), then the table
  "Semua varian yang terjual". **One page for every analysis** (2026-12-11, user: "can it be combined within one page… simplified and dynamic
  but easy to read"; supersedes the "1. / 2." sections above): the Dasbor has no tab strip; after the tiles a sticky
  bar (`dash-jump`) jumps to five sections, each with "→" links to its detail pages: **Ringkasan** (findings),
  **Penjualan** (trend, Channel terlaris, Laba per channel table from `insights.channel_profit`), **Produk** (4-column
  `dash-board`: Produk terlaris double width with **full names, never truncated**, varian, ukuran, matrix, warna,
  kategori; untung/rugi; "Lihat semua n varian" folds the table), **Pelanggan** (biggest buyers, provinces, Kelompok
  pelanggan = RFM segments from `insights.customers`), **Stok** (Perlu dipesan = habis / segera habis from
  `insights.restock`, Perkiraan 4 minggu). The detail-page panels come from `insights.dashboard_panels` (period and
  channel only; computed in the view, not in `dashboard.build`, so its query-count test is unchanged). Header: "Kirim
  rutin lewat email" (Ringkasan's digest panel) and Unduh (CSV, Paket analisis Excel / PDF via `data-an-href`). The
  detail pages show "← Kembali ke Dasbor analisis" and one row of "Analisis rinci" pills (`_analysis_tabs.html`).
  **A click opens the item** (2026-12-11, user: "if clicked I can see the customers and stuff"): rows of the cards,
  the matrix, the channel table, the loss list and the variant table carry `data-detail="field[,field]"` +
  `data-value`, which opens a right-hand panel (`<dialog id="dash-drawer">`, fetched from the same URL with
  `?detail=<fields>&dv=<values>`, `report_views._dashboard_detail`, `_dash_detail.html`): the item under the page's
  filters (`dashboard.build` with that filter set): figures, a mini trend, Pelanggan (up to 20 with transactions and
  last purchase, linked to the customer page), Produk, Varian, Channel, Provinsi (the drilled field left out), a
  buyer's "Terakhir membeli" with "Lihat invoice", and "Saring seluruh halaman dengan ini" (`window.pdAnalysisSet`).
  Every card has "Lihat semua n →" / "Rincian →" (`detail=list&dv=<product|variant|size|colour|buyer|channel|
  category|province>`, `DETAIL_LISTS`: the full ranking, each row opening its own panel; `_breakdown` keeps
  `all`). Filter pills and Reset still use `data-set`. Tests `test_a_click_opens_the_item_*`. **Clothing view** (2026-12-11, user: "baju S, M, L,
  colour magenta… S can have many colour, how should it be viewed"): a size's panel opens with "Warna di ukuran S"
  (`breakdowns.colour` under that size), a colour's with "Ukuran untuk warna Magenta" in size order
  (`size_split`), a product's or province's with the warna × ukuran grid; the main page's matrix is the same view
  for everything sold. The variant card names its product only when more than one product sold.
  **Any retail, not only fashion** (2026-12-11, user: "how do you know Hitam / 41 is universal… I want this to be
  retail friendly"; `RetailVariantTests` in `tests/test_size_analysis.py`, a coffee shop with Ukuran 250 g / 500 g /
  1 kg and Gilingan Biji / Bubuk): a variant's own columns beyond Varian / Warna / Ukuran (`variant.attributes`:
  Bahan, Rasa, Gilingan…, `dashboard._extras`) get a "<kolom> terlaris" card each (up to `EXTRA_CARDS` = 3) and the
  "Atribut lain" filter (`atribut=Gilingan=Bubuk`, `_attribute`); the grid's rows and columns are chosen (`baris` /
  `kolom` = warna, ukuran or `a:<kolom>`, selects shown with 3+ axes; only axes that hold values; no colours →
  first own column × Ukuran); Warna / Ukuran cards and dropdowns hide when nothing sold has them, and "Tanpa
  ukuran/warna" is left out of those rankings with "n unit tanpa … tidak dihitung"; sizes sort by amount
  (`size_order` `UNITS`: 250 g < 500 g < 1 kg, 100 ml < 1 L; letter sizes upper-cased, amounts keep "250 g"); a
  variant is named from the parts it has (`dashboard.variant_name`: "Bubuk / 250 g", never "Tanpa varian / …") and
  opens by its id (`data-detail="varian"`, filter `varian=<id>`, hidden field in the form, pill "Varian …");
  `colour_of` / `size_of` split an older "Hitam / 41" name only when the variant has no attributes.
  **Kurva ukuran & ukuran putus** (2026-12-11, user: "universal, but mainly fashion, especially shoes";
  `channels/size_runs.py`, panel `#kurva-ukuran` in the Dasbor's Stok section, `_dash_runs_table.html`, side panel
  `_dash_run_sizes.html`; `SizeRunTests` in `tests/test_size_analysis.py` with the worked example). Per **artikel** =
  product × colour (no colour: the product), under every Dasbor filter, from the same invoice lines, stock = free
  units now (`stock − reserved`) of each active size: units per size and their share (the size curve), sell-through
  = sold ÷ (sold + stock), and a **seri** (`?seri=6|12|24`, select in the panel header, default 12) splitting N pieces
  over the sizes by share with largest remainder (`size_runs.seri`); under `MIN_UNITS` (6) sold it says "data masih
  sedikit". **Ukuran putus**: a size with no free stock that sold in the period while the artikel still holds other
  sizes; listed biggest risk first (share of the artikel's sales × units). Clicking an artikel opens its side panel
  (`produk,warna`) with one row per size; "Lihat semua n artikel" is `detail=list&dv=artikel`. Shown only when
  something sold has a size (`has_size`). Downloads: Unduh › "Kurva ukuran per artikel (CSV)" (`?format=csv&view=ukuran`,
  `report_views._size_runs_csv`, one row per artikel and size) and the Paket analisis Excel's sheet "Kurva ukuran"
  (`analysis_export.size_run_sheet`, only when something sold in sizes). Books nothing.
  **Cross-filter**: any element with `data-set="field[,field]"` +
  `data-value="a[|b]"` in an analysis body sets those filters (hidden input, select or radio; clicking the same value
  again clears it), handled once in `_analysis_script.html`.
- **Analytics margin comes from `channels/reporting.py:sales_report`** (the one margin source). It warns
  when marketplace fees were not imported and when sold products have no cost price: never show a
  margin without those warnings.
  **Per kategori** (`sales_report(...)["categories"]`, `_categories`; panel and "CSV per kategori" (`?format=csv&view=kategori`)
  on Laporan semua channel `/books/sales/laporan/`; tests `CategoryTests` in `tests/test_sales_overview.py`; built
  2026-11-27): one row per main category with its sub-categories as paths below ("Langsung di X" for products in the main
  category itself, shown only when sub-categories are used too), and "Tanpa kategori" last. Revenue is the line value
  (mitra price for a mitra's sale) before the order-level discount, so the categories add up to `totals.gross` and HPP to
  `totals.cogs` (pinned); the footer subtracts the order discount to reach the channel table's net sales. Marketplace fees
  are per order, so the category margin is **before fees** and says so; products sold without a cost price are counted
  per category (`missing_cost`) and warned about. Exports (`merchant-customers-export`, `merchant-sales-analytics-xlsx`)
  take the same query string as the screen they come from; their buttons read the live form.
- **Internal control** (see `accounting/approvals.py`, `accounting/attachments.py`, `shops/audit.py`):
  `accountant` is a read-only role (`_require_roles` lets it through on GET for pages that allow
  viewer or finance, never on POST; screens treat it as `viewer`). Above a per-store threshold, bill
  payments, expenses, manual journals and invoice or bill voids become an `ApprovalRequest` that a
  different admin, manager or finance user must approve; it then runs as the requester, and a store
  with no other approver is never blocked. A new money action must call `approvals.required(...)`
  before it posts. Every detail page shows its history (`shops/audit.trail`, so log new actions with
  `shops.audit.log`) and bills, journals, cash transactions and invoices take attachments.
  Fraud checks (duplicate bills, unusual expenses, big manual journals, back-dated entries, voided
  paid invoices) live in `accounting/controls.py`.
- **The manual journal form** (`accounting/views.py:merchant_journal_new`) keeps what was typed after a refusal, carries an
  `idem` key, and takes one optional attachment that is validated before anything is booked.
- **Budgets and cost centres** (`accounting/budgets.py`): actuals are read from the ledger, cost-centre
  actuals from `JournalEntry.cost_center`, so a posting that should count for a centre must pass it.
- **Accrual basis, month-end accruals** (`accounting/period_accruals.py`, run daily by `run_books`; tests
  `tests/test_period_accruals.py` with both worked examples; 2026-12-04, user asked "make sure this is accrual"). Two
  costs that were only booked when paid are accrued at each open month end from `ACCRUE_FROM` (Nov 2026; earlier months
  were paid the old way and would count twice): **PPh Final UMKM** `("pph_final_accrual", "YYYY-MM")` 6990 / **2155
  Utang PPh final** for `monthly_tax(...).pph_to_deposit` (trued up, reverse + post, while the month is open; the deposit
  is a Kas & bank payment on 2155, the cash import suggests it; `controls.pph_final_payable` warns after the 15th), and
  **loan interest** run but unpaid `("loan_interest_accrual", "<loan>:YYYY-MM")` 8200 / 2310, reversed the next day
  (`loan_interest_reversal`), the installment payment books the whole interest as before. Known accrual gaps (not
  built): deferred tax (PPh badan itself is booked, see Bukukan PPh badan), marketplace fees from
  the income report/API are booked on the release date, with an estimated month-end accrual for the sale month since
  2026-12-10 (`accrue_marketplace_fees`, see Laba per pesanan), and goods on a surat jalan are revenue only when invoiced (their cost waits in 1410, so the margin matches).
- **Bukukan PPh badan** (2026-12-04, `tax/income_tax.py`, panel "Bukukan PPh badan" on SPT Tahunan, permission `tax.edit`,
  audit `tax.income_tax_booked` / `tax.income_tax_unbooked`; tests `tests/test_income_tax.py` with the worked example): companies
  on the general rates book the worksheet as `("pph_badan", year)` on 31 Dec: Dr 9100 Beban pajak penghasilan (PPh
  terutang), Cr 1520 (buyer-withheld), 1525 (marketplace PPh 22), 1530 PPh 25 dibayar di muka (the typed credits; PPh 25
  is paid through Kas & bank on 1530, the cash import suggests it), Cr 2157 Utang PPh 29 or Dr 1540 Klaim lebih bayar.
  `fiscal.worksheet` adds 9100 back, so its commercial profit is before tax and booking never moves its own base. A
  changed worksheet → "Bukukan ulang" (reverse + post, strict; refused in a closed year: book before Tutup tahun).
  `controls.income_tax_booked` (last year: INFO until 30 April, then WARN; WARN when stale or 1530 negative). The full
  statements show it as Beban pajak penghasilan. Deferred tax is not computed.
- **Setor PPN** (`tax/spt.settle` / `unsettle`, panel "Setor PPN di pembukuan" on SPT Masa PPN, permission `tax.edit`,
  audit `tax.ppn_settled`; tests `tests/test_ppn_settlement.py`; 2026-12-04, found by keeping FY2025 like an accountant):
  `("ppn_settlement", "YYYY-MM")` debits 2100 by the masa's keluaran, credits 1500 by masukan + kompensasi used (never
  above keluaran) and the bank by the kurang bayar; a lebih bayar stays in 1500. `spt.keluaran` / `masukan` leave these
  entries and their reversals out (before, booking January's deposit in February made SPT Februari wrong).
  `controls.ppn_settled` warns (PKP only) for a masa past its lapor deadline without one. The year-end reports also
  changed: `closing.first_year` skips a year holding only a Saldo awal without revenue/expense lines (a 31 Dec cut-off
  no longer asks to close the year before), `reports.balance_sheet` lists accounts by code (bank first), the quarter
  workbook's Neraca compares with the previous quarter end and the audit pack's with the previous year end
  (`exports.balance_sheet(compare=)`), and Excel headers print `TaxProfile.legal_name`.
- **Laporan keuangan lengkap** (2026-12-04, user asked for "the full report like the IPO company"; `accounting/full_statements.py`,
  page Laporan Keuangan › Laporan keuangan lengkap `/books/accounting/laporan-keuangan-lengkap/` (`?year=`, `?kerangka=sakep|sak`,
  `?format=pdf`), `views_books.merchant_full_statements`, `templates/merchant/full_statements.html`, button on Tutup buku;
  audit `report.full_statements_exported`; tests `tests/test_full_statements.py`). Listed-company layout (PSAK 201 captions):
  cover, surat pernyataan direksi (blank), laporan posisi keuangan current / non-current (loan split into the principal due
  within 12 months), laba rugi by function with PPh final apart and OCI, perubahan ekuitas, arus kas **direct** (loans
  gross in / out), numbered catatan (only notes with content: aging, inventory roll-forward by source document, fixed-asset
  movement, loans, tax), and a Lampiran "Tinjauan internal" (ties ledger vs registers, `controls` results, ratios, swings
  > 25%, manual journals, what is still missing). Every page says **DRAFT · BELUM DIAUDIT**: it never shows an auditor's
  opinion (only a KAP gives one). Two years only when the earlier year has entries other than the Saldo awal (`has_prev`),
  else the prior column is the saldo awal. Amounts on statements use `|acct` (negatives in parentheses). Not computed:
  employee benefit liability (PP 35/2021), PPh badan / deferred tax, related parties (placeholders in the notes).
- **Tutup bulan** (2026-12-23; `accounting/month_close.build`, page Tutup buku & kontrol › Tutup bulan
  `/books/accounting/tutup-bulan/` `merchant-month-close` (`?month=YYYY-MM`, default last month), CORE, `books.view`;
  tests `tests/test_month_close.py`): one month as seven steps for a person without an accounting background (penjualan
  per marketplace shop, pembelian & biaya & gaji, bank statement per account, stok, pemeriksaan + penyusutan, pajak
  from the tax calendar, kunci). Rows are `todo` (holds the step), `info` (advice: no statement yet, no opname, a
  shop never used, income still within 14 days after the month) or `ok`; a step with only advice reads "Belum dicek,
  tidak wajib". Reads only, joins the existing services; the lock is `merchant-ledger-lock` with `next=month`, and
  its button (here and on Tutup buku) is hidden for a month already locked, since pressing it moved the lock back.
  Stok and pemeriksaan are as of today, said on the page. **Checks stay quick**: `stock_audit` asks one grouped query
  per kind (it asked one per item: 6.500 queries for 6.000 sizes) and `invoice_open_balance` prefetches payments and
  credit notes; `QuickChecksTests` pins it. Beranda mentions an open last month from the 5th
  (`todo.CLOSE_FROM`). Every sidebar page of the books has its `PAGE_HELP` text; a new link needs one (tested). `booked_by_invoice` reads `payment_transactions.all()`: prefetch it.
- **Year-end closing** (`accounting/closing.py`): `close_year` posts one `("year_close", year)` entry on
  31 Dec that zeroes revenue and expense into Laba ditahan 3300 and locks the books through that day;
  years close in order, never the current year, and only an admin reopens the newest one (the entry is
  reversed, not deleted). Reports pass `exclude_closing=True` to `account_balances`, so a closed year
  still shows its profit; only the trial balance shows 3300. Any new report that sums revenue or expense
  over a range must do the same. `controls.year_close_tie` fails when a closed year's profit changes.
- **Excel exports** (`accounting/exports.py`): a workbook uses the same service as its screen (never a
  second query) and writes real numbers with a rupiah format. A new report gets an entry in `REPORTS`.
- **Coretax XML** (`tax/faktur.py:xml_document`, button "XML Coretax (uji dulu)" on SPT Masa PPN): `TaxInvoiceBulk`;
  **checked 2026-12-03 against DJP's own files** (ConverterEfakturCoretax v1.6 from pajak.go.id "Kenali Coretax" › XML
  template page, `/media/converterefakturcoretax-v1-6-…`: Sample Faktur PK Template v1.4 XML and Excel template v1.6.1,
  whose Keterangan sheet gives the rules): element names and order, `IDN` (DJP's country list; the sample XML's `IND`
  is a typo), "-" as buyer document number for TIN, 22-digit NITKU, UM.0001–UM.0039, code 04 DPP Nilai Lain 11/12 at
  12% all match. Still **not import-tested in Coretax**. The old pajak.go.id/reformdjp/coretax/… addresses are gone (404).
  **Retur Faktur Pajak Masukan** (`faktur.retur_masukan` / `retur_masukan_workbook`, button "Retur masukan (Excel
  Coretax)", route `merchant-retur-masukan`; tests `tests/test_retur_masukan.py`): the month's debit notes on bills with
  PPN written in DJP's "Sample Retur Faktur PM Template v1.1" layout (sheets Retur with DJP's group-label row
  "trancationdocdata"/"footer", DetailRetur, END rows), for DJP's converter → e-Faktur › Retur Pajak Masukan. In
  Coretax the **buyer** enters a return, so a seller's sales returns are not exported here. Bills have no Coretax unit or
  DPP-Nilai-Lain flag, so lines use `UM.0018` and flag Yes from 2025 (`OTHER_BASE_FROM`), and a Periksa sheet lists
  what to match with the supplier's faktur (17-digit faktur number in `Bill.number`, 16-digit supplier NPWP, PPN). 11% is written as TrxCode 04 (12% on 11/12 of the base), buyer NPWP/NIK 16 digits, NITKU = id +
  `000000`, line unit must be a Coretax `UM.xxxx` code; invoices that fail are listed, never dropped silently.
- **Coretax** (older note): the official import is a DJP Excel template converted to XML by DJP's converter, and its
  field layout is not confirmed in this repo. `tax/faktur.py` therefore produces a checked worksheet (per
  line, buyer NPWP/NIK flagged) and says so; do not claim it is an importable XML until the current DJP
  template (pajak.go.id, Coretax, Template XML dan Converter) has been read and the format tested.
- **Riwayat stok (masuk / keluar log)** (2026-12-08, user: "inventory standard where there is a log for keluar, masuk";
  `inventory_reports.movement_log` / `log_row`, page Laporan persediaan › Riwayat stok `/books/stock/riwayat/`
  `views_inventory.merchant_stock_log`, `templates/merchant/stock_log.html`, Excel `?format=xlsx`, 50 per page): every
  movement newest first with SKU (variant SKU when it is a size), gudang, jenis, Masuk / Keluar (`LEDGER_DELTA`, so a
  sale beyond the shelf counts out in full), stok setelah, keterangan linking the document, who; filters q / gudang /
  arah / jenis / dates, and `?sumber=<source_type>&dok=<id>` for one document (the approved stok opname links it).
  Reservations and other zero-delta rows are left out, except **`return_kept`** (new kind, migration `orders/0056`):
  `returns.log_kept_units` writes one per credit-note line that did not go back on the shelf (Rusak or **Untuk
  promosi**), quantity shown, delta 0, so a promo return is traceable in the stock log beside its HPP → 6250 entry.
  **ERP-grade records** (2026-12-08, user: "not as good as erp in general"): every log line names its document with
  number (`inventory_reports.documents` / `document_label`: "Invoice INV/…", "Penyesuaian stok PS/…", one query per
  type, `DOC_MODELS` / `SOURCE_LABELS`) and its value (`MOVE_COST`: the movement's own unit_cost, else the HPP its
  sale booked `OrderItem.unit_cost`, else today's cost price, marked * as estimated); `log_totals` gives masuk / keluar
  / bersih in units and rupiah for the filter. **Kartu stok is the kartu persediaan** (Masuk qty/harga/jumlah, Keluar
  qty/harga/jumlah, Saldo qty/rata-rata/nilai, moving average; opening and closing value; Excel the same).
  **Posisi stok per tanggal** (`inventory_reports.stock_position`, `/books/stock/posisi/` `merchant_stock_position`,
  `?tanggal=&gudang=&q=&nol=1`, Excel): units per SKU × warehouse at the end of a day from `LEDGER_DELTA` (open minus
  negative), valued at today's cost (book value at that date is on Kartu stok / Mutasi persediaan).
  Kartu stok takes a variant SKU (that size's card), `?gudang=` and size chips. The stok opname page says what approval
  updates (selisih on today's stock at that warehouse, one `opname` movement per differing SKU, 6960 / 1400).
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
- **Architecture fitness tests** (`tests/test_architecture.py`, 2026-12-07): (1) **parsers are pure**: everything in
  `apps/channels/parsers/`, `parsing.py` and `adapters.py` imports only those three and the standard library / openpyxl,
  never models, services or `django.db`; the shared error and amount reader live in `channels/parsing.py`
  (`parse_amount` reads both locales: "15,000" and "15.000" are 15000; `services` re-exports both), the template CSV
  parser in `parsers/template.py`. (2) money forms idempotent (above). (3) **logs are append-only**: `AuditLog` and
  `PlatformLog` use `AppendOnlyQuerySet` + `save`/`delete` guards (`AuditImmutable`); only `NULLED_ON_DELETE` fields
  may be blanked by Django's `SET_NULL`, a company's own log goes with it by `CASCADE`. (4) **history is never
  destroyed**: no migration may `RemoveField` / `DeleteModel` / `RenameField` / `RenameModel` (keep the column and stop
  using it) unless listed with its reason in `ALLOWED_DESTRUCTIVE`, and every `RunPython` / `RunSQL` has a reverse.
- **Control accounts** (2026-12-07, `ledger.CONTROL_ACCOUNTS` / `refuse_control`; tests `tests/test_control_accounts.py`):
  Piutang usaha 1250 and Utang usaha 2300 are the totals of the customer and supplier sub-ledgers (SAP reconciliation
  accounts), so only their documents post to them (invoice, receipt, credit note, write-off, opening invoice; bill,
  bill payment, debit note, opening bill, kurs revaluation). A person's manual journal (`post_journal`, refused unless
  `system=True`), Kas & bank line (`BankError`), recurring/adjusting journal and prepaid "dibayar dari"
  (`AdjustmentError`, prepaid on credit uses 2390 Utang lainnya) are refused with the reason; the pickers (journal form,
  cash forms, cash import categories, marketplace adjustments) leave them out. One exception: a Saldo awal typed as one total
  (not itemised) is collected (Terima uang on 1250) or paid (Kirim uang on 2300) through Kas & bank up to
  `opening.unitemised(store, code)`, never more. `post_entry` itself stays open to services. `controls.bill_open_balance` is the per-bill twin of `invoice_open_balance`. The chart is created at install
  (`provisioning.install` → `chart_of_accounts`) and topped up by every posting, so no chart setup is needed first.
- **Rounding** (2026-12-07, `tests/test_rounding.py`): every amount is rounded **half up** to the cent (`ledger.money`);
  every `.quantize(...)` in `apps/` names its rounding mode (Python's default is banker's rounding, 0,125 → 0,12), and
  `HalfUpEverywhereTests` fails on a bare one. Moving-average cost kept to the cent leaves cents in Persediaan
  (3 @ 10,00 + 7 @ 10,01 → cost 10,01; selling 10 books 100,10 for goods that cost 100,07 → −0,03 on an empty shelf):
  `accounting/inventory_rounding.py` books that rest to HPP 5100 / Persediaan 1400 as `("inventory_rounding", "YYYY-MM")`
  on the month end (`run_books` does last month), only when it is within half a cent per unit moved since the last
  true-up + Rp1; anything larger is a real difference and stays on Tutup buku & kontrol. **PPN keluaran is whole
  rupiah, rounded down** (user decision 2026-12-10, "round down", the e-Faktur convention; still to confirm with the
  tax consultant): `tax/services.vat_amount` is the one place it is computed (`vat_for`, storefront
  `orders/pricing.py`, credit notes, Coretax XML lines, bill import's "PPN 11%"); the invoice form, Banyak invoice and
  POS scripts floor the same way. Before, PPN kept cents (DPP 12.345 → 1.357,95) while every document prints whole
  rupiah (`currency.format` half up), so the printed 13.703 was not the booked 13.702,95. A credit note's PPN is
  never more than is left on the invoice, and the note that credits the last of every line takes exactly the rest
  (`PpnRoundingTests`: 3 returns of 1 → 3.666 + 3.666 + 3.668 = 11.000). Invoices issued before keep their cents.
  **Invoice money** (2026-12-10, user: "money matters, number 1 priority"; `InvoiceRoundingTests` in
  `tests/test_rounding.py` with the worked example): `sales.line_net` rounds each line once, half up (before, a
  decimal qty x a price with cents went raw into the subtotal and the database rounded each saved line half-even, so
  the printed lines need not add up); PPN once on the invoice's DPP. A sheet's Penjualan per line becomes a **whole
  rupiah** price rounded up plus the rupiah over as the line's discount (`sheet_import.whole_price`: 100.000 for 3 =
  3 x 33.334 − 2), so the line is exactly the file's amount (dividing gave 33.333,33 and a line 0,01 short).
  `create_credit_note` credits the **last units of a line** at exactly what is left of it (`credited_amount`) when the
  price given is within a cent per unit of that (the per-unit "what the buyer paid" rounded down), so a full return
  leaves nothing owed; a price chosen on purpose is kept. Sheet figures are rounded with `Decimal` half up, never
  float `round` (`_paste_number`, Accurate's discount %).
- **Five additions of 2026-12-07** (user: "make this more useful"; tests `tests/test_ebupot.py`, `test_cash_forecast.py`,
  `test_portfolio.py`, `test_fx.py`, `test_bank_feeds.py`):
  - **e-Bupot Coretax** (`tax/ebupot.py`, `ebupot_views.py`, Pajak › PPh dipotong › e-Bupot `/books/tax/pph/ebupot/`,
    1721-A1 at `/books/tax/pph/1721-a1/`; `BupotSettings`, migration `accounting/0041`): BPPU from PPh 23 / 4(2)
    `Withholding` rows (payee 16-digit NPWP/NIK, Kode Objek Pajak, document = the bill or the expense), BPMP from posted
    payroll lines, 1721-A1 per employee per year (same December recalculation as `pph21.annual`), one Excel
    (BPPU / BPMP / BP21 / BPNR / Periksa). Kode Objek Pajak per kind is typed once (defaults only where one object exists: 21-100-01,
    28-403-02, corrected 2026-12-07 from a wrong 28-403-01, which `codes` maps when it was saved); NITKU = NPWP + 000000 unless typed. Worksheets, **not yet import-tested in Coretax**.
  - **PPh 21 bukan pegawai and construction rates** (2026-12-07, `NonEmployeeAndConstructionTests` in
    `tests/test_ebupot.py`, migration `accounting/0045`): kind `pph21_bukan_pegawai` (bills and expenses) is Pasal 17
    on 50% of the gross per payment (PMK 168/2023 Pasal 12(3); `withholding.non_employee`: 10 jt → 250.000; a typed
    rate is a flat override), stored with the gross as base and the effective rate; e-Bupot's **BP21** sheet
    (`ebupot.non_employees`, old `pph21` rows from bills/expenses included with a warning). Kind `pph21` is payroll
    only: payment pickers use `PAYMENT_WITHHOLDING_KINDS`. PP 9/2022 construction kinds: `pph4_2_konstruksi` 1,75%,
    `pph4_2_konstr_265` 2,65%, `pph4_2_konstr_4` 4%, `pph4_2_konsultan` 3,5%, `pph4_2_konsultan_6` 6% (all on BPPU).
  - **Proyeksi kas** (`accounting/cash_forecast.py`, Kas & bank › Proyeksi kas `/books/accounting/bank/proyeksi/`): 13
    weeks from today's money accounts (Beranda runs it on every visit: open invoices are summed in the database, and
    this month's tax duties are passed in as `duties=`); in = open invoices by due date (overdue → this week, shown apart), 1300 in week
    2, recurring invoices (before PPN); out = open bills, payroll (posted unpaid now, then the last run each month end +
    BPJS on the 10th), unpaid loan installments, tax calendar duties with an amount. Reads only. Beranda row when a week
    closes below zero (`todo.py`).
  - **Semua perusahaan** (`accounting/portfolio.py`, `/books/klien/`, sidebar Pengaturan when the person has 2+
    companies, building icon in the topbar): every company the person reads the books of (`books.view` or auditor),
    worst first: cash, late receivables, bills due ≤ 7 days, unmatched bank lines, tax overdue/soon, books closed
    through; checks per company load afterwards by htmx (`/books/klien/<id>/kontrol/`).
  - **Tagihan mata uang asing** (`accounting/fx.py`, migration `accounting/0042`, Pembelian › Utang mata uang asing
    `/books/accounting/utang-valas/`; accounts **7300 Laba selisih kurs**, **8300 Rugi selisih kurs** in `CHART`): the
    bill form takes a currency and the bill-date rate; prices and PPN are converted and stored in the book currency
    (`Bill.subtotal/tax/total`, `BillItem.unit_price`), `Bill.currency/rate/foreign_total` and
    `BillItem.foreign_unit_price` keep the supplier's figures, so aging, stock cost, reports and checks are unchanged.
    `pay_bill(foreign_amount=, rate=)` settles the same share at the bill's rate (the last payment clears what is left);
    bank out = foreign × day rate; the difference is realised kurs in the payment entry. `fx.revalue(date, rates)`
    restates open foreign bills (`FxRevaluation`, `("fx_revalue", id)`) and reverses the next day
    (`("fx_revalue_reversal", id)`). **PPh 26** (2026-12-07, `Pph26Tests` in `tests/test_fx.py`, migration `accounting/0044`): kind `pph26` (20%, or the typed treaty rate with a Form DGT), `Supplier.country` / `tax_id` (TIN abroad), `Withholding.payee_country`; on a foreign bill only PPh 26 may be held back, on the part before PPN at the day's rate (bank pays the rest, Utang PPh 2150 holds it, deposited through Setor PPh); e-Bupot puts it on its own **BPNR** sheet (country, TIN, Form DGT reminder below 20%). Gross-up (company bears the PPh 26) is not built. Refused on a foreign bill: other PPh kinds, debit note, goods receipt /
    saldo awal bills, the multi-bill payment (pay from the bill page). Not built: foreign sales invoices, foreign bank
    accounts, fetching rates.
  - **Mutasi otomatis** (`accounting/bank_feeds.py`, `views_feeds.py`, `BankFeed` (migration `accounting/0043`); Brick
    partner keys on Konsol partner › Integrasi (`PlatformSettings.brick_*`, migration `shops/0041`,
    `partner_keys.brick()`, fallback `BRICK_CLIENT_ID` / `BRICK_CLIENT_SECRET` / `BRICK_LIVE`)): "Hubungkan rekening" on a
    bank account → Brick widget → `merchant-bank-feed-callback` (signed state, 1 h) stores the user token encrypted;
    worker step `bank_feeds` (hourly) and "Sinkron sekarang" import `/v1/transaction/list` through
    `bank.import_statement` (never twice) and `bank.auto_match`; nothing is booked by the feed. Brick's field names are
    read only in `rows_from_brick`. **Not yet run against Brick.**
- **Intercompany** (`accounting/intercompany.py`): brands of one Organization are separate legal entities.
  A transfer moves stock out of one store and into the other at the transfer price and posts one entry in
  each book (seller: 1260 Piutang antar perusahaan / 4150 Penjualan antar perusahaan and HPP / Persediaan;
  buyer: Persediaan / 2360 Utang antar perusahaan). The SKU must exist in both catalogs; the person must be
  admin of both. PPN and consolidation eliminations are not applied. `controls.intercompany_tie` checks the
  group's receivable against payable.
- **PostgreSQL is the production database**; develop and test on it too. `select_for_update` with
  `select_related` over a nullable relation needs `of=("self",)` (SQLite hides this). The customer key
  migration (`shops/0024`) rebuilds the key in SQL on PostgreSQL.
- **Row-level security (Keamanan data)** (2026-12-22, local trial, **off by default**; `apps/shops/rls.py`,
  `manage.py rls status|enable|ensure|disable|test`, setting `RLS_ENABLED` (0), Konsol partner › Keamanan data
  `/platform/keamanan-data/` (superuser; status and a self-test, no off switch), PlatformLog `system.rls_tested`; tests
  `tests/test_row_security.py`, which skip without PostgreSQL and a superuser login). PostgreSQL itself hides other
  companies' rows in 107 tables (98 until 2026-12-24): `rls.TABLES` (invoices, customers, orders, credit notes, quotes, receipts, suppliers,
  bills, expenses, kas & bank, bank mutations, journals, employees, payroll, mitra, settlements; `MORE_TABLES`: catalog, warehouses, stock movements, purchasing and sales documents, assets, loans, marketplace shops, stored payment / WhatsApp / integration keys) and `rls.CHILDREN`
  (their lines and payments: reachable exactly when their document is; a new entry needs a `LABELS` name): requests to
  `GUARDED_PATHS` (`/books/`, `/kasir/`) run as the role `patuhdata_tenant` with `app.companies` = the person's
  companies, narrowed to the open one by `rls.narrow` (`_staff_store`, `_setup_store`, `HasCompanyKey`). Switching on
  (server): `RLS_ENABLED=1` in `.env.production` and restart; `docker/entrypoint.sh` runs `rls ensure` after the
  migrations. Elsewhere `rls enable` first. Back with `RLS_ENABLED=0`. `docker/restore.sh` and the drill create the role
  first (a dump does not carry roles). The Konsol, workers, webhooks and public links
  keep the normal login. New back-office code that touches **two** companies in one request wraps itself in
  `with rls.companies([a, b])`, and code that works through **every** company in `with rls.system()`. A check that a **key is free across
  companies** needs `system()` too, or it misses the hidden row and the save fails (`reconciliation.own_external_id`). Run the suite with
  `RLS_TEST=1` after such a change. **Not covered**: `ApiKey` (read to learn which company calls), staff, subscriptions, logs, settings and the rest of the company tables, and a streamed response, which is read after the guard ends. It guards
  against a forgotten filter, not against someone holding the database login.
  Speed: `rls.SUMMED` (journal lines) lists the company's documents once per query, the other children look up one
  document per row. Measured with 45.000 journal entries: ledger pages about 20-45% slower with it on, lists the same.
  `ledger.account_balances` sums only the period's lines (it read every line ever posted for each month).
- **Akses per lokasi (site)** (2026-12-07, user: RBAC segmented per site for owner and admin; `apps/shops/sites.py`,
  `StoreStaff.sites` M2M to `catalog.Warehouse` (migration `shops/0042`), `SiteScopeMiddleware` after the plan lock,
  page `merchant/site_locked.html`; tests `tests/test_sites.py`). Roles say *what*, sites say *where*. A site is a
  warehouse, branch or outlet. Empty `sites` = every site (owner, superuser and existing staff: nobody lost access); a
  cashier with `outlet` counts as limited to it. A limited person: (1) opens only `SITE_LINKS` pages (invoices, Kasir,
  Stok gudang, stok opname, penyesuaian, permintaan stok, pesanan pembelian, penerimaan barang, produk) plus
  `SITE_PAGES`; everything company-wide (ledger, reports, kas & bank, pajak, tutup buku, pengaturan, marketplace,
  piutang/utang, Beranda → invoices) answers 403 and is hidden from the sidebar and Buat baru; `SITE_CLOSED` lists
  pages under an open link that act on many sites (Banyak invoice, drafts, gabungan, impor produk, outlet settings);
  (2) any URL naming a document (`DOCUMENTS`: invoice_id, po_id, count_id, adjustment_id, register_id, shift_id,
  sale_id, outlet_id; `NAMED_DOCUMENTS` for receipt_id / request_id) of another site, or with no site, answers 404
  centrally; (3) lists use `sites.scope(qs, user, store, field…)`, pickers `sites.warehouses(user, store)`, and a new
  document's location goes through `sites.resolve_site` (their only site when left empty, refused outside theirs);
  the invoice form's `_warehouse(store, value, actor)` does the same. A stock request may come from any location but
  must go to theirs. Only an every-site admin or the owner manages staff and sets sites (`set_sites`, audit
  `staff.sites_changed`; Staf page column Lokasi + invite checkboxes). **A new page is closed to limited people until
  it is added to `SITE_LINKS`/`SITE_PAGES` and its list and pickers are scoped.** Not yet site-aware (closed to them):
  quotes, sales orders, surat jalan, returns, Pesanan, cash per outlet, per-site reports (cost centre per warehouse
  exists: `Warehouse.cost_center`).
- **Menu pribadi per staf** (2026-12-13, user: "orang gudang can only see 1 or 2 menus sesuai dengan custom owner
  toggle"; `apps/shops/staff_menus.py`, `StoreStaff.menu` (migration `shops/0048`: sidebar `link_key`s + `"merchant-dashboard"`
  for Beranda; empty = every menu of the role), `MenuScopeMiddleware` after `SiteScopeMiddleware`, page
  `merchant/menu_locked.html` (403); tests `tests/test_staff_menus.py` with the worked example). Roles say *what*,
  sites *where*, the menu *which pages*. Staf page "Atur menu" (action `menu`, `all=1` = Semua menu perannya; only
  `_can_manage`; audit `staff.menu_changed`): checkboxes per sidebar group from `choices(store, role)` = what the role,
  `nav_access.REFUSED`, the plan and switches already show (a menu never widens a role; a `single` group such as
  Analisis is one choice holding all its tab keys; ticking everything saves empty). A page opens when the link that
  claims it (`sites._claiming_link`) is chosen, so forms and detail pages follow their list; a page no link claims
  (logout, search, JSON helpers) stays open; Beranda not chosen → `first_page` (first chosen link in sidebar order).
  The sidebar hides the rest and Beranda (and the short/full switch), Buat baru drops closed entries, and **the
  topbar search lists only results whose page opens** (`page_visible`: menu, sites and the role's REFUSED links; it
  had no role filter before). The owner, a superuser and one's own account are never limited.
- **Kalender pajak starts with the company** (2026-12-18, found checking a newly installed company:
  `tax_calendar.started` = the earlier of `Store.created_at` and the first journal entry; `obligations` lists no duty
  for a masa before it and no SPT Tahunan before its first full year; test
  `test_a_new_company_is_not_told_about_duties_before_it_started`). `window.pdMoney` is also defined inline at the top of
  `base.html`, because `merchant-ui.js` is deferred and page scripts running at load called it before it existed.
- **Verifikasi dua langkah** (2026-12-18, back-office improvement 1, user: "continue these"; `apps/shops/two_factor.py`,
  `security_views.py`, models `TwoFactor` / `SignInEvent`, `Store.require_two_factor` (migration `shops/0049`), page
  Keamanan akun `/books/akun/keamanan/` `merchant-account-security` (account menu), code page `/login/verifikasi/`
  `two-factor-verify` (`registration/two_factor.html`); dependency `segno` for the QR; tests `tests/test_two_factor.py`).
  TOTP written here (RFC 6238 vectors pinned: SHA-1, 6 digits, 30 s, ±1 step), key encrypted with
  `integrations.secrets`, a step never used twice (`last_step`), ten one-time recovery codes kept as SHA-256. Enforced
  for **every** way of signing in (back office, kasir, `/platform-admin/`, invite link): the `user_logged_in` signal sets
  `session["tf_pending"]` when the account has it, and `TwoFactorMiddleware` (after MessageMiddleware) lets that session
  open only `OPEN_WHILE_PENDING` (code page, sign-outs, static) until the code; five wrong codes sign out. A company's
  "Wajibkan" (owner or every-site admin, only with their own two-step on; audit `security.two_factor_required` /
  `_optional`) applies to the owner and `roles("security.two_factor")` (admin, manager, finance; cashier and warehouse
  never): `session["tf_setup"]` at sign-in sends their `/books/` pages to Keamanan akun until set up, and they cannot
  switch it off. Both flags are decided at sign-in (no query per page), so the requirement reaches people at their next
  sign-in. Turning off or new recovery codes need password + code. Staf & akses "Reset dua langkah" (lost phone; only
  where the owner may set the password, `may_set_password`; audit `staff.two_factor_reset`). Every sign-in, failed
  password (`user_login_failed`) and failed code is a `SignInEvent` (IP, host, device), last 25 on Keamanan akun.
- **The owner sets a staff password** (2026-12-13, user: "add the password so that the owner can add the password";
  `staff_views.may_set_password` / `set_staff_password`, tests `tests/test_staff_passwords.py`): Undang staf has an
  optional "Kata sandi" (filled: the account gets it at once, no invite link; empty: the invite link as before), and
  each row has "Buat / Ganti kata sandi" (action `password`, typed twice, Django's validators, audit
  `staff.password_set`, the person's other sessions end). Only for an account that is staff of this company alone:
  never a superuser, an owner of any company, someone also working for another company (they use Lupa kata sandi),
  or one's own account. A weak password on Undang makes nothing.
- **Roles come from one table** (`shops/permissions.py`: `MATRIX`, `roles("books.edit")`). A view never
  declares its own role set (`tests/test_permissions.py` fails if one does, and pins the matrix); the
  "Hak akses" page prints the same table. The accountant reads and never writes. **Segregation of duties:**
  `maker_may_not_check` stops the person who created a bill from paying it when someone else could; a
  one-person store is never locked out. Give a new action a permission key, not a new role set.
- **Stores are installed by a partner; there is no registration.** `shops/provisioning.py:install` is the
  only way a store comes to exist, called by `manage.py install_store` and by `/registration/` (platform
  superusers only; 404 for everyone else). One call creates the owner account (no password: a one-time
  invite link sets it), the Organization, the store, main warehouse and shipping method, chart of
  accounts with Kas utama, and the tax profile; `organization=` adds a brand to an installed client.
  Removed and not to be brought back: `/start/` sign-up, "Tambah brand", the marketing home page, the
  store directory `/stores/`, and the Ajak teman pages and `/r/` links (the referral models and bill
  discounts in `billing/referrals.py` remain only so existing bills still compute). Buyer accounts on a
  storefront (`/account/register/`) are part of the online shop and stay.
- **Starter is the marketplace package** (`Plan.full_books`, off for Starter `code="free"`, migration `billing/0013`;
  `apps/billing/modules.py`; tests `tests/test_plan_modules.py`, decided 2026-11-25): Starter keeps Penjualan (without
  Penawaran, Pesanan penjualan, Surat jalan, Kasir, Daftar harga, Rekap produksi), Stok & Produk (without Satuan, Lot, Stok
  opname, Permintaan stok, Stok minus), Marketplace, Pelanggan, Pengaturan and the three channel reports. Everything else
  is hidden from the sidebar and Buat baru and answers 402 with `platform/plan_locked.html` (`PlanModulesMiddleware`,
  judged by the sidebar link that claims the path, so detail pages follow their list). The ledger still posts underneath.
  A new sidebar group is locked for Starter unless added to `STARTER_GROUPS`.
- **Konsol partner** (2026-12-04, superusers only; `templates/platform/admin.html` shell with sidebar, `static/css/platform-admin.css`,
  `static/js/platform-admin.js` (data-open / data-close dialogs, `data-confirm` on a form or button, `tr[data-href]` rows,
  `data-match` typed-code delete); tests `tests/test_platform_console.py`). Every `/platform/...` page extends the shell
  (the old pill `_nav.html` is gone; the active link comes from the URL name). A superuser signing in lands on **Ringkasan**
  `/platform/` (`platform-home`, `shops/platform_dashboard.build`: companies per status and plan, estimated MRR, trials
  ending in 7 days, recent installs and log). Perusahaan: search by name / code / owner / nama badan, chips by status
  (`platform_companies.STATUSES`/`status`) and plan (`plan=-` = tanpa paket), row menu for trial, Nonaktifkan / Aktifkan.
  Company page: plan cards with **Naikkan / Turunkan** (`platform_subscriptions.change_plan`: order of Paket & harga, then
  price; a running paid period is kept, a paid plan without one starts today; logged `subscription.upgraded` /
  `.downgraded`), whose dialog lists `impacts` (gain / loss / over a limit: nothing is deleted); advanced subscription form
  kept. **Nonaktifkan** (`set_active`) shows `company_inactive.html` (403) on `/books/` and `/kasir/` for everyone but the
  partner (`TrialLockMiddleware`); **Hapus** only with the slug typed and no journal, invoice or order (`delete_company`).
- **Tagihan langganan on the Konsol** (2026-12-14, user: PT Sinar on Pro at Rp300.000 a month, renewed monthly, "continue
  the paid plan if they already paid the invoice"; `platform_subscriptions.invoices` / `bill_next` / `record_transfer`,
  card `#tagihan` on the company page, sections `bill_next` / `paid_transfer`; `SubscriptionBillTests` in
  `tests/test_platform_console.py`). A special price is its own non-public plan (production: `pro-khusus` "Pro (harga
  khusus)", Rp300.000/month, Pro's limits; PT Sinar on it from 25 Dec 2026, monthly). The worker still makes the
  renewal bill `RENEWAL_NOTICE_DAYS` (7) before the end and emails it (DOKU page pays it and extends by itself);
  "Buat tagihan berikutnya" makes it now (one open bill only); "Tandai lunas (transfer)" settles a pending bill paid to
  the partner's bank through `services.mark_invoice_paid` (period + 30 days from the current end, a locked company
  opens), needs a transfer reference (AuditLog `billing.paid_by_transfer`, platform log
  `subscription.paid_by_transfer`); a paid bill cannot be marked twice. A month is `PERIOD_DAYS[1]` = 30 days.
- **Catat pembayaran langganan** (2026-12-14, user: "the client pays for 1 year… set the start of the usage maybe in
  jan, then it will count 1 year after"; `platform_subscriptions.record_paid_period` / `period_for` / `add_months`,
  section `paid_period` and dialog on the company page's Tagihan langganan; `PaidPeriodTests`): a period paid to the
  partner is a paid `SubscriptionInvoice` of kind `manual` (migration `billing/0015`) with its own start: 12 months
  from 1 Jan 2027 = 1 Jan 2027 00:00 – 31 Dec 2027 23:59:59 local, calendar months (31 Jan + 1 = 28 Feb), not
  `PERIOD_DAYS`. The plan's end and the lock date move to that end (no gap before the start), open bills are
  cancelled, `renew_months` follows, so the next renewal bill comes 7 days before the end. Needs a reference; audit
  `billing.period_recorded`, platform log `subscription.period_recorded`.
- **Masa aktif** (2026-12-14, user: "how do I know when it will expire and the client needs to renew";
  `shops/renewal_watch.py`, page Konsol partner › Masa aktif `/platform/masa-aktif/` `platform-renewals` (`?status=
  ended|soon|month`), Ringkasan's card "Masa aktif segera berakhir"; `MasaAktifTests` in
  `tests/test_platform_console.py`). The end is the paid plan's `current_period_end`, else `trial_ends_at`; each row says
  days left, plan and price, the open renewal bill, whether the company locks (`locks`: no lock date = keeps working
  past its end, shown "lewat") and the next step. `send_digest` (worker step `renewal_watch` beside `renewals` in
  `process_outbox`, once a day: PlatformLog `renewals.digest_sent`) emails every active superuser what ends within 7
  days or locked in the last 3. `platform_companies.status` now counts a paid plan the partner set as Berlangganan
  before its first invoice is paid (it said Uji coba / Akses penuh).
  **The client sees it too** (2026-12-14, user: "show it to the user as well when will it ends"; `ClientSeesTheEndTests`):
  the account menu's "Paket langganan" carries "<plan> · aktif s.d. <date>" (orange with "n hari lagi" in the last 14
  days; `orders/views._plan_term`, owner / admin / manager / finance only; a trial shows "Masa coba"); Beranda's plan
  notice starts `plans.NOTICE_DAYS` (14) days before the end (`ending_notice`, was 3); Langganan shows "Masa aktif
  <start> – <end>" when a paid bill covers the period (`plans.paid_period`). **A plan the partner set is not a trial**:
  `plans.is_paying` = a paid bill or a PlatformLog `subscription.*` for the company; `subscription_status` and
  `trial.trial_state` use it, so "Masa coba gratis" / "Uji coba gratis" no longer show for such a company. The renewal bill email uses it too. **A plan
  without automatic renewal** gets no bill, so `renewals.send_end_notices` (inside `run_renewals`) emails the owner
  and support address `END_NOTICE_DAYS` (7 and 1) days before the end, once each (AuditLog `billing.end_notice` with
  the end date), saying whether the back office then locks; Masa aktif says so in the row's step (`EndNoticeTests`).
- **Ekspor semua data** (2026-12-19, user chose it for the Konsol; `apps/shops/data_export.py`, card `#ekspor` on the
  Konsol company page, section `export`; tests `tests/test_data_export.py`): one ZIP, a CSV per table of `TABLES`
  (accounts, journals, cash, customers, invoices, credit notes, orders, suppliers, bills, expenses, assets, products,
  variants, stock per warehouse, movements, adjustments, mitra and their prices, AuditLog) plus README.txt with row
  counts; each model reaches its company through `store_path` (`store`, else one FK to a model with `store`); columns
  holding `SECRET_WORDS` are never written. Needs a reason; logged `data.exported` (company) and
  `company.data_exported` (platform). A new table worth handing over is added to `TABLES`.
- **Galat sistem** (2026-12-19, user: "what else is needed for this software as a service", alerts first;
  `config/error_log.ErrorReportHandler` on root / `django.request` / `niagakit` at ERROR, `shops.ErrorReport`
  (migration `shops/0050`), `apps/shops/error_watch.py`, page Konsol partner › Galat sistem `/platform/galat/`
  `platform-errors` (`error_views.py`), tile on Ringkasan; tests `tests/test_error_reports.py`). Every ERROR log (a 500,
  a failed worker task, `run_books` failing) is kept once per kind (`fingerprint` = logger + exception type + innermost
  frame in our code), counted, with path, user id, request id and traceback (never the request body). `send_alerts`
  emails every active superuser the kinds new or repeated since their last email (worker step `error_alerts`, every
  5 min) and a stopped loop once a day (`STALE`: outbox 15 min, run_books 14 h; PlatformLog `system.worker_stopped`):
  the outbox worker checks run_books and run_books checks the outbox worker. "Selesai" closes a kind; it opens again
  when it returns. Setting `ERROR_REPORTS` (off in `tests/conftest.py`; a test enables it in `setUp`). The handler
  never raises. Sentry (`SENTRY_DSN`) and `ADMINS` stay optional.
- **Akses partner & onboarding** (2026-12-13, user: "help the client to onboard, the products they add and the sales
  invoice"; `shops/partner_access.py`, `shops/client_health.py`, card `#akses` first on the Konsol partner company page,
  sections `partner_open` / `partner_close` in `install_views.platform_company`; tests `tests/test_partner_access.py`). A
  superuser is no member of a client, so the books refuse them; "Buka perusahaan ini" (kind `ACCESS_KINDS`: admin =
  bantu isi data, accountant = lihat saja, reason ≥ 5 letters) adds a `StoreStaff` row, logged `partner.access_opened`
  with the reason in the company's own AuditLog and the platform log, and lands on its Beranda; the back office then
  shows a banner (`partner_visit` in `_merchant_context`). "Tutup akses" removes the row (`partner.access_closed`).
  Never grant a partner access by writing StoreStaff directly. The card also reads (`client_health.build`): the five
  Siapkan pembukuan steps, products (active, sizes, units, value, without cost / price / category / photo, sizes
  entered twice), sales invoices (count, total, last, open, overdue, void, opening, drafts) with links into the back
  office, and on `?kontrol=1` every books check that is not OK. **`controls.duplicate_variants`** (WARN,
  `catalog/variant_dupes.duplicate_sizes`): one product's active sizes with the same colour + size (+ other
  attributes), the size's own digits taken out of the colour name, so "Black 36 / 36" next to "Black / 36" is found.
  **On the Konsol** (2026-12-13, user: "add this to the superadmin dashboard… update all the superadmin so that it
  functions well"; `ConsoleOnboardingTests`): Ringkasan has the card "Onboarding klien" (`client_health.overview`:
  steps done, next step, products / without HPP, invoices / last date, ukuran dobel, last AuditLog, Bantu / Masuk;
  least ready first; tile "Perlu bantuan onboarding") and "Akses partner terbuka" (every superuser's open row, Tutup
  for one's own, `next=home`); Perusahaan has columns Onboarding / Produk / Invoice and "Bantu onboarding" in the row
  menu; the company page's Pengguna card adds a client user (`section=add_user` → `platform_users.create_user`, invite
  link shown) and the books checks show WARN/FAIL with a summary and fold INFO. A superuser is never added as a user
  (`platform_users.PARTNER_HINT` points to Akses partner). A company without a `TaxProfile` opened a 500 on its
  Konsol page (filter argument on None); the view now passes an unsaved `TaxProfile(store=store)`. Every Konsol page
  and form (1.561 posts, typed and junk) was crawled locally without an error page after these fixes.
- **Partner reseller** (2026-12-20, user: "i want to do the partner program", chose reseller partners;
  `apps/shops/resellers.py`, `reseller_views.py`, models `ResellerPartner` / `ResellerMember` / `ResellerPayout`,
  `Store.reseller` (migration `shops/0051`); pages Konsol partner › Partner reseller `/platform/partner/` (+ `<id>/`,
  superuser) and Komisi saya `/platform/komisi/` (reseller); tests `tests/test_resellers.py` with the worked example).
  A reseller is a partner company with members (accounts, never a superuser, one partner each; added with an invite
  link). A member signs in to the Konsol (`resellers.is_console`) and sees **only its own clients**
  (`resellers.companies(user)`, every company view does `get_object_or_404` over it): Ringkasan, Klien saya, Masa
  aktif, Pasang perusahaan (the new company gets `reseller` and the platform's trial; no trial buttons), the company
  page's sections `RESELLER_SECTIONS` (Akses partner open/close, add a client user). Owner-only stays superuser:
  plans, bills, trials, deactivate, delete, API, export, reseller assignment (company page card `#partner`).
  `partner_access.open_access` uses `may_see`, so a reseller helps its client with the logged Akses partner like the
  owner. Commission = `commission_pct` × paid subscription bills of its clients in the month paid
  (`commission_of`, `summary`); a finished month is paid once (`record_payout`, `ResellerPayout`, reference needed).
  Every change is in the platform log (`reseller.*`, `company.reseller_set`).
- **Perusahaan demo** (2026-12-20, user: "what else needed, continue develop" after the demo was proposed for
  partners' sales calls; `apps/shops/demo_company.build`, POST `/platform/demo/` `platform-demo` (superuser or reseller,
  card `#demo` on Konsol Ringkasan with the last 10 demos), `manage.py make_demo_company`, `Store.is_demo` (migration
  `shops/0052`); tests `tests/test_demo_company.py`). Installs "Demo Sport" (UMKM, Pro plan, reseller = the maker's
  partner) and fills 75 days back from today **only through the services**: Impor produk with sizes, Harga mitra,
  a mitra and a B2B customer on 30 days, Saldo awal (BCA, kas, stock), the sales sheet (Shopee / TikTok Shop with
  Penjualan bersih, WhatsApp paid into BCA, mitra and B2B on credit; fixed seed, so the same company every time),
  three bills (two paid), rent / salary / Iklan Shopee, 70% of what the marketplaces owe received, and the BCA
  statement of those moves (running balance, monthly admin fee, a B2B transfer quoting its invoice) waiting
  unmatched, so "Cocokkan otomatis" matches nearly all of it on the call. The maker lands in it through Akses partner
  (admin, logged). The demo's digest is off; Konsol counts, MRR, onboarding and Masa aktif leave demos out; the back
  office shows a "Perusahaan demo" notice with where to start. Its books tie (balanced, stock = Persediaan, no
  FAIL check), pinned by the test.
- **Baca tagihan otomatis (OCR), a premium feature on credits** (2026-12-21, user: "read invoice through OCR but this
  is the premium feature where there is credit being used", then "no claude vision api ... maybe aws?";
  `accounting/document_reader.py`, `billing/credits.py`, models `DocumentScan` (migration `accounting/0052`),
  `CreditEntry` + `Plan.document_credits_monthly` (`billing/0016`), Textract fields on `PlatformSettings` (`shops/0053`);
  page Pembelian › Baca tagihan otomatis `/books/accounting/baca-tagihan/` (+ `<id>/`, `views_scan.py`), permission
  `documents.read`; tests `tests/test_document_reader.py`). Engine **AWS Textract AnalyzeExpense** (no LLM): keys from
  Konsol partner › Integrasi (`partner_keys.textract()`), else the server's AWS credentials (EC2 role needs
  `textract:AnalyzeExpense`); region default ap-southeast-1 (no Textract in Jakarta). A PDF is split into single pages
  (max 10), WebP turned into PNG; `normalise` reads Textract's types and Indonesian labels (NPWP, Jatuh tempo, PPN,
  No. faktur) and both number locales. **One credit per page**, charged before the call under a lock on the company
  and refunded when it fails or finds nothing; the same file (sha256) in the same company returns the earlier scan
  free. Credits: the plan's monthly allowance (granted lazily, unused part lapses at the next month's grant) and packs
  the platform owner records on the Konsol company page `#kredit` (section `credits`, purchase needs a reference,
  audit `credits.added`, platform log `company.credits_added`); `CreditEntry` is append-only. Reading books nothing:
  the review form (`suggest`: supplier by NPWP then name, lines to SKU / barcode / alias / product name) becomes a bill
  through `bill_import.plan` / `create_all` (`make_bill`, idem scope `document_bill`), the file attached to the bill,
  NPWP / address / phone filled on the supplier when empty. **API**: data group `dokumen` (not given to older keys):
  `POST documents/read/` (multipart `file`; 201 new, 200 already read, 402 no credit), `GET documents/`, `GET credits/`
  (`apps/api/document_views.py`). **Not yet run against real Textract.**
  **Second round** (2026-12-21, user: "continue"; tests `SavingTests`, `SupplierTests` in the same file): only
  pages that hold an invoice cost a credit: `split_pages` skips a PDF page with no text and no picture
  (`_blank_pdf_page`), refuses an empty photo before any charge, and reads only the chosen pages ("Halaman yang
  dibaca", `pick` / API `pages`, `parse_pick`: "1", "1-2,4"; the duplicate key then includes the pages;
  `result["pages"]` = read / blank / of). **Supplier memory** (`ScanLineMemory`, migration `accounting/0053`):
  each checked line's text (`customer_match.text_key`) → the SKU picked, per supplier (`remember`, in `_finish`);
  `suggest` fills from it after code / barcode / alias and before the product name ("diingat dari tagihan lalu").
  `duplicate_bill`: a live bill of that supplier with the same number is shown before booking. `open_receipts`:
  the supplier's unbilled goods receipts beside the invoice (received vs invoiced qty and price per SKU);
  "Buat tagihan untuk penerimaan ini" → `make_bill_from_receipt` → `receipts.bill_receipt` with the invoice's
  price per SKU (qty = received, difference to 5150, no stock moves again). `credits.notify_low` emails the
  owner and support address once a month when a charge takes the balance below `low_mark` (a fifth of the
  monthly allowance, at least 5; AuditLog `credits.low_notice`). Starting allowances (migration `billing/0017`,
  only plans still at 0): pro / pro-khusus 50, business 100, custom 200 pages a month; Starter none (its plan
  cannot open Pembelian).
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
- **Mulai di sini** (2026-12-20, user: "set the onboarding so the client can onboard themselves like maybe the
  tutorial with the indonesian step by step"; `apps/orders/start_guide.py`, `start_views.merchant_start_guide`,
  `/books/mulai/` `merchant-start-guide`, `templates/merchant/start_guide.html`, CSS block "Mulai di sini" `ms-*`;
  tests `tests/test_start_guide.py`): a step-by-step tutorial (profil, pajak, kas & bank, produk, marketplace, saldo
  awal, penjualan pertama, staf, ringkasan bulanan), each with why, numbered how-to, a button and a tip, ticked from
  data; full-books steps hidden for Starter, and every step filtered by the plan (`modules.allows`) and the person's
  menu (`staff_menus.page_visible`); progress bar and FAQ. Linked from Beranda's Siapkan pembukuan, a "Baru mulai?"
  notice on an empty Beranda, and the account menu. A new onboarding step goes in `steps`.
- **Tur panduan** (2026-12-21, user: "like the guidance step by step with the black transparent with the circling
  the buttons"; `start_guide.TOURS` (one tour per guide step + `intro`, `_t(route, target, title, text, click=,
  wrap=, optional=)`), `merchant_nav.tour_json` → `<script id="pd-tour-data">` in `base.html`, `static/js/tour.js`
  (loaded once outside `<main>`, state in sessionStorage `pd-tour`, `window.pdTour.start(key)`, any
  `[data-tour-start=key]` button), CSS block "Tur panduan" `pd-tour-*`; tests `GuidedTourTests` in
  `tests/test_start_guide.py`). The screen goes dark, the field or button is ringed (`.pd-tour-ring` with a 9999px
  shadow; four transparent shades block clicks elsewhere, so only the ringed element works) and a card says what
  to do with Lanjut / Kembali / Lewati tur. Off its page a step rings the sidebar link (or "Buka halaman"); a
  `click` step moves on when the ringed element is pressed; a target inside an open `<dialog>` gets the layer
  moved into the dialog (a modal makes the rest inert); a missing target shows its card in the middle (`optional`
  ones are skipped). `merchant-ui.js` dispatches `pd:page` after each soft navigation. Mulai di sini has
  "Tunjukkan caranya" per step and "Kenali layar"; Beranda's Siapkan pembukuan / "Baru mulai?" carry
  `data-tour-auto="intro"`, so a new company sees the short tour once per device (`pd-tour-seen-<key>`). When a
  page's markup changes, keep its tour's selectors working (drive the tour in Chrome: every step should ring).
  **Setup steps only point to their page** (2026-12-21, user: "guide to only pointing this to the page, no need to
  onboard it"): each step's tour is one `_page(route, title, text)` (empty `target`): the sidebar link is ringed
  (or "Buka halaman" when the short menu hides it), and once that page opens the guide ends (`tour.js pointTo`,
  `st.moved`); no walk through the fields. Only `intro` still walks the screen.
  On a phone the sidebar is off screen, so `tour.js drawer` opens it (`nav-open`) before ringing something in it and
  closes it when the tour moves on (2026-12-24; before, the ring sat on an empty spot and a press opened another page).
  **Always closable** (2026-12-25, user stuck in it on an iPad): × on the card, a tap on the dark part closes, and
  `keepInView` holds the card inside `visualViewport` (target dragged away, pinch zoom, on-screen keyboard); the
  Siapkan perusahaan checklist has × too. Checked in iPad Safari (simulator); keep a way out without a keyboard.
  **Only for new people** (2026-12-21, user: "only check if the user is new"): the tour starts by itself only for an
  account joined in the last `NEW_USER_DAYS` (14; `start_guide.is_new_user`, context `tour_new`, superusers never);
  the floating checklist **Siapkan perusahaan** (`_setup_widget.html`, CSS `sw-*`, bottom right inside `<main>`,
  fetched after the page from `merchant-setup-widget` when `start_guide.setup_widget_due` (no query; it kept the
  product list under its query cap), built by `start_guide.setup_widget`: steps with Tunjukkan → its tour, "Sembunyikan hari
  ini") shows to the owner and admins of a company younger than `NEW_COMPANY_DAYS` (30) until its main steps are
  done; never on a demo, a partner visit or Mulai di sini itself, and its queries run only for a new company.
  Existing clients (PT Sinar) see neither by themselves; the buttons on Beranda and Mulai di sini still work.
- **Onboarding round 2** (2026-12-21, user: "continue" on the recommended items; tests `SellingWaysTests`,
  `FirstUseTests` in `tests/test_start_guide.py`): (1) **Cara berjualan**: Mulai di sini asks once "Bagaimana
  perusahaan Anda berjualan?" (`start_guide.WAYS`: marketplace, toko, grosir, mitra, langsung; `Store.selling_ways`,
  migration `shops/0054`; `set_ways`, `settings.manage`, audit `store.selling_ways_set`; "Ubah" afterwards). Empty =
  the general guide. Chosen: no marketplace → its step is left out, marketplace → required; toko → "Siapkan kasir di
  outlet" (`kasir`, done with an active `PosRegister`) and Gudang required; mitra → "Tambah mitra dan harga mitra"
  (`mitra`); grosir → "Masukkan pelanggan langganan" (`termin`, done when a customer has payment terms). (2) **Atur
  gudang & lokasi stok** (`gudang`, optional unless toko): done with 2+ active locations or an address on one. Tour
  routes may be `(name, arg)` (`start_guide._url`). (3) **Empty pages point the way**: `{% first_use "invoices" as
  fu %}` (merchant_nav) + `merchant/_first_use.html` on Invoice penjualan, Produk, Pelanggan and Supplier when the
  company has none at all (`start_guide.FIRST_USE`: what the list is for, ways to fill it filtered by plan and menu,
  "Tunjukkan caranya" and Mulai di sini; viewers get no buttons); a filter that matches nothing keeps the page's own
  message. A new list worth it gets an entry in `FIRST_USE` / `_FIRST_USE_MODELS`.
- **Bantuan and Coba dulu** (2026-12-21, onboarding items 4-6; tests `HelpPanelTests`, `PracticeCompanyTests` in
  `tests/test_start_guide.py`): the top bar's "?" (`<details id="pd-help">`, script in `base.html`) fetches
  `merchant-help` `/books/bantuan/?path=` (`orders/page_help.build`, in `sites.SITE_PAGES`) each time it opens: the
  page named by the sidebar link that claims the path (`_link_for`, so forms and detail pages get their list's help),
  its text from `PAGE_HELP` (per link label; add one for a new everyday page), Kenali layar (intro tour), Mulai di
  sini, Pintasan keyboard, and **Tanya lewat WhatsApp** to the company's reseller (`ResellerPartner.phone`) else the
  platform's sales WhatsApp (`trial.sales_contact`), prefilled with the person, company and page. **Perusahaan
  latihan**: Mulai di sini's "Coba dengan data contoh" (`settings.manage`, action `practice`,
  `start_guide.open_practice`, audit `store.practice_opened`) builds one `demo_company` "Latihan <company>" per
  person with them as admin and opens it; pressing again opens the same one (`practice_company`). Demos show no
  plan banner on Beranda.
- **Every bad row at once** (2026-12-21, onboarding item 7; tests `PlainProblemsTests`,
  `SupplierAndCustomerProblemsTests` in `tests/test_product_import.py`): Impor produk, Impor supplier and Impor
  pelanggan no longer stop at the first bad row: each row is checked and every message is collected into
  `apps.shops.tabular.RowProblems` (`problems` list; the message shows 8 and counts the rest; product import's
  `setup_views.ImportProblems`), still all or nothing. Impor produk's Periksa dulu lists them (`ip-problems`). Product
  number cells are read as typed (`_cell_number` via `parsing.parse_amount`: "Rp 55.000", "55.000,50"; stock and
  sizes whole) and each message names the column with its meaning ("price (harga jual) “lima puluh” bukan angka").
  A new row-by-row import raises `RowProblems` the same way.
- **The monthly summary starts on, by email and WhatsApp** (2026-12-20, user chose "owner email defaults" and "by
  WhatsApp too"; test `OwnerSummaryDefaultTests` in `tests/test_start_guide.py`): `provisioning.install` saves an
  `AnalysisDigest` switched on, monthly, to the owner's email and phone. `AnalysisDigest.whatsapp` (migration
  `channels/0023`, max 10 numbers, `msisdn`-checked) is sent through the company's own WhatsApp account
  (`StoreWhatsAppSettings.ready`, kind `sales_summary`) with the summary text and the Rekonsiliasi penjualan link;
  without a connected account only the email goes and `last_error` says so; nothing at all → `DigestError`.
- **API integrasi** (2026-12-04, user decision: for client integrations, read-only first; `apps/api` (app label
  `books_api`), DRF, `/books/api/v1/` (the shop's `/api/` is a different, switched-off API); tests
  `tests/test_books_api.py`). **Who may use it** (2026-12-05, user: "not everyone can access this API"), all checked
  on every call in `auth.HasCompanyKey`: (1) the platform partner switches it on per company on Konsol partner ›
  company page › API integrasi (`ApiAccess`, no row = off, `keys.set_access`, audit `api_access.enabled/disabled`,
  also in the platform log); off refuses every key (403) and no key can be made; keys made before this stay working
  (migration `books_api/0002` switched their companies on and gave them every group). (2) Only a company admin makes,
  changes (`update_key`: name, groups, IPs, validity restarted; the secret never changes) and revokes keys
  (`api.manage`; audit `api_key.created` / `.updated` / `.revoked`). (3) Each key has data groups `ApiKey.scopes`
  (`keys.SCOPES`: katalog, penjualan, pembelian, akuntansi; each view sets `scope`; company/root need none; root lists
  only reachable endpoints), validity `expires_at` (30/90/180/365 days or none; expired = 401 "kedaluwarsa"; the page
  shows "Berakhir dalam n hari" from 14 days) and optional `allowed_ips` (addresses/CIDR, max 20, read with
  `config.ratelimit.client_ip`). `pdk_…` is shown once, only its SHA-256 is kept (`ApiKey`), max 10 live.
  `Authorization: Bearer pdk_…` (or `X-Api-Key`) → `ApiKeyAuthentication` → `ApiClient` (deliberately **not**
  `is_authenticated` for Django, so session middlewares ignore it) and `HasCompanyKey`: 403 when the company is
  switched off, 402 when its trial/period expired, 403 on `needs_full_books` views for a plan without Akuntansi
  lengkap. Throttle `api_key` (`API_RATE`, default 120/min), JSON only, 100 per page (`page_size` ≤ 500). Endpoints:
  company, warehouses, categories, products (+variants), stock (products and variants per warehouse), customers,
  invoices (+items, payments), credit-notes, and with full books suppliers, bills, journal-entries, accounts,
  reports/profit-loss, reports/balance-sheet. Every queryset filters on the key's store; nothing writes. A new endpoint
  goes in `apps/api/views.py` + `urls.py` and in `page_views.ENDPOINTS` (the page lists them), with `extend_schema`
  (tag + Indonesian summary, `listing(...)` for its filters). **Swagger** (drf-spectacular): `/books/api/v1/docs/`
  (Swagger UI, "Authorize" with the key) and `/books/api/v1/schema/` (OpenAPI 3), open without a key, listing only
  `/books/api/v1/` paths; the key scheme is `apps/api/schema.py` (`kunciApi`). Keep the schema at 0 warnings
  (`manage.py spectacular --validate`): type-hint `SerializerMethodField` getters.
- **Laba rugi, Neraca, Arus kas in the classic layout** (2026-12-04, user asked for the traditional "Standar" report
  look, then "old school, text only, like an IPO company's statements"): `accounting/classic.py` turns the `reports`
  output into rows (head / line / sub "Jumlah …" / key / grand) and `templates/merchant/_classic_report.html` prints one
  serif sheet (COMPANY NAME, TITLE, period, "(Dinyatakan dalam Rupiah, kecuali dinyatakan lain)" via
  `{% currency_name %}`, period columns, indented accounts, rule above subtotals, double rule under the grand total,
  "Belum diaudit" footer). Statement figures use `|amt` (no currency symbol, negatives in parentheses, zero "-").
  **Every page of the Laporan Keuangan menu** (Laba rugi, Neraca, Arus kas, Neraca saldo, Buku besar, Laporan kuartal,
  Laporan keuangan lengkap, Rekap invoice per channel, Ekspor data penjualan, Penjualan semua channel, Penjualan
  bulanan; user decision 2026-12-05 "all report in that format so it can be used for ipo company") is wrapped in
  `<div class="ipo">`: CSS block "Financial statements, old-school" at the end of `merchant-shell.css` makes panels,
  tables, pills and notices plain black serif text. No tiles, charts, bars, avatars or status colours on these pages:
  key figures are a "Ringkasan" text table, each table says "(Dinyatakan dalam …)", deductions print in parentheses,
  tables end in a Jumlah row, filters are `no-print`. A new report page uses `.ipo` + `|amt` the same way.
  `reports.period` labels months in Indonesian (`_month_label`, never `%B`). Figures are unchanged; tests
  `tests/test_classic_reports.py`.
- **Privacy policy and terms** (2026-12-05): the platform's own pages are `PLATFORM_PRIVACY_URL` /
  `PLATFORM_TERMS_URL` (default https://patuhdata.id/privacy and /terms; templates `{{ privacy_url }}` /
  `{{ terms_url }}`). Linked on sign-in, kasir sign-in and password pages (`registration/_legal_foot.html`, with "Dengan
  masuk, Anda menyetujui …" on the sign-in pages), the back-office sidebar foot, the partner console, the
  platform footer, Pengaturan › API and Swagger (`termsOfService`). `/privacy/` and `/terms/` on the system's own
  address redirect there; on a shop's storefront they stay that shop's own policy. Never write legal text in-app.
- **The system's name is one setting**: `PLATFORM_NAME` (default `Patuhdata`). Templates print `{{ platform_name }}`;
  never type the name into a template. The sign-in page (`registration/merchant_login.html`, `static/css/login.css`)
  is a standalone centered card: name, two labelled fields, show-password, one blue Masuk button, forgot-password.
  Domains (`lakuin.store`) and the `lakuin-*.svg` brand files are infrastructure and have not been renamed.
- **Pesanan shows every order by default** (website, manual, cash register and marketplace). The Channel row starts
  with a "Semua" chip; `?sumber=web` narrows to the store's own orders and says so in a banner. The stage tabs live in
  `_orders_list.html` so they refresh with the list, and their counts follow the filters. The three work-queue tabs
  (Perlu dicek, Perlu dikemas, Siap kirim) count only orders the store packs and ships itself
  (`scope.marketplace_orders` excluded): a marketplace moves its own parcels, so a marketplace card has no pack or
  ship buttons, only courier, resi (with copy), the marketplace status and the review flag (`ChannelOrder.attention`).
  "Unggah label resi" (`orders/resi_labels.py`, `label_views.py`) reads PDF labels with pypdf, no OCR engine.
- **Status di file** (`channels/status_choice.py`, `ImportPreference.status_map` per import kind, migration
  `channels/0012`; tests `tests/test_import_status_choice.py`; 2026-11-30, user decision: both imports). Every status text
  in an imported file is listed with its count and the system's guess, and the person picks what it becomes; the choice
  is remembered per person and company. Impor pesanan: "Periksa status file" (`merchant-import-statuses`, htmx, writes
  nothing) → Selesai / Dikirim / Diproses / Dibatalkan / Retur / Lewati, applied by `import_orders(status_map=)`
  (`MarketplaceOrder.state_override`; "Lewati" leaves even an already imported order untouched). Dibatalkan and Retur
  are separate ticks now (`import_prefs.STATES` has `returned`; an old saved "cancelled" also means returned until the
  person saves again). Sales sheet: the row's own Status text stays in paste column 14 and `parse_paste(status_map=)`
  decides Penjualan / Retur (invoice + nota kredit) / Dibatalkan-lewati; default Sales or empty = sale, retur words =
  return, anything else skipped.
- **Each person's import and Pesanan defaults** (`channels.ImportPreference` per user and company, `channels/import_prefs.py`;
  tests `tests/test_import_preferences.py`, 2026-11-26): Impor pesanan starts on the person's saved statuses, category,
  historical mode and "Tampil di Pesanan", saved only when "Simpan pilihan ini sebagai bawaan saya" is ticked. An import
  marked "Tidak" sets `ImportBatch.show_in_orders=False`: its orders stay in Invoice penjualan and the books but Pesanan
  hides them (banner "Tampilkan juga" → `?sumber=semua`). Pesanan without `?sumber` opens on the person's saved view
  (`all` or `web`, "Jadikan tampilan bawaan saya" → `merchant-orders-view`).
- **The back office lives under `/books/`** (it was `/merchant/`, a word that suits a shop, not an accounting
  product). Old `/merchant/...` addresses redirect (`config/views.py:legacy_merchant`: 301 for GET, 308 for
  anything else, `/merchant/login/` goes to `/login/`), so bookmarks, invite emails and forms in flight keep
  working. Route names (`merchant-*`), template folders and view functions keep the old word on purpose: nobody
  sees them. A new back-office route is `path("books/...")`. Dropping the prefix entirely was ruled out: it
  collides with `orders/<id>/`, the site root and storefront paths (`products`, `feeds`, `integrations`).
- **The first page is the login** (`HOME_IS_LOGIN`, default 1; `tenancy.opens_on_login`): `/` on the system's
  own address redirects to `/login/` (or the dashboard when signed in), and the storefront gate lets
  it through. A store's own subdomain or custom domain, and `?store=slug` links ("Lihat toko"), keep the
  storefront; `/start/` and `/stores/` stay reachable. Tests run with it off (`tests/conftest.py`).
- **The SKU rule (retail standard, user decisions 2026-12-07: "parent SKU and variant SKU", then "a variant is SKU +
  Nama Varian; the parent SKU is needed only without variants and hidden once variants are active; call it SKU"):** every
  item that is sold and counted has exactly **one SKU** with its stock. A product without variants is that item (its
  "SKU" is required). A product with variants is sold only through its variant rows; its own `Product.sku` is **hidden**
  on the page (kept, or made by `views._parent_code` from what the variant SKUs share, e.g. M2601, else the name; never
  typed, never stocked, never sold). **The product page's Varian section** (2026-12-08, user: "ukuran is very important
  in fashion", plus attribute columns; `product_variants.html` table, `product_variant_row.html` `<tr>`,
  `ProductVariantFormSet` prefix `variants`, saved with the product) is one row per variant: **Warna**
  (`variant_name`), **Ukuran** (`size`, upper case), the person's own attribute columns ("+ Kolom atribut": Bahan,
  Motif…, kept in each row's hidden `attributes` JSON), **SKU** (required, typed, never built from the size), barcode,
  harga jual (empty = product price), harga pokok, stok (total; per warehouse in Kelola stok), aktif, ×. The name is made
  from the columns ("Hitam / 41 / Katun", `ProductVariantRowForm.clean`); Warna is the `VariantGroup` (Kelola stok
  grouping, photos); a repeated name is refused. "Buat varian sekaligus" (Warna × Ukuran, chips for Baju S–XL, XS–XXL,
  Celana 28–34, Sepatu 36–45, All Size) fills rows with the SKU left to type; "+ Tambah varian" starts on the colour
  above. An older row named "Hitam / 41" without parts shows them split. On phones each row is a card. **Price per
  variant** (2026-12-08, user: "does the parent price still needed?"): each row's Harga jual is required (an older row
  that followed the product shows the product's price); with variants the product's Harga panel is hidden and
  `Product.price` = the lowest variant price ("mulai dari", set by `_settle_product_sku`); without variants SKU and
  price are required there. **Saving the page** (2026-12-10, user: "fix the product save, cater for client needs"; tests
  `tests/test_product_save.py`): money boxes are read as typed (`forms.typed_amount`: 55.000, Rp 89.000, 89.000,50,
  89000.00); a new product's Stok awal goes through `set_quantity` "opening" (movement `setup`, a Penyesuaian once the
  books run, which needs a harga pokok), never a bare `on_hand`; Gudang awal prefers a warehouse over an outlet; a deleted
  variant row whose stock has movements is set to 0 as a "correction" first, then switched off (message says so); a
  product holding stock that gets its first variant rows must divide it (row stocks add up to it, notice on the page)
  and the units move as `transfer_out`/`transfer_in` at the product's old cost, no journal (`variant_merge.move_units`).
  "Buat varian sekaligus" also takes Harga jual / Harga pokok / Stok for every new row.
  **Harga pokok is never edited silently** (2026-12-11, user: "make sure the backend backbone is good as well";
  `stock_adjustments.revalue_cost`, called by `views._revalue_changed_costs` before the product page saves;
  `CostChangeTests` in `tests/test_product_save.py` with the worked example): once the books run, a new cost for a
  product or size that still holds units posts one Penyesuaian "Koreksi salah catat" per warehouse (units out at the
  old cost, back in at the new), so Persediaan moves by units x (new − old) against 6960 and the Kartu stok, value by
  item and every later HPP agree (12 @ 80.000 → 90.000: +Rp120.000). Refused when units are reserved, at a mitra or in
  open stok minus, or when the value needs approval (then via the Penyesuaian page). Before the books start, or with
  no units, the cost is simply typed. Also refused on the product page: ticking "Produk digital" while stock is held,
  and switching off a size that still holds stock (set it to 0 or delete the row); `inventory.stock_valuation` counts
  a switched-off size still holding units (older data) and a product's own undivided units.
  **Full width with variants** (2026-12-10): `.pf-layout.pf-wide` (server class from `form.has_variants`,
  toggled by the script) lets the Varian table span the page under sections 1-2 while the rail stays beside them; the
  script's first refresh waits for DOMContentLoaded because the rail is parsed after it (before, a full page load never
  hid the product's Harga panel). **Pages of 20 rows** in the browser (`paginate` in `product_variants.html`): every row
  stays in the form, new rows open the last page, a refused save opens the first page with an error. `views._settle_product_sku` refuses a product with neither SKU nor variants. The
  varian dialogs (`_variant_group_dialogs.html`, `merchant-variant-group`) are no longer on the page (the view stays for
  old posts); `VariantGroup.sku` is unused ("" for new rows). Never add a second SKU level again. **One colour + size, one SKU** (2026-12-14, `SameColourAndSizeTwiceTests` in
  `tests/test_product_save.py`): the Varian formset refuses an active row whose `variant_dupes.key` (colour with the
  size's digits taken out, size, other attributes) another active row has, so "Black 36 / 36" beside "Black / 36"
  cannot be saved again; a switched-off row is not compared.
  **Impor produk with sizes** (`setup_views.split_rows` / `plan_variants` / `apply_variants`, tests `VariantImportTests`
  in `tests/test_product_import.py`): column `sku_induk` (aliases sku induk, kode induk, parent sku); a row whose
  sku_induk differs from its sku is one size of that product (`color` = varian, `size` = ukuran; empty → Standar / All
  Size), with its own price, cost_price, barcode, weight and stock (set at Gudang Utama through `set_quantity`: movement
  before the books start, Penyesuaian after, which needs a cost price). Rows sharing a sku_induk are one product (made
  from the first row when new, price = the lowest size price); a row with sku_induk = sku is the product's own row and
  may not carry stock. A size is matched by its SKU, else by colour + size (its SKU then changes to the file's), else
  made; SKUs are kept exactly as written. A row without sku_induk whose SKU is already a size updates that size. **A SKU
  that is still a product of its own** (sizes kept as separate products) is folded into the SKU induk with
  `variant_merge.merge` (stock moves without a journal, history stays on the old product, mappings follow), unless
  `variant_merge._problems` names a reason. Refused: a SKU of another product's size, a colour + size twice, a SKU induk
  that is a size, or a SKU induk product still holding stock without sizes. The CSV template shows the pattern (M2601 with
  M2601-BLK-41 / -42 / M2601-WHT-41, and a product without sizes).
- **Product list** (2026-12-10, user: "product list ... toggle to see the variants ... easy for the user to read";
  `orders/views.py:_product_rows`, `templates/merchant/product_list.html`, CSS block "Product list" `pl-*`; tests in
  `tests/test_product_variants.py`): `/books/setup/products/` is its own page now, not `entity_list.html`. One row per
  product: photo, name with "2 warna · 8 varian" (or its SKU when it has no variants: the parent SKU stays hidden),
  category path, price or price range of its active variants, stock (free less open stok minus, red when minus,
  "Habis" at 0), status, Ubah. The › button (or "Buka semua varian") opens the sizes under the product, grouped by
  warna (`VariantGroup`, photo), each with Ukuran / SKU / Harga / Stok / Status. A search (name, SKU, variant SKU or
  name, barcode) opens the matching product with that size marked; chips Semua / Aktif / Nonaktif (`?status=`). Open
  minus is fetched once per page (no query per row); the script binds to the table, never `document`.
  **Search, filters, bulk** (2026-12-12, user: "product list & search"; `catalog/product_list.py`, view
  `orders/views._product_list`; tests `tests/test_product_list_search.py`): every word must match name, merek, SKU,
  barcode, a size's SKU / name / barcode or a `SkuAlias`; Kategori (with its sub-categories, "-" = tanpa), Stok
  (`ada` / `habis` / `minus`), Perlu dilengkapi (`tanpa_hpp` / `tanpa_foto` / `tanpa_kategori`), Urutkan (terbaru,
  nama, harga, stok paling sedikit, terlaris 30 hari); stock filters read `annotate` (`stock_all` = active sizes'
  stock − reserved, else `stock_shown`); tiles from one aggregate query (`counts`; an `Exists` inside an aggregate
  filter breaks on PostgreSQL, so it is annotated first); bulk Aktifkan / Nonaktifkan / Pindah kategori on ticked
  rows (`catalog.edit`, max 200, all or nothing, audit `products.bulk_changed`); "Unduh CSV" one row per SKU of the
  filtered list. `test_catalog_scale` keeps the page under 35 queries.
  **Ubah harga sekaligus, Penjualan & stok, Salin produk** (2026-12-12, user: "please continue on the product";
  tests `test_bulk_price_change_*` / `test_the_product_page_shows_sales_and_stock` in
  `tests/test_product_list_search.py`, `tests/test_product_copy.py`): bulk action `harga` (`product_list.change_prices`:
  naik/turun %, naik/turun Rp or set, rounded half up to Rp1 / 100 / 1.000; each active size gets its own price, the
  product = the lowest size price; refused whole when any price ends ≤ 0; books nothing; audit in
  `products.bulk_changed`). The product page's rail panel "Penjualan & stok" (`catalog/product_activity.summary`: units,
  value and orders of the last 30 days from order lines (cancelled/pending/opening out), last sale, free stock, stock
  value at cost, days of cover; links Kartu stok, Riwayat stok, Invoice). "Salin produk" on the product page opens
  `/books/setup/products/new/?salin=<id>` (`catalog/product_copy.py`): every product field and each active size row
  (warna, ukuran, own attributes, prices, weight) copied; SKU, barcode, model number, photos, digital file and stock
  never; the name gets "(salinan)"; nothing is saved until the page is.
  **Label barcode** (2026-12-12, `catalog/product_labels.build`, page `/books/products/label/?ids=…`
  `merchant-product-labels`, standalone print page `merchant/product_labels.html`; button "Cetak label barcode" in the
  product list's bulk bar (GET, new tab) and "Cetak label" on the product page; test
  `test_barcode_labels_one_per_sku_or_as_many_as_the_stock`): one label per SKU (a product without sizes, or each
  active size) with name, size, Code 128 of the barcode else the SKU (`orders/barcodes.py`), price (hideable); jumlah 1 /
  2 / 5 / 10 per SKU or "Sebanyak stok" (free stock; SKUs without stock skipped and counted), max 1.000 per print;
  sizes thermal 50 × 30, 40 × 30 (one label per page, `@page` sized) and A4 3 × 8 (70 × 37 mm). Reads only.
  **Warehouse kit: scanner + label printer** (2026-12-17, user: "continue … the product and the barcode ecosystem";
  tests `tests/test_barcode_warehouse.py`): a goods receipt's page has "Cetak label" (`?penerimaan=<id>`,
  `product_labels.from_receipt`, count `RECEIPT_COUNT`: one label per unit received, the same SKU on several lines
  merged; another company's receipt 404). Stok opname has a scan box (`#sc-scan-box`, shown while counting): each line
  carries `data-codes` (SKU | barcode | SkuAlias, lower case, `views_counts._attach_codes`); Enter adds 1 (or `12*CODE`)
  to that line's Dihitung box and marks the row, an unknown code warns; saving is the ordinary save. **Terima barang
  has the same scan bar** (`#gr-scan`; `views_receipts._receipt_catalog` sends `codes`): a scan adds to the row of
  that SKU, else fills the first empty row (cost from the item) or adds one. The bar's look is shared CSS
  (`.sc-scan`, `.sc-scan-last`, `tr.sc-hit` in `merchant-shell.css`); a new scan page reuses it.
  **Cek kemas pesanan** (2026-12-17, the check before shipping; `tax/pack_check.py`, `pack_check_views.py`, pages
  Stok & Produk › Cek kemas pesanan `/books/stock/cek-kemas/` (`?q=` invoice number, marketplace order number or resi;
  one match opens it) and `.../cek-kemas/<invoice>/`, permission `sales.pack_check` (admin, manager, ops, warehouse),
  in `SITE_LINKS` (scoped by `Invoice.warehouse`); tests `tests/test_pack_check.py`): the invoice's goods lines in
  pieces (qty x unit_factor) with `codes` (SKU, barcode, aliases); each scan counts on its line, a code not on the
  invoice is "SALAH" until "Barang salah sudah dikeluarkan", "Selesai" only when every line matches, and
  `pack_check.record` checks the counts again and logs `invoice.pack_checked` (who, pieces). Books nothing, moves no
  stock (the invoice already did). A void invoice says "Jangan kirim".
  **Riwayat perubahan produk** (2026-12-12, user: "what else is missing"; `catalog/product_history.py`, tests
  `test_a_save_of_the_product_page_records_what_changed`, `test_each_product_keeps_a_history_of_what_changed`): the
  product page's save logs `products.updated` with `changes` (nama, kategori, merek, status, and SKU / barcode / harga /
  harga pokok, or one line per size "Varian SKU: nama · harga · pokok"), old → new, from `snapshot(pk)` read from the
  database before and after; every bulk change logs `product.bulk_changed` on each product touched; the page shows them
  folded as "Riwayat perubahan". **Unduh CSV is the import file** (`product_list.EXPORT_HEAD`: sku_induk, sku, nama,
  warna, ukuran, kategori, barcode, harga jual, harga pokok, status, then "stok tersedia (info)" and "terjual 30 hari
  (info)", which are not import columns, so an upload never moves stock; `test_the_csv_goes_back_in_unchanged_*`).
  **Impor produk no longer edits a cost silently**: a new harga pokok for a product or size still holding stock once
  the books run goes through `stock_adjustments.revalue_cost` (`setup_views._revalue`, a size following the product's
  cost too), refused with the row number when it cannot (reserved, mitra, minus, approval); the message names the PS
  documents (`test_an_import_revalues_a_new_cost_like_the_page`). A `status` column (Aktif / Nonaktif) is read; without
  it an imported row is still switched on. The product page's rail is not sticky with variants (it covered the table).
  **Buat barcode otomatis** (2026-12-12, `catalog/barcode_numbers.py`, bulk action `barcode` on the product list; test
  `test_empty_barcodes_get_an_ean13_of_their_own`): every ticked SKU without a barcode (a product without sizes, or
  each active size) gets an EAN-13 from GS1's in-store range: `20` + a 10-digit counter after the highest such number
  the company uses + check digit, never one a product, size or `ProductUnit` already has; a barcode already set is
  never replaced.
  **Hapus produk** (2026-12-12, `catalog/product_delete.py`, POST `/books/products/<id>/hapus/`
  `merchant-product-delete`, `catalog.edit`, audit `products.deleted` with the SKUs; section at the foot of the product
  page; `ProductDeleteTests` in `tests/test_product_copy.py`): only a product without history is deleted (frees its
  SKUs). `blockers` runs Django's delete `Collector`: anything outside `DISPOSABLE` (the product's own sizes, photos,
  prices, aliases, listings, empty stock rows) that the delete would remove, blank or is protected by (a sale, a stock
  movement, a lot, a review…) blocks it and is named (`NAMES`), as does stock still held; a new relation blocks by
  default. Otherwise: switch it off.
  **Switched-off sizes stay out of the opened list** (2026-12-15, PT Sinar's Zenko Max was entered twice, the old set zeroed
  with `set_quantity` "correction" and switched off: a size with stock movements can never be deleted, `InventoryMovement.variant`
  is PROTECT and the table is append-only; `_product_rows(show_off=)`, link `?varian=semua`, a search that names the size shows
  it; test `test_switched_off_sizes_stay_out_of_the_opened_list_until_asked_for`). The product page's edit table still lists them.
  **One stock and one sold figure, list and product page** (2026-12-22, user: "please improve the products here";
  `test_the_list_and_the_product_page_show_the_same_stock_and_sales`): stock = free units less open stok minus
  (`stock_all`, `product_activity.summary["free"]`, with "n terjual melebihi stok" on the page), sold 30 days =
  `product_activity.sold_lines` (tempo and mitra invoices count while unpaid; voided invoices, returned and opening
  orders do not). On phones (≤ 760px) each product is a card with price, stock and Ubah (CSS block "Product pages"),
  and the opened sizes hide barcode, harga pokok and nilai stok (`pl-more`).
  **Opened variants are full width** (2026-12-11, user: "make this full"): one block per colour (the `VariantGroup`, else
  `attributes["Varian"]`, else the part before " / " in the name), its head with sizes, stock and stock value; columns
  Ukuran / SKU / Barcode / the variant's own attributes (Bahan…) / Harga jual / Harga pokok (the size's, else the
  product's) / Stok / Nilai stok (units held x cost) / Status.
- **Varian & ukuran** (`catalog/variant_groups.py`, model `VariantGroup`, `ProductVariant.group`, migration
  `catalog/0032`; view `catalog/variant_group_views.py` at `/books/stock/produk/<id>/varian/` (POST add / edit /
  delete, permission `catalog.edit`); cards in `merchant/product_variants.html`, dialogs in
  `_variant_group_dialogs.html` after the product form; tests `tests/test_variant_groups.py`; 2026-11-30). One varian
  (a colour, motif, model) has one photo (PNG/JPG/WebP ≤ 5 MB, Pillow-checked), free fields ("Warna: Hitam") and many
  sizes. A varian has notes but **no SKU** (see the SKU rule above). It is step 3 of the product page ("Varian", right after Foto): a saved product lists one
  compact row per varian (photo, name, SKU, size chips with stock) and edits in the dialog (per-size SKU and price, add
  sizes, "39-50" = 12 sizes); a new product takes varian rows inside its own form (`vg_name_<i>`,
  `vg_sizes_<i>`, `vg_photo_<i>`, made by `views._create_typed_varian` in the same transaction; a wrong row saves
  nothing and keeps what was typed), and "Stok awal" hides while rows exist. The SKU table, Lainnya, attribute
  columns, the option builder and Harga grosir are no longer on the product page (saved wholesale tiers are kept:
  `_clean_wholesale` skips a post without them). **Each size is an ordinary
  `ProductVariant`** (own SKU, price, stock), so stock per warehouse, invoices, SKU mapping and the books are unchanged:
  named "<varian> / <size>", **SKU typed by the person per size** (user decision 2026-12-07: nothing is appended;
  `static/js/size-skus.js` turns the typed sizes into one SKU box per size, posted as `new_size` / `new_size_sku`, or
  `vg_size_<i>` / `vg_size_sku_<i>` on a new product; `variant_groups.check_size_skus` refuses an empty SKU, one typed
  twice, or one another item uses, naming the size and the owner, and saves nothing; live check
  `merchant-sku-check` `/books/stock/produk/cek-sku/`; tests `tests/test_size_skus.py`). Only callers that pass no
  `size_skus` (the marketplace product import, tests) get `<SKU induk>-<VARIAN>-<SIZE>`; an existing size's SKU changes
  in the dialog's per-size fields (`update_group(size_skus=)`, swaps allowed), attributes `{"Varian", fields…, "Ukuran"}`, **stock 0** (stock comes through Kelola stok / receipts /
  Penyesuaian). Refused: digital products, products with larger units, a product holding stock without variants (use
  Gabung jadi varian), a duplicate varian name, deleting a varian while a size holds stock (sizes with history are
  switched off, not deleted). The SKU table's "Varian (warna/model)" field puts existing sizes in a varian.
  `ProductVariant.image_url` = the varian's photo, else the product's first photo.
  **The SKU table** (`ProductVariantRowForm`, `product_variant_row.html`, `static/js/product-variants.js`): one row per SKU
  with Varian / warna, Ukuran, SKU, Harga, Stok, Aktif, plus attribute columns the person adds ("+ Kolom atribut", kept
  in each row's hidden `attributes` JSON; Varian and Ukuran are their own fields). A row's varian name finds or creates
  the `VariantGroup` (`BaseProductVariantFormSet._group`, case-insensitive), so typed rows become cards; the name
  defaults to "<varian> / <size>"; the SKU fills itself (`<product SKU>-<VARIAN>-<SIZE>`) until typed; a repeated
  varian + size is refused. The product-level Warna / Ukuran fields are no longer on the product page
  (`ProductForm` excludes `color`, `size`; Impor produk still fills them).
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
- **Gabung jadi varian** (`catalog/variant_merge.py`, page Stok & Produk › Gabung jadi varian at `/books/stock/gabung-varian/`,
  `catalog/variant_merge_views.py`, `Product.merged_into` (migration `catalog/0031`); permission `catalog.edit`; tests
  `tests/test_variant_merge.py`, built 2026-11-30). Folds size SKUs (M2601-41-Black, M2601-42-Black) into one product with
  sizes: `suggest_groups` reads the size from the SKU (`split_sku`: last part after the first that is a number or S…5XL),
  `plan` checks without writing, `merge` (all or nothing) makes each source a variant of a new or existing parent. The
  variant takes the source's SKU, barcode, cost, price/mitra price/weight when they differ from the parent's; the units
  move per warehouse as `transfer_out` / `transfer_in` (source `variant_merge`, same cost, **no journal**). ChannelSku,
  ChannelListing, PriceListItem, ReorderRule and BundleItem are repointed to the variant; a mitra's own price moves to the
  parent only when every size had the same one (else refused). The source stays for its history: inactive, SKU
  `<sku>~<id>`, `merged_into` = its variant. Refused: variants already, digital, lots, larger units, reserved units, mitra
  stock, open stok minus, open PO / sales order / uninvoiced surat jalan / stock request / stock count / active recurring
  invoice. Units that come back to an old SKU later (void or credit note of an old invoice) are listed by `leftovers`,
  warned by `controls.merged_products` and moved on with `sweep` ("Pindahkan ke varian" on the page).
- **Sub-categories** (2026-11-27, `Category.parent`, migration `catalog/0030`, `catalog/categories.py`; tests
  `tests/test_categories.py`): up to 3 levels (`Category.MAX_DEPTH`), shown as a path "Sepatu › Sneakers" (`__str__` is
  the path, so every picker shows it); `clean` refuses a loop or a 4th level. Impor produk reads "Sepatu > Sneakers"
  (`ensure_paths` creates missing levels; a single name finds an existing category anywhere). Kategori is in the short
  menu.
- **Product dimensions and attributes** (2026-11-26, migration `catalog/0028`): `length_cm`/`width_cm`/`height_cm` (P × L × T),
  `weight_grams`, and `brand` (Merek), `barcode`, `color` (Warna), `size` (Ukuran), `material` (Bahan), plus
  `attributes` JSON for any other "Nama: Nilai" (form field `attributes_text`, `forms.parse_attributes`). The product
  page shows them in one "Dimensi & atribut" card with the live volume weight (P × L × T ÷ 6000 kg;
  `Product.volume_weight_grams`, `shipping_weight_grams`). They describe the product only: prices, stock and the books
  never read them. A product barcode is looked up like its SKU in `invoice_batch._products`.
  Marketplace listing fields (migration `catalog/0029`, card "Detail marketplace", `ProductForm.MP_FIELDS`): `condition`
  (Baru/Bekas), `model_number`, `min_order`/`max_order`, `country_of_origin`, `warranty_type` + `warranty_months`,
  `shelf_life_days`, `bpom_number`, `halal_number`, `sni_number`, `dangerous_goods`, `insurance_required`, `showcase`
  (etalase), `video_url`, `size_chart_url`, `shopee_category`, `tokopedia_category`. Impor produk reads them in English or
  Indonesian and maps sellers' words (`CHOICE_WORDS`: "Bekas", "Garansi toko", "Baterai", Ya/Tidak); an unknown word or
  number names the row. Its bulk update writes only the columns the file filled (`used`), so batches stay large.
- **Impor produk** (`orders/setup_views.py`: `parse_import_rows(key=)`, `plan_import`, `import_products(key=)`, page
  Stok & Produk › Impor produk; tests `tests/test_product_import.py`): switch "Pakai SKU sebagai kunci utama" (on: match by
  SKU; off: match by name and give that product the file's SKU, refused when the SKU belongs to another product or two
  products share the name). A blank cell keeps what the product has (stock too); a new product needs name, sku, price.
  **harga_mitra** (2026-12-22, onboarding PT Sinar's mitra ABShop; `PartnerPriceColumnTests`): the general mitra price
  (`ab_shop_price`, aliases harga mitra / partner_price / harga reseller) on a size row or a product without sizes;
  blank keeps it, Periksa dulu lists "harga mitra"; a mitra's own `PartnerProductPrice` still wins.
  "Periksa dulu" (htmx, `_product_import_preview.html`) shows per row baru / perbarui (what changes) / perbaiki and writes
  nothing; one bad row refuses the whole file. Headers in Indonesian and Accurate's item list are mapped by
  `HEADER_ALIASES` (incl. panjang/lebar/tinggi, one "dimensi" column "32x20x12", merek, barcode, warna, ukuran, bahan; any
  column "Atribut: X" merges into `attributes`). Sizes come in with `sku_induk` rows (see the SKU rule).
- **Siapkan pembukuan** (`orders/onboarding.py:books_setup_steps`, Beranda; tests `tests/test_books_setup.py`): five steps in a
  shop's order (tax profile, kas & bank, products with cost price, saldo awal, first sale), each ticked from data with a hint
  saying what is missing. The automatic "Kas & bank utama" alone does not tick the bank step. A sale made before
  Saldo awal turns the Saldo awal hint into "stok senilai Rp… belum masuk buku" (`inventory.opening_stock["to_book"]`;
  the Saldo awal page itself shows stok sekarang / sudah terjual / dicatat; 2026-12-18). The CSV product import
  (`setup_views.import_products(actor=)`) leaves an `adjust` movement for every stock change, like Kelola stok; once the
  books run it also records Penyesuaian stok documents (`stock_adjustments.book_moved`) that book the value.
- **Beli tunai** (`accounting/cash_purchase.py:buy_for_cash`, page Pembelian › Beli tunai at `/books/accounting/beli-tunai/`,
  permission `purchase.cash`; tests `tests/test_cash_purchase.py`): goods bought and paid on the spot, for retail SMEs. One
  transaction runs `create_bill` → `receive_bill` → `pay_bill` for the full total, so it writes no journal lines of its own
  and is an ordinary paid bill everywhere (Persediaan / Utang usaha, then Utang usaha / Kas). Every line must be a catalog
  product or variant in whole units (an expense paid in cash is Biaya operasional). The buyer records and pays by nature,
  so `maker_may_not_check` does not apply; above the `bill_payment` approval threshold the page refuses and sends the
  person to an ordinary bill. The picker takes a name, SKU or variant barcode (resolved in the browser) and Enter adds a
  row, so a scanner works; an optional nota photo is attached to the bill. Rows stack on phones.
- **Ringkasan pembelian** (`accounting/views_purchase_hub.py`, `templates/merchant/purchasing.html`, first link of the
  Pembelian sidebar group, `/books/accounting/pembelian/`; tests `tests/test_purchasing_hub.py`): the flow usulan → pesanan →
  penerimaan → tagihan → bayar as five step cards with what waits at each (late POs, receipts not billed, bills past due or
  due in 7 days, each with a "Bayar" link to the supplier's multi-bill payment), tiles, and a shortcut to every purchasing
  document. Reads only. Without `books.view` (warehouse) it shows the first three steps and no payables. The sidebar group
  lists the documents in that flow order; "Buat tagihan" is in Buat baru and the bill list's header, not the sidebar.
- **Purchasing documents** (`accounting/purchasing.py`, `supplier_notes.py`, `stock_counts.py`,
  `orders/stock_requests.py`; permissions `purchase.order`, `stock.count`, `stock.count_approve`,
  `stock.request`, `stock.request_approve`, `stock.send`): a purchase order books nothing; each goods receipt
  against it adds to `received_quantity` (never above the order) and posts Persediaan / GRNI; the bill is
  made from the receipt. A debit note takes Utang usaha down and returns stock at the bill's price, never
  above what is unpaid. A stok opname applies its difference on top of today's stock (the system quantity is
  frozen when counting starts) and posts 6960 / Persediaan on approval by a different person. A stock
  request moves stock out at *send* (in transit, counted by `inventory.reconciliation`) and in at *receive*;
  missing units are a loss in transit at cost. None of these edit or delete a posted document: correct with
  a new document.
- **Uang muka pembelian** (2026-12-12, user: "continue whats left and missing"; `accounting/supplier_advances.py`,
  models `SupplierAdvance` / `SupplierAdvanceRefund`, `BillPayment.advance` + method `advance` (migration
  `accounting/0049`), account **1350 Uang muka pembelian** (a control account: manual journals refused), page
  Pembelian › Uang muka pembelian `/books/accounting/uang-muka-pembelian/` (+ `<id>/`), `views_advances.py`,
  `books.edit`, idem scopes `supplier_advance` / `supplier_advance_refund` / `bill_advance`, audit
  `supplier_advance.paid/refunded/voided`, `bill.advance_applied/unapplied`; tests `tests/test_supplier_advances.py` with
  the worked example). A DP to a supplier before its bill (optionally on a PO), numbered `UMP/<year>/0001`:
  `("supplier_advance", id)` 1350 / bank, strict; above the `bill_payment` approval threshold it waits (same kind,
  payload `advance`, `approvals._bill_payment` dispatches to `views_advances.pay_from_payload`). "Pakai uang muka" on
  the bill page (`apply`): a `BillPayment` without money, `("bill_payment", id)` 2300 / 1350, so bill status and aging
  are unchanged in kind; "Batalkan pemakaian" (`unapply`) reverses it and removes the row. "Supplier mengembalikan"
  (`refund`): bank / 1350 `("supplier_advance_refund", id)`. Void only while unused, unrefunded and not bank-matched.
  `controls.supplier_advance_tie` compares 1350 with `open_total`. Links from the supplier page (notice of what is left)
  and the PO page. Not built: foreign-currency advances, PPN on a DP (faktur uang muka is the supplier's).
  **From the old books** (2026-12-13, `MigratedDetailsTests` in `tests/test_trial_balance_import.py` with the worked
  example): Accurate's "Uang muka pembelian" maps to 1350 (no longer prepaid 1550) and the migration page has "Rincian
  Uang muka pembelian" (`trial_balance.add_opening_supplier_advances`, paste `supplier; jumlah; keterangan`, all or
  none, unknown supplier added, any case): each row is an advance with `method="opening"` on the Saldo awal date,
  no entry of its own (the opening entry holds it; the backlog skips it), used and refunded like any; voiding one
  books nothing (enter the right row again). `trial_balance.DETAIL_FORMS` holds each balance's form wording.
  **Supplier credit from a debit note** (2026-12-12, `CreditFromDebitNoteTests`, migration `accounting/0050`): a nota
  debit on a bill already (part) paid is no longer refused; the part above what was owed is `DebitNote.credit_amount`
  (the note posts 2300 for the rest and 1350 for it) and a `SupplierAdvance` with `debit_note` (`credit_from_note`, no
  entry of its own, not voidable by itself), used on the next bill or refunded like any advance; `Bill.amount_credited`
  leaves it out so a bill never goes below zero; voiding the note voids the credit, refused once it was used or refunded.
- **Odoo-style inventory additions (built 2026-11-23)**:
  - **Aturan stok minimum / Usulan pembelian** (`accounting/reordering.py`, model `ReorderRule`, page Pembelian ›
    Usulan pembelian at `/books/accounting/usulan-pembelian/`, `views_reorder.py`; tests `tests/test_reordering.py` with
    the worked example). A rule per product or variant, store-wide or per warehouse: minimum, maximum, multiple,
    supplier, lead days. Forecast = on hand − reserved + open PO lines (only POs bound for the rule's warehouse when it has
    one: `PurchaseOrder.warehouse`, which the receive dialog starts on) − open sales order backorder (store-wide rules
    only). Below the minimum it proposes maximum − forecast rounded up to the multiple; supplier = rule, else last PO/bill;
    price = last PO price, else cost. "Buat pesanan pembelian" makes one ordinary PO per supplier and warehouse through
    `create_po` (idem scope `reorder`). Beranda row "barang di bawah stok minimum". Permission `purchase.order`.
  - **Satuan barang** (`catalog/units.py`, `Product.base_unit`, `ProductUnit` name + factor ≥ 2, page Persediaan › Satuan
    barang at `/books/stock/satuan/`; tests `tests/test_units.py`). Stock, cost and movements stay in the base unit. An
    invoice line whose unit names a `ProductUnit` keeps "2 dus × price per dus" (`InvoiceItem.unit_factor`) while its
    order line moves 24 pcs at price / 12 (`sales._units`, `per_base`); edit compares the factor too. A credit note counts
    in the line's unit and restocks quantity × factor (refused when not whole pcs); a customer return (pcs) maps to a dus
    line only in whole dus. A PO line may be typed per dus: stored in pcs at cost / 12 with `unit_name`/`unit_factor` for
    display. A unit's factor never changes once made (old lines read it again on edit); removing a unit only hides it.
    Not for products with variants; batch invoices, POS and Beli tunai take base units only.
  - **Biaya perolehan / landed cost** (`accounting/landed_costs.py`, `LandedCost`/`LandedCostLine`, account 1460, bill
    category "1460", pages Pembelian › Biaya perolehan at `/books/accounting/biaya-perolehan/`, permission
    `purchase.landed_cost`; tests `tests/test_landed_costs.py` with the worked example). The freight/duty bill is an
    ordinary bill (paid, aged, withheld as usual) debiting 1460; an allocation spreads it (net of creditable PPN, whole or
    in parts) over goods receipt lines by value or quantity. The share of units still held (shelf + mitra, at most the
    units received) goes to Persediaan and the moving-average cost; the rest to HPP. Entry `("landed_cost", id)`.
    Void reverses and takes the cost back off, refused once fewer units are held. `controls.landed_cost_tie` ties 1460.
  - **Lot & kedaluwarsa** (`orders/lots.py`, `Product.tracks_lots`, `StockLot`, `StockLotMove`, pages Persediaan › Lot &
    kedaluwarsa at `/books/stock/lot/`; tests `tests/test_lots.py`). Lots are store-wide per product/variant and follow
    every quantity change from `inventory.record_movement` (`_follow_lots`), except transfers, mitra moves, reservations and
    stok minus. Receipts open lots (`GoodsReceiptLine.lot_code` / `expiry_date`, `with lots.receiving(code, expiry)`;
    a tracked line without a code gets `<receipt no>-<yymmdd>-<n>`); units leaving draw the soonest expiry first (FEFO
    among good lots, then undated, expired last so expired stock waits for Penyesuaian stok "rusak"); units coming back without a lot return to the lot drawn last, else `TANPA-LOT`. Switching on puts what
    is held into lot `AWAL`. A lot traces to its documents (recall). `controls.lots_tie` warns when lots ≠ held or an
    expired lot is still in stock; Beranda rows for expired and ≤ 30 days. **A lot chosen on a sale** (2026-12-10,
    `InvoiceItem.lot`, migration `tax/0035`; tests `tests/test_lot_on_sale.py` with the worked example): the invoice
    form's goods line shows a Lot picker for a tracked item (`_catalog` sends `lots`: holding units, not expired,
    soonest expiry first; empty = otomatis), posted as `lot[]`; `sales.clean_lines` checks it is the item's own
    (`lots.check_choice`), a newly chosen lot must not be expired (`check_fresh`), and `lots.drawing({order item:
    lot})` makes the commit draw that lot only ("Lot B tinggal 20, kurang untuk 25" refuses the invoice). An edit
    keeps or changes it; a duplicate goes back to otomatis. Units coming back to a sale's order line (void, edit,
    credit note) return to the lots that line drew (`_back_to_drawn`), and a buyer's return never counts as
    received (`receiving(returning=True)`). The lot prints as "Lot A · exp dd/mm/yyyy" (`InvoiceItem.lot_label`) on
    the invoice page, PDF, buyer link and surat jalan. **Beli tunai and a bill's "Terima barang" name the lot too** (2026-12-13, `LotOnPurchaseTests`):
    `receive_bill(lots={bill item id: (code, expiry)})`; a tracked line without one gets `<bill no>-<yymmdd>-<item id>`
    (never the lot drawn last); Beli tunai rows show Lot / Kedaluwarsa for a tracked item (`_catalog` sends `lots`,
    posted `lot[]` / `expiry[]`), the bill page's "Terima barang" opens `receive-dialog` with `lot_<id>` / `expiry_<id>`
    per tracked line when there is one; Impor tagihan with "Terima barang" gets the made codes.
    Not built: lots per warehouse, serial numbers.
- **The product is the books; the online shop is one optional sales channel** (decided 2026-11-16). What a
  partner installs is a *Perusahaan* (PT, CV, UD, distributor, personal trading business): say "perusahaan" on
  screen wherever the business is meant, and "toko online" only for the storefront. Code keeps `Store`,
  `merchant-*` and `store` on purpose. The sidebar follows an accounting product: Penjualan, Pembelian,
  Kas & bank, Persediaan, Akuntansi (Buku besar, Tutup buku & kontrol, Laporan, Pajak), then Saluran penjualan
  (Marketplace, Mitra, Toko online, Promosi), Pelanggan, Pengaturan. Beranda opens with the books
  (`_books_summary`: kas & bank, piutang, utang, laba bulan ini) for roles holding `books.view`.
- **Toko online is its own module** (`/books/toko-online/`, `orders/views.py:merchant_online_store`,
  `templates/merchant/online_store.html`): status, address, the setup checklist and the open/close switch
  live there, never on Beranda or in the sidebar foot. `Store.is_open` is enforced: off means
  `store_state` is "closed" (shoppers browse, no new orders), same as a lapsed subscription. The switch is
  admin/manager only and is logged (`store.opened` / `store.closed`).
- **The built-in online shop is switched off by default** (`STOREFRONT_ENABLED`, default 0; decided 2026-11-16:
  the system does not carry shopper traffic, online selling goes through connected channels such as
  marketplaces and, planned, Shopify with stock sync from Patuhdata). Off means: shopping paths
  (`availability.SHOPPING`: catalogue, cart, checkout, shopper account pages, sitemap, feed, `/api/`) answer
  410 with `storefront/unavailable.html`; `/` and `/account/login/` go to `/login/`; shopper sign-up shows the
  sales page; the sidebar hides the Toko online and Promosi groups (`Group.when="storefront"`). Still served:
  `/books/`, buyers' existing orders (`/orders/<id>/`), invoice links (`/i/`), payment webhooks, password reset.
  The code is kept, not deleted; tests run with it on (`tests/conftest.py`), `tests/test_no_storefront.py`
  covers off. A new shopper-facing route must be added to `SHOPPING`.
- **PPh withheld by the buyer** (`InvoicePayment.withheld`, `record_payment(withheld=)`, account 1520 PPh dibayar di muka):
  `amount` is what the payment settles, `withheld` the part the buyer paid to the tax office (bukti potong), so the money
  received is `amount - withheld` (`InvoicePayment.received`). The entry debits the bank for the net and 1520 for the
  withheld, credits Piutang for the whole; the invoice is paid. The multi-invoice receipt takes it per invoice
  (`receive_payment` allocations `(invoice, amount, withheld)`, inputs `pph_<id>`). The SPT Tahunan worksheet reads it as a
  credit (`fiscal.buyer_withholdings`, row "PPh dipotong pembeli"), so it is never typed as a manual credit too.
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
- **Uang muka kena PPN** (`tax/receipts.py`, tick "uang muka" on Terima pembayaran, PKP only; tests `tests/test_advance_vat.py`):
  a down payment before delivery is a PPN moment. `receive_payment(advance_vat=True)` backs the PPN out of the leftover
  deposit (`exclusive_price`) into `CustomerReceipt.deposit_vat`; the entry is Bank / Kredit pelanggan 2400 (DPP) + PPN
  keluaran 2100. `CustomerCredit.vat` carries that PPN; `apply_credit` and `refund_credit` take their share in proportion
  (`InvoicePayment.vat_settled` debits 2100 back), so the sale's PPN counts once. `controls.customer_credit` compares 2400
  with amount − vat. SPT Masa PPN lists `advances` and `advances_used`. Not built: the faktur uang muka itself in the
  Coretax XML (the worksheet only lists it); a refunded uang muka needs its faktur cancelled in Coretax by hand.
- **Penggajian** (`accounting/payroll.py`, `views_payroll.py`, pages Kas & bank › Penggajian at `/books/penggajian/`,
  models `Employee`, `PayrollSettings`, `PayrollRun`, `PayrollLine`; permissions `payroll.view` / `payroll.edit`; tests
  `tests/test_payroll.py` with a worked example). A run is drafted from active employees (one live run per month), edited
  per line (lembur/bonus in `extra`, TER rate), then posted as `("payroll", run)`: Gaji & upah 6200 + Beban BPJS perusahaan
  6210 against Utang BPJS 2160, Utang PPh 2150 and Utang gaji 2170, on `default_post_date` (a past month: its last day; the
  current month: the posting day). Each PPh 21 becomes a `Withholding` (`source_type="payroll_line"`), deposited from Setor
  PPh. Paying is `("payroll_pay", run)`, BPJS `("payroll_bpjs", run)`. BPJS rates and the Kesehatan/JP wage caps are
  per-store settings (2025 defaults) on gaji pokok + tunjangan tetap.
  **PPh 21** (`accounting/pph21.py`, tests `tests/test_pph21.py`): the three monthly TER tables are the Lampiran of PP 58/2023,
  every row checked against the official scan (2026-11-21; some websites misprint C 9,8–10,95 jt as 2%, it is 1,5%).
  January–November: TER of the PTKP category for bruto + company Kesehatan, JKK, JKM. December (`pph21_method="annual"`):
  Pasal 17 on the year's PKP (biaya jabatan 5% max 500 rb/month, employee JHT + JP, PTKP, rounded down to thousands) minus the
  year's earlier posted lines; negative is lebih potong, paid back in the net and recorded as a negative `Withholding`
  (`record(amount=)`). DJP's leaflet example (Tuan R, December 1.155.000) is pinned. `Employee.pph21_rate` / line
  `pph21_manual` override the table (empty: automatic). An employee who leaves (`Employee.left_on`) gets the same
  recalculation in the month they leave (`payroll.last_period`: biaya jabatan capped by months paid, full PTKP, no
  annualising) and is left out of later runs (`payable_employees`, which also skips anyone joining after the month).
  Every employee is treated as pegawai tetap; pegawai tidak tetap, the daily TER and bukti potong 1721-A1 are not built.
  Posting goes through `approvals.required(store, "payroll", gross, …)`. Void reverses while unpaid and the PPh 21 is not
  deposited. `controls.payroll_tie` ties 2160 + 2170 to the runs; Beranda asks to pay a posted run and to draft last
  month's. Slip gaji: `merchant-payroll-slip` (branded print page).
- **Laporan rekening pelanggan** (`tax/customer_statement.py:build`, `/books/customers/<id>/rekening/`, branded print page
  `tax/customer_statement.html`; tests `tests/test_customer_statement.py`): opening balance, invoices, payments, write-offs and
  credit notes (applied part) with a running balance, closing balance; void invoices left out; an invoice paid through a
  gateway or marketplace gets a "Lunas lewat" line. The closing balance equals `credit_limit.owed` (pinned). Unused customer
  credit is shown beside it, not netted. The open-item surat tagihan on Piutang pelanggan stays as it is.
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
- **Selisih & klaim marketplace** (`accounting/marketplace_adjustments.py`, page `/books/payouts/selisih/`, model
  `MarketplaceAdjustment`): money between the company and a marketplace that no imported payout carries (extra ongkir taken
  back, a penalty, a compensation). A charge debits the chosen account (6130, 4200, 1290 Piutang lainnya...) and credits
  1300; a claim the reverse. It stays open until settled (`settle`: 1300 against the bank, `("mp_adjustment_settle", id)`);
  `controls.held_by_providers` adds open ones to what the marketplace owes. Void and unsettle reverse, never delete. Charges
  already in an imported income report (mapped to 6130 by `parsers/income.py`) must not be recorded here again.
  1290 Piutang lainnya and 2390 Utang lainnya are in the default chart.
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
- **Proforma** (`merchant-quote-proforma`, `tax/proforma.html`): printed from a quote, numbered `PRO-<quote>`,
  says it is neither a faktur pajak nor a receipt, shows the bank accounts. Books nothing. Surat jalan prints from
  an invoice (`merchant-delivery-note`); a goods-issue document of its own is still missing (architecture item 2).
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
- Mitra stock is on consignment: it stays the store's property (account 1450) until sold.

### Where things live

| Area | Service | Views |
|---|---|---|
| Ledger, chart of accounts | `accounting/ledger.py` | `accounting/views.py` |
| Kas & bank, reconciliation | `accounting/bank.py` | `accounting/views_books.py` |
| Fixed assets | `accounting/assets.py` | `accounting/views_books.py` |
| Opening balances (saldo awal) | `accounting/opening.py` | `accounting/views_books.py` |
| Reconciliation checks (does everything tie?) | `accounting/controls.py` | `accounting/views_books.py` |
| Full sales data export (lines, orders, payments) | `channels/sales_export.py` | `channels/report_views.py` |
| Stock value vs Persediaan | `accounting/inventory.py` | `accounting/views_books.py` |
| Install a client's store or add a brand (partner only) | `shops/provisioning.py`, `manage.py install_store` | `shops/install_views.py`, `templates/platform/install.html` |
| Reports (P&L, cash flow, neraca, account ledger) | `accounting/reports.py` | both |
| Excel for each report, auditor yearly pack (`/books/accounting/paket-audit/`) | `accounting/exports.py` | `accounting/views_books.py` |
| SAK EMKM statements (screen, print, PDF) | `accounting/emkm.py` | `views_books.py:merchant_emkm_pack`, `templates/merchant/emkm_pack.html` |
| Year-end closing, reopen, monthly close checklist | `accounting/closing.py` | `views_books.py:merchant_year_close`, `templates/merchant/year_close.html` |
| PPh 21/23/4(2) withholding, bukti potong, deposit | `accounting/withholding.py` | `views_books.py:merchant_withholdings` |
| SPT Masa PPN worksheet with kompensasi | `tax/spt.py` | `tax/views.py:merchant_spt_ppn` |
| Faktur Pajak Keluaran worksheet for the Coretax template | `tax/faktur.py` | `tax/views.py:merchant_faktur_export` |
| Goods received before the bill (GRNI 2350), bill made from a receipt | `accounting/receipts.py` | `accounting/views_receipts.py` |
| Sell stock between two brands of one Organization (two books) | `accounting/intercompany.py` | `accounting/views_intercompany.py` |
| Who may do what (matrix, Hak akses page, segregation of duties) | `shops/permissions.py` | `shops/staff_views.py:merchant_access` |
| Stok minus: switch, open list, cover on receipt, HPP correction | `orders/deficits.py` | `orders/deficit_views.py`, `templates/merchant/stock_minus.html` |
| Purchase orders, debit notes, multi-bill payment | `accounting/purchasing.py`, `supplier_notes.py` | `views_purchasing.py`, `views_supplier.py` |
| Penyesuaian stok (rusak, hilang, sampel, prive, ditemukan, koreksi) | `accounting/stock_adjustments.py` | `views_stock_adjust.py`, `templates/merchant/stock_adjustment*.html` |
| Stok opname document, outlet stock requests | `accounting/stock_counts.py`, `orders/stock_requests.py` | `views_counts.py`, `orders/stock_request_views.py` |
| Stock card (each row links its document, `document_url`), slow-moving stock, inventory close picture, **Mutasi persediaan** (`mutation`: units per item by movement kind + Persediaan 1400 per source document, voids grouped with their document; Excel `exports.inventory_mutation`, also in `REPORTS`) | `accounting/inventory_reports.py` | `views_inventory.py`, `templates/merchant/inventory_mutation.html` |
| Adjusting entries, quarter report, quarter close, loans | `accounting/adjustments.py`, `reports.py`, `closing.py`, `loans.py` | `views_adjust.py`, `views_quarter.py`, `views_loans.py` |
| Annual badan worksheet, tax calendar | `tax/fiscal.py`, `tax/tax_calendar.py` | `tax/views_annual.py` |
| Duplicate-submit guard for money forms | `accounting/idempotency.py` | invoice form, bill form, receipts, transfers |
| Supplier bills, payables aging | `accounting/payables.py` | `accounting/views.py` |
| Invoice posting and status | `tax/posting.py`, `tax/services.py` | `channels/views.py` |
| **The one invoice form** (new, edit, duplicate; add customer inline) | `tax/sales.py` | `tax/invoice_form_views.py`, `templates/merchant/invoice_form.html` |
| Buat banyak invoice (paste from Excel, same lines to many customers) | `tax/invoice_batch.py` | `tax/batch_views.py`, `templates/merchant/invoice_batch.html` |
| Credit notes | `tax/credit_notes.py` | `tax/sales_views.py` |
| Store logo, accent colour and footer on every buyer document (Tampilan invoice) | `tax/branding.py` (`{% brand store invoice as b %}`) | `tax/sales_views.py:merchant_invoice_style`, `templates/merchant/invoice_style.html` |
| Send an invoice (link, WhatsApp, email, reminder) and the buyer's page | `tax/sharing.py`, `tax/public_views.py` | `channels/views.py:merchant_invoice_detail/_email/_sent`, `templates/tax/public_invoice.html` |
| Duplicate customers: find and merge | `shops/customer_merge.py` | `shops/segment_views.py:merchant_customer_duplicates` |
| Buyer's return / exchange request (item, type, reason, photo, size in stock) | `orders/return_requests.py` | `orders/views.py:request_return`, `templates/storefront/order.html` |
| Customer returns (inspect → settle: credit note + stock, or exchange) | `tax/returns.py` | `orders/views.py:merchant_return_detail`, `templates/merchant/return_detail.html` |
| Receipts, customer credit | `tax/receipts.py` | `tax/sales_views.py` |
| Quotes, recurring invoices | `tax/quotes.py`, `tax/recurring.py` | `tax/sales_views.py` |
| Sales analytics dashboard (revenue, channels, buyers new/returning, places, products) | `channels/analytics.py` | `channels/report_views.py:merchant_sales_analytics`, `_sales_analytics_body.html` |
| Find customers by channel bought on and by place (city, province, address words) | `shops/segments.py` (`by_channel`, `by_location`, `places`) | `shops/segment_views.py:merchant_customers` |
| Invoice, Pesanan and customer-history filters (one service; exports share it) | `channels/invoice_filters.py` | `channels/views.py:merchant_sales_invoices`, `_sales_invoices_list.html` |
| Invoice recap per channel (Shopee, Tokopedia…) | `channels/invoice_recap.py` | `channels/report_views.py` |
| Order-based margin per channel | `channels/reporting.py` | `channels/report_views.py` |
| Marketplace import, SKU map, income | `channels/services.py`, `mapping.py`, `income.py` | `channels/` |
| Paket pajak marketplace (month for the accountant, PPh 22) | `channels/marketplace_tax.py` | `tax/views.py:merchant_marketplace_tax` |
| Kasir (POS): registers, shifts, receipts, Z report, e-receipt | `pos/services.py` | `pos/views.py`, `templates/merchant/pos*.html`, `templates/pos/receipt.html` |
| Consignment (mitra) | `settlements/consignment.py` | `settlements/views.py` |
| Penggajian: employees, payroll run, BPJS, PPh 21 (TER), slip gaji | `accounting/payroll.py` | `accounting/views_payroll.py`, `templates/merchant/payroll*.html` |

### Account codes

1100–1199 cash and bank (one per `BankAccount`), 2175 utang komisi penjualan, 6220 komisi penjualan (penjual), 1200 gateway, 7300/8300 laba/rugi selisih kurs, 1250 piutang usaha,
1300 marketplace, 1350 uang muka pembelian, 1400 persediaan, 1450 persediaan di mitra, 1500 PPN masukan, 1520 PPh dibayar di muka, 1525 PPh 22 dipungut marketplace, 1600/1690 aset
tetap and akumulasi, 2100 PPN keluaran, 2155 utang PPh final, 2157 utang PPh badan (PPh 29), 1530 PPh 25 dibayar di muka, 1540 klaim lebih bayar PPh badan, 9100 beban pajak penghasilan, 2310 utang biaya (akrual), 2200 belum teridentifikasi, 2300 utang usaha,
2400 kredit pelanggan, 2500 pinjaman, 3100 modal, 3200 prive, 4100 penjualan, 4200 ongkir,
4800 retur, 4900 potongan, 4950 pembulatan kasir, 5100 HPP, 6100 biaya gateway, 6155 MDR EDC/QRIS,
62xx–69xx biaya operasional, 6410–6440 iklan per marketplace, 6250 sampel & promosi barang, 6950 penyusutan, 6960 selisih persediaan, 6965 persediaan rusak, 6990 beban PPh final, 6980 selisih kas kasir, 7100/7200 pendapatan lain,
7250 lebih kas kasir, 8100 biaya bank, 2160 utang BPJS, 2170 utang gaji, 6200 gaji, 6210 beban BPJS perusahaan, 1210 piutang EDC/QRIS (POS, `docs/pos-architecture.md`).

## UI conventions

- Shell: `templates/merchant/base.html` (`.pd-main` fills the width beside the sidebar, no max-width: decided 2026-12-04;
  `.pd-main [hidden]` is `display:none !important`, so a Tailwind `grid`/`flex` class never shows a hidden element);
  sidebar is defined once in
  `apps/orders/templatetags/merchant_nav.py` (also the "Buat baru" menu). Every sub page must
  light up its sidebar item: when you add a URL outside an existing link's prefix, add it to
  that link's `match=` (`SidebarStaysOnTheRightItemTests` pins this). The sidebar keeps its
  scroll position and opened groups across page loads (`pd-nav-state` in sessionStorage).
  Sidebar, topbar-menu and in-page links navigate softly (`merchant-ui.js`, "Soft navigation"):
  the response's `<main>` replaces the current one, so the sidebar never re-renders or folds a
  group. Keep `#pd-nav` and `<main class="pd-main">` in `base.html`; scripts inside `<main>` re-run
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

### Clean white layer (decided 2026-11-26, overrides the bubble look below where they differ)

The user asked for a simpler, SAP-like screen: **white page background** and buttons the eye can tell apart. The
"Clean white layer" at the very end of `merchant-shell.css` does it centrally: canvas `#fff`; cards white with a 1px
`#d6e6f0` line, 14px radius, almost no shadow; **page headers (`pg-head`, `bo-heading`, `bb-hero`) are a plain title row
on white** with a bottom line (no blue banner, no circles); three button kinds: primary solid `#0b6fb8` with white text
(one per page), secondary white with a 1px blue outline (`.btn`), danger white with a red outline; buttons 8px radius;
tabs are an underline, never a filled pill; tables have a light grey header row `#f4f8fb` and straight rows; inputs
white with a visible `#9fbfd6` outline. New pages: use the shell classes and never hand-build a gradient header
(`sales_invoices.html` and `invoice_form.html` were rebuilt for this). The blue band on the invoice paper is the
company's own invoice colour (Tampilan invoice) and stays. Where the bubble rules below conflict (ice canvas, blue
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




# Task: audit this project against the PatuhData reconciliation requirements

You are working in the codebase of PatuhData Accounting, an Indonesian accounting app with invoicing, stock, general ledger, tax reports and marketplace sales. We will sell its marketplace reconciliation module on its own and bundled with the accounting app.

The module's promise to a seller: "Accurate records the deductions. We check whether the deductions were right."

## Rules for this run

1. Audit only. Do not change code, run migrations or install packages in this run.
2. Read the code, schema, routes, jobs and tests before judging. Do not rely on the README or on UI labels.
3. Give each requirement one status: DONE, PARTIAL, MISSING or CANNOT VERIFY.
4. Back every DONE and PARTIAL with a file path and function or table name. If the feature exists only as a screen, mock data or a stub, mark it MISSING and say so.
5. Do not invent marketplace fee rates, API fields or tax rules. Where one is needed, list it as a question for me.
6. Do not print secrets or real buyer data in your report.

## MUST: needed before the first paid payout check

### M1. File import
- Import the order report and the income/settlement report exported from Shopee and from TikTok Shop/Tokopedia (.xlsx and .csv).
- Detect the file type and report period. Reject unknown layouts with a clear message that names the missing column.
- Importing the same file twice, or two files with overlapping dates, creates no duplicates.
- Keep the original file and a link from every imported row back to its file and row number.

### M2. Common transaction model
- One internal format for all marketplaces, with separate lines for: gross sales, seller discount, platform discount, admin/platform commission, dynamic commission, service or program fees, payment fee, order processing fee, logistics fee, affiliate commission, shipping, refund, PPh 22 withheld, adjustment, net payout.
- An unknown fee goes to "unclassified" with its original name. It is never dropped or silently merged.
- Money is stored as integer rupiah or exact decimal, never floating point.
- Dates use Asia/Jakarta, with order, completion and payout dates kept separately.

### M3. Matching
- Match order to settlement line to payout. Match payout to bank statement line where a statement is provided.
- Handle partial refunds, multiple settlements for one order, adjustments after payout, cancelled orders and orders whose payout falls in the next period.
- For each settlement, components add up to the net payout. Any remainder is shown, never hidden.

### M4. Dated fee rulebook
- Each rate stores: marketplace, category or subcategory, seller type, program, percentage or fixed amount, calculation base, tax included or not, cap per item, start date, end date, source link or saved copy, approved by, approved at.
- Changing a rate adds a new version. Old versions are never overwritten.
- An order is checked against the rate in force on the date that the marketplace's own rule uses. That date type is configurable per rule.
- No rates hard-coded in application code.
- If no approved rate applies, the result is "cannot check", not "correct" and not "overcharged".

### M5. Shop profile
- Per shop: marketplace, seller type (such as Non-Star, Star, Mall), programs joined with start and end dates, and tax ID (NPWP or NIK).
- Several shops can belong to one taxpayer.

### M6. Exceptions list
Each exception shows the order number, expected amount, actual amount, difference, reason and rule version used. Types:
- Delivered but not paid out after a configurable number of days
- Fee differs from the approved rate beyond a configurable tolerance
- Refund deducted twice, or refunded without a stock return
- Unclassified deduction
- Payout that does not match the bank
- PPh 22 that does not match its base or document

Each exception has a status: open, claimed, recovered, explained or ignored, with a note. Track rupiah found and rupiah recovered separately.

### M7. One-page result, in Indonesian
- Gross sales, total deductions by type, net payout, deductions as a percentage of sales, total difference found, and the ten largest exceptions.
- States the period, the shops, the files used and what could not be checked.
- Exports to PDF and Excel. Wording says "perlu dicek", and does not accuse the marketplace of wrongdoing.

### M8. Security and customer separation
- Every query is limited to the customer's own organisation. Look for a test proving that customer A cannot read customer B's data by changing an ID.
- Role-based access, enforced on the server and not only in the UI.
- Uploaded files are private, checked for type and size, and never publicly reachable by link.
- Buyer names, phone numbers and addresses are removed or masked when not needed for matching, in line with UU PDP No. 27/2022.
- Customer data can be exported and deleted on request, and files have a retention period.
- Audit log for imports, rate approvals, exception changes and exports.
- Backups exist, and a restore has been tested.

## SHOULD: needed for monthly subscribers

- S1. Reconciliation works without the accounting module, so it can be sold alone. Check for hard dependencies on the ledger, stock or invoicing.
- S2. Journal export as a file that Accurate Online and Mekari Jurnal can import, with account mapping per customer. Debits equal credits.
- S3. In the bundle, approved reconciliations post to the ledger once only. Closed periods are locked, and corrections use reversing entries.
- S4. PPh 22 register per taxpayer: base, amount withheld, document number and correction documents, plus cumulative turnover across all of that taxpayer's shops.
- S5. Month-end checklist: files received, matched, exceptions reviewed, closed.
- S6. Profit per order and per product, using cost of goods.
- S7. Accounting-firm view: one login, many client organisations, status of each client's month.
- S8. Subscription plans that switch modules on and off, with limits by number of shops.

## LATER: do not build before there are paying customers

- L1. Shopee and TikTok Shop API connections, with encrypted tokens, automatic refresh, retry and a visible last-sync time
- L2. Daily watcher for published fee pages: save a copy, compare, alert, and draft new rates for a person to approve. Never auto-publish a rate.
- L3. Alarm when the charged fee percentage shifts across many shops in the same category
- L4. WhatsApp or email alerts
- L5. Lazada and Blibli

## Tests that must exist

Check whether automated tests cover these, using made-up data:
1. Same file imported twice
2. Partial refund after payout
3. Order placed before a rate change and completed after it
4. Fee cap reached
5. Mixed categories in one order
6. Missing rate returns "cannot check"
7. Unknown fee column
8. Settlement total equals the sum of its lines
9. Customer A cannot access customer B
10. A file with at least 50,000 rows imports without timing out

## Report format

1. **Verdict** in three sentences: can I run a paid payout check for a real seller today, and if not, what blocks it?
2. **Table**: ID, status, evidence (file and function), what is missing, effort (S, M or L).
3. **Critical problems**: anything that could show a wrong amount, expose another customer's data or lose data.
4. **Website promises not supported by code**: compare the marketing page, if it is in this repo, with what works. Include whether marketplace orders really flow in automatically.
5. **Build order**: the smallest set of steps to complete all MUST items, each with an acceptance test.
6. **Questions for me**, including any rate, file layout or tax rule you need.

Save the report as `docs/reconciliation-audit.md`. That file is the only thing you may create. Then stop and wait for my approval before writing any code.