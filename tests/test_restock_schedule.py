"""Quartermaster restock: RestockScheduler (one cron job per enabled schedule entry, fire rules)."""
import logging
from datetime import datetime

import pytest

from restock_helpers import io, clock, relay, keys, connect, msg, char  # noqa: F401  (fixtures)

SETTINGS = {'targetTanks': 1000, 'targetKits': 500, 'overrides': {}, 'included': [1, 2], 'suppliers': [5],
            'meetingAetheryteId': 8, 'stepTimeoutMinutes': 5, 'gatherTimeoutMinutes': 30}


def row(cid, **over):
    base = {'account': 'A', 'external': False, 'online': True, 'cid': cid, 'name': f'C{cid}', 'homeWorld': 'Alpha',
            'region': 'EU', 'ceruleum': 0, 'repairKits': 0, 'hasSubmarines': True, 'included': True,
            'supplier': False, 'targetTanks': 1000, 'targetKits': 500, 'tankLevel': 'critical',
            'kitLevel': 'critical'}
    base.update(over)
    return base


class FakeRunner:
    def __init__(self, result=(True, 'Run started')):
        self.busy = False
        self.calls = []
        self.result = result

    def start(self, cids, reason, include_external=frozenset(), unattended=False):
        self.calls.append({'cids': set(cids), 'reason': reason, 'include_external': include_external,
                           'unattended': unattended})
        return self.result

    def start_upkeep(self, reason, unattended=False):
        self.calls.append({'upkeep': True, 'reason': reason, 'unattended': unattended})
        return self.result


def entry(db, name='Nightly', days=(0, 2), time='03:30', mode='included', forecast_days=None, enabled=True):
    from app.models.restock import RestockScheduleEntry
    e = RestockScheduleEntry(name=name, enabled=enabled, days_csv=','.join(str(d) for d in days), time=time,
                             mode=mode, forecast_days=forecast_days)
    db.session.add(e)
    db.session.commit()
    return e


def make(app, runner=None, rows=(), fc=None):
    from apscheduler.schedulers.background import BackgroundScheduler
    from app.services.restock.schedule import RestockScheduler
    aps = BackgroundScheduler()  # never started
    runner = runner or FakeRunner()
    return RestockScheduler(aps, runner, lambda: list(rows), lambda: fc or {}, app=app), aps, runner


def test_sync_creates_one_job_per_enabled_entry(app, db):
    a = entry(db, 'A', days=(0, 2), time='03:30')
    entry(db, 'B', enabled=False)
    sched, aps, _ = make(app)
    sched.sync()
    jobs = aps.get_jobs()
    assert [j.id for j in jobs] == [f'restock-{a.id}']
    job = jobs[0]
    assert job.misfire_grace_time == 60 and job.coalesce is True
    fields = {f.name: str(f) for f in job.trigger.fields}
    assert fields['day_of_week'] == 'mon,wed'
    assert (fields['hour'], fields['minute']) == ('3', '30')


def test_sync_removes_deleted_and_disabled_entries(app, db):
    a, b = entry(db, 'A'), entry(db, 'B')
    sched, aps, _ = make(app)
    sched.sync()
    assert len(aps.get_jobs()) == 2
    a.enabled = False
    db.session.delete(b)
    db.session.commit()
    sched.sync()
    assert aps.get_jobs() == []


def test_sync_leaves_other_jobs_alone(app, db):
    entry(db)
    sched, aps, _ = make(app)
    aps.add_job(lambda: None, 'interval', minutes=5, id='smart_daily_stats_rebuild')
    sched.sync()
    sched.sync()
    assert {j.id for j in aps.get_jobs()} == {'smart_daily_stats_rebuild', 'restock-1'}


def test_fire_starts_selection_unattended(app, db):
    e = entry(db, 'Nightly')
    sched, _, runner = make(app, rows=[row(1), row(2, included=False)])
    sched.fire(e.id)
    assert runner.calls == [{'cids': {1}, 'reason': 'schedule:Nightly', 'include_external': frozenset(),
                             'unattended': True}]


def test_fire_forecast_mode_uses_fc_days(app, db):
    e = entry(db, mode='forecast', forecast_days=3)
    rows = [row(1, tankLevel='good', kitLevel='good'), row(2, tankLevel='good', kitLevel='good')]
    sched, _, runner = make(app, rows=rows, fc={1: 2, 2: 9})
    sched.fire(e.id)
    assert runner.calls[0]['cids'] == {1}


def test_fire_skips_when_job_active(app, db, relay, keys, caplog):
    """A fire while a job runs starts nothing and says so in the log (real runner and relay)."""
    from app.services.restock.runner import RestockRunner
    from app.services.restock.schedule import RestockScheduler
    from apscheduler.schedulers.background import BackgroundScheduler
    connect(relay, 'd1', keys['dist'])
    relay.accounts.put('ThePahlos', [char(1), char(2)])
    relay.settings.put(SETTINGS, 'admin')
    runner = RestockRunner(relay, spawn=lambda fn: fn())
    ok, _ = runner.start({1}, 'manual')
    assert ok
    running = relay.job
    e = entry(db, 'Nightly')
    sched = RestockScheduler(BackgroundScheduler(), runner, lambda: [row(2)], lambda: {}, app=app)
    with caplog.at_level(logging.INFO):
        sched.fire(e.id)
    assert relay.job is running
    assert 'skipped' in caplog.text and 'Nightly' in caplog.text


def test_fire_skips_when_runner_busy(app, db):
    e = entry(db)
    runner = FakeRunner()
    runner.busy = True
    sched, _, _ = make(app, runner=runner, rows=[row(1)])
    sched.fire(e.id)
    assert runner.calls == []


def test_fire_skips_empty_selection(app, db, caplog):
    e = entry(db, 'Nightly')
    sched, _, runner = make(app, rows=[row(1, included=False)])
    with caplog.at_level(logging.INFO):
        sched.fire(e.id)
    assert runner.calls == []
    assert 'nothing to restock' in caplog.text


def test_fire_never_selects_external(app, db):
    e = entry(db)
    sched, _, runner = make(app, rows=[row(1, external=True), row(2)])
    sched.fire(e.id)
    assert runner.calls[0]['cids'] == {2}
    assert runner.calls[0]['include_external'] == frozenset()


def test_fire_ignores_missing_or_disabled_entry(app, db):
    e = entry(db, enabled=False)
    sched, _, runner = make(app, rows=[row(1)])
    sched.fire(e.id)
    sched.fire(999)
    assert runner.calls == []


def test_fire_survives_provider_errors(app, db):
    from apscheduler.schedulers.background import BackgroundScheduler
    from app.services.restock.schedule import RestockScheduler
    e = entry(db)

    def boom():
        raise RuntimeError('no settings')
    runner = FakeRunner()
    RestockScheduler(BackgroundScheduler(), runner, boom, lambda: {}, app=app).fire(e.id)
    assert runner.calls == []


def test_next_fire_times(app, db):
    a = entry(db, 'A', days=(0, 1, 2, 3, 4, 5, 6), time='03:30')
    b = entry(db, 'B', enabled=False)
    sched, _, _ = make(app)
    sched.sync()
    times = sched.next_fire_times()
    nxt = times[a.id]
    assert isinstance(nxt, datetime) and nxt > datetime.now(nxt.tzinfo)
    assert (nxt.hour, nxt.minute) == (3, 30)
    assert times[b.id] is None


def test_init_restock_scheduler_wires_rows_and_syncs(app, db, relay):
    from apscheduler.schedulers.background import BackgroundScheduler
    from app.routes.restock_ws import init_restock_scheduler, get_restock_scheduler, EXTENSION, RUNNER_EXTENSION
    e = entry(db)
    app.extensions[EXTENSION] = relay
    app.extensions[RUNNER_EXTENSION] = FakeRunner()
    relay.accounts.put('ThePahlos', [char(1)])
    relay.settings.put(SETTINGS, 'admin')
    aps = BackgroundScheduler()
    made = init_restock_scheduler(app, aps)
    assert get_restock_scheduler() is made
    assert sorted(j.id for j in aps.get_jobs()) == sorted([f'restock-{e.id}', 'restock_harbormaster_watch'])
    made.fire(e.id)
    assert app.extensions[RUNNER_EXTENSION].calls[0]['cids'] == {1}


def test_schedule_upkeep_entry_starts_upkeep(app, db):
    e = entry(db, 'Suppliers', mode='upkeep')
    sched, _, runner = make(app, rows=[row(1)])
    sched.fire(e.id)
    assert runner.calls == [{'upkeep': True, 'reason': 'schedule:Suppliers', 'unattended': True}]


def test_schedule_upkeep_entry_skips_when_runner_busy(app, db):
    e = entry(db, mode='upkeep')
    sched, _, runner = make(app)
    runner.busy = True
    sched.fire(e.id)
    assert runner.calls == []


def test_schedule_accepts_upkeep_mode(app, db):
    from app.models.restock import RestockScheduleEntry
    good = {'name': 'Up', 'days': [1], 'time': '04:00', 'mode': 'upkeep'}
    e, error = RestockScheduleEntry.from_dict(good)
    assert error is None and e.mode == 'upkeep' and e.forecast_days is None
    e, error = RestockScheduleEntry.from_dict({**good, 'forecast_days': 5})
    assert error is None and e.forecast_days is None
