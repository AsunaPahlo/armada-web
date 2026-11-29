"""Shared fakes and fixtures for the restock relay tests."""
import pytest


class FakeIo:
    """Records what the relay emits and which sids it disconnects."""

    def __init__(self):
        self.sent = []          # (sid, event, payload without 'seq')
        self.seqs = []          # (sid, event, seq or None) in emit order
        self.dropped = []       # sids disconnected by the relay
        self.relay = None

    def emit(self, sid, event, payload):
        payload = dict(payload)
        self.seqs.append((sid, event, payload.pop('seq', None)))
        self.sent.append((sid, event, payload))

    def seq_of(self, sid):
        return [seq for s, _, seq in self.seqs if s == sid]

    def disconnect(self, sid):
        self.dropped.append(sid)
        if self.relay is not None:
            self.relay.on_disconnect(sid)

    def events(self, sid, event=None):
        return [p for s, e, p in self.sent if s == sid and (event is None or e == event)]

    def bodies(self, sid, body_type=None):
        return [p['body'] for p in self.events(sid, 'msg')
                if body_type is None or p['body'].get('type') == body_type]

    def clear(self):
        self.sent.clear()
        self.seqs.clear()


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def io():
    return FakeIo()


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def relay(db, io, clock):
    from app.services.restock.relay import RestockRelay
    from app.services.restock.stores import AccountStore, SettingsStore
    from app.services.restock.ratelimit import AuthRateLimiter
    r = RestockRelay(io.emit, io.disconnect, AccountStore(), SettingsStore(),
                     AuthRateLimiter(clock=clock), clock=clock)
    io.relay = r
    return r


@pytest.fixture
def keys(db):
    """Plaintext keys by label."""
    from app.models.restock import RestockKey
    spec = {
        'worker': ('Worker A', 'worker', 'ThePahlos', False),
        'worker2': ('Worker B', 'worker', 'Other', False),
        'friend': ('Friend', 'worker', 'FriendAcct', True),
        'dist': ('Distributor', 'distributor', 'Main', False),
        'dist2': ('Distributor 2', 'distributor', 'Main2', False),
        'launcher': ('Launcher', 'launcher', '', False),
    }
    out = {}
    for label, (name, role, account, external) in spec.items():
        key, plain = RestockKey.create(name, role, account, external, 'admin')
        db.session.add(key)
        out[label] = plain
    db.session.commit()
    return out


def connect(relay, sid, key, ip='10.0.0.1'):
    relay.on_connect(sid, ip)
    relay.on_auth(sid, {'key': key, 'version': 'test'})


def msg(relay, sid, to, body, id='m1'):
    relay.on_msg(sid, {'id': id, 'to': to, 'body': body})


def char(cid, name='Char', world='Alpha'):
    return {'cid': cid, 'name': name, 'homeWorld': world, 'currentWorld': world,
            'ceruleum': 0, 'repairKits': 0, 'hasSubmarines': True}
