"""Quartermaster restock: the live run progress (run_plan / run_outcome / run_status log) and its push to the page."""
from datetime import datetime

import pytest

from restock_helpers import io, clock, relay, keys, connect, msg, char  # noqa: F401  (fixtures)

SETTINGS = {'targetTanks': 1000, 'targetKits': 500, 'included': [1, 2, 3], 'suppliers': [5]}
BIG = 18014398509481985

PLAN = [{'cid': 1, 'nameWorld': 'Kamui Clay@Alpha', 'account': 'ThePahlos', 'needTanks': 2400, 'needKits': 300},
        {'cid': BIG, 'nameWorld': 'Mira Vale@Odin', 'account': 'ThePahlos', 'needTanks': 100, 'needKits': 0}]


def outcome(cid=1, name='Kamui Clay@Alpha', skip=None, **counts):
    return {'cid': cid, 'nameWorld': name, 'tanksBefore': counts.get('tb', 100), 'kitsBefore': counts.get('kb', 0),
            'tanksAfter': counts.get('ta', 2500), 'kitsAfter': counts.get('ka', 300), 'skipReason': skip}


@pytest.fixture
def wired(relay, io, keys):
    relay.accounts.put('ThePahlos', [char(1), char(BIG), char(5)])
    relay.settings.put(SETTINGS, 'admin')
    connect(relay, 'd1', keys['dist'])
    connect(relay, 'w1', keys['worker'])
    io.clear()
    return relay


@pytest.fixture
def running(wired):
    wired.begin_run({1, BIG}, 'manual:Asuna')
    return wired


def status(relay, text, busy=True, id='s'):
    msg(relay, 'd1', 'armada', {'type': 'run_status', 'text': text, 'busy': busy}, id=id)


# --- relay ---

def test_no_progress_before_any_job(wired):
    assert wired.progress is None


def test_begin_run_starts_progress(running):
    p = running.progress
    assert (p['jobId'], p['kind'], p['reason']) == (running.job.id, 'run', 'manual:Asuna')
    assert p['plan'] == [] and p['outcomes'] == {} and p['log'] == []
    assert p['ended'] is False and p['endedAt'] is None
    assert p['startedAt'].endswith('Z')
    datetime.fromisoformat(p['startedAt'][:-1])


def test_run_plan_and_outcome_are_stored(running):
    msg(running, 'd1', 'armada', {'type': 'run_plan', 'characters': PLAN})
    msg(running, 'd1', 'armada', {'type': 'run_outcome', 'outcome': outcome()}, id='m2')
    msg(running, 'd1', 'armada', {'type': 'run_outcome',
                                   'outcome': outcome(BIG, 'Mira Vale@Odin', skip='client unavailable: x')}, id='m3')
    p = running.progress
    assert p['plan'] == PLAN
    assert p['outcomes'] == {1: outcome(), BIG: outcome(BIG, 'Mira Vale@Odin', skip='client unavailable: x')}


def test_plan_and_outcome_from_a_worker_are_dropped(running):
    msg(running, 'w1', 'armada', {'type': 'run_plan', 'characters': PLAN})
    msg(running, 'w1', 'armada', {'type': 'run_outcome', 'outcome': outcome()}, id='m2')
    assert running.progress['plan'] == [] and running.progress['outcomes'] == {}


def test_plan_and_outcome_outside_a_job_are_dropped(wired):
    msg(wired, 'd1', 'armada', {'type': 'run_plan', 'characters': PLAN})
    msg(wired, 'd1', 'armada', {'type': 'run_outcome', 'outcome': outcome()}, id='m2')
    assert wired.progress is None


def test_plan_and_outcome_after_the_job_ended_are_dropped(running):
    msg(running, 'd1', 'armada', {'type': 'run_report', 'kind': 'run', 'report': {'outcomes': []}})
    msg(running, 'd1', 'armada', {'type': 'run_plan', 'characters': PLAN}, id='m2')
    msg(running, 'd1', 'armada', {'type': 'run_outcome', 'outcome': outcome()}, id='m3')
    assert running.progress['plan'] == [] and running.progress['outcomes'] == {}


@pytest.mark.parametrize('characters', [
    None, 'x', [None], [{**PLAN[0], 'cid': -1}], [{**PLAN[0], 'cid': 2 ** 64}], [{**PLAN[0], 'cid': '1'}],
    [{**PLAN[0], 'cid': True}], [{**PLAN[0], 'nameWorld': 3}], [{**PLAN[0], 'account': None}],
    [{**PLAN[0], 'needTanks': -1}], [{**PLAN[0], 'needKits': 1.5}], [{k: v for k, v in PLAN[0].items() if k != 'needKits'}],
])
def test_malformed_run_plan_is_dropped(running, characters):
    msg(running, 'd1', 'armada', {'type': 'run_plan', 'characters': characters})
    assert running.progress['plan'] == []


@pytest.mark.parametrize('bad', [
    None, [], {**outcome(), 'cid': -1}, {**outcome(), 'cid': 'x'}, {**outcome(), 'nameWorld': None},
    {**outcome(), 'tanksAfter': -5}, {**outcome(), 'kitsBefore': '1'}, {**outcome(), 'skipReason': 5},
    {k: v for k, v in outcome().items() if k != 'tanksBefore'},
])
def test_malformed_run_outcome_is_dropped(running, bad):
    msg(running, 'd1', 'armada', {'type': 'run_outcome', 'outcome': bad})
    assert running.progress['outcomes'] == {}


def test_run_status_appends_timestamped_log_lines_without_consecutive_duplicates(running):
    status(running, 'ThePahlos / launching client')
    status(running, 'ThePahlos / launching client', id='s2')
    status(running, 'ThePahlos / Kamui Clay@Alpha / receiving', id='s3')
    status(running, 'ThePahlos / launching client', id='s4')
    log = running.progress['log']
    assert [e['text'] for e in log] == ['ThePahlos / launching client', 'ThePahlos / Kamui Clay@Alpha / receiving',
                                        'ThePahlos / launching client']
    assert all(e['at'].endswith('Z') for e in log)


def test_log_keeps_the_newest_500_lines(running):
    for i in range(510):
        status(running, f'line {i}', id=f's{i}')
    log = running.progress['log']
    assert len(log) == 500 and log[0]['text'] == 'line 10' and log[-1]['text'] == 'line 509'


def test_progress_is_kept_after_the_job_ends_and_reset_on_the_next(running, keys):
    msg(running, 'd1', 'armada', {'type': 'run_plan', 'characters': PLAN})
    status(running, 'working')
    first = running.progress['jobId']
    msg(running, 'd1', 'armada', {'type': 'run_report', 'kind': 'run', 'report': {'outcomes': []}}, id='m9')
    p = running.progress
    assert p['ended'] is True and p['endedAt'].endswith('Z')
    assert p['plan'] == PLAN and p['log'][0]['text'] == 'working' and p['jobId'] == first

    running.begin_refresh(None, 'manual:Asuna')
    p = running.progress
    assert p['jobId'] == running.job.id != first and p['kind'] == 'refresh'
    assert p['plan'] == [] and p['log'] == [] and p['ended'] is False


def test_progress_ends_when_the_distributor_disconnects(running):
    running.on_disconnect('d1')
    assert running.progress['ended'] is True
    assert running.progress['stoppedReason'] == 'the distributor disconnected'


def test_outcome_for_a_character_not_in_the_plan_is_kept(running):
    msg(running, 'd1', 'armada', {'type': 'run_plan', 'characters': PLAN[:1]})
    msg(running, 'd1', 'armada', {'type': 'run_outcome',
                                   'outcome': outcome(BIG, 'Mira Vale@Odin', skip='no submarines')}, id='m2')
    assert running.progress['outcomes'][BIG]['skipReason'] == 'no submarines'


def test_report_stopped_reason_is_kept_in_progress(running):
    assert running.progress['stoppedReason'] is None
    status(running, 'distributor login failed')
    msg(running, 'd1', 'armada', {'type': 'run_report', 'kind': 'run',
                                   'report': {'outcomes': [], 'stoppedReason': 'distributor login failed'}}, id='m2')
    p = running.progress
    assert p['ended'] is True and p['plan'] == [] and p['stoppedReason'] == 'distributor login failed'
    assert p['log'][0]['text'] == 'distributor login failed'


def test_finished_report_leaves_no_stopped_reason(running):
    msg(running, 'd1', 'armada', {'type': 'run_report', 'kind': 'run',
                                   'report': {'outcomes': [], 'stoppedReason': None}})
    assert running.progress['stoppedReason'] is None


def test_progress_hook_called_on_every_change(running):
    seen = []
    running.on_progress(lambda progress: seen.append(progress))
    msg(running, 'd1', 'armada', {'type': 'run_plan', 'characters': PLAN})
    msg(running, 'd1', 'armada', {'type': 'run_outcome', 'outcome': outcome()}, id='m2')
    status(running, 'x')
    msg(running, 'd1', 'armada', {'type': 'run_report', 'kind': 'run', 'report': {'outcomes': []}}, id='m3')
    assert len(seen) == 4 and seen[-1]['ended'] is True


def test_page_progress_uses_string_cids(running):
    from app.services.restock.relay import page_progress
    assert page_progress(None) is None
    msg(running, 'd1', 'armada', {'type': 'run_plan', 'characters': PLAN})
    msg(running, 'd1', 'armada', {'type': 'run_outcome', 'outcome': outcome(BIG, 'Mira Vale@Odin')}, id='m2')
    page = page_progress(running.progress)
    assert [c['cid'] for c in page['plan']] == ['1', str(BIG)]
    assert page['outcomes'] == {str(BIG): {**outcome(BIG, 'Mira Vale@Odin'), 'cid': str(BIG)}}
    assert running.progress['plan'][0]['cid'] == 1  # the stored progress is untouched


# --- throttled push ---

class FakeTimer:
    def __init__(self):
        self.t = 0.0
        self.scheduled = []

    def clock(self):
        return self.t

    def schedule(self, wait, fn):
        self.scheduled.append((wait, fn))


def test_progress_pusher_throttles_to_two_per_second_and_sends_the_last_state():
    from app.routes.restock_ws import ProgressPusher
    timer, sent, state = FakeTimer(), [], {'n': 0}
    pusher = ProgressPusher(sent.append, lambda: dict(state), timer.schedule, clock=timer.clock)
    pusher()
    assert sent == [{'n': 0}]
    timer.t = 0.1
    state['n'] = 1
    pusher()
    state['n'] = 2
    pusher()
    assert sent == [{'n': 0}] and len(timer.scheduled) == 1
    wait, flush = timer.scheduled.pop()
    assert wait == pytest.approx(0.4)
    timer.t = 0.5
    flush()
    assert sent == [{'n': 0}, {'n': 2}]
    timer.t = 1.2
    state['n'] = 3
    pusher()
    assert sent[-1] == {'n': 3} and timer.scheduled == []


# --- page and API ---

def _admin_socket(app, role='admin'):
    from app import socketio
    from test_restock_admin import _login
    client = app.test_client()
    _login(client, app, role=role)
    return socketio.test_client(app, flask_test_client=client)


def test_restock_progress_is_emitted_to_restock_admins(app, db, keys):
    app.config['RESTOCK_ENABLED'] = True
    from app.routes.restock_ws import get_relay
    relay = get_relay()
    relay.accounts.put('ThePahlos', [char(1), char(BIG)])
    relay.settings.put(SETTINGS, 'admin')
    connect(relay, 'd1', keys['dist'])
    sock = _admin_socket(app)
    sock.emit('join_restock')
    sock.get_received()
    with relay.lock:
        relay.begin_run({1, BIG}, 'manual:Asuna')
        msg(relay, 'd1', 'armada', {'type': 'run_plan', 'characters': PLAN})
    events = [r['args'][0] for r in sock.get_received() if r['name'] == 'restock_progress']
    assert events, 'no restock_progress event'
    progress = events[-1]['progress']
    assert progress['jobId'] == relay.job.id
    assert [c['cid'] for c in progress['plan']] == ['1', str(BIG)]


def test_restock_progress_not_sent_to_other_clients(app, db, keys):
    app.config['RESTOCK_ENABLED'] = True
    from app.routes.restock_ws import get_relay
    relay = get_relay()
    relay.settings.put(SETTINGS, 'admin')
    connect(relay, 'd1', keys['dist'])
    sock = _admin_socket(app, role='readonly')
    sock.emit('join_restock')
    sock.get_received()
    relay.begin_refresh(None, 'manual:Asuna')
    assert [r for r in sock.get_received() if r['name'] == 'restock_progress'] == []


def test_state_api_includes_progress_with_string_cids(app, client, db, keys):
    app.config['RESTOCK_ENABLED'] = True
    from app.routes.restock_ws import get_relay
    from test_restock_pages import _login
    _login(client)
    assert client.get('/restock/api/state').get_json()['progress'] is None
    relay = get_relay()
    relay.accounts.put('ThePahlos', [char(1), char(BIG)])
    relay.settings.put(SETTINGS, 'admin')
    connect(relay, 'd1', keys['dist'])
    relay.begin_run({1, BIG}, 'manual:Asuna')
    msg(relay, 'd1', 'armada', {'type': 'run_plan', 'characters': PLAN})
    msg(relay, 'd1', 'armada', {'type': 'run_outcome', 'outcome': outcome(BIG, 'Mira Vale@Odin')}, id='m2')
    progress = client.get('/restock/api/state').get_json()['progress']
    assert progress['reason'] == 'manual:Asuna'
    assert [c['cid'] for c in progress['plan']] == ['1', str(BIG)]
    assert list(progress['outcomes']) == [str(BIG)] and progress['outcomes'][str(BIG)]['cid'] == str(BIG)


def test_restock_page_renders_the_progress_card(app, client, db):
    app.config['RESTOCK_ENABLED'] = True
    from test_restock_pages import _login
    _login(client)
    page = client.get('/restock/').get_data(as_text=True)
    assert 'id="restock-progress"' in page and 'id="progress-log"' in page and 'id="progress-rows"' in page


def test_progress_page_includes_sections(running):
    from app.services.restock.relay import page_progress
    page = page_progress(running.progress)
    # A single section with no distributor named: the run is as before (whoever is logged in distributes).
    assert page['sections'] == [{'name': None, 'account': None, 'cids': 2, 'state': 'running',
                                 'stoppedReason': None}]
    assert page['section'] == 0
