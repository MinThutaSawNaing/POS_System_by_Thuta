"""Regression coverage for the Products management table and page requests."""

from pathlib import Path
from html.parser import HTMLParser
import re
import shutil
import subprocess

import pytest

from test_offline_sync_javascript import _function, _run_node_script


SOURCE = (Path(__file__).parent / 'templates' / 'dashboard.html').read_text(encoding='utf-8')


def run_products_script(script):
    try:
        return _run_node_script(script)
    except subprocess.CalledProcessError as error:
        pytest.fail(error.stdout + error.stderr)


def test_product_table_is_an_accessible_independent_scroll_region():
    class Regions(HTMLParser):
        def __init__(self):
            super().__init__()
            self.divs = []
            self.elements = {}

        def handle_starttag(self, tag, attributes):
            attrs = dict(attributes)
            if attrs.get('id'):
                self.elements[attrs['id']] = (attrs, list(self.divs))
            if tag == 'div':
                self.divs.append(attrs.get('id'))

        def handle_endtag(self, tag):
            if tag == 'div':
                self.divs.pop()

    regions = Regions()
    # Only parse the Products section: unrelated template branches contain
    # mutually exclusive markup that is not a single rendered DOM tree.
    section = SOURCE.split('<!-- Products Section -->', 1)[1].split('<!-- Categories Section -->', 1)[0]
    regions.feed(section)
    attrs, _ = regions.elements['products-table-scroll']
    assert 'products-table-scroll' in attrs['class'].split()
    assert attrs['role'] == 'region'
    assert attrs['aria-label'] == 'Product list'
    assert attrs['tabindex'] == '0'
    assert 'products-table-scroll' in regions.elements['products-table'][1]
    assert 'products-table-scroll' not in regions.elements['products-search'][1]
    assert 'products-table-scroll' not in regions.elements['products-pagination'][1]
    scroll_css = re.search(r'\.products-table-scroll\s*\{([^}]+)\}', SOURCE).group(1)
    assert 'max-height:' in scroll_css
    assert 'overflow: auto;' in scroll_css
    assert 'overscroll-behavior: contain;' in scroll_css
    assert 'scrollbar-gutter: stable;' in scroll_css
    header_css = re.search(r'\.products-table-scroll thead th\s*\{([^}]+)\}', SOURCE).group(1)
    assert 'position: sticky;' in header_css
    assert 'top: 0;' in header_css


def test_catalog_scope_comes_between_search_and_actions():
    section = SOURCE.split('<!-- Products Section -->', 1)[1].split('<!-- Branch Inventory Section -->', 1)[0]
    assert section.index('id="products-search-hint"') < section.index('id="products-catalog-scope"') < section.index('id="products-branch-actions"')
    assert 'Total Current Products: <strong id="products-total-count">' in section


@pytest.mark.skipif(shutil.which('node') is None, reason='Node.js is required')
def test_product_total_ignores_an_older_scope_response():
    helper = _function(SOURCE, 'loadProductTotal')
    result = run_products_script(r"""
const assert = require('node:assert/strict');
const count = {dataset: {}, textContent: '—'};
const document = {getElementById: () => count};
const pending = [];
function fetch(url) { return new Promise(resolve => pending.push({url, resolve})); }
function reply(index, total) { pending[index].resolve({ok: true, json: async () => ({total_products: total})}); }
""" + helper + r"""
(async () => {
  let selected = 'all';
  const old = loadProductTotal(true, () => selected === 'all');
  selected = 'current';
  const latest = loadProductTotal(false, () => selected === 'current');
  assert.deepEqual(pending.map(r => r.url), ['/api/products/summary?catalog_scope=all', '/api/products/summary']);
  reply(1, 1);
  await latest;
  reply(0, 2);
  await old;
  assert.equal(count.textContent, '1');
  const zero = loadProductTotal(false, () => true);
  reply(2, 0);
  await zero;
  assert.equal(count.textContent, '0');
  console.log(JSON.stringify({passed: true}));
})().catch(error => { console.error(error); process.exit(1); });
""")
    assert result['passed']


@pytest.mark.skipif(shutil.which('node') is None, reason='Node.js is required')
def test_products_requests_thirty_rows_and_renders_each_server_page():
    state = re.search(r'const pageState = \{.*?\};', SOURCE, re.S).group()
    sizes = re.search(r'const pageSize = \{.*?\};', SOURCE, re.S).group()
    functions = '\n'.join(_function(SOURCE, name) for name in (
        'parsePagedResponse', 'renderProductsResponse', 'syncProductSelectionUi',
        'getProductPageCheckboxes', 'loadProducts',
    ))
    result = run_products_script(r"""
const assert = require('node:assert/strict');
const requests = [], paginations = [];
const table = {rows: [], set innerHTML(value) { this.rows = []; },
  appendChild(row) { this.rows.push(row); }};
const scroll = {scrollTop: 300};
const search = {value: '  Widget  '};
const document = {
  getElementById(id) { return {'products-table': table, 'products-search': search,
    'products-table-scroll': scroll}[id]; },
  createElement() { return {innerHTML: ''}; },
};
// Selection state the Products tab keeps between pages.
const productSelection = new Map();
function hasManagerOrBossAccess() { return true; }
function hasCapability() { return true; }
function escapeHtml(value) { return String(value); }
function getProductPhotoHtml() { return ''; }
function saveProductsCache() {}
function getProductsCache() { return null; }
function showToast(message) { throw Error(message); }
function renderPagination(key, id, total, reload) { paginations.push({key, id, total}); }
async function fetch(url) {
  const params = new URL(url, 'https://pos.test').searchParams;
  requests.push(Object.fromEntries(params));
  const page = Number(params.get('page'));
  return {ok: true, json: async () => ({
    items: Array.from({length: page === 1 ? 30 : 1}, (_, index) => ({
      id: page === 1 ? index + 1 : 31, name: `Widget ${page}-${index}`,
      price: 10, stock: 5, tax_rate: 0,
    })), total: 31, total_pages: 2, page, per_page: 30,
  })};
}
""" + state + '\n' + sizes + '\n' + functions + r"""
(async () => {
  loadProducts();
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.deepEqual(requests[0], {page: '1', per_page: '30', q: 'Widget'});
  assert.equal(table.rows.length, 30);
  assert.equal(scroll.scrollTop, 0);
  assert.equal(paginations[0].total, 2);
  pageState.products = 2;
  scroll.scrollTop = 500;
  loadProducts();
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.deepEqual(requests[1], {page: '2', per_page: '30', q: 'Widget'});
  assert.equal(table.rows.length, 1);
  assert.equal(scroll.scrollTop, 0);
  assert.ok(table.rows[0].innerHTML.includes('Widget 2-0'));
  console.log(JSON.stringify({passed: true}));
})().catch(error => { console.error(error); process.exit(1); });
""")
    assert result['passed']


def test_product_management_headers_and_modals_use_top_level_group_and_full_path_category():
    section = SOURCE.split('<!-- Products Section -->', 1)[1].split('<!-- Branch Inventory Section -->', 1)[0]
    assert '<th>Selling Price</th>' in section
    assert '<th data-capability="admin">Cost</th>' in section
    assert section.count('<th>Top Level Category (Group)</th>') == 1
    assert section.count('<th>Category</th>') == 1
    assert 'Group / Parent Category' not in SOURCE
    assert 'Parent Category / Group' not in SOURCE
    assert 'colspan="14"' in section
    add_modal = SOURCE.split('id="addProductModal"', 1)[1].split('id="editProductModal"', 1)[0]
    edit_modal = SOURCE.split('id="editProductModal"', 1)[1].split('<!-- Add Category Modal', 1)[0]
    assert 'Selling Price <span class="text-danger">*</span>' in add_modal
    assert 'Selling Price <span class="text-danger">*</span>' in edit_modal
    for modal in (add_modal, edit_modal):
        assert '<option value="">Uncategorized</option>' in modal
        assert 'Categories show the full path' in modal


@pytest.mark.skipif(shutil.which('node') is None, reason='Node.js is required')
def test_products_table_renders_selling_price_cost_group_and_full_category_path():
    functions = '\n'.join(_function(SOURCE, name) for name in (
        'parsePagedResponse', 'renderProductsResponse', 'syncProductSelectionUi',
        'getProductPageCheckboxes',
    ))
    result = run_products_script(r"""
const assert = require('node:assert/strict');
const table = {rows: [], set innerHTML(value) { this.rows = []; },
  appendChild(row) { this.rows.push(row); }};
const document = {
  getElementById(id) { return {'products-table': table}[id]; },
  createElement() { return {innerHTML: ''}; },
};
const productSelection = new Map();
const pageSize = {products: 30};
let admin = true;
function hasManagerOrBossAccess() { return admin; }
function hasCapability(cap) { return cap === 'admin' ? admin : true; }
function escapeHtml(value) { return String(value); }
function getProductPhotoHtml() { return ''; }
function loadProducts() {}
function renderPagination() {}
""" + functions + r"""
renderProductsResponse({
  items: [
    {id: 1, name: 'iPhone 18', price: 1200, cost: 950, stock: 5, tax_rate: 5,
     top_level_category: 'Electronics',
     category_path: 'Electronics / iOS / iPhones', parent_category: 'Old parent', category: 'iPhones'},
    {id: 2, name: 'Charger', price: 25, stock: 12, tax_rate: 0,
     parent_category: null, category: 'Accessories'},
  ],
  total_pages: 1,
});
assert.ok(table.rows[0].innerHTML.includes('$1200.00'));
assert.ok(table.rows[0].innerHTML.includes('$950.00'));
assert.ok(table.rows[0].innerHTML.includes('<td class="text-break">Electronics</td>'));
assert.ok(table.rows[0].innerHTML.includes('Electronics / iOS / iPhones'));
assert.ok(!table.rows[0].innerHTML.includes('Old parent'));
assert.equal((table.rows[0].innerHTML.match(/<td\b/g) || []).length, 14);
assert.ok(table.rows[0].innerHTML.includes('5.00%'));
assert.ok(table.rows[1].innerHTML.includes('<td class="text-break">Accessories</td>'));
assert.ok(table.rows[1].innerHTML.includes('—'));
admin = false;
renderProductsResponse({
  items: [{id: 3, name: 'Cable', price: 10, stock: 2, tax_rate: 0, parent_category: 'Electronics', category: 'Cables'}],
  total_pages: 1,
});
assert.ok(table.rows[0].innerHTML.includes('data-capability="admin" hidden'));
assert.ok(table.rows[0].innerHTML.includes('<td class="text-break">Electronics</td>'));
assert.ok(table.rows[0].innerHTML.includes('Electronics / Cables'));
renderProductsResponse({items: [{id: 4, name: 'No category', price: 1, stock: 1}], total_pages: 1});
assert.ok(table.rows[0].innerHTML.includes('Uncategorized'));
renderProductsResponse({items: [], total_pages: 1});
console.log(JSON.stringify({passed: true}));
""")
    assert result['passed']