"""Unit tests for bulk quantity & selection controls across GRN, Warehouse Transfer,
Barcode Labels, Edit Purchase Order, and Return/Exchange modals."""

import shutil

import pytest

from test_inventory_paging_javascript import HARNESS, run_js


pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is required")


def test_grn_receive_all_remaining_bulk_qty_cap_and_reset():
    run_js(
        (
            "setReceivePurchaseOrderToolbarDisabled",
            "updateReceivePurchaseOrderSummary",
            "selectAllReceivePurchaseOrderItems",
            "fillReceivePurchaseOrderRemaining",
            "applyBulkReceivePurchaseOrderQuantity",
            "resetReceivePurchaseOrderQuantities",
        ),
        r"""
function makeRow(remaining, disabled = false) {
  const cb = {checked: false, disabled: disabled || remaining <= 0};
  const qty = {value: '0', disabled, max: String(remaining), dataset: {remaining: String(remaining)}};
  return {querySelector: sel => sel === '.receive-item-select' ? cb : sel === '.receive-item-qty' ? qty : null};
}
const rows = [makeRow(10), makeRow(4), makeRow(20)];
document.querySelectorAll = () => rows;

updateReceivePurchaseOrderSummary();
assert.equal(elements['receive-po-apply-qty'].textContent, 'Apply to all (3)');
assert.equal(elements['receive-po-summary'].textContent, '0 of 3 lines · Total receiving: 0');

// Receive all remaining fills every row to its remaining max.
fillReceivePurchaseOrderRemaining();
assert.deepEqual(rows.map(r => r.querySelector('.receive-item-qty').value), ['10', '4', '20']);
assert.equal(elements['receive-po-summary'].textContent, '3 of 3 lines · Total receiving: 34');

// Reset to 0 clears all rows.
resetReceivePurchaseOrderQuantities();
assert.deepEqual(rows.map(r => r.querySelector('.receive-item-qty').value), ['0', '0', '0']);

// Select rows 0 and 1, apply qty 8 -> row 0 gets 8, row 1 capped at 4, row 2 stays 0.
selectAllReceivePurchaseOrderItems(true);
rows[2].querySelector('.receive-item-select').checked = false;
updateReceivePurchaseOrderSummary();
assert.equal(elements['receive-po-apply-qty'].textContent, 'Apply to selected (2)');
document.getElementById('receive-po-bulk-qty').value = '8';
applyBulkReceivePurchaseOrderQuantity();
assert.deepEqual(rows.map(r => r.querySelector('.receive-item-qty').value), ['8', '4', '0']);

// Retry mode disables all toolbar controls.
setReceivePurchaseOrderToolbarDisabled(true);
assert.equal(elements['receive-po-fill-remaining'].disabled, true);
assert.equal(elements['receive-po-apply-qty'].disabled, true);
""",
        HARNESS,
    )


def test_warehouse_bulk_transfer_fill_max_and_capped_bulk_qty():
    run_js(
        (
            "updateWarehouseBulkSummary",
            "fillWarehouseBulkTransferMax",
            "applyWarehouseBulkQuantity",
        ),
        r"""
globalThis.warehouseBulkDraft = [
  {view: {availableQty: 12}},
  {view: {availableQty: 5}},
  {view: {availableQty: 30}},
];
const table = document.getElementById('warehouse-bulk-items');
[12, 5, 30].forEach(avail => {
  const row = new Element('tr');
  const input = new Element('input');
  input.value = '1';
  input.disabled = false;
  input.dataset.availableQty = String(avail);
  row.querySelector = () => input;
  table.appendChild(row);
});

updateWarehouseBulkSummary();
assert.equal(elements['warehouse-bulk-summary'].textContent, '3 items · Total qty: 3');

fillWarehouseBulkTransferMax();
assert.deepEqual(table.children.map(r => r.querySelector('input').value), ['12', '5', '30']);
assert.equal(elements['warehouse-bulk-summary'].textContent, '3 items · Total qty: 47');

document.getElementById('warehouse-bulk-qty-all').value = '10';
applyWarehouseBulkQuantity();
assert.deepEqual(table.children.map(r => r.querySelector('input').value), ['10', '5', '10']);
assert.equal(elements['warehouse-bulk-summary'].textContent, '3 items · Total qty: 25');
""",
        HARNESS,
    )


def test_barcode_labels_bulk_qty_match_stock_and_clear_selection():
    run_js(
        (
            "updateBarcodeLabelSummary",
            "applyBulkBarcodeQuantity",
            "matchBarcodeQuantitiesToStock",
            "clearBarcodeSelections",
        ),
        r"""
globalThis.barcodeSelectedRows = new Map();
globalThis.updateBarcodeSelectAllState = () => {};
function makeBarcodeRow(id, stock) {
  const cb = {checked: true};
  const qty = {value: '1', dataset: {stock: String(stock)}};
  return {querySelector: sel => sel === '.product-checkbox' ? cb : sel === '.barcode-qty' ? qty : null};
}
const r1 = makeBarcodeRow('1', 8);
const r2 = makeBarcodeRow('2', 0);
const r3 = makeBarcodeRow('3', 15);
barcodeSelectedRows.set('1', r1);
barcodeSelectedRows.set('2', r2);
barcodeSelectedRows.set('3', r3);

updateBarcodeLabelSummary();
assert.equal(elements['barcode-apply-qty'].disabled, false);
assert.equal(elements['barcode-apply-qty'].textContent, 'Apply to selected (3)');
assert.equal(elements['barcode-selection-summary'].textContent, '3 selected · Total labels: 3');

document.getElementById('barcode-bulk-qty').value = '5';
applyBulkBarcodeQuantity();
assert.deepEqual([r1, r2, r3].map(r => r.querySelector('.barcode-qty').value), ['5', '5', '5']);
assert.equal(elements['barcode-selection-summary'].textContent, '3 selected · Total labels: 15');

// Match stock sets stock >= 1 and leaves 0-stock row unchanged.
matchBarcodeQuantitiesToStock();
assert.deepEqual([r1, r2, r3].map(r => r.querySelector('.barcode-qty').value), ['8', '5', '15']);
assert.equal(elements['barcode-selection-summary'].textContent, '3 selected · Total labels: 28');

clearBarcodeSelections();
assert.equal(barcodeSelectedRows.size, 0);
assert.equal(r1.querySelector('.product-checkbox').checked, false);
assert.equal(elements['barcode-apply-qty'].disabled, true);
assert.equal(elements['barcode-selection-summary'].textContent, '0 selected');
""",
        HARNESS,
    )


def test_edit_po_bulk_qty_selection_removal_and_locked_guard():
    run_js(
        (
            "updateEditPurchaseOrderSummary",
            "selectAllEditPurchaseOrderLines",
            "applyBulkEditPurchaseOrderQuantity",
            "removeSelectedEditPurchaseOrderLines",
        ),
        r"""
globalThis.editingPurchaseOrder = {id: 1, linesLocked: false};
globalThis.recordManagementSaving = false;
function makeLine(qty, cost) {
  const fields = {
    '.edit-po-select': {checked: false, disabled: false},
    '.edit-po-quantity': {value: String(qty), disabled: false},
    '.edit-po-cost': {value: String(cost), disabled: false},
  };
  return {removed: false, querySelector: sel => fields[sel], remove() { this.removed = true; }};
}
const lines = [makeLine(2, 5), makeLine(3, 10), makeLine(1, 4)];
document.querySelectorAll = () => lines.filter(l => !l.removed);

updateEditPurchaseOrderSummary();
assert.equal(elements['edit-po-apply-qty'].textContent, 'Apply to all (3)');
assert.ok(elements['edit-po-summary'].textContent.includes('3 lines'));

selectAllEditPurchaseOrderLines(true);
lines[2].querySelector('.edit-po-select').checked = false;
updateEditPurchaseOrderSummary();
assert.equal(elements['edit-po-apply-qty'].textContent, 'Apply to selected (2)');

document.getElementById('edit-po-bulk-qty').value = '12';
applyBulkEditPurchaseOrderQuantity();
assert.deepEqual(lines.map(l => l.querySelector('.edit-po-quantity').value), ['12', '12', '1']);

removeSelectedEditPurchaseOrderLines();
assert.equal(lines.filter(l => !l.removed).length, 1);

// Locked PO ignores bulk mutations and disables toolbar.
editingPurchaseOrder.linesLocked = true;
updateEditPurchaseOrderSummary();
assert.equal(elements['edit-po-apply-qty'].disabled, true);
document.getElementById('edit-po-bulk-qty').value = '99';
applyBulkEditPurchaseOrderQuantity();
assert.equal(lines[2].querySelector('.edit-po-quantity').value, '1');
""",
        HARNESS,
    )


def test_return_exchange_fill_full_qty():
    run_js(
        ("fillAllReturnQuantities",),
        r"""
let refreshed = 0;
globalThis.refreshReturnExchangeSummary = () => { refreshed++; };
function makeReturnRow(maxQty) {
  const select = {selectedOptions: [{dataset: {maxQty: String(maxQty)}}]};
  const qty = {value: '1', max: String(maxQty)};
  return {querySelector: sel => sel === '.return-item-select' ? select : sel === '.return-item-qty' ? qty : null};
}
const rows = [makeReturnRow(6), makeReturnRow(3)];
document.querySelectorAll = () => rows;

fillAllReturnQuantities();
assert.deepEqual(rows.map(r => r.querySelector('.return-item-qty').value), ['6', '3']);
assert.equal(refreshed, 1);
""",
        HARNESS,
    )
