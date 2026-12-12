"""Saved label profile validation and isolated application integration."""
import os
import subprocess
import sys
import tempfile

import pytest

from label_profiles import resolve_profile, validate_profiles


def document():
    return {'default_profile_id': 'small', 'profiles': [
        {'id': 'small', 'name': 'Small', 'printer_name': 'Printer A', 'enabled': True,
         'geometry': {'label_width_mm': 32, 'label_height_mm': 19,
                      'label_gap_mm': 3, 'label_columns': 3}},
        {'id': 'large', 'name': 'Large', 'printer_name': 'Printer B', 'enabled': True,
         'geometry': {'label_width_mm': 40, 'label_height_mm': 25,
                      'label_gap_mm': 2, 'label_vertical_gap_mm': 4,
                      'label_columns': 2, 'label_offset_x_mm': 1,
                      'label_offset_y_mm': 0.5}},
    ]}


def test_geometry_and_resolution_are_independent():
    profiles = validate_profiles(document())
    small = resolve_profile(profiles)
    large = resolve_profile(profiles, 'large')
    assert small['geometry']['page_width_mm'] == 102
    assert small['geometry']['row_pitch_mm'] == 22
    assert large['geometry']['page_width_mm'] == 82
    assert large['geometry']['row_pitch_mm'] == 29
    large['geometry']['label_width_mm'] = 99
    assert resolve_profile(profiles, 'large')['geometry']['label_width_mm'] == 40


@pytest.mark.parametrize('key,value', [
    ('label_columns', 2.5), ('label_columns', True), ('label_width_mm', float('nan')),
    ('label_width_mm', float('inf')), ('label_height_mm', 0),
    ('label_vertical_gap_mm', -1), ('label_offset_y_mm', 11),
    ('label_width_mm', 10 ** 400),
])
def test_rejects_invalid_geometry(key, value):
    data = document()
    data['profiles'][0]['geometry'][key] = value
    with pytest.raises(ValueError):
        validate_profiles(data)


def test_rejects_invalid_defaults_duplicates_and_disabled_selection():
    for mutate in (
        lambda d: d.update(default_profile_id='missing'),
        lambda d: d['profiles'][0].update(enabled=False),
        lambda d: d['profiles'][1].update(id='small'),
        lambda d: d['profiles'][1].update(name=' SMALL '),
        lambda d: d['profiles'][1].update(name=' '),
    ):
        data = document()
        mutate(data)
        with pytest.raises(ValueError):
            validate_profiles(data)
    data = document()
    data['profiles'][1]['enabled'] = False
    with pytest.raises(ValueError):
        resolve_profile(validate_profiles(data), 'large')


def test_profile_document_limits_and_text_validation():
    for invalid in (None, [], {}, {'profiles': [], 'default_profile_id': 'none'}):
        with pytest.raises(ValueError):
            validate_profiles(invalid)
    for field, value in [('id', '../other'), ('name', 'x' * 81),
                         ('printer_name', 'x' * 161), ('enabled', 'true')]:
        data = document()
        data['profiles'][0][field] = value
        with pytest.raises(ValueError):
            validate_profiles(data)


def test_backend_profiles_in_disposable_database():
    # A fresh process configures the database before importing the application.
    with tempfile.TemporaryDirectory(prefix='pos-label-profiles-') as directory:
        script = r'''
import copy, json, os
from flask import Flask
from unittest.mock import patch
original_init = Flask.__init__
def isolated_init(self, *args, **kwargs):
    kwargs['instance_path'] = os.environ['POS_PERMISSION_INSTANCE']
    original_init(self, *args, **kwargs)
with patch.object(Flask, '__init__', isolated_init):
    import app as module
from app import app, db, Branch, User, Product, AppSetting, branch_setting_key
from test_label_profiles import document
app.config.update(TESTING=True)
with app.app_context():
    branch = Branch.query.first()
    user = User.query.filter_by(username='admin').first()
    other = Branch(name='Other label branch', code='LABEL-OTHER')
    db.session.add(other)
    db.session.commit()
    client = app.test_client()
    def login(branch_id=branch.id, role='manager'):
        with client.session_transaction() as s:
            s['user_id'], s['role'], s['branch_id'] = user.id, role, branch_id
    login()
    initial = client.get('/api/settings').json['label_profiles']
    assert initial['default_profile_id'] == 'default'
    assert initial['profiles'][0]['geometry']['label_columns'] == 3
    data = document()
    saved = client.put('/api/settings', json={'label_profiles': data})
    assert saved.status_code == 200, saved.json
    assert saved.json['label_profiles']['profiles'][1]['geometry']['label_vertical_gap_mm'] == 4
    assert client.get('/api/settings').json['label_profiles'] == saved.json['label_profiles']
    invalid = copy.deepcopy(data)
    invalid['profiles'][1]['geometry']['label_columns'] = 2.5
    assert client.put('/api/settings', json={'label_profiles': invalid, 'label_geometry': {'label_width_mm': 99}}).status_code == 400
    assert client.get('/api/settings').json['label_geometry']['label_width_mm'] == 32
    product = Product(name='Profile product', price=1234, stock=0, tax_rate=0,
                      branch_id=branch.id, barcode='PROFILE-123')
    db.session.add(product)
    db.session.commit()
    form = {'product_ids': str(product.id), 'quantities': json.dumps({str(product.id): 5}), 'profile_id': 'large'}
    html = client.post('/api/products/barcode_labels/print', data=form)
    assert html.status_code == 200, html.json
    text = html.get_data(as_text=True)
    assert 'size: 82mm 29mm' in text
    assert 'repeat(2, 40mm)' in text
    assert text.count('class="label-row"') == 3
    assert text.count('class="label label--empty"') == 1
    assert 'Printer B' in text
    default = client.post('/api/products/barcode_labels/print', data={**form, 'profile_id': ''})
    assert 'size: 102mm 22mm' in default.get_data(as_text=True)
    pdf = client.post('/api/products/barcode_labels', json={'product_ids': [product.id], 'quantities': {str(product.id): 5}, 'profile_id': 'large'})
    assert pdf.status_code == 200, pdf.json
    assert pdf.data.startswith(b'%PDF')
    # ReportLab page size is the same one-row roll pitch as the HTML path.
    import re
    box = re.search(rb'/MediaBox\s*\[\s*0\s+0\s+([\d.]+)\s+([\d.]+)', pdf.data)
    assert box, pdf.data[:500]
    assert abs(float(box[1]) - 82 * 2.83465) < .01
    assert abs(float(box[2]) - 29 * 2.83465) < .01
    assert b'/Count 3' in pdf.data
    # The generated document is a snapshot, not a live read of current settings.
    edited = copy.deepcopy(data)
    edited['profiles'][1]['geometry']['label_width_mm'] = 45
    assert client.put('/api/settings', json={'label_profiles': edited}).status_code == 200
    assert 'size: 82mm 29mm' in html.get_data(as_text=True)
    assert 'size: 92mm 29mm' in client.post('/api/products/barcode_labels/print', data=form).get_data(as_text=True)
    assert client.put('/api/settings', json={'label_profiles': data}).status_code == 200
    # Width-fitting long codes must not shrink physical barcode height to a
    # fraction of a millimetre, and long product names must still generate PDF.
    product.barcode = 'ABCDEFGHIJ' * 7
    product.name = 'Long product name ' * 30
    db.session.commit()
    matrices = []
    original_draw = module.renderPDF.draw
    def capture_draw(drawing, canvas, *args, **kwargs):
        matrices.append(canvas._currentMatrix)
        return original_draw(drawing, canvas, *args, **kwargs)
    with patch.object(module.renderPDF, 'draw', capture_draw):
        long_pdf = client.post('/api/products/barcode_labels', json={
            'product_ids': [product.id], 'profile_id': 'small'})
    assert long_pdf.status_code == 200, long_pdf.json
    assert matrices and matrices[0][0] < .3 and matrices[0][3] > .8, matrices
    # Explicit stale/foreign IDs fail, never silently print the default stock.
    for path, body in [('/api/products/barcode_labels/print', {'data': {**form, 'profile_id': 'foreign'}}),
                       ('/api/products/barcode_labels', {'json': {'product_ids': [product.id], 'profile_id': 'foreign'}})]:
        assert client.post(path, **body).status_code == 400
    login(other.id)
    assert client.get('/api/settings').json['label_profiles']['default_profile_id'] == 'default'
    assert client.put('/api/settings', json={'branch_id': branch.id, 'label_profiles': data}).status_code == 409
    # Even with matching product data a profile is resolved in the active branch.
    foreign = Product(name='Other product', price=1, stock=0, tax_rate=0, branch_id=other.id, barcode='OTHER-PROFILE')
    db.session.add(foreign)
    db.session.commit()
    assert client.post('/api/products/barcode_labels/print', data={**form, 'product_ids': str(foreign.id)}).status_code == 400
    login(role='cashier')
    assert client.put('/api/settings', json={'label_profiles': data}).status_code == 403
    login()
    data['profiles'][1]['enabled'] = False
    assert client.put('/api/settings', json={'label_profiles': data}).status_code == 200
    assert client.post('/api/products/barcode_labels/print', data=form).status_code == 400
    # Old label_geometry writers update the default profile, not other profiles.
    assert client.put('/api/settings', json={'label_geometry': {'label_width_mm': 35}}).status_code == 200
    current = client.get('/api/settings').json['label_profiles']
    assert current['profiles'][0]['geometry']['label_width_mm'] == 35
    assert current['profiles'][1]['geometry']['label_width_mm'] == 40
'''
        env = dict(os.environ, POS_PERMISSION_INSTANCE=directory)
        result = subprocess.run([sys.executable, '-c', script], env=env,
                                capture_output=True, text=True, timeout=180)
        assert result.returncode == 0, result.stdout + result.stderr