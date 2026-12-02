"""Quartermaster restock: the supplier upkeep job (relay sections, history, runner and route)."""
import re

import pytest

from restock_helpers import io, clock, relay, keys, connect, msg, char  # noqa: F401  (fixtures)

EU_DIST = {'cid': 70, 'name': 'Eu Dist@Moogle', 'account': 'Main'}
NA_DIST = {'cid': 80, 'name': 'Na Dist@Gilgamesh', 'account': 'Main2'}
# Stored before upkeep existed: no upkeep keys (start_upkeep carries them with the defaults).
SETTINGS = {'targetTanks': 3000, 'targetKits': 1500, 'overrides': {}, 'included': [], 'suppliers': [5, 6, 7, 8],
            'meetingAetheryteId': 8, 'stepTimeoutMinutes': 5, 'gatherTimeoutMinutes': 30,
            'distributors': [EU_DIST, NA_DIST]}
OWN = 'own account: no other distributor'


def upkeep(cid, name, note=None, bought=100):
    return {'cid': cid, 'nameWorld': name, 'bought': bought, 'entrusted': bought, 'withdrawn': 0, 'bagTanks': 999,
            'retainerTanks': 5000, 'creditsLeft': 1234, 'note': note}


@pytest.fixture
def stored(relay, io, keys):
    """
    Suppliers 5 (ThePahlos), 6 (Main: the first distributor's own account), 7 (FriendAcct: external) and 8 (Other).
    """
    relay.settings.put(SETTINGS, 'admin')
    relay.accounts.put('ThePahlos', [char(5, 'Five', 'Moogle')])
    relay.accounts.put('Main', [char(6, 'Six', 'Moogle'), char(70, 'Eu Dist', 'Moogle')])
    relay.accounts.put('FriendAcct', [char(7, 'Seven', 'Phoenix')])
    relay.accounts.put('Other', [char(8, 'Eight', 'Gilgamesh')])
    relay.accounts.put('Main2', [char(80, 'Na Dist', 'Gilgamesh')])
    return relay


def starts(io, sid):
    return io.bodies(sid, 'start_upkeep')


def report(relay, sid, outcomes, stopped=None, id='r1'):
    msg(relay, sid, 'armada', {'type': 'run_report', 'kind': 'upkeep',
                               'report': {'outcomes': outcomes, 'stoppedReason': stopped}}, id=id)


def test_begin_upkeep_sends_start_upkeep_with_non_own_suppliers(stored, io, keys):
    connect(stored, 'd1', keys['dist'])
    io.clear()
    job = stored.begin_upkeep('manual:admin')
    assert job.kind == 'upkeep' and stored.job is job
    [start] = starts(io, 'd1')
    assert start['cids'] == [5, 8]
    assert start['reason'] == 'manual:admin'
    assert start['section'] == {'index': 0, 'count': 2, 'last': False, 'nextOnSameClient': False}
    # Stored settings lack the upkeep keys: the plugin gets them with the defaults.
    assert start['settings']['upkeepRetainerTanks'] == 0 and start['settings']['upkeepOverrides'] == {}
    assert start['settings']['upkeepTimeoutMinutes'] == 45 and start['settings']['targetTanks'] == 3000
    assert io.bodies('d1', 'start_run') == []
    assert stored.progress['kind'] == 'upkeep' and len(stored.progress['sections']) == 2


def test_begin_upkeep_excludes_external_suppliers(stored, io, keys):
    connect(stored, 'd1', keys['dist'])
    connect(stored, 'd2', keys['dist2'])
    job = stored.begin_upkeep('manual:admin')
    assert 7 not in starts(io, 'd1')[0]['cids']
    assert 'FriendAcct' not in job.suppliers
    report(stored, 'd1', [upkeep(5, 'Five@Moogle'), upkeep(8, 'Eight@Gilgamesh')])
    assert starts(io, 'd2')[0]['cids'] == [6]
    report(stored, 'd2', [upkeep(6, 'Six@Moogle')], id='r2')
    assert sorted(o['cid'] for o in stored.last_report['report']['outcomes']) == [5, 6, 8]


def test_begin_upkeep_rejected_without_suppliers_or_distributor(stored, io, keys):
    from app.services.restock.relay import JobRejected
    connect(stored, 'd1', keys['dist'])
    stored.settings.put({**SETTINGS, 'suppliers': [7]}, 'admin')  # only the external one
    with pytest.raises(JobRejected):
        stored.begin_upkeep('manual:admin')
    stored.settings.put({**SETTINGS, 'distributors': []}, 'admin')
    from app.models.restock import RestockKey
    for key in RestockKey.query.filter_by(role='distributor').all():
        key.revoke()
    stored.on_disconnect('d1')
    with pytest.raises(JobRejected):
        stored.begin_upkeep('manual:admin')
    assert stored.job is None


def test_own_account_suppliers_go_to_second_distributor(stored, io, keys):
    connect(stored, 'd1', keys['dist'])
    connect(stored, 'd2', keys['dist2'])
    io.clear()
    stored.begin_upkeep('manual:admin')
    assert starts(io, 'd2') == []
    msg(stored, 'd1', 'armada', {'type': 'upkeep_outcome', 'outcome': upkeep(5, 'Five@Moogle')}, id='o1')
    report(stored, 'd1', [upkeep(5, 'Five@Moogle')])  # 8 never reported: not reached
    [second] = starts(io, 'd2')
    assert second['cids'] == [6]
    assert second['section'] == {'index': 1, 'count': 2, 'last': True, 'nextOnSameClient': False}
    assert stored.job is not None
    report(stored, 'd2', [upkeep(6, 'Six@Moogle')], id='r2')
    assert stored.job is None
    combined = stored.last_report
    assert combined['kind'] == 'upkeep'
    assert {o['cid']: o['note'] for o in combined['report']['outcomes']} == {5: None, 8: 'not reached', 6: None}
    assert [s['distributor'] for s in combined['report']['sections']] == ['Eu Dist@Moogle', 'Na Dist@Gilgamesh']
    assert 'suppliersGave' not in combined['report']


def test_own_account_suppliers_without_other_distributor_get_armada_outcome(stored, io, keys):
    stored.settings.put({**SETTINGS, 'distributors': [EU_DIST]}, 'admin')
    connect(stored, 'd1', keys['dist'])
    io.clear()
    stored.begin_upkeep('manual:admin')
    [start] = starts(io, 'd1')
    assert start['cids'] == [5, 8]
    assert start['section'] == {'index': 0, 'count': 1, 'last': True, 'nextOnSameClient': False}
    assert stored.progress['outcomes'][6]['note'] == OWN
    report(stored, 'd1', [upkeep(5, 'Five@Moogle'), upkeep(8, 'Eight@Gilgamesh', note='no credits')])
    assert stored.job is None
    outcomes = {o['cid']: o for o in stored.last_report['report']['outcomes']}
    assert outcomes[6]['note'] == OWN and outcomes[6]['bought'] == 0 and outcomes[6]['nameWorld'] == 'Six@Moogle'
    assert outcomes[6]['creditsLeft'] is None  # the credit shop was never opened: unknown, not 0
    assert outcomes[8]['note'] == 'no credits'


def test_upkeep_with_only_own_account_suppliers_finishes_at_once(stored, io, keys):
    stored.settings.put({**SETTINGS, 'distributors': [EU_DIST], 'suppliers': [6]}, 'admin')
    connect(stored, 'd1', keys['dist'])
    io.clear()
    stored.begin_upkeep('manual:admin')
    assert starts(io, 'd1') == []
    assert stored.job is None
    assert [(o['cid'], o['note']) for o in stored.last_report['report']['outcomes']] == [(6, OWN)]


def test_upkeep_outcome_and_report_end_job_and_store_history(stored, io, keys, db):
    from app.models.restock import RestockRun
    from app.routes.restock_ws import RunHistory
    notes = []
    stored.on_job_end(RunHistory(lambda message, severity='info': notes.append((message, severity))))
    stored.settings.put({**SETTINGS, 'distributors': [EU_DIST], 'suppliers': [5, 8]}, 'admin')
    connect(stored, 'd1', keys['dist'])
    stored.begin_upkeep('schedule:nightly')
    msg(stored, 'd1', 'armada', {'type': 'upkeep_outcome', 'outcome': upkeep(5, 'Five@Moogle')}, id='o1')
    assert stored.progress['outcomes'][5]['bought'] == 100
    for bad in ({**upkeep(8, 'x'), 'bought': -1}, {**upkeep(8, 'x'), 'note': 3}, {**upkeep(8, 'x'), 'cid': 'x'}):
        msg(stored, 'd1', 'armada', {'type': 'upkeep_outcome', 'outcome': bad}, id='o2')
    assert 8 not in stored.progress['outcomes']
    # A run's outcome shape is not an upkeep outcome
    msg(stored, 'd1', 'armada', {'type': 'run_outcome', 'outcome': {
        'cid': 8, 'nameWorld': 'x', 'tanksBefore': 0, 'kitsBefore': 0, 'tanksAfter': 0, 'kitsAfter': 0,
        'skipReason': None}}, id='o3')
    assert 8 not in stored.progress['outcomes']
    report(stored, 'd1', [upkeep(5, 'Five@Moogle'), upkeep(8, 'Eight@Gilgamesh', note='retainers full')])
    assert stored.job is None and stored.progress['ended'] is True
    [run] = RestockRun.query.all()
    assert (run.kind, run.reason, run.characters) == ('upkeep', 'schedule:nightly', 2)
    stored_report = run.to_dict(include_report=True)['report']
    assert [o['cid'] for o in stored_report['outcomes']] == [5, 8]
    assert stored_report['outcomes'][1]['note'] == 'retainers full'
    assert notes == [('Supplier upkeep finished: 1 done, 1 with notes', 'info')]


def test_upkeep_unknown_credits_left_round_trips_as_none(stored, io, keys, db):
    from app.models.restock import RestockRun
    from app.routes.restock_ws import RunHistory
    stored.on_job_end(RunHistory(lambda message, severity='info': None))
    stored.settings.put({**SETTINGS, 'distributors': [EU_DIST], 'suppliers': [5, 8]}, 'admin')
    connect(stored, 'd1', keys['dist'])
    stored.begin_upkeep('manual:admin')
    unknown = {**upkeep(5, 'Five@Moogle', note='needs AllaganTools', bought=0), 'creditsLeft': None}
    msg(stored, 'd1', 'armada', {'type': 'upkeep_outcome', 'outcome': unknown}, id='o1')
    assert stored.progress['outcomes'][5]['creditsLeft'] is None
    for bad in ({**upkeep(8, 'x'), 'creditsLeft': -1}, {**upkeep(8, 'x'), 'creditsLeft': 'x'},
                {k: v for k, v in upkeep(8, 'x').items() if k != 'creditsLeft'}):
        msg(stored, 'd1', 'armada', {'type': 'upkeep_outcome', 'outcome': bad}, id='o2')
    assert 8 not in stored.progress['outcomes']
    report(stored, 'd1', [unknown, upkeep(8, 'Eight@Gilgamesh')])
    assert stored.job is None
    [run] = RestockRun.query.all()
    outcomes = {o['cid']: o for o in run.to_dict(include_report=True)['report']['outcomes']}
    assert outcomes[5]['creditsLeft'] is None and outcomes[8]['creditsLeft'] == 1234


def test_upkeep_refused_while_job_running_and_in_maintenance(stored, io, keys):
    from app.services.restock.runner import RestockRunner
    notes = []
    runner = RestockRunner(stored, sleep=lambda s: None, spawn=lambda fn: fn(),
                           notify=lambda m, s='info': notes.append(m))
    connect(stored, 'd1', keys['dist'])
    connect(stored, 'l1', keys['launcher'])
    stored.accounts.put('ThePahlos', [char(5, 'Five', 'Moogle'), char(1)])
    stored.begin_run({1}, 'manual:admin')
    ok, message = runner.start_upkeep('manual:admin', unattended=True)
    assert ok is False and message == 'A run or refresh is already in progress'
    assert stored.job.kind == 'run'
    msg(stored, 'd1', 'armada', {'type': 'run_report', 'kind': 'run', 'report': {'outcomes': []}})
    assert stored.job is None

    msg(stored, 'l1', 'armada', {'type': 'harbormaster_status', 'paused': False, 'accounts': [],
                                 'maintenance': {'state': 'down', 'at': '2026-12-01T08:00', 'text': 'x'}})
    ok, message = runner.start_upkeep('schedule:nightly', unattended=True)
    assert ok is False and message == 'Harbormaster is in game maintenance'
    assert stored.job is None and notes == []


def test_upkeep_runner_starts_directly_when_distributor_connected(stored, io, keys):
    from app.services.restock.runner import RestockRunner
    runner = RestockRunner(stored, sleep=lambda s: None, spawn=lambda fn: fn(), notify=lambda m, s='info': None)
    connect(stored, 'd1', keys['dist'])
    ok, message = runner.start_upkeep('manual:admin')
    assert ok, message
    assert stored.job.kind == 'upkeep' and starts(io, 'd1')


def test_character_free_slots_optional(relay, io, keys):
    connect(relay, 'w1', keys['worker'])
    with_slots = {**char(1, 'One'), 'freeSlots': 12}
    without = char(2, 'Two')
    msg(relay, 'w1', 'armada', {'type': 'chars', 'characters': [with_slots, without]})
    assert relay.accounts.all()['ThePahlos'] == [with_slots, without]
    msg(relay, 'w1', 'armada', {'type': 'chars', 'characters': [{**without, 'freeSlots': None}]})
    assert relay.accounts.all()['ThePahlos'] == [{**without, 'freeSlots': None}]
    for bad in (-1, 141, '3', True, 2.5):
        msg(relay, 'w1', 'armada', {'type': 'chars', 'characters': [{**without, 'freeSlots': bad}]})
    assert relay.accounts.all()['ThePahlos'] == [{**without, 'freeSlots': None}]


def _unattended_runner(stored, io, keys, clock):
    """A runner whose sleep advances the clock and plays the launcher: `status` says not running, and `launch`
    connects the launched account's client (d1 for Main)."""
    from app.services.restock.runner import RestockRunner
    answered = set()

    def sleep(seconds):
        clock.t += seconds
        for p in io.events('l1', 'msg'):
            kind = p['body'].get('kind')
            if p['id'] in answered or kind not in ('status', 'launch', 'close'):
                continue
            answered.add(p['id'])
            reply = {'ok': True, 'running': False} if kind == 'status' else {'ok': True}
            msg(stored, 'l1', 'armada', {'type': 'launcher_reply', **reply}, id=p['id'])
            if kind == 'launch' and p['body'].get('nickname') == 'Main':
                connect(stored, 'd1', keys['dist'])
    notes = []
    runner = RestockRunner(stored, sleep=sleep, clock=clock, spawn=lambda fn: fn(),
                           notify=lambda m, s='info': notes.append(m))
    connect(stored, 'l1', keys['launcher'])
    io.clear()
    return runner, notes


def test_upkeep_unattended_launches_the_first_section_client(stored, io, keys, clock):
    stored.settings.put({**SETTINGS, 'distributors': [EU_DIST]}, 'admin')
    runner, notes = _unattended_runner(stored, io, keys, clock)
    ok, message = runner.start_upkeep('schedule:nightly', unattended=True)
    assert ok, message
    assert [b.get('nickname') for b in io.bodies('l1', 'launcher') if b.get('kind') == 'launch'] == ['Main']
    assert stored.job is not None and stored.job.kind == 'upkeep'
    assert starts(io, 'd1')[0]['cids'] == [5, 8]
    report(stored, 'd1', [upkeep(5, 'Five@Moogle'), upkeep(8, 'Eight@Gilgamesh')])
    assert stored.job is None
    assert [b.get('nickname') for b in io.bodies('l1', 'launcher') if b.get('kind') == 'close'] == ['Main']
    assert notes == []


def test_upkeep_unattended_with_nothing_to_launch_finishes_without_a_launch(stored, io, keys, clock):
    stored.settings.put({**SETTINGS, 'distributors': [EU_DIST], 'suppliers': [6]}, 'admin')
    runner, notes = _unattended_runner(stored, io, keys, clock)
    ok, message = runner.start_upkeep('schedule:nightly', unattended=True)
    assert ok, message
    assert [b.get('kind') for b in io.bodies('l1', 'launcher') if b.get('kind') in ('launch', 'status')] == []
    assert stored.job is None and stored.last_report['report']['outcomes'][0]['note'] == OWN


# --- the route ---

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


def _token(client):
    html = client.get('/restock/').get_data(as_text=True)
    return re.search(r'name="csrf-token" content="([0-9a-f]+)"', html).group(1)


def test_upkeep_route_admin_only(client, app, db, monkeypatch):
    _login(client)
    assert client.post('/restock/api/upkeep', json={}).status_code == 404  # hidden unless enabled
    app.config['RESTOCK_ENABLED'] = True

    from app.routes.restock_ws import get_runner
    runner = get_runner()
    calls = []

    def start_upkeep(reason, unattended=False):
        calls.append((reason, unattended))
        return True, 'Upkeep started'

    monkeypatch.setattr(runner, 'start_upkeep', start_upkeep)

    anonymous = app.test_client()
    assert anonymous.post('/restock/api/upkeep', json={}).status_code in (302, 401, 403)
    readonly = app.test_client()
    _login(readonly, role='readonly')
    assert readonly.post('/restock/api/upkeep', json={}).status_code in (302, 403)

    admin = app.test_client()
    _login(admin)
    assert admin.post('/restock/api/upkeep', json={}).status_code == 403  # no CSRF token
    assert admin.post('/restock/api/upkeep', json={}, headers={'X-CSRF-Token': 'bad'}).status_code == 403
    assert calls == []
    token = _token(admin)
    response = admin.post('/restock/api/upkeep', json={}, headers={'X-CSRF-Token': token})
    assert response.status_code == 200
    assert response.get_json() == {'success': True, 'message': 'Upkeep started'}
    assert calls == [('manual:tester-admin', True)]

    monkeypatch.setattr(runner, 'start_upkeep', lambda *a, **k: (False, 'Harbormaster is in game maintenance'))
    response = admin.post('/restock/api/upkeep', json={}, headers={'X-CSRF-Token': token})
    assert response.status_code == 409
    assert response.get_json() == {'success': False, 'message': 'Harbormaster is in game maintenance'}
