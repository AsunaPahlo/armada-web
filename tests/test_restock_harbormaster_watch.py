"""Alerts about Harbormaster: offline, paused for long, an account's client force-closed again and again."""
from types import SimpleNamespace

from app.services.restock.harbormaster_watch import harbormaster_problems

SETTINGS = SimpleNamespace(hm_offline_enabled=True, hm_offline_minutes=15, hm_paused_enabled=True, hm_paused_hours=2,
                           hm_force_close_enabled=True, hm_force_close_count=3, hm_force_close_hours=2,
                           hm_cooldown_minutes=120)


def view(**kw):
    base = {'online': True, 'ageSeconds': 20, 'paused': False, 'pausedForSeconds': None, 'restock': False,
            'version': '2.1', 'accounts': [{'account': 'Main', 'forceCloseAges': []}]}
    return {**base, **kw}


def keys(v, settings=SETTINGS):
    return [k for k, _, _ in harbormaster_problems(v, settings)]


def test_nothing_without_a_report():
    assert harbormaster_problems(None, SETTINGS) == []


def test_healthy():
    assert keys(view()) == []


def test_offline_after_the_threshold():
    assert keys(view(online=False, ageSeconds=14 * 60)) == []
    problems = harbormaster_problems(view(online=False, ageSeconds=16 * 60), SETTINGS)
    assert problems == [('offline', 'Harbormaster has not reported for 16 min (disconnected)', 'critical')]


def test_silent_while_connected_counts_as_offline():
    assert keys(view(ageSeconds=20 * 60)) == ['offline']


def test_paused_for_long():
    assert keys(view(paused=True, pausedForSeconds=3600)) == []
    problems = harbormaster_problems(view(paused=True, pausedForSeconds=2 * 3600 + 300), SETTINGS)
    assert problems[0][0] == 'paused' and '2 h 05 min' in problems[0][1]


def test_paused_alert_not_while_offline_or_in_maintenance():
    assert keys(view(online=False, ageSeconds=60, paused=True, pausedForSeconds=9 * 3600)) == []
    assert keys(view(paused=True, pausedForSeconds=9 * 3600, maintenance={'state': 'down'})) == []


def test_force_close_loop():
    accounts = [{'account': 'Main', 'forceCloseAges': [100, 2000, 7000]},
                {'account': 'Alt', 'forceCloseAges': [100, 2000, 9000]}]  # the third is older than 2 h
    problems = harbormaster_problems(view(accounts=accounts), SETTINGS)
    assert problems == [('force_close:Main', "Main's client was force-closed 3 times in the last 2 h", 'warning')]


def test_each_alert_can_be_turned_off():
    off = SimpleNamespace(**{**vars(SETTINGS), 'hm_offline_enabled': False, 'hm_paused_enabled': False,
                             'hm_force_close_enabled': False})
    v = view(ageSeconds=99999, paused=True, pausedForSeconds=99999,
             accounts=[{'account': 'Main', 'forceCloseAges': [1, 2, 3]}])
    assert keys(v, off) == []


def test_watch_sends_through_the_alert_service(app, db, monkeypatch):
    from app.models.alert import AlertSettings
    from app.services.restock.harbormaster_watch import watch_harbormaster
    settings = AlertSettings.get_settings()
    settings.alerts_enabled = True
    db.session.commit()

    class Relay:
        import threading
        lock = threading.RLock()

        @staticmethod
        def harbormaster_view():
            return view(online=False, ageSeconds=3600)

    sent = []

    class Alerts:
        def send_harbormaster_alert(self, key, message, severity, cooldown):
            sent.append((key, severity, cooldown))

    watch_harbormaster(Relay, Alerts())
    assert sent == [('offline', 'critical', 120)]
    settings.alerts_enabled = False
    db.session.commit()
    watch_harbormaster(Relay, Alerts())
    assert len(sent) == 1


def test_send_harbormaster_alert_respects_its_cooldown(app, db, monkeypatch):
    from app.models.alert import AlertHistory, AlertSettings
    from app.services.alert_service import AlertService
    settings = AlertSettings.get_settings()
    settings.alerts_enabled = True
    db.session.commit()
    service = AlertService()
    monkeypatch.setattr(service, '_emit_alert_websocket', lambda *a, **k: None)
    service.send_harbormaster_alert('offline', 'down', 'critical', 120)
    service.send_harbormaster_alert('offline', 'down', 'critical', 120)
    service.send_harbormaster_alert('paused', 'paused', 'warning', 120)
    rows = AlertHistory.query.filter(AlertHistory.target_id.like('harbormaster:%')).all()
    assert sorted(r.target_id for r in rows) == ['harbormaster:offline', 'harbormaster:paused']
    assert all(r.alert_type == 'restock' for r in rows)  # admins only, like other restock notices


def _admin(client, app):
    from test_alerts_save import _login
    _login(client, app)


def test_settings_save_harbormaster_alerts(client, app, db):
    _admin(client, app)
    resp = client.post('/alerts/save-settings', json={'alerts_enabled': True, 'hm_offline_enabled': False,
                                                       'hm_offline_minutes': 30, 'hm_paused_enabled': True,
                                                       'hm_paused_hours': 1.5, 'hm_force_close_enabled': True,
                                                       'hm_force_close_count': 4, 'hm_force_close_hours': 3,
                                                       'hm_cooldown_minutes': 60})
    assert resp.status_code == 200
    from app.models.alert import AlertSettings
    s = AlertSettings.get_settings()
    assert (s.hm_offline_enabled, s.hm_offline_minutes, s.hm_paused_hours, s.hm_force_close_count,
            s.hm_force_close_hours, s.hm_cooldown_minutes) == (False, 30, 1.5, 4, 3.0, 60)
    # Saved without the Harbormaster fields (restock off): they keep their values
    client.post('/alerts/save-settings', json={'alerts_enabled': True})
    assert AlertSettings.get_settings().hm_offline_minutes == 30


def test_harbormaster_alert_card_only_with_restock(client, app, db):
    _admin(client, app)
    app.config['RESTOCK_ENABLED'] = False
    assert 'Harbormaster Alerts' not in client.get('/settings/partial/alerts').get_data(as_text=True)
    app.config['RESTOCK_ENABLED'] = True
    assert 'Harbormaster Alerts' in client.get('/settings/partial/alerts').get_data(as_text=True)
