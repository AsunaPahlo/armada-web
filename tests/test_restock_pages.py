"""Quartermaster restock: the Restock, Settings and Schedule pages and their JSON APIs."""
import re

import pytest

from restock_helpers import char

BIG = 18014398509481985  # above 2**53: a JavaScript Number would round it
SETTINGS = {'targetTanks': 1000, 'targetKits': 500, 'included': [1, BIG], 'suppliers': [5],
            'overrides': {str(BIG): {'tanks': 2000, 'kits': None}}, 'meetingAetheryteId': 8,
            'stepTimeoutMinutes': 5, 'gatherTimeoutMinutes': 30}


def _login(client, role='admin'):
    from app.models.user import User
    from app import db as _db
    username = f'tester-{role}'
    if not User.query.filter_by(username=username).first():
        u = User(username=username, role=role)
        u.set_password('testpass')
        _db.session.add(u)
        _db.session.commit()
    client.post('/auth/login', data={'username': username, 'password': 'testpass'}, follow_redirects=True)


def _token(client, page='/restock/'):
    html = client.get(page).get_data(as_text=True)
    return re.search(r'name="csrf-token" content="([0-9a-f]+)"', html).group(1)


def _post(client, url, json, token=None):
    headers = {'X-CSRF-Token': token} if token else {}
    return client.post(url, json=json, headers=headers)


@pytest.fixture
def enabled(app):
    app.config['RESTOCK_ENABLED'] = True
    return app


@pytest.fixture
def admin(client, enabled, db):
    _login(client)
    return client


@pytest.fixture
def stocked(enabled, db):
    """Settings stored; ThePahlos (1, BIG, supplier 5) and the friend's FriendAcct (7) reported."""
    from app.models.restock import RestockKey
    from app.routes.restock_ws import get_relay
    key, _ = RestockKey.create('Friend', 'worker', 'FriendAcct', True, 'admin')
    db.session.add(key)
    db.session.commit()
    relay = get_relay()
    low = {**char(1, 'Low', 'Cerberus'), 'ceruleum': 600, 'repairKits': 100}
    big = {**char(BIG, 'Big', 'Cerberus'), 'ceruleum': 2000, 'repairKits': 500}
    supplier = {**char(5, 'Supply', 'Cerberus'), 'ceruleum': 9000, 'repairKits': 4000}
    relay.accounts.put('ThePahlos', [low, big, supplier])
    relay.accounts.put('FriendAcct', [{**char(7, 'Pal', 'Phoenix'), 'ceruleum': 0, 'repairKits': 0}])
    relay.settings.put(SETTINGS, 'admin')
    return relay


PAGE_ROUTES = [('get', '/restock/'), ('get', '/restock/api/state'), ('post', '/restock/api/run'),
               ('post', '/restock/api/refresh'), ('post', '/restock/api/abort')]


@pytest.mark.parametrize('method,url', PAGE_ROUTES)
def test_restock_pages_404_when_disabled(client, app, db, method, url):
    _login(client)
    assert getattr(client, method)(url).status_code == 404


@pytest.mark.parametrize('method,url', PAGE_ROUTES)
def test_restock_pages_admin_only(client, enabled, db, method, url):
    response = getattr(client, method)(url)
    assert response.status_code in (302, 401)
    _login(client, role='readonly')
    response = getattr(client, method)(url, json={}) if method == 'post' else client.get(url)
    assert response.status_code in (302, 403)
    assert 'ThePahlos' not in response.get_data(as_text=True)


def test_state_api_contents(admin, stocked):
    from app import db
    from app.models.restock import RestockRun
    from datetime import datetime
    for i in range(22):
        RestockRun.record('run', f'manual:{i}', datetime.utcnow(), {'outcomes': [
            {'cid': BIG, 'nameWorld': 'Big@Cerberus', 'tanksBefore': 0, 'kitsBefore': 0, 'tanksAfter': 10,
             'kitsAfter': 5, 'skipReason': None}], 'stoppedReason': None})
    db.session.commit()

    data = admin.get('/restock/api/state').get_json()
    rows = {r['cid']: r for r in data['rows']}
    assert set(rows) == {'1', str(BIG), '5', '7'}  # cids are strings
    big = rows[str(BIG)]
    assert (big['included'], big['targetTanks'], big['tankLevel'], big['kitLevel']) == (True, 2000, 'good', 'good')
    assert (rows['1']['tankLevel'], rows['1']['kitLevel'], rows['1']['region']) == ('low', 'critical', 'EU')
    assert rows['5']['supplier'] is True
    assert rows['7']['external'] is True and rows['7']['included'] is False
    accounts = {a['name']: a for a in data['accounts']}
    assert accounts['FriendAcct']['external'] is True and accounts['ThePahlos']['external'] is False
    assert accounts['ThePahlos']['online'] is False
    assert data['online'] == {'distributor': False, 'launcher': False, 'workers': []}
    assert data['status'] == {'text': '', 'busy': False} and data['job'] is None
    # default selection: included, has subs, not supplier, not external -> 1 and BIG
    # the supplier has submarines: it keeps its own 1000/500 target
    assert data['supply'] == {'needTanks': 400, 'needKits': 400, 'supplierTanks': 9000, 'supplierKits': 3500,
                              'buyableTanks': 0, 'fcCredits': 0, 'keptTanks': 1000, 'keptKits': 500,
                              'retainersCounted': 0, 'suppliers': 1, 'lowBagSuppliers': 0, 'bagWarnSlots': 10}
    assert len(data['runs']) == 20 and data['runs'][0]['reason'] == 'manual:21'
    assert data['runs'][0]['outcomes'][0]['cid'] == str(BIG)


def test_state_api_counts_supplier_fc_credits_and_retainer_kits(admin, stocked, monkeypatch):
    import app.routes.restock as routes
    monkeypatch.setattr(routes, '_supplier_stock', lambda: {5: {'fcId': 'fc', 'fcCredits': 250_050,
                                                               'kitsWithRetainers': 9_000}})
    supply = admin.get('/restock/api/state').get_json()['supply']
    assert supply['buyableTanks'] == 2500 and supply['fcCredits'] == 250_050
    assert supply['supplierKits'] == 9_000 - 500 and supply['retainersCounted'] == 1


def test_state_api_survives_supplier_stock_failure(admin, stocked, monkeypatch):
    import app.routes.restock as routes
    import app.services.restock.selection as selection
    monkeypatch.setattr(selection, 'supplier_stock', lambda fm: 1 / 0)
    assert routes._supplier_stock() == {}
    assert admin.get('/restock/api/state').status_code == 200


def test_state_api_without_settings(admin, db):
    data = admin.get('/restock/api/state').get_json()
    assert data['rows'] == [] and data['settings_stored'] is False


def test_run_api_passes_selection_and_external_ticks(admin, stocked, monkeypatch):
    from app.routes.restock_ws import get_runner
    calls = []

    def start(cids, reason, include_external=frozenset(), unattended=False):
        calls.append((cids, reason, include_external, unattended))
        return True, 'Run started'

    monkeypatch.setattr(get_runner(), 'start', start)
    token = _token(admin)
    response = _post(admin, '/restock/api/run', {'cids': ['1', str(BIG), '7'], 'include_external': ['FriendAcct']},
                     token)
    assert response.get_json() == {'success': True, 'message': 'Run started'}
    assert calls == [({1, BIG, 7}, 'manual:tester-admin', {'FriendAcct'}, True)]

    monkeypatch.setattr(get_runner(), 'start', lambda *a, **k: (False, 'A run or refresh is already in progress'))
    response = _post(admin, '/restock/api/run', {'cids': ['1']}, token)
    assert response.status_code == 409
    assert response.get_json() == {'success': False, 'message': 'A run or refresh is already in progress'}


@pytest.mark.parametrize('body', [{}, {'cids': []}, {'cids': [1.5]}, {'cids': ['x']}, {'cids': ['1'],
                                  'include_external': 'FriendAcct'}, [1]])
def test_run_api_rejects_invalid_selection(admin, stocked, body):
    response = _post(admin, '/restock/api/run', body, _token(admin))
    assert response.status_code == 400 and response.get_json()['success'] is False


def test_run_api_requires_csrf(admin, stocked, monkeypatch):
    from app.routes.restock_ws import get_runner
    calls = []
    monkeypatch.setattr(get_runner(), 'start', lambda *a, **k: calls.append(a) or (True, ''))
    for url in ('/restock/api/run', '/restock/api/refresh', '/restock/api/abort'):
        assert _post(admin, url, {'cids': ['1']}).status_code == 403
        assert _post(admin, url, {'cids': ['1']}, 'bad').status_code == 403
    assert calls == []


def test_refresh_api_starts_refresh_or_reports_why_not(admin, stocked, monkeypatch):
    from app.routes.restock_ws import get_relay
    token = _token(admin)
    response = _post(admin, '/restock/api/refresh', {}, token)
    assert response.status_code == 409
    assert response.get_json()['message'] == 'The distributor is not connected'
    calls = []
    monkeypatch.setattr(get_relay(), 'begin_refresh', lambda accounts, reason: calls.append((accounts, reason)))
    assert _post(admin, '/restock/api/refresh', {'accounts': ['ThePahlos']}, token).get_json()['success'] is True
    assert _post(admin, '/restock/api/refresh', {}, token).get_json()['success'] is True
    assert calls == [(['ThePahlos'], 'manual:tester-admin'), (None, 'manual:tester-admin')]


def test_abort_api_aborts_job_and_runner(admin, stocked, monkeypatch):
    from app.routes.restock_ws import get_relay, get_runner
    relay, runner = get_relay(), get_runner()
    token = _token(admin)
    assert _post(admin, '/restock/api/abort', {}, token).status_code == 409  # nothing to abort
    relay_aborts, runner_aborts = [], []
    monkeypatch.setattr(relay, 'abort', lambda reason: relay_aborts.append(reason) or True)
    monkeypatch.setattr(runner, 'abort', lambda reason='manual': runner_aborts.append(reason) or True)
    monkeypatch.setattr(relay, 'job', object())
    monkeypatch.setattr(runner, 'busy', True)
    assert _post(admin, '/restock/api/abort', {}, token).get_json()['success'] is True
    assert relay_aborts == ['web:tester-admin'] and runner_aborts == ['web:tester-admin']


def test_restock_page_renders_with_script(admin, stocked):
    page = admin.get('/restock/').get_data(as_text=True)
    assert 'js/restock.js' in page and 'restock-table' in page


@pytest.mark.parametrize('url', ['/restock/', '/restock/settings'])
def test_pages_offer_hide_characters_without_submarines(admin, stocked, url):
    page = admin.get(url).get_data(as_text=True)
    assert 'id="filter-nosubs"' in page and 'Hide characters without submarines' in page


def test_nav_entry_only_for_admin_when_enabled(client, app, db):
    _login(client)
    page = client.get('/', follow_redirects=True).get_data(as_text=True)
    assert 'href="/restock/"' not in page and 'restock.js' not in page
    app.config['RESTOCK_ENABLED'] = True
    page = client.get('/', follow_redirects=True).get_data(as_text=True)
    assert 'href="/restock/"' in page
    client.get('/auth/logout')
    _login(client, role='readonly')
    page = client.get('/', follow_redirects=True).get_data(as_text=True)
    assert '/restock/' not in page


# --- Settings and Schedule pages (Task 6) ---

PAGE_SETTINGS = {'targetTanks': 2500, 'targetKits': 1200, 'included': ['1', str(BIG)], 'suppliers': ['5'],
                 'overrides': {str(BIG): {'tanks': None, 'kits': 700}}, 'meetingAetheryteId': 2,
                 'stepTimeoutMinutes': 6, 'gatherTimeoutMinutes': 25}


def test_settings_api_round_trip_and_push(admin, stocked, monkeypatch):
    """Review Focus 4: a web edit is stored (64-bit cids intact) and pushed to the connected distributor."""
    from app.models.restock import RestockKey
    from app.services.restock.settings import UPKEEP_DEFAULTS
    from app.services.restock.stores import SettingsStore
    from app import db
    relay = stocked
    stocked.settings.put({**SETTINGS, 'distributorCid': BIG, 'distributorName': 'Big@Cerberus'}, 'admin')
    key, plain = RestockKey.create('Distributor', 'distributor', 'ThePahlos', False, 'admin')
    db.session.add(key)
    db.session.commit()
    sent = []
    monkeypatch.setattr(relay, '_emit', lambda sid, event, payload: sent.append((sid, event, payload)))
    monkeypatch.setattr(relay, '_disconnect', lambda sid: None)
    relay.on_connect('d1', '10.0.0.1')
    relay.on_auth('d1', {'key': plain})
    sent.clear()

    response = _post(admin, '/restock/api/settings', {**PAGE_SETTINGS, 'junk': 1}, _token(admin, '/restock/settings'))
    assert response.get_json() == {'success': True, 'pushed': True}
    expected = {**PAGE_SETTINGS, 'included': [1, BIG], 'suppliers': [5], 'distributorCid': BIG,
                'distributorName': 'Big@Cerberus'}
    assert SettingsStore().get() == expected
    pushed = [p['body'] for s, e, p in sent if s == 'd1' and e == 'msg' and p['body'].get('type') == 'settings']
    assert pushed == [{'type': 'settings', 'settings': expected}]

    data = admin.get('/restock/api/settings').get_json()
    assert data['stored'] is True
    # With the regional fields filled in: the stored distributor is the only one, today's travel table.
    # (and the upkeep defaults: the stored document is the old shape, from before upkeep existed)
    assert data['settings'] == {**PAGE_SETTINGS, **UPKEEP_DEFAULTS, 'distributorCid': str(BIG), 'distributorName': 'Big@Cerberus',
                                'distributors': [{'cid': str(BIG), 'name': 'Big@Cerberus', 'account': 'ThePahlos'}],
                                'travel': {'NA': ['OCE'], 'EU': ['OCE'], 'JP': ['OCE'], 'OCE': []},
                                'meetingWorlds': {'NA': None, 'EU': None, 'OCE': None, 'JP': None}}
    assert {r['cid'] for r in data['rows']} == {'1', str(BIG), '5', '7'}
    assert data['distributorAccounts'] == ['ThePahlos']
    assert 'Ravana' in data['worlds']['OCE'] and 'Moogle' in data['worlds']['EU']


def test_save_settings_regional_round_trip(admin, stocked):
    from app.services.restock.stores import SettingsStore
    page = {**PAGE_SETTINGS,
            'distributors': [{'cid': str(BIG), 'name': 'Big@Cerberus', 'account': 'ThePahlos'},
                             {'cid': '9', 'name': 'Na@Gilgamesh', 'account': 'Other'}],
            'travel': {'NA': ['OCE', 'EU'], 'EU': ['OCE', 'NA'], 'JP': ['OCE'], 'OCE': []},
            'meetingWorlds': {'NA': None, 'EU': None, 'OCE': 'Ravana', 'JP': None}}
    response = _post(admin, '/restock/api/settings', page, _token(admin, '/restock/settings'))
    assert response.get_json()['success'] is True
    stored = SettingsStore().get()
    assert stored['distributors'][0] == {'cid': BIG, 'name': 'Big@Cerberus', 'account': 'ThePahlos'}
    assert stored['travel']['NA'] == ['OCE', 'EU'] and stored['meetingWorlds']['OCE'] == 'Ravana'
    data = admin.get('/restock/api/settings').get_json()
    assert [d['cid'] for d in data['settings']['distributors']] == [str(BIG), '9']


def test_save_settings_removing_legacy_distributor_sticks(admin, stocked):
    from app.services.restock.stores import SettingsStore
    stocked.settings.put({**SETTINGS, 'distributorCid': BIG, 'distributorName': 'Big@Cerberus'}, 'admin')
    response = _post(admin, '/restock/api/settings', {**PAGE_SETTINGS, 'distributors': []},
                     _token(admin, '/restock/settings'))
    assert response.get_json()['success'] is True
    assert 'distributorCid' not in SettingsStore().get()
    assert admin.get('/restock/api/settings').get_json()['settings']['distributors'] == []


@pytest.mark.parametrize('bad', [
    {'meetingWorlds': {'OCE': 'Moogle'}},
    {'travel': {'MARS': []}},
    {'distributors': [{'cid': 9, 'name': 'A@B', 'account': 'x'}]},   # cids must be strings
    {'distributors': [{'cid': '9', 'name': 'A', 'account': 'x'}]},   # "Name@World"
])
def test_save_rejects_bad_regional_settings(admin, stocked, bad):
    response = _post(admin, '/restock/api/settings', {**PAGE_SETTINGS, **bad}, _token(admin, '/restock/settings'))
    assert response.status_code == 400


@pytest.mark.parametrize('bad', [
    {**PAGE_SETTINGS, 'included': [1]},          # numbers lose precision: cids must be strings
    {**PAGE_SETTINGS, 'included': ['x']},
    {**PAGE_SETTINGS, 'suppliers': 'all'},
    {**PAGE_SETTINGS, 'targetTanks': -1},
    {**PAGE_SETTINGS, 'overrides': {'1': {'tanks': 'many'}}},
    {k: v for k, v in PAGE_SETTINGS.items() if k != 'stepTimeoutMinutes'},
    {**PAGE_SETTINGS, 'meetingAetheryteId': 0},
    [1],
])
def test_settings_api_rejects_invalid(admin, stocked, monkeypatch, bad):
    from app.services.restock.stores import SettingsStore
    pushes = []
    monkeypatch.setattr(stocked, 'push_settings', lambda: pushes.append(1))
    response = _post(admin, '/restock/api/settings', bad, _token(admin))
    assert response.status_code == 400 and response.get_json()['success'] is False
    assert SettingsStore().get() == SETTINGS and pushes == []


def test_settings_api_requires_csrf(admin, stocked):
    assert _post(admin, '/restock/api/settings', PAGE_SETTINGS).status_code == 403


class FakeScheduler:
    def __init__(self):
        self.syncs = 0

    def sync(self):
        self.syncs += 1

    def next_fire_times(self):
        from datetime import datetime, timezone
        from app.models.restock import RestockScheduleEntry
        return {e.id: datetime(2026, 12, 1, 3, 30, tzinfo=timezone.utc) if e.enabled else None
                for e in RestockScheduleEntry.query.all()}


def test_schedule_api_crud_syncs_scheduler(admin, enabled):
    from app import db
    from app.models.restock import RestockScheduleEntry
    fake = FakeScheduler()
    enabled.extensions['restock_scheduler'] = fake
    token = _token(admin, '/restock/schedule')

    created = _post(admin, '/restock/api/schedule', {'name': 'Nightly', 'days': [0, 2], 'time': '03:30',
                                                     'mode': 'included'}, token).get_json()
    assert created['success'] is True and fake.syncs == 1
    entry_id = created['entry']['id']

    updated = _post(admin, '/restock/api/schedule', {'id': entry_id, 'name': 'Forecast', 'days': [4],
                                                     'time': '22:00', 'mode': 'forecast', 'forecast_days': 2,
                                                     'enabled': False}, token).get_json()
    assert updated['success'] is True and fake.syncs == 2
    entry = RestockScheduleEntry.query.one()
    assert (entry.name, entry.days, entry.time, entry.mode, entry.forecast_days, entry.enabled) == \
        ('Forecast', [4], '22:00', 'forecast', 2, False)

    listing = admin.get('/restock/api/schedule').get_json()
    assert listing['entries'] == [{**entry.to_dict(), 'next_fire': None, 'next_fire_host': None}]
    entry.enabled = True
    db.session.commit()
    listed = admin.get('/restock/api/schedule').get_json()['entries'][0]
    assert listed['next_fire'] == '2026-12-01T03:30:00+00:00'
    from datetime import datetime, timezone
    host = datetime(2026, 12, 1, 3, 30, tzinfo=timezone.utc).astimezone()  # the Armada host's local time
    assert listed['next_fire_host'] == host.strftime('%a %d %b %H:%M')

    bad = _post(admin, '/restock/api/schedule', {'name': 'X', 'days': [], 'time': '03:30', 'mode': 'included'}, token)
    assert bad.status_code == 400 and fake.syncs == 2
    assert _post(admin, '/restock/api/schedule', {'id': 999, 'name': 'X', 'days': [1], 'time': '03:30',
                                                  'mode': 'included'}, token).status_code == 404

    assert _post(admin, f'/restock/api/schedule/{entry_id}/delete', {}, token).get_json() == {'success': True}
    assert RestockScheduleEntry.query.count() == 0 and fake.syncs == 3
    assert _post(admin, f'/restock/api/schedule/{entry_id}/delete', {}, token).status_code == 404
    assert _post(admin, '/restock/api/schedule', {'name': 'N', 'days': [1], 'time': '03:30', 'mode': 'included'}
                 ).status_code == 403


def test_schedule_api_works_without_scheduler(admin, enabled):
    enabled.extensions.pop('restock_scheduler', None)
    token = _token(admin, '/restock/schedule')
    response = _post(admin, '/restock/api/schedule', {'name': 'N', 'days': [1], 'time': '03:30', 'mode': 'included'},
                     token)
    assert response.get_json()['success'] is True
    assert admin.get('/restock/api/schedule').get_json()['entries'][0]['next_fire'] is None


SETTINGS_ROUTES = [('get', '/restock/settings'), ('get', '/restock/api/settings'), ('post', '/restock/api/settings'),
                   ('get', '/restock/schedule'), ('get', '/restock/api/schedule'), ('post', '/restock/api/schedule'),
                   ('post', '/restock/api/schedule/1/delete')]


@pytest.mark.parametrize('method,url', SETTINGS_ROUTES)
def test_settings_and_schedule_pages_admin_only(client, app, db, method, url):
    _login(client)
    assert getattr(client, method)(url).status_code == 404  # feature off
    app.config['RESTOCK_ENABLED'] = True
    client.get('/auth/logout')
    assert getattr(client, method)(url).status_code in (302, 401)
    _login(client, role='readonly')
    response = getattr(client, method)(url, json={}) if method == 'post' else client.get(url)
    assert response.status_code in (302, 403)


def test_settings_and_schedule_pages_render(admin, stocked):
    settings = admin.get('/restock/settings').get_data(as_text=True)
    assert 'js/restock_settings.js' in settings and 'Limsa Lominsa' in settings
    schedule = admin.get('/restock/schedule').get_data(as_text=True)
    assert 'js/restock_settings.js' in schedule and 'schedule-form' in schedule


def test_state_api_shows_restock_days_per_character_and_soonest_per_account(admin, stocked, monkeypatch):
    import app.routes.restock as routes
    monkeypatch.setattr(routes, '_fc_restock', lambda: {1: {'days': 9.5, 'limiting': 'Repair Kits'},
                                                        BIG: {'days': 3.2, 'limiting': 'Ceruleum'},
                                                        5: {'days': None, 'limiting': None}})
    data = admin.get('/restock/api/state').get_json()
    rows = {r['cid']: r for r in data['rows']}
    assert (rows[str(BIG)]['restockDays'], rows[str(BIG)]['restockLimit']) == (3.2, 'Ceruleum')
    assert rows['5']['restockDays'] is None and rows['7']['restockDays'] is None
    accounts = {a['name']: a for a in data['accounts']}
    assert accounts['ThePahlos']['restockDays'] == 3.2
    assert accounts['FriendAcct']['restockDays'] is None


def test_state_api_survives_fc_restock_failure(admin, stocked, monkeypatch):
    import app.routes.restock as routes
    import app.services.restock.selection as selection
    monkeypatch.setattr(selection, 'fc_restock_by_cid', lambda fm: 1 / 0)
    assert routes._fc_restock() == {}
    assert admin.get('/restock/api/state').status_code == 200
