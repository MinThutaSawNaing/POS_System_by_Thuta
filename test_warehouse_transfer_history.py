"""Transfer history, immutable evidence and legacy SQLite migration regressions."""
import json
import unittest
from datetime import datetime

from sqlalchemy import event, inspect, text
import test_branch_stabilization as fixtures


class WarehouseTransferHistoryTests(unittest.TestCase):
    setUpClass = classmethod(fixtures.BranchStabilizationTests.setUpClass.__func__)
    tearDownClass = classmethod(fixtures.BranchStabilizationTests.tearDownClass.__func__)
    setUp = fixtures.BranchStabilizationTests.setUp
    client = fixtures.BranchStabilizationTests.client
    transfer = fixtures.BranchStabilizationTests.transfer

    def test_pagination_filters_and_bounds(self):
        m = self.module
        with self.app.app_context():
            for index in range(105):
                t = m.WarehouseTransfer(product_id=self.product, quantity=1, branch_id=self.b,
                    created_at=datetime(2026, 6, 10), notes=f'History {index}')
                m.db.session.add(t)
                m.snapshot_warehouse_transfer(t)
            m.db.session.commit()
        client = self.client()
        first = client.get('/api/warehouse/transfers?per_page=10').json
        second = client.get('/api/warehouse/transfers?per_page=10&page=2').json
        self.assertEqual(first['total'], 105)
        self.assertEqual(first['total_pages'], 11)
        self.assertEqual(len(first['items']), 10)
        self.assertGreater(first['items'][0]['id'], second['items'][0]['id'])
        self.assertFalse({i['id'] for i in first['items']} & {i['id'] for i in second['items']})
        self.assertEqual(client.get('/api/warehouse/transfers?per_page=999').json['per_page'], 100)
        self.assertEqual(client.get('/api/warehouse/transfers?page=100').json['items'], [])
        self.assertEqual(client.get(f'/api/warehouse/transfers?branch_id={self.a}').json['total'], 0)
        self.assertEqual(client.get('/api/warehouse/transfers?date_from=2026-06-10&date_to=2026-06-10').json['total'], 105)
        self.assertEqual(client.get('/api/warehouse/transfers?search=History%20104').json['total'], 1)
        reference = first['items'][0]['reference']
        self.assertEqual(client.get('/api/warehouse/transfers', query_string={'search': reference}).json['total'], 1)
        for query in ('page=0', 'page=abc', 'per_page=-1', 'date_from=2026-02-30', 'branch_id=no',
                      'branch_id=999999999999999999999999', 'search=WT-999999999999999999999999',
                      'date_from=2026-06-11&date_to=2026-06-10'):
            self.assertEqual(client.get('/api/warehouse/transfers?' + query).status_code, 400, query)

    def test_print_identity_guards_and_permission_spoofing(self):
        created = self.transfer()
        self.assertEqual(created.status_code, 200, created.json)
        path = f"/warehouse/transfers/{created.json['transfer_id']}/print"
        client = self.client()
        matching = dict(pos_user_id=str(self.user), pos_role='manager', pos_branch_id=str(self.a))
        self.assertEqual(client.get(path, query_string=matching).status_code, 200)
        for changed in ({'pos_user_id': '999999'}, {'pos_role': 'cashier'}, {'pos_branch_id': str(self.b)}):
            response = client.get(path, query_string={**matching, **changed})
            self.assertEqual(response.status_code, 409)
            marker = 'X-POS-Branch-Mismatch' if 'pos_branch_id' in changed else 'X-POS-Session-Mismatch'
            self.assertEqual(response.headers[marker], '1')
            self.assertIn('no-store', response.headers['Cache-Control'])
        stale = client.get(path, headers={'X-POS-User-ID': '999999', 'X-POS-Role': 'manager'})
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.headers['X-POS-Session-Mismatch'], '1')
        cashier = self.client(role='cashier')
        spoofed = cashier.get(path, query_string=matching)
        self.assertEqual(spoofed.status_code, 409)
        self.assertEqual(spoofed.headers['X-POS-Session-Mismatch'], '1')
        for response in (self.app.test_client().get(path), cashier.get(path),
                         cashier.get(path, query_string=dict(pos_user_id=str(self.cashier), pos_role='cashier', pos_branch_id=str(self.a)))):
            self.assertEqual(response.status_code, 403)
            self.assertIn('no-store', response.headers['Cache-Control'])

    def test_print_auth_escaping_and_rename_delete_preservation(self):
        m = self.module
        with self.app.app_context():
            p = m.db.session.get(m.Product, self.product)
            p.name = '<script>alert(1)</script>'
            p.sku = 'ORIGINAL-SKU'
            m.db.session.commit()
        result = self.transfer(quantity=10, notes='<img src=x onerror=alert(1)>', idempotency_key='history-test')
        self.assertEqual(result.status_code, 200, result.json)
        transfer_id = result.json['transfer_id']
        client = self.client()
        original = client.get('/api/warehouse/transfers').json['items'][0]
        path = original['print_url']
        self.assertEqual(self.app.test_client().get(path).status_code, 403)
        self.assertEqual(self.client(role='cashier').get(path).status_code, 403)
        self.assertEqual(self.client(role='cashier').get('/api/warehouse/transfers').status_code, 403)
        printed = client.get(path)
        self.assertEqual(printed.status_code, 200)
        self.assertIn('no-store', printed.headers['Cache-Control'])
        self.assertIn(b'&lt;script&gt;', printed.data)
        self.assertNotIn(b'<script>alert', printed.data)
        self.assertIn(b'&lt;img', printed.data)
        self.assertIn(b'Received by / date', printed.data)
        self.assertEqual(client.get('/warehouse/transfers/999999/print').status_code, 404)
        with self.app.app_context():
            p = m.db.session.get(m.Product, self.product)
            p.name, p.sku = 'Renamed', 'NEW-SKU'
            m.db.session.get(m.Branch, self.b).name = 'Renamed branch'
            m.db.session.get(m.User, self.user).username = 'Renamed operator'
            m.db.session.commit()
        self.assertEqual(client.get('/api/warehouse/transfers').json['items'][0], original)
        # Exercise actual product deletion cascade, not only a direct ORM unlink.
        deleted = client.delete(f'/api/products/{self.product}?force=1&cascade=1')
        self.assertEqual(deleted.status_code, 200, deleted.json)
        with self.app.app_context():
            t = m.db.session.get(m.WarehouseTransfer, transfer_id)
            self.assertIsNotNone(t)
            self.assertIsNone(t.product_id)
            self.assertEqual(json.loads(t.history_snapshot)['product_id'], self.product)
            self.assertIsNotNone(m.db.session.get(m.TransferRequest, 'history-test'))
        self.assertEqual(client.get('/api/warehouse/transfers').json['items'][0], original)
        self.assertEqual(client.get(path).data, printed.data)
        retry = self.transfer(quantity=10, notes='<img src=x onerror=alert(1)>', idempotency_key='history-test')
        self.assertEqual(retry.status_code, 200, retry.json)
        self.assertEqual(retry.json['transfer_id'], transfer_id)

    def legacy_table(self):
        m = self.module
        # A populated representative legacy table, with durable retry evidence
        # outside its FK graph and an explicit index/trigger to preserve.
        m.db.session.remove()
        m.db.engine.dispose()  # PRAGMA is per connection; start with one known connection.
        with m.db.engine.connect() as c:
            c.exec_driver_sql('PRAGMA foreign_keys=OFF')
            c.commit()
            c.exec_driver_sql('DROP TABLE warehouse_transfer')
            c.exec_driver_sql('CREATE TABLE warehouse_transfer (id INTEGER PRIMARY KEY, product_id INTEGER NOT NULL REFERENCES product(id), quantity INTEGER NOT NULL, from_warehouse BOOLEAN, batch_number VARCHAR(50), performed_by INTEGER REFERENCES user(id), notes VARCHAR(200), branch_id INTEGER REFERENCES branch(id), created_at DATETIME, idempotency_key VARCHAR(128) UNIQUE, request_fingerprint VARCHAR(64), target_product_id INTEGER, resulting_stock INTEGER)')
            c.exec_driver_sql('CREATE INDEX legacy_transfer_notes ON warehouse_transfer(notes)')
            c.exec_driver_sql('CREATE TRIGGER legacy_transfer_trigger AFTER UPDATE ON warehouse_transfer BEGIN SELECT 1; END')
            c.execute(text('INSERT INTO warehouse_transfer (id,product_id,quantity,branch_id,created_at,idempotency_key,request_fingerprint) VALUES (42,:p,2,:b,\'2026-06-10 00:00:00\',\'legacy-key\',\'fingerprint\')'), {'p': self.product, 'b': self.b})
            c.exec_driver_sql("INSERT INTO transfer_request (key,fingerprint,transfer_id) VALUES ('legacy-key','fingerprint',42)")
            c.commit()
            c.exec_driver_sql('PRAGMA foreign_keys=ON')
            c.commit()

    def test_legacy_migration_idempotent_preserves_schema_evidence_and_links(self):
        m = self.module
        with self.app.app_context():
            self.legacy_table()
            m.db.session.execute(text('CREATE TABLE transfer_accounting_reference (transfer_id INTEGER REFERENCES warehouse_transfer(id), amount INTEGER)'))
            m.db.session.execute(text('INSERT INTO transfer_accounting_reference VALUES (42, 600)'))
            m.db.session.commit()
            m._migrate_transfer_history()
            m._migrate_transfer_history()
            self.assertTrue(next(c for c in inspect(m.db.engine).get_columns('warehouse_transfer') if c['name'] == 'product_id')['nullable'])
            t = m.db.session.get(m.WarehouseTransfer, 42)
            self.assertEqual(json.loads(t.history_snapshot)['product_name'], 'Same name')
            self.assertEqual(t.idempotency_key, 'legacy-key')
            self.assertEqual(m.db.session.get(m.TransferRequest, 'legacy-key').transfer_id, 42)
            self.assertEqual(m.db.session.execute(text('PRAGMA foreign_keys')).scalar(), 1)
            self.assertEqual(m.db.session.execute(text('PRAGMA foreign_key_check')).all(), [])
            self.assertEqual(m.db.session.execute(text('SELECT transfer_id, amount FROM transfer_accounting_reference')).one(), (42, 600))
            m.db.session.execute(text('DROP TABLE transfer_accounting_reference'))
            m.db.session.commit()
            names = set(m.db.session.execute(text("SELECT name FROM sqlite_master WHERE tbl_name='warehouse_transfer'")).scalars())
            self.assertTrue({'legacy_transfer_notes', 'legacy_transfer_trigger'} <= names)
            m.db.session.get(m.Product, self.product).name = 'Changed after migration'
            m.db.session.commit()
            m._migrate_transfer_history()
            self.assertEqual(json.loads(m.db.session.get(m.WarehouseTransfer, 42).history_snapshot)['product_name'], 'Same name')

    def test_legacy_rebuild_rolls_back_on_failure_and_restores_foreign_keys(self):
        m = self.module
        with self.app.app_context():
            self.legacy_table()
            def fail_rename(conn, cursor, statement, parameters, context, executemany):
                if statement.startswith('ALTER TABLE warehouse_transfer_history_new RENAME'):
                    raise RuntimeError('injected migration failure')
            event.listen(m.db.engine, 'before_cursor_execute', fail_rename)
            try:
                with self.assertRaisesRegex(RuntimeError, 'injected'):
                    m._migrate_transfer_history()
            finally:
                event.remove(m.db.engine, 'before_cursor_execute', fail_rename)
            self.assertEqual(m.db.session.execute(text('SELECT id FROM warehouse_transfer')).scalar(), 42)
            self.assertEqual(m.db.session.execute(text('PRAGMA foreign_keys')).scalar(), 1)
            self.assertFalse(next(c for c in inspect(m.db.engine).get_columns('warehouse_transfer') if c['name'] == 'product_id')['nullable'])
            self.assertNotIn('warehouse_transfer_history_new', inspect(m.db.engine).get_table_names())
            m.db.session.commit()
            m._migrate_transfer_history()

    def test_legacy_migration_backfill_with_accounting_enabled(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        m = self.module
        with self.app.app_context():
            self.legacy_table()
            with patch.object(m.accounting, 'config', return_value=SimpleNamespace(currency=m.get_currency_code())):
                m._migrate_transfer_history()
                t = m.db.session.get(m.WarehouseTransfer, 42)
                self.assertEqual(json.loads(t.history_snapshot)['product_name'], 'Same name')
                # Financial fields and already-captured snapshots remain immutable.
                t.quantity = 999
                with self.assertRaises(m.AccountingError):
                    m.db.session.commit()
                m.db.session.rollback()
                t = m.db.session.get(m.WarehouseTransfer, 42)
                t.history_snapshot = '{"tampered": true}'
                with self.assertRaises(m.AccountingError):
                    m.db.session.commit()
                m.db.session.rollback()

    def test_batch_grouping_search_and_batch_print(self):
        m = self.module
        with self.app.app_context():
            second = m.Product(name='Second Product', sku='SKU-SECOND', product_number='PN-SECOND',
                               price=10, cost=5, stock=0, branch_id=self.a)
            m.db.session.add(second)
            m.db.session.flush()
            m.db.session.add(m.WarehouseInventory(product_id=second.id, quantity=20, batch_number='LOT-B'))
            m.db.session.commit()
            second_id = second.id

        r1 = self.transfer(quantity=3, notes='Morning dispatch', idempotency_key='batch-k1', transfer_batch_id='TB-BATCH-001')
        self.assertEqual(r1.status_code, 200, r1.json)
        r2 = self.transfer(product_id=second_id, quantity=4, notes='Morning dispatch', idempotency_key='batch-k2', transfer_batch_id='TB-BATCH-001')
        self.assertEqual(r2.status_code, 200, r2.json)
        bad = self.transfer(quantity=1, transfer_batch_id='x' * 65)
        self.assertEqual(bad.status_code, 400)

        client = self.client()
        listing = client.get('/api/warehouse/transfers').json
        self.assertEqual(listing['total'], 1)
        self.assertEqual(len(listing['items']), 1)
        batch = listing['items'][0]
        self.assertTrue(batch['is_batch'])
        self.assertEqual(batch['item_count'], 2)
        self.assertEqual(batch['total_quantity'], 7)
        self.assertEqual(batch['id'], r1.json['transfer_id'])
        self.assertEqual(len(batch['items']), 2)

        # Searching for the second item returns the whole batch with both items.
        searched = client.get('/api/warehouse/transfers?search=SKU-SECOND').json
        self.assertEqual(searched['total'], 1)
        self.assertEqual(len(searched['items'][0]['items']), 2)

        # Printing either item's ID renders the full batch document identically.
        p1 = client.get(f"/warehouse/transfers/{r1.json['transfer_id']}/print")
        p2 = client.get(f"/warehouse/transfers/{r2.json['transfer_id']}/print")
        self.assertEqual(p1.status_code, 200)
        self.assertEqual(p1.data, p2.data)
        self.assertIn(b'Warehouse Transfer Record', p1.data)
        self.assertIn(b'Same name', p1.data)
        self.assertIn(b'Second Product', p1.data)
        self.assertIn(b'SKU-SECOND', p1.data)
        self.assertIn(b'Total (2 products)', p1.data)
        self.assertIn(b'Morning dispatch', p1.data)