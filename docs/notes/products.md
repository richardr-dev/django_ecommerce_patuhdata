# Products

Detailed notes: SKU rule, sizes, product list, merging, categories, attributes. The short rules are in `CLAUDE.md`. When a feature here changes, change its note.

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
