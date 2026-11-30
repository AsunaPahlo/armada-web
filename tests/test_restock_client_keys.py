"""Quartermaster restock: one client key per account; any own client can distribute (the settings' list decides)."""
import pytest

from restock_helpers import io, clock, relay, keys, connect, msg, char  # noqa: F401  (fixtures)

SETTINGS = {'targetTanks': 1000, 'targetKits': 500, 'overrides': {}, 'included': [10, 20], 'suppliers': [],
            'meetingAetheryteId': 8, 'stepTimeoutMinutes': 5, 'gatherTimeoutMinutes': 30}


def test_own_client_key_is_also_a_possible_distributor(relay, io, keys):
    relay.settings.put(SETTINGS, 'admin')
    connect(relay, 'w1', keys['worker'])
    kinds = [b['type'] for b in io.bodies('w1')]
    assert 'accounts_snapshot' in kinds and 'settings' in kinds and 'distributor_presence' in kinds
    assert relay.distributor_connected('ThePahlos')


def test_external_client_is_never_a_distributor(relay, io, keys):
    relay.settings.put(SETTINGS, 'admin')
    connect(relay, 'f1', keys['friend'])
    assert [b['type'] for b in io.bodies('f1')] == ['distributor_presence']
    assert not relay.distributor_connected('FriendAcct')
    msg(relay, 'f1', 'armada', {'type': 'request_run'})
    assert relay.job is None


def test_section_runs_on_a_client_key(relay, io, keys):
    relay.settings.put({**SETTINGS, 'distributors': [{'cid': 5, 'name': 'Dist@Moogle', 'account': 'ThePahlos'}]},
                       'admin')
    relay.accounts.put('Other', [char(10, 'Alt', 'Moogle')])
    connect(relay, 'w1', keys['worker'])
    connect(relay, 'w2', keys['worker2'])
    relay.begin_run([10], 'manual')
    [start] = io.bodies('w1', 'start_run')
    assert start['settings']['distributorCid'] == 5 and start['selection'] == {'cids': [10]}
    # It reports like any distributor; its worker messages still count as the account's.
    msg(relay, 'w1', 'armada', {'type': 'run_report', 'kind': 'run', 'report': {'outcomes': []}})
    assert relay.job is None
    msg(relay, 'w1', 'armada', {'type': 'chars', 'characters': [char(5, 'Dist', 'Moogle')]}, id='c1')
    assert relay.accounts.all()['ThePahlos'][0]['cid'] == 5


def test_no_distributor_chosen_is_refused(relay, io, keys, db):
    from app.models.restock import RestockKey
    from app.services.restock.relay import JobRejected
    for key in RestockKey.query.filter_by(role='distributor').all():
        key.revoke()
    db.session.commit()
    relay.settings.put(SETTINGS, 'admin')
    relay.accounts.put('Other', [char(10, 'Alt', 'Moogle')])
    connect(relay, 'w1', keys['worker'])
    with pytest.raises(JobRejected) as e:
        relay.begin_run([10], 'manual')
    assert 'No distributor chosen' in e.value.reason


def test_presence_follows_the_running_sections_distributor(relay, io, keys):
    relay.settings.put({**SETTINGS, 'distributors': [{'cid': 5, 'name': 'Dist@Moogle', 'account': 'ThePahlos'}]},
                       'admin')
    relay.accounts.put('Other', [char(10, 'Alt', 'Moogle')])
    connect(relay, 'w1', keys['worker'])
    connect(relay, 'w2', keys['worker2'])
    relay.begin_run([10], 'manual')
    io.clear()
    relay.on_disconnect('w1')  # the distributor doing the run drops: its paused workers must restore multi-mode
    assert {'type': 'distributor_presence', 'online': False} in io.bodies('w2')


def test_legacy_distributor_found_by_its_stored_character(relay, io, keys):
    relay.settings.put({**SETTINGS, 'distributorCid': 5, 'distributorName': 'Dist@Moogle'}, 'admin')
    relay.accounts.put('Other', [char(5, 'Dist', 'Moogle')])
    assert relay._regional_settings()['distributors'] == [{'cid': 5, 'name': 'Dist@Moogle', 'account': 'Other'}]
