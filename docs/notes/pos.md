# Cash register (POS)

Detailed notes: outlets, registers, shifts, receipts, offline selling, cashier host. The short rules are in `CLAUDE.md`. When a feature here changes, change its note.

- **Kasir (POS)** (`apps/pos/`: `services.py`, `views.py`; pages Penjualan › Kasir (POS) at `/books/pos/`; design and
  phases in `docs/pos-architecture.md`; tests `tests/test_pos.py`). Phase 0 and phase 1 are built.
  - An outlet is a `Warehouse` with `is_outlet`. A **register** (`PosRegister`) is a cash drawer, not a device, and
    owns a cash account ("Kas kasir <outlet> <code>", created by `create_register`). One open **shift** per register.
  - A **receipt** (`PosSale`) is one ordinary invoice: `pos.sell` calls `create_sales_invoice(channel="pos",
    warehouse=outlet, number_series="POS", rounding=, cost_center=outlet.cost_center, on_credit=True)` and then
    `record_payment` once per tender. POS never writes journal lines and has no lines of its own: the invoice's
    lines are the lines; `PosSale.cart` is only the shelf-price snapshot the receipt prints.
  - Tenders: cash → the register's cash account; `edc` and `qris_pos` (`InvoicePayment.CLEARING_METHODS`) → 1210
    Piutang EDC / QRIS whatever bank account is named, settled later in bank reconciliation; transfer → the bank
    account named. Change comes off the cash tender; non-cash can never exceed the total.
  - **The drawer's expected cash is the ledger balance of the register's account** (`drawer_balance`), never a
    separate tally. Opening a shift with a count that differs from the books needs `fund_from` (the difference is a
    transfer) or is refused. Closing posts counted − expected as `("pos_shift", shift.id)`: short to 6980, over to
    7250, with the outlet's cost centre, then transfers everything above `keep_float` to `deposit_to`.
  - Shelf prices include PPN when `PosOutletSettings.prices_include_tax` and the store is PKP: `pos.quote` backs
    PPN out per line (`exclusive_price`) and the cents left over, plus any Rp100/Rp500 rounding, go to
    `Invoice.rounding` → 4950 (`post_invoice` takes it out of Penjualan). `Invoice.cost_center` is passed to the
    invoice and payment entries.
  - A cashier sells at the shelf price and discounts up to `max_discount_pct`; more needs `pos.discount_override`.
    A cashier (`StoreStaff.outlet`) reaches only that outlet's registers (`registers_for`), lands on `/books/pos/`
    instead of Beranda, and sees only the Kasir link in the sidebar (`merchant_nav.CASHIER_LINKS`).
  - The selling screen (`templates/merchant/pos_sell.html`, `static/js/pos.js`, `static/css/pos.css`) is standalone
    (no sidebar, no Tailwind, no htmx). It posts JSON with a client `idem` key; the same key returns the first
    receipt. The server is the authority on price, stock and total; the script only mirrors the arithmetic.
  - The buyer's e-receipt is `/struk/<token>/` (in `ALWAYS_OPEN`; `/s/` is the campaign short link).
  - Controls `pos_receipts` (every receipt is a paid, posted invoice; 1210 older than 3 days is an info row),
    `pos_shifts` (a shift left open overnight), `pos_voids` (3+ struk voided by one cashier in a day) and
    `pos_variance_trend` (3+ shortage shifts by one cashier in 30 days). `apps/orders/nav_access.py` is generated:
    after adding a role or a sidebar link run `WRITE_NAV_ACCESS=1 pytest tests/test_nav_access.py`.
  - **`/kasir/` is the outlet's own app, separate from the back office** (decided 2026-11-17): its own sign-in
    (`PosLoginView`, `pos/login.html`, the same email-or-WhatsApp account), its own register picker
    (`kasir_home`, `pos/home.html`), and the shift report (`merchant_pos_shift`, now a standalone page, not
    `merchant/base.html`) — no sidebar or topbar at any step, so a tablet bookmarked to `/kasir/` never shows
    the books. It posts to the same endpoints as the admin panel (`merchant_pos_open`, `merchant_pos_sell`,
    `merchant_pos_shift`), so there is one set of business logic, not two apps that could drift. Signing in at
    `/login/` still sends a cashier to `/kasir/` too; `pos-login` ignores `?next=` on purpose. `/books/pos/`
    (the register list) is now admin-only (`pos.settings` or `pos.shift_approve`: admin, manager, finance) for
    creating registers and outlet settings; a plain cashier or `ops` hand gets 404 there and uses `/kasir/`.
  - **Phase 2 built 2026-11-18**: void in the open shift (`pos.void_sale`, reverses the invoice via
    `tax/posting.void_invoice`; a cashier only their own ticket, `pos.refund` any), refund at the register
    (`pos.refund_sale`, a credit note paid from `register.cash_account`, restocking to the outlet via
    `create_credit_note(warehouse=)`), paid-out (`pos.record_paid_out`, an `Expense` off the register's cash
    account) and paid-in (`pos.record_paid_in`, a named-account transfer), approval of a shift variance above
    the store's threshold (`accounting.approvals`, kind `pos_shift_variance`: `PosShift.variance_pending_approval`
    / `variance_request`; the backlog never auto-posts a pending or rejected one), and SPT digunggung with POS
    invoices left out of the Coretax XML (`tax/faktur.is_pos_digunggung`, used by both `tax/spt.py` and
    `tax/faktur.xml_document`).
  - **Sizes at the register** (2026-12-17, user: "connected to the warehouse inventory to the pos retail"; tests
    `tests/test_pos_variants.py` with the worked example): `pos.catalog` lists each active size as its own entry
    (`id` `"v<pk>"`, `variant` name, stock = the outlet's `VariantStock` row capped by the size's free stock,
    `codes` = barcode + SKU aliases) and never a product that has sizes; `_clean_cart` takes `variant` (a parent
    with active sizes is refused "pilih ukurannya"; shelf price = `effective_price`), the line goes to
    `create_sales_invoice` with its variant, so the size leaves the outlet's own row at the size's cost, and void /
    refund put it back there. The screen (`pos.js`) shows the size as a chip and Enter on a scanned SKU, barcode
    or alias adds that exact size.
  - **Kasir per outlet** (2026-12-18, user: "each company have their own cashier and each outlet have their own
    cashier"; `apps/pos/cashiers.py`, tests `tests/test_pos_cashiers.py`): a cashier is a `StoreStaff` of role
    `cashier` with `outlet` set (sites cleared: the outlet is their one location). The Kasir (POS) page has
    "Kasir per outlet" (`#kasir`, owner or every-site admin only, `_cashier_context`): each outlet with its registers
    and cashiers, "+ Kasir" (`merchant-pos-cashier-new` → `cashiers.add_cashier`: name, email or WhatsApp, optional
    password, else the invite link is shown once from the session) and "Pindah" (`merchant-staff-update`
    `action=outlet`, `next=pos`). Staf & akses asks "Outlet kasir" when the role is Kasir (required when the company
    has outlets), shows "Kasir · <outlet>" with Atur outlet, and a role change away from Kasir clears the outlet (to
    Kasir with one outlet sets it). Cashiers sign in at `/kasir/` (`staff_views.sign_in_url`); the invite link lands
    a cashier-only account in `/kasir/`. Kasir home leaves every outlet's drawer out of "Rekening asal modal".
    **The cashier app at its own address** (2026-12-18, user: "make the cashier separated to pos.patuhdata.id, later
    commerce.patuhdata.id only manage the back office"; `apps/pos/hosts.py`, setting `POS_HOST` (empty = unchanged,
    the app stays at `/kasir/`), `PosHostMiddleware` right after WhiteNoise; tests `tests/test_pos_host.py`). On that
    host only `SELLING` (`/kasir/…`, a register's open / sell) and `ALSO` (shift, receipt incl. refund / void / tukar,
    `/struk/`, static, media, healthz, tls-ask) are served; `/` → `/kasir/`, `/login/` → `/kasir/login/`, any other GET
    → the same path on the back office (`books_url`), any other POST 404. The back office redirects `SELLING` GETs to
    the cashier host (`pos_url`); Kasir (POS) links "Masuk kasir" / "Buka shift di kasir" there (no open-shift dialog
    on the back office), `sign_in_url("cashier")` is the cashier host, and a cashier-only invite ends signed out on
    the books and sent to the cashier host's sign-in. Each host has its own session (cookie per host, never shared
    with `.patuhdata.id`). Templates get `books_base` / `pos_base` (`hosts.context`) for cross-host links. The host
    counts as `platform_host` (never a shop, never `subdomain_slug`, certificate approved by tls-ask) and is added to
    `ALLOWED_HOSTS` by settings. The Tukar page is standalone now (no sidebar), like shift and receipt.
  - **Tukar barang di kasir** (2026-12-18, "continue what else is missing"; `pos.exchange_sale`, page
    `/books/pos/receipt/<id>/tukar/` `merchant-pos-exchange` (`merchant/pos_exchange.html`, "Tukar" on the receipt and
    the shift list), permission `pos.refund`, needs the register's open shift; tests `tests/test_pos_exchange.py` with
    the worked example). One line of a paid receipt (any qty left) for another size (chips of the product's other
    sizes with the outlet's stock) or any SKU / barcode / alias: a credit note at what the buyer paid (`paid_per_unit`,
    good units back to the outlet's row, damaged kept out) leaves customer credit, and a new POS receipt
    (`PosSale.exchanged_from`, migration `pos/0003`, invoice in the POS series at the shelf price) is paid first by
    it (`PosTender` method `exchange`, "Barang ditukar", never typed). The difference is judged at the shelf
    (`_shelf_paid`: the receipt line less its share of the receipt discount): same price = no money; dearer = paid
    with one tender (change from cash); cheaper = `refund_credit` from the drawer (`change` on the new receipt). An
    `InvoiceExchange` ties them, so the invoice pages show the swap. Neither half can be voided (`void_sale` refuses:
    use retur). `refund_sale` now credits `paid_per_unit` too (it credited the price before the receipt discount).
    **Second round** (2026-12-18, "make sure this is working"; tests `test_a_size_swap_keeps_the_discount_*`,
    `test_rounded_receipts_*`, `test_the_drawer_never_*`): another size of the same article at the same shelf price
    keeps the receipt discount (line discount carried, nothing to pay); a register refund or swap credits what was
    paid in **whole rupiah** (`create_credit_note(gross=)`: the PPN takes the cents), so a drawer never holds cents;
    a receipt rounded down (Rp100/Rp500, also any invoice with negative `rounding`) can be credited in full (the
    finishing note was refused as "melebihi nilai invoice"; it now credits `invoice.total`, and for a register
    receipt rounded up too); a cheaper swap's change is rounded up to the outlet's step; a swap or refund needing
    more cash than the drawer holds is refused (nothing left behind). A swap of a swap and a refund of a
    replacement work.
  - **Selling without internet** (2026-12-23; `static/js/pos.js`, `static/js/pos-sw.js` served at `kasir/sw.js`
    (`pos-worker`), tests `tests/test_pos_offline.py` with the worked example). When the server cannot be reached a paid
    receipt stays in the browser (`localStorage` `pd-pos-queue:<register>`) with its `idem` key and goes out again every
    20 s, on `online`, on load, or by "Kirim sekarang", so it is booked **once**. The buyer gets "Struk sementara
    SMT-…"; the real number comes on arrival. It is booked on the day it arrives, in the shift open then, note
    "Dijual saat offline <time> oleh <cashier>". A receipt the server refuses (price changed, stock gone, no open shift)
    stays with its reason; a manager (`pos.refund`) may drop one with a reason (audit `pos.offline_dropped`). The
    service worker keeps the selling page and its static files (cache `pd-pos-1`, network first), so the page reopens
    offline once it was opened online; `pd-pos-last:<register>` holds the newest stock and shift figures. "Tutup shift"
    is stopped while receipts wait on that device (the server cannot know about them). The kasir sign-in page forgets
    the kept page, never the queue. Still needs a connection: signing in, opening / closing a shift, refund, void, tukar.
    Changing the set of files the page needs → raise the cache name in `pos-sw.js`, `pos.js` and `pos/login.html`.
  - **The buyer at the register** (2026-12-23, `pos.find_customers` / `pos.customer_for`, `customer_match.by_phone`, JSON
    `/books/pos/<register>/pelanggan/` `merchant-pos-customers` (also on the cashier host); tests
    `tests/test_pos_customer.py` with the worked example): the payment sheet finds a customer by name or ≥ 4 digits of
    the number (3 characters typed, 6 rows, only the last four digits shown, blocked ones left out); a new number makes
    a customer inside the sale's own transaction (`sell(phone=)`, audit `customer.created` source `kasir`), the same
    number in any spelling is the same customer, a name alone makes none. The number travels with the receipt, so it
    works offline too. "Kirim struk lewat WhatsApp" is a wa.me link with the e-receipt (done dialog, receipt page).
    **Customer prices** (2026-12-23, `PosOutletSettings.customer_prices`, migration `pos/0004`, off by default, "Pakai
    daftar harga pelanggan" in Pengaturan kasir; `CustomerPriceTests` with the worked example): on, a customer **picked**
    in the sheet pays their active price list (`pos.price_list_for`; a number only typed pays the shelf price, so the
    screen always shows what is booked). `?harga=<customer>` gives the screen `pricing.list_prices` (the whole catalog,
    same rule as `list_price`, pinned); the list price replaces the shelf price in `_clean_cart`, so a cashier still
    cannot type a price. The cart keeps `price_list`, and an exchange prices the replacement from it
    (`sale_price_list`). Audit `pos.sale` names the customer and the list.
  - Not built (phases 3 to 4): prices per outlet, loyalty, printer agent, device pairing
    (today it is account login, not a paired tablet), kiosk mode (disabling the browser chrome itself).
- **Harga grosir at the cashier** (2026-12-27; rule in `sales.md`): `catalog()` sends each item's product id (`pid`) and
  `tiers`; `quantityPrices()` in `pos.js` shows "harga grosir" on the line and `_clean_cart` prices again on the
  server. An exchange keeps the price on the original receipt.

## Retailer day on a tablet and a phone (2026-12-28)

Walked in the browser on the demo company: ask stock, approve, send, receive, sell by scan, close the shift, count. What it changed:

- A product card keeps its full height (`grid-auto-rows:max-content`): on a tablet the name was squeezed away and only the size was left.
- An empty cart is hidden on a phone (`.pos-cart.is-empty`).
- Closing a shift shows the difference while the count is typed and again in the confirmation: closing cannot be undone.
- Not tried yet: a real scanner, label printer, receipt printer and tablet.

## Dus and a cart on hold (2026-12-29)

- **Dus**: `catalog()` sends `units` (`[name, pcs, barcode]`, from Satuan barang). Scanning the carton's barcode or pressing
  "+1 dus (12)" on a cart line adds its pcs; the line says "2 dus + 1 pcs". The server only ever receives pcs, so stock, harga
  grosir, refunds, exchanges and offline receipts need nothing special. A product with sizes has no larger units
  (`catalog/units.py`). A product's own code wins over a carton with the same code. Tests `tests/test_pos_units.py`.
- **Tahan**: the cart waits in the browser (`localStorage`, key `pd-pos-hold:<register>`): it survives a reload and a lost
  connection but stays on that device. Nothing is booked or reserved; price and stock are read again on "Lanjutkan", which
  holds the cart that is open at that moment. "Tutup shift" first asks to continue or delete what is on hold.
