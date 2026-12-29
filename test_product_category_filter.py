"""Branch-local hierarchical Products filters, paging and report scope."""
from unittest.mock import patch

import pytest

from test_inventory_scalability import world, client


@pytest.fixture(scope='module')
def tree(world):
    m = world
    with m.app.app_context():
        root = m.Category(name='Filter root', branch_id=m.scale['branch'])
        foreign = m.Category(name='Filter root', branch_id=m.scale['foreign'])
        m.db.session.add_all([root, foreign])
        m.db.session.flush()
        child = m.Category(name='Filter child', parent_id=root.id, branch_id=root.branch_id)
        m.db.session.add(child)
        m.db.session.flush()
        leaf = m.Category(name='Filter leaf', parent_id=child.id, branch_id=root.branch_id)
        m.db.session.add(leaf)
        m.db.session.flush()
        ids = m.scale['products'][:4]
        for product_id, category in zip(ids, [root, child, leaf, None]):
            product = m.db.session.get(m.Product, product_id)
            product.category_id = category.id if category else None
            product.category = category.name if category else None
        m.db.session.commit()
        return dict(root=root.id, child=child.id, leaf=leaf.id, foreign=foreign.id, ids=ids)


def test_subtree_management_cursor_and_legacy(world, tree):
    c = client(world)
    base = f"/api/products?view=management&per_page=1&category_id={tree['root']}"
    found = []
    url = base
    while True:
        response = c.get(url)
        assert response.status_code == 200
        data = response.get_json()
        found.extend(item['id'] for item in data['items'])
        if not data['has_more']:
            break
        url = base + '&cursor=' + str(data['next_cursor'])
    assert set(found) == set(tree['ids'][:3])
    legacy = c.get(f"/api/products?page=1&per_page=30&category_id={tree['child']}").get_json()
    assert {row['id'] for row in legacy['items']} == set(tree['ids'][1:3])
    uncategorized = c.get('/api/products?view=management&category_id=uncategorized').get_json()
    assert tree['ids'][3] in {row['id'] for row in uncategorized['items']}
    assert c.get(base + '&q=NoSuchFilterProduct').get_json()['items'] == []


@pytest.mark.parametrize('category', ['foreign', '999999999', '9999999999999999999999', 'bad', '-1'])
def test_reject_stale_or_foreign_filters(world, tree, category):
    value = tree.get(category, category)
    c = client(world)
    for endpoint in [
        '/api/products?view=management',
        '/api/products?page=1&per_page=10',
        '/api/products/export?format=xlsx',
        '/api/purchase_orders/products?limit=30',
        '/api/settings/moq/products?page=1&per_page=25',
        '/api/warehouse?view=register&per_page=30',
    ]:
        assert c.get(f'{endpoint}&category_id={value}').status_code == 400


def test_purchase_order_products_category_subtree_and_search(world, tree):
    c = client(world)
    root_rows = c.get(f"/api/purchase_orders/products?limit=30&category_id={tree['root']}").get_json()
    assert {row['id'] for row in root_rows} == set(tree['ids'][:3])
    child_rows = c.get(f"/api/purchase_orders/products?limit=30&category_id={tree['child']}").get_json()
    assert {row['id'] for row in child_rows} == set(tree['ids'][1:3])
    assert c.get(f"/api/purchase_orders/products?limit=30&category_id={tree['root']}&q=NoSuchFilterProduct").get_json() == []


def test_purchase_order_products_and_categories_branch_filter(world, tree):
    c = client(world)
    current_branch_id = world.scale['branch']
    foreign_branch_id = world.scale['foreign']

    # Default (no branch_id or branch_id=all) includes foreign branch products.
    foreign_lookup = c.get(f"/api/purchase_orders/products?limit=30&branch_id={foreign_branch_id}").get_json()
    assert foreign_lookup
    assert all(row['branch_id'] == foreign_branch_id for row in foreign_lookup)
    assert world.scale['foreign_product'] in {row['id'] for row in foreign_lookup}

    # branch_id=current filters to the active session branch only.
    current_lookup = c.get("/api/purchase_orders/products?limit=30&branch_id=current").get_json()
    assert current_lookup
    assert all(row['branch_id'] == current_branch_id for row in current_lookup)
    assert world.scale['foreign_product'] not in {row['id'] for row in current_lookup}

    # Categories for another active branch can be fetched by managers and validated with that branch.
    foreign_cats = c.get(f"/api/categories?active_only=true&counts=false&branch_id={foreign_branch_id}").get_json()
    assert tree['foreign'] in {row['id'] for row in foreign_cats}
    assert c.get(f"/api/purchase_orders/products?limit=30&branch_id={foreign_branch_id}&category_id={tree['foreign']}").status_code == 200
    assert c.get(f"/api/purchase_orders/products?limit=30&branch_id={foreign_branch_id}&category_id={tree['root']}").status_code == 400

    # Invalid or unknown branch_id is rejected with 400.
    for bad in ('bad', '-1', '999999999'):
        assert c.get(f"/api/purchase_orders/products?limit=30&branch_id={bad}").status_code == 400
        assert c.get(f"/api/categories?active_only=true&counts=false&branch_id={bad}").status_code == 400

    # Offset paging returns non-overlapping subsequent pages and includes stock/category fields.
    first_page = c.get("/api/purchase_orders/products?limit=50&offset=0").get_json()
    second_page = c.get("/api/purchase_orders/products?limit=50&offset=50").get_json()
    assert len(first_page) == 50 and second_page
    assert not ({row['id'] for row in first_page} & {row['id'] for row in second_page})
    assert 'stock' in first_page[0] and 'category' in first_page[0]


def test_moq_products_category_subtree_and_search(world, tree):
    c = client(world)
    root_rows = c.get(f"/api/settings/moq/products?page=1&per_page=25&category_id={tree['root']}").get_json()['items']
    assert {row['id'] for row in root_rows} == set(tree['ids'][:3])
    child_rows = c.get(f"/api/settings/moq/products?page=1&per_page=25&category_id={tree['child']}").get_json()['items']
    assert {row['id'] for row in child_rows} == set(tree['ids'][1:3])
    assert c.get(f"/api/settings/moq/products?page=1&per_page=25&category_id={tree['root']}&q=NoSuchFilterProduct").get_json()['items'] == []


def test_exports_intersect_selection_and_category_and_reject_all_branch_scope(world, tree):
    c = client(world)
    records = []

    def report(rows, **kwargs):
        records.extend(rows)
        assert 'Filter root' in kwargs['filters_text']
        return {'file_stem': 'filter-test'}

    with patch.object(world, 'build_product_catalog_report', report), patch.object(world, 'build_report_xlsx', return_value=b'x'):
        response = c.get(f"/api/products/export?format=xlsx&category_id={tree['root']}&ids=" + ','.join(map(str, tree['ids'])))
    assert response.status_code == 200
    assert len(records) == 3
    assert {row['category'] for row in records} == {'Filter root', 'Filter child', 'Filter leaf'}
    for endpoint in ['/api/products?view=management', '/api/products/export?format=xlsx']:
        assert c.get(f"{endpoint}&catalog_scope=all&category_id={tree['root']}").status_code == 400
    assert c.get(f"/api/products/export?category_id={tree['root']}&branch_id={world.scale['foreign']}").status_code == 409