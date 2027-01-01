"""Manager-controlled, store-wide automatic offline fetch preference."""

import uuid

from app import AppSetting, Branch, User, app, branch_setting_key, db


def test_automated_offline_fetch_settings():
    app.config.update(TESTING=True)
    with app.app_context():
        user = User.query.filter_by(username='admin').first()
        assert user is not None
        branch = Branch(name='Offline preference test', code='AUTO-' + uuid.uuid4().hex[:8], is_active=True)
        other_branch = Branch(name='Offline preference test 2', code='AUTO2-' + uuid.uuid4().hex[:8], is_active=True)
        db.session.add_all([branch, other_branch])
        db.session.commit()
        key = 'automated_offline_fetch'
        legacy_key = branch_setting_key(branch.id, 'automated_offline_fetch')
        previous_global = AppSetting.query.filter_by(key=key).first()
        previous_global_val = previous_global.value if previous_global else None
        if previous_global:
            db.session.delete(previous_global)
        AppSetting.query.filter(AppSetting.key.like('branch_%_automated_offline_fetch')).delete(synchronize_session=False)
        db.session.commit()
        client = app.test_client()
        try:
            with client.session_transaction() as session:
                session.update(user_id=user.id, role='manager', branch_id=branch.id)
            assert client.get('/api/settings').get_json()['automated_offline_fetch'] is False
            for invalid in ('on', 1, None, []):
                response = client.put('/api/settings', json={'branch_id': branch.id, 'automated_offline_fetch': invalid})
                assert response.status_code == 400
                assert AppSetting.query.filter_by(key=key).first() is None
            response = client.put('/api/settings', json={'branch_id': branch.id, 'automated_offline_fetch': True})
            assert response.status_code == 200
            assert response.get_json()['automated_offline_fetch'] is True
            assert client.get('/api/settings').get_json()['automated_offline_fetch'] is True
            # Persists across newly created / other branches
            with client.session_transaction() as session:
                session['branch_id'] = other_branch.id
            assert client.get('/api/settings').get_json()['automated_offline_fetch'] is True
            with client.session_transaction() as session:
                session['role'] = 'cashier'
            assert client.get('/api/settings').get_json()['automated_offline_fetch'] is True
            assert client.put('/api/settings', json={'automated_offline_fetch': False}).status_code == 403
            with client.session_transaction() as session:
                session['role'] = 'manager'
                session['branch_id'] = branch.id
            assert client.put('/api/settings', json={'branch_id': -1, 'automated_offline_fetch': False}).status_code == 409
            response = client.put('/api/settings', json={'branch_id': branch.id, 'automated_offline_fetch': False})
            assert response.get_json()['automated_offline_fetch'] is False
            # Turning off also applies to the other branch
            with client.session_transaction() as session:
                session['branch_id'] = other_branch.id
            assert client.get('/api/settings').get_json()['automated_offline_fetch'] is False
            # Legacy branch-scoped 'on' value is honored until global key is written
            setting = AppSetting.query.filter_by(key=key).first()
            if setting:
                db.session.delete(setting)
            db.session.add(AppSetting(key=legacy_key, value='on'))
            db.session.commit()
            assert client.get('/api/settings').get_json()['automated_offline_fetch'] is True
            response = client.put('/api/settings', json={'branch_id': other_branch.id, 'automated_offline_fetch': False})
            assert response.status_code == 200
            assert response.get_json()['automated_offline_fetch'] is False
            assert AppSetting.query.filter_by(key=legacy_key).first() is None
        finally:
            AppSetting.query.filter_by(key=legacy_key).delete(synchronize_session=False)
            setting = AppSetting.query.filter_by(key=key).first()
            if previous_global_val is None:
                if setting:
                    db.session.delete(setting)
            elif setting:
                setting.value = previous_global_val
            else:
                db.session.add(AppSetting(key=key, value=previous_global_val))
            db.session.delete(branch)
            db.session.delete(other_branch)
            db.session.commit()