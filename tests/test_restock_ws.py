"""Quartermaster restock: the /restock Socket.IO namespace end to end."""
import pytest

from restock_helpers import keys, char  # noqa: F401  (fixtures)

NS = '/restock'


@pytest.fixture
def enabled(app):
    app.config['RESTOCK_ENABLED'] = True
    return app


def client_for(app):
    from app import socketio
    return socketio.test_client(app, namespace=NS)


def raw_received(client):
    return client.get_received(NS)


def received(client, event=None):
    """What the client received, with the per-connection `seq` stripped (test_seq_over_socketio checks it)."""
    out = []
    for r in raw_received(client):
        if event is None or r['name'] == event:
            args = [{k: v for k, v in a.items() if k != 'seq'} if isinstance(a, dict) else a for a in r['args']]
            out.append({**r, 'args': args})
    return out


def test_connection_refused_when_feature_disabled(app, keys):
    client = client_for(app)
    assert not client.is_connected(NS)


def test_worker_auth_round_trip_over_socketio(enabled, keys):
    client = client_for(enabled)
    assert client.is_connected(NS)
    client.emit('auth', {'key': keys['worker'], 'version': 'test'}, namespace=NS)
    [ok] = received(client, 'auth_ok')
    assert ok['args'][0] == {'role': 'worker', 'account': 'ThePahlos', 'external': False}


def test_bad_key_is_refused_and_disconnected(enabled):
    client = client_for(enabled)
    client.emit('auth', {'key': 'bad'}, namespace=NS)
    assert not client.is_connected(NS)  # the test client drops what it received on disconnect


def test_distributor_and_worker_order_result_round_trip_over_socketio(enabled, keys):
    from app.routes.restock_ws import get_relay
    relay = get_relay()
    relay.settings.put({'included': [1], 'suppliers': []}, 'admin')

    worker = client_for(enabled)
    worker.emit('auth', {'key': keys['worker']}, namespace=NS)
    worker.emit('msg', {'id': 'h1', 'to': 'armada', 'body': {'type': 'hello', 'nickname': 'x',
                                                              'characters': [char(1)]}}, namespace=NS)
    dist = client_for(enabled)
    dist.emit('auth', {'key': keys['dist']}, namespace=NS)
    received(worker)
    received(dist)

    dist.emit('msg', {'id': 'r1', 'to': 'armada', 'body': {'type': 'request_run'}}, namespace=NS)
    [start] = [r['args'][0] for r in received(dist, 'msg') if r['args'][0]['body']['type'] == 'start_run']
    assert start['body']['selection'] == {'cids': [1]}

    order = {'type': 'order', 'id': 'o1', 'order': {'type': 'pause'}}
    dist.emit('msg', {'id': 'o1', 'to': 'ThePahlos', 'body': order}, namespace=NS)
    [got] = [r['args'][0] for r in received(worker, 'msg')]
    assert got == {'id': 'o1', 'to': 'ThePahlos', 'from': 'distributor', 'body': order}

    worker.emit('msg', {'id': 'o1', 'to': 'distributor', 'body': {'type': 'result', 'id': 'o1', 'ok': True}},
                namespace=NS)
    [answer] = [r['args'][0] for r in received(dist, 'msg')]
    assert answer['from'] == 'ThePahlos' and answer['body']['ok'] is True

    dist.disconnect(namespace=NS)
    assert relay.job is None
    # The worker's own client is a possible distributor too: offline for the run's distributor, then online again.
    presence = [r['args'][0]['body'] for r in received(worker, 'msg')
                if r['args'][0]['body']['type'] == 'distributor_presence']
    assert presence[0] == {'type': 'distributor_presence', 'online': False}


def test_seq_over_socketio_numbers_every_event_in_order(enabled, keys):
    worker = client_for(enabled)
    worker.emit('auth', {'key': keys['friend']}, namespace=NS)  # a friend's client: worker only
    dist = client_for(enabled)
    dist.emit('auth', {'key': keys['dist']}, namespace=NS)
    got = [(r['name'], r['args'][0].get('seq')) for r in raw_received(worker)]
    assert got == [('auth_ok', 1), ('msg', 2), ('msg', 3)]
    seqs = [r['args'][0].get('seq') for r in raw_received(dist)]
    assert seqs == list(range(1, len(seqs) + 1)) and len(seqs) >= 2
