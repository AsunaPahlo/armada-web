"""Quartermaster restock: regressions for the final review's Important findings."""
import pytest

from restock_helpers import io, clock, relay, keys, connect, msg, char  # noqa: F401  (fixtures)

SETTINGS = {'included': [1, 3, 9], 'suppliers': [5]}


@pytest.fixture
def wired(relay, io, keys):
    """ThePahlos cids 1,5 (5 supplier); FriendAcct (external) cid 9."""
    relay.accounts.put('ThePahlos', [char(1), char(5)])
    relay.accounts.put('FriendAcct', [char(9)])
    relay.settings.put(SETTINGS, 'admin')
    connect(relay, 'd1', keys['dist'])
    connect(relay, 'l1', keys['launcher'])
    connect(relay, 'w1', keys['worker'])
    connect(relay, 'f1', keys['friend'])
    io.clear()
    return relay


# --- Finding 1: the launcher never receives commands about external accounts ---

@pytest.mark.parametrize('kind', ['launch', 'close', 'status'])
def test_launcher_command_for_external_account_is_dropped_even_in_job(wired, io, kind):
    wired.begin_run({1, 9}, 'manual:admin', include_external={'FriendAcct'})
    io.clear()
    msg(wired, 'd1', 'launcher', {'type': 'launcher', 'kind': kind, 'nickname': 'FriendAcct'}, id='c1')
    assert io.events('l1') == []


def test_refresh_naming_external_account_is_denied(wired, io):
    msg(wired, 'd1', 'armada', {'type': 'request_refresh', 'accounts': ['ThePahlos', 'FriendAcct']})
    assert wired.job is None
    assert io.bodies('d1', 'request_denied') == [
        {'type': 'request_denied', 'reason': 'External accounts cannot be refreshed: FriendAcct'}]


def test_default_refresh_scope_excludes_external_accounts(wired, io):
    msg(wired, 'l1', 'armada', {'type': 'accounts', 'accounts': ['ThePahlos', 'FriendAcct']}, id='a1')
    wired.begin_refresh(None, 'manual:admin')
    assert wired.job.accounts == {'ThePahlos'}


# --- Finding 2: external accounts join a run only when explicitly selected ---

def test_external_worker_claiming_owner_cid_is_rejected(wired, io):
    msg(wired, 'f1', 'armada', {'type': 'chars', 'characters': [char(9), char(1)]})
    assert wired.accounts.all()['FriendAcct'] == [char(9)]
    assert io.bodies('d1', 'account_update') == []


def test_owner_workers_may_report_a_cid_another_owner_account_had(wired, io, keys):
    connect(wired, 'w2', keys['worker2'])
    msg(wired, 'w2', 'armada', {'type': 'chars', 'characters': [char(1)]})
    assert wired.accounts.all()['Other'] == [char(1)]


def test_begin_run_leaves_external_accounts_out_unless_included(wired, io):
    job = wired.begin_run({1, 9}, 'manual:admin')
    assert job.accounts == {'ThePahlos'}
    assert job.selection == {1}


def test_begin_run_includes_external_account_when_asked(wired, io):
    job = wired.begin_run({1, 9}, 'manual:admin', include_external={'FriendAcct'})
    assert job.accounts == {'ThePahlos', 'FriendAcct'}
    assert io.bodies('d1', 'start_run')[0]['selection'] == {'cids': [1, 9]}


def test_order_to_external_account_not_selected_is_dropped(wired, io):
    wired.begin_run({1}, 'ingame')
    io.clear()
    msg(wired, 'd1', 'FriendAcct', {'type': 'order', 'id': 'o1', 'order': {'type': 'pause'}}, id='o1')
    assert io.events('f1') == []


# --- Finding 3: client address and limiter memory ---

def test_trusted_proxy_uses_last_forwarded_entry():
    from app.routes.restock_ws import client_ip
    trusted = ['127.0.0.1/32', '172.16.0.0/12']
    assert client_ip('127.0.0.1', 'spoofed, 203.0.113.7', trusted) == '203.0.113.7'
    assert client_ip('172.18.0.1', '203.0.113.7', trusted) == '203.0.113.7'


def test_untrusted_peer_ignores_forwarded_header():
    from app.routes.restock_ws import client_ip
    assert client_ip('198.51.100.4', '10.0.0.1', ['127.0.0.1/32']) == '198.51.100.4'
    assert client_ip('127.0.0.1', '', ['127.0.0.1/32']) == '127.0.0.1'
    assert client_ip(None, 'x', ['127.0.0.1/32']) == '?'


def test_trusted_proxies_config_default_and_parse(monkeypatch):
    from app.config import trusted_proxies
    monkeypatch.delenv('ARMADA_TRUSTED_PROXIES', raising=False)
    assert trusted_proxies() == ['127.0.0.1/32', '::1/128']
    monkeypatch.setenv('ARMADA_TRUSTED_PROXIES', '172.16.0.0/12, 10.0.0.5')
    assert trusted_proxies() == ['172.16.0.0/12', '10.0.0.5']


def test_rate_limiter_prune_forgets_expired_ips():
    from app.services.restock.ratelimit import AuthRateLimiter
    t = [0.0]
    rl = AuthRateLimiter(clock=lambda: t[0])
    for i in range(100):
        rl.fail(f'10.0.0.{i}')
    assert rl.tracked() == 100
    t[0] = 61.0
    rl.prune()
    assert rl.tracked() == 0


def test_relay_tick_prunes_the_limiter(relay, io, clock):
    relay.on_connect('x', '9.9.9.9')
    relay.on_auth('x', {'key': 'bad'})
    clock.t += 61
    relay.tick()
    assert relay._limiter.tracked() == 0
