"""Quartermaster restock: settings_put from the distributor is dropped (settings are edited in Armada); the
settings validator shared by the import endpoint."""
import pytest

from restock_helpers import io, clock, relay, keys, connect, msg  # noqa: F401  (fixtures)

SETTINGS = {'targetTanks': 3000, 'targetKits': 1500, 'overrides': {'1': {'tanks': 500, 'kits': None}},
            'included': [1, 2], 'suppliers': [3], 'meetingAetheryteId': 8,
            'stepTimeoutMinutes': 5, 'gatherTimeoutMinutes': 30}


def test_settings_put_from_distributor_is_dropped(relay, io, keys):
    connect(relay, 'd1', keys['dist'])
    msg(relay, 'd1', 'armada', {'type': 'settings_put', 'settings': SETTINGS})
    assert relay.settings.get() is None


def test_settings_validator_accepts_valid_and_distributor_fields():
    from app.services.restock.settings import settings_error
    assert settings_error(SETTINGS) is None
    assert settings_error({**SETTINGS, 'distributorCid': 5, 'distributorName': 'A@B'}) is None


@pytest.mark.parametrize('bad', [
    None,
    'x',
    {**SETTINGS, 'targetTanks': -1},
    {k: v for k, v in SETTINGS.items() if k != 'overrides'},
    {**SETTINGS, 'overrides': {'abc': {}}},
    {**SETTINGS, 'meetingAetheryteId': 0},
    {**SETTINGS, 'stepTimeoutMinutes': True},
])
def test_settings_validator_rejects_invalid(bad):
    from app.services.restock.settings import settings_error
    assert settings_error(bad)


def test_worker_cannot_put_settings(relay, io, keys):
    connect(relay, 'w1', keys['worker'])
    msg(relay, 'w1', 'armada', {'type': 'settings_put', 'settings': SETTINGS})
    assert relay.settings.get() is None


def test_import_endpoint_still_validates(app, client, db):
    from test_restock_admin import _login, _token, _post
    app.config['RESTOCK_ENABLED'] = True
    _login(client, app)
    token = _token(client)
    assert _post(client, '/restock/settings/import', SETTINGS, token).get_json() == {'success': True}
    bad = _post(client, '/restock/settings/import', {**SETTINGS, 'targetKits': '5'}, token)
    assert bad.status_code == 400 and 'targetKits' in bad.get_json()['message']
