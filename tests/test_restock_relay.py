"""Quartermaster restock relay: connections, auth, presence, account data and routing."""
import pytest

from restock_helpers import io, clock, relay, keys, connect, msg, char  # noqa: F401  (fixtures)


# --- Task 4: connections, auth, presence, account data ---

def test_valid_worker_key_gets_auth_ok_with_role_and_account(relay, io, keys):
    connect(relay, 'w1', keys['worker'])
    assert io.events('w1', 'auth_ok') == [{'role': 'worker', 'account': 'ThePahlos', 'external': False}]
    assert io.dropped == []


def test_launcher_auth_ok_has_empty_account(relay, io, keys):
    connect(relay, 'l1', keys['launcher'])
    assert io.events('l1', 'auth_ok') == [{'role': 'launcher', 'account': '', 'external': False}]


def test_invalid_key_gets_auth_failed_and_disconnect(relay, io):
    connect(relay, 'x', 'nope')
    assert io.events('x', 'auth_failed') == [{'error': 'Invalid key'}]
    assert io.dropped == ['x']


def test_sixth_failed_auth_from_same_ip_is_refused_without_key_check(relay, io, keys):
    for i in range(5):
        connect(relay, f'x{i}', 'bad', ip='9.9.9.9')
    connect(relay, 'good', keys['worker'], ip='9.9.9.9')
    assert io.events('good', 'auth_failed') == [{'error': 'Too many attempts'}]
    assert 'good' in io.dropped
    connect(relay, 'other-ip', keys['worker'], ip='8.8.8.8')
    assert io.events('other-ip', 'auth_ok')


def test_same_key_reconnect_replaces_old_connection(relay, io, keys):
    connect(relay, 'w1', keys['worker'])
    connect(relay, 'w2', keys['worker'])
    assert 'w1' in io.dropped
    assert io.events('w2', 'auth_ok')
    assert relay.connected() == [{'role': 'worker', 'account': 'ThePahlos', 'key_name': 'Worker A',
                                  'external': False}]


def test_second_distributor_key_on_another_account_accepted(relay, io, keys):
    # Regional distributors: one distributor connection per account.
    connect(relay, 'd1', keys['dist'])
    connect(relay, 'd2', keys['dist2'])
    assert io.events('d2', 'auth_ok')
    assert 'd2' not in io.dropped and 'd1' not in io.dropped


def test_second_launcher_key_refused_while_one_is_live(relay, io, keys, db):
    from app.models.restock import RestockKey
    key, plain = RestockKey.create('Launcher 2', 'launcher', '', False, 'admin')
    db.session.add(key)
    db.session.commit()
    connect(relay, 'l1', keys['launcher'])
    connect(relay, 'l2', plain)
    assert io.events('l2', 'auth_failed') == [{'error': 'Another launcher is connected'}]


def test_second_worker_key_for_same_account_refused(relay, io, keys, db):
    from app.models.restock import RestockKey
    key, plain = RestockKey.create('Worker A again', 'worker', 'ThePahlos', False, 'admin')
    db.session.add(key)
    db.session.commit()
    connect(relay, 'w1', keys['worker'])
    connect(relay, 'w2', plain)
    assert io.events('w2', 'auth_failed') == [{'error': 'Another client for account ThePahlos is connected'}]


def test_distributor_gets_snapshot_with_online_and_external_flags(relay, io, keys):
    connect(relay, 'w1', keys['worker'])
    msg(relay, 'w1', 'armada', {'type': 'chars', 'characters': [char(1)]})
    connect(relay, 'f1', keys['friend'])
    msg(relay, 'f1', 'armada', {'type': 'chars', 'characters': [char(2)]})
    relay.on_disconnect('f1')
    connect(relay, 'd1', keys['dist'])
    [snapshot] = io.bodies('d1', 'accounts_snapshot')
    accounts = {a['nickname']: a for a in snapshot['accounts']}
    assert accounts['ThePahlos'] == {'nickname': 'ThePahlos', 'characters': [char(1)], 'online': True,
                                     'external': False}
    assert accounts['FriendAcct']['online'] is False
    assert accounts['FriendAcct']['external'] is True
    [envelope] = [p for p in io.events('d1', 'msg') if p['body']['type'] == 'accounts_snapshot']
    assert envelope['from'] == 'armada' and envelope['to'] == 'distributor' and envelope['id']


def test_worker_chars_stored_and_forwarded_as_account_update(relay, io, keys):
    connect(relay, 'd1', keys['dist'])
    connect(relay, 'w1', keys['worker'])
    msg(relay, 'w1', 'armada', {'type': 'chars', 'characters': [char(1), char(2)]})
    assert relay.accounts.all()['ThePahlos'] == [char(1), char(2)]
    assert io.bodies('d1', 'account_update') == [
        {'type': 'account_update', 'account': 'ThePahlos', 'characters': [char(1), char(2)]}]


def test_worker_hello_uses_key_account_not_body_nickname(relay, io, keys):
    connect(relay, 'w1', keys['worker'])
    msg(relay, 'w1', 'armada', {'type': 'hello', 'nickname': 'Other', 'characters': [char(5)]})
    stored = relay.accounts.all()
    assert stored == {'ThePahlos': [char(5)]}


def test_worker_disconnect_sends_presence_offline_to_distributor(relay, io, keys):
    connect(relay, 'd1', keys['dist'])
    connect(relay, 'w1', keys['worker'])
    assert io.bodies('d1', 'presence') == [{'type': 'presence', 'account': 'ThePahlos', 'online': True}]
    relay.on_disconnect('w1')
    assert io.bodies('d1', 'presence')[-1] == {'type': 'presence', 'account': 'ThePahlos', 'online': False}


def test_distributor_presence_sent_to_workers_on_connect_and_disconnect(relay, io, keys):
    # A friend's (external) client is never a distributor itself, so it sees the own clients come and go.
    connect(relay, 'w1', keys['friend'])
    assert io.bodies('w1', 'distributor_presence') == [{'type': 'distributor_presence', 'online': False}]
    connect(relay, 'd1', keys['dist'])
    relay.on_disconnect('d1')
    assert io.bodies('w1', 'distributor_presence') == [
        {'type': 'distributor_presence', 'online': False},
        {'type': 'distributor_presence', 'online': True},
        {'type': 'distributor_presence', 'online': False},
    ]


def test_unauthenticated_connection_dropped_after_10_seconds(relay, io, clock):
    relay.on_connect('x', '1.1.1.1')
    clock.t += 9
    relay.tick()
    assert io.dropped == []
    clock.t += 2
    relay.tick()
    assert io.dropped == ['x']


def test_revoke_disconnects_live_connection_and_key_no_longer_validates(relay, io, keys, db):
    from app.models.restock import RestockKey
    connect(relay, 'w1', keys['worker'])
    key = RestockKey.query.filter_by(name='Worker A').one()
    key.revoke()
    db.session.commit()
    relay.revoke(key.id)
    assert 'w1' in io.dropped
    assert relay.connected() == []
    connect(relay, 'w2', keys['worker'])
    assert io.events('w2', 'auth_failed') == [{'error': 'Invalid key'}]


def test_msg_before_auth_is_dropped(relay, io):
    relay.on_connect('x', '1.1.1.1')
    msg(relay, 'x', 'armada', {'type': 'chars', 'characters': [char(1)]})
    assert relay.accounts.all() == {}


def test_malformed_characters_payload_is_dropped(relay, io, keys):
    connect(relay, 'w1', keys['worker'])
    msg(relay, 'w1', 'armada', {'type': 'chars', 'characters': [{'name': 'no cid'}]})
    msg(relay, 'w1', 'armada', {'type': 'chars', 'characters': 'nope'})
    msg(relay, 'w1', 'armada', {'type': 'chars', 'characters': [{'cid': '12'}]})
    msg(relay, 'w1', 'armada', {'type': 'chars', 'characters': [{'cid': True}]})
    assert relay.accounts.all() == {}


def _without(c, key):
    return {k: v for k, v in c.items() if k != key}


_BAD_CHARACTERS = {
    'no name': _without(char(1), 'name'),
    'no homeWorld': _without(char(1), 'homeWorld'),
    'no currentWorld': _without(char(1), 'currentWorld'),
    'no ceruleum': _without(char(1), 'ceruleum'),
    'no repairKits': _without(char(1), 'repairKits'),
    'no hasSubmarines': _without(char(1), 'hasSubmarines'),
    'negative cid': {**char(1), 'cid': -1},
    'cid too large': {**char(1), 'cid': 2 ** 64},
    'float cid': {**char(1), 'cid': 1.0},
    'null name': {**char(1), 'name': None},
    'empty name': {**char(1), 'name': ''},
    'int homeWorld': {**char(1), 'homeWorld': 5},
    'empty currentWorld': {**char(1), 'currentWorld': ''},
    'negative ceruleum': {**char(1), 'ceruleum': -1},
    'bool ceruleum': {**char(1), 'ceruleum': True},
    'str repairKits': {**char(1), 'repairKits': '3'},
    'float repairKits': {**char(1), 'repairKits': 2.5},
    'int hasSubmarines': {**char(1), 'hasSubmarines': 1},
    'null hasSubmarines': {**char(1), 'hasSubmarines': None},
}


@pytest.mark.parametrize('bad', list(_BAD_CHARACTERS.values()), ids=list(_BAD_CHARACTERS))
def test_character_with_wrong_shape_rejects_the_whole_report(relay, io, keys, bad):
    connect(relay, 'd1', keys['dist'])
    connect(relay, 'w1', keys['worker'])
    before = len(io.bodies('d1', 'account_update'))
    msg(relay, 'w1', 'armada', {'type': 'hello', 'nickname': 'x', 'characters': [char(2), bad]})
    msg(relay, 'w1', 'armada', {'type': 'chars', 'characters': [char(2), bad]})
    assert relay.accounts.all() == {}
    assert len(io.bodies('d1', 'account_update')) == before  # nothing forwarded to the distributor


def test_character_with_full_shape_is_stored(relay, io, keys):
    connect(relay, 'w1', keys['worker'])
    edge = {**char(2 ** 64 - 1), 'repairKits': 7, 'hasSubmarines': False}
    msg(relay, 'w1', 'armada', {'type': 'chars', 'characters': [edge, char(0)]})
    assert relay.accounts.all() == {'ThePahlos': [edge, char(0)]}


def test_malformed_envelopes_are_dropped(relay, io, keys):
    connect(relay, 'w1', keys['worker'])
    for envelope in [None, 'x', {}, {'id': '', 'to': 'armada', 'body': {'type': 'hb'}},
                     {'id': 'a', 'to': 5, 'body': {'type': 'hb'}}, {'id': 'a', 'to': 'armada', 'body': []},
                     {'id': 'a', 'to': 'armada', 'body': {'type': 3}}]:
        relay.on_msg('w1', envelope)
    assert io.dropped == []  # dropped messages, not connections
