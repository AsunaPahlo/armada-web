"""Quartermaster restock: the runner launches and closes each run section's distributor client."""
import pytest

from restock_helpers import io, clock, relay, keys, connect, msg, char  # noqa: F401  (fixtures)
from test_restock_runner import Script, launcher_commands, launcher_ids, without_heartbeats

EU_DIST = {'cid': 7, 'name': 'Eu Dist@Moogle', 'account': 'Main'}
NA_DIST = {'cid': 8, 'name': 'Na Dist@Gilgamesh', 'account': 'Main2'}
SETTINGS = {'targetTanks': 1000, 'targetKits': 500, 'overrides': {}, 'included': [10, 20], 'suppliers': [],
            'meetingAetheryteId': 8, 'stepTimeoutMinutes': 5, 'gatherTimeoutMinutes': 30,
            'distributors': [EU_DIST, NA_DIST]}


@pytest.fixture
def stored(relay):
    relay.accounts.put('ThePahlos', [char(10, 'Eu Alt', 'Moogle')])
    relay.accounts.put('Other', [char(20, 'Na Alt', 'Gilgamesh')])
    relay.settings.put(SETTINGS, 'admin')
    return relay


@pytest.fixture
def notes():
    return []


@pytest.fixture
def script(clock):
    return Script(clock)


@pytest.fixture
def runner(stored, script, clock, notes):
    from app.services.restock.runner import RestockRunner
    return RestockRunner(stored, sleep=script, clock=clock, spawn=lambda fn: fn(),
                         notify=lambda message, severity='info': notes.append((message, severity)))


@pytest.fixture
def launcher(stored, io, keys, script):
    """Launcher l1: answers `status` (not running) and `close` (ok) on the next sleep."""
    connect(stored, 'l1', keys['launcher'])
    io.clear()
    answered = set()

    def answer():
        for p in io.events('l1', 'msg'):
            kind = p['body'].get('kind')
            if p['id'] in answered or kind not in ('status', 'close'):
                continue
            answered.add(p['id'])
            reply = {'ok': True, 'running': False} if kind == 'status' else {'ok': True}
            msg(stored, 'l1', 'armada', {'type': 'launcher_reply', **reply}, id=p['id'])
    script.steps.append(answer)


def outcome(cid, name):
    return {'cid': cid, 'nameWorld': name, 'tanksBefore': 0, 'kitsBefore': 0, 'tanksAfter': 1000,
            'kitsAfter': 500, 'skipReason': None}


def report(stored, sid, outcomes, id='r1'):
    msg(stored, sid, 'armada', {'type': 'run_report', 'kind': 'run', 'report': {'outcomes': outcomes}}, id=id)


def test_runner_launches_later_section_client_and_closes_after(runner, stored, io, keys, script, launcher):
    connect(stored, 'd1', keys['dist'])
    ok, message = runner.start({10, 20}, 'manual:admin')
    assert ok, message

    def na_client_connects():
        msg(stored, 'l1', 'armada', {'type': 'launcher_reply', 'ok': True}, id=launcher_ids(io, 'launch')[0])
        connect(stored, 'd2', keys['dist2'])
    script.at(15, na_client_connects)
    report(stored, 'd1', [outcome(10, 'Eu Alt@Moogle')])

    assert ('launch', 'Main2') in launcher_commands(io)
    [start] = io.bodies('d2', 'start_run')
    assert start['selection'] == {'cids': [20]} and start['section']['last'] is True
    assert not runner.busy

    io.clear()
    report(stored, 'd2', [outcome(20, 'Na Alt@Gilgamesh')], id='r2')
    assert without_heartbeats(launcher_commands(io)) == [('close', 'Main2'), ('restock_end', None)]
    assert stored.last_report['report']['stoppedReason'] is None


def test_runner_later_section_launch_refused_skips_section(runner, stored, io, keys, script, launcher, notes):
    connect(stored, 'd1', keys['dist'])
    runner.start({10, 20}, 'manual:admin')

    def launch_refused():
        msg(stored, 'l1', 'armada', {'type': 'launcher_reply', 'ok': False, 'error': 'Unknown account Main2'},
            id=launcher_ids(io, 'launch')[0])
    script.at(5, launch_refused)
    report(stored, 'd1', [outcome(10, 'Eu Alt@Moogle')])

    assert stored.job is None
    outcomes = {o['cid']: o['skipReason'] for o in stored.last_report['report']['outcomes']}
    assert outcomes[10] is None
    assert outcomes[20].startswith('distributor client unavailable: the launcher could not launch Main2')
    assert launcher_commands(io).count(('restock_end', None)) == 1
    assert ('close', 'Main2') not in launcher_commands(io)
    assert any('section 2' in n for n, _ in notes)


def test_runner_section_client_never_connects_is_closed_and_skipped(runner, stored, io, keys, script, launcher):
    connect(stored, 'd1', keys['dist'])
    runner.start({10, 20}, 'manual:admin')
    report(stored, 'd1', [outcome(10, 'Eu Alt@Moogle')])  # Main2 never connects: the step timeout runs out

    assert stored.job is None
    outcomes = {o['cid']: o['skipReason'] for o in stored.last_report['report']['outcomes']}
    assert outcomes[20] == 'distributor client unavailable: the distributor did not connect'
    assert ('close', 'Main2') in launcher_commands(io)


def test_runner_unattended_launches_first_distributors_account(runner, stored, io, keys, script, launcher):
    def eu_connects():
        msg(stored, 'l1', 'armada', {'type': 'launcher_reply', 'ok': True}, id=launcher_ids(io, 'launch')[0])
        connect(stored, 'd1', keys['dist'])
    script.at(10, eu_connects)
    ok, message = runner.start({10, 20}, 'schedule:nightly', unattended=True)
    assert ok, message
    assert launcher_commands(io)[:3] == [('restock_begin', None), ('status', 'Main'), ('launch', 'Main')]
    assert io.bodies('d1', 'start_run')[0]['selection'] == {'cids': [10]}


def test_runner_unattended_launches_first_sections_account(runner, stored, io, keys, script, launcher):
    # Only an NA alt: the run's one section is the NA distributor's, though EU is listed first.
    def na_connects():
        msg(stored, 'l1', 'armada', {'type': 'launcher_reply', 'ok': True}, id=launcher_ids(io, 'launch')[0])
        connect(stored, 'd2', keys['dist2'])
    script.at(10, na_connects)
    ok, message = runner.start({20}, 'schedule:nightly', unattended=True)
    assert ok, message
    assert ('launch', 'Main2') in launcher_commands(io) and ('launch', 'Main') not in launcher_commands(io)
    assert io.bodies('d2', 'start_run')[0]['selection'] == {'cids': [20]}
