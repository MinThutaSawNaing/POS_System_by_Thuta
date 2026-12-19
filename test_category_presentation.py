"""Supplier category presentation keeps identity separate from shelf labels."""

import unittest
import uuid

from app import app, db, Branch, Category, Supplier, User
from product_import import _category_path_map


class SupplierCategoryPresentationTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True)
        self.ctx = app.app_context()
        self.ctx.push()
        token = uuid.uuid4().hex[:10]
        self.branch = Branch(name='Presentation ' + token, code='CP' + token,
                             is_active=True, is_default=False)
        db.session.add(self.branch)
        db.session.flush()
        self.roots = [Category(name=name, branch_id=self.branch.id)
                      for name in ('Phones ' + token, 'Computers ' + token)]
        db.session.add_all(self.roots)
        db.session.flush()
        self.leaves = [Category(name='256GB', parent_id=root.id,
                                branch_id=self.branch.id) for root in self.roots]
        db.session.add_all(self.leaves)
        db.session.flush()
        self.suppliers = [Supplier(name='Shelf supplier ' + token + str(index),
                                   branch_id=self.branch.id, category_id=leaf.id,
                                   category=leaf.name)
                          for index, leaf in enumerate(self.leaves)]
        self.legacy = Supplier(name='Legacy supplier ' + token,
                               branch_id=self.branch.id, category='Legacy ' + token)
        self.uncategorized = Supplier(name='Uncategorized ' + token,
                                      branch_id=self.branch.id)
        db.session.add_all(self.suppliers + [self.legacy, self.uncategorized])
        db.session.commit()
        self.client = app.test_client()
        user = User.query.filter_by(username='admin').first()
        with self.client.session_transaction() as session:
            session['user_id'] = user.id
            session['role'] = 'manager'
            session['branch_id'] = self.branch.id

    def tearDown(self):
        db.session.rollback()
        for supplier in self.suppliers + [self.legacy, self.uncategorized]:
            db.session.delete(supplier)
        db.session.commit()
        for category in self.leaves:
            db.session.delete(category)
        db.session.commit()
        for category in self.roots:
            db.session.delete(category)
        db.session.commit()
        db.session.delete(self.branch)
        db.session.commit()
        self.ctx.pop()

    def _rows(self, **query):
        response = self.client.get('/api/suppliers', query_string=query)
        self.assertEqual(response.status_code, 200, response.get_json())
        return {row['id']: row for row in response.get_json()}

    def test_list_and_detail_expose_path_without_changing_leaf_or_id(self):
        rows = self._rows()
        for supplier, root, leaf in zip(self.suppliers, self.roots, self.leaves):
            response = self.client.get('/api/suppliers/' + str(supplier.id))
            self.assertEqual(response.status_code, 200)
            for row in (rows[supplier.id], response.get_json()):
                self.assertEqual(row['category'], leaf.name)
                self.assertEqual(row['category_id'], leaf.id)
                self.assertEqual(row['top_level_category'], root.name)
                self.assertEqual(row['category_path'], root.name + ' / ' + leaf.name)
                self.assertEqual(row['parent_category'], root.name)

    def test_category_id_filter_does_not_merge_duplicate_leaf_names(self):
        rows = self._rows(category_id=self.leaves[0].id)
        self.assertIn(self.suppliers[0].id, rows)
        self.assertNotIn(self.suppliers[1].id, rows)

    def test_full_path_filter_and_legacy_leaf_filter_remain_compatible(self):
        rows = self._rows(category=self.roots[0].name + ' / 256GB')
        self.assertEqual(set(rows), {self.suppliers[0].id})
        rows = self._rows(category='256GB')
        self.assertTrue({supplier.id for supplier in self.suppliers}.issubset(rows))
        self.assertEqual(set(self._rows(category=self.legacy.category)), {self.legacy.id})

    def test_legacy_and_uncategorized_labels_have_safe_fallbacks(self):
        rows = self._rows()
        for supplier, label in ((self.legacy, self.legacy.category),
                                (self.uncategorized, None)):
            self.assertEqual(rows[supplier.id]['category_path'], label)
            self.assertIsNone(rows[supplier.id]['parent_category'])
            self.assertIsNone(rows[supplier.id]['category_id'])

    def test_supplier_choices_and_import_paths_agree_for_duplicate_leaves(self):
        response = self.client.get('/api/suppliers/categories')
        self.assertEqual(response.status_code, 200)
        choices = {row['id']: row for row in response.get_json()}
        import_paths = _category_path_map(self.roots + self.leaves)
        for root, leaf in zip(self.roots, self.leaves):
            self.assertEqual(choices[leaf.id]['path'], root.name + ' / 256GB')
            self.assertEqual(choices[leaf.id]['depth'], 1)
            self.assertEqual(import_paths[leaf.id], choices[leaf.id]['path'])


if __name__ == '__main__':
    unittest.main()