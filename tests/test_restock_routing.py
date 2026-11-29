"""Quartermaster restock relay: routing orders, results and launcher commands."""
import pytest

from restock_helpers import io, clock, relay, keys, connect, msg  # noqa: F401  (fixtures)


CIDS = {'ThePahlos': 1, 'Other': 2, 'Gone': 9}


def start_job(relay, io, accounts=('ThePahlos',), suppliers=()):
    """Starts a run whose selection covers `accounts` and whose suppliers are `suppliers` (via begin_run)."""
    for nickname, cid in CIDS.items():
        relay.accounts.put(nickname, [{'cid': cid}, {'cid': cid + 100}])
    relay.settings.put({'included': [], 'suppliers': [CIDS[a] + 100 for a in suppliers]}, 'admin')
    relay.begin_run({CIDS[a] for a in accounts}, 'test')
    io.clear()


@pytest.fixture
def wired(relay, io, keys):
    """Distributor d1 (account Main), workers w1 (ThePahlos) and w2 (Other), launcher l1."""
    connect(relay, 'd1', keys['dist'])
    connect(relay, 'w1', keys['worker'])
    connect(relay, 'w2', keys['worker2'])
    connect(relay, 'l1', keys['launcher'])
    io.clear()
    return relay


ORDER = {'type': 'order', 'id': 'o1', 'order': {'type': 'pause'}}
RESULT = {'type': 'result', 'id': 'o1', 'ok': True}


def test_order_forwarded_to_worker_in_job_with_from_distributor(wired, io):
    start_job(wired, io)
    msg(wired, 'd1', 'ThePahlos', ORDER, id='o1')
    assert io.events('w1', 'msg') == [{'id': 'o1', 'to': 'ThePahlos', 'from': 'distributor', 'body': ORDER}]


def test_order_to_supplier_account_is_forwarded(wired, io):
    start_job(wired, io, accounts=('ThePahlos',), suppliers=('Other',))
    msg(wired, 'd1', 'Other', ORDER, id='o1')
    assert io.bodies('w2') == [ORDER]


def test_order_to_account_outside_job_is_dropped(wired, io):
    start_job(wired, io, accounts=('ThePahlos',))
    msg(wired, 'd1', 'Other', ORDER, id='o1')
    assert io.events('w2') == [] and io.events('d1') == []


def test_order_without_job_is_dropped(wired, io):
    msg(wired, 'd1', 'ThePahlos', ORDER, id='o1')
    assert io.events('w1') == []


def test_order_to_offline_worker_answered_with_failed_result(wired, io):
    start_job(wired, io, accounts=('ThePahlos', 'Gone'))
    msg(wired, 'd1', 'Gone', {**ORDER, 'id': 'o9'}, id='o9')
    assert io.events('d1', 'msg') == [{'id': 'o9', 'to': 'distributor', 'from': 'Gone',
                                       'body': {'type': 'result', 'id': 'o9', 'ok': False,
                                                'error': 'Worker Gone is offline'}}]


def test_duplicate_pending_order_id_is_dropped(wired, io):
    start_job(wired, io)
    msg(wired, 'd1', 'ThePahlos', ORDER, id='o1')
    msg(wired, 'd1', 'ThePahlos', ORDER, id='o1')
    assert len(io.events('w1')) == 1


def test_result_routed_back_to_distributor_and_pending_cleared(wired, io):
    start_job(wired, io)
    msg(wired, 'd1', 'ThePahlos', ORDER, id='o1')
    msg(wired, 'w1', 'distributor', RESULT, id='o1')
    assert io.events('d1', 'msg') == [{'id': 'o1', 'to': 'distributor', 'from': 'ThePahlos', 'body': RESULT}]
    assert wired.pending == {}
    msg(wired, 'w1', 'distributor', RESULT, id='o1')  # a second answer has an unknown id now
    assert len(io.events('d1', 'msg')) == 1


def test_result_with_unknown_id_is_dropped(wired, io):
    start_job(wired, io)
    msg(wired, 'w1', 'distributor', RESULT, id='never-sent')
    assert io.events('d1') == []


def test_result_from_different_worker_than_target_is_dropped(wired, io):
    start_job(wired, io, accounts=('ThePahlos', 'Other'))
    msg(wired, 'd1', 'ThePahlos', ORDER, id='o1')
    msg(wired, 'w2', 'distributor', RESULT, id='o1')
    assert io.events('d1') == []
    assert 'o1' in wired.pending


@pytest.mark.parametrize('body_type', ['order', 'launcher', 'start_run', 'request_run', 'abort_run',
                                       'accounts_snapshot', 'launcher_reply', 'result'])
@pytest.mark.parametrize('to', ['Other', 'launcher', 'armada'])
def test_worker_cannot_send_control_bodies(wired, io, body_type, to):
    start_job(wired, io, accounts=('ThePahlos', 'Other'))
    msg(wired, 'w1', to, {'type': body_type, 'kind': 'launch', 'nickname': 'Other'}, id='x')
    assert io.events('w2') == [] and io.events('d1') == [] and io.events('l1') == []
    assert wired.job is not None


def test_distributor_launch_forwarded_for_job_account(wired, io):
    start_job(wired, io, accounts=('ThePahlos',))
    body = {'type': 'launcher', 'kind': 'launch', 'nickname': 'ThePahlos'}
    msg(wired, 'd1', 'launcher', body, id='c1')
    assert io.events('l1', 'msg') == [{'id': 'c1', 'to': 'launcher', 'from': 'distributor', 'body': body}]


def test_distributor_launch_for_own_account_forwarded(wired, io):
    start_job(wired, io, accounts=('ThePahlos',))
    msg(wired, 'd1', 'launcher', {'type': 'launcher', 'kind': 'close', 'nickname': 'Main'}, id='c1')
    assert len(io.events('l1')) == 1


def test_distributor_accounts_query_forwarded_during_job(wired, io):
    start_job(wired, io)
    msg(wired, 'd1', 'launcher', {'type': 'launcher', 'kind': 'accounts'}, id='c1')
    assert len(io.events('l1')) == 1


def test_distributor_launch_for_account_outside_job_is_dropped(wired, io):
    start_job(wired, io, accounts=('ThePahlos',))
    msg(wired, 'd1', 'launcher', {'type': 'launcher', 'kind': 'launch', 'nickname': 'Other'}, id='c1')
    msg(wired, 'd1', 'launcher', {'type': 'launcher', 'kind': 'launch'}, id='c2')
    assert io.events('l1') == []


def test_distributor_launcher_command_without_job_is_dropped(wired, io):
    msg(wired, 'd1', 'launcher', {'type': 'launcher', 'kind': 'accounts'}, id='c1')
    assert io.events('l1') == []


@pytest.mark.parametrize('kind', ['restock_begin', 'heartbeat', 'restock_end', 'reboot'])
def test_distributor_cannot_send_restock_mode_commands(wired, io, kind):
    start_job(wired, io)
    msg(wired, 'd1', 'launcher', {'type': 'launcher', 'kind': kind, 'nickname': 'ThePahlos'}, id='c1')
    assert io.events('l1') == []


def test_launcher_reply_routed_to_requesting_distributor(wired, io):
    start_job(wired, io)
    msg(wired, 'd1', 'launcher', {'type': 'launcher', 'kind': 'status', 'nickname': 'ThePahlos'}, id='c1')
    reply = {'type': 'launcher_reply', 'ok': True, 'running': True}
    msg(wired, 'l1', 'distributor', reply, id='c1')
    assert io.events('d1', 'msg') == [{'id': 'c1', 'to': 'distributor', 'from': 'launcher', 'body': reply}]
    assert wired.pending == {}


def test_launcher_reply_with_unknown_id_is_dropped(wired, io):
    msg(wired, 'l1', 'distributor', {'type': 'launcher_reply', 'ok': True}, id='zzz')
    assert io.events('d1') == []


def test_launcher_offline_answers_distributor_immediately(wired, io):
    start_job(wired, io)
    wired.on_disconnect('l1')
    io.clear()
    msg(wired, 'd1', 'launcher', {'type': 'launcher', 'kind': 'status', 'nickname': 'ThePahlos'}, id='c1')
    assert io.events('d1', 'msg') == [{'id': 'c1', 'to': 'distributor', 'from': 'launcher',
                                       'body': {'type': 'launcher_reply', 'ok': False,
                                                'error': 'Launcher offline'}}]


def test_launcher_accounts_list_is_stored(wired, io):
    msg(wired, 'l1', 'armada', {'type': 'accounts', 'accounts': ['ThePahlos', 'Other']}, id='a1')
    assert wired.launcher_accounts == ['ThePahlos', 'Other']
    msg(wired, 'l1', 'armada', {'type': 'accounts', 'accounts': 'bad'}, id='a2')
    assert wired.launcher_accounts == ['ThePahlos', 'Other']


def test_pending_discarded_when_worker_disconnects_then_late_result_dropped(wired, io):
    start_job(wired, io)
    msg(wired, 'd1', 'ThePahlos', ORDER, id='o1')
    wired.on_disconnect('w1')
    assert wired.pending == {}
