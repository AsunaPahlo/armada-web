"""Quartermaster restock: a run split into sections, one per distributor character, run one after another."""
import pytest

from restock_helpers import io, clock, relay, keys, connect, msg, char  # noqa: F401  (fixtures)

EU_DIST = {'cid': 7, 'name': 'Eu Dist@Moogle', 'account': 'Main'}
NA_DIST = {'cid': 8, 'name': 'Na Dist@Gilgamesh', 'account': 'Main2'}
SETTINGS = {'targetTanks': 3000, 'targetKits': 1500, 'overrides': {}, 'included': [10, 20], 'suppliers': [],
            'meetingAetheryteId': 8, 'stepTimeoutMinutes': 5, 'gatherTimeoutMinutes': 30,
            'distributors': [EU_DIST, NA_DIST]}


def outcome(cid, name, skip=None):
    return {'cid': cid, 'nameWorld': name, 'tanksBefore': 0, 'kitsBefore': 0, 'tanksAfter': 3000,
            'kitsAfter': 1500, 'skipReason': skip}


@pytest.fixture
def two(relay, io, keys):
    """An EU alt (10, on ThePahlos) and an NA alt (20, on Other); EU and NA distributors connected; launcher up."""
    relay.settings.put(SETTINGS, 'admin')
    relay.accounts.put('ThePahlos', [char(10, 'Eu Alt', 'Moogle')])
    relay.accounts.put('Other', [char(20, 'Na Alt', 'Gilgamesh')])
    connect(relay, 'l1', keys['launcher'])
    connect(relay, 'd1', keys['dist'])
    connect(relay, 'd2', keys['dist2'])
    io.clear()
    return relay


def starts(io, sid):
    return io.bodies(sid, 'start_run')


def report(relay, sid, outcomes, stopped=None, gave=None, id='r1'):
    body = {'outcomes': outcomes, 'stoppedReason': stopped}
    if gave is not None:
        body['suppliersGave'] = gave
    msg(relay, sid, 'armada', {'type': 'run_report', 'kind': 'run', 'report': body}, id=id)


def launcher_kinds(io):
    return [b.get('kind') for b in io.bodies('l1', 'launcher')]


def test_two_sections_run_in_order_and_combine(two, io):
    two.begin_run([10, 20], 'manual')
    first = starts(io, 'd1')
    assert len(first) == 1 and starts(io, 'd2') == []
    assert first[0]['selection'] == {'cids': [10]}
    assert first[0]['section'] == {'index': 0, 'count': 2, 'last': False, 'nextOnSameClient': False}

    report(two, 'd1', [outcome(10, 'Eu Alt@Moogle')])
    second = starts(io, 'd2')
    assert len(second) == 1 and second[0]['selection'] == {'cids': [20]}
    assert second[0]['section'] == {'index': 1, 'count': 2, 'last': True, 'nextOnSameClient': False}
    assert two.job is not None

    report(two, 'd2', [outcome(20, 'Na Alt@Gilgamesh')], id='r2')
    assert two.job is None
    combined = two.last_report['report']
    assert [o['cid'] for o in combined['outcomes']] == [10, 20]
    assert combined['stoppedReason'] is None
    assert [s['distributor'] for s in combined['sections']] == ['Eu Dist@Moogle', 'Na Dist@Gilgamesh']
    assert launcher_kinds(io).count('restock_end') == 1


def test_section_settings_name_its_distributor(two, io):
    two.begin_run([10, 20], 'manual')
    assert starts(io, 'd1')[0]['settings']['distributorCid'] == 7
    assert starts(io, 'd1')[0]['settings']['distributorName'] == 'Eu Dist@Moogle'
    report(two, 'd1', [outcome(10, 'Eu Alt@Moogle')])
    assert starts(io, 'd2')[0]['settings']['distributorCid'] == 8


def test_next_on_same_client_flag(relay, io, keys):
    same = {'cid': 9, 'name': 'Other Na@Faerie', 'account': 'Main'}
    relay.settings.put({**SETTINGS, 'distributors': [EU_DIST, same]}, 'admin')
    relay.accounts.put('ThePahlos', [char(10, 'Eu Alt', 'Moogle')])
    relay.accounts.put('Other', [char(20, 'Na Alt', 'Gilgamesh')])
    connect(relay, 'd1', keys['dist'])
    relay.begin_run([10, 20], 'manual')
    assert starts(io, 'd1')[0]['section'] == {'index': 0, 'count': 2, 'last': False, 'nextOnSameClient': True}
    report(relay, 'd1', [outcome(10, 'Eu Alt@Moogle')])
    second = starts(io, 'd1')[1]
    assert second['section']['nextOnSameClient'] is False and second['settings']['distributorCid'] == 9


def test_abort_skips_later_sections(two, io):
    two.begin_run([10, 20], 'manual')
    assert two.abort('manual')
    assert {'type': 'abort_run'} in io.bodies('d1')
    report(two, 'd1', [outcome(10, 'Eu Alt@Moogle', 'aborted')], stopped='aborted')
    assert starts(io, 'd2') == []
    combined = two.last_report['report']
    assert combined['stoppedReason'] == 'aborted'
    assert {o['cid']: o['skipReason'] for o in combined['outcomes']} == {10: 'aborted', 20: 'not reached'}


def test_section_distributor_disconnect_moves_on(two, io):
    two.begin_run([10, 20], 'manual')
    two.on_disconnect('d1')
    assert len(starts(io, 'd2')) == 1
    report(two, 'd2', [outcome(20, 'Na Alt@Gilgamesh')], id='r2')
    combined = two.last_report['report']
    assert {o['cid']: o['skipReason'] for o in combined['outcomes']} == {10: 'not reached', 20: None}
    assert combined['sections'][0]['stoppedReason'] == 'the distributor disconnected'


def test_unreachable_recorded_without_section(two, io):
    two.accounts.put('ThePahlos', [char(10, 'Eu Alt', 'Moogle'), char(30, 'Jp Alt', 'Tonberry')])
    two.begin_run([10, 20, 30], 'manual')
    assert 30 not in starts(io, 'd1')[0]['selection']['cids']
    assert two.progress['outcomes'][30]['skipReason'] == 'no distributor can meet this character'


def test_supplier_estimates_reduced_between_sections(two, io):
    two.supplier_stock = lambda: {}
    import app.services.restock.selection as selection
    original = selection.supplier_estimates
    selection.supplier_estimates = lambda own, cids, stock: [{'cid': 99, 'tanks': 1000, 'kits': 100}]
    try:
        two.begin_run([10, 20], 'manual')
    finally:
        selection.supplier_estimates = original
    assert starts(io, 'd1')[0]['supplierStock'] == [{'cid': 99, 'tanks': 1000, 'kits': 100}]
    report(two, 'd1', [outcome(10, 'Eu Alt@Moogle')], gave=[{'cid': 99, 'tanks': 300, 'kits': 40}])
    assert starts(io, 'd2')[0]['supplierStock'] == [{'cid': 99, 'tanks': 700, 'kits': 60}]
    report(two, 'd2', [outcome(20, 'Na Alt@Gilgamesh')], id='r2')
    assert two.last_report['report']['suppliersGave'] == [{'cid': 99, 'tanks': 300, 'kits': 40}]


def test_single_distributor_start_run_unchanged(relay, io, keys):
    relay.settings.put({k: v for k, v in SETTINGS.items() if k != 'distributors'}, 'admin')
    relay.accounts.put('ThePahlos', [char(10, 'Eu Alt', 'Moogle'), char(20, 'Na Alt', 'Gilgamesh')])
    connect(relay, 'd1', keys['dist'])
    relay.begin_run([10, 20], 'manual')
    start = starts(io, 'd1')[0]
    # Every alt goes to the one distributor, which plans reachability itself, as before.
    assert start['selection'] == {'cids': [10, 20]}
    assert start['section'] == {'index': 0, 'count': 1, 'last': True, 'nextOnSameClient': False}
    assert set(start) == {'type', 'selection', 'settings', 'reason', 'section'}
    report(relay, 'd1', [outcome(10, 'Eu Alt@Moogle'), outcome(20, 'Na Alt@Gilgamesh', 'unreachable world')])
    assert relay.job is None
    assert [o['cid'] for o in relay.last_report['report']['outcomes']] == [10, 20]


def test_plan_appends_across_sections(two, io):
    two.begin_run([10, 20], 'manual')
    planned = lambda cid, name: {'cid': cid, 'nameWorld': name, 'account': 'x', 'needTanks': 1, 'needKits': 1}
    msg(two, 'd1', 'armada', {'type': 'run_plan', 'characters': [planned(10, 'Eu Alt@Moogle')]}, id='p1')
    report(two, 'd1', [outcome(10, 'Eu Alt@Moogle')])
    msg(two, 'd2', 'armada', {'type': 'run_plan', 'characters': [planned(20, 'Na Alt@Gilgamesh')]}, id='p2')
    assert [p['cid'] for p in two.progress['plan']] == [10, 20]
    assert [s['state'] for s in two.progress['sections']] == ['done', 'running']
    assert two.progress['section'] == 1


def test_report_from_other_distributor_dropped(two, io):
    two.begin_run([10, 20], 'manual')
    report(two, 'd2', [outcome(20, 'Na Alt@Gilgamesh')])
    assert starts(io, 'd2') == [] and two.job is not None


def test_section_without_client_and_launcher_hook_is_skipped(two, io):
    two.on_disconnect('d2')
    two.begin_run([10, 20], 'manual')
    report(two, 'd1', [outcome(10, 'Eu Alt@Moogle')])
    combined = two.last_report['report']
    assert {o['cid']: o['skipReason'] for o in combined['outcomes']} == {
        10: None, 20: 'distributor client not connected'}


def test_section_client_needed_hook_then_start(two, io, keys):
    calls = []
    two.section_client_needed = lambda job, index, account: calls.append((job.id, index, account))
    two.on_disconnect('d2')
    job = two.begin_run([10, 20], 'manual')
    report(two, 'd1', [outcome(10, 'Eu Alt@Moogle')])
    assert calls == [(job.id, 1, 'Main2')]
    assert two.progress['sections'][1]['state'] == 'launching'
    connect(two, 'd2b', keys['dist2'])  # the launched client connects
    assert two.start_section(job.id, 1)
    assert len(starts(io, 'd2b')) == 1


def test_abort_while_section_client_launching_ends_run(two, io):
    two.section_client_needed = lambda job, index, account: None
    two.on_disconnect('d2')
    job = two.begin_run([10, 20], 'manual')
    report(two, 'd1', [outcome(10, 'Eu Alt@Moogle')])
    assert two.abort('manual')
    assert two.job is None
    assert two.last_report['report']['stoppedReason'] == 'aborted'
    assert not two.start_section(job.id, 1)


def test_disconnect_keeps_outcomes_already_streamed(two, io):
    two.begin_run([10, 20], 'manual')
    msg(two, 'd1', 'armada', {'type': 'run_outcome', 'outcome': outcome(10, 'Eu Alt@Moogle')}, id='o1')
    two.on_disconnect('d1')
    report(two, 'd2', [outcome(20, 'Na Alt@Gilgamesh')], id='r2')
    combined = two.last_report['report']
    by = {o['cid']: o for o in combined['outcomes']}
    assert by[10]['skipReason'] is None and by[10]['tanksAfter'] == 3000
    assert [o['cid'] for o in combined['outcomes']].count(10) == 1
    assert two.progress['outcomes'][10]['skipReason'] is None
