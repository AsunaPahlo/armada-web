"""Quartermaster restock: several distributor connections, each also its account's worker."""
from restock_helpers import io, clock, relay, keys, connect, msg, char  # noqa: F401  (fixtures)

SETTINGS = {'targetTanks': 3000, 'targetKits': 1500, 'overrides': {}, 'included': [], 'suppliers': [],
            'meetingAetheryteId': 8, 'stepTimeoutMinutes': 5, 'gatherTimeoutMinutes': 30}


def test_two_distributors_on_different_accounts_both_authenticate(relay, io, keys):
    connect(relay, 'd1', keys['dist'])
    connect(relay, 'd2', keys['dist2'])
    assert io.events('d1', 'auth_ok') and io.events('d2', 'auth_ok')
    assert relay.distributor_connected('Main') and relay.distributor_connected('Main2')


def test_second_distributor_same_account_refused(relay, io, keys, db):
    from app.models.restock import RestockKey
    key, plain = RestockKey.create('Distributor again', 'distributor', 'Main', False, 'admin')
    db.session.add(key)
    db.session.commit()
    connect(relay, 'd1', keys['dist'])
    connect(relay, 'd2', plain)
    assert io.events('d2', 'auth_failed') == [{'error': 'Another client for account Main is connected'}]


def test_worker_and_distributor_same_account_conflict(relay, io, keys, db):
    from app.models.restock import RestockKey
    key, plain = RestockKey.create('Main worker', 'worker', 'Main', False, 'admin')
    db.session.add(key)
    db.session.commit()
    connect(relay, 'd1', keys['dist'])
    connect(relay, 'w1', plain)
    assert io.events('w1', 'auth_failed') == [{'error': 'Another client for account Main is connected'}]


def test_distributor_connection_is_also_worker(relay, io, keys):
    connect(relay, 'd2', keys['dist2'])
    connect(relay, 'd1', keys['dist'])
    # It is told about the distributors (as a worker) and reports its account's characters.
    assert {'type': 'distributor_presence', 'online': True} in io.bodies('d1')
    msg(relay, 'd1', 'armada', {'type': 'hello', 'characters': [char(5, 'Sub Alt')]})
    assert relay.accounts.all()['Main'][0]['cid'] == 5
    assert {'type': 'account_update', 'account': 'Main', 'characters': [char(5, 'Sub Alt')]} in io.bodies('d2')
    assert {'type': 'presence', 'account': 'Main', 'online': True} in io.bodies('d2')


def test_distributor_disconnect_marks_its_account_offline(relay, io, keys):
    connect(relay, 'd1', keys['dist'])
    connect(relay, 'd2', keys['dist2'])
    relay.on_disconnect('d1')
    assert {'type': 'presence', 'account': 'Main', 'online': False} in io.bodies('d2')
    assert relay.connected_distributor() and not relay.distributor_connected('Main')


def test_settings_pushed_to_every_distributor(relay, io, keys):
    relay.settings.put(SETTINGS, 'admin')
    connect(relay, 'd1', keys['dist'])
    connect(relay, 'd2', keys['dist2'])
    io.clear()
    relay.push_settings()
    assert io.bodies('d1', 'settings') and io.bodies('d2', 'settings')
    assert io.bodies('d1', 'settings')[0]['settings'] == SETTINGS  # as stored


def test_distributor_character_appends(relay, io, keys):
    relay.settings.put(SETTINGS, 'admin')
    connect(relay, 'd1', keys['dist'])
    connect(relay, 'd2', keys['dist2'])
    msg(relay, 'd1', 'armada', {'type': 'distributor_character', 'cid': 7, 'name': 'Eu Dist', 'world': 'Moogle'})
    msg(relay, 'd2', 'armada', {'type': 'distributor_character', 'cid': 8, 'name': 'Na Dist', 'world': 'Gilgamesh'},
        id='m2')
    msg(relay, 'd1', 'armada', {'type': 'distributor_character', 'cid': 7, 'name': 'Eu Dist', 'world': 'Moogle'},
        id='m3')
    assert relay.settings.get()['distributors'] == [
        {'cid': 7, 'name': 'Eu Dist@Moogle', 'account': 'Main'},
        {'cid': 8, 'name': 'Na Dist@Gilgamesh', 'account': 'Main2'},
    ]
