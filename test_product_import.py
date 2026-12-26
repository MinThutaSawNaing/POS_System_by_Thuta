"""Product import HTTP contracts; run only through the disposable run_tests.py."""
import io
import json
import base64
import os
import posixpath
import unittest
import importlib.util
from pathlib import Path
import shutil
import sys
import tempfile
from unittest.mock import patch
from zipfile import ZipFile, ZIP_DEFLATED
from xml.etree import ElementTree as ET
from flask import Flask
from itsdangerous import URLSafeTimedSerializer
from sqlalchemy.exc import IntegrityError

import xlsxwriter

def workbook(rows):
    output = io.BytesIO()
    book = xlsxwriter.Workbook(output, {'in_memory': True})
    sheet = book.add_worksheet()
    for index, row in enumerate(rows):
        sheet.write_row(index, 0, row)
    book.close()
    return output.getvalue()


# A 1x1 PNG, the smallest picture a workbook can carry.
PNG_1PX = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFAAH/q842iQAAAABJRU5ErkJggg=='


def picture_workbook(rows, column=None):
    """Same rows, with a picture pasted into each data row's picture column."""
    output = io.BytesIO()
    book = xlsxwriter.Workbook(output, {'in_memory': True})
    sheet = book.add_worksheet()
    for index, row in enumerate(rows):
        sheet.write_row(index, 0, row)
    photo_column = len(rows[0]) - 1 if column is None else column
    for index in range(1, len(rows)):
        sheet.insert_image(index, photo_column, 'photo.png',
                           {'image_data': io.BytesIO(base64.b64decode(PNG_1PX))})
    book.close()
    return output.getvalue()


def rewrite_picture_relationships(content, parts, external=False):
    """Model package-root targets without adding another spreadsheet library."""
    output = io.BytesIO()
    with ZipFile(io.BytesIO(content)) as source, ZipFile(output, 'w', ZIP_DEFLATED) as target:
        for member in source.infolist():
            blob = source.read(member.filename)
            if any(member.filename.startswith('xl/' + part + '/_rels/') for part in parts):
                tree = ET.fromstring(blob)
                base = posixpath.dirname(posixpath.dirname(member.filename))
                for relation in tree:
                    if external:
                        relation.set('Target', 'https://example.invalid/photo.png')
                        relation.set('TargetMode', 'External')
                    else:
                        path = posixpath.normpath(posixpath.join(base, relation.get('Target')))
                        relation.set('Target', '/' + path)
                blob = ET.tostring(tree)
            target.writestr(member, blob)
    return output.getvalue()


class ProductImportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix='pos-import-')
        root = Path(cls.temporary.name)
        shutil.copytree(Path(__file__).parent / 'templates', root / 'templates')
        original = Flask.__init__

        def isolated_init(application, *args, **kwargs):
            kwargs.update(root_path=str(root), instance_path=str(root / 'instance'))
            original(application, *args, **kwargs)

        spec = importlib.util.spec_from_file_location('_product_import_test_app', Path(__file__).with_name('app.py'))
        cls.m = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cls.m
        with patch.object(Flask, '__init__', isolated_init):
            spec.loader.exec_module(cls.m)
        for name in ('app', 'db', 'Branch', 'Category', 'Product', 'Unit', 'User',
                     'CatalogCommit', 'Sale', 'SaleItem', 'WarehouseInventory',
                     'Promotion', 'Supplier', 'PurchaseOrder', 'PurchaseOrderItem', 'GoodsReceipt'):
            globals()[name] = getattr(cls.m, name)
        app.config.update(TESTING=True)

    @classmethod
    def tearDownClass(cls):
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
        cls.temporary.cleanup()

    def setUp(self):
        self.ctx = app.app_context()
        self.ctx.push()
        db.drop_all()
        db.create_all()
        self.branch = Branch(name='Local', code='LOCAL', is_default=True)
        self.other = Branch(name='Other', code='OTHER')
        db.session.add_all([self.branch, self.other])
        db.session.flush()
        self.user = User(username='import-manager', password='unused', role='manager', branch_id=self.branch.id)
        self.unit = Unit(name='Piece', symbol='pc', is_active=True)
        db.session.add_all([self.user, self.unit])
        db.session.commit()
        self.client = app.test_client()
        with self.client.session_transaction() as session:
            session.update(user_id=self.user.id, role='manager', branch_id=self.branch.id)

    def tearDown(self):
        db.session.remove()
        self.ctx.pop()

    def post(self, action, content, **fields):
        data = {'file': (io.BytesIO(content), 'products.xlsx'), 'duplicate_mode': 'skip'}
        data.update(fields)
        return self.client.post('/api/products/import/' + action, data=data)

    def test_template_preview_commit_creates_zero_stock_catalog(self):
        response = self.client.get('/api/products/import/template')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data.startswith(b'PK'))
        # The template offers a Photo column for pasted pictures.
        from product_import import _xlsx
        header = next(cells for number, cells in _xlsx(response.data)[0] if number == 1)
        self.assertEqual([cell[0] for cell in header],
                         ['Name', 'Barcode', 'SKU', 'Product Code', 'Price', 'Cost', 'Top Level Category (Group)', 'Category', 'Unit', 'Tax Rate', 'Photo'])
        content = workbook([['Name', 'Barcode', 'Price', 'Unit', 'Stock'], ['Tea', '0000123', 12.5, 'pc', 99]])
        response = self.post('preview', content)
        self.assertEqual(response.status_code, 200, response.get_json())
        preview = response.get_json()
        self.assertEqual(preview['preview']['summary'], {'create': 1, 'update': 0, 'skip': 0, 'error': 0})
        self.assertTrue(preview['warnings'])
        self.assertEqual(Product.query.count(), 0)
        result = self.post('commit', content, preview_token=preview['preview_token'])
        self.assertEqual(result.status_code, 200, result.get_json())
        product = Product.query.one()
        self.assertEqual((product.name, product.barcode, product.stock, product.unit_id), ('Tea', '0000123', 0, self.unit.id))
        self.assertEqual(self.post('commit', content, preview_token=preview['preview_token']).status_code, 409)

    def preview(self, rows, **fields):
        content = workbook(rows)
        response = self.post('preview', content, **fields)
        self.assertEqual(response.status_code, 200, response.get_json())
        return content, response.get_json()

    def test_all_branch_import_is_atomic_and_keeps_existing_stock(self):
        original = self.product()
        inactive = Branch(name='Closed', code='CLOSED', is_active=False)
        db.session.add(inactive)
        db.session.commit()
        content, preview = self.preview([['Name', 'Barcode', 'Price', 'Stock'], ['Tea', 'T', 20, 99]],
                                        catalog_scope='all', duplicate_mode='update')
        self.assertEqual(preview['preview']['summary'], {'create': 1, 'update': 1, 'skip': 0, 'error': 0})
        self.assertEqual({row['branch'] for row in preview['preview']['rows']}, {'Local', 'Other'})
        token = preview['preview_token']
        self.assertEqual(self.post('commit', content, duplicate_mode='update', preview_token=token).status_code, 409)
        self.assertEqual(Product.query.count(), 1)
        response = self.post('commit', content, catalog_scope='all', duplicate_mode='update', preview_token=token)
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual((original.stock, original.price, original.catalog_id), (17, 20, 'keep-catalog'))
        copied = Product.query.filter_by(branch_id=self.other.id).one()
        self.assertEqual((copied.stock, copied.catalog_id), (0, original.catalog_id))
        self.assertEqual(Product.query.filter_by(branch_id=inactive.id).count(), 0)

    def test_new_barcode_less_copies_share_warehouse_catalog_identity(self):
        content, preview = self.preview([['Name', 'SKU', 'Price'], ['Tea', 'T-SKU', 20]], catalog_scope='all')
        result = self.post('commit', content, catalog_scope='all', preview_token=preview['preview_token'])
        self.assertEqual(result.status_code, 200, result.get_json())
        self.assertEqual(Product.query.count(), 2)
        self.assertEqual(len({p.catalog_id for p in Product.query.all()}), 1)

    def test_scoped_export_can_be_previewed_without_copying_rows_between_branches(self):
        self.product(name='Tea', barcode='00023')
        self.product(name='Coffee', barcode='00024', branch_id=self.other.id)
        export = self.client.get('/api/products/export?format=xlsx&catalog_scope=all')
        self.assertEqual(export.status_code, 200)
        preview = self.post('preview', export.data, catalog_scope='all')
        self.assertEqual(preview.status_code, 200, preview.get_json())
        actions = preview.get_json()['preview']['rows']
        self.assertCountEqual([(row['branch'], row['barcode'], row['action']) for row in actions],
                              [('Local', '00023', 'skip'), ('Other', '00024', 'skip')])
        self.assertEqual(self.post('preview', export.data).status_code, 400)
        pdf = self.client.get('/api/products/export?format=pdf&catalog_scope=all&q=cof&search_mode=prefix')
        self.assertEqual(pdf.status_code, 200)
        self.assertTrue(pdf.data.startswith(b'%PDF'))

    def test_difference_monitor_finds_missing_products_even_with_equal_counts(self):
        self.product(name='Shared', barcode='A')
        self.product(name='Shared renamed', barcode='A', branch_id=self.other.id, catalog_id='shared-other')
        self.product(name='Only at Local', barcode='B', catalog_id='local-only')
        self.product(name='Only at Other', barcode='C', branch_id=self.other.id, catalog_id='other-only')
        result = self.client.get(f'/api/products/differences?compare_branch={self.other.id}')
        self.assertEqual(result.status_code, 200)
        data = result.get_json()
        self.assertEqual(data['counts'], {str(self.branch.id): 2, str(self.other.id): 2})
        self.assertEqual([(r['name'], r['missing']) for r in data['items']],
                         [('Only at Local', [self.other.id]), ('Only at Other', [self.branch.id])])
        with self.client.session_transaction() as session:
            session['role'] = 'cashier'
        for path in ('/api/products/differences', '/api/products/export?catalog_scope=all'):
            self.assertEqual(self.client.get(path).status_code, 403)

    def test_difference_monitor_compares_only_selected_active_branches(self):
        third = Branch(name='Third', code='THIRD')
        excluded = Branch(name='Excluded', code='EXCL')
        inactive = Branch(name='Closed', code='CLOSED', is_active=False)
        db.session.add_all([third, excluded, inactive])
        db.session.commit()
        self.product(name='Target only', barcode='T', branch_id=self.other.id, catalog_id='target-only')
        self.product(name='Comparison only', barcode='C', branch_id=third.id, catalog_id='comparison-only')
        self.product(name='Not selected', barcode='X', branch_id=excluded.id, catalog_id='not-selected')
        path = '/api/products/differences'
        options = self.client.get(path, query_string={'options': 1}).get_json()
        self.assertEqual(options['current_branch'], self.branch.id)
        self.assertEqual({branch['id'] for branch in options['branches']},
                         {self.branch.id, self.other.id, third.id, excluded.id})
        query = [('target_branch', self.other.id), ('compare_branch', self.branch.id), ('compare_branch', third.id)]
        response = self.client.get(path, query_string=query)
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data['baseline'], self.other.id)
        self.assertEqual(data['counts'], {str(self.other.id): 1, str(self.branch.id): 0, str(third.id): 1})
        self.assertEqual(data['summary'], dict(missing_from_target=1, missing_from_comparisons=1, needs_review=0))
        self.assertEqual({item['name'] for item in data['items']}, {'Target only', 'Comparison only'})
        with self.client.session_transaction() as session:
            self.assertEqual(session['branch_id'], self.branch.id)
        for invalid in (query[:1], query + [('compare_branch', inactive.id)], query + [('compare_branch', self.other.id)]):
            self.assertEqual(self.client.get(path, query_string=invalid).status_code, 400)

    def test_difference_monitor_flags_identifier_conflicts_and_unverified_matches(self):
        self.product(name='Target label', barcode='ABC', catalog_id='clone')
        self.product(name='Other label', barcode='DEF', catalog_id='clone', branch_id=self.other.id)
        self.product(name='Unlabeled local', barcode=None, catalog_id='unrelated')
        self.product(name='Unlabeled other', barcode=None, catalog_id='other-unrelated', branch_id=self.other.id)
        response = self.client.get(f'/api/products/differences?target_branch={self.branch.id}&compare_branch={self.other.id}')
        data = response.get_json()
        self.assertEqual(data['summary'], dict(missing_from_target=0, missing_from_comparisons=0, needs_review=3))
        conflict = next(row for row in data['items'] if row['conflict'])
        self.assertEqual(conflict['name'], 'Target label')
        self.assertEqual([record['barcode'] for record in conflict['records']], ['ABC', 'DEF'])
        self.assertEqual(sum(row['unverified'] for row in data['items']), 2)

    def test_difference_monitor_hides_identical_unlabeled_products_and_reports_name_matches(self):
        # Same name and no barcode/SKU in every compared branch is the same
        # product, so it must not be reported as a difference.
        self.product(name='Loose Tea', barcode=None, catalog_id='loose-local')
        self.product(name='  loose   tea ', barcode=None, catalog_id='loose-other', branch_id=self.other.id)
        path = f'/api/products/differences?target_branch={self.branch.id}&compare_branch={self.other.id}'
        data = self.client.get(path).get_json()
        self.assertEqual(data['items'], [])
        self.assertEqual(data['summary'], dict(missing_from_target=0, missing_from_comparisons=0, needs_review=0))
        # A name-only match that is absent from one branch is reported once and
        # still asks the manager to verify it.
        self.product(name='Loose Coffee', barcode=None, catalog_id='coffee-local')
        data = self.client.get(path).get_json()
        self.assertEqual(len(data['items']), 1)
        item = data['items'][0]
        self.assertEqual((item['name'], item['missing'], item['unverified']),
                         ('Loose Coffee', [self.other.id], True))
        self.assertEqual(data['summary'], dict(missing_from_target=0, missing_from_comparisons=0, needs_review=1))

    def test_difference_monitor_filters_rows_by_branch_and_review_state(self):
        self.product(name='Only local', barcode='B', catalog_id='local-only')
        self.product(name='Only other', barcode='C', branch_id=self.other.id, catalog_id='other-only')
        path = '/api/products/differences'
        query = {'target_branch': self.branch.id, 'compare_branch': self.other.id}
        every = self.client.get(path, query_string=query).get_json()
        self.assertEqual((every['total'], every['overall_total']), (2, 2))
        self.assertEqual(every['filter'], {'mode': 'all', 'branch': None})
        self.assertEqual(every['missing_counts'], {str(self.branch.id): 1, str(self.other.id): 1})
        self.assertEqual([row['name'] for row in every['items']], ['Only local', 'Only other'])

        missing_other = self.client.get(path, query_string=dict(
            query, filter='missing_from_branch', filter_branch=self.other.id)).get_json()
        self.assertEqual([row['name'] for row in missing_other['items']], ['Only local'])
        self.assertEqual((missing_other['total'], missing_other['overall_total']), (1, 2))
        self.assertEqual(missing_other['filter'], {'mode': 'missing_from_branch', 'branch': self.other.id})
        # Filtering narrows the rows, never the totals the summary reports.
        self.assertEqual(missing_other['summary'], every['summary'])

        missing_target = self.client.get(path, query_string=dict(
            query, filter='missing_from_target')).get_json()
        self.assertEqual([row['name'] for row in missing_target['items']], ['Only other'])

        review = self.client.get(path, query_string=dict(query, filter='needs_review')).get_json()
        self.assertEqual(review['items'], [])
        self.assertEqual(review['overall_total'], 2)

        for invalid in ({'filter': 'everything'}, {'filter': 'missing_from_branch'},
                        {'filter': 'missing_from_branch', 'filter_branch': 987654}):
            self.assertEqual(self.client.get(path, query_string=dict(query, **invalid)).status_code, 400)

    def test_difference_monitor_needs_review_filter_keeps_conflicts_only(self):
        self.product(name='Target label', barcode='ABC', catalog_id='clone')
        self.product(name='Other label', barcode='DEF', catalog_id='clone', branch_id=self.other.id)
        self.product(name='Only local', barcode='B', catalog_id='local-only')
        data = self.client.get('/api/products/differences', query_string={
            'target_branch': self.branch.id, 'compare_branch': self.other.id,
            'filter': 'needs_review'}).get_json()
        self.assertEqual((data['total'], data['overall_total']), (1, 2))
        self.assertTrue(data['items'][0]['conflict'])

    def test_difference_monitor_exports_the_filtered_view_as_pdf_and_excel(self):
        self.product(name='Only local', barcode='B', catalog_id='local-only')
        self.product(name='Only other', barcode='C', branch_id=self.other.id, catalog_id='other-only')
        query = {'target_branch': self.branch.id, 'compare_branch': self.other.id,
                 'filter': 'missing_from_branch', 'filter_branch': self.other.id}
        pdf = self.client.get('/api/products/differences/export', query_string=dict(query, format='pdf'))
        self.assertEqual(pdf.status_code, 200)
        self.assertTrue(pdf.data.startswith(b'%PDF'))
        self.assertIn('catalog_differences', pdf.headers['Content-Disposition'])
        xlsx = self.client.get('/api/products/differences/export', query_string=dict(query, format='xlsx'))
        self.assertEqual(xlsx.status_code, 200)
        self.assertTrue(xlsx.data.startswith(b'PK'))
        from product_import import _xlsx
        rows = _xlsx(xlsx.data)[0]
        text = ' '.join(cell[0] for _, cells in rows for cell in cells if cell[0])
        self.assertIn('Only local', text)
        self.assertNotIn('Only other', text)
        # A download always needs an explicit, valid comparison.
        self.assertEqual(self.client.get('/api/products/differences/export?format=pdf').status_code, 400)
        with self.client.session_transaction() as session:
            session['role'] = 'cashier'
        self.assertEqual(self.client.get('/api/products/differences/export',
                                        query_string=dict(query, format='pdf')).status_code, 403)

    def product(self, **fields):
        defaults = dict(name='Tea', barcode='T', price=10, cost=4, stock=17,
                        photo_filename='keep.png', catalog_id='keep-catalog', branch_id=self.branch.id)
        defaults.update(fields)
        product = Product(**defaults)
        db.session.add(product)
        db.session.commit()
        return product

    def test_updates_only_nonblank_catalog_fields_and_preserves_identity(self):
        product = self.product()
        content, preview = self.preview([['Barcode', 'Selling Price', 'Cost Price', 'Name'], ['T', 20, '', 'Renamed']], duplicate_mode='update')
        self.assertEqual(preview['preview']['rows'][0]['action'], 'update')
        self.assertEqual(self.post('commit', content, duplicate_mode='update', preview_token=preview['preview_token']).status_code, 200)
        db.session.expire_all()
        self.assertEqual((product.name, product.price, product.cost, product.stock, product.catalog_id, product.photo_filename),
                         ('Renamed', 20, 4, 17, 'keep-catalog', 'keep.png'))

    def test_sku_is_optional_independent_text_and_previewed(self):
        content, preview = self.preview([
            ['Name', 'Barcode', 'SKU', 'Price'],
            ['Tea', '0000123', '0000456', 12],
            ['Coffee', '', '', 8]])
        self.assertEqual(preview['mapping']['sku'], 'SKU')
        self.assertEqual(preview['mapping']['barcode'], 'Barcode')
        self.assertEqual(preview['preview']['rows'][0]['sku'], '0000456')
        self.assertEqual(preview['preview']['summary']['create'], 2)
        self.assertEqual(self.post('commit', content, preview_token=preview['preview_token']).status_code, 200)
        tea = Product.query.filter_by(name='Tea').one()
        self.assertEqual((tea.barcode, tea.sku), ('0000123', '0000456'))
        self.assertIsNone(Product.query.filter_by(name='Coffee').one().sku)

    def test_sku_only_identity_and_blank_or_missing_sku_preserve(self):
        product = self.product(sku='000AbC')
        for headers, row in [(['SKU', 'Price'], ['000abc', 20]),
                             (['Barcode', 'SKU', 'Price'], ['T', '', 21]),
                             (['Barcode', 'Price'], ['T', 22])]:
            with self.subTest(headers=headers):
                content, preview = self.preview([headers, row], duplicate_mode='update')
                self.assertEqual(preview['preview']['summary']['update'], 1)
                self.assertEqual(self.post('commit', content, duplicate_mode='update',
                                          preview_token=preview['preview_token']).status_code, 200)
                db.session.refresh(product)
                self.assertEqual(product.price, row[-1])
                self.assertEqual(product.sku, '000abc')
                self.assertEqual(product.barcode, 'T')

    def test_sku_branch_scope_and_sku_only_does_not_alias_barcode(self):
        self.product(branch_id=self.other.id, sku='0001')
        content, preview = self.preview([['Name', 'SKU', 'Price'], ['Coffee', '0001', 12]])
        self.assertEqual(preview['preview']['summary']['create'], 1)
        self.assertNotIn('barcode', preview['mapping'])
        self.assertEqual(self.post('commit', content, preview_token=preview['preview_token']).status_code, 200)
        product = Product.query.filter_by(branch_id=self.branch.id).one()
        self.assertEqual(product.sku, '0001')
        self.assertIsNone(product.barcode)

    def test_sku_collisions_duplicates_and_length_are_atomic_errors(self):
        self.product(sku='SKU-A')
        self.product(name='Coffee', barcode='C', sku='SKU-B', catalog_id='coffee')
        cases = [
            [['Tea', 'T', 'sku-b', 12]],
            [['Tea', 'NEW', 'sku-a', 12]],
            [['Tea', '', 'unused', 12]],
            [['New', 'N', 'x' * 101, 12]],
            [['New', 'N', 'Repeated', 12], ['Other', 'O', 'REPEATED', 13]],
        ]
        for rows in cases:
            with self.subTest(rows=rows):
                content, preview = self.preview([['Name', 'Barcode', 'SKU', 'Price']] + rows,
                                                duplicate_mode='update')
                self.assertEqual(preview['preview']['summary']['error'], len(rows))
                self.assertEqual(self.post('commit', content, duplicate_mode='update',
                                          preview_token=preview['preview_token']).status_code, 400)
                self.assertEqual(Product.query.count(), 2)

    def test_distinct_identifiers_cannot_update_same_product_twice(self):
        product = self.product(sku='SKU-A')
        content, preview = self.preview([
            ['Barcode', 'SKU', 'Price'], ['T', '', 12], ['', 'sku-a', 25],
        ], duplicate_mode='update')
        self.assertEqual(preview['preview']['summary']['error'], 2, preview)
        for row in preview['preview']['rows']:
            self.assertIn('Repeated file target product', row['message'])
        response = self.post('commit', content, duplicate_mode='update',
                             preview_token=preview['preview_token'])
        self.assertEqual(response.status_code, 400, response.get_json())
        db.session.refresh(product)
        self.assertEqual(product.price, 10)

    def test_barcode_match_can_assign_sku_and_accepts_100_characters(self):
        product = self.product()
        sku = '0' * 100
        content, preview = self.preview([['Barcode', 'SKU'], ['T', sku]], duplicate_mode='update')
        self.assertEqual(preview['preview']['summary']['update'], 1)
        self.assertEqual(self.post('commit', content, duplicate_mode='update',
                                  preview_token=preview['preview_token']).status_code, 200)
        db.session.refresh(product)
        self.assertEqual(product.sku, sku)

    def test_unknown_headers_can_be_remapped_and_effective_mapping_is_signed(self):
        content, initial = self.preview([['Description', 'Scan', 'Retail'], ['Tea', '0001', 12]])
        self.assertEqual(initial['columns'], ['Description', 'Scan', 'Retail'])
        self.assertEqual(initial['mapping'], {})
        self.assertEqual(initial['preview']['summary']['error'], 1)
        mapping = {'name': 'Description', 'barcode': 'Scan', 'price': 'Retail'}
        preview = self.post('preview', content, mapping=json.dumps(mapping)).get_json()
        mapping.update(cost='', category='', unit='', tax_rate='')
        self.assertEqual(self.post('commit', content, mapping=json.dumps(mapping), preview_token=preview['preview_token']).status_code, 200)

    def test_branch_scoped_barcode_and_name_only_never_updates(self):
        self.product(branch_id=self.other.id)
        _, preview = self.preview([['Name', 'Barcode', 'Price'], ['Tea', 'T', 12]])
        self.assertEqual(preview['preview']['summary']['create'], 1)
        self.product()
        _, preview = self.preview([['Name', 'Price'], ['  TEA  ', 99]], duplicate_mode='update')
        self.assertEqual(preview['preview']['summary']['skip'], 1)

    def test_collisions_ambiguous_names_and_repeated_identities_error(self):
        self.product()
        for rows in ([['Tea', 'OTHER', 12]], [['Other', 'N', 1], ['Other', 'M', 2]], [['Other', 'N', 1], ['Else', 'N', 2]]):
            with self.subTest(rows=rows):
                _, preview = self.preview([['Name', 'Barcode', 'Price']] + rows)
                self.assertEqual(preview['preview']['summary']['error'], len(rows))
        self.product(name=' TEA ', barcode='T2', catalog_id='different-catalog')
        _, preview = self.preview([['Name', 'Price'], ['Tea', 12]])
        self.assertEqual(preview['preview']['summary']['error'], 1)

    def test_all_errors_block_atomic_category_and_product_writes(self):
        content, preview = self.preview([['Name', 'Price', 'Category'], ['Good', 12, 'New Category'], ['Bad', -1, 'Other Category']], create_categories='true')
        self.assertIn('create active category', preview['preview']['rows'][0]['message'])
        response = self.post('commit', content, create_categories='true', preview_token=preview['preview_token'])
        self.assertEqual(response.status_code, 400)
        self.assertEqual((Product.query.count(), Category.query.count()), (0, 0))

    def test_category_creation_is_opt_in_active_and_normalized(self):
        rows = [['Name', 'Price', 'Category'], ['Tea', 12, 'Beverage'], ['Coffee', 20, ' beverage ']]
        _, preview = self.preview(rows)
        self.assertEqual(preview['preview']['summary']['error'], 2)
        content, preview = self.preview(rows, create_categories='true')
        self.assertEqual(self.post('commit', content, create_categories='true', preview_token=preview['preview_token']).status_code, 200)
        self.assertEqual(Category.query.count(), 1)
        self.assertEqual(len({p.category_id for p in Product.query.all()}), 1)
        category = Category.query.one()
        category.is_active = False
        db.session.commit()
        _, preview = self.preview([['Name', 'Price', 'Category'], ['Juice', 1, 'Beverage']], create_categories='true')
        self.assertEqual(preview['preview']['summary']['error'], 1)

    def test_category_paths_create_nested_levels_and_reuse_shared_parents(self):
        rows = [['Name', 'Price', 'Category'],
                ['Green shirt', 12, 'Shirt/Man/Streets/Tshirt/Green'],
                ['Blue shirt', 15, ' shirt / MAN / Streets / Tshirt / Blue']]
        content, preview = self.preview(rows, create_categories='true')
        self.assertEqual(preview['preview']['summary']['error'], 0, preview)
        self.assertEqual(Category.query.count(), 0)
        result = self.post('commit', content, create_categories='true',
                           preview_token=preview['preview_token'])
        self.assertEqual(result.status_code, 200, result.get_json())
        self.assertEqual(Category.query.count(), 6)
        green = Product.query.filter_by(name='Green shirt').one().category_ref
        blue = Product.query.filter_by(name='Blue shirt').one().category_ref
        self.assertEqual(green.name, 'Green')
        self.assertEqual(green.parent_id, blue.parent_id)
        self.assertEqual(green.to_dict()['path'], 'Shirt / Man / Streets / Tshirt / Green')

    def test_category_paths_reuse_existing_tree_and_disambiguate_leaf_names(self):
        root = Category(name='Shirt', branch_id=self.branch.id)
        other = Category(name='Dress', branch_id=self.branch.id)
        db.session.add_all([root, other])
        db.session.flush()
        green = Category(name='Green', parent_id=root.id, branch_id=self.branch.id)
        db.session.add_all([green, Category(name='Green', parent_id=other.id, branch_id=self.branch.id)])
        db.session.commit()
        _, ambiguous = self.preview([['Name', 'Price', 'Category'], ['Ambiguous', 1, 'Green']])
        self.assertEqual(ambiguous['preview']['summary']['error'], 1)
        content, preview = self.preview([['Name', 'Price', 'Category'], ['Shirt', 1, ' shirt / GREEN ']])
        self.assertEqual(preview['preview']['summary']['error'], 0, preview)
        self.assertEqual(self.post('commit', content, preview_token=preview['preview_token']).status_code, 200)
        self.assertEqual(Product.query.one().category_id, green.id)
        self.assertEqual(Category.query.count(), 4)

    def test_existing_literal_slash_category_keeps_its_identity(self):
        category = Category(name='Men/Women', branch_id=self.branch.id)
        db.session.add(category)
        db.session.commit()
        for create in ('false', 'true'):
            content, preview = self.preview([['Name', 'Price', 'Category'],
                                             ['Legacy ' + create, 1, 'Men/Women']],
                                            create_categories=create)
            self.assertEqual(preview['preview']['summary']['error'], 0, preview)
            self.assertEqual(self.post('commit', content, create_categories=create,
                                      preview_token=preview['preview_token']).status_code, 200)
            self.assertEqual(Product.query.filter_by(name='Legacy ' + create).one().category_id, category.id)
            self.assertEqual(Category.query.count(), 1)

    def test_category_paths_validate_levels_and_require_creation_opt_in(self):
        for path in ('Shirt//Green', '/Shirt', 'Shirt/', 'Shirt/' + 'x' * 51,
                     '/'.join(['Level'] * 65)):
            with self.subTest(path=path):
                content, preview = self.preview([['Name', 'Price', 'Category'], ['Bad', 1, path]],
                                                create_categories='true')
                self.assertEqual(preview['preview']['summary']['error'], 1)
                self.assertEqual(self.post('commit', content, create_categories='true',
                                          preview_token=preview['preview_token']).status_code, 400)
                self.assertEqual(Category.query.count(), 0)
        _, preview = self.preview([['Name', 'Price', 'Category'], ['New', 1, 'Shirt/Green']])
        self.assertIn('Unknown category', preview['preview']['rows'][0]['message'])
        # The total path can exceed 50 characters when each individual level fits.
        content, preview = self.preview([['Name', 'Price', 'Category'],
                                         ['Long path', 1, 'A' * 40 + '/' + 'B' * 40]], create_categories='true')
        self.assertEqual(preview['preview']['summary']['error'], 0, preview)
        self.assertEqual(self.post('commit', content, create_categories='true',
                                  preview_token=preview['preview_token']).status_code, 200)
        self.assertEqual(Category.query.count(), 2)

    def test_category_paths_reject_inactive_ancestors_and_stay_in_branch(self):
        root = Category(name='Shirt', branch_id=self.branch.id, is_active=False)
        foreign = Category(name='Shirt', branch_id=self.other.id)
        db.session.add_all([root, foreign])
        db.session.commit()
        _, preview = self.preview([['Name', 'Price', 'Category'], ['Bad', 1, 'Shirt/Green']],
                                  create_categories='true')
        self.assertIn('Category is inactive', preview['preview']['rows'][0]['message'])
        root.is_active = True
        db.session.commit()
        content, preview = self.preview([['Name', 'Price', 'Category'], ['Good', 1, 'Shirt/Green']],
                                        create_categories='true')
        self.assertEqual(self.post('commit', content, create_categories='true',
                                  preview_token=preview['preview_token']).status_code, 200)
        self.assertEqual(Product.query.one().category_ref.parent_id, root.id)
        self.assertEqual(Category.query.filter_by(branch_id=self.other.id).count(), 1)

    def test_category_syntax_checker_warns_on_spacing_and_wrong_separators(self):
        # 1. Missing spaces around "/" triggers a syntax check warning but still allows import.
        _, preview = self.preview(
            [['Name', 'Price', 'Category'], ['Cola', 1500, 'Drinks/Cold Drinks/Soda']],
            create_categories='true',
        )
        self.assertEqual(preview['preview']['summary']['error'], 0)
        self.assertTrue(
            any('Category syntax check:' in w and 'missing or uneven spaces around "/"' in w
                for w in preview['warnings']),
            preview['warnings'],
        )
        self.assertIn('Category syntax check:', preview['preview']['rows'][0]['message'])

        # 2. Properly spaced "Drinks / Cold Drinks / Soda" produces NO syntax check warning.
        _, clean = self.preview(
            [['Name', 'Price', 'Category'], ['Sprite', 1500, 'Drinks / Cold Drinks / Soda']],
            create_categories='true',
        )
        self.assertEqual(clean['preview']['summary']['error'], 0)
        self.assertFalse(
            any('Category syntax check:' in w for w in clean['warnings']),
            clean['warnings'],
        )

        # 3. Non-slash separators like ">" or "\\" trigger a separator syntax warning.
        _, wrong_sep = self.preview(
            [['Name', 'Price', 'Category'],
             ['Juice', 2000, 'Drinks > Cold Drinks'],
             ['Tea', 1800, 'Drinks \\ Hot Drinks'],
             ['Coffee', 2500, 'Hot  Drinks']],
            create_categories='true',
        )
        self.assertEqual(wrong_sep['preview']['summary']['error'], 0)
        self.assertTrue(any('uses ">" instead of "/"' in w for w in wrong_sep['warnings']), wrong_sep['warnings'])
        self.assertTrue(any('uses "\\" instead of "/"' in w for w in wrong_sep['warnings']), wrong_sep['warnings'])
        self.assertTrue(any('contains double spaces' in w for w in wrong_sep['warnings']), wrong_sep['warnings'])

    def test_invalid_unit_numeric_values_and_mapped_formulas(self):
        for field, value in [('Unit', 'missing'), ('Price', 'NaN'), ('Price', 'Infinity'), ('Price', '-1'), ('Tax Rate', 101), ('Cost', -1), ('Name', '=1+1')]:
            with self.subTest(field=field, value=value):
                values = {'Name': 'Tea', 'Price': 12, field: value}
                _, preview = self.preview([list(values), list(values.values())])
                self.assertEqual(preview['preview']['summary']['error'], 1)
        self.unit.is_active = False
        db.session.commit()
        _, preview = self.preview([['Name', 'Price', 'Unit'], ['Tea', 12, 'pc']])
        self.assertEqual(preview['preview']['summary']['error'], 1)
        _, preview = self.preview([['Name', 'Price', 'Ignored'], ['Tea', 12, '=1+1']])
        self.assertEqual(preview['preview']['summary']['create'], 1)

    def test_numeric_barcode_precision_and_zero_padding(self):
        _, preview = self.preview([['Name', 'Barcode', 'Price'], ['Tea', 1234567890123456, 12]])
        self.assertEqual(preview['preview']['summary']['error'], 1)
        output = io.BytesIO()
        book = xlsxwriter.Workbook(output, {'in_memory': True})
        sheet = book.add_worksheet()
        sheet.write_row(0, 0, ['Name', 'Barcode', 'Price'])
        sheet.write(1, 0, 'Tea')
        sheet.write_number(1, 1, 123, book.add_format({'num_format': '000000'}))
        sheet.write(1, 2, 12)
        book.close()
        preview = self.post('preview', output.getvalue()).get_json()
        self.assertEqual(preview['preview']['rows'][0]['barcode'], '000123')

    def test_numeric_sku_precision_zero_padding_and_formulas(self):
        for value in (1234567890123456, '=1+1'):
            _, preview = self.preview([['Name', 'SKU', 'Price'], ['Tea', value, 12]])
            self.assertEqual(preview['preview']['summary']['error'], 1)
        output = io.BytesIO()
        book = xlsxwriter.Workbook(output, {'in_memory': True})
        sheet = book.add_worksheet()
        sheet.write_row(0, 0, ['Name', 'SKU', 'Price'])
        sheet.write(1, 0, 'Tea')
        sheet.write_number(1, 1, 123, book.add_format({'num_format': '000000'}))
        sheet.write(1, 2, 12)
        book.close()
        preview = self.post('preview', output.getvalue()).get_json()
        self.assertEqual(preview['preview']['rows'][0]['sku'], '000123')
        self.assertEqual(preview['preview']['summary']['create'], 1)

    def test_csv_preserves_sku_text_leading_zeros(self):
        content = b'Name,Barcode,SKU,Price\nTea,000123,000456,12\n'
        fields = {'duplicate_mode': 'skip'}
        response = self.client.post('/api/products/import/preview', data={
            **fields, 'file': (io.BytesIO(content), 'catalog.csv')})
        self.assertEqual(response.status_code, 200)
        preview = response.get_json()
        self.assertEqual(preview['preview']['rows'][0]['sku'], '000456')
        result = self.client.post('/api/products/import/commit', data={
            **fields, 'file': (io.BytesIO(content), 'catalog.csv'),
            'preview_token': preview['preview_token']})
        self.assertEqual(result.status_code, 200, result.get_json())
        self.assertEqual(Product.query.one().sku, '000456')

    def test_sku_export_layout_footer_roundtrip(self):
        self.product(sku='000123')
        self.product(name='Coffee', barcode=None, sku=None, catalog_id='coffee')
        self.product(name='Juice', barcode=None, sku=None, catalog_id='juice')
        content = workbook([
            ['Product List'], ['Branch: Local'], [],
            ['Barcode', 'SKU', 'Product Name', 'Category', 'Price', 'Stock', 'Unit', 'Tax rate'],
            ['T', '000123', 'Tea', '—', 10, 17, '—', 0],
            ['—', '—', 'Coffee', '—', 10, 17, '—', 0],
            ['—', '—', 'Juice', '—', 10, 17, '—', 0],
            ['TOTAL', '', '', '', '', 51, '', '']])
        preview = self.post('preview', content).get_json()
        self.assertEqual(preview['preview']['summary'], {'create': 0, 'update': 0, 'skip': 3, 'error': 0})
        self.assertEqual(preview['preview']['rows'][0]['sku'], '000123')
        self.assertEqual(preview['preview']['rows'][1]['sku'], '')
        self.assertEqual(preview['preview']['rows'][1]['barcode'], '')

    def test_own_export_metadata_and_total_row_are_not_products(self):
        self.product()
        response = self.client.get('/api/products/export?format=xlsx')
        self.assertEqual(response.status_code, 200)
        preview = self.post('preview', response.data).get_json()
        self.assertEqual(preview['mapping']['name'], 'Product Name')
        self.assertEqual(preview['preview']['summary'], {'create': 0, 'update': 0, 'skip': 1, 'error': 0}, preview)

    def test_catalog_export_uses_batch_path_and_keeps_product_api_fields(self):
        root = Category(name='Root', branch_id=self.branch.id)
        middle = Category(name='Middle', branch_id=self.branch.id, parent=root)
        leaf = Category(name='Leaf', branch_id=self.branch.id, parent=middle)
        db.session.add_all([root, middle, leaf])
        db.session.commit()
        product = self.product(category_id=leaf.id, category='Leaf')
        before = self.client.get(f'/api/products/{product.id}').get_json()
        with patch.object(self.m, 'build_product_catalog_report', wraps=self.m.build_product_catalog_report) as build:
            response = self.client.get('/api/products/export?format=xlsx')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(build.call_args.args[0][0]['top_level_category'], 'Root')
        self.assertEqual(build.call_args.args[0][0]['category_path'], 'Root / Middle / Leaf')
        with ZipFile(io.BytesIO(response.data)) as archive:
            strings = archive.read('xl/sharedStrings.xml').decode('utf-8')
        self.assertIn('Top Level Category (Group)', strings)
        self.assertIn('Root / Middle / Leaf', strings)
        self.assertNotIn('Group / Parent Category', strings)
        # Re-importing the exported catalog roundtrips cleanly with Top Level Category (Group).
        roundtrip = self.post('preview', response.data).get_json()
        self.assertEqual(roundtrip['preview']['summary'], {'create': 0, 'update': 0, 'skip': 1, 'error': 0}, roundtrip)
        after = self.client.get(f'/api/products/{product.id}').get_json()
        for key in ('category_id', 'category', 'top_level_category', 'parent_category', 'category_path'):
            self.assertEqual(after[key], before[key])
        self.assertEqual(after['category_id'], leaf.id)
        self.assertEqual(after['top_level_category'], 'Root')
        self.assertEqual(after['category'], 'Leaf')

    def test_import_combines_split_top_level_group_and_subcategory(self):
        content = workbook([
            ['Name', 'Price', 'Top Level Category (Group)', 'Category'],
            ['Cola Can', 2.5, 'Beverages', 'Soft Drinks / Cola'],
            ['Water Bottle', 1.0, 'Beverages', ''],
        ])
        preview = self.post('preview', content, create_categories='true').get_json()
        self.assertEqual(preview['preview']['summary'], {'create': 2, 'update': 0, 'skip': 0, 'error': 0}, preview)
        commit = self.post('commit', content, preview_token=preview['preview_token'], create_categories='true').get_json()
        self.assertTrue(commit['success'], commit)
        cola = self.client.get('/api/products?q=Cola%20Can').get_json()
        cola_item = next(item for item in (cola['items'] if isinstance(cola, dict) else cola) if item['name'] == 'Cola Can')
        self.assertEqual(cola_item['top_level_category'], 'Beverages')
        self.assertEqual(cola_item['category_path'], 'Beverages / Soft Drinks / Cola')
        water = self.client.get('/api/products?q=Water%20Bottle').get_json()
        water_item = next(item for item in (water['items'] if isinstance(water, dict) else water) if item['name'] == 'Water Bottle')
        self.assertEqual(water_item['top_level_category'], 'Beverages')
        self.assertEqual(water_item['category_path'], 'Beverages')

    def test_catalog_export_absent_category_roundtrips_as_blank(self):
        self.product(category=None, category_id=None)
        response = self.client.get('/api/products/export?format=xlsx')
        self.assertEqual(response.status_code, 200)
        with ZipFile(io.BytesIO(response.data)) as archive:
            self.assertNotIn('Uncategorized', archive.read('xl/sharedStrings.xml').decode('utf-8'))

    def test_real_uncategorized_category_export_keeps_identity(self):
        category = Category(name='Uncategorized', branch_id=self.branch.id)
        db.session.add(category)
        db.session.commit()
        product = self.product(category_id=category.id, category=category.name)
        response = self.client.get('/api/products/export?format=xlsx')
        with ZipFile(io.BytesIO(response.data)) as archive:
            self.assertIn('Uncategorized', archive.read('xl/sharedStrings.xml').decode('utf-8'))
        preview = self.post('preview', response.data).get_json()
        self.assertEqual(preview['preview']['summary']['error'], 0, preview)
        self.assertEqual(product.category_id, category.id)

    def test_export_can_be_limited_to_the_products_selected_in_the_tab(self):
        """The Products tab multi-select exports only the ticked rows."""
        first = self.product(name='Selected', barcode='SEL', catalog_id='cat-sel')
        self.product(name='Not selected', barcode='SKIP', catalog_id='cat-skip')
        self.product(name='Other branch', barcode='OTHERB', catalog_id='cat-other',
                     branch_id=self.other.id)

        response = self.client.get(f'/api/products/export?format=xlsx&ids={first.id}')
        self.assertEqual(response.status_code, 200)
        preview = self.post('preview', response.data).get_json()
        # Only the selected product is in the workbook, so importing it back
        # reports a single skip and nothing else.
        self.assertEqual(preview['preview']['summary'],
                         {'create': 0, 'update': 0, 'skip': 1, 'error': 0}, preview)
        self.assertEqual(preview['preview']['rows'][0]['barcode'], 'SEL')

    def test_export_rejects_a_malformed_selection(self):
        for ids in ('abc', '0', '-3', '1,,x'):
            with self.subTest(ids=ids):
                response = self.client.get(f'/api/products/export?format=xlsx&ids={ids}')
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.get_json()['message'], 'Invalid product selection')
        too_many = ','.join(str(number) for number in range(1, 502))
        response = self.client.get(f'/api/products/export?format=xlsx&ids={too_many}')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()['message'],
                         'Export at most 500 selected products at a time')

    def test_commit_rejects_token_tamper_expiration_and_request_changes(self):
        content, preview = self.preview([['Name', 'Barcode', 'Price'], ['Tea', 'T', 12]])
        token = preview['preview_token']
        for fields in ({'preview_token': token + 'x'}, {'preview_token': token, 'duplicate_mode': 'update'},
                       {'preview_token': token, 'create_categories': 'true'}, {'preview_token': ''}):
            self.assertEqual(self.post('commit', content, **fields).status_code, 409)
        changed = workbook([['Name', 'Barcode', 'Price'], ['Tea', 'T', 13]])
        self.assertEqual(self.post('commit', changed, preview_token=token).status_code, 409)
        signer = URLSafeTimedSerializer(app.config['SECRET_KEY'], salt='product-import-v1')
        payload = signer.loads(token)
        with patch('itsdangerous.timed.TimestampSigner.get_timestamp', return_value=1):
            expired = signer.dumps(payload)
        self.assertEqual(self.post('commit', content, preview_token=expired).status_code, 409)
        self.assertEqual(Product.query.count(), 0)

    def test_commit_rejects_changed_product_category_unit_or_identity(self):
        content = workbook([['Name', 'Price'], ['New', 1]])
        for kind in ('product', 'category', 'unit', 'user', 'branch'):
            token = self.post('preview', content).get_json()['preview_token']
            if kind == 'product':
                self.product()
            elif kind == 'category':
                db.session.add(Category(name='New cat', branch_id=self.branch.id))
                db.session.commit()
            elif kind == 'unit':
                self.unit.name = 'Changed'
                db.session.commit()
            elif kind == 'user':
                user = User(username='other-manager', password='unused', role='manager', branch_id=self.branch.id)
                db.session.add(user)
                db.session.commit()
                with self.client.session_transaction() as session:
                    session['user_id'] = user.id
            else:
                with self.client.session_transaction() as session:
                    session['branch_id'] = self.other.id
            self.assertEqual(self.post('commit', content, preview_token=token).status_code, 409, kind)

    def test_route_roles_and_global_stale_identity_gate(self):
        content = workbook([['Name', 'Price'], ['Tea', 12]])
        for role, status in [('cashier', 403), ('viewer', 403), ('boss', 200)]:
            with self.client.session_transaction() as session:
                session['role'] = role
            self.assertEqual(self.client.get('/api/products/import/template').status_code, status)
            self.assertEqual(self.post('preview', content).status_code, status)
            self.assertEqual(self.post('commit', content).status_code, 409 if role == 'boss' else status)
        response = self.client.post('/api/products/import/preview', headers={'X-POS-Branch-ID': str(self.other.id)})
        self.assertEqual(response.status_code, 409)
        with self.client.session_transaction() as session:
            session.clear()
        self.assertEqual(self.client.get('/api/products/import/template').status_code, 401)

    def test_parser_limits_and_unsafe_xml_rejected(self):
        for rows in ([['Name'] * 51], [['Name', 'Price']] + [[str(i), 1] for i in range(2001)], [['Name', 'Name', 'Price'], ['Tea', 'Tea', 1]]):
            response = self.post('preview', workbook(rows))
            self.assertEqual(response.status_code, 400, response.get_json())
        self.assertEqual(self.post('preview', b'not a workbook').status_code, 400)
        self.assertIn(self.post('preview', b'x' * (5 * 1024 * 1024 + 1)).status_code, (400, 413))
        source = workbook([['Name', 'Price'], ['Tea', 12]])
        for attack in ('entity', 'expanded'):
            output = io.BytesIO()
            with ZipFile(io.BytesIO(source)) as old, ZipFile(output, 'w', ZIP_DEFLATED) as new:
                for member in old.infolist():
                    value = old.read(member.filename)
                    if attack == 'entity' and member.filename == 'xl/workbook.xml':
                        value = b'<!DOCTYPE x [<!ENTITY evil "hi">]>' + value
                    new.writestr(member.filename, value)
                if attack == 'expanded':
                    new.writestr('huge.xml', b'x' * (11 * 1024 * 1024))
            self.assertEqual(self.post('preview', output.getvalue()).status_code, 400)

    def test_inline_strings_without_shared_table_supported(self):
        output = io.BytesIO()
        book = xlsxwriter.Workbook(output, {'constant_memory': True})
        sheet = book.add_worksheet()
        sheet.write_row(0, 0, ['Name', 'Barcode', 'Price'])
        sheet.write_row(1, 0, ['Tea', '00000000000000001', 12])
        book.close()
        preview = self.post('preview', output.getvalue()).get_json()
        self.assertEqual(preview['preview']['rows'][0]['barcode'], '00000000000000001')
        self.assertEqual(preview['preview']['summary']['create'], 1)

    def test_csv_keeps_text_barcodes_and_rejects_mapped_formulas(self):
        for content, expected in [(b'Name,Barcode,Price\nTea,000123,12\n', 'create'),
                                  (b'Name,Barcode,Price\nTea,000123,=1+1\n', 'error')]:
            response = self.client.post('/api/products/import/preview', data={
                'file': (io.BytesIO(content), 'catalog.csv'), 'duplicate_mode': 'skip'})
            self.assertEqual(response.status_code, 200)
            preview = response.get_json()
            self.assertEqual(preview['preview']['rows'][0]['barcode'], '000123')
            self.assertEqual(preview['preview']['rows'][0]['action'], expected)

    def test_initial_inference_matches_ui_full_mapping_on_commit(self):
        content, preview = self.preview([['Item Name', 'SKU', 'Selling Price'], ['Tea', 'T', 12]])
        mapping = {key: preview['mapping'].get(key, '') for key in
                   ('name', 'barcode', 'sku', 'price', 'cost', 'category', 'unit', 'tax_rate')}
        response = self.post('commit', content, mapping=json.dumps(mapping), preview_token=preview['preview_token'])
        self.assertEqual(response.status_code, 200, response.get_json())

    def test_database_failure_rolls_back_created_categories_and_all_products(self):
        content, preview = self.preview([['Name', 'Price', 'Category'], ['Tea', 12, 'New']], create_categories='true')
        with patch.object(db.session, 'commit', side_effect=IntegrityError('write failed', {}, Exception())):
            result = self.post('commit', content, create_categories='true', preview_token=preview['preview_token'])
        self.assertEqual(result.status_code, 409)
        self.assertEqual((Product.query.count(), Category.query.count()), (0, 0))

    def test_first_useful_sheet_skips_report_cover(self):
        output = io.BytesIO()
        book = xlsxwriter.Workbook(output, {'in_memory': True})
        book.add_worksheet('Cover').write(0, 0, 'Catalog instructions')
        sheet = book.add_worksheet('Catalog')
        sheet.write_row(0, 0, ['Name', 'Price'])
        sheet.write_row(1, 0, ['Tea', 12])
        book.close()
        result = self.post('preview', output.getvalue()).get_json()
        self.assertEqual(result['preview']['summary']['create'], 1)

    def test_boolean_date_and_percentage_cell_types_are_not_silently_corrupted(self):
        from datetime import datetime
        output = io.BytesIO()
        book = xlsxwriter.Workbook(output, {'in_memory': True})
        sheet = book.add_worksheet()
        sheet.write_row(0, 0, ['Name', 'Barcode', 'Price', 'Tax Rate'])
        sheet.write_row(1, 0, ['Boolean barcode', True, 12])
        sheet.write_row(2, 0, ['Boolean price', 'B', True])
        sheet.write(3, 0, 'Date barcode')
        sheet.write_datetime(3, 1, datetime(2025, 1, 1), book.add_format({'num_format': 'yyyy-mm-dd'}))
        sheet.write(3, 2, 12)
        sheet.write_row(4, 0, ['Percent tax', 'P', 12])
        sheet.write_number(4, 3, .12, book.add_format({'num_format': '0%'}))
        book.close()
        result = self.post('preview', output.getvalue()).get_json()
        self.assertEqual(result['preview']['summary']['error'], 3)
        self.assertEqual(result['preview']['rows'][3]['changes']['tax_rate'], 12)
    def test_pictures_pasted_in_a_photo_column_become_product_photos(self):
        content = picture_workbook([['Name', 'Price', 'Photo'], ['Tea', 12, '']])
        before = set(os.listdir(app.config['UPLOAD_FOLDER']))
        preview = self.post('preview', content).get_json()
        self.assertEqual(preview['preview']['summary']['create'], 1, preview)
        self.assertEqual(preview['preview']['rows'][0]['photo'], 'image1.png')
        # Previewing is read-only: no image file may appear before confirmation.
        self.assertEqual(set(os.listdir(app.config['UPLOAD_FOLDER'])), before)

        result = self.post('commit', content, preview_token=preview['preview_token'])
        self.assertEqual(result.status_code, 200, result.get_json())
        product = Product.query.one()
        self.assertTrue(product.photo_filename.endswith('.png'), product.photo_filename)
        self.assertTrue((Path(app.config['UPLOAD_FOLDER']) / product.photo_filename).is_file())

    def test_package_root_picture_relationships_preview_and_save_photos(self):
        for parts in (('worksheets',), ('drawings',), ('worksheets', 'drawings')):
            with self.subTest(parts=parts):
                name = 'Tea ' + ' '.join(parts)
                content = picture_workbook([['Name', 'Price', 'Photo'], [name, 12, '']])
                content = rewrite_picture_relationships(content, parts)
                before = set(os.listdir(app.config['UPLOAD_FOLDER']))
                response = self.post('preview', content)
                self.assertEqual(response.status_code, 200, response.get_json())
                preview = response.get_json()
                self.assertEqual(preview['preview']['summary']['error'], 0, preview)
                self.assertEqual(preview['preview']['rows'][0]['photo'], 'image1.png')
                self.assertEqual(set(os.listdir(app.config['UPLOAD_FOLDER'])), before)
                result = self.post('commit', content, preview_token=preview['preview_token'])
                self.assertEqual(result.status_code, 200, result.get_json())
                product = Product.query.filter_by(name=name).one()
                self.assertTrue(product.photo_filename.endswith('.png'))
                saved = Path(app.config['UPLOAD_FOLDER']) / product.photo_filename
                self.assertEqual(saved.read_bytes(), base64.b64decode(PNG_1PX))

    def test_external_picture_relationships_are_not_imported(self):
        for parts in (('worksheets',), ('drawings',)):
            with self.subTest(parts=parts):
                content = picture_workbook([['Name', 'Price', 'Photo'], ['Tea', 12, '']])
                content = rewrite_picture_relationships(content, parts, external=True)
                response = self.post('preview', content)
                self.assertEqual(response.status_code, 200, response.get_json())
                preview = response.get_json()
                self.assertNotIn('photo', preview['preview']['rows'][0])

    def test_updating_a_row_replaces_its_photo_and_removes_the_previous_file(self):
        previous = Path(app.config['UPLOAD_FOLDER']) / 'previous.png'
        previous.write_bytes(b'old photo')
        product = self.product(photo_filename='previous.png')
        content = picture_workbook([['Barcode', 'Selling Price', 'Photo'], ['T', 20, '']])
        preview = self.post('preview', content, duplicate_mode='update').get_json()
        self.assertEqual(preview['preview']['rows'][0]['action'], 'update', preview)
        result = self.post('commit', content, duplicate_mode='update',
                           preview_token=preview['preview_token'])
        self.assertEqual(result.status_code, 200, result.get_json())
        db.session.expire_all()
        self.assertNotEqual(product.photo_filename, 'previous.png')
        self.assertFalse(previous.exists())

    def test_pictures_without_a_photo_column_are_reported_not_attached(self):
        content = picture_workbook([['Name', 'Price', 'Notes'], ['Tea', 12, '']])
        preview = self.post('preview', content).get_json()
        self.assertNotIn('photo', preview['preview']['rows'][0])
        self.assertTrue(any('Pictures found in the workbook' in warning
                            for warning in preview['warnings']), preview['warnings'])
        self.assertEqual(self.post('commit', content,
                                   preview_token=preview['preview_token']).status_code, 200)
        self.assertIsNone(Product.query.one().photo_filename)

    def test_prefilled_editable_template_roundtrip_updates_prices_costs_barcodeless_creates_and_deletes(self):
        from datetime import datetime
        from product_import import _xlsx
        parent_cat = Category(name='Drinks', branch_id=self.branch.id)
        db.session.add(parent_cat)
        db.session.flush()
        leaf_cat = Category(name='Tea', parent_id=parent_cat.id, branch_id=self.branch.id)
        db.session.add(leaf_cat)
        db.session.flush()
        tea = self.product(name='Green Tea', barcode='0001', sku='SKU-1', price=100, cost=60,
                           stock=15, category='Tea', category_id=leaf_cat.id, unit_id=self.unit.id, catalog_id='cat-tea')
        loose = self.product(name='Loose Sugar', barcode=None, sku=None, price=50, cost=30,
                             stock=8, catalog_id='cat-loose')
        drop = self.product(name='Discontinued', barcode='0009', sku='SKU-9', price=20, cost=10,
                            stock=0, catalog_id='cat-drop')

        before_version = self.client.get(
            f'/api/products?view=offline-version&branch_id={self.branch.id}'
        ).get_json()['version']

        dl = self.client.get('/api/products/import/template?include_products=1')
        self.assertEqual(dl.status_code, 200)
        rows, _ = _xlsx(dl.data)
        header = [cell[0] for cell in rows[0][1]]
        self.assertEqual(header, [
            'Product ID', 'Action', 'Name', 'Barcode', 'SKU', 'Product Code',
            'Price', 'Cost', 'Top Level Category (Group)', 'Category', 'Unit', 'Tax Rate', 'Photo',
        ])
        downloaded_by_id = {cells[0][0]: [c[0] for c in cells] for _, cells in rows[1:]}
        self.assertEqual(downloaded_by_id[str(tea.id)][3], '0001')
        self.assertEqual(downloaded_by_id[str(tea.id)][8], 'Drinks')
        self.assertEqual(downloaded_by_id[str(tea.id)][9], 'Drinks / Tea')
        self.assertEqual(float(downloaded_by_id[str(tea.id)][7]), 60.0)
        self.assertEqual(downloaded_by_id[str(loose.id)][3], '')

        edited = workbook([
            header,
            # Unchanged row -> should be detected as skip (No catalog changes)
            [str(tea.id), '', 'Green Tea', '0001', 'SKU-1', '', 100, 60, 'Drinks', 'Drinks / Tea', 'pc', 0, ''],
            # Barcode-less product matched via Product ID -> rename + raise price + lower cost
            [str(loose.id), '', 'Brown Sugar', '', '', '', 75, 25, '', '', '', 0, ''],
            # Explicit delete
            [str(drop.id), 'delete', 'Discontinued', '0009', 'SKU-9', '', 20, 10, '', '', '', 0, ''],
            # Brand-new product (blank Product ID)
            ['', '', 'New Coffee', '0010', 'SKU-10', 'PN-0010', 200, 110, 'Drinks', 'Drinks / Tea', 'pc', 5, ''],
        ])
        preview_resp = self.post('preview', edited, duplicate_mode='update')
        self.assertEqual(preview_resp.status_code, 200, preview_resp.get_json())
        preview = preview_resp.get_json()
        self.assertEqual(preview['preview']['summary'], {
            'create': 1, 'update': 1, 'delete': 1, 'skip': 1, 'error': 0,
        })
        by_name = {r['name']: r for r in preview['preview']['rows']}
        self.assertEqual(by_name['Green Tea']['action'], 'skip')
        self.assertTrue(by_name['Green Tea'].get('unchanged'))
        self.assertEqual(by_name['Brown Sugar']['action'], 'update')
        self.assertEqual(by_name['Brown Sugar']['field_diffs']['price'], {'before': 50.0, 'after': 75.0})
        self.assertEqual(by_name['Brown Sugar']['field_diffs']['cost'], {'before': 30.0, 'after': 25.0})
        self.assertEqual(by_name['Discontinued']['action'], 'delete')
        self.assertEqual(by_name['New Coffee']['action'], 'create')

        commit_resp = self.post('commit', edited, duplicate_mode='update',
                                preview_token=preview['preview_token'],
                                commit_message='Daily price revision')
        self.assertEqual(commit_resp.status_code, 200, commit_resp.get_json())
        commit_data = commit_resp.get_json()
        self.assertEqual(commit_data['commit']['message'], 'Daily price revision')
        self.assertEqual(commit_data['commit']['kind'], 'import')

        db.session.expire_all()
        self.assertEqual((tea.price, tea.cost, tea.stock), (100.0, 60.0, 15))
        self.assertEqual((loose.name, loose.price, loose.cost, loose.stock), ('Brown Sugar', 75.0, 25.0, 8))
        self.assertIsNone(Product.query.filter_by(barcode='0009').first())
        self.assertIsNone(Product.query.filter_by(catalog_id='cat-drop').first())
        coffee = Product.query.filter_by(barcode='0010').one()
        self.assertEqual((coffee.name, coffee.price, coffee.cost, coffee.stock, coffee.category_id),
                         ('New Coffee', 200.0, 110.0, 0, leaf_cat.id))

        # Verify rollback distinguishes SQLite-reused integer IDs via catalog_id:
        # even if New Coffee reused Discontinued's row ID and gained warehouse stock,
        # undoing the commit keeps New Coffee protected and recreates Discontinued.
        db.session.add(WarehouseInventory(product_id=coffee.id, quantity=2, branch_id=self.branch.id))
        db.session.commit()
        undo_prev = self.client.post(
            f"/api/products/import/commits/{commit_data['commit']['id']}/restore/preview",
            json={'target': 'before'},
        ).get_json()
        self.assertTrue(undo_prev['success'], undo_prev)
        self.assertEqual(undo_prev['preview']['summary'], {
            'create': 1, 'update': 1, 'delete': 0, 'skip': 1, 'protected': 1, 'error': 0,
        }, undo_prev)
        undo_res = self.client.post(
            f"/api/products/import/commits/{commit_data['commit']['id']}/restore/commit",
            json={'target': 'before', 'restore_token': undo_prev['restore_token']},
        )
        self.assertEqual(undo_res.status_code, 200, undo_res.get_json())
        db.session.expire_all()
        self.assertIsNotNone(Product.query.filter_by(barcode='0009', catalog_id='cat-drop').first())
        self.assertIsNotNone(Product.query.filter_by(barcode='0010').first())
        self.assertEqual((db.session.get(Product, loose.id).name, db.session.get(Product, loose.id).price),
                         ('Loose Sugar', 50.0))

        after_version = self.client.get(
            f'/api/products?view=offline-version&branch_id={self.branch.id}'
        ).get_json()['version']
        self.assertNotEqual(before_version, after_version)

    def test_barcode_swap_via_product_id_commits_without_collision(self):
        first = self.product(name='Item A', barcode='111', sku='SA', catalog_id='cat-a')
        second = self.product(name='Item B', barcode='222', sku='SB', catalog_id='cat-b')
        content, preview = self.preview([
            ['Product ID', 'Name', 'Barcode', 'SKU', 'Price'],
            [str(first.id), 'Item A', '222', 'SB', 12],
            [str(second.id), 'Item B', '111', 'SA', 18],
        ], duplicate_mode='update')
        self.assertEqual(preview['preview']['summary'], {'create': 0, 'update': 2, 'skip': 0, 'error': 0}, preview)
        res = self.post('commit', content, duplicate_mode='update', preview_token=preview['preview_token'])
        self.assertEqual(res.status_code, 200, res.get_json())
        db.session.expire_all()
        self.assertEqual((first.barcode, first.sku, first.price), ('222', 'SB', 12.0))
        self.assertEqual((second.barcode, second.sku, second.price), ('111', 'SA', 18.0))

    def test_full_table_sync_deletes_omitted_products_and_protects_other_branches(self):
        keep = self.product(name='Keep', barcode='K1', price=10, stock=9, catalog_id='cat-keep')
        drop = self.product(name='Drop', barcode='D1', price=20, stock=0, catalog_id='cat-drop')
        other = self.product(name='Other Branch Item', barcode='O1', branch_id=self.other.id, catalog_id='cat-other')

        content, preview = self.preview([
            ['Product ID', 'Name', 'Barcode', 'Price', 'Cost'],
            [str(keep.id), 'Keep', 'K1', 15, 7],
            ['', 'Brand New', 'N1', 30, 12],
        ], duplicate_mode='sync')
        self.assertEqual(preview['preview']['summary'], {
            'create': 1, 'update': 1, 'delete': 1, 'skip': 0, 'error': 0,
        }, preview)
        res = self.post('commit', content, duplicate_mode='sync', preview_token=preview['preview_token'])
        self.assertEqual(res.status_code, 200, res.get_json())
        db.session.expire_all()
        self.assertIsNone(db.session.get(Product, drop.id))
        self.assertEqual((keep.price, keep.cost, keep.stock), (15.0, 7.0, 9))
        self.assertIsNotNone(Product.query.filter_by(barcode='N1', branch_id=self.branch.id).first())
        self.assertIsNotNone(db.session.get(Product, other.id))

        # All-branches sync with Branch Code only listing Local must never wipe Other branch.
        all_sheet = workbook([
            ['Branch Code', 'Product ID', 'Name', 'Barcode', 'Price'],
            ['LOCAL', str(keep.id), 'Keep', 'K1', 16],
        ])
        all_preview = self.post('preview', all_sheet, duplicate_mode='sync', catalog_scope='all').get_json()
        self.assertEqual(all_preview['preview']['summary']['delete'], 1)  # Brand New at LOCAL only
        self.assertTrue(any('Other' in w for w in all_preview['warnings']), all_preview['warnings'])
        all_commit = self.post('commit', all_sheet, duplicate_mode='sync', catalog_scope='all',
                               preview_token=all_preview['preview_token'])
        self.assertEqual(all_commit.status_code, 200, all_commit.get_json())
        self.assertIsNotNone(db.session.get(Product, other.id))

    def test_bulk_delete_respects_warehouse_stock_locked_po_and_keeps_sales_history(self):
        from datetime import datetime
        stocked = self.product(name='Warehouse Stocked', barcode='W1', catalog_id='cat-w1')
        db.session.add(WarehouseInventory(product_id=stocked.id, quantity=5, branch_id=self.branch.id))

        po_locked = self.product(name='PO Locked', barcode='P1', catalog_id='cat-p1')
        supplier = Supplier(name='Supplier A', branch_id=self.branch.id)
        db.session.add(supplier)
        db.session.flush()
        po = PurchaseOrder(po_number='PO-LOCKED-1', supplier_id=supplier.id, status='received',
                           total_amount=50, branch_id=self.branch.id)
        db.session.add(po)
        db.session.flush()
        db.session.add(PurchaseOrderItem(purchase_order_id=po.id, product_id=po_locked.id,
                                         ordered_qty=5, received_qty=5, unit_cost=10))
        db.session.add(GoodsReceipt(number='GRN-1', purchase_order_id=po.id, actor_id=self.user.id,
                                    created_at=datetime.utcnow(), snapshot={}))

        sold = self.product(name='Sold Cleanup', barcode='S1', price=40, catalog_id='cat-s1')
        sale = Sale(transaction_id='TXN-DEL-1', total=40.0, tax=0.0, payment_method='cash',
                    user_id=self.user.id, branch_id=self.branch.id)
        db.session.add(sale)
        db.session.flush()
        sale_item = SaleItem(sale_id=sale.id, product_id=sold.id, quantity=1, price=40.0, tax=0.0)
        promo = Promotion(product_id=sold.id, discount_type='percent', discount_value=10,
                          start_date=datetime.utcnow(), end_date=datetime.utcnow())
        db.session.add_all([sale_item, promo])
        db.session.commit()

        # Warehouse-stocked and locked-PO products must error in preview and block commit.
        blocked_sheet = workbook([
            ['Product ID', 'Action', 'Name', 'Barcode', 'Price'],
            [str(stocked.id), 'delete', 'Warehouse Stocked', 'W1', 10],
            [str(po_locked.id), 'delete', 'PO Locked', 'P1', 10],
        ])
        blocked_preview = self.post('preview', blocked_sheet, duplicate_mode='update').get_json()
        self.assertEqual(blocked_preview['preview']['summary']['error'], 2, blocked_preview)
        self.assertEqual(
            self.post('commit', blocked_sheet, duplicate_mode='update',
                      preview_token=blocked_preview['preview_token']).status_code, 400
        )

        # Sold product (with accounting off) + promotion can be deleted safely, unlinking sale history.
        ok_sheet = workbook([
            ['Product ID', 'Action', 'Name', 'Barcode', 'Price'],
            [str(sold.id), 'delete', 'Sold Cleanup', 'S1', 40],
        ])
        ok_preview = self.post('preview', ok_sheet, duplicate_mode='update').get_json()
        self.assertEqual(ok_preview['preview']['summary'], {'create': 0, 'update': 0, 'delete': 1, 'skip': 0, 'error': 0})
        self.assertIn('sales line', ok_preview['preview']['rows'][0]['message'])
        res = self.post('commit', ok_sheet, duplicate_mode='update', preview_token=ok_preview['preview_token'])
        self.assertEqual(res.status_code, 200, res.get_json())
        db.session.expire_all()
        self.assertIsNone(db.session.get(Product, sold.id))
        self.assertEqual(Promotion.query.filter_by(product_id=sold.id).count(), 0)
        self.assertIsNone(db.session.get(SaleItem, sale_item.id).product_id)
        self.assertEqual(db.session.get(Sale, sale.id).total, 40.0)

        # Concurrent warehouse stock added between preview and commit must reject with 409.
        raced = self.product(name='Race Item', barcode='R1', catalog_id='cat-r1')
        race_sheet = workbook([['Product ID', 'Action'], [str(raced.id), 'delete']])
        race_preview = self.post('preview', race_sheet, duplicate_mode='update').get_json()
        self.assertEqual(race_preview['preview']['summary']['delete'], 1)
        db.session.add(WarehouseInventory(product_id=raced.id, quantity=3, branch_id=self.branch.id))
        db.session.commit()
        race_commit = self.post('commit', race_sheet, duplicate_mode='update',
                                preview_token=race_preview['preview_token'])
        self.assertEqual(race_commit.status_code, 409)
        self.assertIsNotNone(db.session.get(Product, raced.id))

    def test_mini_version_control_three_plus_commits_diff_export_and_rollback(self):
        from product_import import _xlsx
        tea = self.product(name='Tea', barcode='T1', price=100, cost=50, stock=12, catalog_id='cat-t1')
        milk = self.product(name='Milk', barcode='M1', price=200, cost=120, stock=5, catalog_id='cat-m1')

        # Commit 1: raise Tea & Milk prices, create Juice
        s1 = workbook([
            ['Product ID', 'Action', 'Name', 'Barcode', 'Price', 'Cost'],
            [str(tea.id), '', 'Tea', 'T1', 120, 60],
            [str(milk.id), '', 'Milk', 'M1', 240, 140],
            ['', '', 'Juice', 'J1', 150, 80],
        ])
        p1 = self.post('preview', s1, duplicate_mode='update').get_json()
        c1 = self.post('commit', s1, duplicate_mode='update', preview_token=p1['preview_token'],
                       commit_message='Day 1 price hike').get_json()['commit']

        # Live POS sales reduce Tea stock from 12 -> 9; rollback must preserve live stock!
        tea = db.session.get(Product, tea.id)
        tea.stock = 9
        db.session.commit()
        juice = Product.query.filter_by(barcode='J1').one()

        # Commit 2: lower Tea price, delete Milk, add Soda
        s2 = workbook([
            ['Product ID', 'Action', 'Name', 'Barcode', 'Price', 'Cost'],
            [str(tea.id), '', 'Tea', 'T1', 95, 55],
            [str(milk.id), 'delete', 'Milk', 'M1', 240, 140],
            ['', '', 'Soda', 'S1', 80, 40],
        ])
        p2 = self.post('preview', s2, duplicate_mode='update').get_json()
        c2 = self.post('commit', s2, duplicate_mode='update', preview_token=p2['preview_token'],
                       commit_message='Day 2 price cut and cleanup').get_json()['commit']

        # Commit 3: raise Tea price again, lower Juice price
        s3 = workbook([
            ['Product ID', 'Action', 'Name', 'Barcode', 'Price', 'Cost'],
            [str(tea.id), '', 'Tea', 'T1', 130, 65],
            [str(juice.id), '', 'Juice', 'J1', 140, 75],
        ])
        p3 = self.post('preview', s3, duplicate_mode='update').get_json()
        c3 = self.post('commit', s3, duplicate_mode='update', preview_token=p3['preview_token'],
                       commit_message='Day 3 adjustment').get_json()['commit']

        # List commits: at least 3 commits retained newest-first.
        listed = self.client.get('/api/products/import/commits').get_json()
        self.assertTrue(listed['success'])
        self.assertGreaterEqual(listed['retention_limit'], 3)
        self.assertEqual([c['id'] for c in listed['commits']], [c3['id'], c2['id'], c1['id']])

        # Inspect Commit 2 diff.
        detail = self.client.get(f"/api/products/import/commits/{c2['id']}").get_json()['commit']
        actions_by_name = {d['name']: d['action'] for d in detail['diff']}
        self.assertEqual(actions_by_name, {'Tea': 'update', 'Milk': 'delete', 'Soda': 'create'})

        # Export Commit 1 snapshot as editable Excel.
        exported = self.client.get(f"/api/products/import/commits/{c1['id']}/export?target=after")
        self.assertEqual(exported.status_code, 200)
        exp_rows, _ = _xlsx(exported.data)
        exp_prices = {cells[2][0]: float(cells[6][0]) for _, cells in exp_rows[1:]}
        self.assertEqual(exp_prices, {'Tea': 120.0, 'Milk': 240.0, 'Juice': 150.0})

        # Rollback to Commit 1 (after): restores Tea=120, Juice=150, recreates Milk=240, removes Soda, keeps Tea stock=9!
        rp = self.client.post(f"/api/products/import/commits/{c1['id']}/restore/preview",
                              json={'target': 'after'}).get_json()
        self.assertTrue(rp['success'], rp)
        self.assertEqual(rp['preview']['summary'], {
            'create': 1, 'update': 2, 'delete': 1, 'skip': 0, 'protected': 0, 'error': 0,
        })
        rc = self.client.post(f"/api/products/import/commits/{c1['id']}/restore/commit",
                              json={'target': 'after', 'restore_token': rp['restore_token']}).get_json()
        self.assertTrue(rc['success'], rc)
        self.assertEqual(rc['commit']['kind'], 'rollback')

        db.session.expire_all()
        tea_now = db.session.get(Product, tea.id)
        self.assertEqual((tea_now.price, tea_now.cost, tea_now.stock), (120.0, 60.0, 9))
        juice_now = Product.query.filter_by(barcode='J1').one()
        self.assertEqual((juice_now.price, juice_now.cost), (150.0, 80.0))
        milk_now = Product.query.filter_by(barcode='M1').one()
        self.assertEqual((milk_now.price, milk_now.cost, milk_now.stock), (240.0, 140.0, 0))
        self.assertIsNone(Product.query.filter_by(barcode='S1').first())

        # Undo Commit 1 (restore state BEFORE Commit 1): Tea=100/50 (stock still 9!), Milk=200/120, Juice removed!
        up = self.client.post(f"/api/products/import/commits/{c1['id']}/restore/preview",
                              json={'target': 'before'}).get_json()
        self.assertTrue(up['success'], up)
        uc = self.client.post(f"/api/products/import/commits/{c1['id']}/restore/commit",
                              json={'target': 'before', 'restore_token': up['restore_token']}).get_json()
        self.assertTrue(uc['success'], uc)
        db.session.expire_all()
        self.assertEqual((db.session.get(Product, tea.id).price, db.session.get(Product, tea.id).cost,
                          db.session.get(Product, tea.id).stock), (100.0, 50.0, 9))
        self.assertEqual(Product.query.filter_by(barcode='M1').one().price, 200.0)
        self.assertIsNone(Product.query.filter_by(barcode='J1').first())

    def test_version_control_retains_ten_commits_and_prunes_cleanly(self):
        tea = self.product(name='Tea', barcode='T1', price=10, cost=5, catalog_id='cat-t1')
        for step in range(1, 13):
            sheet = workbook([['Product ID', 'Price'], [str(tea.id), 10 + step]])
            prev = self.post('preview', sheet, duplicate_mode='update').get_json()
            res = self.post('commit', sheet, duplicate_mode='update',
                            preview_token=prev['preview_token'], commit_message=f'Commit #{step}')
            self.assertEqual(res.status_code, 200, res.get_json())
        listed = self.client.get('/api/products/import/commits').get_json()['commits']
        self.assertEqual(len(listed), 10)
        self.assertEqual(listed[0]['message'], 'Commit #12')
        self.assertEqual(listed[-1]['message'], 'Commit #3')
        self.assertIsNone(listed[-1]['parent_commit_id'])

    def test_rollback_keeps_protected_products_and_enforces_token_and_branch_security(self):
        tea = self.product(name='Tea', barcode='T1', price=10, cost=5, stock=7, catalog_id='cat-t1')
        sheet = workbook([
            ['Product ID', 'Name', 'Barcode', 'Price'],
            [str(tea.id), 'Tea', 'T1', 25],
            ['', 'Warehouse New', 'WN1', 50],
        ])
        prev = self.post('preview', sheet, duplicate_mode='update').get_json()
        c1 = self.post('commit', sheet, duplicate_mode='update',
                       preview_token=prev['preview_token'], commit_message='Add WN1 and reprice Tea').get_json()['commit']

        # Warehouse receives stock for WN1 -> WN1 is now protected from deletion!
        wn1 = Product.query.filter_by(barcode='WN1').one()
        db.session.add(WarehouseInventory(product_id=wn1.id, quantity=4, branch_id=self.branch.id))
        db.session.commit()

        # Preview undo Commit 1: Tea restores 25->10, WN1 is kept (protected), zero errors!
        rp = self.client.post(f"/api/products/import/commits/{c1['id']}/restore/preview",
                              json={'target': 'before'}).get_json()
        self.assertEqual(rp['preview']['summary'], {
            'create': 0, 'update': 1, 'delete': 0, 'skip': 0, 'protected': 1, 'error': 0,
        }, rp)
        self.assertTrue(rp['warnings'])

        # Tampered token rejected (409).
        bad = self.client.post(f"/api/products/import/commits/{c1['id']}/restore/commit",
                               json={'target': 'before', 'restore_token': rp['restore_token'] + 'x'})
        self.assertEqual(bad.status_code, 409)

        # Apply restore: Tea goes back to 10 (stock still 7), WN1 stays intact with warehouse stock 4.
        ok = self.client.post(f"/api/products/import/commits/{c1['id']}/restore/commit",
                              json={'target': 'before', 'restore_token': rp['restore_token']})
        self.assertEqual(ok.status_code, 200, ok.get_json())
        db.session.expire_all()
        self.assertEqual((db.session.get(Product, tea.id).price, db.session.get(Product, tea.id).stock), (10.0, 7))
        self.assertIsNotNone(db.session.get(Product, wn1.id))
        self.assertEqual(WarehouseInventory.query.filter_by(product_id=wn1.id).one().quantity, 4)

        # Wrong branch cannot inspect or restore Branch Local's single-branch commit (403).
        with self.client.session_transaction() as sess:
            sess['branch_id'] = self.other.id
        self.assertEqual(self.client.get(f"/api/products/import/commits/{c1['id']}").status_code, 403)
        self.assertEqual(self.client.post(f"/api/products/import/commits/{c1['id']}/restore/preview",
                                          json={'target': 'after'}).status_code, 403)

        # Cashier gets 403 on all version control endpoints.
        with self.client.session_transaction() as sess:
            sess['branch_id'] = self.branch.id
            sess['role'] = 'cashier'
        self.assertEqual(self.client.get('/api/products/import/commits').status_code, 403)
        self.assertEqual(self.client.get('/api/products/import/template?include_products=1').status_code, 403)
        self.assertEqual(self.client.post(f"/api/products/import/commits/{c1['id']}/restore/preview",
                                          json={'target': 'after'}).status_code, 403)

    def test_bulk_delete_blocks_products_with_active_accounting_history(self):
        import uuid as uuid_mod
        tea = self.product(name='Accounted Tea', barcode='ACC-1', price=100, cost=50, stock=0, catalog_id='cat-acc')
        sale = Sale(transaction_id='TXN-ACC-1', total=100.0, tax=0.0, payment_method='cash',
                    user_id=self.user.id, branch_id=self.branch.id)
        db.session.add(sale)
        db.session.flush()
        db.session.add(SaleItem(sale_id=sale.id, product_id=tea.id, quantity=1, price=100.0, tax=0.0))
        db.session.commit()

        setup = self.client.post('/api/accounting/setup', json={
            'key': str(uuid_mod.uuid4()), 'confirm': True, 'stock_costs_reviewed': True,
            'opening_balances': [
                {'branch_id': None, 'account_code': 'CASH', 'debit': '100.00', 'credit': '0.00'},
                {'branch_id': self.branch.id, 'account_code': 'CASH', 'debit': '25.00', 'credit': '0.00'},
            ],
            'payables': [],
        })
        self.assertEqual(setup.status_code, 200, setup.get_data(as_text=True))

        sheet = workbook([['Product ID', 'Action'], [str(tea.id), 'delete']])
        prev = self.post('preview', sheet, duplicate_mode='update').get_json()
        self.assertEqual(prev['preview']['summary']['error'], 1, prev)
        self.assertIn('accounting', prev['preview']['rows'][0]['message'].lower())
        res = self.post('commit', sheet, duplicate_mode='update', preview_token=prev['preview_token'])
        self.assertEqual(res.status_code, 400)
        self.assertIsNotNone(db.session.get(Product, tea.id))

    def test_prefilled_roundtrip_allows_untouched_legacy_and_inactive_categories_or_units(self):
        from product_import import _xlsx
        inactive_cat = Category(name='Archived Cat', branch_id=self.branch.id, is_active=False)
        inactive_unit = Unit(name='Legacy Box', symbol='lbox', is_active=False)
        db.session.add_all([inactive_cat, inactive_unit])
        db.session.flush()
        legacy = self.product(name='Legacy String Cat', barcode='LEG-1', price=100, cost=50,
                              category='Unnormalized Old Cat', category_id=None, unit_id=inactive_unit.id,
                              catalog_id='cat-leg')
        archived = self.product(name='Inactive Cat Item', barcode='ARC-1', price=200, cost=100,
                                category='Archived Cat', category_id=inactive_cat.id, unit_id=self.unit.id,
                                catalog_id='cat-arc')
        db.session.commit()

        dl = self.client.get('/api/products/import/template?include_products=1')
        self.assertEqual(dl.status_code, 200)
        rows, _ = _xlsx(dl.data)
        header = [cell[0] for cell in rows[0][1]]
        # Change price ONLY on archived item; keep legacy item and both inactive category/unit untouched.
        edited_rows = [header]
        for _, cells in rows[1:]:
            vals = [c[0] for c in cells]
            if vals[0] == str(archived.id):
                vals[6] = 250  # raise price 200 -> 250
            edited_rows.append(vals)
        content = workbook(edited_rows)
        prev = self.post('preview', content, duplicate_mode='update').get_json()
        self.assertEqual(prev['preview']['summary'], {'create': 0, 'update': 1, 'delete': 0, 'skip': 1, 'error': 0}, prev)
        commit_res = self.post('commit', content, duplicate_mode='update', preview_token=prev['preview_token'])
        self.assertEqual(commit_res.status_code, 200, commit_res.get_json())
        commit_id = commit_res.get_json()['commit']['id']
        db.session.expire_all()
        self.assertEqual((archived.price, archived.category_id), (250.0, inactive_cat.id))
        self.assertEqual((legacy.price, legacy.category, legacy.unit_id), (100.0, 'Unnormalized Old Cat', inactive_unit.id))

        # Undo commit must restore price 250 -> 200 WITHOUT wiping inactive_cat.id.
        up = self.client.post(f'/api/products/import/commits/{commit_id}/restore/preview',
                              json={'target': 'before'}).get_json()
        self.assertEqual(up['preview']['summary']['error'], 0, up)
        ur = self.client.post(f'/api/products/import/commits/{commit_id}/restore/commit',
                              json={'target': 'before', 'restore_token': up['restore_token']})
        self.assertEqual(ur.status_code, 200, ur.get_json())
        db.session.expire_all()
        self.assertEqual((archived.price, archived.category_id), (200.0, inactive_cat.id))

    def test_product_number_import_matching_leading_zeros_swap_and_rollback(self):
        from product_import import _xlsx
        first = self.product(name='Bolt A', barcode=None, sku='SKU-BA', product_number='00010',
                             price=10, cost=5, catalog_id='cat-pn-a')
        second = self.product(name='Bolt B', barcode=None, sku='SKU-BB', product_number='00020',
                              price=20, cost=9, catalog_id='cat-pn-b')

        # Pre-filled template exports Product Number as text preserving leading zeros.
        dl = self.client.get('/api/products/import/template?include_products=1')
        self.assertEqual(dl.status_code, 200)
        rows, _ = _xlsx(dl.data)
        by_id = {cells[0][0]: [c[0] for c in cells] for _, cells in rows[1:]}
        self.assertEqual(by_id[str(first.id)][5], '00010')
        self.assertEqual(by_id[str(second.id)][5], '00020')

        # Update matched purely by Product Number (case-insensitive) + create new with Product Number.
        sheet = workbook([
            ['Name', 'Product Number', 'Price', 'Cost'],
            ['Bolt A Updated', '00010', 14, 6],
            ['Bolt C', '00030', 35, 15],
        ])
        prev = self.post('preview', sheet, duplicate_mode='update').get_json()
        self.assertEqual(prev['preview']['summary'], {'create': 1, 'update': 1, 'skip': 0, 'error': 0}, prev)
        res = self.post('commit', sheet, duplicate_mode='update', preview_token=prev['preview_token'])
        self.assertEqual(res.status_code, 200, res.get_json())
        db.session.expire_all()
        self.assertEqual((first.name, first.price, first.product_number), ('Bolt A Updated', 14.0, '00010'))
        bolt_c = Product.query.filter_by(product_number='00030').one()
        self.assertEqual((bolt_c.name, bolt_c.price), ('Bolt C', 35.0))

        # Duplicate product_number in the same uploaded file must be rejected.
        dup_sheet = workbook([
            ['Name', 'Product Number', 'Price'],
            ['Dup 1', 'PN-DUP', 10],
            ['Dup 2', 'pn-dup', 12],
        ])
        dup_prev = self.post('preview', dup_sheet, duplicate_mode='update').get_json()
        self.assertEqual(dup_prev['preview']['summary']['error'], 2, dup_prev)

        # Swap product numbers across two products via Product ID + rollback restores originals.
        swap_sheet = workbook([
            ['Product ID', 'Name', 'Product Number', 'Price'],
            [str(first.id), 'Bolt A Updated', '00020', 14],
            [str(second.id), 'Bolt B', '00010', 20],
        ])
        swap_prev = self.post('preview', swap_sheet, duplicate_mode='update').get_json()
        self.assertEqual(swap_prev['preview']['summary'], {'create': 0, 'update': 2, 'skip': 0, 'error': 0}, swap_prev)
        swap_commit = self.post('commit', swap_sheet, duplicate_mode='update',
                                preview_token=swap_prev['preview_token']).get_json()
        self.assertTrue(swap_commit['success'], swap_commit)
        db.session.expire_all()
        self.assertEqual((first.product_number, second.product_number), ('00020', '00010'))

        # Rollback undo of swap restores 00010 and 00020 cleanly without collision!
        undo_prev = self.client.post(
            f"/api/products/import/commits/{swap_commit['commit']['id']}/restore/preview",
            json={'target': 'before'},
        ).get_json()
        self.assertEqual(undo_prev['preview']['summary']['error'], 0, undo_prev)
        undo_res = self.client.post(
            f"/api/products/import/commits/{swap_commit['commit']['id']}/restore/commit",
            json={'target': 'before', 'restore_token': undo_prev['restore_token']},
        )
        self.assertEqual(undo_res.status_code, 200, undo_res.get_json())
        db.session.expire_all()
        self.assertEqual((first.product_number, second.product_number), ('00010', '00020'))

    def test_client_screenshot_excel_and_csv_import_with_product_codes_and_commas(self):
        # Mirror the client's real spreadsheet layout (Creation Date, Item, Description,
        # 2nd Description, Group, UOM, Ref. Cost, Ref. Price, Active, Qty, Remark 1, Remark 2, Serial).
        if not Unit.query.filter(db.func.lower(Unit.symbol) == 'pcs').first():
            db.session.add(Unit(name='Pieces', symbol='Pcs', is_active=True))
            db.session.commit()
        client_sheet = workbook([
            ['Creation Date', 'Item', 'Description', '2nd Description', 'Group', 'UOM',
             'Ref. Cost', 'Ref. Price', 'Active', 'Qty', 'Remark 1', 'Remark 2', 'Serial'],
            ['30-Jun-25', 'BP000001', 'BABI MILD ULTRA MILD BIOGANIK BABY BAR SOAP 180ML',
             '8851123343022', 'BABY PRODUCT', 'Pcs', '2,100.00', '2,650.00', 'True', 0, 'BABY CARE', '', 'False'],
            ['23-Mar-24', 'BP000027', 'WET TISSUE-HAPPY MAMMY BABY WIPES 30S BLUE',
             '8836000001479/8836000001486', 'BABY PRODUCT', 'Pcs', '4,800.00', '5,700.00', 'True', 2, 'BABY CARE', '', 'False'],
        ])
        prev = self.post('preview', client_sheet, duplicate_mode='update', create_categories='true').get_json()
        self.assertTrue(prev['success'], prev)
        self.assertEqual(prev['mapping']['product_code'], 'Item')
        self.assertEqual(prev['mapping']['name'], 'Description')
        self.assertEqual(prev['mapping']['barcode'], '2nd Description')
        self.assertEqual(prev['mapping']['category'], 'Group')
        self.assertEqual(prev['mapping']['unit'], 'UOM')
        self.assertEqual(prev['mapping']['cost'], 'Ref. Cost')
        self.assertEqual(prev['mapping']['price'], 'Ref. Price')
        self.assertEqual(prev['preview']['summary'], {'create': 2, 'update': 0, 'skip': 0, 'error': 0}, prev)
        self.assertEqual(prev['preview']['rows'][0]['product_code'], 'BP000001')

        commit = self.post('commit', client_sheet, duplicate_mode='update', create_categories='true',
                           preview_token=prev['preview_token']).get_json()
        self.assertTrue(commit['success'], commit)
        soap = Product.query.filter_by(branch_id=self.branch.id, product_number='BP000001').one()
        self.assertEqual(soap.name, 'BABI MILD ULTRA MILD BIOGANIK BABY BAR SOAP 180ML')
        self.assertEqual(soap.barcode, '8851123343022')
        self.assertEqual((soap.cost, soap.price, soap.stock), (2100.0, 2650.0, 0))
        wipes = Product.query.filter_by(branch_id=self.branch.id, product_number='BP000027').one()
        self.assertEqual(wipes.barcode, '8836000001479/8836000001486')
        self.assertEqual((wipes.cost, wipes.price), (4800.0, 5700.0))

        # Re-importing the app's own Product List Excel export must strip TOTAL footer & — placeholders cleanly.
        exported = self.client.get('/api/products/export?format=xlsx')
        self.assertEqual(exported.status_code, 200)
        re_prev = self.post('preview', exported.data, duplicate_mode='update').get_json()
        self.assertTrue(re_prev['success'], re_prev)
        self.assertEqual(re_prev['preview']['summary']['error'], 0, re_prev)
        self.assertFalse(any(r.get('name') == 'TOTAL' for r in re_prev['preview']['rows']))

    def test_auto_generate_product_codes_on_import_respects_existing_and_file_codes(self):
        self.product(name='Existing Baby Item', product_number='BP000003', price=10, cost=5)
        sheet = workbook([
            ['Name', 'Product Code', 'Category', 'Price'],
            ['Baby Lotion Auto 1', '', 'BABY PRODUCT', 9700],
            ['Baby Explicit 5', 'BP000005', 'BABY PRODUCT', 8000],
            ['Baby Lotion Auto 2', '', 'BABY PRODUCT', 9900],
            ['Uncategorized Auto', '', '', 1500],
        ])
        prev = self.post('preview', sheet, duplicate_mode='update', create_categories='true',
                         auto_generate_codes='true').get_json()
        self.assertTrue(prev['success'], prev)
        self.assertEqual(prev['preview']['summary'], {'create': 4, 'update': 0, 'skip': 0, 'error': 0}, prev)
        codes = [r['product_code'] for r in prev['preview']['rows']]
        # BP000003 in DB + BP000005 in same file => auto-generated BP codes start at BP000006, BP000007!
        self.assertEqual(codes, ['BP000006', 'BP000005', 'BP000007', 'PR000001'])

        # Preview token binds auto_generate_codes: changing the flag on commit must fail with 409.
        stale = self.post('commit', sheet, duplicate_mode='update', create_categories='true',
                          auto_generate_codes='false', preview_token=prev['preview_token'])
        self.assertEqual(stale.status_code, 409)

        commit = self.post('commit', sheet, duplicate_mode='update', create_categories='true',
                           auto_generate_codes='true', preview_token=prev['preview_token']).get_json()
        self.assertTrue(commit['success'], commit)
        saved = {p.name: p.product_number for p in Product.query.filter_by(branch_id=self.branch.id).all()}
        self.assertEqual(saved['Baby Lotion Auto 1'], 'BP000006')
        self.assertEqual(saved['Baby Explicit 5'], 'BP000005')
        self.assertEqual(saved['Baby Lotion Auto 2'], 'BP000007')
        self.assertEqual(saved['Uncategorized Auto'], 'PR000001')

        # Legacy mapping key 'product_number' remains accepted by API callers.
        legacy_sheet = workbook([['Name', 'My Custom Code', 'Price'], ['Legacy Mapped', 'LG000001', 25]])
        legacy_prev = self.post('preview', legacy_sheet, mapping=json.dumps({'product_number': 'My Custom Code'})).get_json()
        self.assertTrue(legacy_prev['success'], legacy_prev)
        self.assertEqual(legacy_prev['preview']['rows'][0]['product_code'], 'LG000001')

    def test_smart_import_fills_missing_codes_allows_multi_barcodes_and_pcs_alias(self):
        # 1. Existing product with product_code only (no barcode yet) can receive barcode cleanly.
        by_code = self.product(name='Baby Bar Soap 180ML', barcode=None, product_number='BP000001',
                               price=2650, cost=2100, catalog_id='cat-smart-soap')
        # 2. Existing product with name only (no barcode/code yet) can receive both cleanly.
        by_name = self.product(name='Baby Bath 180ML', barcode=None, product_number=None,
                               price=7750, cost=6200, catalog_id='cat-smart-bath')
        long_multi_barcode = '4710027688957/8836000189283/8836000189290/8836000189269/8836000189276'
        sheet = workbook([
            ['Name', 'Barcode', 'Product Code', 'Price', 'Cost', 'Top Level Category (Group)', 'Category', 'Unit', 'Tax Rate'],
            ['Baby Bar Soap 180ML', '8851123343022', 'BP000001', 2650, 2100, 'BABY PRODUCT', 'BABY CARE', 'Pcs', 0],
            ['Baby Bath 180ML', '8851123343084', 'BP000002', 7750, 6200, 'BABY PRODUCT', 'BABY CARE', 'Pcs', 0],
            ['Good Baby Wipes 80PCS', long_multi_barcode, 'BP000049', 4900, 4000, 'BABY PRODUCT', 'BABY CARE', 'Pcs', 0],
        ])
        prev = self.post('preview', sheet, duplicate_mode='update', create_categories='true').get_json()
        self.assertTrue(prev['success'], prev)
        self.assertEqual(prev['preview']['summary'], {'create': 1, 'update': 2, 'skip': 0, 'error': 0}, prev)
        commit = self.post('commit', sheet, duplicate_mode='update', create_categories='true',
                           preview_token=prev['preview_token']).get_json()
        self.assertTrue(commit['success'], commit)
        db.session.expire_all()
        self.assertEqual(by_code.barcode, '8851123343022')
        self.assertEqual((by_name.barcode, by_name.product_number), ('8851123343084', 'BP000002'))
        wipes = Product.query.filter_by(branch_id=self.branch.id, product_number='BP000049').one()
        self.assertEqual(wipes.barcode, long_multi_barcode)
        self.assertEqual(wipes.unit_id, self.unit.id)

