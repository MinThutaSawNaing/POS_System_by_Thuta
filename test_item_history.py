"""Tests for per-item stock-in and sales history (by shop, voucher, date & time)."""
import importlib.util
import io
import sys
import zipfile
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest


@pytest.fixture(scope='module')
def backend(tmp_path_factory):
    from flask import Flask
    root = tmp_path_factory.mktemp('item-history')
    original = Flask.__init__

    def isolated_init(self, *args, **kwargs):
        kwargs['instance_path'] = str(root)
        original(self, *args, **kwargs)

    name = '_isolated_item_history_app'
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name('app.py'))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    with patch.object(Flask, '__init__', isolated_init):
        spec.loader.exec_module(module)
    module.app.config.update(TESTING=True)
    return module


@pytest.fixture
def world(backend):
    app = backend
    with app.app.app_context():
        app.db.session.remove()
        app.db.drop_all()
        app.db.create_all()

        b1 = app.Branch(name='Downtown Shop', code='DT', is_active=True, is_default=True)
        b2 = app.Branch(name='Uptown Shop', code='UT', is_active=True, is_default=False)
        app.db.session.add_all([b1, b2])
        app.db.session.flush()

        mgr = app.User(username='hist_mgr', password='x', role='manager', branch_id=b1.id)
        cashier = app.User(username='hist_cashier', password='x', role='cashier', branch_id=b1.id)
        app.db.session.add_all([mgr, cashier])
        app.db.session.flush()

        cat_id = 'a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4'
        p1 = app.Product(
            name='Green Tea Bottle', barcode='GT-100', sku='SKU-GT',
            product_number='PN-GT', price=1500.0, cost=900.0, stock=25,
            branch_id=b1.id, catalog_id=cat_id,
        )
        p2 = app.Product(
            name='Green Tea Bottle', barcode='GT-100', sku='SKU-GT',
            product_number='PN-GT', price=1500.0, cost=900.0, stock=10,
            branch_id=b2.id, catalog_id=cat_id,
        )
        app.db.session.add_all([p1, p2])
        app.db.session.flush()

        # 1. PO receipt into warehouse (UTC 03:30 => Yangon 10:00:00)
        supplier = app.Supplier(name='Tea Co', branch_id=b1.id)
        app.db.session.add(supplier)
        app.db.session.flush()
        po = app.PurchaseOrder(
            po_number='PO-2026-001', supplier_id=supplier.id,
            status='received', total_amount=45000.0, branch_id=b1.id,
        )
        app.db.session.add(po)
        app.db.session.flush()
        gr = app.GoodsReceipt(
            number='GRN-TEST-001',
            purchase_order_id=po.id,
            actor_id=mgr.id,
            created_at=datetime(2026, 9, 20, 3, 30, 0),
            snapshot={
                'po_number': 'PO-2026-001',
                'supplier_name': 'Tea Co',
                'items': [{
                    'product_id': p1.id,
                    'product_name': p1.name,
                    'received_qty': 50,
                    'unit_cost': '900.00',
                    'branch_id': b1.id,
                }],
            },
        )
        app.db.session.add(gr)

        # 2. Warehouse -> Downtown transfer (UTC 04:15 => Yangon 10:45:00)
        wt = app.WarehouseTransfer(
            product_id=p1.id,
            target_product_id=p1.id,
            branch_id=b1.id,
            quantity=20,
            resulting_stock=25,
            batch_number='PO-2026-001',
            performed_by=mgr.id,
            notes='Morning restock',
            created_at=datetime(2026, 9, 20, 4, 15, 0),
        )
        app.db.session.add(wt)

        # 3. Manual stock-in movement on Uptown Shop (UTC 05:00 => Yangon 11:30:00)
        app.record_stock_movement(
            p2, 'in', 'initial_stock', 10,
            branch_id=b2.id, voucher='INITIAL-STOCK',
            notes='Opening stock', actor_id=mgr.id,
            occurred_at=datetime(2026, 9, 20, 5, 0, 0),
        )

        # 4. Sale at Downtown Shop (stored in Yangon local time 14:25:10)
        s1 = app.Sale(
            transaction_id='VCH-DT-0001',
            date=datetime(2026, 9, 21, 14, 25, 10),
            total=4500.0, tax=0.0, cash_received=5000.0, refund_amount=500.0,
            payment_method='cash', user_id=cashier.id, branch_id=b1.id,
        )
        # 5. Sale at Uptown Shop (stored in Yangon local time 16:05:00)
        s2 = app.Sale(
            transaction_id='VCH-UT-0002',
            date=datetime(2026, 9, 21, 16, 5, 0),
            total=3000.0, tax=0.0, cash_received=3000.0, refund_amount=0.0,
            payment_method='cash', user_id=mgr.id, branch_id=b2.id,
        )
        app.db.session.add_all([s1, s2])
        app.db.session.flush()
        app.db.session.add_all([
            app.SaleItem(sale_id=s1.id, product_id=p1.id, quantity=3, price=1500.0, original_price=1500.0, discount_amount=0.0, tax=0.0),
            app.SaleItem(sale_id=s2.id, product_id=p2.id, quantity=2, price=1500.0, original_price=1500.0, discount_amount=0.0, tax=0.0),
        ])
        app.db.session.commit()

        return {
            'app': app,
            'b1': b1.id, 'b2': b2.id,
            'p1': p1.id, 'p2': p2.id,
            'mgr': mgr.id, 'cashier': cashier.id,
        }


def login(world, role='manager'):
    c = world['app'].app.test_client()
    with c.session_transaction() as sess:
        sess['user_id'] = world['mgr'] if role == 'manager' else world['cashier']
        sess['username'] = 'hist_mgr' if role == 'manager' else 'hist_cashier'
        sess['role'] = role
        sess['branch_id'] = world['b1']
    return c


def test_item_history_returns_stock_in_and_sales_by_shop_voucher_and_time(world):
    c = login(world, 'manager')
    resp = c.get(f"/api/products/{world['p1']}/history")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data['success'] is True
    assert data['product']['name'] == 'Green Tea Bottle'
    assert data['summary']['total_in'] == 80   # 50 GRN + 20 WT + 10 initial
    assert data['summary']['total_sold'] == 5  # 3 DT + 2 UT

    vouchers = {m['voucher']: m for m in data['movements']}
    assert 'VCH-DT-0001' in vouchers
    assert vouchers['VCH-DT-0001']['shop'] == 'Downtown Shop'
    assert vouchers['VCH-DT-0001']['date_time'] == '2026-09-21 14:25:10'
    assert vouchers['VCH-DT-0001']['quantity'] == 3
    assert vouchers['VCH-DT-0001']['direction'] == 'out'

    assert 'VCH-UT-0002' in vouchers
    assert vouchers['VCH-UT-0002']['shop'] == 'Uptown Shop'
    assert vouchers['VCH-UT-0002']['date_time'] == '2026-09-21 16:05:00'
    assert vouchers['VCH-UT-0002']['quantity'] == 2

    grn_key = next(k for k in vouchers if k.startswith('GRN-TEST-001'))
    assert vouchers[grn_key]['shop'] == 'Warehouse'
    assert vouchers[grn_key]['date_time'] == '2026-09-20 10:00:00'
    assert vouchers[grn_key]['quantity'] == 50
    assert vouchers[grn_key]['direction'] == 'in'

    wt_key = next(k for k in vouchers if k.startswith('WT-'))
    assert vouchers[wt_key]['shop'] == 'Downtown Shop'
    assert vouchers[wt_key]['date_time'] == '2026-09-20 10:45:00'
    assert vouchers[wt_key]['quantity'] == 20


def test_item_history_filters_by_shop_direction_and_voucher(world):
    c = login(world, 'manager')

    only_out = c.get(f"/api/products/{world['p1']}/history?direction=out").get_json()
    assert all(m['direction'] == 'out' for m in only_out['movements'])
    assert len(only_out['movements']) == 2

    only_ut = c.get(f"/api/products/{world['p1']}/history?branch_id={world['b2']}").get_json()
    assert all(m['shop'] == 'Uptown Shop' for m in only_ut['movements'])
    assert len(only_ut['movements']) == 2  # initial_stock + VCH-UT-0002

    by_voucher = c.get(f"/api/products/{world['p1']}/history?q=VCH-DT-0001").get_json()
    assert [m['voucher'] for m in by_voucher['movements']] == ['VCH-DT-0001']


def test_item_history_cashier_scoped_to_own_branch(world):
    c = login(world, 'cashier')
    resp = c.get(f"/api/products/{world['p1']}/history")
    assert resp.status_code == 200
    data = resp.get_json()
    assert all(m['shop'] == 'Downtown Shop' for m in data['movements'])
    # Cashier cannot access another branch's product directly
    assert c.get(f"/api/products/{world['p2']}/history").status_code == 404


def test_item_history_export_xlsx_and_pdf(world):
    c = login(world, 'manager')
    xlsx = c.get(f"/api/products/{world['p1']}/history/export?format=xlsx")
    assert xlsx.status_code == 200
    assert xlsx.data.startswith(b'PK')
    with zipfile.ZipFile(io.BytesIO(xlsx.data)) as zf:
        assert zf.testzip() is None

    pdf = c.get(f"/api/products/{world['p1']}/history/export?format=pdf")
    assert pdf.status_code == 200
    assert pdf.data.startswith(b'%PDF')
