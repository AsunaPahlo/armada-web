"""Quartermaster restock: RestockRunner, starting runs directly or unattended (launching the distributor)."""
import pytest

from restock_helpers import io, clock, relay, keys, connect, msg, char  # noqa: F401  (fixtures)

SETTINGS = {'targetTanks': 1000, 'targetKits': 500, 'overrides': {}, 'included': [1, 2], 'suppliers': [5],
            'meetingAetheryteId': 8, 'stepTimeoutMinutes': 5, 'gatherTimeoutMinutes': 30}


class Script:
    """A fake sleep: advances the clock and runs the actions that have become due."""

    def __init__(self, clock):
        self.clock = clock
        self.actions = []   # (due time, action)
        self.slept = 0.0

    def at(self, delay, action):
        self.actions.append((self.clock.t + delay, action))

    def __call__(self, seconds):
        self.clock.t += seconds
        self.slept += seconds
        for due, action in [a for a in self.actions if a[0] <= self.clock.t]:
            self.actions.remove((due, action))
            action()


@pytest.fixture
def stored(relay, keys, db):
    """Settings stored, ThePahlos (cids 1, 2, 5) reported; only the 'dist' distributor key (account Main) live."""
    from app.models.restock import RestockKey
    RestockKey.query.filter_by(account='Main2').one().revoke()
    db.session.commit()
    relay.accounts.put('ThePahlos', [char(1), char(2), char(5)])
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


def launcher_commands(io, sid='l1'):
    return [(b['kind'], b.get('nickname')) for b in io.bodies(sid, 'launcher')]


def launcher_ids(io, kind, sid='l1'):
    return [p['id'] for p in io.events(sid, 'msg') if p['body'].get('kind') == kind]


def test_runner_starts_directly_when_distributor_connected(runner, stored, io, keys):
    connect(stored, 'd1', keys['dist'])
    connect(stored, 'l1', keys['launcher'])
    io.clear()
    ok, message = runner.start({1}, 'manual:admin', unattended=True)
    assert ok, message
    assert stored.job is not None and stored.job.reason == 'manual:admin'
    assert io.bodies('d1', 'start_run')
    assert launcher_commands(io) == [('restock_begin', None)]


def test_runner_without_distributor_and_not_unattended_is_refused(runner, stored, io, keys):
    connect(stored, 'l1', keys['launcher'])
    io.clear()
    ok, message = runner.start({1}, 'manual:admin')
    assert not ok and message == 'The distributor is not connected'
    assert launcher_commands(io) == []


def test_runner_refuses_while_job_active(runner, stored, io, keys):
    connect(stored, 'd1', keys['dist'])
    stored.begin_run({1}, 'manual:admin')
    ok, message = runner.start({2}, 'schedule:nightly', unattended=True)
    assert not ok and message == 'A run or refresh is already in progress'


def test_runner_launches_distributor_then_starts_and_closes_after(runner, stored, io, keys, script, clock):
    statuses = []
    stored.on_status(lambda text, busy: statuses.append((text, busy)))
    connect(stored, 'l1', keys['launcher'])
    io.clear()

    def launcher_answers_and_distributor_connects():
        [launch_id] = launcher_ids(io, 'launch')
        msg(stored, 'l1', 'armada', {'type': 'launcher_reply', 'ok': True}, id=launch_id)
        connect(stored, 'd1', keys['dist'])
    script.at(20, launcher_answers_and_distributor_connects)

    ok, message = runner.start({1}, 'schedule:nightly', unattended=True)
    assert ok, message
    assert launcher_commands(io) == [('restock_begin', None), ('launch', 'Main'), ('restock_begin', None)]
    assert stored.job is not None and stored.job.reason == 'schedule:nightly'
    [start] = io.bodies('d1', 'start_run')
    assert start['selection'] == {'cids': [1]}
    assert ('Launching the distributor client (Main)', True) in statuses
    assert not runner.busy

    io.clear()
    msg(stored, 'd1', 'armada', {'type': 'run_report', 'kind': 'run', 'report': {'outcomes': []}})
    assert launcher_commands(io) == [('close', 'Main'), ('restock_end', None)]

    # A later job (not the runner's launch) does not close the client again.
    stored.begin_run({1}, 'manual:admin')
    io.clear()
    msg(stored, 'd1', 'armada', {'type': 'run_report', 'kind': 'run', 'report': {'outcomes': []}})
    assert launcher_commands(io) == [('restock_end', None)]


def test_runner_heartbeats_restock_mode_while_waiting(runner, stored, io, keys, script):
    connect(stored, 'l1', keys['launcher'])
    io.clear()
    script.at(150, lambda: connect(stored, 'd1', keys['dist']))
    ok, _ = runner.start({1}, 'schedule:nightly', unattended=True)
    assert ok
    assert [k for k, _ in launcher_commands(io)].count('heartbeat') == 2


def test_runner_distributor_never_connects_cleans_up_and_alerts(runner, stored, io, keys, script, clock, notes):
    connect(stored, 'l1', keys['launcher'])
    io.clear()
    script.at(5, lambda: msg(stored, 'l1', 'armada', {'type': 'launcher_reply', 'ok': True},
                             id=launcher_ids(io, 'launch')[0]))
    t0 = clock.t
    ok, message = runner.start({1}, 'schedule:nightly', unattended=True)
    assert ok  # the attempt started; it fails in the background
    assert clock.t - t0 <= 5 * 60 + 1
    commands = launcher_commands(io)
    assert commands[:2] == [('restock_begin', None), ('launch', 'Main')]
    assert commands[-2:] == [('close', 'Main'), ('restock_end', None)]
    assert stored.job is None
    assert notes == [('Restock could not start: the distributor did not connect', 'warning')]
    assert stored.status == ('', False)
    assert not runner.busy


def test_runner_launcher_offline_fails_with_alert(runner, stored, io, keys, notes):
    ok, message = runner.start({1}, 'schedule:nightly', unattended=True)
    assert not ok and message == 'Restock could not start: launcher offline'
    assert notes == [('Restock could not start: launcher offline', 'warning')]
    assert stored.job is None


def test_runner_launch_refused_fails_without_closing(runner, stored, io, keys, script, notes):
    connect(stored, 'l1', keys['launcher'])
    io.clear()
    script.at(2, lambda: msg(stored, 'l1', 'armada', {'type': 'launcher_reply', 'ok': False, 'error': 'unknown'},
                             id=launcher_ids(io, 'launch')[0]))
    runner.start({1}, 'schedule:nightly', unattended=True)
    assert launcher_commands(io) == [('restock_begin', None), ('launch', 'Main'), ('restock_end', None)]
    assert notes == [('Restock could not start: the launcher could not launch Main: unknown', 'warning')]


def test_runner_abort_while_waiting_cleans_up(runner, stored, io, keys, script, notes):
    connect(stored, 'l1', keys['launcher'])
    io.clear()
    script.at(10, lambda: runner.abort())
    runner.start({1}, 'schedule:nightly', unattended=True)
    assert launcher_commands(io)[-2:] == [('close', 'Main'), ('restock_end', None)]
    assert notes == [('Restock could not start: aborted', 'warning')]
    assert not runner.busy


def test_runner_abort_during_job_asks_distributor(runner, stored, io, keys):
    connect(stored, 'd1', keys['dist'])
    runner.start({1}, 'manual:admin')
    io.clear()
    assert runner.abort() is True
    assert io.bodies('d1') == [{'type': 'abort_run'}]
