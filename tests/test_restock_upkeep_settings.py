"""Quartermaster restock: the upkeep settings (retainer tanks, bag stacks, bag warning, timeout, overrides)."""
import pytest

from test_restock_pages import (BIG, PAGE_SETTINGS, SETTINGS, _post, _token, admin, enabled, stocked)  # noqa: F401

UPKEEP = {'upkeepRetainerTanks': 20000, 'upkeepBagStacks': 2, 'bagWarnSlots': 12, 'upkeepTimeoutMinutes': 30,
          'upkeepOverrides': {'5': {'retainerTanks': 5000, 'bagStacks': None}}}
DEFAULTS = {'upkeepRetainerTanks': 0, 'upkeepBagStacks': 1, 'bagWarnSlots': 10, 'upkeepTimeoutMinutes': 45,
            'upkeepOverrides': {}}


def test_settings_defaults_include_upkeep(admin, db):
    settings = admin.get('/restock/api/settings').get_json()['settings']
    assert {k: settings[k] for k in DEFAULTS} == DEFAULTS


@pytest.mark.parametrize('bad', [
    {'upkeepRetainerTanks': -1},
    {'upkeepRetainerTanks': 600000},
    {'upkeepRetainerTanks': 'x'},
    {'upkeepRetainerTanks': True},
    {'upkeepBagStacks': 21},
    {'upkeepBagStacks': -1},
    {'bagWarnSlots': 141},
    {'upkeepTimeoutMinutes': 4},
    {'upkeepTimeoutMinutes': 241},
    {'upkeepOverrides': []},
    {'upkeepOverrides': {'abc': {}}},
    {'upkeepOverrides': {'5': 'x'}},
    {'upkeepOverrides': {'5': {'retainerTanks': 600000}}},
    {'upkeepOverrides': {'5': {'bagStacks': 21}}},
    {'upkeepOverrides': {'5': {'bagStacks': 'x'}}},
])
def test_settings_rejects_bad_upkeep_values(admin, stocked, bad):
    from app.services.restock.settings import settings_error
    assert settings_error({**SETTINGS, **DEFAULTS, **bad})
    response = _post(admin, '/restock/api/settings', {**PAGE_SETTINGS, **DEFAULTS, **bad},
                     _token(admin, '/restock/settings'))
    assert response.status_code == 400 and response.get_json()['success'] is False


def test_settings_accepts_upkeep_limits():
    from app.services.restock.settings import settings_error
    edge = {'upkeepRetainerTanks': 500000, 'upkeepBagStacks': 20, 'bagWarnSlots': 140, 'upkeepTimeoutMinutes': 240,
            'upkeepOverrides': {'5': {'retainerTanks': 0, 'bagStacks': 0}, '6': {'retainerTanks': None}}}
    assert settings_error({**SETTINGS, **edge}) is None
    assert settings_error({**SETTINGS, **{k: 0 for k in ('upkeepRetainerTanks', 'upkeepBagStacks', 'bagWarnSlots')},
                           'upkeepTimeoutMinutes': 5}) is None


def test_stored_settings_without_upkeep_keys_load_with_defaults(admin, stocked):
    from app.services.restock.stores import SettingsStore
    assert 'upkeepRetainerTanks' not in SettingsStore().get()  # the old shape, stored before upkeep existed
    settings = admin.get('/restock/api/settings').get_json()['settings']
    assert settings['upkeepRetainerTanks'] == 0
    assert {k: settings[k] for k in DEFAULTS} == DEFAULTS
    response = _post(admin, '/restock/api/settings', settings, _token(admin, '/restock/settings'))
    assert response.get_json()['success'] is True
    assert SettingsStore().get()['upkeepBagStacks'] == 1


def test_stored_old_settings_still_validate_and_import(admin, stocked):
    from app.services.restock.stores import SettingsStore
    stocked.settings.put({**SETTINGS, **UPKEEP}, 'admin')
    response = _post(admin, '/restock/settings/import', SETTINGS, _token(admin, '/restock/settings'))
    assert response.get_json() == {'success': True}
    stored = SettingsStore().get()
    assert {k: stored[k] for k in UPKEEP} == UPKEEP  # an export from an older plugin keeps the upkeep settings


def test_upkeep_settings_save_and_round_trip(admin, stocked):
    from app.services.restock.stores import SettingsStore
    response = _post(admin, '/restock/api/settings', {**PAGE_SETTINGS, **UPKEEP}, _token(admin, '/restock/settings'))
    assert response.get_json()['success'] is True
    stored = SettingsStore().get()
    assert {k: stored[k] for k in UPKEEP} == UPKEEP
    settings = admin.get('/restock/api/settings').get_json()['settings']
    assert {k: settings[k] for k in UPKEEP} == UPKEEP


def test_upkeep_settings_reach_the_plugin(admin, stocked, monkeypatch):
    from app.models.restock import RestockKey
    from app import db
    relay = stocked
    key, plain = RestockKey.create('Distributor', 'distributor', 'ThePahlos', False, 'admin')
    db.session.add(key)
    db.session.commit()
    sent = []
    monkeypatch.setattr(relay, '_emit', lambda sid, event, payload: sent.append((sid, event, payload)))
    monkeypatch.setattr(relay, '_disconnect', lambda sid: None)
    relay.on_connect('d1', '10.0.0.1')
    relay.on_auth('d1', {'key': plain})
    sent.clear()
    response = _post(admin, '/restock/api/settings', {**PAGE_SETTINGS, **UPKEEP}, _token(admin, '/restock/settings'))
    assert response.get_json() == {'success': True, 'pushed': True}
    pushed = [p['body']['settings'] for s, e, p in sent
              if s == 'd1' and e == 'msg' and p['body'].get('type') == 'settings']
    assert len(pushed) == 1
    assert {k: pushed[0][k] for k in UPKEEP} == UPKEEP
    assert pushed[0]['upkeepOverrides'] == {'5': {'retainerTanks': 5000, 'bagStacks': None}}


def test_settings_page_has_upkeep_inputs(admin, enabled):
    html = admin.get('/restock/settings').get_data(as_text=True)
    for element in ('upkeep-retainer-tanks', 'upkeep-bag-stacks', 'bag-warn-slots', 'upkeep-timeout'):
        assert f'id="{element}"' in html
