"""
Quartermaster restock relay.

Every Quartermaster client (launcher, distributor, workers) connects to Armada's /restock Socket.IO namespace
and authenticates with a scoped key. The relay decides who each client is from its key, keeps the latest
account reports, and forwards messages between clients according to the routing rules in the design
(docs/superpowers/specs/2026-11-29-quartermaster-armada-design.md in the AutoRestock repo).

The relay is transport-agnostic: `emit(sid, event, payload)` and `disconnect(sid)` are injected, so it can be
tested without Socket.IO. All public methods are called from the Socket.IO handlers, the tick task or the
RestockRunner inside an app context, holding `relay.lock`.
"""
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime

from app.models.restock import RestockKey
from app.utils.logging import get_logger

logger = get_logger('Restock')

AUTH_TIMEOUT = 10.0
HEARTBEAT_INTERVAL = 60.0
JOB_TIMEOUT = 6 * 3600.0
FORWARDED_LAUNCHER_KINDS = ('launch', 'close', 'status', 'accounts')
PROGRESS_LOG_LINES = 500


@dataclass
class Connection:
    sid: str
    ip: str
    connected_at: float
    key_id: int | None = None
    key_name: str = ''
    role: str = ''
    account: str = ''
    external: bool = False
    seq: int = 0               # last `seq` sent to this connection (every server->client event is numbered)

    @property
    def authed(self):
        return self.key_id is not None


@dataclass
class Job:
    """The one active run or refresh."""
    id: str
    kind: str                      # 'run' | 'refresh'
    selection: set = field(default_factory=set)   # character content ids (run)
    accounts: set = field(default_factory=set)    # accounts being restocked / refreshed
    suppliers: set = field(default_factory=set)   # supplier accounts (run)
    reason: str = ''
    started_at: float = 0.0                       # relay clock (monotonic)
    started_utc: datetime = field(default_factory=datetime.utcnow)


class JobRejected(Exception):
    """A run or refresh could not start; `reason` is shown to the person or sent as request_denied."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _is_int(value, low, high):
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high


def _is_text(value):
    return isinstance(value, str) and value != ''


def _valid_character(c):
    """The plugin's CharacterInfo shape: a report that does not match would break the distributor's decode."""
    return (isinstance(c, dict)
            and _is_int(c.get('cid'), 0, 2 ** 64 - 1)
            and all(_is_text(c.get(k)) for k in ('name', 'homeWorld', 'currentWorld'))
            and all(_is_int(c.get(k), 0, 2 ** 31 - 1) for k in ('ceruleum', 'repairKits'))
            and isinstance(c.get('hasSubmarines'), bool))


def _valid_characters(characters):
    return isinstance(characters, list) and all(_valid_character(c) for c in characters)


PLAN_COUNTS = ('needTanks', 'needKits')
OUTCOME_COUNTS = ('tanksBefore', 'kitsBefore', 'tanksAfter', 'kitsAfter')


def _valid_planned(c):
    """One run_plan character: {cid, nameWorld, account, needTanks, needKits}."""
    return (isinstance(c, dict) and _is_int(c.get('cid'), 0, 2 ** 64 - 1)
            and isinstance(c.get('nameWorld'), str) and isinstance(c.get('account'), str)
            and all(_is_int(c.get(k), 0, 2 ** 31 - 1) for k in PLAN_COUNTS))


def _valid_outcome(o):
    """One run_outcome: {cid, nameWorld, tanksBefore, kitsBefore, tanksAfter, kitsAfter, skipReason}."""
    return (isinstance(o, dict) and _is_int(o.get('cid'), 0, 2 ** 64 - 1) and isinstance(o.get('nameWorld'), str)
            and all(_is_int(o.get(k), 0, 2 ** 31 - 1) for k in OUTCOME_COUNTS)
            and 'skipReason' in o and (o['skipReason'] is None or isinstance(o['skipReason'], str)))


def _utc_iso(when):
    """A naive UTC datetime as ISO text with a Z, so a browser reads it as UTC."""
    return when.replace(microsecond=0).isoformat() + 'Z'


def page_progress(progress):
    """The relay's progress for the page: a copy with every content id as a string. None stays None."""
    if progress is None:
        return None
    return {**progress,
            'plan': [{**c, 'cid': str(c['cid'])} for c in progress['plan']],
            'outcomes': {str(cid): {**o, 'cid': str(o['cid'])} for cid, o in progress['outcomes'].items()},
            'log': [dict(e) for e in progress['log']]}


class RestockRelay:

    def __init__(self, emit, disconnect, accounts, settings, limiter, clock=time.monotonic,
                 utcnow=datetime.utcnow):
        self._raw_emit = emit
        self._disconnect = disconnect
        self.accounts = accounts
        self.settings = settings
        self._limiter = limiter
        self._clock = clock
        self._utcnow = utcnow
        self._conns = {}          # sid -> Connection
        self._by_key = {}         # key_id -> sid
        self._workers = {}        # account -> sid
        self._distributor = None  # sid
        self._launcher = None     # sid
        self.job = None
        self.pending = {}         # message id -> (distributor sid, target account or 'launcher')
        self.launcher_accounts = []
        self.status = ('', False)  # the distributor's last run_status (text, busy)
        self.last_report = None    # {kind, report, reason, ended_at} of the last finished job
        # The live view of the current (or last) job for the Restock page: {jobId, kind, reason, startedAt, plan,
        # outcomes {cid: outcome}, log [{at, text}], ended, endedAt, stoppedReason (the report's, or why the job
        # ended without one; None when it finished)}; times are UTC ISO text. None before the
        # first job; kept after a job ends until the next one starts.
        self.progress = None
        # Called (in an app context) when a run starts: supplier_stock()'s {cid: {fcId, fcCredits,
        # kitsWithRetainers}}, from which start_run carries each supplier's estimated stock. None: send none.
        self.supplier_stock = None
        self._last_heartbeat = 0.0
        self._restock_end_held = False
        self.lock = threading.RLock()  # held around every call into the relay (Socket.IO handlers, tick, runner)
        self._status_hooks = []
        self._job_end_hooks = []
        self._launcher_reply_hooks = []
        self._progress_hooks = []
        self._armada_requests = set()  # ids of send_launcher commands awaiting the launcher's reply

    # --- hooks ---

    def on_status(self, callback):
        """callback(text, busy) whenever the status line changes."""
        self._status_hooks.append(callback)

    def on_job_end(self, callback):
        """callback(job, kind, report or None, reason_text) when a job ends; reason_text says why it ended
        without a report ('' when it has one)."""
        self._job_end_hooks.append(callback)

    def on_launcher_reply(self, callback):
        """callback(id, body) for the launcher's reply to a send_launcher command."""
        self._launcher_reply_hooks.append(callback)

    def on_progress(self, callback):
        """callback(progress) whenever the run progress changes (job start and end, plan, outcome, log line)."""
        self._progress_hooks.append(callback)

    def _progress_changed(self):
        self._call(self._progress_hooks, self.progress)

    def set_status(self, text, busy):
        """Stores the status line (the distributor's run_status, or the runner's progress) and tells the hooks."""
        self.status = (text, busy)
        self._call(self._status_hooks, text, busy)

    @staticmethod
    def _call(hooks, *args):
        for hook in list(hooks):
            try:
                hook(*args)
            except Exception:  # a failing hook must not break the relay
                logger.exception('Restock hook failed')

    # --- introspection ---

    def connected(self):
        """Authenticated connections, for the admin page."""
        return [{'role': c.role, 'account': c.account, 'key_name': c.key_name, 'external': c.external}
                for c in self._conns.values() if c.authed]

    def connected_distributor(self):
        return self._distributor is not None

    def launcher_connected(self):
        return self._launcher is not None

    def distributor_account(self):
        """The launcher nickname of the distributor's client: the live distributor's key, else the newest
        non-revoked distributor key. None when there is none."""
        if self._distributor is not None:
            return self._conns[self._distributor].account
        key = (RestockKey.query.filter_by(role='distributor', revoked_at=None)
               .order_by(RestockKey.created_at.desc(), RestockKey.id.desc()).first())
        return key.account if key else None

    def _emit(self, sid, event, payload):
        """
        Every event to a client goes through here and carries `seq`: a per-connection counter from 1, so the
        client can apply events in the order they were sent whatever its Socket.IO library does. The counter
        lives on the Connection, so it restarts for a new sid and goes away on disconnect.
        """
        conn = self._conns.get(sid)
        if conn is not None:
            conn.seq += 1
            payload = {**payload, 'seq': conn.seq}
        self._raw_emit(sid, event, payload)

    # --- connection lifecycle ---

    def on_connect(self, sid, ip):
        self._conns[sid] = Connection(sid=sid, ip=ip or '?', connected_at=self._clock())

    def on_auth(self, sid, payload):
        conn = self._conns.get(sid)
        if conn is None or conn.authed:
            return
        if self._limiter.blocked(conn.ip):
            logger.info(f"Auth refused for {conn.ip}: too many failed attempts")
            self._fail(sid, 'Too many attempts')
            return
        key = RestockKey.validate(payload.get('key') if isinstance(payload, dict) else None)
        if key is None:
            self._limiter.fail(conn.ip)
            logger.info(f"Auth failed from {conn.ip}: invalid key")
            self._fail(sid, 'Invalid key')
            return

        old = self._by_key.get(key.id)
        if old is not None and old != sid:
            logger.info(f"{key.name}: new connection replaces the old one")
            self._disconnect(old)

        conflict = self._conflict(key)
        if conflict:
            logger.info(f"Auth refused for {key.name}: {conflict}")
            self._fail(sid, conflict)
            return

        conn.key_id, conn.key_name = key.id, key.name
        conn.role, conn.account, conn.external = key.role, key.account, key.external
        self._by_key[key.id] = sid
        self._emit(sid, 'auth_ok', {'role': key.role, 'account': key.account, 'external': key.external})
        logger.info(f"Authenticated {key.name} ({key.role}{' ' + key.account if key.account else ''})")

        if key.role == 'worker':
            self._workers[key.account] = sid
            self._send(sid, key.account, {'type': 'distributor_presence', 'online': self._distributor is not None})
            self._to_distributor({'type': 'presence', 'account': key.account, 'online': True})
        elif key.role == 'distributor':
            self._distributor = sid
            self._send(sid, 'distributor', {'type': 'accounts_snapshot', 'accounts': self._snapshot()})
            self.push_settings()
            self._to_workers({'type': 'distributor_presence', 'online': True})
        elif key.role == 'launcher':
            self._launcher = sid
            self._on_launcher_connected()

    def _conflict(self, key):
        if key.role == 'distributor' and self._distributor is not None:
            return 'Another distributor is connected'
        if key.role == 'launcher' and self._launcher is not None:
            return 'Another launcher is connected'
        if key.role == 'worker' and key.account in self._workers:
            return f'Another client for account {key.account} is connected'
        return None

    def _fail(self, sid, error):
        self._emit(sid, 'auth_failed', {'error': error})
        self._disconnect(sid)

    def on_disconnect(self, sid):
        conn = self._conns.pop(sid, None)
        if conn is None or not conn.authed:
            return
        if self._by_key.get(conn.key_id) == sid:
            del self._by_key[conn.key_id]
        if conn.role == 'worker' and self._workers.get(conn.account) == sid:
            del self._workers[conn.account]
            self._fail_pending(conn.account, f'Worker {conn.account} disconnected', conn.account)
            self._to_distributor({'type': 'presence', 'account': conn.account, 'online': False})
        elif conn.role == 'distributor' and self._distributor == sid:
            self._distributor = None
            self._on_distributor_lost()
            self._to_workers({'type': 'distributor_presence', 'online': False})
        elif conn.role == 'launcher' and self._launcher == sid:
            self._launcher = None
            self._fail_pending('launcher', 'Launcher disconnected', 'launcher')
            self._fail_armada_requests('Launcher disconnected')
        logger.info(f"Disconnected {conn.key_name}")

    def revoke(self, key_id):
        sid = self._by_key.get(key_id)
        if sid is not None:
            self._disconnect(sid)

    def tick(self):
        now = self._clock()
        self._limiter.prune()
        for conn in list(self._conns.values()):
            if not conn.authed and now - conn.connected_at > AUTH_TIMEOUT:
                logger.info(f"Dropping unauthenticated connection from {conn.ip}")
                self._disconnect(conn.sid)
        job = self.job
        if job is None:
            return
        if now - job.started_at > JOB_TIMEOUT:
            logger.warning(f"{job.kind} {job.id} had no report after 6 hours; ending it")
            self._end_job(reason_text='no report after 6 hours')
            return
        if now - self._last_heartbeat >= HEARTBEAT_INTERVAL:
            self._launcher_command('heartbeat')

    # --- jobs ---

    def begin_run(self, cids, reason, include_external=frozenset()):
        """
        Starts a run for the given character content ids. External accounts take part only when named in
        include_external (the owner ticked them for this manual run); their cids are dropped otherwise.
        JobRejected when it cannot start.
        """
        self._check_can_start()
        settings = self.settings.get()
        if settings is None:
            raise JobRejected('No restock settings stored')
        stored = self.accounts.all()
        external = self._external_accounts()
        allowed = {n for n in stored if n not in external or n in include_external}
        cids = {c['cid'] for n in allowed for c in stored[n] if c['cid'] in set(cids)}
        supplier_cids = set(settings.get('suppliers') or [])
        accounts = {n for n in allowed if any(c['cid'] in cids for c in stored[n])}
        suppliers = {n for n, chars in stored.items()
                     if n not in external and any(c['cid'] in supplier_cids for c in chars)}
        job = self._start(Job(id=uuid.uuid4().hex, kind='run', selection=cids, accounts=accounts,
                              suppliers=suppliers, reason=reason, started_at=self._clock()))
        start = {'type': 'start_run', 'selection': {'cids': sorted(cids)}, 'settings': settings, 'reason': reason}
        estimates = self._supplier_estimates(stored, external, supplier_cids)
        if estimates is not None:
            start['supplierStock'] = estimates
        self._to_distributor(start)
        return job

    def _supplier_estimates(self, stored, external, supplier_cids):
        """Each (non-external) supplier's estimated stock for start_run; None when unknown or it fails."""
        if self.supplier_stock is None:
            return None
        try:
            from app.services.restock.selection import supplier_estimates
            own = {n: chars for n, chars in stored.items() if n not in external}
            return supplier_estimates(own, supplier_cids, self.supplier_stock() or {})
        except Exception:
            logger.exception('Could not estimate supplier stock; starting the run without it')
            return None

    def begin_refresh(self, accounts, reason):
        """Starts a refresh of the given accounts (None: every launcher account). JobRejected when it cannot."""
        if accounts is not None and not (isinstance(accounts, list) and all(isinstance(a, str) for a in accounts)):
            raise JobRejected('Invalid account list')
        external = self._external_accounts()
        named_external = sorted(set(accounts or []) & external)
        if named_external:
            raise JobRejected(f'External accounts cannot be refreshed: {", ".join(named_external)}')
        self._check_can_start()
        scope = set(accounts if accounts is not None else self.launcher_accounts) - external
        job = self._start(Job(id=uuid.uuid4().hex, kind='refresh', accounts=scope,
                              reason=reason, started_at=self._clock()))
        self._to_distributor({'type': 'start_refresh', 'accounts': accounts})
        return job

    def abort(self, reason):
        """Asks the distributor to abort the active job; it ends on the distributor's report. False if none."""
        if self.job is None:
            return False
        logger.info(f"Abort requested ({reason})")
        self._to_distributor({'type': 'abort_run'})
        return True

    def _check_can_start(self):
        if self.job is not None:
            raise JobRejected('A run or refresh is already in progress')
        if self._distributor is None:
            raise JobRejected('The distributor is not connected')

    def _start(self, job):
        self.job = job
        self.progress = {'jobId': job.id, 'kind': job.kind, 'reason': job.reason,
                         'startedAt': _utc_iso(job.started_utc), 'plan': [], 'outcomes': {}, 'log': [],
                         'ended': False, 'endedAt': None, 'stoppedReason': None}
        logger.info(f"Starting {job.kind} {job.id} ({job.reason}): accounts {sorted(job.accounts)}, "
                    f"suppliers {sorted(job.suppliers)}")
        self._progress_changed()
        self._launcher_command('restock_begin')
        return job

    def _end_job(self, kind=None, report=None, reason_text=''):
        job = self.job
        if job is None:
            return
        self.job = None
        self.pending.clear()
        logger.info(f"Ended {job.kind} {job.id}{': ' + reason_text if reason_text else ''}")
        if self.progress is not None and self.progress['jobId'] == job.id:
            self.progress['ended'] = True
            self.progress['endedAt'] = _utc_iso(self._utcnow())
            stopped = report.get('stoppedReason') if isinstance(report, dict) else None
            self.progress['stoppedReason'] = (stopped if isinstance(stopped, str) and stopped
                                              else reason_text or None)
            self._progress_changed()
        # A hook closing a client calls hold_restock_end() and ends restock mode itself once the launcher has
        # answered the close (the launcher refuses a close outside restock mode).
        self._restock_end_held = False
        self._call(self._job_end_hooks, job, kind or job.kind, report, reason_text)
        if not self._restock_end_held:
            self._launcher_command('restock_end')

    def hold_restock_end(self):
        """From a job-end hook: restock_end is not sent now; the hook sends it later (launcher_command)."""
        self._restock_end_held = True

    def _launcher_command(self, kind):
        """Armada's own restock-mode command to the launcher (failures are only logged)."""
        self._last_heartbeat = self._clock()
        if self._launcher is None:
            return
        # Not tracked in pending: the launcher's answer comes back addressed to 'armada' and is only logged.
        self._send(self._launcher, 'launcher', {'type': 'launcher', 'kind': kind})

    def launcher_command(self, kind):
        """Armada's restock-mode command (restock_begin, heartbeat, restock_end) outside a job (the runner)."""
        self._launcher_command(kind)

    def send_launcher(self, kind, nickname=None):
        """
        Sends Armada's own launcher command (launch, close, ...) and returns its envelope id; the launcher's reply
        goes to the on_launcher_reply hooks. None when the launcher is not connected.
        """
        if self._launcher is None:
            return None
        id = uuid.uuid4().hex
        body = {'type': 'launcher', 'kind': kind}
        if nickname is not None:
            body['nickname'] = nickname
        self._armada_requests.add(id)
        self._send(self._launcher, 'launcher', body, id=id)
        return id

    def _fail_armada_requests(self, error):
        ids, self._armada_requests = self._armada_requests, set()
        for id in ids:
            self._call(self._launcher_reply_hooks, id, {'type': 'launcher_reply', 'ok': False, 'error': error})

    # --- settings ---

    def push_settings(self):
        """Sends the stored settings to the distributor (on its authentication and whenever they change)."""
        settings = self.settings.get()
        if settings is not None:
            self._to_distributor({'type': 'settings', 'settings': settings})

    def _store_distributor_character(self, conn, body):
        cid, name, world = body.get('cid'), body.get('name'), body.get('world')
        if not (_is_int(cid, 0, 2 ** 64 - 1) and _is_text(name) and _is_text(world)):
            self._drop(conn, 'invalid distributor_character')
            return
        settings = self.settings.get()
        if settings is None:
            self._drop(conn, 'distributor_character without stored settings')
            return
        settings = {**settings, 'distributorCid': cid, 'distributorName': f'{name}@{world}'}
        self.settings.put(settings, f'distributor:{conn.key_name}')
        logger.info(f"Distributor character is {name}@{world}")
        self.push_settings()

    # --- messages ---

    def on_msg(self, sid, envelope):
        conn = self._conns.get(sid)
        if conn is None or not conn.authed:
            logger.info(f"Dropped message from unauthenticated connection {sid}")
            return
        if not (isinstance(envelope, dict) and isinstance(envelope.get('id'), str) and envelope['id']
                and isinstance(envelope.get('to'), str) and isinstance(envelope.get('body'), dict)
                and isinstance(envelope['body'].get('type'), str)):
            self._drop(conn, 'malformed envelope')
            return
        body, to = envelope['body'], envelope['to']
        handler = {'worker': self._from_worker, 'distributor': self._from_distributor,
                   'launcher': self._from_launcher}[conn.role]
        handler(conn, envelope['id'], to, body)

    def _from_worker(self, conn, id, to, body):
        kind = body['type']
        if to == 'armada' and kind in ('hello', 'chars'):
            characters = body.get('characters')
            if not _valid_characters(characters):
                self._drop(conn, f'invalid characters in {kind}')
                return
            if conn.external and self._claims_owner_cid(characters):
                self._drop(conn, f'{kind} claims a character that belongs to one of the owner\'s accounts')
                return
            self.accounts.put(conn.account, characters)
            self._to_distributor({'type': 'account_update', 'account': conn.account, 'characters': characters})
        elif to == 'armada' and kind == 'hb':
            pass
        elif to == 'distributor' and kind == 'result':
            requester = self.pending.get(id)
            if requester is None or requester[1] != conn.account:
                self._drop(conn, f'result with unknown id {id}')
                return
            del self.pending[id]
            self._send(requester[0], 'distributor', body, id=id, sender=conn.account)
        else:
            self._drop(conn, f'{kind} to {to} not allowed')

    def _from_distributor(self, conn, id, to, body):
        kind = body['type']
        if kind == 'order' and to not in ('armada', 'distributor', 'launcher'):
            self._route_order(conn, id, to, body)
        elif kind == 'launcher' and to == 'launcher':
            self._route_launcher_command(conn, id, body)
        elif to == 'armada' and self._from_distributor_to_armada(conn, id, body):
            pass
        else:
            self._drop(conn, f'{kind} to {to} not allowed')

    def _from_distributor_to_armada(self, conn, id, body):
        """Requests and reports for Armada itself (job lifecycle). True when handled."""
        kind = body['type']
        if kind in ('request_run', 'request_refresh'):
            try:
                if kind == 'request_run':
                    self.begin_run(self._ingame_selection(), 'ingame')
                else:
                    self.begin_refresh(body.get('accounts'), 'ingame')
            except JobRejected as e:
                self._send(conn.sid, 'distributor', {'type': 'request_denied', 'reason': e.reason})
        elif kind == 'request_abort':
            self.abort('ingame')
        elif kind == 'settings_put':
            self._drop(conn, 'settings_put ignored: settings are edited in Armada')
        elif kind == 'distributor_character':
            self._store_distributor_character(conn, body)
        elif kind == 'run_status':
            text = str(body.get('text', ''))
            self._log_progress(text)
            self.set_status(text, bool(body.get('busy')))
        elif kind == 'run_plan':
            self._store_plan(conn, body.get('characters'))
        elif kind == 'run_outcome':
            self._store_outcome(conn, body.get('outcome'))
        elif kind == 'run_report':
            if self.job is None:
                self._drop(conn, 'run_report without a job')
                return True
            self.last_report = {'kind': body.get('kind'), 'report': body.get('report'),
                                'reason': self.job.reason, 'ended_at': self._clock()}
            self._end_job(kind=body.get('kind'), report=body.get('report'))
        else:
            return False
        return True

    def _live_job_progress(self, conn, kind):
        """The active job's progress for a run_plan / run_outcome from the live distributor; None (dropped) else."""
        if (conn.sid != self._distributor or self.job is None or self.progress is None
                or self.progress['jobId'] != self.job.id):
            self._drop(conn, f'{kind} without a job')
            return None
        return self.progress

    def _store_plan(self, conn, characters):
        progress = self._live_job_progress(conn, 'run_plan')
        if progress is None:
            return
        if not (isinstance(characters, list) and all(_valid_planned(c) for c in characters)):
            self._drop(conn, 'invalid run_plan')
            return
        progress['plan'] = [{k: c[k] for k in ('cid', 'nameWorld', 'account', *PLAN_COUNTS)} for c in characters]
        self._progress_changed()

    def _store_outcome(self, conn, outcome):
        progress = self._live_job_progress(conn, 'run_outcome')
        if progress is None:
            return
        if not _valid_outcome(outcome):
            self._drop(conn, 'invalid run_outcome')
            return
        progress['outcomes'][outcome['cid']] = {k: outcome[k] for k in
                                                ('cid', 'nameWorld', *OUTCOME_COUNTS, 'skipReason')}
        self._progress_changed()

    def _log_progress(self, text):
        """Appends a run_status line to the progress log (not a repeat of the last line; the newest 500 kept)."""
        progress = self.progress
        if progress is None:
            return
        log = progress['log']
        if log and log[-1]['text'] == text:
            return
        log.append({'at': _utc_iso(self._utcnow()), 'text': text})
        del log[:-PROGRESS_LOG_LINES]
        self._progress_changed()

    def _ingame_selection(self):
        """Every included character on a non-external account (the in-game button's selection)."""
        settings = self.settings.get() or {}
        included = set(settings.get('included') or [])
        external = self._external_accounts()
        return {c['cid'] for n, chars in self.accounts.all().items() if n not in external
                for c in chars if c['cid'] in included}

    def _route_order(self, conn, id, account, body):
        job = self.job
        if job is None:
            self._drop(conn, f'order to {account} outside a job')
            return
        if account not in job.accounts | job.suppliers:
            self._drop(conn, f'order to {account}, which is not in the job')
            return
        if id in self.pending:
            self._drop(conn, f'order id {id} is already pending')
            return
        sid = self._workers.get(account)
        if sid is None:
            self._send(conn.sid, 'distributor', {'type': 'result', 'id': body.get('id', id), 'ok': False,
                                                 'error': f'Worker {account} is offline'},
                       id=id, sender=account)
            return
        self.pending[id] = (conn.sid, account)
        self._send(sid, account, body, id=id, sender='distributor')

    def _route_launcher_command(self, conn, id, body):
        kind, nickname = body.get('kind'), body.get('nickname')
        job = self.job
        if job is None:
            self._drop(conn, f'launcher {kind} outside a job')
            return
        if kind not in FORWARDED_LAUNCHER_KINDS:
            self._drop(conn, f'launcher {kind} is not allowed from the distributor')
            return
        if kind != 'accounts' and nickname not in job.accounts | job.suppliers | {conn.account}:
            self._drop(conn, f'launcher {kind} for {nickname}, which is not in the job')
            return
        if kind != 'accounts' and nickname in self._external_accounts():
            self._drop(conn, f'launcher {kind} for external account {nickname}')
            return
        if id in self.pending:
            self._drop(conn, f'launcher command id {id} is already pending')
            return
        if self._launcher is None:
            self._send(conn.sid, 'distributor', {'type': 'launcher_reply', 'ok': False,
                                                 'error': 'Launcher offline'}, id=id, sender='launcher')
            return
        self.pending[id] = (conn.sid, 'launcher')
        self._send(self._launcher, 'launcher', body, id=id, sender='distributor')

    def _from_launcher(self, conn, id, to, body):
        kind = body['type']
        if kind == 'launcher_reply':
            if to == 'armada':
                if not body.get('ok'):
                    logger.info(f"Launcher refused Armada's command {id}: {body.get('error')}")
                if id in self._armada_requests:
                    self._armada_requests.discard(id)
                    self._call(self._launcher_reply_hooks, id, body)
                return
            requester = self.pending.get(id)
            if requester is not None and requester[1] == 'launcher':
                del self.pending[id]
                self._send(requester[0], 'distributor', body, id=id, sender='launcher')
                return
            self._drop(conn, f'launcher_reply with unknown id {id}')
        elif kind == 'accounts' and to == 'armada':
            accounts = body.get('accounts')
            if isinstance(accounts, list) and all(isinstance(a, str) for a in accounts):
                self.launcher_accounts = list(accounts)
            else:
                self._drop(conn, 'invalid accounts list')
        else:
            self._drop(conn, f'{kind} to {to} not allowed')

    def _fail_pending(self, target, error, sender):
        """Answers every pending request to target with a failure, so the requester does not wait."""
        for id, (requester, t) in list(self.pending.items()):
            if t != target:
                continue
            del self.pending[id]
            if requester is None or requester not in self._conns:
                continue
            body = ({'type': 'launcher_reply', 'ok': False, 'error': error} if target == 'launcher'
                    else {'type': 'result', 'id': id, 'ok': False, 'error': error})
            self._send(requester, 'distributor', body, id=id, sender=sender)


    # --- hooks filled in by the job lifecycle ---

    def _on_launcher_connected(self):
        if self.job is not None:
            self._launcher_command('restock_begin')

    def _on_distributor_lost(self):
        if self.job is not None:
            logger.warning(f"Distributor disconnected during {self.job.kind} {self.job.id}; ending it")
            self._end_job(reason_text='the distributor disconnected')

    # --- helpers ---

    def _claims_owner_cid(self, characters):
        """Whether any character is already stored under a non-external account."""
        external = self._external_accounts()
        owned = {c['cid'] for n, chars in self.accounts.all().items() if n not in external for c in chars}
        return any(c['cid'] in owned for c in characters)

    @staticmethod
    def _external_accounts():
        return {k.account for k in RestockKey.query.filter_by(role='worker', external=True).all()}

    def _snapshot(self):
        external = self._external_accounts()
        return [{'nickname': nickname, 'characters': characters, 'online': nickname in self._workers,
                 'external': nickname in external}
                for nickname, characters in sorted(self.accounts.all().items())]

    def _send(self, sid, to, body, id=None, sender='armada'):
        self._emit(sid, 'msg', {'id': id or uuid.uuid4().hex, 'to': to, 'from': sender, 'body': body})

    def _to_distributor(self, body):
        if self._distributor is not None:
            self._send(self._distributor, 'distributor', body)

    def _to_workers(self, body):
        for account, sid in list(self._workers.items()):
            self._send(sid, account, body)

    def _drop(self, conn, reason):
        logger.info(f"Dropped message from {conn.key_name}: {reason}")
