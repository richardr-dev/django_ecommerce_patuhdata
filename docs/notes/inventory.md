# Stock

Detailed notes: movements, stock per warehouse, minus stock, adjustments, lots, units, landed cost, stock card. The short rules are in `CLAUDE.md`. When a feature here changes, change its note.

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
  **Stok gudang & toko page** (2026-12-29: when a company has both a gudang and an outlet, Lokasi is two columns, Gudang and
  Toko, plus Total; `?gudang=gudang|toko` or a location's id; toko = `Warehouse.is_outlet`, `stock_overview.kind_of`; the same
  split on Posisi stok (`outlet=`) and, as "Fisik: gudang n · toko n", on Semua produk (`add_sides`). `?status=isi` lists what is
  empty in a toko that has held it before and still in a gudang, with "Isi toko" = the Pindah dialog filled in). (2026-12-08 redesign, user: "not appealing"; `orders/stock_overview.build`, `templates/merchant/stock.html`,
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
- **An outlet asking the warehouse for goods is a transfer, not a sale** (`orders/stock.py:transfer_stock`):
  one `transfer_out` movement at the warehouse and one `transfer_in` at the outlet, same quantity. No
  journal entry: the goods stay the same company's Persediaan at the same average cost, so total stock,
  stock value and the books are unchanged; each location's own count changes. A transfer is refused when
  the source lacks free stock (it never creates stok minus). Outlets are `Warehouse` rows with
  `is_outlet`. Not built yet: a request → approve → send → receive screen (only the service exists) and
  variant stock per location. Goods moving to a *different brand* are an intercompany transfer instead.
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
    display. A bill or Beli tunai line too (`payables._per_base_unit`, amount kept exact). A unit's factor never changes once made (old lines read it again on edit); removing a unit only hides it.
    Not for products with variants; batch invoices and POS take base units only.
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

## Asking for stock (2026-12-28)

`/books/stock/permintaan/baru/` is one search box: a scan, `12*SKU` or a name adds a line showing the units at the sender and the receiver
(`stock_request_views._items`). It starts with two different warehouses (`_suggested_route`; a limited person's own location receives).
A refused request, like a refused goods receipt (`views_receipts._typed_rows`), comes back with everything that was typed.
