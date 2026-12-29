# Purchasing

Detailed notes: cash purchases, orders, receipts, supplier advances, reading bills by OCR. The short rules are in `CLAUDE.md`. When a feature here changes, change its note.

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
- **Undoing a supplier payment** (2026-12-29, `payables.void_payment`; tests `tests/test_bill_payment_void.py`): bill page ›
  Riwayat › "Batalkan pembayaran" with a reason (audit `bill.payment_voided`). The entry is reversed, the row removed, an
  undeposited PPh goes with it, the bill is owed again; after that the bill itself can be voided. Refused when matched in bank
  reconciliation, when its PPh was deposited, in a closed period, and on a foreign-currency bill already revalued. An advance
  is undone with "Batalkan pemakaian"; a payment from a giro on the giro page ("Batalkan pencairan", `giro.undo_payment`,
  audit `giro.payment_voided`), which undoes all its bills together and puts the giro back to waiting. `giro_of` finds the
  giro by its label, day and bill (there is no foreign key).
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
