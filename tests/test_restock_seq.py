"""Quartermaster restock: every server->client event carries a per-connection `seq` (1, 2, 3, ...)."""
from restock_helpers import io, clock, relay, keys, connect, char  # noqa: F401  (fixtures)


def test_every_event_to_a_connection_is_numbered_from_one(relay, io, keys):
    connect(relay, 'w1', keys['friend'])          # auth_ok, distributor_presence (a friend's client: worker only)
    connect(relay, 'd1', keys['dist'])            # dist: auth_ok, snapshot (settings when stored); w1: presence online
    assert io.seq_of('w1') == [1, 2, 3]
    assert [e for s, e, _ in io.seqs if s == 'w1'] == ['auth_ok', 'msg', 'msg']
    d1 = io.seq_of('d1')
    assert len(d1) >= 2 and d1 == list(range(1, len(d1) + 1))


def test_auth_failed_carries_seq(relay, io):
    connect(relay, 'x', 'nope')
    assert io.seqs == [('x', 'auth_failed', 1)]


def test_seq_is_per_connection_and_restarts_for_a_new_sid(relay, io, keys):
    connect(relay, 'w1', keys['worker'])
    connect(relay, 'w2', keys['worker'])          # replaces w1; w2 starts again at 1
    assert io.seq_of('w2')[0] == 1
    assert io.seq_of('w2') == list(range(1, len(io.seq_of('w2')) + 1))


def test_seq_counter_is_dropped_on_disconnect(relay, io, keys):
    connect(relay, 'w1', keys['friend'])
    relay.on_disconnect('w1')
    assert 'w1' not in relay._conns
    relay.on_connect('w1', '1.2.3.4')             # a reused sid is a new connection
    relay.on_auth('w1', {'key': keys['friend']})
    assert io.seq_of('w1')[-2:] == [1, 2]
