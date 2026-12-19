"""Optional product_number contracts across DB, APIs, reports, procurement, and migrations.

Run via: python run_tests.py test_product_number.py
"""
import importlib.util
import io
from pathlib import Path
import shutil
import sqlite3
import sys
import uuid
import xml.etree.ElementTree as ET
import zipfile
from unittest.mock import patch

from flask import Flask
import pytest
from reportlab import rl_config
from sqlalchemy.exc import IntegrityError


def load_isolated(root):
    root.mkdir(parents=True, exist_ok=True)
    (root / 'instance').mkdir(exist_ok=True)
    original = Flask.__init__

    def isolated_init(app, *args, **kwargs):
        kwargs.update(root_path=str(root), instance_path=str(root / 'instance'))
        original(app, *args, **kwargs)

    name = '_pn_tests_' + uuid.uuid4().hex
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name('app.py'))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    with patch.object(Flask, '__init__', isolated_init):
        spec.loader.exec_module(module)
    module.app.config.update(TESTING=True, SECRET_KEY='pn-tests-only')
    return module


def dispose(module):
    with module.app.app_context():
        module.db.session.remove()
        module.db.engine.dispose()
    sys.modules.pop(module.__name__, None)


@pytest.fixture(scope='module')
def backend(tmp_path_factory):
    module = load_isolated(tmp_path_factory.mktemp('pn-backend'))
    yield module
    dispose(module)


@pytest.fixture
def world(backend):
    m = backend
    with m.app.app_context():
        token = uuid.uuid4().hex[:10]
        branches = [m.Branch(name='PN ' + token + suffix, code=token + suffix,
                             is_active=True) for suffix in ('A', 'B')]
        m.db.session.add_all(branches)
        m.db.session.flush()
        user = m.User(username='pn-' + token, password='unused', role='manager',
                      branch_id=branches[0].id)
        m.db.session.add(user)
        m.db.session.commit()
        a, b, uid = branches[0].id, branches[1].id, user.id

    def client(branch=a):
        c = m.app.test_client()
        with c.session_transaction() as session:
            session.update(user_id=uid, username='pn-' + token, role='manager', branch_id=branch)
        return c

    yield m, client, a, b
    with m.app.app_context():
        m.db.session.rollback()
        ids = [p.id for p in m.Product.query.filter(m.Product.branch_id.in_([a, b]))]
        po_ids = [po.id for po in m.PurchaseOrder.query.filter(m.PurchaseOrder.branch_id.in_([a, b]))]
        if po_ids:
            m.GoodsReceipt.query.filter(m.GoodsReceipt.purchase_order_id.in_(po_ids)).delete(synchronize_session=False)
            m.PurchaseInvoice.query.filter(m.PurchaseInvoice.purchase_order_id.in_(po_ids)).delete(synchronize_session=False)
            m.PurchaseOrderItem.query.filter(m.PurchaseOrderItem.purchase_order_id.in_(po_ids)).delete(synchronize_session=False)
            m.PurchaseOrder.query.filter(m.PurchaseOrder.id.in_(po_ids)).delete(synchronize_session=False)
        if ids:
            m.WarehouseTransfer.query.filter(m.WarehouseTransfer.product_id.in_(ids)).delete(synchronize_session=False)
            m.WarehouseInventory.query.filter(m.WarehouseInventory.product_id.in_(ids)).delete(synchronize_session=False)
        m.Supplier.query.filter(m.Supplier.branch_id.in_([a, b])).delete(synchronize_session=False)
        m.Product.query.filter(m.Product.branch_id.in_([a, b])).delete(synchronize_session=False)
        m.User.query.filter_by(id=uid).delete(synchronize_session=False)
        m.Branch.query.filter(m.Branch.id.in_([a, b])).delete(synchronize_session=False)
        m.db.session.commit()


def create(client, **values):
    payload = dict(name='Neutral part', price=12, stock=5)
    payload.update(values)
    response = client.post('/api/products', json=payload)
    assert response.status_code == 201, response.get_json()
    return client.get('/api/products').get_json()[0]


@pytest.mark.parametrize('multipart', [False, True])
def test_create_trims_preserves_zeros_and_keeps_sku_and_barcode_independent(world, multipart):
    _, clients, _, _ = world
    c = clients()
    payload = dict(name='Bolt M8', price='12', stock='5',
                   sku='SKU-008', product_number='  0008-Pn  ', barcode='889900')
    response = (c.post('/api/products', data=payload, content_type='multipart/form-data')
                if multipart else c.post('/api/products', json=payload))
    assert response.status_code == 201, response.get_json()
    row = c.get('/api/products').get_json()[0]
    assert row['product_number'] == '0008-Pn'
    assert row['sku'] == 'SKU-008'
    assert row['barcode'] == '889900'
    assert c.get('/api/products/' + str(row['id'])).get_json()['product_number'] == '0008-Pn'


@pytest.mark.parametrize('values', [{}, {'product_number': None}, {'product_number': ''}, {'product_number': ' \t '}])
def test_optional_product_number_serializes_as_null_and_allows_multiple_products(world, values):
    _, clients, _, _ = world
    c = clients()
    assert create(c, **values)['product_number'] is None
    assert create(c, **values)['product_number'] is None


@pytest.mark.parametrize('multipart', [False, True])
def test_edit_omission_preserves_and_blank_clears_without_changing_sku_or_barcode(world, multipart):
    _, clients, _, _ = world
    c = clients()
    row = create(c, sku='SKU-1', product_number='000099', barcode='SCAN-99')
    url = '/api/products/' + str(row['id'])
    for payload, expected in [({'name': 'Renamed'}, '000099'), ({'product_number': '  '}, None)]:
        response = (c.put(url, data=payload, content_type='multipart/form-data')
                    if multipart else c.put(url, json=payload))
        assert response.status_code == 200, response.get_json()
        updated = c.get(url).get_json()
        assert updated['product_number'] == expected
        assert updated['sku'] == 'SKU-1'
        assert updated['barcode'] == 'SCAN-99'


@pytest.mark.parametrize('invalid', ['P' * 101, 456, True, [], {}])
def test_invalid_product_number_rejected_without_mutation(world, invalid):
    _, clients, _, _ = world
    c = clients()
    row = create(c, product_number='PN-OK')
    assert c.post('/api/products', json=dict(name='Bad', price=1, stock=1, product_number=invalid)).status_code == 400
    url = '/api/products/' + str(row['id'])
    assert c.put(url, json={'product_number': invalid}).status_code == 400
    assert c.get(url).get_json()['product_number'] == 'PN-OK'
    assert len(c.get('/api/products').get_json()) == 1


def test_case_insensitive_branch_uniqueness_in_api_and_database(world):
    m, clients, branch, other = world
    c = clients()
    first = create(c, product_number='Pn-007')
    second = create(c, product_number='PN-OTHER')
    assert c.post('/api/products', json=dict(name='Dup', price=1, stock=1, product_number=' pn-007 ')).status_code == 400
    assert c.put('/api/products/' + str(second['id']), json={'product_number': 'pN-007'}).status_code == 400
    assert c.put('/api/products/' + str(first['id']), json={'product_number': 'PN-007'}).status_code == 200
    assert create(clients(other), product_number='pn-007')['product_number'] == 'pn-007'
    with m.app.app_context():
        m.db.session.add(m.Product(name='Bypass API', price=1, branch_id=branch, product_number='pn-007'))
        with pytest.raises(IntegrityError):
            m.db.session.commit()
        m.db.session.rollback()


@pytest.mark.parametrize('endpoint', [
    '/api/products?q=0008-pn', '/api/products?view=management&q=0008-pn',
    '/api/products?view=lookup&q=0008-pn', '/api/products/search?q=0008-pn',
    '/api/products?view=pos', '/api/branch_inventory?q=0008-pn',
])
def test_product_and_branch_inventory_views_return_and_search_by_product_number(world, endpoint):
    _, clients, _, other = world
    c = clients()
    row = create(c, product_number='0008-Pn')
    create(clients(other), product_number='0008-Pn')
    result = c.get(endpoint)
    assert result.status_code == 200
    rows = result.get_json()
    if isinstance(rows, dict):
        rows = rows['items']
    assert [(p['id'], p['product_number']) for p in rows] == [(row['id'], '0008-Pn')]
    with patch.object(rl_config, 'pageCompression', 0):
        printed = c.get('/api/branch_inventory/print?q=0008-pn')
    assert printed.status_code == 200
    assert b'0008-Pn' in printed.data


@pytest.mark.parametrize('collision', [False, True])
def test_warehouse_product_number_search_transfer_clone_and_collision_atomicity(world, collision):
    m, clients, source, target = world
    c = clients()
    row = create(c, sku='SKU-10', product_number='0010-Pn', barcode='SCAN-010')
    if collision:
        create(clients(target), product_number='0010-pN', barcode='DIFF-010', stock=9)
    with m.app.app_context():
        m.db.session.add(m.WarehouseInventory(product_id=row['id'], quantity=10, branch_id=source))
        m.db.session.commit()
    for suffix in ('', '&view=register'):
        rows = c.get('/api/warehouse?q=0010-pn' + suffix).get_json()
        if isinstance(rows, dict):
            rows = rows['items']
        assert len(rows) == 1
        assert rows[0]['product_number'] == '0010-Pn'
    response = c.post('/api/warehouse/transfer', json=dict(product_id=row['id'], quantity=3, target_branch_id=target))
    assert response.status_code == (409 if collision else 200), response.get_json()
    destination = clients(target).get('/api/products').get_json()
    assert len(destination) == 1
    assert destination[0]['product_number'] == ('0010-pN' if collision else '0010-Pn')
    assert destination[0]['stock'] == (9 if collision else 3)


def test_difference_monitor_matches_by_product_number_and_exports(world):
    _, clients, a, b = world
    create(clients(a), name='Washer', barcode=None, sku=None, product_number='PN-MATCH-1')
    create(clients(b), name='Washer', barcode=None, sku=None, product_number='pn-match-1')
    create(clients(a), name='Only In A', barcode=None, sku=None, product_number='PN-ONLY-A')

    diff = clients(a).get(f'/api/products/differences?target_branch={a}&compare_branch={b}').get_json()
    assert diff['total'] == 1, diff
    assert diff['items'][0]['name'] == 'Only In A'
    assert diff['items'][0]['product_number'] == 'PN-ONLY-A'
    assert diff['items'][0]['unverified'] is False

    xlsx = clients(a).get(f'/api/products/differences/export?format=xlsx&target_branch={a}&compare_branch={b}')
    assert xlsx.status_code == 200
    with zipfile.ZipFile(io.BytesIO(xlsx.data)) as archive:
        assert 'PN-ONLY-A' in archive.read('xl/sharedStrings.xml').decode('utf-8')


def test_po_receiving_invoice_print_moq_and_catalog_export_include_product_number(world):
    m, clients, a, _ = world
    c = clients(a)
    row = create(c, name='Gearbox', sku='GB-1', product_number='000777', barcode='BAR-777', price=100, cost=60, stock=2)
    with m.app.app_context():
        p = m.db.session.get(m.Product, row['id'])
        p.reorder_point = 5
        p.reorder_enabled = True
        supplier = m.Supplier(name='Gear Supplier', branch_id=a)
        m.db.session.add(supplier)
        m.db.session.commit()
        sid = supplier.id

    # MOQ & inventory reminders
    moq_items = c.get('/api/settings/moq/products?q=000777').get_json()['items']
    assert len(moq_items) == 1 and moq_items[0]['product_number'] == '000777'
    rem = c.get('/api/inventory/reminders').get_json()
    assert any(it['product_number'] == '000777' for it in rem['items'])

    # PO product lookup -> PO create -> approve -> receive (GRN) -> invoice -> print PDF
    po_lookup = c.get('/api/purchase_orders/products?q=000777').get_json()
    assert len(po_lookup) == 1 and po_lookup[0]['product_number'] == '000777'
    po_res = c.post('/api/purchase_orders', json={
        'supplier_id': sid, 'items': [{'product_id': row['id'], 'ordered_qty': 4, 'unit_cost': 60}],
    })
    assert po_res.status_code == 201, po_res.get_json()
    po_id = po_res.get_json()['purchase_order_id']
    assert c.get(f'/api/purchase_orders/{po_id}').get_json()['items'][0]['product_number'] == '000777'
    assert c.post(f'/api/purchase_orders/{po_id}/approve').status_code == 200
    po_detail = c.get(f'/api/purchase_orders/{po_id}').get_json()
    po_item_id = po_detail['items'][0]['id']
    recv = c.post(f'/api/purchase_orders/{po_id}/receive', json={
        'idempotency_key': 'grn-pn-' + uuid.uuid4().hex,
        'items': [{'purchase_order_item_id': po_item_id, 'received_qty': 4}],
    })
    assert recv.status_code == 200, recv.get_json()
    grn = c.get(f'/api/purchase_orders/{po_id}/receipts').get_json()['items'][0]
    assert grn['items'][0]['product_number'] == '000777'
    with patch.object(rl_config, 'pageCompression', 0):
        grn_print = c.get(f"/api/purchase_orders/{po_id}/receipts/{grn['id']}/print")
    assert grn_print.status_code == 200 and b'000777' in grn_print.data

    inv = c.post(f'/api/purchase_orders/{po_id}/invoice', json={
        'supplier_reference': 'INV-PN-1', 'invoice_date': '2026-12-09', 'total_amount': '240.00',
    })
    assert inv.status_code == 201, inv.get_json()
    inv_detail = c.get(f'/api/purchase_orders/{po_id}/invoice').get_json()['invoice']
    assert inv_detail['items'][0]['product_number'] == '000777'
    with patch.object(rl_config, 'pageCompression', 0):
        po_pdf = c.get(f'/api/purchase_orders/{po_id}/print')
    assert po_pdf.status_code == 200 and po_pdf.data.startswith(b'%PDF')
    assert b'000777' in po_pdf.data

    # Catalog Excel export keeps leading zeros in Product Number column
    exp = c.get('/api/products/export?format=xlsx&q=000777')
    assert exp.status_code == 200
    ns = {'s': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
    with zipfile.ZipFile(io.BytesIO(exp.data)) as archive:
        strings = ET.fromstring(archive.read('xl/sharedStrings.xml'))
        values = [''.join(node.itertext()) for node in strings]
        sheet = ET.fromstring(archive.read('xl/worksheets/sheet1.xml'))
    rows = []
    for element in sheet.findall('.//s:sheetData/s:row', ns):
        cells = []
        for cell in element.findall('s:c', ns):
            value = cell.find('s:v', ns)
            cells.append(values[int(value.text)] if cell.get('t') == 's' else (value.text if value is not None else None))
        rows.append(cells)
    header_index = next(i for i, vals in enumerate(rows) if 'Product Code' in vals)
    pn_col = rows[header_index].index('Product Code')
    assert rows[header_index + 1][pn_col] == '000777'


def test_legacy_database_startup_adds_nullable_product_number_and_is_repeatable(tmp_path):
    seed = load_isolated(tmp_path / 'seed')
    with seed.app.app_context():
        branch = seed.Branch(name='Legacy PN', code='LEG-PN', is_active=True)
        seed.db.session.add(branch)
        seed.db.session.flush()
        product = seed.Product(name='Legacy Bolt', barcode='LEG-SCAN', sku='LEG-SKU',
                               price=12, stock=7, branch_id=branch.id)
        seed.db.session.add(product)
        seed.db.session.commit()
        pid, bid = product.id, branch.id
    dispose(seed)

    root = tmp_path / 'upgrade'
    (root / 'instance').mkdir(parents=True)
    path = root / 'instance' / 'pos.db'
    shutil.copy2(tmp_path / 'seed' / 'instance' / 'pos.db', path)
    with sqlite3.connect(path) as connection:
        columns = connection.execute('PRAGMA table_info(product)').fetchall()
        names = [c[1] for c in columns if c[1] != 'product_number']
        definitions = ', '.join('"%s" %s%s' % (c[1], c[2], ' PRIMARY KEY' if c[5] else '')
                                for c in columns if c[1] != 'product_number')
        selected = ', '.join('"' + name + '"' for name in names)
        connection.execute('CREATE TABLE legacy_product (' + definitions + ')')
        connection.execute('INSERT INTO legacy_product (' + selected + ') SELECT ' + selected + ' FROM product')
        connection.execute('DROP TABLE product')
        connection.execute('ALTER TABLE legacy_product RENAME TO product')

    for attempt in range(2):
        upgraded = load_isolated(root)
        try:
            with upgraded.app.app_context():
                item = upgraded.db.session.get(upgraded.Product, pid)
                assert (item.name, item.barcode, item.sku, item.stock, item.product_number) == (
                    'Legacy Bolt', 'LEG-SCAN', 'LEG-SKU', 7, None)
                upgraded.db.session.add(upgraded.Product(
                    name='Migrated PN', price=1, branch_id=bid, product_number='Migration-PN-007'))
                if attempt == 0:
                    upgraded.db.session.commit()
                else:
                    with pytest.raises(IntegrityError):
                        upgraded.db.session.commit()
                    upgraded.db.session.rollback()
                upgraded.db.session.add(upgraded.Product(
                    name='Duplicate PN', price=1, branch_id=bid, product_number='migration-pn-007'))
                with pytest.raises(IntegrityError):
                    upgraded.db.session.commit()
                upgraded.db.session.rollback()
        finally:
            dispose(upgraded)


def test_product_code_api_alias_conflict_and_category_auto_generation(world):
    m, clients, a, b = world
    c = clients(a)
    cb = clients(b)
    with m.app.app_context():
        baby_cat = m.Category(name='BABY PRODUCT', branch_id=a, is_active=True)
        single_cat = m.Category(name='Beverages', branch_id=a, is_active=True)
        myanmar_cat = m.Category(name='ကလေးပစ္စည်း', branch_id=a, is_active=True)
        other_baby = m.Category(name='BABY PRODUCT', branch_id=b, is_active=True)
        m.db.session.add_all([baby_cat, single_cat, myanmar_cat, other_baby])
        m.db.session.commit()
        baby_id, single_id, mm_id, other_baby_id = baby_cat.id, single_cat.id, myanmar_cat.id, other_baby.id

    # Next-code suggestions derive BP000001 for BABY PRODUCT, BE000001 for Beverages, PR000001 fallback.
    res = c.get(f'/api/products/next-code?category_id={baby_id}').get_json()
    assert res['success'] and res['product_code'] == 'BP000001' and res['prefix'] == 'BP'
    assert c.get(f'/api/products/next-code?category_id={single_id}').get_json()['product_code'] == 'BE000001'
    assert c.get(f'/api/products/next-code?category_id={mm_id}').get_json()['product_code'] == 'PR000001'
    assert c.get('/api/products/next-code').get_json()['product_code'] == 'PR000001'
    assert c.get('/api/products/next-code?prefix=SK').get_json()['product_code'] == 'SK000001'

    # Create using product_code directly; both product_code and product_number serialize identically.
    created = create(c, name='Baby Soap', category_id=baby_id, product_code='  BP000001  ')
    assert created['product_code'] == 'BP000001'
    assert created['product_number'] == 'BP000001'

    # Gaps (BP000048) advance cleanly to BP000049 without reusing gaps; branch B stays independent at BP000001.
    create(c, name='Baby Wipes', category_id=baby_id, product_code='BP000048')
    assert c.get(f'/api/products/next-code?category_id={baby_id}').get_json()['product_code'] == 'BP000049'
    assert cb.get(f'/api/products/next-code?category_id={other_baby_id}').get_json()['product_code'] == 'BP000001'

    # Auto-generate on POST when requested.
    auto_res = c.post('/api/products', json=dict(
        name='Auto Baby Lotion', price=9700, stock=0, category_id=baby_id, auto_generate_product_code=True,
    ))
    assert auto_res.status_code == 201, auto_res.get_json()
    assert auto_res.get_json()['product_code'] == 'BP000049'

    # Conflicting product_code and product_number must be rejected without mutation.
    bad = c.post('/api/products', json=dict(
        name='Conflict', price=10, stock=0, product_code='BP000090', product_number='BP000091',
    ))
    assert bad.status_code == 400
    bad_put = c.put('/api/products/' + str(created['id']), json=dict(
        product_code='BP000090', product_number='BP000091',
    ))
    assert bad_put.status_code == 400
    assert c.get('/api/products/' + str(created['id'])).get_json()['product_code'] == 'BP000001'

    # Update via product_code and clear via product_code=''.
    assert c.put('/api/products/' + str(created['id']), json=dict(product_code='BP000099')).status_code == 200
    assert c.get('/api/products/' + str(created['id'])).get_json()['product_code'] == 'BP000099'
    assert c.put('/api/products/' + str(created['id']), json=dict(product_code='  ')).status_code == 200
    assert c.get('/api/products/' + str(created['id'])).get_json()['product_code'] is None

