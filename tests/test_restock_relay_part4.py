"""Quartermaster restock relay, part 4: settings push, distributor character, hooks, run history and alerts."""
import pytest

from restock_helpers import io, clock, relay, keys, connect, msg, char  # noqa: F401  (fixtures)

SETTINGS = {'targetTanks': 1000, 'targetKits': 500, 'overrides': {}, 'included': [1, 2], 'suppliers': [5],
            'meetingAetheryteId': 8, 'stepTimeoutMinutes': 5, 'gatherTimeoutMinutes': 30}


@pytest.fixture
def stored(relay):
    relay.accounts.put('ThePahlos', [char(1), char(2), char(5)])
    relay.settings.put(SETTINGS, 'admin')
    return relay


def test_settings_sent_to_distributor_after_snapshot(stored, io, keys):
    connect(stored, 'd1', keys['dist'])
    kinds = [b['type'] for b in io.bodies('d1')]
    # The distributor's client is also its account's worker: it is told whether a distributor is online.
    assert kinds == ['accounts_snapshot', 'settings', 'distributor_presence']
    assert io.bodies('d1', 'settings') == [{'type': 'settings', 'settings': SETTINGS}]


def test_push_settings_without_distributor_or_settings_sends_nothing(relay, io, keys):
    relay.push_settings()
    connect(relay, 'd1', keys['dist'])
    assert io.bodies('d1', 'settings') == []


def test_distributor_character_stored_and_pushed(stored, io, keys):
    connect(stored, 'd1', keys['dist'])
    io.clear()
    msg(stored, 'd1', 'armada', {'type': 'distributor_character', 'cid': 77, 'name': 'Dist Ributor',
                                 'world': 'Alpha'})
    expected = {**SETTINGS, 'distributorCid': 77, 'distributorName': 'Dist Ributor@Alpha',
                'distributors': [{'cid': 77, 'name': 'Dist Ributor@Alpha', 'account': 'Main'}]}
    assert stored.settings.get() == expected
    assert io.bodies('d1', 'settings') == [{'type': 'settings', 'settings': expected}]


@pytest.mark.parametrize('body', [
    {'cid': -1, 'name': 'A', 'world': 'B'},
    {'cid': 'x', 'name': 'A', 'world': 'B'},
    {'cid': 1, 'name': '', 'world': 'B'},
    {'cid': 1, 'name': 'A'},
])
def test_invalid_distributor_character_is_dropped(stored, io, keys, body):
    connect(stored, 'd1', keys['dist'])
    io.clear()
    msg(stored, 'd1', 'armada', {'type': 'distributor_character', **body})
    assert stored.settings.get() == SETTINGS
    assert io.bodies('d1') == []


def test_distributor_character_without_settings_is_dropped(relay, io, keys):
    connect(relay, 'd1', keys['dist'])
    msg(relay, 'd1', 'armada', {'type': 'distributor_character', 'cid': 1, 'name': 'A', 'world': 'B'})
    assert relay.settings.get() is None


def test_settings_put_now_dropped(relay, io, keys):
    connect(relay, 'd1', keys['dist'])
    msg(relay, 'd1', 'armada', {'type': 'settings_put', 'settings': SETTINGS})
    assert relay.settings.get() is None


def test_status_hook_receives_run_status(stored, io, keys):
    seen = []
    stored.on_status(lambda text, busy: seen.append((text, busy)))
    connect(stored, 'd1', keys['dist'])
    msg(stored, 'd1', 'armada', {'type': 'run_status', 'text': 'trading', 'busy': True})
    assert seen == [('trading', True)]
    assert stored.status == ('trading', True)


def test_job_end_hook_receives_report(stored, io, keys):
    ended = []
    stored.on_job_end(lambda job, kind, report, reason: ended.append((job, kind, report, reason)))
    connect(stored, 'd1', keys['dist'])
    job = stored.begin_run({1}, 'manual:admin')
    report = {'outcomes': [], 'stoppedReason': None}
    msg(stored, 'd1', 'armada', {'type': 'run_report', 'kind': 'run', 'report': report})
    assert ended == [(job, 'run', report, '')]
    assert stored.job is None


def test_job_end_hook_on_distributor_loss_has_no_report(stored, io, keys):
    ended = []
    stored.on_job_end(lambda job, kind, report, reason: ended.append((kind, report, reason)))
    connect(stored, 'd1', keys['dist'])
    stored.begin_run({1}, 'manual:admin')
    stored.on_disconnect('d1')
    assert ended == [('run', None, 'the distributor disconnected')]


def test_failing_hook_does_not_break_the_relay(stored, io, keys):
    def boom(*args):
        raise RuntimeError('hook failed')
    stored.on_job_end(boom)
    stored.on_status(boom)
    connect(stored, 'd1', keys['dist'])
    stored.begin_run({1}, 'manual:admin')
    msg(stored, 'd1', 'armada', {'type': 'run_status', 'text': 'x', 'busy': True})
    msg(stored, 'd1', 'armada', {'type': 'run_report', 'kind': 'run', 'report': {}})
    assert stored.job is None


def test_connection_queries_and_distributor_account(relay, io, keys, db):
    from app.models.restock import RestockKey
    assert not relay.connected_distributor() and not relay.launcher_connected()
    # Newest non-revoked distributor key: 'dist2' (Main2) was created after 'dist' (Main).
    assert relay.distributor_account() == 'Main2'
    RestockKey.query.filter_by(account='Main2').one().revoke()
    db.session.commit()
    assert relay.distributor_account() == 'Main'
    connect(relay, 'l1', keys['launcher'])
    connect(relay, 'd1', keys['dist2'])  # revoked: refused
    assert not relay.connected_distributor()
    connect(relay, 'd2', keys['dist'])
    assert relay.connected_distributor() and relay.launcher_connected()
    assert relay.distributor_account() == 'Main'


def test_send_launcher_reply_reaches_callback(relay, io, keys):
    replies = []
    relay.on_launcher_reply(lambda id, body: replies.append((id, body)))
    assert relay.send_launcher('launch', 'Main') is None  # launcher offline
    connect(relay, 'l1', keys['launcher'])
    io.clear()
    id = relay.send_launcher('launch', 'Main')
    assert io.events('l1', 'msg') == [{'id': id, 'to': 'launcher', 'from': 'armada',
                                       'body': {'type': 'launcher', 'kind': 'launch', 'nickname': 'Main'}}]
    msg(relay, 'l1', 'armada', {'type': 'launcher_reply', 'ok': True}, id=id)
    assert replies == [(id, {'type': 'launcher_reply', 'ok': True})]
    msg(relay, 'l1', 'armada', {'type': 'launcher_reply', 'ok': True}, id=id)  # answered already
    assert len(replies) == 1


def test_launcher_disconnect_fails_armada_requests(relay, io, keys):
    replies = []
    relay.on_launcher_reply(lambda id, body: replies.append((id, body)))
    connect(relay, 'l1', keys['launcher'])
    id = relay.send_launcher('close', 'Main')
    relay.on_disconnect('l1')
    assert replies == [(id, {'type': 'launcher_reply', 'ok': False, 'error': 'Launcher disconnected'})]


def _notes():
    notes = []
    return notes, lambda message, severity='info': notes.append((message, severity))


def test_run_history_recorded_on_report(stored, io, keys, db):
    from app.models.restock import RestockRun
    from app.routes.restock_ws import RunHistory
    notes, notify = _notes()
    stored.on_job_end(RunHistory(notify))
    connect(stored, 'd1', keys['dist'])
    stored.begin_run({1, 2}, 'schedule:nightly')
    report = {'outcomes': [
        {'cid': 1, 'nameWorld': 'A@Alpha', 'tanksBefore': 100, 'kitsBefore': 0, 'tanksAfter': 1000,
         'kitsAfter': 500, 'skipReason': None},
        {'cid': 2, 'nameWorld': 'B@Alpha', 'tanksBefore': 900, 'kitsBefore': 100, 'tanksAfter': 1000,
         'kitsAfter': 500, 'skipReason': None},
    ], 'stoppedReason': None}
    msg(stored, 'd1', 'armada', {'type': 'run_report', 'kind': 'run', 'report': report})
    [run] = RestockRun.query.all()
    assert (run.kind, run.reason, run.characters, run.tanks_given, run.kits_given) == \
        ('run', 'schedule:nightly', 2, 1000, 900)
    assert run.to_dict(include_report=True)['report'] == report
    assert notes == [('Restock finished: 2 characters, 1000 tanks, 900 kits', 'info')]


def test_run_history_stopped_report_alerts_reason(stored, io, keys, db):
    from app.models.restock import RestockRun
    from app.routes.restock_ws import RunHistory
    notes, notify = _notes()
    stored.on_job_end(RunHistory(notify))
    connect(stored, 'd1', keys['dist'])
    stored.begin_run({1}, 'manual:admin')
    msg(stored, 'd1', 'armada', {'type': 'run_report', 'kind': 'run',
                                 'report': {'outcomes': [], 'stoppedReason': 'aborted'}})
    assert RestockRun.query.one().stopped_reason == 'aborted'
    assert notes == [('Restock stopped: aborted', 'warning')]


def test_run_history_job_lost_alerts_without_record(stored, io, keys, db):
    from app.models.restock import RestockRun
    from app.routes.restock_ws import RunHistory
    notes, notify = _notes()
    stored.on_job_end(RunHistory(notify))
    connect(stored, 'd1', keys['dist'])
    stored.begin_run({1}, 'manual:admin')
    stored.on_disconnect('d1')
    assert RestockRun.query.count() == 0
    assert notes == [('Restock stopped: the distributor disconnected', 'warning')]


def test_run_history_refresh_report(stored, io, keys, db):
    from app.models.restock import RestockRun
    from app.routes.restock_ws import RunHistory
    notes, notify = _notes()
    stored.on_job_end(RunHistory(notify))
    connect(stored, 'd1', keys['dist'])
    stored.begin_refresh(['ThePahlos'], 'manual:admin')
    report = {'accounts': [{'nickname': 'ThePahlos', 'ok': True, 'outcome': 'refreshed'}], 'stoppedReason': None}
    msg(stored, 'd1', 'armada', {'type': 'run_report', 'kind': 'refresh', 'report': report})
    assert RestockRun.query.one().kind == 'refresh'
    assert notes == [('Refresh finished: 1 accounts', 'info')]


def test_run_history_malformed_report_still_alerts(stored, io, keys, db):
    from app.models.restock import RestockRun
    from app.routes.restock_ws import RunHistory
    notes, notify = _notes()
    stored.on_job_end(RunHistory(notify))
    connect(stored, 'd1', keys['dist'])
    stored.begin_run({1}, 'manual:admin')
    bad = {'outcomes': [{'tanksBefore': 'x', 'tanksAfter': 5}], 'stoppedReason': None}
    msg(stored, 'd1', 'armada', {'type': 'run_report', 'kind': 'run', 'report': bad})
    assert RestockRun.query.count() == 0
    assert notes == [('Restock finished (the report could not be stored)', 'warning')]
    assert stored.job is None


def test_settings_import_keeps_distributor_fields_and_pushes(app, client, db, keys):
    from app import socketio
    from app.routes.restock_ws import get_relay
    from test_restock_admin import _login, _token, _post
    app.config['RESTOCK_ENABLED'] = True
    relay = get_relay()
    relay.settings.put({**SETTINGS, 'distributorCid': 77, 'distributorName': 'D@Alpha'}, 'admin')
    dist = socketio.test_client(app, namespace='/restock')
    dist.emit('auth', {'key': keys['dist']}, namespace='/restock')
    dist.get_received('/restock')
    _login(client, app)
    posted = {**SETTINGS, 'targetTanks': 2000}
    assert _post(client, '/restock/settings/import', posted, _token(client)).get_json() == {'success': True}
    expected = {**posted, 'distributorCid': 77, 'distributorName': 'D@Alpha'}
    assert relay.settings.get() == expected
    pushed = [r['args'][0]['body'] for r in dist.get_received('/restock') if r['name'] == 'msg']
    assert pushed == [{'type': 'settings', 'settings': expected}]


def test_send_restock_notice_records_history(app, db, monkeypatch):
    from app.models.alert import AlertHistory, AlertSettings
    from app.services.alert_service import AlertService
    service = AlertService()
    sent = []
    monkeypatch.setattr(service, '_send_discord', lambda m, s, st: (sent.append((m, s)) or (True, '')))
    settings = AlertSettings.get_settings()
    settings.alerts_enabled = True
    settings.discord_enabled = True
    db.session.commit()
    service.send_restock_notice('Restock finished: 1 characters, 2 tanks, 3 kits')
    [row] = AlertHistory.query.all()
    assert (row.alert_type, row.message, row.severity, row.sent_discord) == \
        ('restock', 'Restock finished: 1 characters, 2 tanks, 3 kits', 'info', True)
    assert sent == [('Restock finished: 1 characters, 2 tanks, 3 kits', 'info')]


def test_send_restock_notice_respects_master_switch(app, db, monkeypatch):
    from app.models.alert import AlertHistory
    from app.services.alert_service import AlertService
    AlertService().send_restock_notice('x', 'warning')
    assert AlertHistory.query.count() == 0


# --- live status over Socket.IO ---

def _admin_socket(app, role='admin'):
    from app import socketio
    from test_restock_admin import _login
    client = app.test_client()
    _login(client, app, role=role)
    return socketio.test_client(app, flask_test_client=client)


def test_join_restock_admin_receives_status(app, db, keys):
    app.config['RESTOCK_ENABLED'] = True
    from app.routes.restock_ws import get_relay
    sock = _admin_socket(app)
    sock.emit('join_restock')
    sock.get_received()
    get_relay().set_status('Launching Main', True)
    [event] = [r for r in sock.get_received() if r['name'] == 'restock_status']
    assert event['args'][0] == {'text': 'Launching Main', 'busy': True, 'job': None}


@pytest.mark.parametrize('role, enabled', [('readonly', True), ('admin', False)])
def test_join_restock_refused_for_non_admin_or_disabled(app, db, keys, role, enabled):
    app.config['RESTOCK_ENABLED'] = enabled
    from app.routes.restock_ws import get_relay
    sock = _admin_socket(app, role=role)
    sock.emit('join_restock')
    sock.get_received()
    get_relay().set_status('x', True)
    assert [r for r in sock.get_received() if r['name'] == 'restock_status'] == []
