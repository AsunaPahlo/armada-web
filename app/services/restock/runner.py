"""
Quartermaster restock: starting a run, directly or unattended.

When the distributor is connected a run starts at once. An unattended start (schedule, or "Restock now" with no
distributor) puts the launcher in restock mode, asks it to launch the distributor key's account, waits up to the
settings' step timeout for the distributor to authenticate, then starts the run. It launches only when the
launcher's `status` says the client is not running, and only a client it launched is closed again, after the run.
Failures (launcher offline, launch refused, distributor did not connect) close what was launched, end restock mode
and send an alert. A close is always answered (or timed out) before restock mode ends: the launcher refuses a close
outside restock mode.

A run with several distributor characters runs in sections (see the relay). When a later section's distributor
client is not connected, the relay asks the runner (section_client_needed): it launches that client the same way,
waits up to the step timeout, then starts the section, or has the relay skip it ("distributor client unavailable:
..."). Every client the runner launched for a run is closed once the run ends, before restock mode ends.

Supplier upkeep (start_upkeep) starts the same way, on its first section's client; with no section to run (every
supplier on the only distributor's account) it starts, and finishes, without launching anything.

The wait runs in a background task (`spawn`) and never holds the relay's lock while sleeping; every call into the
relay is made under `relay.lock`.
"""
import time

import gevent

from app.services.restock.relay import HEARTBEAT_INTERVAL, JobRejected
from app.utils.logging import get_logger

logger = get_logger('Restock')

POLL_SECONDS = 1.0
STATUS_TIMEOUT = 30.0   # how long to wait for the launcher's answer to `status` before launching anyway
CLOSE_TIMEOUT = 60.0    # how long to wait for the launcher's answer to `close` before ending restock mode anyway
DEFAULT_STEP_TIMEOUT_MINUTES = 5


def _default_notify(message, severity='info'):
    from app.services.alert_service import AlertService
    AlertService().send_restock_notice(message, severity)


class StartFailed(Exception):
    """An unattended start could not go on; the message is the alert text after 'Restock could not start: '."""


class LaunchRefused(StartFailed):
    """The launcher refused to launch the distributor's client, so there is nothing to close."""


class Aborted(StartFailed):
    """Someone aborted the start while it waited: not a failure, so no warning."""

    def __init__(self):
        super().__init__('aborted')


class RestockRunner:

    def __init__(self, relay, sleep=gevent.sleep, clock=time.monotonic, spawn=gevent.spawn, notify=_default_notify):
        self._relay = relay
        self._sleep = sleep
        self._clock = clock
        self._spawn = spawn
        self._notify = notify
        self.busy = False            # an unattended start is in progress (launching / waiting)
        self._launching = False      # a run section's distributor client is being launched
        self._abort = False
        self._replies = {}           # launcher command id -> reply body
        self._close_after = None     # (job id, [accounts]) of the run whose clients the runner launched
        self._last_heartbeat = 0.0
        relay.on_launcher_reply(self._on_launcher_reply)
        relay.on_job_end(self._on_job_end)
        relay.section_client_needed = self._on_section_client_needed

    def start(self, cids, reason, include_external=frozenset(), unattended=False):
        """(ok, message). Unattended without a distributor: (True, ...) once the launch sequence is under way."""
        relay = self._relay
        return self._start_job('Restock', 'Run started', reason, unattended,
                               lambda: relay.begin_run(cids, reason, include_external),
                               lambda: relay.first_section_account(cids, include_external))

    def start_upkeep(self, reason, unattended=False):
        """Supplier upkeep, started like a run: (ok, message)."""
        relay = self._relay
        return self._start_job('Upkeep', 'Upkeep started', reason, unattended,
                               lambda: relay.begin_upkeep(reason), relay.first_upkeep_account, without_client=True)

    def _start_job(self, what, started, reason, unattended, begin, first_account, without_client=False):
        """
        Starts a job with begin() (the relay's begin_run or begin_upkeep), or unattended, launches the client of
        first_account() first. without_client: a job no client is needed for (first_account() is None) begins at once.
        """
        relay = self._relay
        with relay.lock:
            if self.busy or relay.job is not None:
                logger.info(f"{what} start ({reason}) skipped: a run is in progress")
                return False, 'A run or refresh is already in progress'
            if relay.harbormaster_in_maintenance():
                logger.info(f"{what} start ({reason}) skipped: Harbormaster is in game maintenance")
                return False, 'Harbormaster is in game maintenance'
            if relay.connected_distributor():
                try:
                    begin()
                except JobRejected as e:
                    return False, e.reason
                return True, started
            if not unattended:
                return False, 'The distributor is not connected'
            settings = relay.settings.get()
            account = first_account()
            failure = None
            if without_client and settings is not None and account is None:
                try:  # no client to launch first: the job has nothing to do, or the relay says why it cannot start
                    begin()
                    return True, started
                except JobRejected as e:
                    failure = e.reason[:1].lower() + e.reason[1:]
            elif settings is None:
                failure = 'no restock settings stored'
            elif not relay.launcher_connected():
                failure = 'launcher offline'
            elif account is None:
                failure = 'no distributor chosen'
            if failure is None:
                self.busy, self._abort = True, False
                timeout = 60.0 * (settings.get('stepTimeoutMinutes') or DEFAULT_STEP_TIMEOUT_MINUTES)
        if failure is not None:
            return False, self._fail(failure)
        try:
            self._spawn(lambda: self._unattended(begin, reason, account, timeout))
        except Exception:
            logger.exception('Could not start the unattended restock task')
            with relay.lock:
                self.busy = False
            return False, self._fail('the background task could not be started')
        return True, f'Launching the distributor client ({account})'

    def abort(self, reason='manual'):
        """Stops an unattended start that is still waiting, or asks the distributor to abort the job."""
        with self._relay.lock:
            if self.busy:
                self._abort = True
                return True
            return self._relay.abort(reason)

    # --- the unattended sequence (background) ---

    def _unattended(self, begin, reason, account, timeout):
        relay = self._relay
        ours = False         # Armada started the client (status said not running), so it closes it afterwards
        handed_over = False  # a job now owns the client and restock mode
        deadline = self._clock() + timeout
        try:
            with relay.lock:
                relay.launcher_command('restock_begin')
                self._last_heartbeat = self._clock()
                relay.set_status(f'Launching the distributor client ({account})', True)
            running = self._client_running(account, deadline)
            launch_id = None
            if running is not True:
                with relay.lock:
                    launch_id = relay.send_launcher('launch', account)
                    if launch_id is None:
                        raise StartFailed('launcher offline')
                    ours = running is False
            self._wait_for_distributor(launch_id, account, deadline)
            with relay.lock:
                try:
                    job = begin()
                    logger.info(f"Unattended {job.kind} {job.id} started")
                except JobRejected as e:
                    job = relay.job
                    if job is None:
                        raise StartFailed(e.reason[:1].lower() + e.reason[1:])
                    logger.info(f"Unattended start ({reason}) gave way to {job.kind} {job.id} ({job.reason})")
                handed_over = True
                if ours:
                    self._close_later(job.id, account)
        except LaunchRefused as e:
            ours = False
            self._fail(str(e))
        except Aborted:
            logger.info(f'Unattended restock start ({reason}) aborted')
            self._send_alert('Restock aborted', 'info')
        except StartFailed as e:
            self._fail(str(e))
        except Exception:
            logger.exception('Unattended restock start failed')
            self._fail('internal error')
        finally:
            with relay.lock:
                # A job someone else started in the meantime keeps restock mode (and closes our client, above).
                clean_up = not handed_over and relay.job is None
                if not clean_up:
                    self.busy = False
                    self._replies.clear()
            if clean_up:
                self._close_and_end_restock_mode([account] if ours else [], reset_status=True)

    def _close_later(self, job_id, account):
        """Remembers that the runner launched account's client for the job, to close it when the job ends."""
        if self._close_after is not None and self._close_after[0] == job_id:
            if account not in self._close_after[1]:
                self._close_after[1].append(account)
        else:
            self._close_after = (job_id, [account])

    def _close_and_end_restock_mode(self, accounts, reset_status=False):
        """Closes each account's client and waits for each answer, then ends restock mode; clears busy."""
        relay = self._relay
        try:
            for account in accounts:
                try:
                    with relay.lock:
                        close_id = relay.send_launcher('close', account)
                    reply = None
                    if close_id is not None:
                        reply = self._poll(lambda: self._replies.pop(close_id, None),
                                           self._clock() + CLOSE_TIMEOUT, abortable=False)
                    if reply is None or not reply.get('ok'):
                        why = 'no answer yet' if reply is None else reply.get('error') or 'refused'  # may close later
                        message = f'Restock: the distributor client ({account}) was not closed: {why}'
                        logger.warning(message)
                        self._send_alert(message)
                except Exception:
                    logger.exception(f'Closing the distributor client ({account}) failed')
        finally:
            with relay.lock:
                self.busy = False
                self._replies.clear()
                if relay.job is None:  # a job started meanwhile owns restock mode now
                    relay.launcher_command('restock_end')
                    if reset_status:
                        relay.set_status('', False)

    def _client_running(self, account, deadline, alive=None):
        """Whether the launcher says the account's client is running; None when it cannot tell."""
        with self._relay.lock:
            status_id = self._relay.send_launcher('status', account)
            if status_id is None:
                raise StartFailed('launcher offline')
        reply = self._poll(lambda: self._replies.pop(status_id, None),
                           min(deadline, self._clock() + STATUS_TIMEOUT), alive=alive)
        if reply is None or not reply.get('ok') or not isinstance(reply.get('running'), bool):
            logger.info(f"No usable status for {account} ({reply}); launching, and not closing it afterwards")
            return None
        return reply['running']

    def _wait_for_distributor(self, launch_id, account, deadline, alive=None):
        def check():
            reply = self._replies.pop(launch_id, None) if launch_id else None
            if reply is not None and not reply.get('ok'):
                raise LaunchRefused(f"the launcher could not launch {account}: {reply.get('error')}")
            return True if self._relay.distributor_connected(account) else None
        if self._poll(check, deadline, alive=alive) is None:
            raise StartFailed('the distributor did not connect')

    def _poll(self, check, deadline, abortable=True, alive=None):
        """
        Calls check() under the relay's lock every POLL_SECONDS until it returns something other than None, and
        returns that; None at the deadline. Keeps restock mode alive with heartbeats; Aborted on abort(), or once
        alive() (when given) says the job it waits for has ended.
        """
        relay = self._relay
        while True:
            with relay.lock:
                if (abortable and self._abort) or (alive is not None and not alive()):
                    raise Aborted()
                result = check()
                if result is not None:
                    return result
                if self._clock() >= deadline:
                    return None
                if self._clock() - self._last_heartbeat >= HEARTBEAT_INTERVAL:
                    relay.launcher_command('heartbeat')
                    self._last_heartbeat = self._clock()
            self._sleep(POLL_SECONDS)

    def _fail(self, failure):
        message = f'Restock could not start: {failure}'
        logger.warning(message)
        self._send_alert(message)
        return message

    def _send_alert(self, message, severity='warning'):
        try:
            self._notify(message, severity)
        except Exception:
            logger.exception('Restock alert failed')

    # --- relay hooks (called under the relay's lock) ---

    def _on_launcher_reply(self, id, body):
        if self.busy or self._launching:
            self._replies[id] = body

    def _on_job_end(self, job, kind, report, reason_text):
        if self._close_after is None or self._close_after[0] != job.id:
            return
        _, accounts = self._close_after
        self._close_after = None
        logger.info(f"Closing the distributor client ({', '.join(accounts)}) launched for {job.kind} {job.id}")
        self._relay.hold_restock_end()
        self.busy, self._abort = True, False
        self._last_heartbeat = self._clock()  # the relay kept restock mode alive during the job
        try:
            self._spawn(lambda: self._close_and_end_restock_mode(accounts))
        except Exception:
            logger.exception('Could not start the close task; closing without waiting for the answer')
            self.busy = False
            for account in accounts:
                self._relay.send_launcher('close', account)
            self._relay.launcher_command('restock_end')

    def _on_section_client_needed(self, job, index, account):
        """Relay hook (under its lock): a run section's distributor client is not connected; launch it."""
        if self.busy or self._launching:
            self._relay.skip_section(job.id, index, 'distributor client unavailable: the runner is busy')
            return
        minutes = (job.settings or {}).get('stepTimeoutMinutes') or DEFAULT_STEP_TIMEOUT_MINUTES
        self._launching = True
        self._last_heartbeat = self._clock()
        self._relay.set_status(f'Launching the distributor client ({account})', True)
        try:
            self._spawn(lambda: self._launch_section(job.id, index, account, 60.0 * minutes))
        except Exception:
            logger.exception('Could not start the section launch task')
            self._launching = False
            self._relay.skip_section(job.id, index, 'distributor client unavailable: internal error')

    def _launch_section(self, job_id, index, account, timeout):
        """
        Background: launches the section's client, waits for it, then starts the section or has it skipped. A client
        it launched is recorded for closing at once, so the run's end closes it (before restock mode ends) however
        the section goes. It gives up as soon as the run has ended (abort).
        """
        relay = self._relay
        deadline = self._clock() + timeout

        def alive():
            return relay.job is not None and relay.job.id == job_id

        outcome, why = 'skip', 'internal error'
        try:
            running = self._client_running(account, deadline, alive)
            launch_id = None
            if running is not True:
                with relay.lock:
                    launch_id = relay.send_launcher('launch', account)
                    if launch_id is None:
                        raise StartFailed('launcher offline')
                    if running is False:
                        self._close_later(job_id, account)
            try:
                self._wait_for_distributor(launch_id, account, deadline, alive)
            except LaunchRefused:
                with relay.lock:  # nothing was launched: nothing to close
                    if self._close_after is not None and self._close_after[0] == job_id:
                        self._close_after[1][:] = [a for a in self._close_after[1] if a != account]
                raise
            outcome = 'start'
        except Aborted:
            outcome = 'abort'
        except StartFailed as e:  # LaunchRefused included
            why = str(e)
        except Exception:
            logger.exception(f'Launching the distributor client ({account}) for a run section failed')
        if outcome == 'skip':
            message = f'Restock: the distributor client for section {index + 1} is unavailable: {why}'
            logger.warning(message)
            self._send_alert(message)
        with relay.lock:
            self._launching = False  # before the relay moves on: the next section may need a launch too
            if relay.status == (f'Launching the distributor client ({account})', True):
                relay.set_status('', False)  # however it went: the client (if any) reports its own status now
            if not alive():
                return  # the run ended meanwhile; its end closes what was launched
            if outcome == 'start':
                relay.start_section(job_id, index)
            elif outcome == 'abort':
                relay.abort('manual')
            else:
                relay.skip_section(job_id, index, f'distributor client unavailable: {why}')

