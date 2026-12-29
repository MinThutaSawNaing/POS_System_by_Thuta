"""Run the purchase-order bulk picker and its real line builder in Node."""

import shutil

import pytest

from test_inventory_paging_javascript import HARNESS, run_js as run_inventory_js
from test_purchase_order_modal_javascript import CREATE_FUNCTIONS, run_po_js


pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is required")

PICKER = (
    "inventoryIdentity", "loadPurchaseOrderProducts", "renderPurchaseOrderProducts",
    "updatePurchaseOrderProductCount", "selectPurchaseOrderProducts",
    "selectAllPurchaseOrderProducts", "addSelectedPurchaseOrderProducts",
)
CATEGORY_PICKER = PICKER + (
    "poCategoryById", "poCategoryChildren", "poCategoryChain",
    "buildPurchaseOrderCategoryChip", "renderPurchaseOrderCategoryChips",
    "loadPurchaseOrderCategories", "setPurchaseOrderCategoryFilter",
)
BRANCH_PICKER = CATEGORY_PICKER + (
    "renderPurchaseOrderBranchFilter", "setPurchaseOrderBranchFilter",
    "preparePurchaseOrderModal",
)
SETUP = r"""
const poProductPicker = {selected:new Map(), items:[], sequence:0, controller:null,
  identity:inventoryIdentity(), branchId:null, hasMore:false, loadingMore:false,
  categories:[], categoryId:null,
  categorySequence:0, categoryController:null};
let purchaseOrderSaving = false, authorized = true;
function requireCapability() { return authorized; }
const first = {id:1, name:'Coffee <dark>', branch_name:'One', price:7, cost:3.25};
const second = {id:2, name:'Tea', branch_name:'Two', price:4, cost:1.50};
"""


def run_js(names, script, harness=HARNESS):
    return run_inventory_js(tuple(dict.fromkeys(("inventoryIdentity",) + names)), script, harness + SETUP)


def test_selection_survives_search_and_select_results_then_clears():
    run_js(PICKER, r"""
const load = loadPurchaseOrderProducts();
assert.equal(new URL(pending[0].url, 'https://test').searchParams.get('limit'), '50');
reply(0, [first]); await load;
let label = elements['po-products-results'].children[0];
const titleRow = label.children[1].children[0];
assert.equal(titleRow.children[0].textContent, 'Coffee <dark>');
assert.equal(titleRow.children[1].textContent, 'One');
assert.equal(label.children[2].children[1].textContent, '$3.25');
assert.equal(label.className.includes('is-selected'), false);
label.children[0].checked = true; label.children[0].emit('change');
assert.equal(label.className.includes('is-selected'), true);
assert.equal(elements['po-products-add'].textContent, 'Add selected (1)');
elements['po-products-search'].value = ' Tea ';
const next = loadPurchaseOrderProducts();
assert.equal(new URL(pending[1].url, 'https://test').searchParams.get('q'), 'Tea');
reply(1, [second]); await next;
selectPurchaseOrderProducts(true);
assert.deepEqual([...poProductPicker.selected.keys()], ['1','2']);
elements['po-products-results'].children[0].children[0].checked = false;
elements['po-products-results'].children[0].children[0].emit('change');
assert.deepEqual([...poProductPicker.selected.keys()], ['1']);
poProductPicker.items = [first]; renderPurchaseOrderProducts();
assert.equal(elements['po-products-results'].children[0].children[0].checked, true);
assert.equal(elements['po-products-results'].children[0].className.includes('is-selected'), true);
selectPurchaseOrderProducts(false);
assert.equal(elements['po-products-add'].disabled, true);
""")


def test_load_more_appends_next_page_and_preserves_selections():
    run_js(PICKER, r"""
const page1 = Array.from({length: 50}, (_, i) => ({
  id: i + 1, name: `Item ${i + 1}`, branch_name: 'Main', price: 10, cost: 4.5, stock: i === 0 ? 2 : 20,
}));
const page2 = [
  {id: 51, name: 'Item 51', branch_name: 'North', price: 12, cost: 6, stock: 8},
  {id: 52, name: 'Item 52', branch_name: 'South', price: 15, cost: 7.25, stock: 0},
];
const initial = loadPurchaseOrderProducts();
assert.equal(new URL(pending[0].url, 'https://test').searchParams.get('limit'), '50');
assert.equal(new URL(pending[0].url, 'https://test').searchParams.has('offset'), false);
reply(0, page1); await initial;
assert.equal(poProductPicker.items.length, 50);
assert.equal(poProductPicker.hasMore, true);
assert.equal(elements['po-products-load-more'].hidden, false);

// Check item #1 before loading more.
elements['po-products-results'].children[0].children[0].checked = true;
elements['po-products-results'].children[0].children[0].emit('change');
assert.deepEqual([...poProductPicker.selected.keys()], ['1']);

const more = loadPurchaseOrderProducts(true);
const moreUrl = new URL(pending[1].url, 'https://test');
assert.equal(moreUrl.searchParams.get('limit'), '50');
assert.equal(moreUrl.searchParams.get('offset'), '50');
reply(1, page2); await more;

assert.equal(poProductPicker.items.length, 52);
assert.equal(poProductPicker.hasMore, false);
assert.equal(elements['po-products-load-more'].hidden, true);
assert.equal(elements['po-products-results'].children.length, 52);
assert.equal(elements['po-products-results'].children[0].children[0].checked, true);
assert.equal(elements['po-products-status'].textContent, '52 results');
""")


def test_select_all_loads_remaining_pages_for_active_filter_and_selects_all():
    run_js(PICKER, r"""
poProductPicker.branchId = 3;
const page1 = Array.from({length: 50}, (_, i) => ({
  id: i + 1, name: `Item ${i + 1}`, branch_name: 'Main', price: 10, cost: 4.5,
}));
const page2 = Array.from({length: 12}, (_, i) => ({
  id: 51 + i, name: `Item ${51 + i}`, branch_name: 'Main', price: 10, cost: 4.5,
}));
const initial = loadPurchaseOrderProducts();
reply(0, page1); await initial;
assert.equal(poProductPicker.items.length, 50);
assert.equal(poProductPicker.hasMore, true);

const selectAll = selectAllPurchaseOrderProducts();
assert.equal(elements['po-products-select-all'].disabled, true);
const nextUrl = new URL(pending[1].url, 'https://test');
assert.equal(nextUrl.searchParams.get('limit'), '50');
assert.equal(nextUrl.searchParams.get('offset'), '50');
assert.equal(nextUrl.searchParams.get('branch_id'), '3');
reply(1, page2); await selectAll;

assert.equal(poProductPicker.items.length, 62);
assert.equal(poProductPicker.selected.size, 62);
assert.equal(poProductPicker.hasMore, false);
assert.equal(elements['po-products-select-all'].disabled, false);
assert.equal(elements['po-products-add'].textContent, 'Add selected (62)');
assert.equal(elements['po-products-status'].textContent, 'Selected all 62 matching products.');
""")


def test_default_qty_and_bulk_item_selection_quantity_and_removal():
    run_js(
        PICKER + (
            "updatePurchaseOrderItemsSummary",
            "selectAllPurchaseOrderItems",
            "applyBulkPurchaseOrderQuantity",
            "removeSelectedPurchaseOrderItems",
        ),
        r"""
function makeRow(product, qty, cost) {
  const fields = {
    '.po-item-select': {checked: false},
    '.po-item-product': {value: String(product)},
    '.po-item-qty': {value: String(qty)},
    '.po-item-cost': {value: String(cost)},
  };
  return {
    removed: false,
    classList: {classes: new Set(), toggle(name, on) { on ? this.classes.add(name) : this.classes.delete(name); }},
    querySelector(sel) { return fields[sel]; },
    remove() { this.removed = true; },
  };
}

// 1. Default qty is passed when adding selected products; invalid default qty is rejected.
const added = [];
globalThis.addPurchaseOrderItemRow = (product, qty) => added.push([product.id, qty]);
document.querySelectorAll = () => [];
poProductPicker.selected.set('1', first);
poProductPicker.selected.set('2', second);
document.getElementById('po-products-default-qty').value = '0';
addSelectedPurchaseOrderProducts();
assert.equal(added.length, 0);
assert.equal(poProductPicker.selected.size, 2);

document.getElementById('po-products-default-qty').value = '15';
addSelectedPurchaseOrderProducts();
assert.deepEqual(added, [[1, 15], [2, 15]]);

// 2. Bulk item selection, bulk qty apply (to all vs selected), and remove selected.
let rows = [makeRow(1, 15, 3.25), makeRow(2, 15, 1.50), makeRow(3, 5, 2.00)];
document.querySelectorAll = () => rows.filter(r => !r.removed);

updatePurchaseOrderItemsSummary();
assert.equal(elements['po-items-apply-qty'].textContent, 'Apply to all (3)');
assert.equal(elements['po-items-clear-selection'].disabled, true);
assert.equal(elements['po-items-remove-selected'].disabled, true);
assert.ok(elements['po-items-summary'].textContent.includes('3 items'));

// With none selected, Apply qty updates all rows.
document.getElementById('po-items-bulk-qty').value = '10';
applyBulkPurchaseOrderQuantity();
assert.deepEqual(rows.map(r => r.querySelector('.po-item-qty').value), ['10', '10', '10']);

// Select all items, then uncheck the 3rd, and apply qty 25 only to the 2 selected.
selectAllPurchaseOrderItems(true);
assert.equal(elements['po-items-apply-qty'].textContent, 'Apply to selected (3)');
rows[2].querySelector('.po-item-select').checked = false;
updatePurchaseOrderItemsSummary();
assert.equal(elements['po-items-apply-qty'].textContent, 'Apply to selected (2)');

document.getElementById('po-items-bulk-qty').value = '25';
applyBulkPurchaseOrderQuantity();
assert.deepEqual(rows.map(r => r.querySelector('.po-item-qty').value), ['25', '25', '10']);

// Remove selected removes only the 2 checked rows.
removeSelectedPurchaseOrderItems();
assert.equal(rows.filter(r => !r.removed).length, 1);
assert.equal(rows[2].removed, false);

// Clearing selection works cleanly.
selectAllPurchaseOrderItems(true);
selectAllPurchaseOrderItems(false);
assert.equal(rows[2].querySelector('.po-item-select').checked, false);
""",
    )


def test_bulk_added_rows_use_lazy_remote_select_without_firing_requests():
    run_js(("makeRemoteInventorySelect",), r"""
const parent = new Element('div');
const select = new Element('select');
const opt = new Element('option');
opt.value = '42';
opt.textContent = 'Bulk Product';
select.appendChild(opt);
select.value = '42';
parent.appendChild(select);
makeRemoteInventorySelect(select, '/api/purchase_orders/products', 'Purchase product', true, true);
assert.equal(pending.length, 0);
""")


def test_late_failed_and_wrong_branch_searches_do_not_replace_results_or_selection():
    run_js(PICKER, r"""
poProductPicker.selected.set('1', first);
const old = loadPurchaseOrderProducts();
const newer = loadPurchaseOrderProducts();
assert.equal(pending[0].init.signal.aborted, true);
reply(1, [second]); await newer;
reply(0, [first]); await old;
assert.equal(poProductPicker.items[0].id, 2);
const failed = loadPurchaseOrderProducts(); reply(2, {}, 500); await failed;
assert.ok(elements['po-products-status'].textContent.includes('Search failed'));
assert.equal(poProductPicker.selected.size, 1);
const wrongBranch = loadPurchaseOrderProducts(); currentBranch = {id:4};
reply(3, [first]); await wrongBranch;
assert.equal(poProductPicker.items.length, 0);
""")


def test_bulk_add_skips_duplicates_removes_only_untouched_rows_and_guards_writes():
    run_js(PICKER, r"""
function row(product='', qty='', cost='') {
  return {fields:{'.po-item-product':{value:product}, '.po-item-qty':{value:qty}, '.po-item-cost':{value:cost}},
    removed:false, querySelector(key){return this.fields[key]}, remove(){this.removed=true}};
}
const existing = row('1', '8', '9.75'), blank = row(), partial = row('', '4');
document.querySelectorAll = () => [existing, blank, partial];
const added = [];
globalThis.addPurchaseOrderItemRow = product => added.push(product);
poProductPicker.selected.set('1', first); poProductPicker.selected.set('2', second);
purchaseOrderSaving = true; addSelectedPurchaseOrderProducts();
purchaseOrderSaving = false; authorized = false; addSelectedPurchaseOrderProducts();
authorized = true; currentBranch = {id:4}; addSelectedPurchaseOrderProducts();
assert.equal(added.length, 0); assert.equal(poProductPicker.selected.size, 2);
currentBranch = {id:3}; addSelectedPurchaseOrderProducts();
assert.deepEqual(added, [second]);
assert.equal(blank.removed, true); assert.equal(partial.removed, false);
assert.equal(existing.fields['.po-item-qty'].value, '8');
assert.equal(poProductPicker.selected.size, 0);
assert.equal(elements['po-products-add'].disabled, true);
""")


def test_real_bulk_line_builder_sets_product_quantity_and_cost_and_keeps_manual_entry():
    run_js(("addPurchaseOrderItemRow",), r"""
const created = [];
document.createElement = tag => {
  const element = new Element(tag);
  if (tag === 'div') {
    element.fields = {};
    element.querySelector = key => element.fields[key] ||= new Element();
  }
  return element;
};
globalThis.makeRemoteInventorySelect = (select, endpoint, label, product) => {
  created.push({select, endpoint, product});
};
addPurchaseOrderItemRow({id:9, name:'Product', branch_name:'Branch', price:5, cost:2.75});
const row = elements['po-items-container'].children[0];
assert.equal(row.querySelector('.po-item-product').value, '9');
assert.equal(row.querySelector('.po-item-product').children[0].dataset.unitCost, '2.75');
assert.equal(row.querySelector('.po-item-qty').value, '1');
assert.equal(row.querySelector('.po-item-cost').value, '2.75');
assert.equal(created[0].endpoint, '/api/purchase_orders/products');
const select = row.querySelector('.po-item-product');
select.children[0].dataset.unitCost = '4.50'; select.emit('change');
assert.equal(row.querySelector('.po-item-cost').value, '4.50');
addPurchaseOrderItemRow();
assert.equal(elements['po-items-container'].children[1].querySelector('.po-item-qty').value, '');
""", HARNESS)


def test_reopening_order_resets_the_bulk_picker():
    run_js(PICKER + ("preparePurchaseOrderModal",), r"""
let manualRows = 0, resets = 0;
globalThis.addPurchaseOrderItemRow = () => {manualRows++};
globalThis.setPurchaseOrderSaving = value => {purchaseOrderSaving=value};
globalThis.makeRemoteInventorySelect = () => ({reset(){resets++}});
poProductPicker.selected.set('1', first);
elements['po-products-search'] = new Element(); elements['po-products-search'].value = 'old';
elements['po-supplier-id'] = new Element(); elements['po-supplier-id'].remoteLookup = {};
preparePurchaseOrderModal();
assert.equal(poProductPicker.selected.size, 0);
assert.equal(elements['po-products-search'].value, '');
assert.equal(manualRows, 1); assert.equal(resets, 1);
reply(0, []); await tick();
""")


def test_save_sends_multiple_lines_together_with_their_edited_quantities_and_costs():
    out = run_po_js(r"""
document.querySelectorAll = () => [
  {querySelector: key => field(key === '.po-item-product' ? '3' : key === '.po-item-qty' ? '6' : '4.50')},
  {querySelector: key => field(key === '.po-item-product' ? '9' : key === '.po-item-qty' ? '2' : '7.25')},
];
let payload;
respond = async (url, options) => {
  payload = JSON.parse(options.body);
  return {ok:true, json:async () => ({success:true})};
};
savePurchaseOrder(); await new Promise(resolve => setTimeout(resolve, 0));
console.log(JSON.stringify({payload, requests:requestCount}));
""", CREATE_FUNCTIONS)
    assert out["requests"] == 1
    assert out["payload"]["items"] == [
        {"product_id": 3, "ordered_qty": 6, "unit_cost": 4.5},
        {"product_id": 9, "ordered_qty": 2, "unit_cost": 7.25},
    ]


def test_category_chips_drill_down_filter_and_preserve_selections():
    run_js(CATEGORY_PICKER, r"""
const loadCats = loadPurchaseOrderCategories();
assert.equal(pending[0].url, '/api/categories?active_only=true&counts=false');
reply(0, [
  {id:10, name:'Drinks', path:'Drinks', color:'#0088ff', parent_id:null},
  {id:11, name:'Cold Drinks', path:'Drinks / Cold Drinks', color:'', parent_id:10},
  {id:20, name:'Snacks', path:'Snacks', color:'not-a-hex', parent_id:null},
]);
await loadCats;
const bar = elements['po-products-category-chips'];
assert.equal(bar.hidden, false);
assert.deepEqual(bar.children.map(c => c.children.find(n => n.tagName === 'SPAN' && n.textContent)?.textContent),
  ['All products', 'Drinks', 'Snacks']);
assert.equal(bar.children[0].attributes['aria-pressed'], 'true');

poProductPicker.selected.set('1', first);
document.getElementById('po-products-search').value = 'stale';
bar.children[1].emit('click');
assert.equal(poProductPicker.categoryId, 10);
assert.equal(elements['po-products-search'].value, '');
const drinksUrl = new URL(pending[1].url, 'https://test');
assert.equal(drinksUrl.searchParams.get('category_id'), '10');
assert.equal(drinksUrl.searchParams.get('q'), '');
reply(1, [second]); await tick();
assert.equal(poProductPicker.selected.has('1'), true);
selectPurchaseOrderProducts(true);
assert.deepEqual([...poProductPicker.selected.keys()], ['1', '2']);

// Breadcrumb + child level: All products, Drinks (active), Cold Drinks
assert.equal(bar.children.length, 3);
assert.ok(bar.children[1].className.includes('is-active'));
bar.children[2].emit('click');
assert.equal(poProductPicker.categoryId, 11);
assert.equal(new URL(pending[2].url, 'https://test').searchParams.get('category_id'), '11');
reply(2, []); await tick();
assert.ok(bar.children[1].className.includes('is-trail'));
assert.ok(bar.children[2].className.includes('is-active'));
assert.equal(bar.children[3].textContent, 'No deeper subcategories');

// Typing search while category is active sends both q and category_id.
elements['po-products-search'].value = 'Cola';
const combined = loadPurchaseOrderProducts();
const combinedUrl = new URL(pending[3].url, 'https://test');
assert.equal(combinedUrl.searchParams.get('q'), 'Cola');
assert.equal(combinedUrl.searchParams.get('category_id'), '11');
reply(3, []); await combined;

// Clicking All products resets category_id while preserving selected items.
bar.children[0].emit('click');
assert.equal(poProductPicker.categoryId, null);
assert.equal(new URL(pending[4].url, 'https://test').searchParams.has('category_id'), false);
reply(4, [first, second]); await tick();
assert.deepEqual([...poProductPicker.selected.keys()], ['1', '2']);
""")


def test_reusable_category_chip_filter_drills_down_clears_search_and_resets_on_branch_change():
    run_js(("createCategoryChipFilter",), r"""
const changes = [];
const filter = createCategoryChipFilter({
  barId: 'shared-category-chips',
  searchInputId: 'shared-search',
  onChange: (id) => changes.push(id),
});
const load = filter.load();
assert.equal(pending[0].url, '/api/categories?active_only=true&counts=false');
reply(0, [
  {id:30, name:'Beverages', path:'Beverages', color:'#123456', parent_id:null},
  {id:31, name:'Tea', path:'Beverages / Tea', color:'', parent_id:30},
]);
await load;
const bar = elements['shared-category-chips'];
assert.equal(bar.hidden, false);
assert.equal(bar.children.length, 2);

document.getElementById('shared-search').value = 'old query';
bar.children[1].emit('click');
assert.equal(filter.categoryId, 30);
assert.equal(document.getElementById('shared-search').value, '');
assert.deepEqual(changes, [30]);
assert.equal(bar.children.length, 3);

bar.children[2].emit('click');
assert.equal(filter.categoryId, 31);
assert.deepEqual(changes, [30, 31]);

// Switching branches automatically invalidates the branch-local category ID.
currentBranch = {id: 99};
assert.equal(filter.categoryId, null);
filter.reset();
assert.equal(filter.categoryId, null);
""")


def test_branch_filter_supports_all_current_and_selected_branch_and_preserves_selection():
    run_js(BRANCH_PICKER, r"""
currentBranch = {id: 3, name: 'Main Store'};
globalThis.branchesList = [
  {id: 3, name: 'Main Store', is_active: true},
  {id: 7, name: 'Airport Branch', is_active: true},
  {id: 9, name: 'Closed Branch', is_active: false},
];
poProductPicker.identity = inventoryIdentity();

renderPurchaseOrderBranchFilter();
const allBtn = elements['po-products-branch-all'];
const currentBtn = elements['po-products-branch-current'];
const select = elements['po-products-branch-select'];

assert.equal(allBtn.attributes['aria-pressed'], 'true');
assert.equal(currentBtn.attributes['aria-pressed'], 'false');
assert.equal(currentBtn.children[1].textContent, 'Current branch: Main Store');
assert.deepEqual(select.children.map(o => [o.value, o.textContent]), [
  ['all', 'All Branches'],
  ['3', 'Main Store (Current)'],
  ['7', 'Airport Branch'],
]);
assert.equal(select.value, 'all');

// Keep a checked selection and active category before switching branches.
poProductPicker.selected.set('1', first);
poProductPicker.categoryId = 10;

// Filter to current branch.
setPurchaseOrderBranchFilter('current');
assert.equal(poProductPicker.branchId, 3);
assert.equal(poProductPicker.categoryId, null);
assert.equal(allBtn.attributes['aria-pressed'], 'false');
assert.equal(currentBtn.attributes['aria-pressed'], 'true');
assert.equal(select.value, '3');
assert.equal(new URL(pending[0].url, 'https://test').searchParams.get('branch_id'), '3');
assert.equal(new URL(pending[1].url, 'https://test').searchParams.get('branch_id'), '3');
reply(0, []); reply(1, [first]); await tick();
assert.equal(poProductPicker.selected.has('1'), true);

// Filter to a specific other branch via dropdown.
setPurchaseOrderBranchFilter('7');
assert.equal(poProductPicker.branchId, 7);
assert.equal(allBtn.attributes['aria-pressed'], 'false');
assert.equal(currentBtn.attributes['aria-pressed'], 'false');
assert.equal(select.value, '7');
assert.equal(new URL(pending[2].url, 'https://test').searchParams.get('branch_id'), '7');
assert.equal(new URL(pending[3].url, 'https://test').searchParams.get('branch_id'), '7');
reply(2, []); reply(3, [second]); await tick();
assert.equal(poProductPicker.selected.has('1'), true);

// Switch back to All Branches (default).
setPurchaseOrderBranchFilter('all');
assert.equal(poProductPicker.branchId, null);
assert.equal(allBtn.attributes['aria-pressed'], 'true');
assert.equal(currentBtn.attributes['aria-pressed'], 'false');
assert.equal(select.value, 'all');
assert.equal(new URL(pending[4].url, 'https://test').searchParams.has('branch_id'), false);
assert.equal(new URL(pending[5].url, 'https://test').searchParams.has('branch_id'), false);
reply(4, []); reply(5, [first, second]); await tick();
assert.equal(poProductPicker.selected.has('1'), true);

// Reopening the modal resets back to All Branches.
setPurchaseOrderBranchFilter('7');
reply(6, []); reply(7, []); await tick();
assert.equal(poProductPicker.branchId, 7);
globalThis.addPurchaseOrderItemRow = () => {};
globalThis.setPurchaseOrderSaving = () => {};
globalThis.makeRemoteInventorySelect = () => ({reset(){}});
elements['po-supplier-id'] = new Element();
preparePurchaseOrderModal();
assert.equal(poProductPicker.branchId, null);
assert.equal(allBtn.attributes['aria-pressed'], 'true');
assert.equal(select.value, 'all');
reply(8, []); reply(9, []); await tick();
""")