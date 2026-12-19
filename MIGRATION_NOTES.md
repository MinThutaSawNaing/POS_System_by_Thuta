# Migration notes

## Hierarchical product filters and durable warehouse transfer history

- Product category filtering uses existing category relationships and requires no
  catalog rewrite. Selecting a parent includes its descendants.
- Transfer history adds a `history_snapshot` text column, a nullable
  `transfer_batch_id` column for grouping bulk transfers into batch records, and
  date/branch/batch indexes. SQLite databases with the original non-null
  `warehouse_transfer.product_id` are transactionally rebuilt with a nullable
  link so deleting a catalog product can detach, rather than erase, its transfer
  history. Existing columns, indexes, triggers, row IDs, and retry records are
  retained. Legacy rows without `transfer_batch_id` remain intact as single-item
  batches.
- Existing transfers receive the best currently available labels in bounded
  batches. These cannot recover previously deleted records or original names
  that were changed before the upgrade. New transfers capture their labels in the
  stock-transfer transaction.
- Before production rollout, take a verified independent database/uploads backup,
  stop writers, and rehearse startup twice on a staging copy with one worker.
  Check transfer counts/references, stock totals, accounting links, retries,
  history filters, and a representative printed transfer. Roll all writers
  forward together; old code may still delete history when deleting products.
- This change does not deploy production or restore historical data. Prefer a
  forward fix after new writes. Restoring a backup discards all post-backup writes
  and requires reconciliation before reopening.

## Branch Inventory and cross-branch catalog lookup

No schema migration, backfill, or maintenance window is required for this change.
Branch Inventory projects existing `product.stock` by branch. Warehouse and PO
receipts, goods receipt history, invoices, sales, and returns retain their existing
product IDs and quantities. Receiving a PO puts stock into Warehouse; a Warehouse
transfer adds it to the receiving branch's sellable count.

Product Management's **All active branches** scope is a read-only lookup across
existing branch product records. It does not merge legacy duplicates, synchronize
metadata, seed products into other branches, or alter checkout behavior. Edits
remain in the owning branch. Rolling back the app needs no data rollback.

## Purchase Order → Goods Received (GRN) → Purchase Invoice

- SQLite startup creates two additive tables, `goods_receipt` and `purchase_invoice`, using the existing `db.create_all()` path. It does not rewrite PO statuses, stock, supplier totals, or receipt retry records. No historical GRNs or invoices are backfilled. Existing properly received orders can be invoiced against their recorded quantities and PO costs without reposting stock; already-cancelled orders with historical receipts need manual reconciliation.
- Each accepted receiving batch produces one GRN in the same transaction as the warehouse posting. Previously saved receiving retries still replay their original result (without a new GRN). Partial receipts remain supported; their remaining quantities must be received before one matched invoice can be recorded. Invoice references are unique per supplier (SQLite ASCII case-insensitive). No payments, supplier payable, or accounting entries are generated.
- Existing manager/boss permissions and shared, all-branch purchase register remain. Orders with a GRN or invoice and the products on those orders cannot be hard-deleted. Legacy orders without these records retain their existing history-deletion policy. The original PO PDF is still a PO, not an invoice.
- Before rollout: take and verify an independent database and uploads backup; stop all writers and rehearse startup twice on a staging copy with a single updated worker. Compare order/stock/supplier totals before and after startup, then test partial and full receiving, timeout/retry, invoice matching, PDF/Excel exports, and duplicate reference rejection. Roll all writers forward together; do not use old code against an upgraded database with live GRN/invoice writes. Old code does not enforce the new history protections.
- Once new records exist, prefer a forward fix. Restoring an old backup loses every post-backup write (including unrelated sales); reconcile those transactions before reopening. If no new workflow records have been committed, the extra tables can remain unused during a controlled code rollback; do not drop them as part of application startup.

## November 2026 password hash storage

- `user.password` is now declared `VARCHAR(255)` instead of `VARCHAR(120)`.
  Modern Werkzeug hashes with scrypt by default, which produces a ~162-character
  salted hash; the old column only accepted it because SQLite ignores declared
  lengths. Any backend that enforces the length would silently truncate the
  hash, after which every sign-in reports an incorrect password even though the
  Users tab reported a successful update.
- Existing SQLite databases need no rewrite: the stored hashes are already
  intact and length is not enforced. New databases are created with the wider
  column. Password updates and account creation now read the hash back before
  committing and refuse to report success if it cannot be verified.
- After deploying, have any account that was updated on a length-enforcing
  backend set its password once more (Users → edit → new password). That writes
  a complete hash; no data backfill is possible for an already truncated hash.

## November 2026 checkout recovery ledger

- Startup creates the additive `checkout_request` table via the existing
  `db.create_all()` convention. No existing financial records are rewritten.
- New client transaction IDs receive immutable request fingerprints and accepted
  response evidence atomically with sale/stock/debt changes. Historical records
  cannot safely be backfilled from current mutable data; pre-ledger replay needs
  manager reconciliation. Never purge this ledger with sale/product history.
- Rehearse startup twice on a staging copy; take a verified independent database
  and uploads backup before any authorized production rollout. This patch does
  not run a deployment or migration against production.
- Code rollback does not undo accepted transactions and removes the new retry
  protections. Database restore loses all post-backup sales and retry identities;
  pending browser uploads must be reconciled before writes resume. Do not drop
  the ledger or clear browser data. See `docs/offline-checkout-recovery.md` for
  the central-server boundary, cash-only policy and rollback limitations.

## November 2026 optional product SKU

- Startup adds nullable `product.sku` (`VARCHAR(100) COLLATE NOCASE`) to existing
  databases, plus branch-scoped uniqueness and lookup indexes. Existing products
  keep their IDs, barcodes, stock, and relationships; their SKU starts empty.
  Restart the updated application to apply the idempotent migration. As with all
  schema upgrades, back up the database and uploads first and rehearse on a copy
  with a single application process before restarting production workers.
- SKU is a separate optional text identifier, not a replacement for barcode or
  `catalog_id`. Leading zeros are retained. Blank inputs become SQL NULL;
  nonblank SKUs must be unique in their branch, ignoring ASCII case. The same SKU
  may be used by a product in another branch. An omitted SKU in an edit preserves
  the existing value; an explicitly blank SKU clears it.
- Sales/return lines, purchase-order lines, supplier price agreements, promotions,
  warehouse batches, and transfer records already refer to `product.id`. They
  resolve the SKU through that relationship rather than storing independently
  editable copies. Accounts, customers, payments, settings, audit infrastructure,
  and other non-product tables do not need SKU columns. SKU changes are captured
  by the existing product audit trail.
- Product imports now map **SKU** separately from **Barcode**. Older files with
  a header named SKU were previously interpreted as barcodes; review the mapping
  before importing those files. Existing barcodes are never automatically moved
  into SKU because that would guess at the customer's intended identifiers.
- Warehouse clones retain SKU. Conflicting SKU/catalog identities at a
  destination are rejected before stock is debited; reconcile them explicitly.
- The AI assistant can look up a SKU and use the resolved product ID for stock,
  pricing, purchasing, and other permitted product tasks. Existing roles and
  approval rules still apply; SKU does not grant extra access.

## October 2026 branch stabilization (v2)

This release changes database structure. Rehearse it on a copy of the existing
database before deploying, and use a maintenance window with only one starting
application process. Pushing `main` runs the regression-test gate before the
existing production deployment job.

### Backup and rollout

1. Stop writes and save a verified database backup outside the deployment volume:
   `python backup_database.py --database instance/pos.db --output /safe/path/pos-before-branch-v2.db`.
   This standalone command does **not** import the application or run migrations.
   It uses SQLite's backup API, includes committed WAL data, checks integrity,
   and refuses to overwrite an existing destination. Back up `uploads/` as well.
   For Docker, run the command against the mounted database inside the container,
   then copy the backup to independent storage before replacing the container.
2. Run the new version against a staging copy. Startup performs the migration;
   verify counts, category links, units, branch assignments, and representative
   sales/debt/warehouse records before allowing production writes.
3. Existing databases receive an additional automatic pre-upgrade snapshot next
   to the database, normally `pos.db.pre-branch-v2.bak`. An existing unmarked
   snapshot is never overwritten; a unique filename is used instead. Keep an
   external backup too: a snapshot on the same disk is not disaster recovery.
4. Startup records `branch_stabilization_v2` in `schema_migration` only after
   initialization succeeds. Restart the staging app a second time and verify
   that the migration is repeatable and records remain unchanged.
5. Run `python run_tests.py` before release. It copies source into a disposable
   directory, excludes local databases/uploads/secrets, and also isolates the
   live-server test subprocess. Python test dependencies plus Node are required.

### What changes

- Product barcodes are unique **within a branch**, not across all branches.
  Transfers preserve physical barcodes and never identify a product by its name.
  An internal `catalog_id` maintains transfer identity, including products with
  no barcode. Same-name products are not automatically merged.
- Legacy category/product uniqueness is rebuilt transactionally while retaining
  existing columns, indexes, triggers and record IDs. This avoids the previous
  hard-coded product rebuild dropping the unit-of-measure link or extra columns.
  New foreign-key errors abort the rebuild; pre-existing errors are not silently
  repaired by guessing relationships.
- Transfer metadata supports `idempotency_key` (or `Idempotency-Key` header).
  A retried identical request returns the recorded result; reuse for a different
  transfer is rejected. Stock deductions and destination increments commit
  together under a SQLite writer transaction. An independent `transfer_request`
  ledger retains deduplication results even after product/transfer-history
  cleanup. Existing keyed transfer records are backfilled on startup.
  The dashboard persists the outstanding request in per-user **tab session**
  storage: retry in that same tab after an uncertain result. Closing the tab or
  clearing its storage can lose that client key; check transfer history before
  starting a replacement transfer. External API clients must retain their keys.
  A catalog-linked destination whose physical barcode was changed is rejected
  until a manager explicitly reconciles its identity.
- Purchase receiving uses one shared transaction implementation for HTTP and AI:
  only approved/partially received orders can be received, concurrent receipts
  cannot exceed ordered quantities, duplicate lines are aggregated, and supplier
  order statistics count an order once rather than once per partial delivery.
- Product images shared by transferred catalog copies are retained while any
  branch still references them; failed edits no longer delete the old image
  before the database commit succeeds.
- Category uniqueness is now per shelf: the legacy `UNIQUE (branch_id, name)` is
  replaced with `UNIQUE (branch_id, parent_id, name)`. A leaf may repeat under a
  different parent (`Electronics > IOS > ... > 256GB` and
  `Electronics > Huawei > ... > 256GB`), and the dashboard asks for confirmation
  before saving the duplicate. Top-level category names stay unique per branch.
  Startup drops the old named index in place and rebuilds the table only when
  the constraint is SQLAlchemy's table-level form; the new index
  (`uq_category_branch_parent_name`) is created in the same transaction.
- Users and operational data remain branch-specific; suppliers, purchase orders,
  and warehouse stock are shared manager workflows. Existing unassigned users
  are attached to the active default/fallback branch; verify those assignments.
- Currency and AI configuration remain installation-wide. Receipt branding,
  logos, MMQR and printing geometry are branch overrides with legacy fallback.

### Rollback and existing data limitations

Stop **every** application process before restoring. Preserve a copy of the
failed/new database and uploads for diagnosis. Restore the verified pre-upgrade
database and matching uploads, remove/move aside that database's stale `-wal`
and `-shm` files while all connections are closed, and deploy the matching prior
application version. Restart and verify before reopening writes. A restore loses
transactions recorded after the backup; reconcile them before resuming trade.

This patch cannot reconstruct fields already lost by a previous migration. If
the October 19 update has already removed unit assignments, recover them from a
known-good backup. Likewise, existing branch-suffixed barcodes or same-name
products are **not** automatically merged or renamed: review their identity and
stock history explicitly before reconciling them. Do not infer identity from
names or barcode suffixes alone.

## Earlier Float → NUMERIC(12,2) money migration

## Scope

All money columns stored as SQLite `FLOAT`/`REAL` are converted to
`NUMERIC(12, 2)` via `CAST(col AS NUMERIC(12, 2))`. Enumerated from the
SQLAlchemy models in `app.py` **and** confirmed by `PRAGMA table_info`
against a temp copy of `instance/pos.db`.

## Enumerated Float money columns (confirmed in live DB)

| Table | Columns |
|---|---|
| `product` | `price`, `cost`, `tax_rate` |
| `sale` | `total`, `tax`, `cash_received`, `refund_amount` |
| `sale_item` | `price`, `tax` |
| `promotion` | `discount_value` |
| `return_exchange` | `return_total`, `exchange_total`, `net_total`, `refund_amount`, `collected_amount` |
| `return_exchange_item` | `unit_price`, `tax_rate`, `line_total`, `line_tax` |
| `debt` | `amount`, `balance` |
| `debt_payment` | `amount` |
| `warehouse_inventory` | `unit_cost` |
| `purchase_order` | `total_amount` (stored as `REAL`) |
| `purchase_order_item` | `unit_cost` |
| `supplier_price_agreement` | `agreed_price` (model attr `SupplierPriceAgreement.agreed_price`; note: not `unit_price`) |
| `delivery` | `delivery_fee` |

Deliberately excluded (Float but NOT money): `supplier.quality_rating`,
`supplier.delivery_rating`.

## Migration procedure (`python migrate_money_columns.py [--dry-run]`)

Copy-and-swap per table:

1. Timestamped file backup: `instance/pos_pre_numeric_YYYYmmdd_HHMMSS.db`.
2. For each table whose money columns are not already NUMERIC:
   - Build `<table>_new` from the original `CREATE TABLE` SQL with money
     column types rewritten to `NUMERIC(12, 2)` (all constraints — PK, FK,
     UNIQUE, DEFAULT — preserved).
   - `INSERT INTO <table>_new SELECT ... CAST(money_col AS NUMERIC(12,2)) ...`
3. Verification gates per table:
   - Row counts of old vs new must be equal.
   - `SUM(col)` for every money column must differ by **< 0.005**.
4. Swap inside a single transaction:
   `ALTER TABLE <table> RENAME TO <table>_float_backup`;
   `ALTER TABLE <table>_new RENAME TO <table>`.
   The original Float table is kept as `<table>_float_backup`.
5. Full verification report printed at the end.

**Abort/rollback:** any check failure stops the run and restores the whole
database file from the timestamped backup.

**Idempotency:** tables whose target columns already report NUMERIC types are
skipped, so re-running is safe.

**Restore:** `python migrate_money_columns.py --restore` drops the converted
tables and renames each `<table>_float_backup` back to `<table>`.

## Verification gates summary

- Row count equality (old vs new) per table.
- Per-column SUM tolerance < 0.005.
- Atomic rename swap; failure ⇒ full file restore from backup.
- Dry-run mode performs no writes.

## Test coverage (`test_math_calculations.py`, 32 tests, all passing)

- `to_decimal` / `safe_to_decimal`: None, NaN, ±inf, garbage strings,
  negative zero, custom defaults.
- `round_money`: ROUND_HALF_UP (`2.675 -> 2.68`, `1.005 -> 1.01`,
  `-1.005 -> -1.01`), `money_float` boundary.
- Per-item tax rounding parity between client integer-cent `Math.round`
  logic and server Decimal ROUND_HALF_UP logic (≤ 0.01 tolerance).
- Promotion discounts: percent (33.33%), fixed, discount > price clamps to 0,
  100% = free.
- Cash/change exactness incl. fractional totals.
- Return/exchange `net_total = exchange_total - return_total` rounding,
  negative net when return exceeds exchange.
- Migration smoke test on a seeded tmp_path SQLite DB verifying counts and
  sums preserved within tolerance, plus idempotency check.

## Deployment recommendation

1. Run during **low traffic / maintenance window** (app stopped or idle);
   SQLite copy-and-swap is fast at this data size (~240 KB DB) but the app
   should not write mid-swap.
2. `python migrate_money_columns.py --dry-run` first; review the report.
3. Run the real migration; keep the timestamped backup file until the next
   business day closes without issue.
4. If anything looks wrong: `python migrate_money_columns.py --restore`,
   then restart the app.
5. Note: SQLAlchemy models in `app.py` still declare `db.Float`. SQLite does
   not enforce column types strictly, so runtime behavior is unchanged;
   updating the model declarations to `db.Numeric(12, 2)` can follow later.

## MOQ low-stock reminders

- No `ALTER TABLE`, backfill, or maintenance window is required. The existing
  startup `db.create_all()` path adds one additive table,
  `inventory_reminder_log`, which records which product was emailed to a branch
  on which store-local date. It deliberately has no foreign keys, so deleting a
  product or branch never fails on reminder history and old code can ignore it.
- Each product's existing `reorder_point` is the MOQ. Existing rows keep their
  stored value (default `10`) and `reorder_enabled` flag, so reminders begin
  immediately after deployment; the upgrade rewrites no product row.
- Email recipients reuse existing user emails and the Resend SMTP settings; no
  new credentials are introduced. The store switch lives in **Settings -> Email
  -> Low-stock reminder emails** (app setting `inventory_reminder_email`);
  `INVENTORY_REMINDER_ENABLED=0` remains a deployment-level kill switch.
- Rolling back to older code leaves the table unused; do not drop it during a
  rollback.
