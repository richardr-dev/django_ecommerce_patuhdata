# Analysis

Detailed notes: dashboard, sizes, restock, segments, margin source. The short rules are in `CLAUDE.md`. When a feature here changes, change its note.

- **Customer segments filter by where they buy and where they live** (`channel`, `location` in the
  segment, so broadcasts can use them too). A place is the order's city/province, else the marketplace
  buyer's (Tokopedia hides addresses but gives city and province), else the address text; every typed
  word must match. Marketplace buyers waiting for approval are included whenever those filters are on.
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
  province, else the marketplace buyer's (`shops/places.py`: one spelling, "DKI Jakarta"; empty = "Tanpa provinsi"),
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
- **Penjualan Anda on Beranda** (2026-12-28, user: "make it interactive… with the detail for the sizes and the region the
  owner wanted to see"; `orders/views._owner_board`, `_owner_board*.html`, tests `tests/test_owner_board.py`): sizes, regions
  (province → its cities), products and the size × region table are buttons that filter each other. The figures are
  `insights.variant_dashboard`, never a second query, so the board and the Dasbor cannot differ. Loaded after the page
  (`?papan=1`), only for people with `reports.view` who are not site-limited. `a["picks"]` holds the lists to choose from:
  each ignores its own filter, so picking one size does not hide the others.
- **Where a buyer lives** (`shops/places.py`, pure): the order's or marketplace buyer's province and city; else the invoice's
  address text ("Bandung, Jawa Barat"), only when a province's name is written in it. A city alone is never guessed into a
  province. Nothing is stored. The Dasbor has the `kota` filter and the card "Kota pembeli" too.
- **Beranda** (2026-12-28, user: "improve the dashboard to become usable"; `orders/home.py`, `dashboard.html`, `_home_*.html`,
  tests `tests/test_home.py`): six tiles (sales today and this month, profit, cash, receivables, payables), then Perlu tindakan
  beside Perlu dipesan, the open setup steps (above both while the company has no order), the sales board, the latest invoices.
  **One source per figure**: sales are `size_analysis._lines` (Analisis's Omzet: day of the sale, before PPN), never orders by
  `created_at` (an old order file imported today counted as today's sale, and 30 days showed two totals); this month is compared
  with the same days of last month. Perlu dipesan is `insights.restock` (`?papan=stok`, fetched after the page); only people
  without the board get the "stoknya tinggal sedikit" row. Perlu tindakan is sorted by `tone` (late or wrong first), six rows and
  the rest folded; each problem has its own row with its own link. "Kesehatan sistem" is gone: it said "Normal" for the
  application and the database without checking them.
