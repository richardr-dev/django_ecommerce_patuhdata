# Platform and access

Detailed notes: installing companies, plans, console, partners, staff, sites, two-step sign-in, row security, onboarding, API. The short rules are in `CLAUDE.md`. When a feature here changes, change its note.

- **Architecture fitness tests** (`tests/test_architecture.py`, 2026-12-07): (1) **parsers are pure**: everything in
  `apps/channels/parsers/`, `parsing.py` and `adapters.py` imports only those three and the standard library / openpyxl,
  never models, services or `django.db`; the shared error and amount reader live in `channels/parsing.py`
  (`parse_amount` reads both locales: "15,000" and "15.000" are 15000; `services` re-exports both), the template CSV
  parser in `parsers/template.py`. (2) money forms idempotent (above). (3) **logs are append-only**: `AuditLog` and
  `PlatformLog` use `AppendOnlyQuerySet` + `save`/`delete` guards (`AuditImmutable`); only `NULLED_ON_DELETE` fields
  may be blanked by Django's `SET_NULL`, a company's own log goes with it by `CASCADE`. (4) **history is never
  destroyed**: no migration may `RemoveField` / `DeleteModel` / `RenameField` / `RenameModel` (keep the column and stop
  using it) unless listed with its reason in `ALLOWED_DESTRUCTIVE`, and every `RunPython` / `RunSQL` has a reverse.
- **Row-level security (Keamanan data)** (2026-12-22, local trial, **off by default**; `apps/shops/rls.py`,
  `manage.py rls status|enable|ensure|disable|test`, setting `RLS_ENABLED` (0), Konsol partner › Keamanan data
  `/platform/keamanan-data/` (superuser; status and a self-test, no off switch), PlatformLog `system.rls_tested`; tests
  `tests/test_row_security.py`, which skip without PostgreSQL and a superuser login). PostgreSQL itself hides other
  companies' rows in 107 tables (98 until 2026-12-24): `rls.TABLES` (invoices, customers, orders, credit notes, quotes, receipts, suppliers,
  bills, expenses, kas & bank, bank mutations, journals, employees, payroll, mitra, settlements; `MORE_TABLES`: catalog, warehouses, stock movements, purchasing and sales documents, assets, loans, marketplace shops, stored payment / WhatsApp / integration keys) and `rls.CHILDREN`
  (their lines and payments: reachable exactly when their document is; a new entry needs a `LABELS` name): requests to
  `GUARDED_PATHS` (`/books/`, `/kasir/`) run as the role `patuhdata_tenant` with `app.companies` = the person's
  companies, narrowed to the open one by `rls.narrow` (`_staff_store`, `_setup_store`, `HasCompanyKey`). Switching on
  (server): `RLS_ENABLED=1` in `.env.production` and restart; `docker/entrypoint.sh` runs `rls ensure` after the
  migrations. Elsewhere `rls enable` first. Back with `RLS_ENABLED=0`. `docker/restore.sh` and the drill create the role
  first (a dump does not carry roles). The Konsol, workers, webhooks and public links
  keep the normal login. New back-office code that touches **two** companies in one request wraps itself in
  `with rls.companies([a, b])`, and code that works through **every** company in `with rls.system()`. A check that a **key is free across
  companies** needs `system()` too, or it misses the hidden row and the save fails (`reconciliation.own_external_id`). Run the suite with
  `RLS_TEST=1` after such a change. **Not covered**: `ApiKey` (read to learn which company calls), staff, subscriptions, logs, settings and the rest of the company tables, and a streamed response, which is read after the guard ends. It guards
  against a forgotten filter, not against someone holding the database login.
  Speed: `rls.SUMMED` (journal lines) lists the company's documents once per query, the other children look up one
  document per row. Measured with 45.000 journal entries: ledger pages about 20-45% slower with it on, lists the same.
  `ledger.account_balances` sums only the period's lines (it read every line ever posted for each month).
- **Akses per lokasi (site)** (2026-12-07, user: RBAC segmented per site for owner and admin; `apps/shops/sites.py`,
  `StoreStaff.sites` M2M to `catalog.Warehouse` (migration `shops/0042`), `SiteScopeMiddleware` after the plan lock,
  page `merchant/site_locked.html`; tests `tests/test_sites.py`). Roles say *what*, sites say *where*. A site is a
  warehouse, branch or outlet. Empty `sites` = every site (owner, superuser and existing staff: nobody lost access); a
  cashier with `outlet` counts as limited to it. A limited person: (1) opens only `SITE_LINKS` pages (invoices, Kasir,
  Stok gudang, stok opname, penyesuaian, permintaan stok, pesanan pembelian, penerimaan barang, produk) plus
  `SITE_PAGES`; everything company-wide (ledger, reports, kas & bank, pajak, tutup buku, pengaturan, marketplace,
  piutang/utang, Beranda → invoices) answers 403 and is hidden from the sidebar and Buat baru; `SITE_CLOSED` lists
  pages under an open link that act on many sites (Banyak invoice, drafts, gabungan, impor produk, outlet settings);
  (2) any URL naming a document (`DOCUMENTS`: invoice_id, po_id, count_id, adjustment_id, register_id, shift_id,
  sale_id, outlet_id; `NAMED_DOCUMENTS` for receipt_id / request_id) of another site, or with no site, answers 404
  centrally; (3) lists use `sites.scope(qs, user, store, field…)`, pickers `sites.warehouses(user, store)`, and a new
  document's location goes through `sites.resolve_site` (their only site when left empty, refused outside theirs);
  the invoice form's `_warehouse(store, value, actor)` does the same. A stock request may come from any location but
  must go to theirs. Only an every-site admin or the owner manages staff and sets sites (`set_sites`, audit
  `staff.sites_changed`; Staf page column Lokasi + invite checkboxes). **A new page is closed to limited people until
  it is added to `SITE_LINKS`/`SITE_PAGES` and its list and pickers are scoped.** Not yet site-aware (closed to them):
  quotes, sales orders, surat jalan, returns, Pesanan, cash per outlet, per-site reports (cost centre per warehouse
  exists: `Warehouse.cost_center`).
- **Menu pribadi per staf** (2026-12-13, user: "orang gudang can only see 1 or 2 menus sesuai dengan custom owner
  toggle"; `apps/shops/staff_menus.py`, `StoreStaff.menu` (migration `shops/0048`: sidebar `link_key`s + `"merchant-dashboard"`
  for Beranda; empty = every menu of the role), `MenuScopeMiddleware` after `SiteScopeMiddleware`, page
  `merchant/menu_locked.html` (403); tests `tests/test_staff_menus.py` with the worked example). Roles say *what*,
  sites *where*, the menu *which pages*. Staf page "Atur menu" (action `menu`, `all=1` = Semua menu perannya; only
  `_can_manage`; audit `staff.menu_changed`): checkboxes per sidebar group from `choices(store, role)` = what the role,
  `nav_access.REFUSED`, the plan and switches already show (a menu never widens a role; a `single` group such as
  Analisis is one choice holding all its tab keys; ticking everything saves empty). A page opens when the link that
  claims it (`sites._claiming_link`) is chosen, so forms and detail pages follow their list; a page no link claims
  (logout, search, JSON helpers) stays open; Beranda not chosen → `first_page` (first chosen link in sidebar order).
  The sidebar hides the rest and Beranda (and the short/full switch), Buat baru drops closed entries, and **the
  topbar search lists only results whose page opens** (`page_visible`: menu, sites and the role's REFUSED links; it
  had no role filter before). The owner, a superuser and one's own account are never limited.
- **Verifikasi dua langkah** (2026-12-18, back-office improvement 1, user: "continue these"; `apps/shops/two_factor.py`,
  `security_views.py`, models `TwoFactor` / `SignInEvent`, `Store.require_two_factor` (migration `shops/0049`), page
  Keamanan akun `/books/akun/keamanan/` `merchant-account-security` (account menu), code page `/login/verifikasi/`
  `two-factor-verify` (`registration/two_factor.html`); dependency `segno` for the QR; tests `tests/test_two_factor.py`).
  TOTP written here (RFC 6238 vectors pinned: SHA-1, 6 digits, 30 s, ±1 step), key encrypted with
  `integrations.secrets`, a step never used twice (`last_step`), ten one-time recovery codes kept as SHA-256. Enforced
  for **every** way of signing in (back office, kasir, `/platform-admin/`, invite link): the `user_logged_in` signal sets
  `session["tf_pending"]` when the account has it, and `TwoFactorMiddleware` (after MessageMiddleware) lets that session
  open only `OPEN_WHILE_PENDING` (code page, sign-outs, static) until the code; five wrong codes sign out. A company's
  "Wajibkan" (owner or every-site admin, only with their own two-step on; audit `security.two_factor_required` /
  `_optional`) applies to the owner and `roles("security.two_factor")` (admin, manager, finance; cashier and warehouse
  never): `session["tf_setup"]` at sign-in sends their `/books/` pages to Keamanan akun until set up, and they cannot
  switch it off. Both flags are decided at sign-in (no query per page), so the requirement reaches people at their next
  sign-in. Turning off or new recovery codes need password + code. Staf & akses "Reset dua langkah" (lost phone; only
  where the owner may set the password, `may_set_password`; audit `staff.two_factor_reset`). Every sign-in, failed
  password (`user_login_failed`) and failed code is a `SignInEvent` (IP, host, device), last 25 on Keamanan akun.
- **The owner sets a staff password** (2026-12-13, user: "add the password so that the owner can add the password";
  `staff_views.may_set_password` / `set_staff_password`, tests `tests/test_staff_passwords.py`): Undang staf has an
  optional "Kata sandi" (filled: the account gets it at once, no invite link; empty: the invite link as before), and
  each row has "Buat / Ganti kata sandi" (action `password`, typed twice, Django's validators, audit
  `staff.password_set`, the person's other sessions end). Only for an account that is staff of this company alone:
  never a superuser, an owner of any company, someone also working for another company (they use Lupa kata sandi),
  or one's own account. A weak password on Undang makes nothing.
- **Stores are installed by a partner; there is no registration.** `shops/provisioning.py:install` is the
  only way a store comes to exist, called by `manage.py install_store` and by `/registration/` (platform
  superusers only; 404 for everyone else). One call creates the owner account (no password: a one-time
  invite link sets it), the Organization, the store, main warehouse and shipping method, chart of
  accounts with Kas utama, and the tax profile; `organization=` adds a brand to an installed client.
  Removed and not to be brought back: `/start/` sign-up, "Tambah brand", the marketing home page, the
  store directory `/stores/`, and the Ajak teman pages and `/r/` links (the referral models and bill
  discounts in `billing/referrals.py` remain only so existing bills still compute). Buyer accounts on a
  storefront (`/account/register/`) are part of the online shop and stay.
- **Starter is the marketplace package** (`Plan.full_books`, off for Starter `code="free"`, migration `billing/0013`;
  `apps/billing/modules.py`; tests `tests/test_plan_modules.py`, decided 2026-11-25): Starter keeps Penjualan (without
  Penawaran, Pesanan penjualan, Surat jalan, Kasir, Daftar harga, Rekap produksi), Stok & produk (without Satuan, Lot, Stok
  opname, Permintaan stok, Stok minus), Marketplace, Pelanggan, Pengaturan and the three channel reports. Everything else
  is hidden from the sidebar and Buat baru and answers 402 with `platform/plan_locked.html` (`PlanModulesMiddleware`,
  judged by the sidebar link that claims the path, so detail pages follow their list). The ledger still posts underneath.
  A new sidebar group is locked for Starter unless added to `STARTER_GROUPS`.
- **Konsol partner** (2026-12-04, superusers only; `templates/platform/admin.html` shell with sidebar, `static/css/platform-admin.css`,
  `static/js/platform-admin.js` (data-open / data-close dialogs, `data-confirm` on a form or button, `tr[data-href]` rows,
  `data-match` typed-code delete); tests `tests/test_platform_console.py`). Every `/platform/...` page extends the shell
  (the old pill `_nav.html` is gone; the active link comes from the URL name). A superuser signing in lands on **Ringkasan**
  `/platform/` (`platform-home`, `shops/platform_dashboard.build`: companies per status and plan, estimated MRR, trials
  ending in 7 days, recent installs and log). Perusahaan: search by name / code / owner / nama badan, chips by status
  (`platform_companies.STATUSES`/`status`) and plan (`plan=-` = tanpa paket), row menu for trial, Nonaktifkan / Aktifkan.
  Company page: plan cards with **Naikkan / Turunkan** (`platform_subscriptions.change_plan`: order of Paket & harga, then
  price; a running paid period is kept, a paid plan without one starts today; logged `subscription.upgraded` /
  `.downgraded`), whose dialog lists `impacts` (gain / loss / over a limit: nothing is deleted); advanced subscription form
  kept. **Nonaktifkan** (`set_active`) shows `company_inactive.html` (403) on `/books/` and `/kasir/` for everyone but the
  partner (`TrialLockMiddleware`); **Hapus** only with the slug typed and no journal, invoice or order (`delete_company`).
- **Tagihan langganan on the Konsol** (2026-12-14, user: PT Sinar on Pro at Rp300.000 a month, renewed monthly, "continue
  the paid plan if they already paid the invoice"; `platform_subscriptions.invoices` / `bill_next` / `record_transfer`,
  card `#tagihan` on the company page, sections `bill_next` / `paid_transfer`; `SubscriptionBillTests` in
  `tests/test_platform_console.py`). A special price is its own non-public plan (production: `pro-khusus` "Pro (harga
  khusus)", Rp300.000/month, Pro's limits; PT Sinar on it from 25 Dec 2026, monthly). The worker still makes the
  renewal bill `RENEWAL_NOTICE_DAYS` (7) before the end and emails it (DOKU page pays it and extends by itself);
  "Buat tagihan berikutnya" makes it now (one open bill only); "Tandai lunas (transfer)" settles a pending bill paid to
  the partner's bank through `services.mark_invoice_paid` (period + 30 days from the current end, a locked company
  opens), needs a transfer reference (AuditLog `billing.paid_by_transfer`, platform log
  `subscription.paid_by_transfer`); a paid bill cannot be marked twice. A month is `PERIOD_DAYS[1]` = 30 days.
- **Catat pembayaran langganan** (2026-12-14, user: "the client pays for 1 year… set the start of the usage maybe in
  jan, then it will count 1 year after"; `platform_subscriptions.record_paid_period` / `period_for` / `add_months`,
  section `paid_period` and dialog on the company page's Tagihan langganan; `PaidPeriodTests`): a period paid to the
  partner is a paid `SubscriptionInvoice` of kind `manual` (migration `billing/0015`) with its own start: 12 months
  from 1 Jan 2027 = 1 Jan 2027 00:00 – 31 Dec 2027 23:59:59 local, calendar months (31 Jan + 1 = 28 Feb), not
  `PERIOD_DAYS`. The plan's end and the lock date move to that end (no gap before the start), open bills are
  cancelled, `renew_months` follows, so the next renewal bill comes 7 days before the end. Needs a reference; audit
  `billing.period_recorded`, platform log `subscription.period_recorded`.
- **Masa aktif** (2026-12-14, user: "how do I know when it will expire and the client needs to renew";
  `shops/renewal_watch.py`, page Konsol partner › Masa aktif `/platform/masa-aktif/` `platform-renewals` (`?status=
  ended|soon|month`), Ringkasan's card "Masa aktif segera berakhir"; `MasaAktifTests` in
  `tests/test_platform_console.py`). The end is the paid plan's `current_period_end`, else `trial_ends_at`; each row says
  days left, plan and price, the open renewal bill, whether the company locks (`locks`: no lock date = keeps working
  past its end, shown "lewat") and the next step. `send_digest` (worker step `renewal_watch` beside `renewals` in
  `process_outbox`, once a day: PlatformLog `renewals.digest_sent`) emails every active superuser what ends within 7
  days or locked in the last 3. `platform_companies.status` now counts a paid plan the partner set as Berlangganan
  before its first invoice is paid (it said Uji coba / Akses penuh).
  **The client sees it too** (2026-12-14, user: "show it to the user as well when will it ends"; `ClientSeesTheEndTests`):
  the account menu's "Paket langganan" carries "<plan> · aktif s.d. <date>" (orange with "n hari lagi" in the last 14
  days; `orders/views._plan_term`, owner / admin / manager / finance only; a trial shows "Masa coba"); Beranda's plan
  notice starts `plans.NOTICE_DAYS` (14) days before the end (`ending_notice`, was 3); Langganan shows "Masa aktif
  <start> – <end>" when a paid bill covers the period (`plans.paid_period`). **A plan the partner set is not a trial**:
  `plans.is_paying` = a paid bill or a PlatformLog `subscription.*` for the company; `subscription_status` and
  `trial.trial_state` use it, so "Masa coba gratis" / "Uji coba gratis" no longer show for such a company. The renewal bill email uses it too. **A plan
  without automatic renewal** gets no bill, so `renewals.send_end_notices` (inside `run_renewals`) emails the owner
  and support address `END_NOTICE_DAYS` (7 and 1) days before the end, once each (AuditLog `billing.end_notice` with
  the end date), saying whether the back office then locks; Masa aktif says so in the row's step (`EndNoticeTests`).
- **Ekspor semua data** (2026-12-19, user chose it for the Konsol; `apps/shops/data_export.py`, card `#ekspor` on the
  Konsol company page, section `export`; tests `tests/test_data_export.py`): one ZIP, a CSV per table of `TABLES`
  (accounts, journals, cash, customers, invoices, credit notes, orders, suppliers, bills, expenses, assets, products,
  variants, stock per warehouse, movements, adjustments, mitra and their prices, AuditLog) plus README.txt with row
  counts; each model reaches its company through `store_path` (`store`, else one FK to a model with `store`); columns
  holding `SECRET_WORDS` are never written. Needs a reason; logged `data.exported` (company) and
  `company.data_exported` (platform). A new table worth handing over is added to `TABLES`.
- **Galat sistem** (2026-12-19, user: "what else is needed for this software as a service", alerts first;
  `config/error_log.ErrorReportHandler` on root / `django.request` / `niagakit` at ERROR, `shops.ErrorReport`
  (migration `shops/0050`), `apps/shops/error_watch.py`, page Konsol partner › Galat sistem `/platform/galat/`
  `platform-errors` (`error_views.py`), tile on Ringkasan; tests `tests/test_error_reports.py`). Every ERROR log (a 500,
  a failed worker task, `run_books` failing) is kept once per kind (`fingerprint` = logger + exception type + innermost
  frame in our code), counted, with path, user id, request id and traceback (never the request body). `send_alerts`
  emails every active superuser the kinds new or repeated since their last email (worker step `error_alerts`, every
  5 min) and a stopped loop once a day (`STALE`: outbox 15 min, run_books 14 h; PlatformLog `system.worker_stopped`):
  the outbox worker checks run_books and run_books checks the outbox worker. "Selesai" closes a kind; it opens again
  when it returns. Setting `ERROR_REPORTS` (off in `tests/conftest.py`; a test enables it in `setUp`). The handler
  never raises. Sentry (`SENTRY_DSN`) and `ADMINS` stay optional.
- **Akses partner & onboarding** (2026-12-13, user: "help the client to onboard, the products they add and the sales
  invoice"; `shops/partner_access.py`, `shops/client_health.py`, card `#akses` first on the Konsol partner company page,
  sections `partner_open` / `partner_close` in `install_views.platform_company`; tests `tests/test_partner_access.py`). A
  superuser is no member of a client, so the books refuse them; "Buka perusahaan ini" (kind `ACCESS_KINDS`: admin =
  bantu isi data, accountant = lihat saja, reason ≥ 5 letters) adds a `StoreStaff` row, logged `partner.access_opened`
  with the reason in the company's own AuditLog and the platform log, and lands on its Beranda; the back office then
  shows a banner (`partner_visit` in `_merchant_context`). "Tutup akses" removes the row (`partner.access_closed`).
  Never grant a partner access by writing StoreStaff directly. The card also reads (`client_health.build`): the five
  Siapkan pembukuan steps, products (active, sizes, units, value, without cost / price / category / photo, sizes
  entered twice), sales invoices (count, total, last, open, overdue, void, opening, drafts) with links into the back
  office, and on `?kontrol=1` every books check that is not OK. **`controls.duplicate_variants`** (WARN,
  `catalog/variant_dupes.duplicate_sizes`): one product's active sizes with the same colour + size (+ other
  attributes), the size's own digits taken out of the colour name, so "Black 36 / 36" next to "Black / 36" is found.
  **On the Konsol** (2026-12-13, user: "add this to the superadmin dashboard… update all the superadmin so that it
  functions well"; `ConsoleOnboardingTests`): Ringkasan has the card "Onboarding klien" (`client_health.overview`:
  steps done, next step, products / without HPP, invoices / last date, ukuran dobel, last AuditLog, Bantu / Masuk;
  least ready first; tile "Perlu bantuan onboarding") and "Akses partner terbuka" (every superuser's open row, Tutup
  for one's own, `next=home`); Perusahaan has columns Onboarding / Produk / Invoice and "Bantu onboarding" in the row
  menu; the company page's Pengguna card adds a client user (`section=add_user` → `platform_users.create_user`, invite
  link shown) and the books checks show WARN/FAIL with a summary and fold INFO. A superuser is never added as a user
  (`platform_users.PARTNER_HINT` points to Akses partner). A company without a `TaxProfile` opened a 500 on its
  Konsol page (filter argument on None); the view now passes an unsaved `TaxProfile(store=store)`. Every Konsol page
  and form (1.561 posts, typed and junk) was crawled locally without an error page after these fixes.
- **Partner reseller** (2026-12-20, user: "i want to do the partner program", chose reseller partners;
  `apps/shops/resellers.py`, `reseller_views.py`, models `ResellerPartner` / `ResellerMember` / `ResellerPayout`,
  `Store.reseller` (migration `shops/0051`); pages Konsol partner › Partner reseller `/platform/partner/` (+ `<id>/`,
  superuser) and Komisi saya `/platform/komisi/` (reseller); tests `tests/test_resellers.py` with the worked example).
  A reseller is a partner company with members (accounts, never a superuser, one partner each; added with an invite
  link). A member signs in to the Konsol (`resellers.is_console`) and sees **only its own clients**
  (`resellers.companies(user)`, every company view does `get_object_or_404` over it): Ringkasan, Klien saya, Masa
  aktif, Pasang perusahaan (the new company gets `reseller` and the platform's trial; no trial buttons), the company
  page's sections `RESELLER_SECTIONS` (Akses partner open/close, add a client user). Owner-only stays superuser:
  plans, bills, trials, deactivate, delete, API, export, reseller assignment (company page card `#partner`).
  `partner_access.open_access` uses `may_see`, so a reseller helps its client with the logged Akses partner like the
  owner. Commission = `commission_pct` × paid subscription bills of its clients in the month paid
  (`commission_of`, `summary`); a finished month is paid once (`record_payout`, `ResellerPayout`, reference needed).
  Every change is in the platform log (`reseller.*`, `company.reseller_set`).
- **Perusahaan demo** (2026-12-20, user: "what else needed, continue develop" after the demo was proposed for
  partners' sales calls; `apps/shops/demo_company.build`, POST `/platform/demo/` `platform-demo` (superuser or reseller,
  card `#demo` on Konsol Ringkasan with the last 10 demos), `manage.py make_demo_company`, `Store.is_demo` (migration
  `shops/0052`); tests `tests/test_demo_company.py`). Installs "Demo Sport" (UMKM, Pro plan, reseller = the maker's
  partner) and fills 75 days back from today **only through the services**: Impor produk with sizes, Harga mitra,
  a mitra and a B2B customer on 30 days, Saldo awal (BCA, kas, stock), the sales sheet (Shopee / TikTok Shop with
  Penjualan bersih, WhatsApp paid into BCA, mitra and B2B on credit; fixed seed, so the same company every time),
  three bills (two paid), rent / salary / Iklan Shopee, 70% of what the marketplaces owe received, and the BCA
  statement of those moves (running balance, monthly admin fee, a B2B transfer quoting its invoice) waiting
  unmatched, so "Cocokkan otomatis" matches nearly all of it on the call. The maker lands in it through Akses partner
  (admin, logged). The demo's digest is off; Konsol counts, MRR, onboarding and Masa aktif leave demos out; the back
  office shows a "Perusahaan demo" notice with where to start. Its books tie (balanced, stock = Persediaan, no
  FAIL check), pinned by the test.
- **Mulai di sini** (2026-12-20, user: "set the onboarding so the client can onboard themselves like maybe the
  tutorial with the indonesian step by step"; `apps/orders/start_guide.py`, `start_views.merchant_start_guide`,
  `/books/mulai/` `merchant-start-guide`, `templates/merchant/start_guide.html`, CSS block "Mulai di sini" `ms-*`;
  tests `tests/test_start_guide.py`): a step-by-step tutorial (profil, pajak, kas & bank, produk, marketplace, saldo
  awal, penjualan pertama, staf, ringkasan bulanan), each with why, numbered how-to, a button and a tip, ticked from
  data; full-books steps hidden for Starter, and every step filtered by the plan (`modules.allows`) and the person's
  menu (`staff_menus.page_visible`); progress bar and FAQ. Linked from Beranda's Siapkan pembukuan, a "Baru mulai?"
  notice on an empty Beranda, and the account menu. A new onboarding step goes in `steps`.
- **Tur panduan** (2026-12-21, user: "like the guidance step by step with the black transparent with the circling
  the buttons"; `start_guide.TOURS` (one tour per guide step + `intro`, `_t(route, target, title, text, click=,
  wrap=, optional=)`), `merchant_nav.tour_json` → `<script id="pd-tour-data">` in `base.html`, `static/js/tour.js`
  (loaded once outside `<main>`, state in sessionStorage `pd-tour`, `window.pdTour.start(key)`, any
  `[data-tour-start=key]` button), CSS block "Tur panduan" `pd-tour-*`; tests `GuidedTourTests` in
  `tests/test_start_guide.py`). The screen goes dark, the field or button is ringed (`.pd-tour-ring` with a 9999px
  shadow; four transparent shades block clicks elsewhere, so only the ringed element works) and a card says what
  to do with Lanjut / Kembali / Lewati tur. Off its page a step rings the sidebar link (or "Buka halaman"); a
  `click` step moves on when the ringed element is pressed; a target inside an open `<dialog>` gets the layer
  moved into the dialog (a modal makes the rest inert); a missing target shows its card in the middle (`optional`
  ones are skipped). `merchant-ui.js` dispatches `pd:page` after each soft navigation. Mulai di sini has
  "Tunjukkan caranya" per step and "Kenali layar"; Beranda's Siapkan pembukuan / "Baru mulai?" carry
  `data-tour-auto="intro"`, so a new company sees the short tour once per device (`pd-tour-seen-<key>`). When a
  page's markup changes, keep its tour's selectors working (drive the tour in Chrome: every step should ring).
  **Setup steps only point to their page** (2026-12-21, user: "guide to only pointing this to the page, no need to
  onboard it"): each step's tour is one `_page(route, title, text)` (empty `target`): the sidebar link is ringed
  (or "Buka halaman" when the short menu hides it), and once that page opens the guide ends (`tour.js pointTo`,
  `st.moved`); no walk through the fields. Only `intro` still walks the screen.
  On a phone the sidebar is off screen, so `tour.js drawer` opens it (`nav-open`) before ringing something in it and
  closes it when the tour moves on (2026-12-24; before, the ring sat on an empty spot and a press opened another page).
  **Always closable** (2026-12-25, user stuck in it on an iPad): × on the card, a tap on the dark part closes, and
  `keepInView` holds the card inside `visualViewport` (target dragged away, pinch zoom, on-screen keyboard); the
  Siapkan perusahaan checklist has × too. Checked in iPad Safari (simulator); keep a way out without a keyboard.
  **Only for new people** (2026-12-21, user: "only check if the user is new"): the tour starts by itself only for an
  account joined in the last `NEW_USER_DAYS` (14; `start_guide.is_new_user`, context `tour_new`, superusers never);
  the floating checklist **Siapkan perusahaan** (`_setup_widget.html`, CSS `sw-*`, bottom right inside `<main>`,
  fetched after the page from `merchant-setup-widget` when `start_guide.setup_widget_due` (no query; it kept the
  product list under its query cap), built by `start_guide.setup_widget`: steps with Tunjukkan → its tour, "Sembunyikan hari
  ini") shows to the owner and admins of a company younger than `NEW_COMPANY_DAYS` (30) until its main steps are
  done; never on a demo, a partner visit or Mulai di sini itself, and its queries run only for a new company.
  Existing clients (PT Sinar) see neither by themselves; the buttons on Beranda and Mulai di sini still work.
- **Onboarding round 2** (2026-12-21, user: "continue" on the recommended items; tests `SellingWaysTests`,
  `FirstUseTests` in `tests/test_start_guide.py`): (1) **Cara berjualan**: Mulai di sini asks once "Bagaimana
  perusahaan Anda berjualan?" (`start_guide.WAYS`: marketplace, toko, grosir, mitra, langsung; `Store.selling_ways`,
  migration `shops/0054`; `set_ways`, `settings.manage`, audit `store.selling_ways_set`; "Ubah" afterwards). Empty =
  the general guide. Chosen: no marketplace → its step is left out, marketplace → required; toko → "Siapkan kasir di
  outlet" (`kasir`, done with an active `PosRegister`) and Gudang required; mitra → "Tambah mitra dan harga mitra"
  (`mitra`); grosir → "Masukkan pelanggan langganan" (`termin`, done when a customer has payment terms). (2) **Atur
  gudang & lokasi stok** (`gudang`, optional unless toko): done with 2+ active locations or an address on one. Tour
  routes may be `(name, arg)` (`start_guide._url`). (3) **Empty pages point the way**: `{% first_use "invoices" as
  fu %}` (merchant_nav) + `merchant/_first_use.html` on Invoice penjualan, Produk, Pelanggan and Supplier when the
  company has none at all (`start_guide.FIRST_USE`: what the list is for, ways to fill it filtered by plan and menu,
  "Tunjukkan caranya" and Mulai di sini; viewers get no buttons); a filter that matches nothing keeps the page's own
  message. A new list worth it gets an entry in `FIRST_USE` / `_FIRST_USE_MODELS`.
- **Bantuan and Coba dulu** (2026-12-21, onboarding items 4-6; tests `HelpPanelTests`, `PracticeCompanyTests` in
  `tests/test_start_guide.py`): the top bar's "?" (`<details id="pd-help">`, script in `base.html`) fetches
  `merchant-help` `/books/bantuan/?path=` (`orders/page_help.build`, in `sites.SITE_PAGES`) each time it opens: the
  page named by the sidebar link that claims the path (`_link_for`, so forms and detail pages get their list's help),
  its text from `PAGE_HELP` (per link label; add one for a new everyday page), Kenali layar (intro tour), Mulai di
  sini, Pintasan keyboard, and **Tanya lewat WhatsApp** to the company's reseller (`ResellerPartner.phone`) else the
  platform's sales WhatsApp (`trial.sales_contact`), prefilled with the person, company and page. **Perusahaan
  latihan**: Mulai di sini's "Coba dengan data contoh" (`settings.manage`, action `practice`,
  `start_guide.open_practice`, audit `store.practice_opened`) builds one `demo_company` "Latihan <company>" per
  person with them as admin and opens it; pressing again opens the same one (`practice_company`). Demos show no
  plan banner on Beranda.
- **The monthly summary starts on, by email and WhatsApp** (2026-12-20, user chose "owner email defaults" and "by
  WhatsApp too"; test `OwnerSummaryDefaultTests` in `tests/test_start_guide.py`): `provisioning.install` saves an
  `AnalysisDigest` switched on, monthly, to the owner's email and phone. `AnalysisDigest.whatsapp` (migration
  `channels/0023`, max 10 numbers, `msisdn`-checked) is sent through the company's own WhatsApp account
  (`StoreWhatsAppSettings.ready`, kind `sales_summary`) with the summary text and the Rekonsiliasi penjualan link;
  without a connected account only the email goes and `last_error` says so; nothing at all → `DigestError`.
- **API integrasi** (2026-12-04, user decision: for client integrations, read-only first; `apps/api` (app label
  `books_api`), DRF, `/books/api/v1/` (the shop's `/api/` is a different, switched-off API); tests
  `tests/test_books_api.py`). **Who may use it** (2026-12-05, user: "not everyone can access this API"), all checked
  on every call in `auth.HasCompanyKey`: (1) the platform partner switches it on per company on Konsol partner ›
  company page › API integrasi (`ApiAccess`, no row = off, `keys.set_access`, audit `api_access.enabled/disabled`,
  also in the platform log); off refuses every key (403) and no key can be made; keys made before this stay working
  (migration `books_api/0002` switched their companies on and gave them every group). (2) Only a company admin makes,
  changes (`update_key`: name, groups, IPs, validity restarted; the secret never changes) and revokes keys
  (`api.manage`; audit `api_key.created` / `.updated` / `.revoked`). (3) Each key has data groups `ApiKey.scopes`
  (`keys.SCOPES`: katalog, penjualan, pembelian, akuntansi; each view sets `scope`; company/root need none; root lists
  only reachable endpoints), validity `expires_at` (30/90/180/365 days or none; expired = 401 "kedaluwarsa"; the page
  shows "Berakhir dalam n hari" from 14 days) and optional `allowed_ips` (addresses/CIDR, max 20, read with
  `config.ratelimit.client_ip`). `pdk_…` is shown once, only its SHA-256 is kept (`ApiKey`), max 10 live.
  `Authorization: Bearer pdk_…` (or `X-Api-Key`) → `ApiKeyAuthentication` → `ApiClient` (deliberately **not**
  `is_authenticated` for Django, so session middlewares ignore it) and `HasCompanyKey`: 403 when the company is
  switched off, 402 when its trial/period expired, 403 on `needs_full_books` views for a plan without Akuntansi
  lengkap. Throttle `api_key` (`API_RATE`, default 120/min), JSON only, 100 per page (`page_size` ≤ 500). Endpoints:
  company, warehouses, categories, products (+variants), stock (products and variants per warehouse), customers,
  invoices (+items, payments), credit-notes, and with full books suppliers, bills, journal-entries, accounts,
  reports/profit-loss, reports/balance-sheet. Every queryset filters on the key's store; nothing writes. A new endpoint
  goes in `apps/api/views.py` + `urls.py` and in `page_views.ENDPOINTS` (the page lists them), with `extend_schema`
  (tag + Indonesian summary, `listing(...)` for its filters). **Swagger** (drf-spectacular): `/books/api/v1/docs/`
  (Swagger UI, "Authorize" with the key) and `/books/api/v1/schema/` (OpenAPI 3), open without a key, listing only
  `/books/api/v1/` paths; the key scheme is `apps/api/schema.py` (`kunciApi`). Keep the schema at 0 warnings
  (`manage.py spectacular --validate`): type-hint `SerializerMethodField` getters.
- **Privacy policy and terms** (2026-12-05): the platform's own pages are `PLATFORM_PRIVACY_URL` /
  `PLATFORM_TERMS_URL` (default https://patuhdata.id/privacy and /terms; templates `{{ privacy_url }}` /
  `{{ terms_url }}`). Linked on sign-in, kasir sign-in and password pages (`registration/_legal_foot.html`, with "Dengan
  masuk, Anda menyetujui …" on the sign-in pages), the back-office sidebar foot, the partner console, the
  platform footer, Pengaturan › API and Swagger (`termsOfService`). `/privacy/` and `/terms/` on the system's own
  address redirect there; on a shop's storefront they stay that shop's own policy. Never write legal text in-app.
- **The back office lives under `/books/`** (it was `/merchant/`, a word that suits a shop, not an accounting
  product). Old `/merchant/...` addresses redirect (`config/views.py:legacy_merchant`: 301 for GET, 308 for
  anything else, `/merchant/login/` goes to `/login/`), so bookmarks, invite emails and forms in flight keep
  working. Route names (`merchant-*`), template folders and view functions keep the old word on purpose: nobody
  sees them. A new back-office route is `path("books/...")`. Dropping the prefix entirely was ruled out: it
  collides with `orders/<id>/`, the site root and storefront paths (`products`, `feeds`, `integrations`).
- **The first page is the login** (`HOME_IS_LOGIN`, default 1; `tenancy.opens_on_login`): `/` on the system's
  own address redirects to `/login/` (or the dashboard when signed in), and the storefront gate lets
  it through. A store's own subdomain or custom domain, and `?store=slug` links ("Lihat toko"), keep the
  storefront; `/start/` and `/stores/` stay reachable. Tests run with it off (`tests/conftest.py`).
- **The product is the books; the online shop is one optional sales channel** (decided 2026-11-16). What a
  partner installs is a *Perusahaan* (PT, CV, UD, distributor, personal trading business): say "perusahaan" on
  screen wherever the business is meant, and "toko online" only for the storefront. Code keeps `Store`,
  `merchant-*` and `store` on purpose. The sidebar follows an accounting product: Penjualan, Pembelian,
  Kas & bank, Persediaan, Akuntansi (Buku besar, Tutup buku & kontrol, Laporan, Pajak), then Saluran penjualan
  (Marketplace, Mitra, Toko online, Promosi), Pelanggan, Pengaturan. Beranda opens with the books
  (`_books_summary`: kas & bank, piutang, utang, laba bulan ini) for roles holding `books.view`.
- **Toko online is its own module** (`/books/toko-online/`, `orders/views.py:merchant_online_store`,
  `templates/merchant/online_store.html`): status, address, the setup checklist and the open/close switch
  live there, never on Beranda or in the sidebar foot. `Store.is_open` is enforced: off means
  `store_state` is "closed" (shoppers browse, no new orders), same as a lapsed subscription. The switch is
  admin/manager only and is logged (`store.opened` / `store.closed`).
- **The built-in online shop is switched off by default** (`STOREFRONT_ENABLED`, default 0; decided 2026-11-16:
  the system does not carry shopper traffic, online selling goes through connected channels such as
  marketplaces and, planned, Shopify with stock sync from Patuhdata). Off means: shopping paths
  (`availability.SHOPPING`: catalogue, cart, checkout, shopper account pages, sitemap, feed, `/api/`) answer
  410 with `storefront/unavailable.html`; `/` and `/account/login/` go to `/login/`; shopper sign-up shows the
  sales page; the sidebar hides the Toko online and Promosi groups (`Group.when="storefront"`). Still served:
  `/books/`, buyers' existing orders (`/orders/<id>/`), invoice links (`/i/`), payment webhooks, password reset.
  The code is kept, not deleted; tests run with it on (`tests/conftest.py`), `tests/test_no_storefront.py`
  covers off. A new shopper-facing route must be added to `SHOPPING`.

## Buyer privacy (2026-12-28)

`shops/buyer_privacy.py`, page Pengaturan › Privasi pembeli (`/books/privasi/`), tests `tests/test_buyer_privacy.py`.

- **Who sees contacts**: permission `customers.contacts`. Every phone, email and delivery address of a buyer in a staff
  template goes through `{% contact value "phone|email|address" %}` (`order_text`), which shows the short form when
  the context has no `may_see_contacts`. A view that does not use `_merchant_context` passes that flag itself. Exports and
  JSON mask in Python (`mask_phone`, `mask_email`, `mask_address`). A new page or export that prints a contact belongs in
  `HidingTests.pages`. Names, and the buyer's address on the invoice itself, stay visible to everyone who may open it.
- **Clearing after a period** (`Store.buyer_retention_months`, empty = never, the default): `run_books` calls `run_all`.
  Only buyers nobody saved: no customer card, or a card still waiting for approval. Left alone: unpaid invoices, parcels on
  their way, open returns. Kept order files older than the period lose their contents; income files stay.
- **Erasing one buyer** (`erase_customer`, button on the customer card, `privacy.manage`): refused with the reasons while
  something is open. Kept order files that name the buyer are counted and reported, because a file cannot be edited.
- **Never changed**: invoices, credit notes, receipts, ledger, amounts, city and province. The name becomes a code that is
  the same for all of one buyer's orders, so buyer counts hold. `Order.contacts_cleared_at` marks a cleared order;
  `crm.py` skips those, else "hubungkan pesanan" would make a new card from each.
- **Not covered**: the activity log (append-only) may hold a name typed earlier, database backups hold old data until they
  expire, and marketplace / payment webhook payloads are kept as received.
- **Open question for a legal or tax adviser**: which period is right, and whether names on issued invoices may be kept.

## Staf gudang (2026-12-28)

The `warehouse` role enters warehouse work only: Buat baru offers Penerimaan barang, Stok opname, Penyesuaian stok and Permintaan
stok, and every other form answers 404 (`WarehouseStaffTests` in `tests/test_create_menu.py`). Warehouse *locations* are company
setup (`catalog.edit`). A setup list shows Tambah / Ubah only to people its form lets in.

## Customer card: Ubah data and Sumber (2026-12-29)

- **Ubah data** (`shops/customer_edit.py`, `merchant-customer-update`): name, contact, address, NPWP, number, promo consent.
  A phone (any spelling) or number of another customer is refused by name. The audit log holds the names of the changed
  fields, never their old values, so an erased buyer does not live on there. Issued invoices keep their own copy.
- **Sumber** (`Customer.source`, `source_note`, `shops/customer_source.py`; migration `shops/0058`): every place that makes a
  customer writes it. New code that creates a customer passes `source=`. Customers from before this have none: a
  marketplace buyer or a PLG- number shows where it came from, the rest say "Belum tercatat". Filter `?sumber=`.
- The Pelanggan table shows every column (`tbl-full`: scrolls sideways, the name stays in view); the export has them too.

## Security review (2026-12-31)

- **Two-step by email** (2026-12-31, user: "add the security for sending otp to the email"; `TwoFactor.email`, migration `shops/0059`):
  a person picks the app or email, one method at a time. The code goes to the address confirmed at setup, not to `User.email`, so a changed
  contact address never moves it. Six digits, 10 minutes, one use, five tries, tied to that sign-in; the session holds only a keyed hash.
  One email a minute, eight an hour per account. It cannot be turned on unless the email really arrives (its code must be typed), and an
  app is never replaced by email while it is on. When the mail service refuses, the code page says so and a recovery code opens the account.
  **Changing it needs the present code** (`security_views._change`, one function for a company and the console): another phone, new
  recovery codes and turning it off; five wrong codes sign out. A setup begun before it was on cannot replace it (`tf_may_move`).
  "Keluarkan perangkat lain" ends every other session of the account. The owner sees who of the team has it on. A platform admin or
  reseller manages theirs at `/login/pasang-verifikasi/`. Our logo is in the QR; the picture in Authy's own list is Authy's choice.
  The QR (`two_factor.qr_svg`) keeps its viewBox and a whole number of pixels per square: cut off or with grey seams, phones cannot read it.
- **Two-step sign-in is a reminder, not a gate** (user: "just notify the user to setup the 2FA"): a bell at the top right of the back office
  and the partner console (`registration/_two_step_bell.html`, `two_factor.remind`, `session["tf_remind"]`) while it is off; it opens
  by itself once a day per browser, never in a demo company. A company can still require it. `PLATFORM_TWO_FACTOR=1` makes it compulsory
  for platform admins (off by default). Platform admins and resellers may belong to no company, so they set it up on
  `/login/pasang-verifikasi/`. A session that only knows the password never reaches that page once two-step is on. Phone and
  recovery codes both lost: `manage.py reset_two_step <username>` on the server.
- **Content-Security-Policy** on `/books/`, `/platform*`, `/login/`, `/kasir/` and the account pages (`ContentPolicyMiddleware`): scripts only from
  our own server, data sent only to ourselves (and the map's address search). Tailwind, htmx, Leaflet and the QR library are copies in
  `static/vendor/`. Inline scripts are still allowed, because the pages use them.
- **Mobile API sign-in**: ten wrong passwords lock that account's sign-in for 15 minutes from any address (it used to count the proxy
  as the visitor, so one attacker could lock everyone out).
- Checking the libraries: `pip-audit` against `pip freeze` **of the production container**, not of a laptop.

## Profil saya and access per person (2026-12-31)

- **Profil saya** (`/books/akun/profil/`, `merchant-profile`, `shops/profile_views.py`, tests `tests/test_profile.py`): every person's name, contact
  email, password, companies, roles and open pages. A new email or password needs the present password; a new password ends the other
  sessions. The sign-in name does not change. A cashier, reseller or platform admin without a company gets
  `registration/profile.html` (no back-office menu); it is also served on the cashier host. Limits on pages or locations never close it.
- **One access page per person** (GET `/books/staff/<id>/`, `merchant/staff_person.html`): role, pages, locations or outlet, password, two-step
  reset. The Tim table only lists and links ("Atur akses"). The pages are `StoreStaff.menu`, as before.
- **An admin limited to chosen pages or locations cannot manage staff** (`_can_manage`; `staff_menus.MANAGE` is dropped from any choice):
  otherwise they could invite an unlimited admin. A role change drops chosen pages the new role lacks (`keep_within_role`).
- `staff_menus.FOLLOWS`: pages whose address no sidebar link claims (orders.csv, the NPWP invoice page, subscribers, open/close shop).
- Not built: "only view" per page. Whether a person may change things is the role's (`permissions.MATRIX`).
- **Email health** (2026-12-31; `apps/integrations/mail_health.py`, `tests/test_mail_health.py`): the mail service refused everything for ten
  days unseen, because the alert is itself an email. Both backends in `apps/integrations/email.py` report success and refusal
  (`WorkerHeartbeat` rows `email_ok` / `email_failed`). The console shows a card on Ringkasan and the reason plus "Kirim email uji ke saya"
  on Galat sistem; "Lupa kata sandi" says so instead of promising an email (same words for unknown addresses). Another provider
  (Amazon SES, Resend) needs only settings: `EMAIL_BACKEND=apps.integrations.email.SmtpBackend` with `EMAIL_HOST`, `EMAIL_PORT`,
  `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `EMAIL_USE_TLS`. Never use Django's own SMTP backend: it does not report.
