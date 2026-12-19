// Run with node --test public/product-sku.test.js (no server or database needed).
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../templates/dashboard.html'), 'utf8');

// Match the dashboard function-extraction convention of the Python/Node tests.
function fn(name) {
  const start = source.indexOf(`      function ${name}(`);
  assert.notEqual(start, -1, name);
  const end = source.indexOf('\n      }', start);
  return source.slice(start, end + '\n      }'.length);
}

function harness(sku, productNumber = '') {
  const requests = [], messages = [];
  const elements = new Map();
  const context = vm.createContext({
    document: {getElementById(id) {
      if (!elements.has(id)) {
        const value = id.endsWith('sku') ? sku : id.endsWith('product-number') ? productNumber : '1';
        elements.set(id, {value, files: [], checked: false});
      }
      return elements.get(id);
    }},
    requireCapability: () => true, currentProduct: {stock: 3},
    FormData, console, showToast: message => messages.push(message),
    fetch: (url, options) => {
      requests.push({url, options});
      return new Promise(() => {});
    },
  });
  return {context, requests, messages, elements};
}

test('create and edit submit trimmed optional SKU and product number separately from barcode', () => {
  for (const name of ['saveProduct', 'updateProduct']) {
    for (const [input, expected] of [['  TSH-BLK-M-001  ', 'TSH-BLK-M-001'], ['', ''], ['   ', ''], ['x'.repeat(100), 'x'.repeat(100)]]) {
      const h = harness(input, '  PN-1001  ');
      vm.runInContext(`${fn(name)}; ${name}();`, h.context);
      assert.equal(h.requests.length, 1);
      assert.equal(h.requests[0].options.body.get('sku'), expected);
      assert.equal(h.requests[0].options.body.get('product_code'), 'PN-1001');
      assert.equal(h.requests[0].options.body.get('product_number'), 'PN-1001');
      assert.equal(h.requests[0].options.body.get('barcode'), '1');
    }
    for (const [input, expected] of [['  BP000042  ', 'BP000042'], ['', ''], ['   ', ''], ['y'.repeat(100), 'y'.repeat(100)]]) {
      const h = harness('', input);
      vm.runInContext(`${fn(name)}; ${name}();`, h.context);
      assert.equal(h.requests.length, 1);
      assert.equal(h.requests[0].options.body.get('product_code'), expected);
      assert.equal(h.requests[0].options.body.get('product_number'), expected);
      assert.equal(h.requests[0].options.body.get('sku'), '');
      assert.equal(h.requests[0].options.body.get('barcode'), '1');
    }
  }
});

test('create and edit reject overlength SKU or product number before making requests', () => {
  for (const name of ['saveProduct', 'updateProduct']) {
    const h = harness('x'.repeat(101));
    vm.runInContext(`${fn(name)}; ${name}();`, h.context);
    assert.equal(h.requests.length, 0);
    assert.match(h.messages[0], /100 characters/);

    const hPn = harness('', 'y'.repeat(101));
    vm.runInContext(`${fn(name)}; ${name}();`, hPn.context);
    assert.equal(hPn.requests.length, 0);
    assert.match(hPn.messages[0], /100 characters/);
  }
});

test('SKU and product code fields have optional max length, linked labels, auto button and faded example', () => {
  for (const [id, placeholder] of [
    ['add-sku', 'TSH-BLK-M-001'], ['edit-sku', 'TSH-BLK-M-001'],
    ['add-product-number', 'BP000001'], ['edit-product-number', 'BP000001'],
  ]) {
    const input = source.match(new RegExp(`<input[^>]*id="${id}"[^>]*>`))[0];
    assert.match(input, /maxlength="100"/);
    assert.match(input, new RegExp(`placeholder="${placeholder}"`));
    assert.doesNotMatch(input, /required/);
    assert.match(source, new RegExp(`for="${id}"`));
  }
  assert.match(source, /id="add-product-code-generate"/);
  assert.match(source, /id="edit-product-code-generate"/);
  assert.match(source, /product-sku-input::placeholder\s*\{[^}]*opacity: 0\.6/s);
  assert.match(fn('editProduct'), /getElementById\("edit-sku"\)\.value = product\.sku \|\| ""/);
  assert.match(fn('editProduct'), /product\.product_code \|\| product\.product_number \|\| ""/);
});

test('management table renders escaped SKU, product number and nullable fallback with aligned cells', () => {
  for (const code of ['<img src=x onerror=alert(1)>', null, undefined]) {
    const h = harness('');
    const table = {innerHTML: '', rows: [], appendChild(row) { this.rows.push(row); }};
    h.elements.set('products-table', table);
    Object.assign(h.context, {
      parsePagedResponse: payload => payload, productSelection: new Map(),
      hasManagerOrBossAccess: () => false, hasCapability: () => false,
      escapeHtml: value => String(value).replaceAll('<', '&lt;').replaceAll('>', '&gt;'),
      getProductPhotoHtml: () => '', syncProductSelectionUi() {}, renderPagination() {}, loadProducts() {},
    });
    h.context.document.createElement = () => ({dataset: {}});
    h.context.payload = {items: [{id: 1, name: 'Shirt', price: 1, stock: 2, tax_rate: 0, sku: code, product_number: code}]};
    vm.runInContext(`${fn('renderProductsResponse')}; renderProductsResponse(payload);`, h.context);
    const html = table.rows[0].innerHTML;
    assert.equal((html.match(/<td[ >]/g) || []).length, 11);
    assert.doesNotMatch(html, /<img|>null<|>undefined</);
    assert.ok(html.includes(code ? '&lt;img' : '—'));
  }
});

test('offline SKU and product number search finds a cached product without requiring a barcode', async () => {
  for (const [query, product] of [
    ['tsh-blk', {id: 1, name: 'Shirt', sku: 'TSH-BLK-M-001', product_number: null, barcode: null}],
    ['pn-009', {id: 2, name: 'Bolt', sku: null, product_number: 'PN-0099', barcode: null}],
  ]) {
    const h = harness('');
    h.elements.set('product-search', {value: query});
    let matches;
    Object.assign(h.context, {
      currentBranch: {id: 1}, posCategoryFilterId: null, posIsOffline: () => false,
      posCartScopeCurrent: () => true, showPOSCatalogError() {},
      console: {error() {}},
      fetch: () => Promise.reject(new Error('offline')),
      posResponseJSON() {}, getCachedProducts: () => [product],
      renderProductsFromCacheForPOS: rows => { matches = rows; },
    });
    vm.runInContext(`${fn('searchProducts')}; searchProducts();`, h.context);
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(matches, [product]);
  }
});

test('import mapping and preview keep SKU and product code distinct from barcode', () => {
  const importer = fs.readFileSync(path.join(__dirname, 'product-import.js'), 'utf8');
  assert.match(importer, /barcode: "Barcode",\s*sku: "SKU \(optional\)",\s*product_code: "Product Code \(optional\)"/s);
  assert.match(importer, /row\.barcode, row\.sku, row\.product_code \?\? row\.product_number/);
  assert.match(source, /<th>Barcode<\/th><th>SKU<\/th><th>Product Code<\/th><th>Action<\/th>/);
  assert.match(source, /id="product-import-auto-codes"/);
});