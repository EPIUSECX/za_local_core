# Changelog

## 2.1.1 - 2026-12-27

### Fixed

- **eFiling Fields**, **Export Summary CSV** and **Export Linked Transactions CSV**
  failed on any VAT201 Return with more than a few linked transactions. They sent the
  whole document in a GET address, which web servers refuse with HTTP 414. They now
  send the return's name, and ask for unsaved changes to be saved first.
  Reported and fixed by Sahil Haridas.
- **Link Payment** on a ZA Filing sent the whole filing in a GET address in the same way.
  It now sends the filing's name.

## 2.1.0 - 2026-12-27

### VAT201 eFiling fields, adjustments and payments

Checked against SARS GEN-ELEC-04-G01, *Guide to completing the Value Added Tax VAT201
Return*, revision 11, effective 12 May 2025.

- **Fields 10 to 18 from journals.** Five classifications for accounts used in
  journals: `Output - F Change in use and export of second-hand goods` (Fields 10 and
  11), `Output - G Other and imported services` (Field 12), `Input - E Change in use`
  (Field 16), `Input - F Bad debts` (Field 17) and `Input - G Other` (Field 18). A
  journal on such an account now reaches its field with the voucher, snapshot and GL
  reconciliation behind it. The typed adjustments stay, labelled *Manual*, still need
  evidence, and are added to the same fields.
- **Journal output VAT sign.** A journal that credits output VAT was measured debit
  less credit, like input VAT, so it reduced the output fields instead of adding to
  them. Output rows are now measured credit less debit, as invoices already were.
- **eFiling Fields.** A new button lists every VAT201 field in eFiling order, 1 to 20
  and the diesel block, with its amount. It marks the fields the app does not prepare
  (accommodation, diesel litres) and shows where the ledger VAT differs from eFiling's
  own Field 4, 4A or 11 calculation. It also warns when credit notes are netted into the
  supply or purchase fields (the guide lists them under Fields 18 and 12), and when a
  manual Box 18 adjustment is typed as notional input or imported services (the guide
  reports those in Fields 15 and 12). The summary CSV now follows the same layout.
- **Supporting pack.** A submitted return can build a private zip: the eFiling
  fields, every voucher with its field, party and VAT number, the filing, SARS response
  and payments, the working paper, any adjustment evidence and a SHA-256 manifest.
- **Payments on ZA Filing.** An approved filing takes the bank vouchers that paid it,
  or the refund received, and shows Paid Amount, Outstanding Amount and Payment Status.
  Link Payment suggests vouchers that touch the VAT ledgers or equal the amount
  outstanding. A voucher links to one filing only. Linking needs submit permission on
  ZA Filing. Paid Amount is no longer part of the review checksum; patch
  `v1_7.drop_paid_amount_from_review_checksum` re-stamps reviewed drafts whose review
  still matches.
- The VAT201 working paper schema is now `v2`: it records Fields 10 to 18 and every
  manual adjustment.
- New Box 18 types from the guide: Credit Notes Issued, Debit Notes Received and
  Change in Accounting Basis.
- South Africa VAT Settings no longer has the hidden, unused SARS eFiling username and
  password fields. Patch `v1_7.remove_sars_efiling_credentials` deletes any saved password
  and drops both columns, so no site keeps a SARS login it never used.

### VAT201 completeness

- VAT that a Payment Entry or any voucher other than a Sales Invoice, a Purchase
  Invoice or a Journal Entry posts to a tracked VAT account now enters the VAT201
  working paper as a `Needs Review` row. Before, that VAT stayed in the ledger and
  outside the return, and the working paper still read `Reconciled`. A deduction row
  on a payment, such as VAT on a settlement discount or on a bank fee, is the common
  case.
- An invoice without a tax template no longer takes the classification of the first
  VAT201 mapping field that is still empty. A sales invoice with posted VAT and no
  template was classified as standard rated by that accident; it now relies on its
  item VAT categories, or goes for review.

### Desk navigation on Frappe 16.50+

- Sidebar rows no longer open in a new browser tab. Every row in both shipped
  sidebars carried `open_in_new_tab: 1`; ERPNext's carry 0.
- The VAT Analysis report is linked from the SA VAT sidebar and workspace. It backed a
  workspace chart but had no way in.
- `sync_shared_navigation` no longer writes `Workspace Sidebar` records. In v16.50+
  that doctype is an inert archive that Frappe's sidebar migration reads, so each
  runtime row became a `<title> (Custom)` module and a one-entry Dock layer that hid
  the rail on upgraded sites. The Desktop Icon grid sync stays for sites that still
  use it, and saves icons without link validation against the archive.
- `patches.v1_6.repair_module_first_navigation` deletes the runtime rows and any
  `(Custom)` module, workspace move or site Dock layer the migration made from them.
- Tests no longer assert a `Workspace Sidebar`; they check the shipped Sidebar files.

## 2.0.0 - 2026-08-03

### Absorbed SA Localisation Finance

The SA VAT module moved into this app from the separate `za_local_finance` app,
which is retired. The suite is now two apps: this one, and payroll and HR.

- VAT settings, supply classification, tax-invoice controls, VAT201 returns, the
  SA commercial print formats, VAT reports and the chart-of-accounts augmentation
  all ship here. The app is titled **SA Localisation Finance & Compliance**.
- Nothing was rewritten. The module name, DocType names, fieldnames and tables are
  unchanged, so no data is migrated or re-entered.
- `patches.v1_3.adopt_vat_module` re-points the SA VAT Module Def and Workspace to
  this app and de-registers `za_local_finance` using `remove_from_installed_apps`,
  never `remove_app` — an uninstall would have dropped every VAT201 return and
  tax-document record. It also removes the empty `SA Localisation Finance` module
  the retired app declared but never populated, and only when nothing references it.
- VAT setup lives in `sa_vat/install.py`, inside the module it configures.
- VAT stays inert until a company has South Africa VAT Settings, so a payroll-only
  site is unaffected by its presence.

### Fixed

- SA Labour and SA COIDA lost their Desk sidebar and desktop icons after the
  payroll merge in `za_local_payroll` 2.0.0. `WORKSPACE_SPECS` still attributed
  them to the retired `za_local_workplace`, and `get_available_workspaces` filters
  on the owning app being installed, so `_cleanup_stale_navigation` deleted their
  navigation entries while leaving the Workspace records intact. Both are now
  attributed to `za_local_payroll`, and a test asserts every shipped workspace
  names an app that actually declares its module.
- `LOCALISATION_APPS` keeps every app name the suite has shipped under, including
  retired ones. It is a cleanup allow-list, so dropping a retired name would leave
  that app's stale Desktop Icon on the site forever.

### Upgrading from 1.x

Update both apps and run `bench --site <site> migrate`. Do not run
`bench uninstall-app` on `za_local_finance` or `za_local_workplace`.

## 1.2.2 - 2026-08-03

- Documented the three-app suite. `za_local_workplace` is retired and its SA Labour
  and SA COIDA modules ship inside `za_local_payroll` from 2.0.0; the packaged
  guide pages and dependency tree now say so.

## 1.2.1 - 2026-08-03

- Fixed the guide status read failing with "Not permitted" on the Desk page.
  `frappe.call` defaults to POST while the endpoint is whitelisted `GET`, and
  Frappe reports that method mismatch as a permission error, which it is not. Both
  calls in the page now state their HTTP method, and a test asserts each stated
  method is one the endpoint allows.
- Reading guide status no longer requires a role. It reports `can_publish`, so the
  page hides its own publish button instead of offering an action that fails.
  Publication itself still requires System Manager.

## 1.2.0 - 2026-08-03

- Added a Desk entry point for the on-site guides: **SA Overview → Publish
  Localisation Guides** shows what each installed app contributes, whether Frappe
  Wiki is present and whether each space is up to date, and publishes on request.
  The whitelisted publish endpoint previously had no caller.
- Guide pages published into Frappe Wiki are now withdrawn on uninstall. Neither
  Wiki DocType has a module field, so `remove_app` could not reclaim them and they
  stayed live after the app that wrote them was gone.
- Publishing now converges: pages no installed app declares any more are
  withdrawn, and groups left empty are removed. Provenance is recorded per page so
  only pages this suite published are ever deleted.
- Uninstalling core removes the `/sa-guide` and `/sa-user-guide` spaces, unless a
  space also holds pages this suite did not publish. Deleting a Wiki Space
  cascades to its whole tree, so in that case only ours are withdrawn.
- Added a patch that force-reloads the SA Overview workspace, so the new card
  lands on sites where the stored record is newer than the shipped file.

## 1.1.0 - 2026-08-03

- Added workspace metrics: five number cards and three charts on SA Overview,
  seeded idempotently and fail-safe on a site with no data yet.
- Gave every workspace group its own icon instead of one shared list glyph.

## 1.0.0 - 2026-08-02

- Added `za_local_core.localisation` as the single owner of country scope; the
  suite now asks one question before enforcing any South African rule.
- Added `before_uninstall` to remove the `ZA Compliance` roles, which Frappe
  cannot reclaim by module, and documented the artefacts it deliberately keeps.
- Established the shared South African compliance, source-governance, privacy,
  readiness, filing-evidence and practitioner-guide foundation.
- Added deterministic multi-app ownership and hook audits.
- Added isolated compatibility, legacy-free E2E and cutover validation tooling.
- Made restored E2E fixtures self-healing for Frappe setup flags and added
  reproducible PDF, permission and control-total sign-off helpers.
- Added Frappe v16 CI, migration, backup/restore and release-gate documentation.
- Consolidated the extracted repositories behind one SA Localisation desktop app,
  a shared workspace switcher, and the original domain icon set.
- Corrected installation, cutover, validation and practitioner documentation to
  describe the target-only runtime, accountable roles, controlled-manual external
  filing and the boundary between automated evidence and human approval.

Release tags must pin compatible versions of all four localisation apps.
