"""Scheduled restock runs: one APScheduler cron job per enabled schedule entry."""
from datetime import datetime

from app import db
from app.models.restock import RestockScheduleEntry
from app.services.restock.selection import select_for_schedule
from app.utils.logging import get_logger

logger = get_logger('Restock')

JOB_PREFIX = 'restock-'
DAY_NAMES = ('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun')  # Monday = 0, as in the entries
MISFIRE_GRACE_SECONDS = 60  # a fire missed by more than this (Armada down, scheduler busy) is not run late
FAILURE_DETAIL_CHARS = 200  # the exception text kept in a failure notice


def _default_notify(message, severity='info'):
    from app.services.alert_service import AlertService
    AlertService().send_restock_notice(message, severity)


def job_id(entry_id):
    return f'{JOB_PREFIX}{entry_id}'


class RestockScheduler:
    """
    rows_provider() -> character rows (see selection.character_rows); fc_days_provider() -> {cid: FC days until
    restock}. Both are callables so tests can inject fakes. Entries fire in the host's local time zone and never
    select external accounts. A fire that fails sends a restock notice (warning) through notify(message, severity).
    """

    def __init__(self, scheduler, runner, rows_provider, fc_days_provider, app=None, notify=_default_notify):
        self._scheduler = scheduler
        self._runner = runner
        self._rows = rows_provider
        self._fc_days = fc_days_provider
        self._app = app  # the scheduler thread has no app context of its own
        self._notify = notify

    def sync(self):
        """Rebuilds the cron jobs from the stored entries: one per enabled entry, none for deleted or disabled ones."""
        from apscheduler.triggers.cron import CronTrigger
        entries = [e for e in RestockScheduleEntry.query.all() if e.enabled]
        wanted = {job_id(e.id) for e in entries}
        for job in self._scheduler.get_jobs():
            if job.id.startswith(JOB_PREFIX) and job.id not in wanted:
                self._scheduler.remove_job(job.id)
        for e in entries:
            hour, minute = e.time.split(':')
            trigger = CronTrigger(day_of_week=','.join(DAY_NAMES[d] for d in e.days), hour=int(hour),
                                  minute=int(minute), timezone=self._scheduler.timezone)
            self._scheduler.add_job(self.fire, trigger, args=[e.id], id=job_id(e.id), name=f'Restock: {e.name}',
                                    replace_existing=True, misfire_grace_time=MISFIRE_GRACE_SECONDS,
                                    coalesce=True)

    def fire(self, entry_id):
        """Starts the entry's selection unattended, unless a job is active or nothing needs restocking."""
        try:
            if self._app is not None:
                with self._app.app_context():
                    self._fire_or_report(entry_id)
            else:
                self._fire_or_report(entry_id)
        except Exception:  # never raise into the scheduler thread
            logger.exception(f'Scheduled restock {entry_id} failed')

    def _fire_or_report(self, entry_id):
        """_fire; on failure logs it and sends a warning notice naming the entry and the error."""
        try:
            self._fire(entry_id)
        except Exception as e:
            logger.exception(f'Scheduled restock {entry_id} failed')
            detail = str(e)[:FAILURE_DETAIL_CHARS]
            try:
                self._notify(f'Scheduled restock {self._entry_name(entry_id)} failed: {type(e).__name__}: {detail}',
                             'warning')
            except Exception:
                logger.exception('Restock alert failed')

    @staticmethod
    def _entry_name(entry_id):
        """The entry's name for a failure notice; its id when it cannot be read."""
        try:
            db.session.rollback()
            entry = db.session.get(RestockScheduleEntry, entry_id)
            return entry.name if entry is not None else str(entry_id)
        except Exception:
            return str(entry_id)

    def _fire(self, entry_id):
        entry = db.session.get(RestockScheduleEntry, entry_id)
        if entry is None or not entry.enabled:
            logger.info(f'Scheduled restock {entry_id} skipped: the entry is gone or disabled')
            return
        if self._runner.busy:
            logger.info(f'Scheduled restock "{entry.name}" skipped: a run is in progress')
            return
        if entry.mode == 'upkeep':
            ok, message = self._runner.start_upkeep(reason=f'schedule:{entry.name}', unattended=True)
            logger.info(f'Scheduled upkeep "{entry.name}" {"started" if ok else "skipped"}: {message}')
            return
        rows = self._rows()
        fc_days = self._fc_days() if entry.mode == 'forecast' else {}
        cids = select_for_schedule(rows, entry.mode, entry.forecast_days, fc_days)
        if not cids:
            logger.info(f'Scheduled restock "{entry.name}" skipped: nothing to restock')
            return
        ok, message = self._runner.start(cids, reason=f'schedule:{entry.name}', unattended=True)
        if ok:
            logger.info(f'Scheduled restock "{entry.name}" started for {len(cids)} characters: {message}')
        else:
            logger.info(f'Scheduled restock "{entry.name}" skipped: {message}')

    def next_fire_times(self):
        """{entry id: next fire time (timezone-aware) or None} for every stored entry."""
        now = datetime.now(self._scheduler.timezone)
        times = {}
        for e in RestockScheduleEntry.query.all():
            job = self._scheduler.get_job(job_id(e.id))
            times[e.id] = job.trigger.get_next_fire_time(None, now) if job is not None else None
        return times
