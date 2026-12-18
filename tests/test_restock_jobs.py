"""Quartermaster restock relay: job lifecycle, in-game requests and restock mode."""
import pytest

from restock_helpers import io, clock, relay, keys, connect, msg, char  # noqa: F401  (fixtures)

SETTINGS = {'targetTanks': 1000, 'targetKits': 500, 'included': [1, 2, 3, 9], 'suppliers': [5, 6]}


@pytest.fixture
def wired(relay, io, keys):
    """Accounts: ThePahlos cids 1,2,5 (5 = supplier); Other cid 3,6 (6 = supplier); FriendAcct (external) cid 9."""
    relay.accounts.put('ThePahlos', [char(1), char(2), char(5)])
    relay.accounts.put('Other', [char(3), char(6)])
    relay.accounts.put('FriendAcct', [char(9)])
    relay.settings.put(SETTINGS, 'admin')
    connect(relay, 'd1', keys['dist'])
    connect(relay, 'l1', keys['launcher'])
    connect(relay, 'w1', keys['worker'])
    io.clear()
    return relay


def launcher_kinds(io):
    return [b['kind'] for b in io.bodies('l1', 'launcher')]


def test_request_run_selects_included_on_non_external_accounts_only(wired, io):
    msg(wired, 'd1', 'armada', {'type': 'request_run'})
    [start] = io.bodies('d1', 'start_run')
    # A single distributor: one section, the stored settings as stored.
    assert start == {'type': 'start_run', 'selection': {'cids': [1, 2, 3]}, 'settings': SETTINGS,
                     'reason': 'ingame', 'section': {'index': 0, 'count': 1, 'last': True, 'nextOnSameClient': False}}
    assert wired.job.accounts == {'ThePahlos', 'Other'}
    assert wired.job.kind == 'run'


def test_suppliers_exclude_external_accounts(wired, io, keys):
    wired.settings.put({**SETTINGS, 'suppliers': [5, 9]}, 'admin')
    wired.begin_run({1}, 'manual:admin')
    assert wired.job.suppliers == {'ThePahlos'}


def test_begin_run_with_external_selection_includes_that_account(wired, io):
    job = wired.begin_run({1, 9}, 'manual:admin', include_external={'FriendAcct'})
    assert job.accounts == {'ThePahlos', 'FriendAcct'}
    assert job.suppliers == {'ThePahlos', 'Other'}


def test_request_run_while_job_active_is_denied(wired, io):
    wired.begin_run({1}, 'manual:admin')
    io.clear()
    msg(wired, 'd1', 'armada', {'type': 'request_run'})
    assert io.bodies('d1') == [{'type': 'request_denied', 'reason': 'A run or refresh is already in progress'}]


def test_request_run_without_settings_is_denied(relay, io, keys):
    connect(relay, 'd1', keys['dist'])
    io.clear()
    msg(relay, 'd1', 'armada', {'type': 'request_run'})
    assert io.bodies('d1') == [{'type': 'request_denied', 'reason': 'No restock settings stored'}]
    assert relay.job is None


def test_begin_run_without_distributor_is_rejected(relay, io, keys):
    from app.services.restock.relay import JobRejected
    relay.settings.put(SETTINGS, 'admin')
    with pytest.raises(JobRejected) as e:
        relay.begin_run({1}, 'manual:admin')
    assert e.value.reason == 'The distributor is not connected'


def test_begin_run_sends_restock_begin_before_start_run(wired, io):
    wired.begin_run({1}, 'schedule:nightly')
    order = [(sid, p['body']['type']) for sid, e, p in io.sent if e == 'msg']
    assert order == [('l1', 'launcher'), ('d1', 'start_run')]
    assert launcher_kinds(io) == ['restock_begin']


def test_begin_run_without_launcher_still_starts(wired, io):
    wired.on_disconnect('l1')
    io.clear()
    wired.begin_run({1}, 'manual:admin')
    assert io.bodies('d1', 'start_run')


def test_run_status_is_stored(wired, io):
    msg(wired, 'd1', 'armada', {'type': 'run_status', 'text': 'trading', 'busy': True})
    assert wired.status == ('trading', True)


def test_run_report_ends_job_and_sends_restock_end(wired, io):
    wired.begin_run({1}, 'manual:admin')
    io.clear()
    report = {'characters': []}
    msg(wired, 'd1', 'armada', {'type': 'run_report', 'kind': 'run', 'report': report})
    assert wired.job is None
    assert launcher_kinds(io) == ['restock_end']
    assert wired.last_report['kind'] == 'run'
    assert wired.last_report['report'] == report
    assert wired.last_report['reason'] == 'manual:admin'


def test_run_report_without_job_is_dropped(wired, io):
    msg(wired, 'd1', 'armada', {'type': 'run_report', 'kind': 'run', 'report': {}})
    assert wired.last_report is None
    assert launcher_kinds(io) == []


def test_distributor_disconnect_mid_job_ends_job_and_clears_pending(wired, io):
    wired.begin_run({1}, 'manual:admin')
    msg(wired, 'd1', 'ThePahlos', {'type': 'order', 'id': 'o1', 'order': {'type': 'pause'}}, id='o1')
    assert wired.pending
    io.clear()
    wired.on_disconnect('d1')
    assert wired.job is None
    assert wired.pending == {}
    assert launcher_kinds(io) == ['restock_end']
    # Offline first (a worker the run paused restores multi-mode); w1 is itself an own client, so online again.
    assert io.bodies('w1', 'distributor_presence')[0] == {'type': 'distributor_presence', 'online': False}


def test_heartbeat_sent_every_60_seconds_during_job_only(wired, io, clock):
    clock.t += 120
    wired.tick()
    assert launcher_kinds(io) == []
    wired.begin_run({1}, 'manual:admin')
    io.clear()
    clock.t += 59
    wired.tick()
    assert launcher_kinds(io) == []
    clock.t += 2
    wired.tick()
    assert launcher_kinds(io) == ['heartbeat']
    clock.t += 30
    wired.tick()
    assert launcher_kinds(io) == ['heartbeat']
    clock.t += 31
    wired.tick()
    assert launcher_kinds(io) == ['heartbeat', 'heartbeat']


def test_job_ended_after_6_hours_without_report(wired, io, clock):
    wired.begin_run({1}, 'manual:admin')
    clock.t += 6 * 3600 - 1
    wired.tick()
    assert wired.job is not None
    clock.t += 2
    wired.tick()
    assert wired.job is None
    assert 'restock_end' in launcher_kinds(io)


def test_launcher_connecting_mid_job_gets_restock_begin(wired, io, keys):
    wired.on_disconnect('l1')
    wired.begin_run({1}, 'manual:admin')
    io.clear()
    connect(wired, 'l2', keys['launcher'])
    assert [b['kind'] for b in io.bodies('l2', 'launcher')] == ['restock_begin']


def test_launcher_refusing_restock_begin_is_logged_not_forwarded(wired, io):
    wired.begin_run({1}, 'manual:admin')
    [envelope] = [p for p in io.events('l1', 'msg')]
    io.clear()
    msg(wired, 'l1', 'armada', {'type': 'launcher_reply', 'ok': False, 'error': 'busy'}, id=envelope['id'])
    assert io.events('d1') == []
    assert envelope['id'] not in wired.pending


def test_abort_sends_abort_run_and_keeps_job_until_report(wired, io):
    assert wired.abort('manual:admin') is False
    wired.begin_run({1}, 'manual:admin')
    io.clear()
    assert wired.abort('manual:admin') is True
    assert io.bodies('d1') == [{'type': 'abort_run'}]
    assert wired.job is not None


def test_request_abort_from_distributor(wired, io):
    wired.begin_run({1}, 'manual:admin')
    io.clear()
    msg(wired, 'd1', 'armada', {'type': 'request_abort'})
    assert io.bodies('d1') == [{'type': 'abort_run'}]


def test_refresh_defaults_to_launcher_accounts(wired, io):
    msg(wired, 'l1', 'armada', {'type': 'accounts', 'accounts': ['ThePahlos', 'Other']}, id='a1')
    io.clear()
    msg(wired, 'd1', 'armada', {'type': 'request_refresh'})
    assert wired.job.kind == 'refresh'
    assert wired.job.accounts == {'ThePahlos', 'Other'}
    assert io.bodies('d1', 'start_refresh') == [{'type': 'start_refresh', 'accounts': None}]
    assert launcher_kinds(io) == ['restock_begin']


def test_refresh_with_accounts_limits_job(wired, io):
    msg(wired, 'd1', 'armada', {'type': 'request_refresh', 'accounts': ['Other']})
    assert wired.job.accounts == {'Other'}
    assert io.bodies('d1', 'start_refresh') == [{'type': 'start_refresh', 'accounts': ['Other']}]


def test_refresh_with_invalid_accounts_is_denied(wired, io):
    msg(wired, 'd1', 'armada', {'type': 'request_refresh', 'accounts': 'Other'})
    assert wired.job is None
    assert io.bodies('d1', 'request_denied')


def test_start_run_carries_supplier_estimates_when_armada_has_stock(wired, io):
    wired.supplier_stock = lambda: {5: {'fcId': 'fc', 'fcCredits': 1000, 'kitsWithRetainers': 50}}
    wired.begin_run({1}, 'manual:admin')
    [start] = io.bodies('d1', 'start_run')
    assert {e['cid'] for e in start['supplierStock']} == {5, 6}
    five = next(e for e in start['supplierStock'] if e['cid'] == 5)
    assert five['tanks'] >= 10 and five['kits'] >= 50


def test_start_run_still_sent_when_supplier_stock_fails(wired, io):
    def broken():
        raise RuntimeError('db down')
    wired.supplier_stock = broken
    wired.begin_run({1}, 'manual:admin')
    [start] = io.bodies('d1', 'start_run')
    assert 'supplierStock' not in start


def test_revoked_external_key_no_longer_makes_its_account_a_friend(wired, io, keys):
    from app import db
    from app.models.restock import RestockKey
    friend = RestockKey.query.filter_by(account='FriendAcct').one()
    friend.revoke()
    db.session.add(RestockKey.create('Friend own', 'worker', 'FriendAcct', False, 'admin')[0])
    db.session.commit()
    msg(wired, 'd1', 'armada', {'type': 'request_run'})
    assert 'FriendAcct' in wired.job.accounts
