"""Quartermaster restock: key admin page, settings import and hiding the feature when disabled."""
import re

import pytest


def _login(client, app, role='admin'):
    from app.models.user import User
    from app import db as _db
    username = f'tester-{role}'
    if not User.query.filter_by(username=username).first():
        u = User(username=username, role=role)
        u.set_password('testpass')
        _db.session.add(u)
        _db.session.commit()
    client.post('/auth/login', data={'username': username, 'password': 'testpass'}, follow_redirects=True)


def _token(client):
    page = client.get('/restock/keys').get_data(as_text=True)
    return re.search(r'name="csrf-token" content="([0-9a-f]+)"', page).group(1)


@pytest.fixture
def enabled(app):
    app.config['RESTOCK_ENABLED'] = True
    return app


@pytest.fixture
def admin(client, enabled, db):
    _login(client, enabled)
    return client


def _post(client, url, json, token=None):
    headers = {'X-CSRF-Token': token} if token else {}
    return client.post(url, json=json, headers=headers)


ROUTES = [('get', '/restock/keys'), ('post', '/restock/keys'), ('post', '/restock/keys/1/revoke'),
          ('post', '/restock/settings/import')]


@pytest.mark.parametrize('method,url', ROUTES)
def test_all_restock_routes_404_when_disabled(client, app, db, method, url):
    _login(client, app)
    assert getattr(client, method)(url).status_code == 404


def test_nav_shows_nothing_restock_related_when_disabled(client, app, db):
    _login(client, app)
    page = client.get('/', follow_redirects=True).get_data(as_text=True)
    assert '/restock/' not in page
    assert 'Restock Keys' not in page  # ("Days Until Restock" is Armada's own forecast, not this feature)


def test_nav_shows_restock_keys_for_admin_when_enabled(admin):
    page = admin.get('/', follow_redirects=True).get_data(as_text=True)
    assert '/restock/keys' in page


def test_non_admin_cannot_view_or_create_keys(client, enabled, db):
    _login(client, enabled, role='readonly')
    assert client.get('/restock/keys').status_code in (302, 403)
    assert client.post('/restock/keys', json={'name': 'x', 'role': 'launcher'}).status_code == 403


def test_logged_out_is_sent_to_login(client, enabled):
    response = client.get('/restock/keys')
    assert response.status_code == 302 and '/auth/login' in response.headers['Location']


def test_create_key_requires_csrf_header(admin):
    assert _post(admin, '/restock/keys', {'name': 'L', 'role': 'launcher'}).status_code == 403
    assert _post(admin, '/restock/keys', {'name': 'L', 'role': 'launcher'}, 'bad').status_code == 403


def test_create_key_returns_plaintext_once_and_page_never_shows_it(admin):
    from app.models.restock import RestockKey
    token = _token(admin)
    response = _post(admin, '/restock/keys', {'name': 'Main worker', 'role': 'worker', 'account': 'ThePahlos',
                                              'external': False}, token)
    data = response.get_json()
    assert response.status_code == 200 and data['success'] is True
    plain = data['key']['plaintext']
    assert len(plain) == 64 and RestockKey.validate(plain) is not None
    page = admin.get('/restock/keys').get_data(as_text=True)
    assert 'Main worker' in page and plain not in page


def test_create_key_rejects_invalid_scope_with_400(admin):
    response = _post(admin, '/restock/keys', {'name': 'X', 'role': 'launcher', 'account': 'Acct'}, _token(admin))
    assert response.status_code == 400
    assert response.get_json() == {'success': False, 'message': 'A launcher key is not tied to an account'}


def test_revoke_marks_key_and_disconnects(admin, monkeypatch):
    from app.models.restock import RestockKey
    from app.routes.restock_ws import get_relay
    from app import db
    key, _ = RestockKey.create('Friend', 'worker', 'FriendAcct', True, 'admin')
    db.session.add(key)
    db.session.commit()
    revoked = []
    monkeypatch.setattr(get_relay(), 'revoke', revoked.append)
    token = _token(admin)
    assert _post(admin, f'/restock/keys/{key.id}/revoke', {}, token).get_json() == {'success': True}
    assert db.session.get(RestockKey, key.id).revoked_at is not None
    assert revoked == [key.id]
    assert _post(admin, '/restock/keys/9999/revoke', {}, token).status_code == 404


SETTINGS = {'targetTanks': 3000, 'targetKits': 1500, 'included': [1, 2], 'suppliers': [3],
            'overrides': {'1': {'tanks': 500, 'kits': None}}, 'meetingAetheryteId': 8,
            'stepTimeoutMinutes': 5, 'gatherTimeoutMinutes': 30}


def test_settings_import_validates_and_stores(admin):
    from app.services.restock.stores import SettingsStore
    token = _token(admin)
    assert _post(admin, '/restock/settings/import', SETTINGS, token).get_json() == {'success': True}
    assert SettingsStore().get() == SETTINGS


@pytest.mark.parametrize('bad', [
    {**SETTINGS, 'included': 'all'},
    {**SETTINGS, 'included': [1, 'x']},
    {**SETTINGS, 'suppliers': [True]},
    {**SETTINGS, 'targetTanks': -1},
    {**SETTINGS, 'targetKits': '5'},
    {k: v for k, v in SETTINGS.items() if k != 'gatherTimeoutMinutes'},
    {**SETTINGS, 'overrides': {'x': {}}},
    [1, 2],
])
def test_settings_import_rejects_invalid(admin, bad):
    from app.services.restock.stores import SettingsStore
    response = _post(admin, '/restock/settings/import', bad, _token(admin))
    assert response.status_code == 400 and response.get_json()['success'] is False
    assert SettingsStore().get() is None


def test_settings_import_requires_csrf(admin):
    assert _post(admin, '/restock/settings/import', SETTINGS).status_code == 403


def test_keys_page_hides_revoked_keys_behind_a_toggle(admin):
    from app.models.restock import RestockKey
    from app import db
    live, _ = RestockKey.create('Live client', 'worker', 'Live', False, 'admin')
    gone, _ = RestockKey.create('Gone client', 'worker', 'Gone', False, 'admin')
    db.session.add_all([live, gone])
    db.session.commit()
    gone.revoke()
    db.session.commit()
    page = admin.get('/restock/keys').get_data(as_text=True)
    row = re.search(r'<tr[^>]*data-revoked[^>]*>(?:(?!</tr>).)*Gone client', page, re.S)
    assert row is not None and 'd-none' in row.group(0)
    assert 'Show revoked (1)' in page
    assert 'Live client' in page


def test_create_key_offers_client_and_launcher_only(admin):
    page = admin.get('/restock/keys').get_data(as_text=True)
    options = re.findall(r'<option value="(\w+)">([^<]+)</option>', page)
    assert options == [('worker', 'Client'), ('launcher', 'Launcher')]


def test_keys_page_has_the_restock_page_switcher(admin):
    page = admin.get('/restock/keys').get_data(as_text=True)
    assert 'aria-label="Restock pages"' in page
    for href in ('/restock/', '/restock/settings', '/restock/schedule'):
        assert f'href="{href}"' in page
