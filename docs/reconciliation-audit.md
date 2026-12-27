# Reconciliation audit

Date: 24 December 2026. Code read at commit `41c6f55`.

Audit only: no code, database or package was changed. The code, tables, jobs and tests were read. Four behaviours were also tried with made-up rows and no database; they are marked "tried". The test suite was not run again for this audit.

**Update, 24 December 2026, after approval of steps 1 and 2.** The fixes below are written and tested. The rest of this report describes the code as it was at the audit.

| Item in section 3 | Now |
|---|---|
| 2 Second settlement | The first settlement is kept. A later one is named as an error with its amount and date until someone records it in Selisih & klaim. Parts released on the same day are added up; two identical rows are refused |
| 3 Payout larger than the sale | Booked as released. The excess lowers the marketplace fees, with a warning. A release below zero is booked too |
| 4 Fee credits | The sign is kept: a fee given back lowers the fee. Exceptions: shipping credits and refunds are still read by column name, not by sign |
| 5 Fees that do not add up | The gap is named in a warning and saved, so sale = net + fees + PPh 22 always holds |
| 6 Cancelled orders | Money moved for one is an error with its amount. A zero row stays a note |
| 7 Return photos | Kept in private storage and opened only by the company's own team |
| 8 Buyer details in stopped imports | Removed when an import ends or stops. Nine more tables have the database's company rules, including the five listed under M8 |
| Invoice order between pages | Fixed |
| M5 second shop | With several shops on one marketplace, the import page and its preview ask which shop the file belongs to |

**New finding: private files cannot be stored in production.** The server's AWS role may use only the public image folder. Invoice attachments, expense receipts and scanned bills therefore fail to save there, and return photos would too after this change. The code and the deployment template are corrected, and the live role was given access on 24 December. No such file has been uploaded in production so far.

A second round the same day fixed these too:

| Item | Now |
|---|---|
| 1 "Cocok" from guessed rates | Without a fee table, released orders say "Belum bisa dicek". Category fees are used per item. The table is still one undated percentage, so M4 stays missing |
| 11 Large income file | The upload stops booking after about 40 seconds, says how many orders are left, and the same file continues where it stopped. A background job is still needed for very large files |
| 12 Identical wallet rows | Counted one by one. A second settlement of an order in the wallet history waits for an account instead of being skipped |
| M1 missing column | The income import names the column that is missing, and its log entry has the file name |
| New: Tokopedia and TikTok Shop | Their shared order file now goes to the existing shop of either name. Before, it could create a second shop and record an order twice |

Third round, 24 December (first part of build step 3; written and tested, not yet in production):

| Item | Now |
|---|---|
| 9 Original files (M1) | Order and income files are kept privately as uploaded, once per shop and content. Every imported order row links to its file and row number (income rows also to the sheet). Shown on File impor and on Rekonsiliasi per pesanan. Downloads and removals are logged. Wallet files and the sales sheet are not kept yet; there is no automatic retention period |
| 50,000 rows | A made-up order file of 50,000 rows is read and its rows stored inside the request limit. Booking those orders runs in the background; an income file that size still needs several uploads |
| New: same product on two rows of one order | For products without sizes, only the last row lowered the stock on the shelf, while both were recorded. Fixed for selling, releasing and returning. No company in production was affected |

Fourth round, 24 December (second part of build step 3; written and tested, not yet in production):

| Item | Now |
|---|---|
| M2 separate lines | Each deduction of an order keeps its original name and sign from the report, beside the grouped fees used by the books |
| M2 unknown fees | A money column that is not recognised is listed as "Belum dikenal" under its own name, with a warning at import. It is still booked in other fees |
| M3 remainder | What a report withholds without naming it is shown as "Tidak dirinci di laporan". Lines plus this remainder always equal the total kept |

Still open in M2: completion date, and separate fields for platform discount and adjustments. Orders settled before this change show the grouped fees only.

Item 10 (rates are overwritten) is unchanged, and the verdict below still stands.

### Step 4, shop profile (built 25 December, not deployed)

Each marketplace shop now has its seller type and programs with dates, and its own NPWP or NIK when it differs from the company's. The profile of any past day can be asked, so an upgrade does not change how older orders are judged. If nobody filled in the seller type, the answer is "not known". No fee is checked against it yet: that needs the rulebook in step 6.

### Step 5, several settlements per order (built 25 December, not deployed)

| Case | What happens now |
|---|---|
| Refund taken back after the payout | Booked on its order once the return is recorded; until then the order is named and waits |
| Fee corrected later, charge on a cancelled order | Booked when the report's own lines explain it to the rupiah |
| Not explained by the report | Refused by order number, nothing booked |
| Same file again | Books nothing twice |

Code: `channels/later_settlements.py`, `LaterSettlement`. Tests: `tests/test_later_settlements.py`. Still open for M3: not yet tried with a real balance history file.

### Tried with real Shopee reports (27 December, not deployed)

Two real monthly reports (126 orders) were booked in a throwaway database, with orders rebuilt from a reconciliation sheet because the order files were not available. Released money, admin fees, PPh 22, shipping and refunds equal the sheet, and the same files again book nothing.

Found and fixed: "Ongkir Dibayar Pembeli" was not read, so the courier's whole charge counted as the seller's shipping cost and other fees went negative by nearly the same amount. The money released and total fees were right; only the split was wrong. Orders booked earlier keep the old split.

### Steps 7 and 8, the parts that need no rates (built 25 December, not deployed)

- **Follow-up per order (M6):** late payouts, money for cancelled orders, unknown deductions, and cuts above the seller's own fee table each get a status: open, claimed, recovered, explained or ignored. Rupiah found and rupiah recovered are counted apart. A decision keeps the amount found at that moment.
- **One-page result (M7):** a new page, Hasil pemeriksaan, with PDF and Excel. It shows sales, returns, deductions by type, net payout, the largest differences, the shops, the files used and what could not be checked.
- **Fixed on the way:** in the view of a past month, waiting days stopped at the end of that month, so an order sold late in the month and never paid was not reported as late. Days now count to today.
- **Still open:** the comparison uses the seller's fee table as it is today, not a dated official rate (step 6, questions 1 to 5). A wrong PPh 22 is not an exception type yet: its base and its document need your answers. Lateness counts from the order date, not from delivery.
- **Added later on 25 December:** each company sets its own limits (late days, smallest difference, days for a withdrawal to reach the bank; question 11 now only asks which starting values you want). New exceptions: an extra charge after the payout, with a warning when the return was already deducted once; a return refunded without the goods back in stock; and withdrawals that no bank statement line matches. The extra charge is found once somebody has entered it in Selisih & klaim, which is where the import sends a settlement it cannot explain.

## 1. Verdict

**No, you cannot run a paid payout check for a real seller today.** The app imports orders and income reports, books them, and compares each order with one average percentage, but it has no approved, dated rates, so it cannot say whether a deduction was right. Three things block it: there is no rulebook (M4), exceptions are not saved or tracked (M6), and some settlements produce wrong amounts or are dropped (section 3).

## 2. Requirements

Effort: S = a small change in existing files, M = a new table with its page and tests, L = several tables and pages.

### MUST

| ID | Status | Evidence | What is missing | Effort |
|---|---|---|---|---|
| M1 File import | PARTIAL | Order files: `apps/channels/parsers/shopee.py`, `parsers/tokopedia.py` (these name the missing columns). Income files: `parsers/income.py:parse_income`. No double import: `ChannelOrder` is unique per shop and order number; `income.py:import_income` skips settled orders. Upload history for orders: `ImportBatch`. | The original file is not kept. No row links back to its file and row number. The person picks the marketplace; type and period are not detected. The income import does not say which column is missing. Income uploads have no history record. No TikTok Shop income file has been tested with a real export. | L |
| M2 Common model | PARTIAL | `apps/channels/models.py:ChannelOrderIncome`: commission, service, admin, shipping, voucher, affiliate, ads, other, PPh 22 and net, all exact decimals. Time zone is Asia/Jakarta. | One total per order instead of separate lines. Admin, payment and processing fees share one field. Dynamic commission, platform discount, refund and adjustment have no field of their own. An unknown fee column loses its name and becomes "other" (tried). Completion date is not stored. | L |
| M3 Matching | PARTIAL | Order to payout: `accounting/payouts.py:_match`, `PayoutLine`. Payout to bank: `channels/wallet.py`, `accounting/bank.py:auto_match`, `accounting/recon_engine.py`. Partial returns: `channels/lifecycle.py:apply_partial_returns`. Next-period payout: `channels/recon.py`. | Later settlements are recorded since step 5 (above). At the time of the audit: one settlement per order only, releases for cancelled orders skipped. A remainder goes into "other" and is not shown as unexplained. | L |
| M4 Dated rulebook | MISSING | What exists is a price calculator: `MarketplaceFeeProfile`, `MarketplaceFeeDefault`, `MarketplaceCategoryFee`, `margin_guard.py`. | No versions, start or end dates, seller type, program, calculation base, tax flag, cap, source or approval. Saving overwrites the old rate (`margin_guard.py:save_rates`). Rates are hard-coded (`margin_guard.py:DEFAULTS`). There is no "cannot check" result. | L |
| M5 Shop profile | PARTIAL | `SalesChannel` stores marketplace and shop name, with several shops per company. NPWP is on the company: `TaxProfile`. | Seller type, programs with dates, and a tax ID per shop. The main import page always uses the company's first shop of that marketplace (`services.py:get_or_create_channel`), so a second Shopee shop's file lands in the wrong shop. | M |
| M6 Exceptions | PARTIAL | `channels/order_recon.py:build` works out short, late, over and paid-while-cancelled orders each time the page opens. `accounting/marketplace_adjustments.py` holds claims typed by hand. | Status, note, and found and recovered totals built 25 December (`channels/order_checks.py`). No rule version. No check for PPh 22. Double refunds, refunds without goods, bank mismatches and the limits per company were added later that day. Lateness counts from the order date, not delivery. | L |
| M7 One-page result | PARTIAL | `channels/recon_views.py` shows sales, fees and payouts per shop. CSV per order: `_order_recon_csv`. | Built 25 December (`channels/order_checks.py`, page Hasil pemeriksaan, PDF and Excel). Differences are measured against the seller's own fee table until step 6 exists. | M |
| M8 Security | PARTIAL | See the breakdown below. | See the breakdown below. | L |

**M8 in detail**

| Part | Status | Evidence and gap |
|---|---|---|
| Customer separation | PARTIAL | Views filter by company. The database also enforces it: `apps/shops/rls.py`, proven by `tests/test_row_security.py`, on in production since 24 December. Not covered by the database rules: `OrderImportJob`, `MarketplaceFeeProfile`, `MarketplaceCategoryFee`, `MarketplaceAdjustment`, `UnmappedSku`. These rely on the view filter only. |
| Roles on the server | DONE | `apps/shops/permissions.py:MATRIX`, `orders/views.py:_require_roles`, `tests/test_permissions.py`. |
| Private files | PARTIAL | Attachments are private: `accounting/attachments.py`. Income files are not stored. Return photos are public (section 3, item 7). Marketplace uploads check only size and file extension, not content. |
| Buyer data | PARTIAL | `ChannelBuyer` keeps name, phone and address with no masking, although matching needs only the order number. |
| Export and deletion | PARTIAL | `apps/shops/data_export.py` exports the books but leaves out marketplace orders, income, payouts and bank lines. `platform_companies.py:delete_company` refuses a company that has transactions. No retention period for buyer data. |
| Audit log | PARTIAL | Append-only log. Order and income imports, and fee table changes, are logged. The income entry has no file name. Rate approvals and exception changes do not exist yet. Reconciliation CSV downloads are not logged. |
| Backup and restore | DONE | `docker/backup.sh`, `docker/restore-drill.sh`. The project notes record a passed drill on 30 November 2026. It has not been repeated since row security was switched on. |

### SHOULD

| ID | Status | Evidence | What is missing | Effort |
|---|---|---|---|---|
| S1 Works alone | MISSING | `services.py:import_order_outcome` always creates an order, stock movement, payment and invoice. `import_income` needs that payment. | Reconciliation cannot run without the ledger, stock and invoicing. The Starter plan hides accounting pages, but the ledger still posts. | L |
| S2 Journal export | MISSING | `accounting/exports.py` makes a journal workbook for auditors. | No file for Accurate Online or Mekari Jurnal, and no account mapping per customer. | M |
| S3 Post once | PARTIAL | `ledger.py:post_entry` allows one live entry per document. Closed periods: `LedgerLock`. Corrections: `reverse_entry`. | No approval step: importing an income file posts at once. | M |
| S4 PPh 22 register | PARTIAL | `channels/marketplace_tax.py:build` gives PPh 22 per shop per month. | Tax base, document number, corrections, and turnover across a taxpayer's shops and companies. | M |
| S5 Month-end checklist | PARTIAL | `channels/marketplace_month.py`, `accounting/month_close.py`. | A step for reviewed exceptions, which depends on M6. | S |
| S6 Profit | PARTIAL | Per order: `channels/order_profit.py`, `tests/test_order_profit.py`. Per product: `tax/sales_detail.py`. | Profit per product after marketplace fees. | M |
| S7 Firm view | PARTIAL | `accounting/portfolio.py` lists every client company for one login, with last month's lock. | Marketplace reconciliation status per client. | S |
| S8 Plans | PARTIAL | `billing/models.py:Plan` (`max_channels`, `full_books`), `billing/modules.py`. The shop limit is checked when a shop is added on the Marketplace page. | A switch for the reconciliation module by itself. | M |

### LATER

| ID | Status | Evidence |
|---|---|---|
| L1 API connections | CANNOT VERIFY | `shopee_api.py` and `tiktok_api.py` are written, with encrypted tokens and refresh. Tests use fake replies. The project notes say neither has run against the real marketplace. |
| L2 Fee page watcher | MISSING | |
| L3 Fee shift alarm | MISSING | |
| L4 Alerts | MISSING | A monthly sales email exists (`channels/digest.py`). It is not an exception alert. |
| L5 Lazada and Blibli | PARTIAL | A Lazada order parser exists (`parsers/lazada.py`). Blibli exists only in the price calculator. |

### Tests that must exist

| # | Test | Status | Evidence |
|---|---|---|---|
| 1 | Same file twice | DONE | `test_marketplace_income.py:test_reuploading_is_safe_and_new_orders_still_pay_out` |
| 2 | Partial refund after payout | MISSING | Only a refund within the same release is tested |
| 3 | Rate change between order and completion | MISSING | |
| 4 | Fee cap reached | MISSING | |
| 5 | Mixed categories in one order | MISSING | |
| 6 | Missing rate gives "cannot check" | MISSING | |
| 7 | Unknown fee column | MISSING | `test_unitemised_deductions_become_other_fee` expects the merge that M2 forbids |
| 8 | Settlement equals its lines | PARTIAL | `test_the_split_always_adds_up_to_the_payout_fees_even_with_a_rounding_remainder` covers the journal, not the settlement lines |
| 9 | Customer A cannot read B | DONE | `test_row_security.py`, `test_order_recon.py:test_another_company_cannot_open_it`. The row-security tests are skipped unless they run on PostgreSQL |
| 10 | 50,000 rows without a timeout | MISSING | Reading 50,000 small made-up rows took 2 seconds (tried). Booking was not measured |

## 3. Critical problems

### Wrong amounts

1. **"Cocok" can rest on rates nobody approved.** With no saved table, `order_recon.py` falls back to the hard-coded `DEFAULTS`. A seller could be told an order is correct, or short-paid, from a guess. It also ignores the category fees the company entered.
2. **A second settlement for the same order corrupts the first.** With two rows on different dates in one file, the second overwrites the first row's saved figures, and its payout is then refused (tried up to that refusal, which was read in `_match`). In a later file, the second row is only counted as "already" and its amount is not reported.
3. **A payout larger than the sale is booked too low.** If Rp110.000 is released for a Rp100.000 order, the books record Rp100.000, with only a warning on screen (tried).
4. **Fee credits are read as fee charges.** `parse_income` removes the minus sign, so a fee given back looks the same as a fee taken (tried).
5. **Fees that do not add up are hidden.** If the itemised fees exceed what was withheld, the import accepts them without a warning, and the journal balances the gap in the general fee account (tried up to the journal, which was read).
6. **Releases for cancelled orders are skipped with a warning.** The later check for "paid while cancelled" cannot see them.

### Exposed data

7. **Return photos are publicly readable.** `ReturnRequest.photo` uses the public image storage, and its path contains only the year, month and file name. A photo may show a parcel label with the buyer's address.
8. **Buyer details in unfinished imports stay in the database.** A stopped `OrderImportJob` keeps its orders, including buyer details, with no expiry. The database's company rules do not cover this table.

No route was found through which one customer can read another's reconciliation data by changing an ID.

### Lost data or evidence

9. **The original files are not kept**, so a disputed result cannot be traced back to its source row.
10. **Changing a rate destroys the old one.** Last month's check gives a different answer after the change.
11. **A large income file may stop halfway.** It is booked inside one web request with a 60-second limit, with several database queries per row. Large order files already run in the background; income files do not.
12. **Two identical wallet rows on one day can count as one.** Rows from a file are recognised by date, amount and text (`wallet.py:_key`).

### Smaller, found on the way

- The invoice list sorts by time only. Invoices with the same time can swap places, so a row may repeat or go missing between pages. The totals are right. **Fixed** (`invoice_filters.apply_sort` also sorts by id).

## 4. Promises not supported by code

The public marketing page is not in this repository, so it could not be compared. These are the promises found inside the app and in your brief.

| Promise | Where | What is true |
|---|---|---|
| "We check whether the deductions were right" | Your brief | Not supported. The check uses one average percentage per marketplace |
| Orders flow in automatically ("Pesanan masuk otomatis dari impor file atau koneksi API") | `templates/merchant/channels.html` | Not from files: a person uploads each one. The API connection has not been run against a real marketplace, and the same page marks it "segera" |
| Two-way stock sync every minute, listing Lazada and Blibli | Same page, under "segera" | The connectors only send stock out. There are none for Lazada or Blibli |
| "Rekonsiliasi pencairan gateway & marketplace" (Pro plan) | `billing/migrations/0005_three_plans.py`; the live text may have been edited since | Payouts are matched and booked. Deductions are not verified |

Until the MUST items are done, the website should not say "otomatis" for marketplace orders, or that fees are verified.

## 5. Build order

I suggest building the reconciliation as its own tables that do not need the ledger, stock or invoices. That also gives most of S1, and leaves today's accounting flow running unchanged.

| Step | Build | Covers | Accepted when |
|---|---|---|---|
| 1 | Stop the wrong amounts in today's income import: items 2 to 6 in section 3 | M3 | Each case is either booked exactly or refused with a clear message. None passes silently |
| 2 | Close the data gaps: private return photos, company rules on the uncovered tables, expiry for stopped imports | M8 | A photo link returns 404 without sign-in. Company A gets no rows from B on each of those tables |
| 3 | File store, imported rows and settlement lines, processed in the background | M1, M2 | The same file twice adds nothing. An unknown fee keeps its own name. Every row shows its file and row number. Lines add up to the net, or the remainder is shown. 50,000 rows finish without a timeout |
| 4 | Shop profile, and choosing the shop on import | M5 | Two Shopee shops in one company keep separate orders, seller types and programs |
| 5 | Matching with several settlements per order | M3 | Tests pass for a partial refund after payout, a later adjustment, a cancelled order and a payout in the next period |
| 6 | Rulebook with versions and approval | M4 | An old order still uses its old rate after a change. A cap is applied. A missing rate gives "tidak bisa dicek" |
| 7 | Fee check and saved exceptions | M6 | An order with two categories is checked item by item. Each exception shows expected, actual, reason and rule version. Found and recovered are separate totals |
| 8 | One-page result in Indonesian, with PDF and Excel | M7 | Its totals equal the settlement lines. It names the period, shops, files and what could not be checked |
| 9 | Buyer masking, retention, full export, deletion on request, audit entries, new restore test | M8 | After a deletion, no buyer details remain in the live data. An export contains the marketplace tables. The drill passes with row security on |

Steps 1 and 2 are worth doing even if you delay the new module, because they affect today's customers.

## 6. Questions for you

### Rates

1. Which marketplace and seller types come first? I suggest Shopee only, for the first paid check.
2. Can you send the official fee pages, or saved copies, for the periods to be checked? For each fee I need the rate, base, tax treatment, cap and start date.
3. For each fee, which date decides the rate: order, payment, completion or payout?
4. Who approves a rate: only you, or also a partner or tax consultant?
5. May sellers enter their own special rates, and should the result label them as unverified?

### File layouts

6. Can you provide real exports, with buyer details removed: a TikTok Shop/Tokopedia income file, the Shopee and TikTok wallet histories, and a Shopee order file with discounts?
7. Do you have an example with a refund or adjustment after the payout?
8. For S2, can you send the current journal import templates from Accurate Online and Mekari Jurnal?

### Tax

9. For PPh 22, what are the exact base, the document the seller receives, and the correction process? Please confirm these with your tax consultant.
10. Is one taxpayer always one company in the app, or can one NPWP or NIK cover several companies?

### Product

11. How many days after delivery is a payout late, and what difference is too small to report?
12. How long should uploaded files and buyer details be kept?
13. When a customer asks for deletion, which accounting records must stay for legal reasons?
14. Do you agree with building this as a separate module, as suggested in section 5?
