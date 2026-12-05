"""Measure Accounting APIs against synthetic, disposable SQLite data at million-row scale.

Usage: python benchmark_accounting_scale.py --rows 1000000
Copies only source files into a temporary disposable checkout, seeds synthetic
accounting tables with SQLite executemany, syncs rollups once, and benchmarks
first page, second page, deep keyset page, prefix search, and statements.
"""

import argparse
from datetime import date as Date, datetime, timedelta
import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tempfile
import time


def disposable_environment(checkout):
    allowed = ('PATH', 'SystemRoot', 'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'TEMP',
               'TMP', 'TMPDIR', 'HOME', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA', 'LANG', 'LC_ALL')
    env = {key: os.environ[key] for key in allowed if key in os.environ}
    env.update(
        SECRET_KEY='disposable-accounting-benchmark-only',
        PYTHONPATH=str(checkout),
        PYTHONIOENCODING='utf-8',
        PYTHONDONTWRITEBYTECODE='1',
        POS_ACC_SCALE_DISPOSABLE='1',
    )
    return env


def copy_source(source, checkout):
    checkout.mkdir()
    for path in source.glob('*.py'):
        shutil.copy2(path, checkout / path.name)
    shutil.copytree(
        source / 'templates', checkout / 'templates',
        ignore=shutil.ignore_patterns('.env*', '*.db', '*.db-*', '*.sqlite*', '*.bak', '__pycache__'),
    )
    (checkout / '.accounting-scale-disposable').write_text('synthetic only', encoding='utf-8')


def seed_accounting(m, rows, chunk_size=25000):
    with m.app.app_context():
        branch1 = m.Branch(name='Scale Main Shop', code='SMS', is_active=True)
        branch2 = m.Branch(name='Scale Quiet Shop', code='SQS', is_active=True)
        m.db.session.add_all([branch1, branch2])
        m.db.session.flush()
        user = m.User(username='scale-boss', password='unused', role='boss', branch_id=branch1.id)
        m.db.session.add(user)
        m.db.session.commit()

        today = m.accounting.today()
        currency = m.get_currency_code()
        start_date = today - timedelta(days=365)
        now = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')
        identity = {'user': user.id, 'branch1': branch1.id, 'branch2': branch2.id,
                    'today': today.isoformat(), 'start_date': start_date.isoformat()}

        database = Path(m.db.engine.url.database).resolve()
        database.relative_to(Path(__file__).resolve().parent)
        m.db.session.remove()

        raw = m.db.engine.raw_connection()
        try:
            cur = raw.cursor()
            cur.execute('PRAGMA synchronous=OFF')
            cur.execute('PRAGMA journal_mode=WAL')
            cur.execute('PRAGMA cache_size=-65536')

            # Config & locations
            cur.execute(
                'INSERT INTO accounting_config (id, currency, start_date, activated_at) VALUES (1, ?, ?, ?)',
                (currency, start_date.isoformat(), now),
            )
            cur.execute("INSERT INTO accounting_location (id, branch_id, kind, name) VALUES (1, NULL, 'warehouse', 'Central Warehouse')")
            cur.execute("INSERT INTO accounting_location (id, branch_id, kind, name) VALUES (2, ?, 'branch', 'Scale Main Shop')", (branch1.id,))
            cur.execute("INSERT INTO accounting_location (id, branch_id, kind, name) VALUES (3, ?, 'branch', 'Scale Quiet Shop')", (branch2.id,))

            # Suppliers, customers, products (bounded dimension tables + large products for FIFO)
            supplier_count = 500
            customer_count = 5000
            product_count = min(rows, 200000)
            cur.executemany(
                'INSERT INTO supplier (id, name, is_active, branch_id, created_at, updated_at) VALUES (?,?,?,?,?,?)',
                [(100 + i, 'RareScaleSupplier' if i == 0 else f'Scale Supplier {i:05d}', 1, branch1.id, now, now)
                 for i in range(supplier_count)],
            )
            cur.executemany(
                'INSERT INTO customer (id, name, branch_id, created_at) VALUES (?,?,?,?)',
                [(100 + i, 'RareScaleCustomer' if i == 0 else f'Scale Customer {i:06d}', branch1.id, now)
                 for i in range(customer_count)],
            )
            for start in range(0, product_count, chunk_size):
                end = min(start + chunk_size, product_count)
                cur.executemany(
                    'INSERT INTO product (id, name, barcode, sku, price, cost, stock, tax_rate, branch_id) VALUES (?,?,?,?,?,?,?,?,?)',
                    [(100 + i, 'RareScaleProduct' if i == product_count // 2 else f'Scale Product {i:07d}',
                      f'BAR-{i:07d}', f'SKU-{i:07d}', 100.0, 50.0, 5, 0, branch1.id)
                     for i in range(start, end)],
                )
            raw.commit()

            # Seed journals (rows) + 2 lines each (2 * rows!) + documents, payables, assets, debts, layers
            dates = [(start_date + timedelta(days=d)).isoformat() for d in range(366)]
            rare = rows // 2
            doc_rows = min(rows, 500000)
            sub_rows = min(rows, 250000)

            for start in range(0, rows, chunk_size):
                end = min(start + chunk_size, rows)
                j_batch = []
                l_batch = []
                for i in range(start, end):
                    jid = 1000 + i
                    dstr = dates[i % len(dates)]
                    is_exp = (i % 5 == 0)
                    stype = 'expense' if is_exp else 'sale'
                    memo = 'RareScaleJournal: special' if i == rare else (
                        f'Vendor {i:07d}: Rent payment' if is_exp else f'Sale TXN-{i:07d}'
                    )
                    loc = 3 if (i % 1000 == 0) else (1 if is_exp else 2)
                    j_batch.append((jid, f'bench:{jid}', stype, dstr, memo, currency, user.id, None))
                    if is_exp:
                        l_batch.append((jid * 2, jid, loc, 'RENT', 1000, f'Vendor {i:07d}'))
                        l_batch.append((jid * 2 + 1, jid, loc, 'CASH', -1000, f'Vendor {i:07d}'))
                    else:
                        l_batch.append((jid * 2, jid, loc, 'CASH', 2500, None))
                        l_batch.append((jid * 2 + 1, jid, loc, 'SALES', -2500, None))
                cur.executemany(
                    'INSERT INTO accounting_journal (id, source_key, source_type, date, memo, currency, actor_id, reversal_of) VALUES (?,?,?,?,?,?,?,?)',
                    j_batch,
                )
                cur.executemany(
                    'INSERT INTO accounting_line (id, journal_id, location_id, account_code, amount_minor, reference) VALUES (?,?,?,?,?,?)',
                    l_batch,
                )
                raw.commit()
                if end == rows or end % 100000 == 0:
                    print(f'Seeded {end:,} / {rows:,} journals ({end * 2:,} lines)', flush=True)

            # Documents (with sizable JSON snapshots to prove list deferral)
            snap_json = json.dumps({'transaction_id': 'BENCH', 'items': [{'name': 'Item', 'qty': 1, 'note': 'x' * 200}]})
            for start in range(0, doc_rows, chunk_size):
                end = min(start + chunk_size, doc_rows)
                cur.executemany(
                    'INSERT INTO accounting_document (id, source_key, kind, location_id, date, number, snapshot, total_minor) VALUES (?,?,?,?,?,?,?,?)',
                    [(1000 + i, f'doc:{i}', ('sales', 'purchase')[i % 2], 2 if i % 2 == 0 else 1,
                      dates[i % len(dates)],
                      'SI-RARE9999' if i == doc_rows // 2 else f'SI-{1000 + i:08d}',
                      snap_json, 2500)
                     for i in range(start, end)],
                )
                raw.commit()

            # Assets, Payables, Debts, FIFO Layers
            for start in range(0, sub_rows, chunk_size):
                end = min(start + chunk_size, sub_rows)
                cur.executemany(
                    'INSERT INTO accounting_asset (id, location_id, name, category, acquired_on, cost_minor, salvage_minor, life_months, accumulated_minor, status) VALUES (?,?,?,?,?,?,?,?,?,?)',
                    [(1000 + i, 1 if i % 2 == 0 else 2,
                      'RareScaleAsset' if i == sub_rows // 2 else f'Scale Asset {i:07d}',
                      'Equipment', dates[i % len(dates)], 50000, 0, 60, 0, 'active' if i % 4 else 'disposed')
                     for i in range(start, end)],
                )
                cur.executemany(
                    'INSERT INTO accounting_payable (id, location_id, supplier_id, reference, invoice_date, total_minor, balance_minor, source_key) VALUES (?,?,?,?,?,?,?,?)',
                    [(1000 + i, 1, 100 + (i % supplier_count),
                      'RarePayableRef' if i == sub_rows // 2 else f'BILL-{i:07d}',
                      dates[i % len(dates)], 10000, 10000 if i % 3 else 0, f'pay:{i}')
                     for i in range(start, end)],
                )
                cur.executemany(
                    'INSERT INTO debt (id, customer_id, sale_id, branch_id, amount, balance, status) VALUES (?,?,?,?,?,?,?)',
                    [(1000 + i, 100 + (i % customer_count), 1000 + i, branch1.id, 100.0, 50.0 if i % 2 == 0 else 0.0, 'pending')
                     for i in range(start, end)],
                )
                raw.commit()

            for start in range(0, product_count, chunk_size):
                end = min(start + chunk_size, product_count)
                cur.executemany(
                    'INSERT INTO accounting_layer (id, location_id, product_id, source_key, received_at, quantity, remaining, value_minor, remaining_minor) VALUES (?,?,?,?,?,?,?,?,?)',
                    [(1000 + i, 2 if i % 2 == 0 else 1, 100 + i, f'layer:{i}', now, 5, 5, 25000, 25000)
                     for i in range(start, end)],
                )
                raw.commit()
            print(f'Seeded documents={doc_rows:,}, assets/payables/debts={sub_rows:,}, layers={product_count:,}', flush=True)
        finally:
            raw.close()

        # Sync rollups once (simulating maintained runtime state)
        t0 = time.perf_counter()
        m.accounting.ensure_rollups_synced()
        print(f'Initial rollup sync completed in {time.perf_counter() - t0:.2f}s', flush=True)
        identity['rows'] = rows
        identity['doc_rows'] = doc_rows
        identity['sub_rows'] = sub_rows
        identity['product_count'] = product_count
        return identity


def measure_requests(m, identity, repeats):
    from sqlalchemy import event
    from accounting_paging import encode_cursor

    client = m.app.test_client()
    with client.session_transaction() as sess:
        sess.update(user_id=identity['user'], username='scale-boss', role='boss', branch_id=identity['branch1'])

    routes = {
        'statements_balance_sheet': ('/api/accounting/statements', {'kind': 'balance-sheet', 'start': identity['start_date'], 'end': identity['today']}),
        'statements_trial_balance': ('/api/accounting/statements', {'kind': 'trial-balance', 'start': identity['start_date'], 'end': identity['today']}),
        'statements_pl_location': ('/api/accounting/statements', {'kind': 'profit-loss', 'location_id': '2', 'start': identity['start_date'], 'end': identity['today']}),
        'journals_first_120': ('/api/accounting/journals', {'per_page': '120'}),
        'journals_quiet_branch_120': ('/api/accounting/journals', {'location_id': '3', 'per_page': '120'}),
        'journals_rare_prefix': ('/api/accounting/journals', {'q': 'RareScaleJournal', 'per_page': '120'}),
        'expenses_first_120': ('/api/accounting/expenses', {'per_page': '120'}),
        'expenses_loc_120': ('/api/accounting/expenses', {'location_id': '1', 'per_page': '120'}),
        'assets_first_120': ('/api/accounting/assets', {'per_page': '120'}),
        'assets_rare_prefix': ('/api/accounting/assets', {'q': 'RareScaleAsset', 'per_page': '120'}),
        'payables_first_120': ('/api/accounting/payables', {'per_page': '120'}),
        'payables_open_120': ('/api/accounting/payables', {'location_id': '1', 'only_open': 'true', 'per_page': '120'}),
        'receivables_first_120': ('/api/accounting/receivables', {'location_id': '2', 'per_page': '120'}),
        'inventory_first_120': ('/api/accounting/inventory', {'per_page': '120'}),
        'inventory_loc_120': ('/api/accounting/inventory', {'location_id': '2', 'per_page': '120'}),
        'invoices_first_120': ('/api/accounting/invoices', {'per_page': '120'}),
        'invoices_rare_prefix': ('/api/accounting/invoices', {'q': 'SI-RARE', 'per_page': '120'}),
    }

    results = {}
    with m.app.app_context():
        engine = m.db.engine
        for name, (path, params) in routes.items():
            samples, statements, payload, status = [], [], None, None

            def capture(connection, cursor, statement, parameters, context, executemany):
                if statement.lstrip().upper().startswith('SELECT'):
                    statements.append((statement, parameters))

            for _ in range(repeats):
                statements.clear()
                m.db.session.remove()
                event.listen(engine, 'before_cursor_execute', capture)
                t0 = time.perf_counter()
                try:
                    resp = client.get(path, query_string=params)
                    payload, status = resp.get_json(), resp.status_code
                    samples.append((time.perf_counter() - t0) * 1000)
                finally:
                    event.remove(engine, 'before_cursor_execute', capture)
                if status != 200:
                    raise RuntimeError(f'{name}: HTTP {status}: {payload}')

            entry = {
                'median_ms': round(statistics.median(samples), 3),
                'selects': len(statements),
                'response_kb': round(len(resp.data) / 1024, 1),
            }
            if 'items' in payload:
                entry['items'] = len(payload['items'])
                entry['has_more'] = payload['has_more']
                if payload.get('next_cursor') and name.endswith('_first_120'):
                    t0 = time.perf_counter()
                    r2 = client.get(path, query_string=dict(params, cursor=payload['next_cursor']))
                    entry['page2_ms'] = round((time.perf_counter() - t0) * 1000, 3)
                    assert r2.status_code == 200
            results[name] = entry
            print(f'{name:28s}: {entry["median_ms"]:7.3f} ms | {entry["selects"]} SELECTs | {entry.get("items", "-")} items | {entry["response_kb"]} KB', flush=True)

        # Deep keyset page near the very end of 1M journals (row ~1500 out of 1,001,000!)
        mid_date = Date.fromisoformat(identity['start_date']) + timedelta(days=5)
        with m.app.test_request_context('/api/accounting/journals', query_string={'per_page': '120'}):
            from flask import session
            session.update(user_id=identity['user'], branch_id=identity['branch1'])
            deep_cursor = encode_cursor([mid_date, 2000])
        t0 = time.perf_counter()
        deep_resp = client.get('/api/accounting/journals', query_string={'per_page': '120', 'cursor': deep_cursor})
        deep_ms = round((time.perf_counter() - t0) * 1000, 3)
        assert deep_resp.status_code == 200
        results['journals_deep_keyset_120'] = {'median_ms': deep_ms, 'items': len(deep_resp.get_json()['items'])}
        print(f'{"journals_deep_keyset_120":28s}: {deep_ms:7.3f} ms | {len(deep_resp.get_json()["items"])} items', flush=True)

    return results


def worker(args):
    root = Path(__file__).resolve().parent
    if (os.environ.get('POS_ACC_SCALE_DISPOSABLE') != '1'
            or not (root / '.accounting-scale-disposable').is_file()):
        raise RuntimeError('Worker requires launcher-created disposable checkout')
    sys.path.insert(0, str(root))
    import app as m
    m.app.config.update(TESTING=True)
    t0 = time.perf_counter()
    try:
        identity = seed_accounting(m, args.rows)
        seeded = round(time.perf_counter() - t0, 2)
        report = {
            'journals': args.rows,
            'lines': args.rows * 2,
            'documents': identity['doc_rows'],
            'assets_payables_debts_each': identity['sub_rows'],
            'fifo_layers': identity['product_count'],
            'seed_seconds': seeded,
            'requests': measure_requests(m, identity, args.repeats),
        }
        (root / 'benchmark-report.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    finally:
        with m.app.app_context():
            m.db.session.remove()
            m.db.engine.dispose()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rows', type=int, default=500000, help='journals to seed (lines = 2x rows)')
    parser.add_argument('--repeats', type=int, default=3)
    parser.add_argument('--worker', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.worker:
        worker(args)
        return 0
    source = Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory(prefix='pos-accounting-scale-') as directory:
        checkout = Path(directory) / 'source'
        copy_source(source, checkout)
        result = subprocess.run(
            [sys.executable, '-B', str(checkout / Path(__file__).name),
             '--worker', '--rows', str(args.rows), '--repeats', str(args.repeats)],
            cwd=checkout, env=disposable_environment(checkout),
        )
        return result.returncode


if __name__ == '__main__':
    raise SystemExit(main())
