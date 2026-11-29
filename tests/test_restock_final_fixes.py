"""Quartermaster part 4 final review fixes: restock alerts for admins only, scheduled-run robustness."""
import logging
import threading
from datetime import datetime, timedelta

import pytest

from restock_helpers import io, clock, relay, keys, char  # noqa: F401  (fixtures)
from test_restock_admin import _login


# --- Important 1: restock alerts never reach non-admins ---

def _alerts(db):
    from app.models.alert import AlertHistory
    db.session.add(AlertHistory(alert_type='low_supply', target_id='1', target_name='FC One',
                                message='Low supply on FC One', severity='warning'))
    db.session.add(AlertHistory(alert_type='restock', target_id='restock', target_name='Quartermaster',
                                message='Restock finished: 3 characters, 900 tanks, 40 kits', severity='info'))
    db.session.commit()


def _types(alerts):
    return sorted(a['type'] for a in alerts)


@pytest.mark.parametrize('role, enabled, sees_restock', [
    ('readonly', True, False), ('admin', True, True), ('admin', False, False), ('readonly', False, False)])
def test_alert_routes_hide_restock_rows_from_non_admins(app, client, db, role, enabled, sees_restock):
    app.config['RESTOCK_ENABLED'] = enabled
    _alerts(db)
    _login(client, app, role=role)
    expected = ['low_supply', 'restock'] if sees_restock else ['low_supply']

    history = client.get('/alerts/history').get_json()
    assert _types(history['alerts']) == expected and history['total'] == len(expected)

    unack = client.get('/alerts/unacknowledged').get_json()
    assert _types(unack['alerts']) == expected and unack['count'] == len(expected)

    for url in ('/alerts/', '/settings/partial/alerts'):
        page = client.get(url).get_data(as_text=True)
        assert ('Low supply on FC One' in page) and ('Restock finished' in page) is sees_restock, url


def test_non_admin_cannot_acknowledge_delete_or_clear_restock_rows(app, client, db):
    from app.models.alert import AlertHistory
    app.config['RESTOCK_ENABLED'] = True
    _alerts(db)
    restock_id = AlertHistory.query.filter_by(alert_type='restock').one().id
    _login(client, app, role='readonly')

    client.post('/alerts/acknowledge', json={})
    client.post('/alerts/acknowledge', json={'ids': [restock_id]})
    client.post(f'/alerts/delete/{restock_id}')
    client.post('/alerts/clear-history', json={})

    db.session.expire_all()
    [row] = AlertHistory.query.all()
    assert row.alert_type == 'restock' and row.acknowledged is False


def test_admin_acknowledges_restock_rows(app, client, db):
    from app.models.alert import AlertHistory
    app.config['RESTOCK_ENABLED'] = True
    _alerts(db)
    _login(client, app, role='admin')
    client.post('/alerts/acknowledge', json={})
    db.session.expire_all()
    assert all(a.acknowledged for a in AlertHistory.query.all())


def _enable_alerts(db):
    from app.models.alert import AlertSettings
    settings = AlertSettings.get_settings()
    settings.alerts_enabled = True
    db.session.commit()


def test_restock_notice_is_emitted_to_restock_admins_only(app, db, monkeypatch):
    from app import socketio
    from app.services.alert_service import AlertService
    _enable_alerts(db)
    emitted = []
    monkeypatch.setattr(socketio, 'emit', lambda event, data, **kw: emitted.append((event, kw)))
    service = AlertService()
    service.send_restock_notice('Restock finished: 1 characters, 2 tanks, 3 kits')
    service._emit_alert_websocket('low_supply', '1', 'FC One', 'Low supply', 'warning')
    assert emitted == [('alert', {'room': 'restock_admins', 'namespace': '/'}),
                       ('alert', {'room': 'dashboard', 'namespace': '/'})]


def _socket(app, role):
    from flask import g
    from app import socketio
    g.pop('_login_user', None)  # the test's app context is shared by every request: drop the previous user
    client = app.test_client()
    _login(client, app, role=role)
    return socketio.test_client(app, flask_test_client=client)


def test_restock_notice_reaches_admin_socket_not_readonly(app, db):
    """An admin's ordinary page socket (no join_restock) gets the bell update; a readonly user's does not."""
    from app.services.alert_service import AlertService
    app.config['RESTOCK_ENABLED'] = True
    _enable_alerts(db)
    admin, readonly = _socket(app, 'admin'), _socket(app, 'readonly')
    admin.get_received()
    readonly.get_received()
    AlertService().send_restock_notice('Restock finished: 1 characters, 2 tanks, 3 kits')
    assert [r['name'] for r in admin.get_received()] == ['alert']
    assert [r for r in readonly.get_received() if r['name'] == 'alert'] == []


# --- Important 2: startup sync cannot take Armada down; the scheduled path runs for real ---

def _entry(db, name='Nightly'):
    from app.models.restock import RestockScheduleEntry
    e = RestockScheduleEntry(name=name, enabled=True, days_csv='0,1,2,3,4,5,6', time='03:30', mode='included',
                             forecast_days=None)
    db.session.add(e)
    db.session.commit()
    return e


def _row(cid):
    return {'account': 'A', 'external': False, 'online': True, 'cid': cid, 'name': f'C{cid}', 'homeWorld': 'Alpha',
            'region': 'EU', 'ceruleum': 0, 'repairKits': 0, 'hasSubmarines': True, 'included': True,
            'supplier': False, 'targetTanks': 1000, 'targetKits': 500, 'tankLevel': 'critical',
            'kitLevel': 'critical'}


def test_startup_sync_failure_is_logged_not_raised(app, db, relay, monkeypatch, caplog):
    from apscheduler.schedulers.background import BackgroundScheduler
    from app.routes.restock_ws import init_restock_scheduler, EXTENSION
    from app.services.restock.schedule import RestockScheduler
    app.extensions[EXTENSION] = relay

    def broken(self):
        raise RuntimeError('database is locked')
    monkeypatch.setattr(RestockScheduler, 'sync', broken)
    with caplog.at_level(logging.ERROR):
        made = init_restock_scheduler(app, BackgroundScheduler())
    assert made is not None
    assert 'database is locked' in caplog.text


def test_real_scheduler_fires_runner_on_its_thread_with_app_context(app, db):
    """A started BackgroundScheduler runs the job sync() added; the runner starts on the scheduler's thread."""
    from flask import has_app_context
    from apscheduler.schedulers.background import BackgroundScheduler
    from app.services.restock.schedule import RestockScheduler, job_id
    e = _entry(db)
    fired = threading.Event()
    calls = []

    class Runner:
        busy = False

        def start(self, cids, reason, include_external=frozenset(), unattended=False):
            calls.append((set(cids), reason, unattended, threading.current_thread() is not main,
                          has_app_context()))
            fired.set()
            return True, 'Run started'

    main = threading.current_thread()
    aps = BackgroundScheduler()
    sched = RestockScheduler(aps, Runner(), lambda: [_row(1)], lambda: {}, app=app)
    aps.start()
    try:
        sched.sync()
        aps.modify_job(job_id(e.id), next_run_time=datetime.now(aps.timezone) + timedelta(seconds=1))
        assert fired.wait(10), 'the scheduled job never ran'
    finally:
        aps.shutdown(wait=False)
    assert calls == [({1}, 'schedule:Nightly', True, True, True)]


# --- Important 3: a scheduled run cannot fail silently ---

def test_fire_failure_sends_restock_warning(app, db):
    from apscheduler.schedulers.background import BackgroundScheduler
    from app.services.restock.schedule import RestockScheduler
    e = _entry(db)
    notes = []

    def boom():
        raise RuntimeError('x' * 300)
    class Runner:
        busy = False
    RestockScheduler(BackgroundScheduler(), Runner(), boom, lambda: {}, app=app,
                     notify=lambda message, severity='info': notes.append((message, severity))).fire(e.id)
    assert notes == [(f'Scheduled restock Nightly failed: RuntimeError: {"x" * 200}', 'warning')]


def test_fire_failure_without_app_still_notifies(app, db):
    from apscheduler.schedulers.background import BackgroundScheduler
    from app.services.restock.schedule import RestockScheduler
    e = _entry(db, 'Morning')
    notes = []

    class Runner:
        busy = False

        def start(self, *a, **kw):
            raise KeyError('launcher')
    RestockScheduler(BackgroundScheduler(), Runner(), lambda: [_row(1)], lambda: {},
                     notify=lambda message, severity='info': notes.append((message, severity))).fire(e.id)
    assert notes == [("Scheduled restock Morning failed: KeyError: 'launcher'", 'warning')]


class _Char:
    def __init__(self, cid, fc_id):
        self.cid, self.fc_id = cid, fc_id


class _Account:
    def __init__(self, chars):
        self.characters = chars


class _Fleet:
    def __init__(self, chars):
        self._chars = chars

    def get_dashboard_data(self):
        return {'fc_summaries': [{'fc_id': 10, 'days_until_restock': 2}]}

    def get_data(self):
        return [_Account(self._chars)]


def test_fc_days_by_cid_skips_bad_cids(caplog):
    from app.services.restock.selection import fc_days_by_cid
    fleet = _Fleet([_Char('abc', 10), _Char(None, 10), _Char('42', 10)])
    with caplog.at_level(logging.WARNING):
        assert fc_days_by_cid(fleet) == {42: 2}
    assert len([r for r in caplog.records if r.levelno >= logging.WARNING]) == 1


# --- minors ---

def test_settings_api_reports_push_when_distributor_offline(app, client, db):
    from test_restock_pages import _token, _post, PAGE_SETTINGS
    app.config['RESTOCK_ENABLED'] = True
    _login(client, app)
    response = _post(client, '/restock/api/settings', PAGE_SETTINGS, _token(client, '/restock/settings'))
    assert response.get_json() == {'success': True, 'pushed': False}


def test_settings_import_drops_unknown_keys(app, client, db):
    from app.routes.restock_ws import get_relay
    from test_restock_admin import _token, _post
    from test_restock_relay_part4 import SETTINGS
    app.config['RESTOCK_ENABLED'] = True
    _login(client, app)
    response = _post(client, '/restock/settings/import', {**SETTINGS, 'junk': 1, 'version': 3}, _token(client))
    assert response.get_json() == {'success': True}
    assert get_relay().settings.get() == SETTINGS
