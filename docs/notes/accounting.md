# Books and reports

Detailed notes: bank reconciliation, closing, accruals, rounding, payroll, foreign currency, groups of companies, statements. The short rules are in `CLAUDE.md`. When a feature here changes, change its note.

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
- **Laporan keuangan lengkap** (2026-12-04, user asked for "the full report like the IPO company"; `accounting/full_statements.py`,
  page Laporan keuangan › Laporan keuangan lengkap `/books/accounting/laporan-keuangan-lengkap/` (`?year=`, `?kerangka=sakep|sak`,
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
- **Grup perusahaan** (2026-12-25, user's MVP scope: "several PTs under one login … consolidated … tax status board …
  compliance calendar"; sidebar group "Grup perusahaan", pages `/books/grup/…` in `accounting/views_group.py`; shown when the
  person has 2+ companies of one Organization, the tax board with any 2+; tests `tests/test_group_books.py`,
  `tests/test_consolidation.py`, `tests/test_compliance.py`, each with worked examples). Every page checks the person's role in
  **each** company it reads, and reads them in `rls.companies(...)`.
  - **Transaksi antar perusahaan** (`accounting/intercompany_entries.py`, `IntercompanyEntry` TAP/<year>/…, migration
    `accounting/0054`): loan, repayment, cost paid for the other, service, capital, dividend; one document posts
    `("ic_entry", id)` in **both** books in one transaction (admin of both; approval kind `intercompany`; void reverses both,
    refused once bank-matched). Accounts 1260 / 2360, 1650 Investasi pada entitas anak, 7150, 7160. PPN / PPh not computed.
    Goods still go through `intercompany.py`.
  - **Struktur grup** (`GroupMember`: parent, percent, since, cost, equity_at_since, goodwill or equity): typed by a person,
    books nothing; no row = held 100% by the group's owner.
  - **Laporan konsolidasi** (`accounting/consolidation.py:build`): laba rugi, neraca, arus kas, elimination journals, worksheet,
    Excel. Eliminations are never posted. Profit still in the buyer's stock is taken from the seller; KNP (NCI) at its part of
    net assets; goodwill from cost − share of equity. Someone who cannot read every company of the group gets no report.
    Not computed: fair values, goodwill impairment, deferred tax, partial disposals; one book currency only.
    A new intercompany document must be eliminated here too.
  - **Bagan akun grup** (`group_accounts.py`): the standard chart is already shared; lists codes that differ, "Samakan" copies one;
    Bagan akun's "Tambahkan juga di …" adds a new account everywhere. A used account never changes type.
  - **Papan pajak grup** (`tax/group_board.py`): company x duty for a month from `tax_calendar.obligations`, plus what stops the
    Coretax worksheets. Status is our own "selesai" tick, never read from Coretax.
  - **Kewajiban perusahaan and reminders** (`tax/compliance.py`, `ComplianceDuty` / `ComplianceReminder` / `ComplianceReminderLog`,
    migration `tax/0040`, on Kalender pajak): own duties with typed dates (never suggest a legal deadline), done =
    `TaxFiling` code `duty:<id>:<date>`. Email reminders from `run_books`, **off** until switched on per company: the chosen days
    before, the day itself, once when late; each step mailed once, a failed mail kept in `last_error` and tried again.
- **Laba rugi, Neraca, Arus kas in the classic layout** (2026-12-04, user asked for the traditional "Standar" report
  look, then "old school, text only, like an IPO company's statements"): `accounting/classic.py` turns the `reports`
  output into rows (head / line / sub "Jumlah …" / key / grand) and `templates/merchant/_classic_report.html` prints one
  serif sheet (COMPANY NAME, TITLE, period, "(Dinyatakan dalam Rupiah, kecuali dinyatakan lain)" via
  `{% currency_name %}`, period columns, indented accounts, rule above subtotals, double rule under the grand total,
  "Belum diaudit" footer). Statement figures use `|amt` (no currency symbol, negatives in parentheses, zero "-").
  **Every page of the Laporan keuangan menu** (Laba rugi, Neraca, Arus kas, Neraca saldo, Buku besar, Laporan kuartal,
  Laporan keuangan lengkap, Rekap invoice per channel, Ekspor data penjualan, Penjualan semua channel, Penjualan
  bulanan; user decision 2026-12-05 "all report in that format so it can be used for ipo company") is wrapped in
  `<div class="ipo">`: CSS block "Financial statements, old-school" at the end of `merchant-shell.css` makes panels,
  tables, pills and notices plain black serif text. No tiles, charts, bars, avatars or status colours on these pages:
  key figures are a "Ringkasan" text table, each table says "(Dinyatakan dalam …)", deductions print in parentheses,
  tables end in a Jumlah row, filters are `no-print`. A new report page uses `.ipo` + `|amt` the same way.
  `reports.period` labels months in Indonesian (`_month_label`, never `%B`). Figures are unchanged; tests
  `tests/test_classic_reports.py`.
- **Siapkan pembukuan** (`orders/onboarding.py:books_setup_steps`, Beranda; tests `tests/test_books_setup.py`): five steps in a
  shop's order (tax profile, kas & bank, products with cost price, saldo awal, first sale), each ticked from data with a hint
  saying what is missing. The automatic "Kas & bank utama" alone does not tick the bank step. A sale made before
  Saldo awal turns the Saldo awal hint into "stok senilai Rp… belum masuk buku" (`inventory.opening_stock["to_book"]`;
  the Saldo awal page itself shows stok sekarang / sudah terjual / dicatat; 2026-12-18). The CSV product import
  (`setup_views.import_products(actor=)`) leaves an `adjust` movement for every stock change, like Kelola stok; once the
  books run it also records Penyesuaian stok documents (`stock_adjustments.book_moved`) that book the value.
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
- **Giro & cek mundur** (2026-12-29; `tax/giro.py`, `tax/giro_views.py`, models `Giro`, `GiroLine`, Kas & bank › Giro & cek at
  `/books/giro/`; tests `tests/test_giro.py` with the worked example). A giro is a promise, so **nothing is posted while it
  waits**: the invoice or bill stays open, credit limits and aging still count it, and there is no Piutang giro account.
  "Sudah cair" books the ordinary documents: `receive_payment` (what an invoice no longer needs becomes customer credit) or
  `pay_bills`. "Ditolak bank" therefore reverses nothing. Voiding the receipt puts the giro back to waiting (`reopen_for`).
  A giro may only promise what no other waiting giro has promised; an outgoing one equals its lines. Handing one to a supplier
  follows the rules of paying a bill (approval threshold, maker may not pay), at the moment it is written, not when it clears.
  Proyeksi kas moves the covered part to the giro's date, automatic reminders stay quiet while a giro that is not late covers
  the invoice, and Beranda lists the ones that are due. Foreign-currency invoices and bills are left out. Incoming needs
  `sales.edit`, outgoing `books.edit`. A cleared outgoing giro cannot be undone, like any bill payment.
