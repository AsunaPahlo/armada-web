"""Harbormaster's status report on Armada: stored by the relay, shown on the Restock page, pause / resume."""
from restock_helpers import io, clock, relay, keys, connect, msg  # noqa: F401  (fixtures)

REPORT = {'type': 'harbormaster_status', 'version': '2.1', 'paused': True, 'pausedForSeconds': 60,
          'restock': False,
          'accounts': [{'account': 'Main', 'state': 'running', 'client': 'Running', 'subs': '1/4', 'next': 'in 2h',
                        'uptimeHours': 3.5, 'crashInMinutes': 8, 'queued': None, 'forceCloseAges': [100, 10]}]}


def test_no_report_yet(relay):
    assert relay.harbormaster_view() is None


def test_report_is_stored_with_its_age(relay, io, keys, clock):
    seen = []
    relay.on_harbormaster(seen.append)
    connect(relay, 'l1', keys['launcher'])
    msg(relay, 'l1', 'armada', REPORT)
    clock.t += 30
    view = relay.harbormaster_view()
    assert view['online'] is True and view['ageSeconds'] == 30
    assert view['paused'] is True and view['pausedForSeconds'] == 90  # 60 when sent, 30 s ago
    assert view['version'] == '2.1'
    assert view['accounts'][0] == {'account': 'Main', 'state': 'running', 'client': 'Running', 'subs': '1/4',
                                   'next': 'in 2h', 'uptimeHours': 3.5, 'crashInMinutes': 8, 'queued': None,
                                   'forceCloseAges': [130, 40]}
    assert len(seen) == 1 and seen[0]['online'] is True
    assert 'l1' not in io.dropped


def test_report_survives_disconnect_as_offline(relay, io, keys):
    seen = []
    relay.on_harbormaster(seen.append)
    connect(relay, 'l1', keys['launcher'])
    msg(relay, 'l1', 'armada', REPORT)
    relay.on_disconnect('l1')
    assert relay.harbormaster_view()['online'] is False
    assert seen[-1]['online'] is False


def test_bad_report_is_dropped(relay, io, keys):
    connect(relay, 'l1', keys['launcher'])
    msg(relay, 'l1', 'armada', {'type': 'harbormaster_status', 'paused': 'yes', 'accounts': 'nope'})
    assert relay.harbormaster_view() is None  # ignored (and logged)


def test_report_values_are_trimmed(relay, io, keys):
    connect(relay, 'l1', keys['launcher'])
    long = dict(REPORT, accounts=[dict(REPORT['accounts'][0], account='x' * 500, forceCloseAges=list(range(500)),
                                       extra='ignored')])
    msg(relay, 'l1', 'armada', long)
    account = relay.harbormaster_view()['accounts'][0]
    assert len(account['account']) == 80 and len(account['forceCloseAges']) == 50 and 'extra' not in account


def test_only_the_launcher_can_report(relay, io, keys):
    connect(relay, 'd1', keys['dist'])
    msg(relay, 'd1', 'armada', REPORT)
    assert relay.harbormaster_view() is None


def test_pause_is_sent_to_the_launcher(relay, io, keys):
    assert relay.send_launcher('pause') is None
    connect(relay, 'l1', keys['launcher'])
    io.clear()
    relay.send_launcher('pause')
    assert io.bodies('l1') == [{'type': 'launcher', 'kind': 'pause'}]


# ---- the page's API ----

from test_restock_pages import _login, _token, _post  # noqa: E402


def test_state_has_harbormaster(client, app, db):
    app.config['RESTOCK_ENABLED'] = True
    _login(client)
    assert client.get('/restock/api/state').get_json()['harbormaster'] is None


def test_pause_route(client, app, db):
    app.config['RESTOCK_ENABLED'] = True
    _login(client)
    token = _token(client)
    assert _post(client, '/restock/api/harbormaster/pause', {}).status_code == 403  # no CSRF token
    response = _post(client, '/restock/api/harbormaster/pause', {}, token)
    assert response.status_code == 409 and 'not connected' in response.get_json()['message']
    assert _post(client, '/restock/api/harbormaster/explode', {}, token).status_code == 404

    from app.routes.restock_ws import get_relay
    relay = get_relay()
    sent = []
    relay.send_launcher = lambda kind, nickname=None: sent.append(kind) or 'id1'
    assert _post(client, '/restock/api/harbormaster/resume', {}, token).get_json()['success'] is True
    assert sent == ['resume']


def test_pause_route_is_admin_only(client, app, db):
    app.config['RESTOCK_ENABLED'] = True
    _login(client, role='viewer')
    assert client.post('/restock/api/harbormaster/pause').status_code in (302, 403, 404)


# ---- maintenance ----

def test_maintenance_is_kept_and_counted_down(relay, io, keys, clock):
    connect(relay, 'l1', keys['launcher'])
    msg(relay, 'l1', 'armada', dict(REPORT, maintenance={'state': 'scheduled', 'at': '2026-12-01T08:00',
                                                         'text': 'Maintenance at Tue Dec 01 08:00', 'inSeconds': 600,
                                                         'junk': 1}))
    clock.t += 60
    view = relay.harbormaster_view()
    assert view['maintenance'] == {'state': 'scheduled', 'at': '2026-12-01T08:00',
                                   'text': 'Maintenance at Tue Dec 01 08:00', 'inSeconds': 540}
    assert relay.harbormaster_in_maintenance() is False
    msg(relay, 'l1', 'armada', dict(REPORT, maintenance={'state': 'down', 'at': '2026-12-01T08:00', 'text': 'x',
                                                         'inSeconds': None}))
    assert relay.harbormaster_in_maintenance() is True
    relay.on_disconnect('l1')
    assert relay.harbormaster_in_maintenance() is True  # what it last said still holds


def test_bad_maintenance_is_none(relay, io, keys):
    connect(relay, 'l1', keys['launcher'])
    msg(relay, 'l1', 'armada', dict(REPORT, maintenance={'state': 'party'}))
    assert relay.harbormaster_view()['maintenance'] is None
    msg(relay, 'l1', 'armada', REPORT)
    assert relay.harbormaster_view()['maintenance'] is None


def test_runs_are_refused_during_maintenance(relay, io, keys):
    from app.services.restock.runner import RestockRunner
    connect(relay, 'l1', keys['launcher'])
    msg(relay, 'l1', 'armada', dict(REPORT, maintenance={'state': 'down', 'at': '2026-12-01T08:00', 'text': 'x'}))
    notes = []
    runner = RestockRunner(relay, sleep=lambda s: None, spawn=lambda fn: fn(), notify=lambda m, s='info': notes.append(m))
    ok, message = runner.start({1}, 'schedule:Nightly', unattended=True)
    assert ok is False and message == 'Harbormaster is in game maintenance'
    assert notes == []  # skipped quietly; the maintenance is known
