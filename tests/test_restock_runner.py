"""Quartermaster restock: RestockRunner, starting runs directly or unattended (launching the distributor)."""
import pytest

from restock_helpers import io, clock, relay, keys, connect, msg, char  # noqa: F401  (fixtures)

SETTINGS = {'targetTanks': 1000, 'targetKits': 500, 'overrides': {}, 'included': [1, 2], 'suppliers': [5],
            'meetingAetheryteId': 8, 'stepTimeoutMinutes': 5, 'gatherTimeoutMinutes': 30}


class Script:
    """A fake sleep: advances the clock, runs the actions that have become due and the per-sleep steps."""

    def __init__(self, clock):
        self.clock = clock
        self.actions = []   # (due time, action)
        self.steps = []     # run on every sleep

    def at(self, delay, action):
        self.actions.append((self.clock.t + delay, action))

    def __call__(self, seconds):
        self.clock.t += seconds
        for step in self.steps:
            step()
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


@pytest.fixture
def launcher(stored, io, keys, script):
    """
    Launcher l1 connected; on the next sleep answers each `status` with `launcher.status` and each `close` with
    `launcher.close` (None: never answers), noting whether restock mode had already been ended at that point.
    """
    connect(stored, 'l1', keys['launcher'])
    io.clear()

    class Launcher:
        status = {'ok': True, 'running': False}
        close = {'ok': True}
        answered = set()
        closed_in_restock_mode = []

    def answer():
        for p in io.events('l1', 'msg'):
            kind = p['body'].get('kind')
            if p['id'] in Launcher.answered or kind not in ('status', 'close'):
                continue
            Launcher.answered.add(p['id'])
            reply = Launcher.status if kind == 'status' else Launcher.close
            if kind == 'close':
                Launcher.closed_in_restock_mode.append(not _restock_ended_after(io, p['id']))
            if reply is not None:
                msg(stored, 'l1', 'armada', {'type': 'launcher_reply', **reply}, id=p['id'])
    script.steps.append(answer)
    return Launcher


def _restock_ended_after(io, id):
    """Whether a restock_end was sent to the launcher after the message with this id."""
    sent = [p for p in io.events('l1', 'msg')]
    index = next(i for i, p in enumerate(sent) if p['id'] == id)
    return any(p['body'].get('kind') == 'restock_end' for p in sent[index + 1:])


def launcher_commands(io, sid='l1'):
    return [(b['kind'], b.get('nickname')) for b in io.bodies(sid, 'launcher')]


def without_heartbeats(commands):
    return [c for c in commands if c[0] != 'heartbeat']


def launcher_ids(io, kind, sid='l1'):
    return [p['id'] for p in io.events(sid, 'msg') if p['body'].get('kind') == kind]


def answer_launch(stored, io, ok=True, error=None):
    body = {'type': 'launcher_reply', 'ok': ok, **({'error': error} if error else {})}
    msg(stored, 'l1', 'armada', body, id=launcher_ids(io, 'launch')[0])


def report(stored):
    msg(stored, 'd1', 'armada', {'type': 'run_report', 'kind': 'run', 'report': {'outcomes': []}})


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


def test_runner_launches_distributor_then_starts_and_closes_after(runner, stored, io, keys, script, launcher):
    statuses = []
    stored.on_status(lambda text, busy: statuses.append((text, busy)))

    def launcher_answers_and_distributor_connects():
        answer_launch(stored, io)
        connect(stored, 'd1', keys['dist'])
    script.at(20, launcher_answers_and_distributor_connects)

    ok, message = runner.start({1}, 'schedule:nightly', unattended=True)
    assert ok, message
    assert launcher_commands(io) == [('restock_begin', None), ('status', 'Main'), ('launch', 'Main'),
                                     ('restock_begin', None)]
    assert stored.job is not None and stored.job.reason == 'schedule:nightly'
    [start] = io.bodies('d1', 'start_run')
    assert start['selection'] == {'cids': [1]}
    assert ('Launching the distributor client (Main)', True) in statuses
    assert not runner.busy

    io.clear()
    report(stored)
    assert launcher_commands(io) == [('close', 'Main'), ('restock_end', None)]

    # A later job (not the runner's launch) does not close the client again.
    stored.begin_run({1}, 'manual:admin')
    io.clear()
    report(stored)
    assert launcher_commands(io) == [('restock_end', None)]


def test_runner_client_already_running_is_not_launched_or_closed(runner, stored, io, keys, script, launcher):
    launcher.status = {'ok': True, 'running': True}
    script.at(30, lambda: connect(stored, 'd1', keys['dist']))
    ok, _ = runner.start({1}, 'schedule:nightly', unattended=True)
    assert ok and stored.job is not None
    assert ('launch', 'Main') not in launcher_commands(io)
    io.clear()
    report(stored)
    assert launcher_commands(io) == [('restock_end', None)]


def test_runner_status_failed_launches_but_never_closes(runner, stored, io, keys, script, launcher):
    launcher.status = {'ok': False, 'error': 'busy'}

    def launched_and_connected():
        answer_launch(stored, io)
        connect(stored, 'd1', keys['dist'])
    script.at(20, launched_and_connected)
    runner.start({1}, 'schedule:nightly', unattended=True)
    assert ('launch', 'Main') in launcher_commands(io)
    io.clear()
    report(stored)
    assert launcher_commands(io) == [('restock_end', None)]


def test_runner_heartbeats_restock_mode_while_waiting(runner, stored, io, keys, script, launcher):
    script.at(150, lambda: connect(stored, 'd1', keys['dist']))
    ok, _ = runner.start({1}, 'schedule:nightly', unattended=True)
    assert ok
    assert [k for k, _ in launcher_commands(io)].count('heartbeat') == 2


def test_runner_distributor_never_connects_cleans_up_and_alerts(runner, stored, io, keys, script, clock, notes,
                                                                 launcher):
    script.at(5, lambda: answer_launch(stored, io))
    t0 = clock.t
    ok, message = runner.start({1}, 'schedule:nightly', unattended=True)
    assert ok  # the attempt started; it fails in the background
    assert clock.t - t0 <= 5 * 60 + 1
    commands = launcher_commands(io)
    assert commands[:3] == [('restock_begin', None), ('status', 'Main'), ('launch', 'Main')]
    assert without_heartbeats(commands)[-2:] == [('close', 'Main'), ('restock_end', None)]
    assert stored.job is None
    assert notes == [('Restock could not start: the distributor did not connect', 'warning')]
    assert stored.status == ('', False)
    assert not runner.busy


def test_runner_launcher_offline_fails_with_alert(runner, stored, io, keys, notes):
    ok, message = runner.start({1}, 'schedule:nightly', unattended=True)
    assert not ok and message == 'Restock could not start: launcher offline'
    assert notes == [('Restock could not start: launcher offline', 'warning')]
    assert stored.job is None


def test_runner_launch_refused_fails_without_closing(runner, stored, io, keys, script, notes, launcher):
    script.at(2, lambda: answer_launch(stored, io, ok=False, error='unknown'))
    runner.start({1}, 'schedule:nightly', unattended=True)
    assert launcher_commands(io) == [('restock_begin', None), ('status', 'Main'), ('launch', 'Main'),
                                     ('restock_end', None)]
    assert notes == [('Restock could not start: the launcher could not launch Main: unknown', 'warning')]


def test_runner_abort_while_waiting_cleans_up(runner, stored, io, keys, script, notes, launcher):
    script.at(10, lambda: runner.abort())
    runner.start({1}, 'schedule:nightly', unattended=True)
    assert without_heartbeats(launcher_commands(io))[-2:] == [('close', 'Main'), ('restock_end', None)]
    assert notes == [('Restock could not start: aborted', 'warning')]
    assert not runner.busy


def test_runner_abort_during_job_asks_distributor(runner, stored, io, keys):
    connect(stored, 'd1', keys['dist'])
    runner.start({1}, 'manual:admin')
    io.clear()
    assert runner.abort() is True
    assert io.bodies('d1') == [{'type': 'abort_run'}]


def test_runner_spawn_failure_resets_busy(stored, io, keys, script, clock, notes, launcher):
    from app.services.restock.runner import RestockRunner

    def failing_spawn(fn):
        raise RuntimeError('no greenlet')
    runner = RestockRunner(stored, sleep=script, clock=clock, spawn=failing_spawn,
                           notify=lambda message, severity='info': notes.append((message, severity)))
    ok, message = runner.start({1}, 'schedule:nightly', unattended=True)
    assert not ok and message.startswith('Restock could not start')
    assert not runner.busy
    assert len(notes) == 1


def test_runner_other_job_started_while_waiting_closes_after_that_job(runner, stored, io, keys, script, notes,
                                                                      launcher):
    def launched_connected_and_run_requested_in_game():
        answer_launch(stored, io)
        connect(stored, 'd1', keys['dist'])
        msg(stored, 'd1', 'armada', {'type': 'request_run'})
    script.at(20, launched_connected_and_run_requested_in_game)
    runner.start({1}, 'schedule:nightly', unattended=True)
    assert stored.job is not None and stored.job.reason == 'ingame'
    assert notes == []
    io.clear()
    report(stored)
    assert launcher_commands(io) == [('close', 'Main'), ('restock_end', None)]


def test_runner_close_answered_before_restock_end_after_run(runner, stored, io, keys, script, launcher):
    def launched_and_connected():
        answer_launch(stored, io)
        connect(stored, 'd1', keys['dist'])
    script.at(20, launched_and_connected)
    runner.start({1}, 'schedule:nightly', unattended=True)
    io.clear()
    report(stored)
    assert launcher_commands(io) == [('close', 'Main'), ('restock_end', None)]
    assert launcher.closed_in_restock_mode == [True]
    assert not runner.busy


def test_runner_close_answered_before_restock_end_after_failed_start(runner, stored, io, keys, script, launcher):
    script.at(5, lambda: answer_launch(stored, io))
    runner.start({1}, 'schedule:nightly', unattended=True)
    assert without_heartbeats(launcher_commands(io))[-2:] == [('close', 'Main'), ('restock_end', None)]
    assert launcher.closed_in_restock_mode == [True]


def test_runner_close_timeout_still_ends_restock_mode_and_alerts(runner, stored, io, keys, script, clock, notes,
                                                                 launcher):
    launcher.close = None

    def launched_and_connected():
        answer_launch(stored, io)
        connect(stored, 'd1', keys['dist'])
    script.at(20, launched_and_connected)
    runner.start({1}, 'schedule:nightly', unattended=True)
    io.clear()
    t0 = clock.t
    report(stored)
    assert launcher_commands(io) == [('close', 'Main'), ('restock_end', None)]
    assert 59 <= clock.t - t0 <= 61
    assert notes == [('Restock: the distributor client (Main) was not closed: no answer from the launcher',
                      'warning')]
    assert not runner.busy
