"""
Quartermaster /restock Socket.IO namespace: a thin adapter from Flask-SocketIO events to RestockRelay.

Refuses every connection unless RESTOCK_ENABLED (env ARMADA_RESTOCK_ENABLED) is set.
"""
import ipaddress
import time

from flask import current_app, request
from flask_login import current_user
from flask_socketio import Namespace, join_room

from app import db
from app.models.restock import RestockRun
from app.services.restock.ratelimit import AuthRateLimiter
from app.services.restock.relay import RestockRelay, page_progress
from app.services.restock.runner import RestockRunner
from app.services.restock.stores import AccountStore, SettingsStore
from app.utils.logging import get_logger

NAMESPACE = '/restock'
TICK_SECONDS = 15
EXTENSION = 'restock_relay'
RUNNER_EXTENSION = 'restock_runner'
SCHEDULER_EXTENSION = 'restock_scheduler'
ADMIN_ROOM = 'restock_admins'

logger = get_logger('Restock')


def get_relay():
    """The app's RestockRelay."""
    return current_app.extensions[EXTENSION]


def get_runner():
    """The app's RestockRunner."""
    return current_app.extensions[RUNNER_EXTENSION]


def get_restock_scheduler():
    """The app's RestockScheduler (only present when RESTOCK_ENABLED and Armada's scheduler exists)."""
    return current_app.extensions.get(SCHEDULER_EXTENSION)


class RunHistory:
    """Job-end hook: stores every run_report as a RestockRun and sends one alert per finished job."""

    def __init__(self, notify):
        self._notify = notify

    def __call__(self, job, kind, report, reason_text):
        upkeep = job.kind == 'upkeep'
        if not isinstance(report, dict):
            what = 'Supplier upkeep' if upkeep else 'Restock'
            self._notify(f'{what} stopped: {reason_text or "the report was invalid"}', 'warning')
            return
        kind = kind if kind in ('run', 'refresh', 'upkeep') else job.kind
        totals = None  # (characters, tanks, kits) once the report is stored
        try:
            run = RestockRun.record(kind, job.reason, job.started_utc, report)
            db.session.commit()
            totals = (run.characters, run.tanks_given, run.kits_given)
        except Exception:
            db.session.rollback()
            logger.exception(f'Could not store the report of {job.kind} {job.id}')
        stopped = report.get('stoppedReason')
        if upkeep:
            message, severity = self._upkeep_message(report, stopped, totals is not None)
        elif stopped:
            message, severity = f'Restock stopped: {stopped}', 'warning'
        elif kind == 'refresh':
            accounts = report.get('accounts')
            count = len(accounts) if isinstance(accounts, list) else 0
            message, severity = f'Refresh finished: {count} accounts', 'info'
        elif totals is None:
            message, severity = 'Restock finished (the report could not be stored)', 'warning'
        else:
            message, severity = 'Restock finished: {} characters, {} tanks, {} kits'.format(*totals), 'info'
        self._notify(message, severity)

    @staticmethod
    def _upkeep_message(report, stopped, recorded):
        """(text, severity) of an upkeep's alert: how many suppliers were done and how many have a note."""
        if stopped:
            return f'Supplier upkeep stopped: {stopped}', 'warning'
        outcomes = [o for o in (report.get('outcomes') or []) if isinstance(o, dict)]
        noted = sum(1 for o in outcomes if o.get('note'))
        message = f'Supplier upkeep finished: {len(outcomes) - noted} done, {noted} with notes'
        if not recorded:
            return f'{message} (the report could not be stored)', 'warning'
        return message, 'info'


class ProgressPusher:
    """
    Progress hook: sends the run progress to the admin pages at most once per `interval` seconds. A change inside
    the interval schedules one trailing send (schedule(wait, fn)), which carries the state at that time, so the
    last state is always sent. send(state) gets snapshot()'s result.
    """

    def __init__(self, send, snapshot, schedule, clock=time.monotonic, interval=0.5):
        self._send, self._snapshot, self._schedule = send, snapshot, schedule
        self._clock, self._interval = clock, interval
        self._last = None
        self._scheduled = False

    def __call__(self, *_):
        if self._scheduled:
            return  # the trailing send carries this change
        wait = 0 if self._last is None else self._last + self._interval - self._clock()
        if wait <= 0:
            self._push()
        else:
            self._scheduled = True
            self._schedule(wait, self.flush)

    def flush(self):
        self._scheduled = False
        self._push()

    def _push(self):
        self._last = self._clock()
        self._send(self._snapshot())


def _in_networks(ip, networks):
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return False
    for network in networks:
        try:
            if address in ipaddress.ip_network(network, strict=False):
                return True
        except ValueError:
            continue
    return False


def client_ip(remote_addr, forwarded, trusted):
    """
    The client's address for the failed-login limit. When the peer is a trusted proxy, the last
    X-Forwarded-For entry (the one that proxy added) is used; earlier entries are client-supplied.
    """
    if not remote_addr:
        return '?'
    if forwarded and _in_networks(remote_addr, trusted):
        last = forwarded.split(',')[-1].strip()
        if last:
            return last
    return remote_addr


def _client_ip():
    return client_ip(request.remote_addr, request.headers.get('X-Forwarded-For', ''),
                     current_app.config.get('TRUSTED_PROXIES', []))


class RestockNamespace(Namespace):

    def __init__(self, namespace, app, relay, lock):
        super().__init__(namespace)
        self._app = app
        self._relay = relay
        self._lock = lock
        self._ticking = False

    def on_connect(self, auth=None):
        if not current_app.config.get('RESTOCK_ENABLED'):
            return False
        with self._lock:
            self._relay.on_connect(request.sid, _client_ip())
        self._start_ticking()

    def on_auth(self, payload):
        with self._lock:
            self._relay.on_auth(request.sid, payload)

    def on_msg(self, envelope):
        with self._lock:
            self._relay.on_msg(request.sid, envelope)

    def on_disconnect(self, reason=None):
        with self._lock:
            self._relay.on_disconnect(request.sid)

    def _start_ticking(self):
        """Starts the tick loop on the first connection (never under test)."""
        if self._ticking or self._app.testing:
            return
        self._ticking = True
        self.socketio.start_background_task(self._tick_loop)

    def _tick_loop(self):
        while True:
            self.socketio.sleep(TICK_SECONDS)
            try:
                with self._app.app_context(), self._lock:
                    self._relay.tick()
            except Exception:  # keep ticking; a failed tick must not stop heartbeats
                logger.exception('Restock tick failed')


def init_restock(app, socketio):
    """
    Creates the relay and the runner, stores them on the app, registers the /restock namespace, the job-end
    history/alert hook, live status for the admin pages (room restock_admins on /) and their join_restock event.
    """
    def emit(sid, event, payload):
        socketio.emit(event, payload, to=sid, namespace=NAMESPACE)

    def disconnect(sid):
        socketio.server.disconnect(sid, namespace=NAMESPACE)

    def in_background(fn, *args):
        """Runs fn in a background task with an app context (inline under test)."""
        def run():
            with app.app_context():
                fn(*args)
        if app.testing:
            run()
        else:
            socketio.start_background_task(run)

    def notify(message, severity='info'):
        from app.services.alert_service import AlertService
        in_background(AlertService().send_restock_notice, message, severity)

    relay = RestockRelay(emit, disconnect, AccountStore(), SettingsStore(), AuthRateLimiter())
    relay.supplier_stock = _supplier_stock_for_runs
    runner = RestockRunner(relay, sleep=socketio.sleep, spawn=in_background, notify=notify)
    app.extensions[EXTENSION] = relay
    app.extensions[RUNNER_EXTENSION] = runner

    def emit_status(*_):
        job = relay.job
        text, busy = relay.status
        socketio.emit('restock_status', {
            'text': text, 'busy': busy,
            'job': {'id': job.id, 'kind': job.kind, 'reason': job.reason} if job else None,
        }, to=ADMIN_ROOM, namespace='/')

    relay.on_status(emit_status)
    relay.on_job_end(RunHistory(notify))
    relay.on_job_end(emit_status)

    def emit_progress(progress):
        socketio.emit('restock_progress', {'progress': progress}, to=ADMIN_ROOM, namespace='/')

    def progress_snapshot():
        with relay.lock:
            return page_progress(relay.progress)

    def schedule(wait, fn):
        """Runs fn after `wait` seconds in a background task (at once under test)."""
        if app.testing:
            fn()
            return

        def later():
            socketio.sleep(wait)
            try:
                fn()
            except Exception:
                logger.exception('Restock progress push failed')
        socketio.start_background_task(later)

    relay.on_progress(ProgressPusher(emit_progress, progress_snapshot, schedule))

    def emit_harbormaster(view):
        socketio.emit('restock_harbormaster', {'harbormaster': view}, to=ADMIN_ROOM, namespace='/')

    relay.on_harbormaster(emit_harbormaster)

    @socketio.on('join_restock')
    def join_restock(*_):
        if (current_app.config.get('RESTOCK_ENABLED') and current_user.is_authenticated
                and current_user.is_admin):
            join_room(ADMIN_ROOM)

    socketio.on_namespace(RestockNamespace(NAMESPACE, app, relay, relay.lock))
    return relay


def init_restock_scheduler(app, scheduler):
    """Creates the RestockScheduler on Armada's APScheduler, stores it on the app and syncs the stored entries."""
    from app.services import get_fleet_manager
    from app.services.restock.schedule import RestockScheduler
    from app.services.restock.selection import character_rows, fc_days_by_cid

    relay = app.extensions[EXTENSION]

    def rows():
        with relay.lock:
            return character_rows(relay.accounts.all(), relay.settings.get() or {}, relay._external_accounts(),
                                  {c['account'] for c in relay.connected()})

    restock_scheduler = RestockScheduler(scheduler, app.extensions[RUNNER_EXTENSION], rows,
                                         lambda: fc_days_by_cid(get_fleet_manager(app)), app=app)
    app.extensions[SCHEDULER_EXTENSION] = restock_scheduler

    from apscheduler.triggers.interval import IntervalTrigger
    from app.services.restock.harbormaster_watch import WATCH_SECONDS, watch_harbormaster

    def watch():
        try:
            with app.app_context():
                watch_harbormaster(relay)
        except Exception:
            logger.exception('Harbormaster alert check failed')

    scheduler.add_job(watch, IntervalTrigger(seconds=WATCH_SECONDS), id='restock_harbormaster_watch',
                      name='Harbormaster alerts', replace_existing=True)
    try:  # a broken entry or database must not stop Armada from starting; the next schedule save syncs again
        with app.app_context():
            restock_scheduler.sync()
    except Exception:
        logger.exception('Could not schedule the stored restock entries at startup')
    return restock_scheduler


def _supplier_stock_for_runs():
    """supplier_stock() from Armada's own plugin data, for the supplier estimates a run starts with."""
    from app.services import get_fleet_manager
    from app.services.restock.selection import supplier_stock
    return supplier_stock(get_fleet_manager())
