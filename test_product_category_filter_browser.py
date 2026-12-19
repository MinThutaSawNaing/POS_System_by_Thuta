"""Real DOM cascading controls, stale requests and export query contract."""
from pathlib import Path
import re
import subprocess

import pytest

from test_delivery_actions_browser import BROWSER
from test_offline_sync_javascript import _function


@pytest.mark.skipif(not BROWSER, reason='Local Chrome/Chromium/Edge required')
@pytest.mark.parametrize('width', [1440, 390])
def test_category_drilldown_clear_branch_and_refresh(tmp_path, width):
    source = (Path(__file__).parent / 'templates/dashboard.html').read_text(encoding='utf-8')
    markup = re.search(r'<fieldset[^>]+id="products-category-filter".*?</fieldset>', source, re.S).group()
    functions = '\n'.join(_function(source, name) for name in (
        'resetProductsCategoryContext', 'renderProductsCategoryFilter',
        'changeProductsCategoryLevel', 'clearProductsCategoryFilter',
        'refreshProductsCategoryFilter', 'applyProductsCategoryParams',
        'exportSelectedProducts', 'exportProductList',
    ))
    script = r"""
let currentBranch = {id: 1};
const productsCategoryFilter = {branchId: 1, rows: [], path: [], uncategorized: false, request: 0};
const pageState = {products: 5};
const productSelection = new Map([[11, true]]);
let loads = 0;
function loadProducts() { loads++; }
function clearProductSelection() { productSelection.clear(); }
function ensureProductSelection() { return productSelection.size > 0; }
function openReportDownload(url) { return new URL(url, 'http://localhost').searchParams; }
function check(ok, message) { if (!ok) throw Error(message); }
const pending = [];
function fetch(url) { return new Promise(resolve => pending.push({url, resolve})); }
function reply(index, rows) { pending[index].resolve({ok: true, json: async () => rows}); }
const rows = [{id: 1, name: 'Root <safe>', parent_id: null}, {id: 2, name: 'Child', parent_id: 1}, {id: 3, name: 'Leaf', parent_id: 2}];
(async () => {
  productsCategoryFilter.rows = rows;
  renderProductsCategoryFilter();
  function choose(level, value) {
    const select = document.querySelectorAll('#products-category-levels select')[level];
    check(!!select, 'Missing level ' + level);
    select.value = value;
    select.dispatchEvent(new Event('change'));
  }
  choose(0, '1'); choose(1, '2'); choose(2, '3');
  check(document.getElementById('products-category-status').textContent.includes('Root <safe> / Child / Leaf'), 'Full path status');
  check(pageState.products === 1 && productSelection.size === 0 && loads === 3, 'Reset paging and selection');
  check(document.querySelectorAll('#products-category-levels select').length === 3, 'No empty leaf level');
  let params = exportProductList('xlsx');
  check(params.get('category_id') === '3' && params.get('q') === 'Widget' && params.get('branch_id') === '1', 'Full export filter');
  productSelection.set(11, true);
  params = exportSelectedProducts('pdf');
  check(params.get('category_id') === '3' && params.get('ids') === '11' && params.get('q') === 'Widget', 'Selected export filter');
  choose(0, '1');
  check(productsCategoryFilter.path.join() === '1', 'Changing ancestor drops deeper selection');
  choose(1, '');
  check(productsCategoryFilter.path.join() === '1', 'All descendants retains parent');
  clearProductsCategoryFilter();
  check(productsCategoryFilter.path.length === 0, 'Clear all');
  choose(0, 'uncategorized');
  params = new URLSearchParams(); applyProductsCategoryParams(params);
  check(params.get('category_id') === 'uncategorized', 'Uncategorized');
  choose(0, '1');
  const stale = refreshProductsCategoryFilter();
  currentBranch = {id: 2};
  const fresh = refreshProductsCategoryFilter();
  reply(1, [{id: 9, name: 'Branch Two', parent_id: null}]); await fresh;
  reply(0, rows); await stale;
  check(productsCategoryFilter.path.length === 0 && productsCategoryFilter.rows[0].id === 9, 'Old branch response ignored');
  choose(0, '9');
  const deleted = refreshProductsCategoryFilter(); reply(2, []); await deleted;
  check(productsCategoryFilter.path.length === 0, 'Deleted category cleared on refresh');
  document.getElementById('products-catalog-scope').value = 'all';
  renderProductsCategoryFilter();
  check(document.querySelectorAll('#products-category-levels select').length === 0, 'All branch scope disabled');
  check(document.getElementById('products-category-status').textContent.includes('disabled'), 'Disabled explanation');
  params = exportProductList('xlsx');
  check(!params.has('category_id') && params.get('catalog_scope') === 'all', 'No silent cross-branch ID filtering');
  document.body.dataset.testResult = 'passed';
})().catch(error => { document.body.dataset.testResult = 'failed'; document.body.append(error.stack); });
"""
    page = tmp_path / 'filter.html'
    page.write_text('<!doctype html><html><body><select id="products-catalog-scope"><option>current</option><option>all</option></select>'
                    '<input id="products-search" value="Widget">' + markup + '<script>' + functions + script + '</script></body></html>', encoding='utf-8')
    result = subprocess.run([BROWSER, '--headless', '--disable-gpu', '--no-sandbox', '--no-first-run',
                             '--no-default-browser-check', f'--user-data-dir={tmp_path / "profile"}',
                             f'--window-size={width},900', '--virtual-time-budget=3000', '--dump-dom', page.as_uri()],
                            capture_output=True, text=True, encoding='utf-8', timeout=60)
    assert 'data-test-result="passed"' in result.stdout, result.stdout[-7000:] + result.stderr[-1000:]