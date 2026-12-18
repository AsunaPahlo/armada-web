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
NOT_REACHED = 'not reached'
NO_DISTRIBUTOR = 'no distributor can meet this character'
OWN_ACCOUNT = 'own account: no other distributor'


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
    """The one active run, refresh or supplier upkeep."""
    id: str
    kind: str                      # 'run' | 'refresh' | 'upkeep'
    selection: set = field(default_factory=set)   # character content ids (run: restocked; upkeep: suppliers)
    accounts: set = field(default_factory=set)    # accounts being restocked / refreshed
    suppliers: set = field(default_factory=set)   # supplier accounts (run, upkeep)
    distributor_sid: str | None = None            # the distributor connection doing the job (its current section)
    # A run (or upkeep) is a series of sections, one per distributor character, run one after another: each
    # {'distributor': {cid, name, account} or None, 'cids': [...], 'state': 'pending'|'launching'|'running'|'done',
    #  'stoppedReason': str or None}. A refresh has none.
    sections: list = field(default_factory=list)
    section: int = -1                             # the index of the section starting or running
    settings: dict = field(default_factory=dict)  # the regional settings the run started with
    outcomes: list = field(default_factory=list)  # every section's outcomes so far, plus Armada's own skips
    estimates: list | None = None                 # supplierStock, lowered by what suppliers gave in earlier sections
    suppliers_gave: dict = field(default_factory=dict)  # cid -> [tanks, kits] over the whole run
    aborting: bool = False                        # abort asked: no further section starts
    characters: dict = field(default_factory=dict)  # cid -> stored character (for Armada's own outcomes)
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


FREE_SLOTS_MAX = 140  # bag slots: 4 pages of 35


def _valid_character(c):
    """The plugin's CharacterInfo shape: a report that does not match would break the distributor's decode."""
    return (isinstance(c, dict)
            and _is_int(c.get('cid'), 0, 2 ** 64 - 1)
            and all(_is_text(c.get(k)) for k in ('name', 'homeWorld', 'currentWorld'))
            and all(_is_int(c.get(k), 0, 2 ** 31 - 1) for k in ('ceruleum', 'repairKits'))
            and isinstance(c.get('hasSubmarines'), bool)
            and (c.get('freeSlots') is None or _is_int(c['freeSlots'], 0, FREE_SLOTS_MAX)))


HM_TEXT_MAX = 80        # longest text kept from a Harbormaster report
HM_ACCOUNTS_MAX = 100   # most accounts kept from a Harbormaster report
HM_AGES_MAX = 50        # most force-close ages kept per account


def _hm_text(value):
    return value[:HM_TEXT_MAX] if isinstance(value, str) else ''


def _hm_number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0 else None


def _hm_maintenance(value):
    """{state: scheduled | down, at, text, inSeconds} from a report's maintenance, or None."""
    if not isinstance(value, dict) or value.get('state') not in ('scheduled', 'down'):
        return None
    return {'state': value['state'], 'at': _hm_text(value.get('at')),
            'text': value.get('text')[:200] if isinstance(value.get('text'), str) else '',
            'inSeconds': _hm_number(value.get('inSeconds')) if value['state'] == 'scheduled' else None}


def harbormaster_report(body):
    """The kept part of Harbormaster's harbormaster_status message, or None when it is malformed."""
    accounts = body.get('accounts')
    if not isinstance(body.get('paused'), bool) or not isinstance(accounts, list):
        return None
    kept = []
    for a in accounts[:HM_ACCOUNTS_MAX]:
        if not isinstance(a, dict) or not isinstance(a.get('account'), str):
            return None
        ages = a.get('forceCloseAges')
        ages = [int(x) for x in ages if _hm_number(x) is not None][:HM_AGES_MAX] if isinstance(ages, list) else []
        kept.append({
            'account': _hm_text(a['account']), 'state': _hm_text(a.get('state')), 'client': _hm_text(a.get('client')),
            'subs': _hm_text(a.get('subs')), 'next': _hm_text(a.get('next')),
            'uptimeHours': _hm_number(a.get('uptimeHours')), 'crashInMinutes': _hm_number(a.get('crashInMinutes')),
            'queued': _hm_text(a.get('queued')) or None, 'forceCloseAges': ages,
        })
    return {'version': _hm_text(body.get('version')), 'paused': body['paused'],
            'pausedForSeconds': _hm_number(body.get('pausedForSeconds')), 'restock': body.get('restock') is True,
            'maintenance': _hm_maintenance(body.get('maintenance')), 'accounts': kept}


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


UPKEEP_COUNTS = ('bought', 'entrusted', 'withdrawn', 'bagTanks', 'retainerTanks')
UPKEEP_KEYS = ('cid', 'nameWorld', *UPKEEP_COUNTS, 'creditsLeft', 'note')


def _valid_upkeep_outcome(o):
    """One upkeep_outcome: {cid, nameWorld, the UPKEEP_COUNTS, creditsLeft (None when unknown: the credit shop was
    not opened), note (None when done, else why it stopped)}."""
    return (isinstance(o, dict) and _is_int(o.get('cid'), 0, 2 ** 64 - 1) and isinstance(o.get('nameWorld'), str)
            and all(_is_int(o.get(k), 0, 2 ** 31 - 1) for k in UPKEEP_COUNTS)
            and 'creditsLeft' in o and (o['creditsLeft'] is None or _is_int(o['creditsLeft'], 0, 2 ** 31 - 1))
            and (o.get('note') is None or isinstance(o['note'], str)))


def _upkeep_kept(o):
    """A valid upkeep outcome's known fields only."""
    return {k: o.get(k) for k in UPKEEP_KEYS}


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
        self._distributors = {}   # account -> sid (a distributor's connection is also its account's worker)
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
        # Set by the runner: called (job, section index, account) when a run section's distributor client is not
        # connected; it launches the client and then calls start_section or skip_section. None: such a section is
        # skipped.
        self.section_client_needed = None
        self._presence_sent = False  # the distributor_presence last broadcast to the workers
        self._last_heartbeat = 0.0
        self._restock_end_held = False
        self.lock = threading.RLock()  # held around every call into the relay (Socket.IO handlers, tick, runner)
        self._status_hooks = []
        self._job_end_hooks = []
        self._launcher_reply_hooks = []
        self._progress_hooks = []
        self._armada_requests = set()  # ids of send_launcher commands awaiting the launcher's reply
        # Harbormaster's last status report (harbormaster_report) and the clock() it arrived at; kept while it
        # is offline so the page shows what it last said
        self._harbormaster = None
        self._harbormaster_hooks = []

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

    def on_harbormaster(self, callback):
        """callback(harbormaster_view()) when Harbormaster reports, connects or disconnects."""
        self._harbormaster_hooks.append(callback)

    def harbormaster_view(self):
        """What the page shows of Harbormaster: its last report with ages brought up to now, online (connected)
        and ageSeconds (since the report); None before its first report."""
        if self._harbormaster is None:
            return None
        report, received = self._harbormaster
        age = max(0, int(self._clock() - received))
        paused_for = report['pausedForSeconds']
        maintenance = report['maintenance']
        if maintenance is not None and maintenance['inSeconds'] is not None:
            maintenance = {**maintenance, 'inSeconds': max(0, int(maintenance['inSeconds']) - age)}
        return {**report, 'online': self._launcher is not None, 'ageSeconds': age, 'maintenance': maintenance,
                'pausedForSeconds': int(paused_for) + age if report['paused'] and paused_for is not None else None,
                'accounts': [{**a, 'forceCloseAges': [x + age for x in a['forceCloseAges']]}
                             for a in report['accounts']]}

    def harbormaster_in_maintenance(self):
        """Harbormaster last said game maintenance is on (it launches nothing until Back up)."""
        report = self._harbormaster[0] if self._harbormaster is not None else None
        return bool(report and report['maintenance'] and report['maintenance']['state'] == 'down')

    def _harbormaster_changed(self):
        if self._harbormaster is not None:
            self._call(self._harbormaster_hooks, self.harbormaster_view())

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
        """Whether any distributor is connected."""
        return bool(self._distributors)

    def distributor_connected(self, account):
        return account in self._distributors

    def launcher_connected(self):
        return self._launcher is not None

    def distributor_account(self):
        """The launcher nickname of the (first) distributor's client: the first distributor in the settings' list,
        else a live distributor's key, else the newest non-revoked distributor key. None when there is none."""
        listed = [d.get('account') for d in ((self.settings.get() or {}).get('distributors') or [])
                  if isinstance(d, dict) and d.get('account')]
        if listed:
            return listed[0]
        if self._distributors:
            return next(iter(self._distributors))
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

        if key.role in ('worker', 'distributor'):
            # A client: its account's worker and, unless it is a friend's (external), a possible distributor (the
            # settings' Distributors list decides which characters distribute). A worker key and a distributor key
            # (made before keys were unified) are the same.
            self._workers[key.account] = sid
            if not key.external:
                self._distributors[key.account] = sid
                self._send(sid, 'distributor', {'type': 'accounts_snapshot', 'accounts': self._snapshot()})
                self.push_settings(sid)
            self._to_distributors({'type': 'presence', 'account': key.account, 'online': True}, but=sid)
            if not self._sync_presence():  # a change goes to every worker, this one included
                self._send(sid, key.account, {'type': 'distributor_presence', 'online': self._presence_online()})
        elif key.role == 'launcher':
            self._launcher = sid
            self._on_launcher_connected()
            self._harbormaster_changed()

    def _conflict(self, key):
        if key.role == 'launcher' and self._launcher is not None:
            return 'Another launcher is connected'
        if key.role in ('worker', 'distributor') and (key.account in self._workers
                                                       or key.account in self._distributors):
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
        if conn.role in ('worker', 'distributor') and self._workers.get(conn.account) == sid:
            del self._workers[conn.account]
            self._fail_pending(conn.account, f'Worker {conn.account} disconnected', conn.account)
            self._to_distributors({'type': 'presence', 'account': conn.account, 'online': False})
        if self._distributors.get(conn.account) == sid:
            del self._distributors[conn.account]
            if self.job is not None and self.job.distributor_sid == sid:
                # The distributor doing the job dropped: workers it paused restore multi-mode on "offline", even
                # when another client is still connected (and so presence is online again once the job moves on).
                self._presence_sent = False
                self._to_workers({'type': 'distributor_presence', 'online': False})
            self._on_distributor_lost(sid)
            self._sync_presence()
        elif conn.role == 'launcher' and self._launcher == sid:
            self._launcher = None
            self._fail_pending('launcher', 'Launcher disconnected', 'launcher')
            self._fail_armada_requests('Launcher disconnected')
            self._harbormaster_changed()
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
        self._check_can_start(run=True)
        settings = self._regional_settings()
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
        characters = {c['cid']: {**c, 'account': n} for n, chars in stored.items() for c in chars}
        sections, unreachable = self._plan_sections(settings, cids, characters)
        if sections and self._section_account(sections[0]) is None:
            raise JobRejected('No distributor chosen: tick a distributor character on the Settings page')
        job = self._start(Job(id=uuid.uuid4().hex, kind='run', selection=cids, accounts=accounts,
                              suppliers=suppliers, reason=reason, started_at=self._clock(), sections=sections,
                              settings=settings, characters=characters,
                              estimates=self._supplier_estimates(stored, external, supplier_cids)))
        self.progress['sections'] = [self._page_section(sec) for sec in sections]
        self.progress['section'] = None
        for cid in unreachable:
            self._record_own_outcome(job, cid, NO_DISTRIBUTOR)
        self._advance(job)
        return job

    def first_section_account(self, cids, include_external=frozenset()):
        """The account whose client a run of these cids would start on (its first section); None when unknown."""
        settings = self._regional_settings()
        if settings is None:
            return self.distributor_account()
        stored = self.accounts.all()
        external = self._external_accounts()
        allowed = {n for n in stored if n not in external or n in include_external}
        chosen = {c['cid'] for n in allowed for c in stored[n] if c['cid'] in set(cids)}
        characters = {c['cid']: {**c, 'account': n} for n, chars in stored.items() for c in chars}
        sections, _ = self._plan_sections(settings, chosen, characters)
        return self._section_account(sections[0]) if sections else self.distributor_account()

    def _plan_sections(self, settings, cids, characters):
        """
        (sections, unreachable cids). With two or more distributor characters each alt goes to the distributor that
        meets it most easily (regions.assign_sections); Armada skips alts none can meet. With one (or none: the
        distributor runs as whoever is logged in) the run is a single section with every alt, planned by the plugin
        exactly as before.
        """
        listed = settings.get('distributors') or []
        if len(listed) < 2:
            distributor = listed[0] if listed else None
            return [self._section(distributor, sorted(cids))], []
        from app.services.restock.regions import assign_sections
        homes = {cid: characters[cid]['homeWorld'] for cid in cids}
        accounts = {cid: characters[cid]['account'] for cid in cids}
        assigned, unreachable = assign_sections(listed, homes, accounts, settings.get('travel') or {},
                                                settings.get('meetingWorlds') or {})
        return [self._section(a['distributor'], a['cids']) for a in assigned], unreachable

    @staticmethod
    def _section(distributor, cids):
        return {'distributor': distributor, 'cids': list(cids), 'state': 'pending', 'stoppedReason': None}

    @staticmethod
    def _page_section(sec):
        d = sec['distributor']
        return {'name': d['name'] if d else None, 'account': d['account'] if d else None,
                'cids': len(sec['cids']), 'state': sec['state'], 'stoppedReason': sec['stoppedReason']}

    def _section_account(self, sec):
        """The account whose client runs the section: its distributor's, or (no distributor named: a setup from
        before the distributor list) the client with a distributor key."""
        if sec['distributor'] is not None:
            return sec['distributor']['account']
        return self._legacy_distributor_account()

    def _advance(self, job):
        """Starts the run's next section, or ends the run with the combined report after the last one."""
        if self.job is not job:
            return
        job.distributor_sid = None
        self.pending.clear()
        self._sync_presence()
        index = job.section + 1
        if job.aborting:
            for sec in job.sections[index:]:
                self._skip_cids(job, sec, NOT_REACHED, 'aborted')
            index = len(job.sections)
        if index >= len(job.sections):
            self._finish_run(job)
            return
        job.section = index
        sec = job.sections[index]
        self.progress['section'] = index
        account = self._section_account(sec)
        if index > 0:
            self._launcher_command('restock_begin')  # harmless when it is on; a section may have ended it
        if account is not None and account in self._distributors:
            self._send_section(job, index)
        elif self.section_client_needed is not None and self._launcher is not None and account is not None:
            sec['state'] = 'launching'
            self._section_changed(job, index)
            self._call([self.section_client_needed], job, index, account)
        else:
            self.skip_section(job.id, index, 'distributor client not connected')

    def _send_section(self, job, index):
        sec = job.sections[index]
        account = self._section_account(sec)
        sid = self._distributors[account]
        job.distributor_sid = sid
        self._sync_presence()
        sec['state'] = 'running'
        self._section_changed(job, index)
        # One run section is today's single-distributor run: the stored settings exactly as stored. Several (and
        # upkeep): with the regional fields filled in, which the sections were assigned with (upkeep: and its
        # defaults).
        whole = job.kind == 'upkeep' or len(job.sections) > 1
        settings = dict(job.settings if whole else (self.settings.get() or job.settings))
        if sec['distributor'] is not None:
            settings['distributorCid'] = sec['distributor']['cid']
            settings['distributorName'] = sec['distributor']['name']
        later = job.sections[index + 1] if index + 1 < len(job.sections) else None
        section = {'index': index, 'count': len(job.sections), 'last': later is None,
                   'nextOnSameClient': later is not None and self._section_account(later) == account}
        if job.kind == 'upkeep':
            start = {'type': 'start_upkeep', 'cids': sorted(sec['cids']), 'settings': settings,
                     'reason': job.reason, 'section': section}
        else:
            start = {'type': 'start_run', 'selection': {'cids': sorted(sec['cids'])}, 'settings': settings,
                     'reason': job.reason, 'section': section}
            if job.estimates is not None:
                start['supplierStock'] = job.estimates
        name = sec['distributor']['name'] if sec['distributor'] else 'the logged-in character'
        logger.info(f"{job.kind.capitalize()} {job.id}: section {index + 1}/{len(job.sections)} on {account} as "
                    f"{name}, {len(sec['cids'])} character(s)")
        self._send(sid, 'distributor', start)

    def start_section(self, job_id, index):
        """The runner launched the section's client and it connected: starts the section. False when stale."""
        job = self.job
        if job is None or job.id != job_id or job.section != index or job.sections[index]['state'] != 'launching':
            return False
        if job.aborting:
            self._skip_cids(job, job.sections[index], NOT_REACHED, 'aborted')
            self._advance(job)
            return False
        if self._section_account(job.sections[index]) not in self._distributors:
            self.skip_section(job_id, index, 'distributor client not connected')
            return False
        self._send_section(job, index)
        return True

    def skip_section(self, job_id, index, reason):
        """Records the section's characters as skipped with `reason` and moves on. False when stale."""
        job = self.job
        if job is None or job.id != job_id or job.section != index or job.sections[index]['state'] == 'done':
            return False
        logger.info(f"{job.kind.capitalize()} {job.id}: section {index + 1}/{len(job.sections)} skipped: {reason}")
        self._skip_cids(job, job.sections[index], reason, reason)
        self._advance(job)
        return True

    def _skip_cids(self, job, sec, reason, stopped):
        reported = {o.get('cid') for o in job.outcomes}
        for cid in sec['cids']:
            if cid not in reported:
                self._record_own_outcome(job, cid, reason)
        sec['state'] = 'done'
        sec['stoppedReason'] = sec['stoppedReason'] or stopped
        self._section_changed(job, job.sections.index(sec))

    def _record_own_outcome(self, job, cid, reason):
        """An outcome Armada records itself (a character no section served): counts unchanged (upkeep: nothing
        bought or moved, its bag tanks as last reported)."""
        c = job.characters.get(cid) or {}
        tanks, kits = c.get('ceruleum', 0), c.get('repairKits', 0)
        name = f"{c.get('name', '?')}@{c.get('homeWorld', '?')}"
        if job.kind == 'upkeep':
            outcome = {'cid': cid, 'nameWorld': name, 'bought': 0, 'entrusted': 0, 'withdrawn': 0,
                       'bagTanks': tanks, 'retainerTanks': 0, 'creditsLeft': None, 'note': reason}
        else:
            outcome = {'cid': cid, 'nameWorld': name, 'tanksBefore': tanks, 'kitsBefore': kits, 'tanksAfter': tanks,
                       'kitsAfter': kits, 'skipReason': reason}
        self._put_outcome(job, outcome)
        if self.progress is not None and self.progress['jobId'] == job.id:
            self.progress['outcomes'][cid] = outcome
            self._progress_changed()

    def _section_changed(self, job, index):
        if self.progress is not None and self.progress['jobId'] == job.id:
            self.progress['sections'][index] = self._page_section(job.sections[index])
            self._progress_changed()

    def _section_report(self, job, report, reason_text=''):
        """The running section ended (its report, or reason_text when it ended without one)."""
        if job.kind == 'run' and len(job.sections) == 1:
            # A single-distributor run ends exactly as before: on the plugin's own report.
            if reason_text:
                self._end_job(reason_text=reason_text)
            else:
                self.last_report = {'kind': 'run', 'report': report, 'reason': job.reason,
                                    'ended_at': self._clock()}
                self._end_job(kind='run', report=report)
            return
        # Upkeep always combines its sections' reports, which keeps the outcomes Armada recorded itself.
        sec = job.sections[job.section]
        if isinstance(report, dict):
            outcomes = report.get('outcomes')
            for o in outcomes if isinstance(outcomes, list) else []:
                if job.kind == 'upkeep' and _valid_upkeep_outcome(o):
                    self._put_outcome(job, _upkeep_kept(o))
                elif job.kind == 'run' and _valid_outcome(o):
                    self._put_outcome(job, o)
            stopped = report.get('stoppedReason')
            sec['stoppedReason'] = stopped if isinstance(stopped, str) and stopped else None
            if job.kind == 'run':
                self._took_from_suppliers(job, report.get('suppliersGave'))
        else:
            sec['stoppedReason'] = reason_text or 'the report was invalid'
        if sec['stoppedReason'] == 'aborted':
            job.aborting = True
        self._skip_cids(job, sec, NOT_REACHED, sec['stoppedReason'])
        self._advance(job)

    @staticmethod
    def _took_from_suppliers(job, gave):
        if not isinstance(gave, list):
            return
        for g in gave:
            if not (isinstance(g, dict) and _is_int(g.get('cid'), 0, 2 ** 64 - 1)
                    and _is_int(g.get('tanks'), 0, 2 ** 31 - 1) and _is_int(g.get('kits'), 0, 2 ** 31 - 1)):
                continue
            total = job.suppliers_gave.setdefault(g['cid'], [0, 0])
            total[0] += g['tanks']
            total[1] += g['kits']
            for e in job.estimates or []:
                if e.get('cid') == g['cid']:
                    e['tanks'] = max(0, e.get('tanks', 0) - g['tanks'])
                    e['kits'] = max(0, e.get('kits', 0) - g['kits'])

    def _finish_run(self, job):
        """Ends a run (or upkeep) with its sections' combined report."""
        reasons = [sec['stoppedReason'] for sec in job.sections if sec['stoppedReason']]
        report = {'outcomes': job.outcomes,
                  'stoppedReason': 'aborted' if job.aborting else (reasons[-1] if reasons else None)}
        if job.kind == 'run':
            report['suppliersGave'] = [{'cid': cid, 'tanks': t, 'kits': k}
                                       for cid, (t, k) in job.suppliers_gave.items()]
        report['sections'] = [{'distributor': sec['distributor']['name'] if sec['distributor'] else None,
                               'account': self._section_account(sec), 'characters': len(sec['cids']),
                               'stoppedReason': sec['stoppedReason']} for sec in job.sections]
        self.last_report = {'kind': job.kind, 'report': report, 'reason': job.reason, 'ended_at': self._clock()}
        self._end_job(kind=job.kind, report=report)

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

    def begin_upkeep(self, reason):
        """
        Starts supplier upkeep: every supplier on a non-external account buys tanks into its retainers and keeps its
        bag stacks. A distributor cannot upkeep suppliers on its own account (its client would have to leave its
        character), so the first distributor's section has every supplier not on its account, and a second section,
        run by a distributor character on another account, has the first's own-account suppliers. Without such a
        distributor Armada records those as "own account: no other distributor". JobRejected when it cannot start.
        """
        if self.job is not None:
            raise JobRejected('A run or refresh is already in progress')
        settings = self._upkeep_settings()
        sections, unserved, suppliers, characters = self._plan_upkeep(settings)
        if sections:
            self._check_can_start(run=True)
        job = self._start(Job(id=uuid.uuid4().hex, kind='upkeep', selection=set(suppliers),
                              suppliers=set(suppliers.values()), reason=reason, started_at=self._clock(),
                              sections=sections, settings=settings, characters=characters))
        self.progress['sections'] = [self._page_section(sec) for sec in sections]
        self.progress['section'] = None
        for cid in unserved:
            self._record_own_outcome(job, cid, OWN_ACCOUNT)
        self._advance(job)
        return job

    def first_upkeep_account(self):
        """The account whose client upkeep would start on (its first section); None when none would start."""
        try:
            sections = self._plan_upkeep(self._upkeep_settings())[0]
        except JobRejected:
            return None
        return self._section_account(sections[0]) if sections else None

    def _upkeep_settings(self):
        """The regional settings with the upkeep defaults under them (stored settings may lack the upkeep keys)."""
        settings = self._regional_settings()
        if settings is None:
            raise JobRejected('No restock settings stored')
        from app.services.restock.settings import UPKEEP_DEFAULTS
        return {**UPKEEP_DEFAULTS, **settings}

    def _plan_upkeep(self, settings):
        """(sections, unserved cids, {supplier cid: account}, {cid: character}) for upkeep; JobRejected when there
        are no suppliers or no distributor. Suppliers with upkeep off (retainer target 0) are left to the plugin,
        which reports them "upkeep off" without visiting their account."""
        stored = self.accounts.all()
        external = self._external_accounts()
        supplier_cids = set(settings.get('suppliers') or [])
        suppliers = {c['cid']: n for n, chars in stored.items() if n not in external
                     for c in chars if c['cid'] in supplier_cids}
        if not suppliers:
            raise JobRejected('No suppliers to upkeep: tick suppliers on the Settings page')
        listed = settings.get('distributors') or []
        first = self._section(listed[0] if listed else None, [])
        account = self._section_account(first)
        if account is None:
            raise JobRejected('No distributor chosen: tick a distributor character on the Settings page')
        others = sorted(cid for cid, n in suppliers.items() if n != account)
        own = sorted(cid for cid, n in suppliers.items() if n == account)
        sections, unserved = [], []
        if others:
            sections.append(self._section(first['distributor'], others))
        if own:
            elsewhere = [d for d in listed if d.get('account') and d['account'] != account]
            second = next((d for d in elsewhere if d['account'] in self._distributors),
                          elsewhere[0] if elsewhere else None)
            if second is not None:
                sections.append(self._section(second, own))
            else:
                unserved = own
        characters = {c['cid']: {**c, 'account': n} for n, chars in stored.items() for c in chars}
        return sections, unserved, suppliers, characters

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
                              reason=reason, started_at=self._clock(), distributor_sid=self._first_distributor_sid()))
        self._to_job_distributor({'type': 'start_refresh', 'accounts': accounts})
        return job

    def _first_distributor_sid(self):
        """A connected distributor: the first listed in the settings that is connected, else any."""
        for d in (self._regional_settings() or {}).get('distributors') or []:
            if d.get('account') in self._distributors:
                return self._distributors[d['account']]
        return next(iter(self._distributors.values()), None)

    def abort(self, reason):
        """
        Asks the distributor to abort the active job; it ends on the distributor's report, and a run starts no
        further section. A run whose next section's client is still being launched ends now. False if no job.
        """
        job = self.job
        if job is None:
            return False
        logger.info(f"Abort requested ({reason})")
        job.aborting = True
        if job.distributor_sid is not None:
            self._to_job_distributor({'type': 'abort_run'})
        elif job.kind in ('run', 'upkeep') and job.sections and job.sections[job.section]['state'] == 'launching':
            self._skip_cids(job, job.sections[job.section], NOT_REACHED, 'aborted')
            self._advance(job)
        return True

    def _check_can_start(self, run=False):
        """A run can also start with no distributor connected when the runner can launch its sections' clients."""
        if self.job is not None:
            raise JobRejected('A run or refresh is already in progress')
        can_launch = run and self.section_client_needed is not None and self._launcher is not None
        if not self._distributors and not can_launch:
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
        self._sync_presence()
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
        self._sync_presence()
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

    def push_settings(self, sid=None):
        """Sends the stored settings to every distributor (or only `sid`, on its authentication), whenever they
        change."""
        settings = self.settings.get()
        if settings is None:
            return
        body = {'type': 'settings', 'settings': settings}
        if sid is not None:
            self._send(sid, 'distributor', body)
        else:
            self._to_distributors(body)

    def _regional_settings(self):
        """The stored settings with the regional fields filled in (see with_regional_defaults); None when unset."""
        settings = self.settings.get()
        if settings is None:
            return None
        from app.services.restock.settings import with_regional_defaults
        return with_regional_defaults(settings, self._legacy_distributor_account(settings.get('distributorCid')))

    def _legacy_distributor_account(self, cid=None):
        """
        The account a distributor from before the distributor list runs on: the account Armada stores the character
        `cid` under, else a connected client with a distributor key, else the newest non-revoked distributor key's.
        None when there is none.
        """
        if cid is not None:
            for account, chars in self.accounts.all().items():
                if any(c.get('cid') == cid for c in chars):
                    return account
        for conn in self._conns.values():
            if conn.authed and conn.role == 'distributor' and self._distributors.get(conn.account) == conn.sid:
                return conn.account
        key = (RestockKey.query.filter_by(role='distributor', revoked_at=None)
               .order_by(RestockKey.created_at.desc(), RestockKey.id.desc()).first())
        return key.account if key else None

    def _store_distributor_character(self, conn, body):
        cid, name, world = body.get('cid'), body.get('name'), body.get('world')
        if not (_is_int(cid, 0, 2 ** 64 - 1) and _is_text(name) and _is_text(world)):
            self._drop(conn, 'invalid distributor_character')
            return
        settings = self.settings.get()
        if settings is None:
            self._drop(conn, 'distributor_character without stored settings')
            return
        from app.services.restock.settings import with_regional_defaults
        entry = {'cid': cid, 'name': f'{name}@{world}', 'account': conn.account}
        listed = with_regional_defaults(
            settings, self._legacy_distributor_account(settings.get('distributorCid')))['distributors']
        if any(d['cid'] == cid for d in listed):
            listed = [entry if d['cid'] == cid else d for d in listed]
        else:
            listed.append(entry)
        settings = {**settings, 'distributorCid': cid, 'distributorName': f'{name}@{world}', 'distributors': listed}
        self.settings.put(settings, f'distributor:{conn.key_name}')
        logger.info(f"Distributor character {name}@{world} ({conn.account}) added; {len(listed)} distributor(s)")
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
        if conn.role in ('worker', 'distributor'):
            # A client speaks as its account's worker, or (an own client) as a distributor.
            as_worker = (conn.external or (to == 'armada' and body['type'] in ('hello', 'chars', 'hb'))
                         or (to == 'distributor' and body['type'] == 'result'))
            handler = self._from_worker if as_worker else self._from_distributor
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
            self._to_distributors({'type': 'account_update', 'account': conn.account, 'characters': characters})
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
            if self.job is not None and conn.sid != self.job.distributor_sid:
                self._drop(conn, 'run_status from a distributor not doing the job')
                return True
            text = str(body.get('text', ''))
            self._log_progress(text)
            self.set_status(text, bool(body.get('busy')))
        elif kind == 'run_plan':
            self._store_plan(conn, body.get('characters'))
        elif kind == 'run_outcome':
            self._store_outcome(conn, body.get('outcome'))
        elif kind == 'upkeep_outcome':
            self._store_upkeep_outcome(conn, body.get('outcome'))
        elif kind == 'run_report':
            if self.job is None or conn.sid != self.job.distributor_sid:
                self._drop(conn, 'run_report without a job')
                return True
            if self.job.kind in ('run', 'upkeep') and self.job.sections:
                self._section_report(self.job, body.get('report'))
                return True
            self.last_report = {'kind': body.get('kind'), 'report': body.get('report'),
                                'reason': self.job.reason, 'ended_at': self._clock()}
            self._end_job(kind=body.get('kind'), report=body.get('report'))
        else:
            return False
        return True

    def _live_job_progress(self, conn, kind):
        """The active job's progress for a run_plan / run_outcome from the live distributor; None (dropped) else."""
        if (self.job is None or conn.sid != self.job.distributor_sid or self.progress is None
                or self.progress['jobId'] != self.job.id):
            self._drop(conn, f'{kind} without a job')
            return None
        return self.progress

    def _store_plan(self, conn, characters):  # a run's sections each send one: their plans are appended
        progress = self._live_job_progress(conn, 'run_plan')
        if progress is None:
            return
        if not (isinstance(characters, list) and all(_valid_planned(c) for c in characters)):
            self._drop(conn, 'invalid run_plan')
            return
        planned = [{k: c[k] for k in ('cid', 'nameWorld', 'account', *PLAN_COUNTS)} for c in characters]
        if self.job.kind in ('run', 'upkeep') and self.job.sections and self.job.section > 0:
            progress['plan'] = progress['plan'] + planned
        else:
            progress['plan'] = planned
        self._progress_changed()

    def _store_outcome(self, conn, outcome):
        progress = self._live_job_progress(conn, 'run_outcome')
        if progress is None:
            return
        if self.job.kind == 'upkeep':
            self._drop(conn, 'run_outcome during upkeep')
            return
        if not _valid_outcome(outcome):
            self._drop(conn, 'invalid run_outcome')
            return
        kept = {k: outcome[k] for k in ('cid', 'nameWorld', *OUTCOME_COUNTS, 'skipReason')}
        progress['outcomes'][outcome['cid']] = kept
        if self.job.kind == 'run' and len(self.job.sections) > 1:
            self._put_outcome(self.job, kept)  # kept if the section ends without a report (disconnect)
        self._progress_changed()

    def _store_upkeep_outcome(self, conn, outcome):
        progress = self._live_job_progress(conn, 'upkeep_outcome')
        if progress is None:
            return
        if self.job.kind != 'upkeep':
            self._drop(conn, f'upkeep_outcome during a {self.job.kind}')
            return
        if not _valid_upkeep_outcome(outcome):
            self._drop(conn, 'invalid upkeep_outcome')
            return
        kept = _upkeep_kept(outcome)
        progress['outcomes'][outcome['cid']] = kept
        self._put_outcome(self.job, kept)  # kept if the section ends without a report (disconnect)
        self._progress_changed()

    @staticmethod
    def _put_outcome(job, outcome):
        """Adds a character's outcome to the run's, replacing an earlier one for the same character."""
        for i, o in enumerate(job.outcomes):
            if o.get('cid') == outcome['cid']:
                job.outcomes[i] = outcome
                return
        job.outcomes.append(outcome)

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
        if job is None or conn.sid != job.distributor_sid:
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
        if job is None or conn.sid != job.distributor_sid:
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
        elif kind == 'harbormaster_status' and to == 'armada':
            report = harbormaster_report(body)
            if report is None:
                self._drop(conn, 'invalid harbormaster_status')
                return
            self._harbormaster = (report, self._clock())
            self._harbormaster_changed()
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

    def _on_distributor_lost(self, sid):
        job = self.job
        if job is None or job.distributor_sid != sid:
            return
        if job.kind in ('run', 'upkeep') and job.sections:
            logger.warning(f"Distributor disconnected during section {job.section + 1} of {job.kind} {job.id}; "
                           f"going on with the next section")
            self._section_report(job, None, 'the distributor disconnected')
            return
        logger.warning(f"Distributor disconnected during {job.kind} {job.id}; ending it")
        self._end_job(reason_text='the distributor disconnected')

    # --- helpers ---

    def _claims_owner_cid(self, characters):
        """Whether any character is already stored under a non-external account."""
        external = self._external_accounts()
        owned = {c['cid'] for n, chars in self.accounts.all().items() if n not in external for c in chars}
        return any(c['cid'] in owned for c in characters)

    @staticmethod
    def _external_accounts():
        # A revoked key no longer counts: revoking a friend's key and adding an own one makes the account an own one
        return {k.account for k in RestockKey.query.filter_by(role='worker', external=True, revoked_at=None).all()}

    def _snapshot(self):
        external = self._external_accounts()
        return [{'nickname': nickname, 'characters': characters, 'online': nickname in self._workers,
                 'external': nickname in external}
                for nickname, characters in sorted(self.accounts.all().items())]

    def _send(self, sid, to, body, id=None, sender='armada'):
        self._emit(sid, 'msg', {'id': id or uuid.uuid4().hex, 'to': to, 'from': sender, 'body': body})

    def _presence_online(self):
        """What workers are told as distributor_presence: during a job, whether the distributor doing it (its
        current section) is connected; otherwise whether any own client (a possible distributor) is."""
        if self.job is not None and self.job.distributor_sid is not None:
            return self.job.distributor_sid in self._conns
        # Between a job's sections (or before its first starts) nobody holds the workers: no change to report.
        return bool(self._distributors) or (self.job is not None and self._presence_sent)

    def _sync_presence(self):
        """Tells every worker when distributor_presence changed (a paused worker restores multi-mode on offline)."""
        online = self._presence_online()
        if online == self._presence_sent:
            return False
        self._presence_sent = online
        self._to_workers({'type': 'distributor_presence', 'online': online})
        return True

    def _to_job_distributor(self, body):
        """To the distributor doing the active job (its current section)."""
        sid = self.job.distributor_sid if self.job is not None else None
        if sid is not None and sid in self._conns:
            self._send(sid, 'distributor', body)

    def _to_distributors(self, body, but=None):
        for sid in list(self._distributors.values()):
            if sid != but:
                self._send(sid, 'distributor', body)

    def _to_workers(self, body):
        for account, sid in list(self._workers.items()):
            self._send(sid, account, body)

    def _drop(self, conn, reason):
        logger.info(f"Dropped message from {conn.key_name}: {reason}")
