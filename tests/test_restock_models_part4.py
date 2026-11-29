"""Run history and schedule models, and the optional distributor settings fields."""
from datetime import datetime

from app.models.restock import RestockRun, RestockScheduleEntry
from app.services.restock.settings import settings_error


def _settings(**extra):
    base = {'targetTanks': 1000, 'targetKits': 100, 'overrides': {}, 'included': [], 'suppliers': [],
            'meetingAetheryteId': 8, 'stepTimeoutMinutes': 5, 'gatherTimeoutMinutes': 10}
    base.update(extra)
    return base


def _report(outcomes, stopped=None):
    return {'outcomes': outcomes, 'stoppedReason': stopped}


def test_run_record_totals_from_outcomes(db):
    report = _report([
        {'cid': 1, 'tanksBefore': 100, 'tanksAfter': 600, 'kitsBefore': 10, 'kitsAfter': 40},
        {'cid': 2, 'tanksBefore': 500, 'tanksAfter': 300, 'kitsBefore': 5, 'kitsAfter': 25},   # tanks negative
        {'cid': 3, 'tanksBefore': 0, 'tanksAfter': 50, 'kitsBefore': 30, 'kitsAfter': 20},     # kits negative
    ])
    started = datetime(2026, 1, 2, 3, 4, 5)
    run = RestockRun.record('run', 'manual', started, report)
    db.session.commit()
    assert run.id is not None
    assert (run.kind, run.reason, run.started_at) == ('run', 'manual', started)
    assert run.ended_at is not None
    assert run.characters == 3
    assert run.tanks_given == 550
    assert run.kits_given == 50
    assert run.stopped_reason is None
    assert RestockRun.query.count() == 1


def test_run_record_stopped_reason(db):
    run = RestockRun.record('refresh', 'schedule', datetime(2026, 1, 1), _report([], 'distributor left'))
    db.session.commit()
    assert run.stopped_reason == 'distributor left'
    assert (run.characters, run.tanks_given, run.kits_given) == (0, 0, 0)


def test_schedule_entry_validation(db):
    good = {'name': 'Nightly', 'enabled': True, 'days': [4, 0, 0], 'time': '03:30', 'mode': 'included'}
    entry, error = RestockScheduleEntry.from_dict(good)
    assert error is None
    assert entry.to_dict()['days'] == [0, 4]
    assert entry.to_dict()['time'] == '03:30'

    for bad_day in ([7], [-1], ['1'], [True], 'mon', []):
        entry, error = RestockScheduleEntry.from_dict({**good, 'days': bad_day})
        assert entry is None and 'days' in error

    for bad_time in ('24:00', '3:30', '12:60', 'noon', None, 1230):
        entry, error = RestockScheduleEntry.from_dict({**good, 'time': bad_time})
        assert entry is None and 'time' in error

    entry, error = RestockScheduleEntry.from_dict({**good, 'mode': 'weird'})
    assert entry is None and 'mode' in error

    entry, error = RestockScheduleEntry.from_dict({**good, 'name': '  '})
    assert entry is None and 'name' in error

    # forecast mode needs forecast_days >= 1
    for missing in (None, 0, -2, 'x', True):
        entry, error = RestockScheduleEntry.from_dict({**good, 'mode': 'forecast', 'forecast_days': missing})
        assert entry is None and 'forecast_days' in error
    entry, error = RestockScheduleEntry.from_dict({**good, 'mode': 'forecast', 'forecast_days': 3})
    assert error is None and entry.to_dict()['forecast_days'] == 3

    # forecast_days on included mode is ignored
    entry, error = RestockScheduleEntry.from_dict({**good, 'forecast_days': 5})
    assert error is None and entry.to_dict()['forecast_days'] is None

    db.session.add(entry)
    db.session.commit()
    assert entry.to_dict()['id'] == entry.id


def test_settings_accept_optional_distributor_fields():
    assert settings_error(_settings()) is None
    assert settings_error(_settings(distributorCid=0, distributorName='Aya Tsukino@Cactuar')) is None
    assert settings_error(_settings(distributorCid=None, distributorName=None)) is None


def test_settings_reject_bad_distributor_fields():
    for bad in (-1, '5', 1.5, True):
        assert 'distributorCid' in settings_error(_settings(distributorCid=bad))
    for bad in (5, ['a'], True):
        assert 'distributorName' in settings_error(_settings(distributorName=bad))
