# Imports and templates

Detailed notes: sales sheet, customers, suppliers, bills, receipts, cash book, products, moving from an old system. The short rules are in `CLAUDE.md`. When a feature here changes, change its note.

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
  In the sales sheet two new rows sharing a number become one customer under the first row's name ("H Contoh" / "H. Contoh"). A new import that finds customers uses `Matcher`. Idempotency scope `invoice_batch`; up to `DIRECT_LIMIT` (40) made in the request; permission `sales.edit`.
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
  `test_a_mitra_sale_at_retail_because_no_mitra_price_is_flagged`). The invoice page shows "Mitra: <name> · harga mitra · laporan tagihan mitra" and the
  invoice list a "Mitra <name>" pill (`consignment_partner` joined in the list query); the template's Contoh mitra row
  has no Penjualan (priced from Harga mitra), `test_a_mitra_sale_is_named_on_the_invoice_*`. **Harga jual beside harga mitra**
  (2026-12-22, `tax/mitra_lines.annotate`, `test_a_mitra_invoice_shows_harga_jual_beside_harga_mitra`): a mitra's
  invoice page has columns Harga jual (the selling price of the day of sale since 2026-12-28, `no-print`) and Harga mitra (the charged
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
- **Every bad row at once** (2026-12-21, onboarding item 7; tests `PlainProblemsTests`,
  `SupplierAndCustomerProblemsTests` in `tests/test_product_import.py`): Impor produk, Impor supplier and Impor
  pelanggan no longer stop at the first bad row: each row is checked and every message is collected into
  `apps.shops.tabular.RowProblems` (`problems` list; the message shows 8 and counts the rest; product import's
  `setup_views.ImportProblems`), still all or nothing. Impor produk's Periksa dulu lists them (`ip-problems`). Product
  number cells are read as typed (`_cell_number` via `parsing.parse_amount`: "Rp 55.000", "55.000,50"; stock and
  sizes whole) and each message names the column with its meaning ("price (harga jual) “lima puluh” bukan angka").
  A new row-by-row import raises `RowProblems` the same way.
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
- **Impor produk** (`orders/setup_views.py`: `parse_import_rows(key=)`, `plan_import`, `import_products(key=)`, page
  Stok & produk › Impor produk; tests `tests/test_product_import.py`): switch "Pakai SKU sebagai kunci utama" (on: match by
  SKU; off: match by name and give that product the file's SKU, refused when the SKU belongs to another product or two
  products share the name). A blank cell keeps what the product has (stock too); a new product needs name, sku, price.
  **harga_mitra** (2026-12-22, onboarding PT Sinar's mitra ABShop; `PartnerPriceColumnTests`): the general mitra price
  (`ab_shop_price`, aliases harga mitra / partner_price / harga reseller) on a size row or a product without sizes;
  blank keeps it, Periksa dulu lists "harga mitra"; a mitra's own `PartnerProductPrice` still wins.
  "Periksa dulu" (htmx, `_product_import_preview.html`) shows per row baru / perbarui (what changes) / perbaiki and writes
  nothing; one bad row refuses the whole file. Headers in Indonesian and Accurate's item list are mapped by
  `HEADER_ALIASES` (incl. panjang/lebar/tinggi, one "dimensi" column "32x20x12", merek, barcode, warna, ukuran, bahan; any
  column "Atribut: X" merges into `attributes`). Sizes come in with `sku_induk` rows (see the SKU rule).

## Impor pelanggan: check, correct, save (2026-12-29)

`shops/customer_import.py`, `segment_views.merchant_customer_import`, `templates/merchant/customer_import.html`. The upload
saves nothing. Every row and every template column is shown with its line in the file and what saving would do (Baru,
Diperbarui with the old value, Tidak berubah, Perlu diperbaiki); a row opens in a dialog to be read, corrected or dropped.
The rows live in the page and go back as a small JSON file (`action=check` after each correction, `action=save`); the
server checks again on save and one bad row stops everything. `check` and `import_customers` share `plan`, so they cannot
differ. An empty cell keeps what is saved; a new phone is saved unless another customer has it (said in Keterangan). The
credit limit of an existing customer needs `sales.credit`, and a raise that needs approval goes to Persetujuan.
