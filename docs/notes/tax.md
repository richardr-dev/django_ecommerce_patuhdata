# Tax

Detailed notes: PPN, PPh, Coretax, tax calendar, advances with PPN. The short rules are in `CLAUDE.md`. When a feature here changes, change its note.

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
- **Kalender pajak starts with the company** (2026-12-18, found checking a newly installed company:
  `tax_calendar.started` = the earlier of `Store.created_at` and the first journal entry; `obligations` lists no duty
  for a masa before it and no SPT Tahunan before its first full year; test
  `test_a_new_company_is_not_told_about_duties_before_it_started`). `window.pdMoney` is also defined inline at the top of
  `base.html`, because `merchant-ui.js` is deferred and page scripts running at load called it before it existed.
- **PPh withheld by the buyer** (`InvoicePayment.withheld`, `record_payment(withheld=)`, account 1520 PPh dibayar di muka):
  `amount` is what the payment settles, `withheld` the part the buyer paid to the tax office (bukti potong), so the money
  received is `amount - withheld` (`InvoicePayment.received`). The entry debits the bank for the net and 1520 for the
  withheld, credits Piutang for the whole; the invoice is paid. The multi-invoice receipt takes it per invoice
  (`receive_payment` allocations `(invoice, amount, withheld)`, inputs `pph_<id>`). The SPT Tahunan worksheet reads it as a
  credit (`fiscal.buyer_withholdings`, row "PPh dipotong pembeli"), so it is never typed as a manual credit too.
- **Uang muka kena PPN** (`tax/receipts.py`, tick "uang muka" on Terima pembayaran, PKP only; tests `tests/test_advance_vat.py`):
  a down payment before delivery is a PPN moment. `receive_payment(advance_vat=True)` backs the PPN out of the leftover
  deposit (`exclusive_price`) into `CustomerReceipt.deposit_vat`; the entry is Bank / Kredit pelanggan 2400 (DPP) + PPN
  keluaran 2100. `CustomerCredit.vat` carries that PPN; `apply_credit` and `refund_credit` take their share in proportion
  (`InvoicePayment.vat_settled` debits 2100 back), so the sale's PPN counts once. `controls.customer_credit` compares 2400
  with amount − vat. SPT Masa PPN lists `advances` and `advances_used`. Not built: the faktur uang muka itself in the
  Coretax XML (the worksheet only lists it); a refunded uang muka needs its faktur cancelled in Coretax by hand.
- **PKP or not** is `TaxProfile.is_pkp` (Pajak › PPN & PPh), and it is the status of today: an issued invoice keeps its own
  (`seller_is_pkp`), but older sales imported after the tick are charged PPN too, because there is no "PKP sejak" date.
  Set it before importing history. `tests/test_pkp_and_non_pkp.py` sells the same item both ways, down to the ledger.
