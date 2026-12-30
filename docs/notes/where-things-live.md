# Where things live

Service and view for each area.

### Where things live

| Area | Service | Views |
|---|---|---|
| Print designs (label, shipping label, receipt), direct printing | `shops/print_layouts.py`, `static/js/printer.js` | `shops/print_views.py` |
| Ledger, chart of accounts | `accounting/ledger.py` | `accounting/views.py` |
| Kas & bank, reconciliation | `accounting/bank.py` | `accounting/views_books.py` |
| Fixed assets | `accounting/assets.py` | `accounting/views_books.py` |
| Opening balances (saldo awal) | `accounting/opening.py` | `accounting/views_books.py` |
| Reconciliation checks (does everything tie?) | `accounting/controls.py` | `accounting/views_books.py` |
| Full sales data export (lines, orders, payments) | `channels/sales_export.py` | `channels/report_views.py` |
| Recipes, cooking, ingredient use | `kitchen/services.py` | `kitchen/views.py`, `templates/merchant/recipe*.html`, `cooking.html`, `ingredient_usage.html` |
| Stock value vs Persediaan | `accounting/inventory.py` | `accounting/views_books.py` |
| Install a client's store or add a brand (partner only) | `shops/provisioning.py`, `manage.py install_store` | `shops/install_views.py`, `templates/platform/install.html` |
| Reports (P&L, cash flow, neraca, account ledger) | `accounting/reports.py` | both |
| Excel for each report, auditor yearly pack (`/books/accounting/paket-audit/`) | `accounting/exports.py` | `accounting/views_books.py` |
| SAK EMKM statements (screen, print, PDF) | `accounting/emkm.py` | `views_books.py:merchant_emkm_pack`, `templates/merchant/emkm_pack.html` |
| Year-end closing, reopen, monthly close checklist | `accounting/closing.py` | `views_books.py:merchant_year_close`, `templates/merchant/year_close.html` |
| PPh 21/23/4(2) withholding, bukti potong, deposit | `accounting/withholding.py` | `views_books.py:merchant_withholdings` |
| SPT Masa PPN worksheet with kompensasi | `tax/spt.py` | `tax/views.py:merchant_spt_ppn` |
| Faktur Pajak Keluaran worksheet for the Coretax template | `tax/faktur.py` | `tax/views.py:merchant_faktur_export` |
| Goods received before the bill (GRNI 2350), bill made from a receipt | `accounting/receipts.py` | `accounting/views_receipts.py` |
| Sell stock between two brands of one Organization (two books) | `accounting/intercompany.py` | `accounting/views_intercompany.py` |
| Who may do what (matrix, Hak akses page, segregation of duties) | `shops/permissions.py` | `shops/staff_views.py:merchant_access` |
| Stok minus: switch, open list, cover on receipt, HPP correction | `orders/deficits.py` | `orders/deficit_views.py`, `templates/merchant/stock_minus.html` |
| Purchase orders, debit notes, multi-bill payment | `accounting/purchasing.py`, `supplier_notes.py` | `views_purchasing.py`, `views_supplier.py` |
| Penyesuaian stok (rusak, hilang, sampel, prive, ditemukan, koreksi) | `accounting/stock_adjustments.py` | `views_stock_adjust.py`, `templates/merchant/stock_adjustment*.html` |
| Stok opname document, outlet stock requests | `accounting/stock_counts.py`, `orders/stock_requests.py` | `views_counts.py`, `orders/stock_request_views.py` |
| Stock card (each row links its document, `document_url`), slow-moving stock, inventory close picture, **Mutasi persediaan** (`mutation`: units per item by movement kind + Persediaan 1400 per source document, voids grouped with their document; Excel `exports.inventory_mutation`, also in `REPORTS`) | `accounting/inventory_reports.py` | `views_inventory.py`, `templates/merchant/inventory_mutation.html` |
| Adjusting entries, quarter report, quarter close, loans | `accounting/adjustments.py`, `reports.py`, `closing.py`, `loans.py` | `views_adjust.py`, `views_quarter.py`, `views_loans.py` |
| Annual badan worksheet, tax calendar | `tax/fiscal.py`, `tax/tax_calendar.py` | `tax/views_annual.py` |
| Duplicate-submit guard for money forms | `accounting/idempotency.py` | invoice form, bill form, receipts, transfers |
| Supplier bills, payables aging | `accounting/payables.py` | `accounting/views.py` |
| Invoice posting and status | `tax/posting.py`, `tax/services.py` | `channels/views.py` |
| **The one invoice form** (new, edit, duplicate; add customer inline) | `tax/sales.py` | `tax/invoice_form_views.py`, `templates/merchant/invoice_form.html` |
| Buat banyak invoice (paste from Excel, same lines to many customers) | `tax/invoice_batch.py` | `tax/batch_views.py`, `templates/merchant/invoice_batch.html` |
| Credit notes | `tax/credit_notes.py` | `tax/sales_views.py` |
| Store logo, accent colour and footer on every buyer document (Tampilan invoice) | `tax/branding.py` (`{% brand store invoice as b %}`) | `tax/sales_views.py:merchant_invoice_style`, `templates/merchant/invoice_style.html` |
| Send an invoice (link, WhatsApp, email, reminder) and the buyer's page | `tax/sharing.py`, `tax/public_views.py` | `channels/views.py:merchant_invoice_detail/_email/_sent`, `templates/tax/public_invoice.html` |
| Change one customer; where customers came from | `shops/customer_edit.py`, `shops/customer_source.py` | `shops/segment_views.py:merchant_customer_update`, `templates/merchant/customer_detail.html` |
| Duplicate customers: find and merge | `shops/customer_merge.py` | `shops/segment_views.py:merchant_customer_duplicates` |
| Buyer's return / exchange request (item, type, reason, photo, size in stock) | `orders/return_requests.py` | `orders/views.py:request_return`, `templates/storefront/order.html` |
| Customer returns (inspect → settle: credit note + stock, or exchange) | `tax/returns.py` | `orders/views.py:merchant_return_detail`, `templates/merchant/return_detail.html` |
| Receipts, customer credit | `tax/receipts.py` | `tax/sales_views.py` |
| Tukar faktur (invoices handed over, promised payment day) | `tax/handovers.py` | `tax/handover_views.py`, `templates/merchant/handover*.html`, `templates/tax/handover_print.html` |
| Giro and post-dated cheques | `tax/giro.py` | `tax/giro_views.py`, `templates/merchant/giro*.html` |
| Quotes, recurring invoices | `tax/quotes.py`, `tax/recurring.py` | `tax/sales_views.py` |
| Sales analytics dashboard (revenue, channels, buyers new/returning, places, products) | `channels/analytics.py` | `channels/report_views.py:merchant_sales_analytics`, `_sales_analytics_body.html` |
| Find customers by channel bought on and by place (city, province, address words) | `shops/segments.py` (`by_channel`, `by_location`, `places`) | `shops/segment_views.py:merchant_customers` |
| Invoice, Pesanan and customer-history filters (one service; exports share it) | `channels/invoice_filters.py` | `channels/views.py:merchant_sales_invoices`, `_sales_invoices_list.html` |
| Invoice recap per channel (Shopee, Tokopedia…) | `channels/invoice_recap.py` | `channels/report_views.py` |
| Order-based margin per channel | `channels/reporting.py` | `channels/report_views.py` |
| Marketplace import, SKU map, income | `channels/services.py`, `mapping.py`, `income.py` | `channels/` |
| Paket pajak marketplace (month for the accountant, PPh 22) | `channels/marketplace_tax.py` | `tax/views.py:merchant_marketplace_tax` |
| Kasir (POS): registers, shifts, receipts, Z report, e-receipt | `pos/services.py` | `pos/views.py`, `templates/merchant/pos*.html`, `templates/pos/receipt.html` |
| Consignment (mitra) | `settlements/consignment.py` | `settlements/views.py` |
| Penggajian: employees, payroll run, BPJS, PPh 21 (TER), slip gaji | `accounting/payroll.py` | `accounting/views_payroll.py`, `templates/merchant/payroll*.html` |
