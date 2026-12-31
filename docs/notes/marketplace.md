# Marketplaces and mitra

Detailed notes: order and income files, reconciliation, settlements, fees, flash sales, API connectors, mitra prices. The short rules are in `CLAUDE.md`. When a feature here changes, change its note.

- **One place for import and reconciliation** (2026-12-28, `merchant-marketplace-month`, menu "Impor & rekonsiliasi"): three ways in,
  a Seller Center file, our order template, or the sales sheet, all through the one file box (`channels/file_drop.py`). Impor
  pesanan, Penghasilan & biaya and both reconciliations are tabs of it (`templatetags/marketplace_tabs.py`, `Link.inside` in
  `merchant_nav.py`: hidden in the sidebar, still found by search and still a link for access rules).
- **Order template** (`channels/order_template.py`, reader `parsers/order_template.py`): one row per item, for Shopee, TikTok
  Shop / Tokopedia and Lazada orders typed by hand, with buyer name, HP and address. Any wrong row refuses the file and every
  wrong row is named. Orders go through the ordinary `import_orders`, so an order number already booked is not booked twice.
  The buyer becomes a customer (`services._typed_customer`: matched by HP, else name and address; only empty boxes are filled; no
  name and no HP = no customer). It carries no fees: those still need the income report. Tests: `tests/test_order_template.py`.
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
  without one are named and listed in "Yang perlu dicek"; open Laporan tagihan mitra), **langsung** (every other channel:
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
- **Marketplace picker** (2026-12-31; `import_hub.MARKETS`, `_marketplace_picker.html`): the one set of marketplace tiles, on Impor &
  rekonsiliasi (a press shows where Seller Center keeps the files) and Impor pesanan (a press opens that import). Tokopedia is on
  the TikTok Shop tile: one Seller Center, one file. Lazada and Blibli are `soon`: grey, not pressable. The Lazada order parser
  stays and a Lazada file is still read, but it was never run on a real export. To open one, remove `soon` and add logo and steps.
- **Impor dalam 4 langkah** (2026-12-31; `marketplace_month.html`, `import_hub.markets`): pilih, unduh, unggah, periksa. Each report shows
  where Seller Center keeps it, whether it is in for the month, and a template (`?untuk=<market>` only names the file and the Contoh rows).
  Our own templates `marketplace_income` and `marketplace_wallet` (`shops/import_templates.py`) go through the same upload box and the same
  readers as the real files; the readers find columns by words in the titles, so a changed title must pass
  `tests/test_marketplace_templates.py`. TikTok's balance history has no path: we have not seen where it is, so only the template is offered.
  A balance row with an amount and an unreadable date is refused by row number (it used to be skipped).
- **Semua toko** (2026-12-31; `marketplace_month.overview`, on Uang per toko when more than one shop is shown): one row per
  shop and a total (terjual, biaya, PPh 22, dana dilepas, belum cair, ditarik ke bank) with what is still missing, each
  linked to where it is fixed. It reads the figures of the shop cards (`recon.build`), never its own query. A shop switched
  off that sold in the month stays in. `recon.unreleased` returns every waiting order (it stopped at 200, so a busy shop's
  Belum cair was too low). The month page's income step looks at `unreported_*` (no report yet), not `awaiting_*` (owed at
  month end, for Pajak marketplace): sales paid the next month are `later_*` and no longer keep the step open.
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
- **Shipping the buyer paid** (2026-12-31, found with two real reports): the order's total holds it (4200), the report
  takes it off the courier's charge, so the gap went to 6100 as an unknown fee and raised "Tarif nyata".
  `settlement_lines.buyer_paid_shipping` moves it to `shipping_fee` (6130) under its own line (`BUYER_SHIPPING`): never
  more than the report's "Ongkir Dibayar Pembeli", the order's ongkir or the gap; a report that does not name it, only
  the exact amount. `margin_guard.real_rates` leaves that line out. Orders settled earlier keep the old split.
- **Order returned before its first import**: no sale and no invoice, so it never counts as "belum punya invoice"
  (`tax.services.NOT_INVOICED` in the check, Pajak marketplace and the month page).
- **A finished order with an unknown SKU or a short shelf** is booked as a sale without stock (`ChannelOrder.attention`, "stok
  belum dikurangi"). Pemetaan SKU lists them under "Stok belum dikurangi" (`channels/late_stock.py`): `take` moves every line at
  today's cost and books the sale again on its own date (`ledger.repost_payment`), so shelf, Persediaan and HPP move together.
  Refused with the reason: SKU still unknown, size not chosen, no cost price, shelf short, a credit note exists. An item counted
  or adjusted since the import is not ticked (it could be taken twice); "Tandai beres" closes it and changes no figure.
- **Mapping an unknown SKU** (`resolve_unmapped`) moves the order lines and the invoice lines (else a later partial return found no
  line and was lost) and the temporary product gives its SKU up (else the company's other shops kept selling it).
- **Shopee "Income sudah dilepas" file** (2026-12-10, read against the real Sept/Oct 2026 downloads, which stay out of
  the repo because they hold buyer names; tests `ShopeeIncomeFileTests` in `tests/test_marketplace_income.py`):
  `parsers/income.parse_income` reads every sheet and takes the first with income headers (the file opens on Summary;
  Penghasilan has two group-label rows above the titles, `_header`), keeps only "Order" rows of "Lihat berdasarkan"
  (`LEVEL_WORDS`; the "Sku" rows repeat the order's figures), nets the shipping the buyer paid and Shopee's shipping credits off the courier cost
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
- **Profil toko** (2026-12-25, audit M5; `channels/shop_profile.py`, `ShopTerm` + `SalesChannel.tax_id` (migration
  `channels/0026`), panel `#profil` on the shop's page, `channels.manage`; tests `tests/test_shop_profile.py` with the worked
  example): seller type and programmes are **dated rows**, so ask `seller_type_on(channel, day)` / `programs_on(channel, day)` with the
  order's own day, never today's; None = nobody said, never guess. Names are typed (compare with `casefold`). `tax_id_of` =
  the shop's own NPWP/NIK else the company's; shown and logged masked. Books nothing; the fee rulebook (M4) will read it.
- **One upload box for Seller Center files** (2026-12-25, user: "make sure this is simple for umkm can use"; `channels/file_drop.py`,
  `file_drop_views.py`, `merchant-file-drop` `/books/marketplace/bulan/file/`, `_file_drop_plan.html`, on top of Impor & rekonsiliasi (then called Bulan marketplace);
  tests `tests/test_file_drop.py`). `recognise` reads the first 15 rows of each sheet: orders (Shopee, Tokopedia/TikTok, Lazada),
  income report or balance history; a person's own sales sheet (SKU titles) is sent to Impor penjualan dari Excel. The shop is
  found by the order numbers in the file (`owner_of`), asked only when several fit; the first order file makes the shop. The
  box **books nothing**: its buttons carry `formaction` to `merchant-import` / `merchant-income-import` /
  `merchant-wallet-import` with the person's saved defaults, so those pages keep the only import rules. A new file posts only
  itself (`hx-params`), never the last file's shop. A new kind of file gets a branch in `recognise` and in the partial.
- **Settlement lines** (2026-12-24, audit M2; `channels/settlement_lines.py`, `ChannelOrderIncome.lines` JSON (migration
  `channels/0025`, `None` = settled before lines were kept); tests `tests/test_settlement_lines.py` with the worked example): every
  deduction keeps the report's own name and sign (`IncomeRow.lines`: name, kind, amount; files and API). A money column no word
  list knows (`MONEY_WORDS`) is kind `unknown`: still booked in `other_fee`, but named in an import warning and shown as
  "Belum dikenal". Lines + "Tidak dirinci di laporan" = fees + PPh 22, always. Shown per order and per name (`#potongan`) on
  Rekonsiliasi per pesanan and in its CSV. Lines never change what is booked. A new income source must fill `lines`.
- **Several settlements per order** (2026-12-25, audit step 5; `channels/later_settlements.py`, `LaterSettlement`, migration
  `channels/0027`; tests `tests/test_later_settlements.py` with the worked example): a settlement after the normal release is booked by
  itself only when it is explained to the rupiah (cleared − money moved = the fees named); otherwise the order is refused by name
  and waits for "Catat retur" or Selisih & klaim. `ChannelOrderIncome` keeps the order's totals; each later one is its own row.
- **Hasil pemeriksaan** (2026-12-25, audit M6-M7 as far as they need no official rates; `channels/order_checks.py`,
  `order_check_views.py`, `/books/marketplace/rekonsiliasi/hasil/`, `OrderCheck` (migration `channels/0028`), PDF
  `order_checks_pdf.html`, Excel; tests `tests/test_order_checks.py` with the worked example): one month, one or all shops, built
  only from `order_recon.build`: sold − returns − not released − deductions − `rest` = net released, always. A finding is an order
  with one of `KINDS` (kurang, telat, batal, unknown, tambahan = a Selisih & klaim charge carrying the order's number, barang = a return credited without goods back on the shelf); a person's decision (claimed, recovered, explained, ignored: the last two
  need a reason) freezes the amount found; found and recovered are counted apart. Books nothing. What could not be checked is
  said on the page (`unchecked`), including that the compared rate is today's Kalkulator harga, not a dated official one. **Limits are the company's** (`CheckLimits`, migration `channels/0029`, dialog "Batas pemeriksaan"; tests
  `tests/test_order_check_limits.py`): days waited for a release, smallest gap (rupiah, %), days for a withdrawal to reach the bank. Read them
  with `recon.limits(store)`; `LATE_DAYS` / `LATE_TRANSFER` are only the defaults. "Penarikan ke bank" lists withdrawals no bank line matched
  (`_transfers`). Wording is
  "perlu dicek", never an accusation. Days waited for a release count to today in every month's view.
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
- **A payment key belongs to one company** (2026-12-12, found driving the Shopee import into a second company):
  `PaymentTransaction` is unique on (provider, external_id, kind) across companies, and `confirm_payment` used
  `update_or_create`, so the same marketplace order number imported into a second company moved the first
  company's payment (sale entry, payout) into the other's books. `reconciliation.own_external_id` gives the second
  company's payment the key `<id>~<store id>`; `payouts._match` looks for both. Test
  `SameOrderNumberInTwoCompaniesTests`. Any new lookup of a payment by `external_id` must try both keys.
- **Marketplace orders are dated by the marketplace's order time** (`MarketplaceOrder.placed_at` /
  `paid_at`, read by each parser; applied in `channels/services.py:apply_marketplace_dates`), never
  by the import day: the order, its payment, its journal entry (`ledger.redate_payment`) and its
  invoice follow it, and re-importing the same file corrects older imports. A new parser must set
  `placed_at`. Marketplace fees are split by charge into accounts 6110–6150 (`ledger.FEE_ACCOUNTS`,
  `Payout.fee_breakdown`); a missing invoice is issued later by the books worker.
- **Pesanan is the website's queue** (online shop, manual, POS, TV, reseller). Orders imported from a
  marketplace file or sold on shopee/tokopedia/tiktok_shop/lazada are hidden there
  (`orders/scope.py`) because they already live in Invoice penjualan, the channel recap and the
  books; a switch shows them. New lists of "orders to fulfil" must use `website_orders(store)`.
  `manage.py clean_orders` reports empty import batches, duplicate imports and look-alike orders
  (`--apply` removes only the empty batches, never orders).
- **Impor data and Impor & rekonsiliasi** (called Bulan marketplace until 2026-12-28) (2026-11-26; `channels/import_hub.py`, `channels/marketplace_month.py`,
  `channels/hub_views.py`, pages `/books/impor/` and `/books/marketplace/bulan/`; tests `tests/test_marketplace_month.py`).
  Each card has its own line icon (`import_hub.ICONS`, drawn for Patuhdata, 24 × 24 stroke) and source badges
  (`SOURCES`, `source_badges`): a badge shows the official logo only when the file is put in
  `static/img/marketplaces/<name>.svg|png|webp` (e.g. shopee.svg, tiktok-shop.svg; see the README there), else the name.
  Impor data lists every import as a card (what it does, files accepted incl. Accurate, template, last run from
  `AuditLog` / `ImportBatch.imported_at`), only those the person may use and the plan opens; a new import gets a card in
  `import_hub.CARDS`. Impor & rekonsiliasi shows (one folded line per shop with its next step) per active shop five steps (pesanan, invoice, penghasilan, cek selisih,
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
- **Mitra is any partner** (2026-12-28, user: "the mitra is anything for partner, mitra consignment and many others").
  One table, `settlements.ConsignmentPartner` (old name, not renamed), menu group "Mitra". `kind`: reseller, consignment, dropship,
  distributor, other, or empty = "Belum ditentukan" (every older mitra; never guessed). `kind` describes only: it never changes a
  price, a posting or what is allowed (a Konsinyasi mitra gets the "Titip barang" button; Stok di mitra still lists everyone).
  What hangs from the row: `Order.consignment_partner` (invoices through their order), `PartnerProductPrice`, `ConsignmentStock`
  (1450), `Settlement`. Not linked to `shops.Customer`; `shops.ResellerPartner` is something else (it sells this software).
  A commission partner is not built. Tests: `tests/test_mitra_kind.py`.
- **The mitra day, end to end** (2026-12-28, `tests/test_mitra_flow.py`): Tambah mitra (dialog) opens the new mitra's page; Stok di
  mitra sends or takes back many goods in one form (`consignment.move_goods`, all or nothing, idem key, the search box shared with
  Minta stok: `_stock_lines.html` + `pdStockLines` in merchant-ui.js); Catat penjualan mitra sells sizes by their own SKU and refuses
  the product that has them; Buat settlement starts at the oldest sale waiting. **What the mitra owes is `services.mitra_total`**:
  a sale typed there (`Order.payment_method` = "mitra") is billed as typed, less its discount; any other mitra order at the mitra's
  price list, without the end buyer's discount. Until that day the typed price and discount were ignored on the bill.
  **Lunas / dibayar sebagian come only from recorded payments** (`needs_payment`), never from the status box.
- **Harga mitra is traceable both ways** (2026-12-28, `tests/test_mitra_prices.py`, migration `orders/0061`): a sale to a mitra keeps on
  its `OrderItem`, per base unit, `list_price` (harga jual), `agreed_price` (harga mitra, null = none set) and `agreed_from`
  (`khusus` = this mitra's own, `umum` = the product's), written by `pricing.on_the_day` in `tax/sales._build_order` and in Catat
  penjualan mitra. The invoice page (`tax/mitra_lines.py`) and Rekonsiliasi penjualan compare with those, so changing a price never
  rewrites an old invoice. Sales from before kept none: they are compared with today's prices and say "harga hari ini"; never backfill.
  Page `partner-prices` (`/books/mitra/<id>/harga/`, `settlements/price_tracking.py`): the mitra's prices, the lines sold with which
  price was used, and who changed a price. Every change goes through `pricing.set_price` (audit `settlement.price_changed`), also from
  the product page; permission `settlement.prices`. A mitra's own price is per product, not per size.
- **An invoice to a mitra that still holds the goods warns** (2026-12-29, `_held_by_mitra`, `#mitra-held` in the invoice form): it takes
  units from the warehouse, while goods on consignment are sold through "Catat penjualan mitra". It informs, never blocks.
- **A reseller is a mitra** (a `ConsignmentPartner`, added by the person in Mitra; no partner is built in), not a sales channel. Its prices live in
  `PartnerProductPrice` ("Harga mitra" on a product) and are read through
  `settlements/pricing.py:partner_price` (own list, then the general `ab_shop_price` field, shown as "Harga mitra", then retail);
  `OrderItem.effective_ab_shop_price`, settlements and the invoice form all use it. On the one invoice
  form, "Jual ke mitra" prices the lines from that list, fills the mitra's contact, and records an
  order with `consignment_partner`, type `reseller_sell_in`, billed on this invoice (so a settlement
  never bills it again). A settlement only takes that mitra's unbilled orders. Courier and resi are
  stored on the order and print on every invoice document.
  **Laporan tagihan mitra (called Rekening mitra until 2026-12-31) and one payment for many documents** (built 2026-11-27).
  - Where: `settlements/partner_account.py`; pages `/books/mitra/<id>/rekening/` (`partner-statement`, reuses
    `tax/customer_statement.html` with `doc_title`) and `/books/mitra/<id>/terima/` (`partner-receive`,
    `partner_receive.html`); tiles and a "Tagihan terbuka" table on the mitra page; permission `settlement.manage`; idem
    scope `partner_payment`; audit `partner.payment_received`; tests `tests/test_partner_account.py`.
  - What a mitra owes: invoices whose order carries `consignment_partner` (any end buyer; opening invoices excluded),
    plus settlements from "Sudah ditagih" on. `open_items` lists both, oldest due first (`OpenItem.key` is `i<id>` or
    `s<id>`).
  - Statement: `customer_statement.invoice_events` (pass `events=` to `build`) plus the settlements and their payments.
    Its closing balance equals the open total (pinned by the tests). **One mitra on several marketplaces stays one mitra**
    (2026-12-31, user: "should it be 2 mitra? the data recap should be one"): the statement has a "Per marketplace" table
    (`Statement.channels`, by `Order.sold_on`; settlements are their own row) that adds up to the one balance, and each
    line, open invoice and row on Terima pembayaran names the marketplace.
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
  **Invoice penjualan has one table of boxes instead** (2026-12-27, user: "mitra shopee, mitra tokped, own shopee, own tokped";
  "semi-traditional, show all the data"): rows Toko sendiri / Mitra, a column per marketplace, param `asal` (`mitra:shopee`,
  `sendiri`, several = or; `invoice_filters.origins`, `origin_table`), each number counted within every other filter. Old links with
  `channel` / `jenis` tick the same boxes. A mitra's sale always has channel `abshop`; since that day `Order.ab_shop_source` keeps
  the marketplace chosen on the form or named in the sheet ("Shopee ABShop"). Older mitra sales have none and count under
  Langsung. `Order.sold_on` is the name to show. The list has a total line (`grand`) over all pages, without drafts and voids.
  **Rekap per channel** splits the same way: `invoice_filters.place` gives `shopee` or `mitra:shopee`, a row each ("Mitra · Shopee").
  Before that, the rows (2026-12-15, user: "the user wanted to see the channel, mitra with
  the channel"; `test_the_list_always_offers_channel_and_mitra_and_hides_the_rare_shortcuts`): Channel lists Shopee,
  TikTok Shop, Tokopedia, Manual and the company's channels even at 0; Penjualan and Mitra show once the company has
  any mitra, each mitra counted within the chosen channels. The shortcut row keeps Banyak invoice, Draft, Impor Excel,
  Impor pesanan marketplace and Ekspor; the rest (Rekap per channel, Piutang, Nota kredit, penawaran, berulang, Jejak
  audit) sit under "Lainnya".
- **Pesanan shows every order by default** (website, manual, cash register and marketplace). The Channel row starts
  with a "Semua" chip; `?sumber=web` narrows to the store's own orders and says so in a banner. The stage tabs live in
  `_orders_list.html` so they refresh with the list, and their counts follow the filters. The three work-queue tabs
  (Perlu dicek, Perlu dikemas, Siap kirim) count only orders the store packs and ships itself
  (`scope.marketplace_orders` excluded): a marketplace moves its own parcels, so a marketplace card has no pack or
  ship buttons, only courier, resi (with copy), the marketplace status and the review flag (`ChannelOrder.attention`).
  "Unggah label resi" (`orders/resi_labels.py`, `label_views.py`) reads PDF labels with pypdf, no OCR engine.
- **Selisih & klaim marketplace** (`accounting/marketplace_adjustments.py`, page `/books/payouts/selisih/`, model
  `MarketplaceAdjustment`): money between the company and a marketplace that no imported payout carries (extra ongkir taken
  back, a penalty, a compensation). A charge debits the chosen account (6130, 4200, 1290 Piutang lainnya...) and credits
  1300; a claim the reverse. It stays open until settled (`settle`: 1300 against the bank, `("mp_adjustment_settle", id)`);
  `controls.held_by_providers` adds open ones to what the marketplace owes. Void and unsettle reverse, never delete. Charges
  already in an imported income report (mapped to 6130 by `parsers/income.py`) must not be recorded here again.
  1290 Piutang lainnya and 2390 Utang lainnya are in the default chart.

## Screens tidied (2026-12-27)

- Income upload: orders of the report that were never imported are one message (`income_views._missing`, `summary["missing"]`)
  with the shops that do have them; the only shop is preselected, `?toko=` chooses one.
- An empty month on Impor & rekonsiliasi, Rekonsiliasi per pesanan and Hasil pemeriksaan offers the last month with orders
  (`order_recon.latest_month`).
- Toko marketplace lists the shops first. Shopee, TikTok Shop, Tokopedia and Lazada files are uploaded as downloaded; the CSV
  template is only for other channels.
