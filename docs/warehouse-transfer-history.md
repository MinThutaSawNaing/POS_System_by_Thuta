# Warehouse transfer history and printed records

Managers and owners can open **Warehouse → Transfer History** to review transfers
from the shared warehouse to branch stock. This register is shared across branches,
just like the existing warehouse workflow; changing the active branch is not a
permission boundary for managers.

## Finding and printing a batch record

- Browse the paginated register grouped by transfer batch instead of one row per
  product. Multi-item bulk transfers appear as a single batch row that expands to
  show all line items; single-product transfers appear as one-line batches.
- Narrow the register by destination branch, UTC date range, or transfer
  reference/batch/product/SKU search. History timestamps are displayed in the
  browser's local time; the printed document explicitly labels UTC. Clear filters
  to return to the full register.
- Each accepted transfer batch has a stable `WT-` reference. Use **Print** on its
  row to print an A4 transfer document or choose the browser's **Save as PDF**
  destination.
- The printout uses the branch's configured brand letterhead and includes the
  transfer reference, UTC date, shared warehouse, destination branch, operator,
  batch summary, itemized product table (product, category, SKU/code/barcode,
  lot/batch, quantity, unit, and physical count column), totals, notes, and
  dispatch/receive/authorization signature lines.
- Reprinting only reads the saved transfer batch. It never moves stock or posts
  another accounting transaction. The browser/PWA uses the application's existing
  hidden print-frame flow.

## Digital record retention

New transfers capture product, destination, and operator labels when accepted.
Later catalog renames do not rewrite those historical labels. Product deletion
detaches its live link rather than deleting the transfer evidence. Retry ledgers
remain separate and are not removed: retrying the same accepted request must not
move stock again.

Existing transfers are backfilled once with the best information still available
at upgrade time. Past names that were already changed, and transfer rows already
deleted by older versions, cannot be reconstructed by this upgrade. Back up the
database alongside other business records; a printed copy is not a database backup.

## Rollout

See `D:\pos\POS_System_by_Thuta\MIGRATION_NOTES.md` for the transfer-history schema
upgrade precautions. A Git push is not a production deployment or a printer test.