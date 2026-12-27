# Marketplace reconciliation: requirements

The owner's brief of 2026-12-24. The audit it asks for was done and approved for building; the "audit only" rules under "Rules for this run" belonged to that run. Status: `docs/reconciliation-audit.md`.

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
