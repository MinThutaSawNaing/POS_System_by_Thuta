"""Full category paths remain readable in the real product table at every size."""

import re
import subprocess
from pathlib import Path

import pytest

from test_delivery_actions_browser import BROWSER
from test_offline_sync_javascript import _function


ROOT = Path(__file__).parent


@pytest.mark.skipif(not BROWSER, reason='Local Chrome/Chromium/Edge required')
@pytest.mark.parametrize('width,height', [(1440, 900), (390, 844)])
def test_product_category_is_one_visible_wrapping_column(tmp_path, width, height):
    source = (ROOT / 'templates/dashboard.html').read_text(encoding='utf-8')
    styles = re.search(r'<style>(.*?)</style>', source, re.S).group(1)
    products = source.split('<!-- Products Section -->', 1)[1]
    table = re.search(r'<table\b.*?</table>', products, re.S).group(0)
    functions = '\n'.join(_function(source, name) for name in (
        'parsePagedResponse', 'renderProductsResponse', 'syncProductSelectionUi',
        'getProductPageCheckboxes',
    ))
    script = r"""
const productSelection = new Map();
const pageSize = {products: 30};
function hasManagerOrBossAccess() { return true; }
function hasCapability() { return true; }
function escapeHtml(value) { return String(value).replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;'); }
function getProductPhotoHtml() { return ''; }
function loadProducts() {}
function renderPagination() {}
function check(ok, message) { if (!ok) throw Error(message); }
try {
  const path = 'Electronics / Phones / Accessories / ' + 'LongCategory'.repeat(15) + ' / <Special>';
  renderProductsResponse({items: [
    {id: 1, name: 'Cable', category: '<Special>', category_path: path, price: 10, stock: 2},
    {id: 2, name: 'Other', price: 2, stock: 1},
  ], total_pages: 1});
  const headers = [...document.querySelectorAll('thead th')];
  const groupIndex = headers.findIndex(th => th.textContent.trim() === 'Top Level Category (Group)');
  const categoryIndex = headers.findIndex(th => th.textContent.trim() === 'Category');
  check(groupIndex >= 0, 'Top Level Category (Group) header required');
  check(categoryIndex >= 0, 'Category header required');
  check(headers.filter(th => th.textContent.trim() === 'Category').length === 1, 'One category column');
  const rows = document.querySelectorAll('#products-table tr');
  const groupCell = rows[0].cells[groupIndex];
  const cell = rows[0].cells[categoryIndex];
  check(rows[0].cells.length === headers.length, 'Headers and cells must align');
  check(groupCell.textContent === 'Electronics', 'Top-level category (Group) must show root');
  check(cell.textContent === path, 'Full path must survive rendering');
  check(getComputedStyle(groupCell).display !== 'none', 'Top-level category must stay visible on phones');
  check(getComputedStyle(cell).display !== 'none', 'Category must stay visible on phones');
  check(getComputedStyle(cell).whiteSpace !== 'nowrap', 'Long paths must wrap');
  check(!cell.querySelector('special'), 'Category markup must be escaped');
  check(rows[1].cells[groupIndex].textContent === '—', 'Empty top-level group placeholder');
  check(rows[1].cells[categoryIndex].textContent === 'Uncategorized', 'Empty category label');
  document.body.dataset.testResult = 'passed';
} catch (error) {
  document.body.dataset.testResult = 'failed';
  document.body.append(error.stack);
}
"""
    bootstrap = (ROOT / 'public/vendor/bootstrap/bootstrap.min.css').read_text(encoding='utf-8')
    page = tmp_path / 'category.html'
    page.write_text(
        '<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<style>{bootstrap}\n{styles}</style></head><body><div class="table-responsive">{table}</div>'
        f'<script>{functions}\n{script}</script></body></html>', encoding='utf-8',
    )
    result = subprocess.run([
        BROWSER, '--headless', '--disable-gpu', '--no-sandbox', '--disable-dev-shm-usage',
        '--no-first-run', '--no-default-browser-check',
        f'--user-data-dir={tmp_path / "profile"}', f'--window-size={width},{height}',
        '--virtual-time-budget=3000', '--dump-dom', page.as_uri(),
    ], capture_output=True, text=True, encoding='utf-8', timeout=60)
    assert 'data-test-result="passed"' in result.stdout, result.stdout[-6000:] + result.stderr[-1000:]