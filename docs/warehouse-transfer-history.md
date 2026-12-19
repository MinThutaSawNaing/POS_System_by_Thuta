# Warehouse transfer history and printed records

Managers and owners can open **Warehouse → Transfer History** to review transfers
from the shared warehouse to branch stock. This register is shared across branches,
just like the existing warehouse workflow; changing the active branch is not a
permission boundary for managers.

## Finding and printing a record

- Browse the paginated register instead of only the latest 50 transfers.
- Narrow it by destination branch, UTC date range, or transfer
  reference/product/batch search. History timestamps are displayed in the
  browser's local time; the printed record explicitly labels UTC. Clear filters
  to return to the full register.
- Each accepted transfer has a stable `WT-` reference. Use **Print** on its row to
  print a physical record or choose the browser's **Save as PDF** destination.
- The printout identifies the transfer, date, shared warehouse, destination,
  product and identifiers, category, unit, quantity, batch, operator, and notes.
  Signature lines allow the dispatching and receiving staff to sign the paper.
- Reprinting only reads the saved transfer. It never moves stock or posts another
  accounting transaction. The browser/PWA uses the application's existing hidden
  print-frame flow.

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