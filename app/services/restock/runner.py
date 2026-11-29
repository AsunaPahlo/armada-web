"""
Quartermaster restock: starting a run, directly or unattended.

When the distributor is connected a run starts at once. An unattended start (schedule, or "Restock now" with no
distributor) puts the launcher in restock mode, asks it to launch the distributor key's account, waits up to the
settings' step timeout for the distributor to authenticate, then starts the run; the client it launched is closed
again when that run ends. Failures (launcher offline, launch refused, distributor did not connect) end restock mode,
close what was launched and send an alert.

The wait runs in a background task (`spawn`) and never holds the relay's lock while sleeping; every call into the
relay is made under `relay.lock`.
"""
import time

import gevent

from app.services.restock.relay import HEARTBEAT_INTERVAL, JobRejected
from app.utils.logging import get_logger

logger = get_logger('Restock')

POLL_SECONDS = 1.0
DEFAULT_STEP_TIMEOUT_MINUTES = 5


def _default_notify(message, severity='info'):
    from app.services.alert_service import AlertService
    AlertService().send_restock_notice(message, severity)


class StartFailed(Exception):
    """An unattended start could not go on; the message is the alert text after 'Restock could not start: '."""


class LaunchRefused(StartFailed):
    """The launcher refused to launch the distributor's client, so there is nothing to close."""


class RestockRunner:

    def __init__(self, relay, sleep=gevent.sleep, clock=time.monotonic, spawn=gevent.spawn, notify=_default_notify):
        self._relay = relay
        self._sleep = sleep
        self._clock = clock
        self._spawn = spawn
        self._notify = notify
        self.busy = False            # an unattended start is in progress (launching / waiting)
        self._abort = False
        self._replies = {}           # launcher command id -> reply body
        self._close_after = None     # (job id, account) of the run whose client the runner launched
        relay.on_launcher_reply(self._on_launcher_reply)
        relay.on_job_end(self._on_job_end)

    def start(self, cids, reason, include_external=frozenset(), unattended=False):
        """(ok, message). Unattended without a distributor: (True, ...) once the launch sequence is under way."""
        relay = self._relay
        with relay.lock:
            if self.busy or relay.job is not None:
                logger.info(f"Restock start ({reason}) skipped: a run is in progress")
                return False, 'A run or refresh is already in progress'
            if relay.connected_distributor():
                try:
                    relay.begin_run(cids, reason, include_external)
                except JobRejected as e:
                    return False, e.reason
                return True, 'Run started'
            if not unattended:
                return False, 'The distributor is not connected'
            settings = relay.settings.get()
            account = relay.distributor_account()
            failure = None
            if settings is None:
                failure = 'no restock settings stored'
            elif not relay.launcher_connected():
                failure = 'launcher offline'
            elif account is None:
                failure = 'no distributor key'
            if failure is None:
                self.busy, self._abort = True, False
                timeout = 60.0 * (settings.get('stepTimeoutMinutes') or DEFAULT_STEP_TIMEOUT_MINUTES)
        if failure is not None:
            return False, self._fail(failure)
        self._spawn(lambda: self._unattended(cids, reason, include_external, account, timeout))
        return True, f'Launching the distributor client ({account})'

    def abort(self, reason='manual'):
        """Stops an unattended start that is still waiting, or asks the distributor to abort the job."""
        with self._relay.lock:
            if self.busy:
                self._abort = True
                return True
            return self._relay.abort(reason)

    # --- the unattended sequence (background) ---

    def _unattended(self, cids, reason, include_external, account, timeout):
        relay = self._relay
        launched = False
        started = False
        try:
            with relay.lock:
                relay.launcher_command('restock_begin')
                relay.set_status(f'Launching the distributor client ({account})', True)
                launch_id = relay.send_launcher('launch', account)
                if launch_id is None:
                    raise StartFailed('launcher offline')
                launched = True
            self._wait_for_distributor(launch_id, account, timeout)
            with relay.lock:
                try:
                    job = relay.begin_run(cids, reason, include_external)
                except JobRejected as e:
                    raise StartFailed(e.reason[:1].lower() + e.reason[1:])
                started = True
                self._close_after = (job.id, account)
                logger.info(f"Unattended run {job.id} started after launching {account}")
        except StartFailed as e:
            if isinstance(e, LaunchRefused):
                launched = False
            self._fail(str(e))
        except Exception:
            logger.exception('Unattended restock start failed')
            self._fail('internal error')
        finally:
            with relay.lock:
                self.busy = False
                self._replies.clear()
                # A job someone else started in the meantime (e.g. in game) keeps the client and restock mode.
                if not started and relay.job is None:
                    if launched:
                        relay.send_launcher('close', account)
                    relay.launcher_command('restock_end')
                    relay.set_status('', False)

    def _wait_for_distributor(self, launch_id, account, timeout):
        relay = self._relay
        deadline = self._clock() + timeout
        last_heartbeat = self._clock()
        while True:
            with relay.lock:
                if self._abort:
                    raise StartFailed('aborted')
                reply = self._replies.pop(launch_id, None)
                if reply is not None and not reply.get('ok'):
                    raise LaunchRefused(f"the launcher could not launch {account}: {reply.get('error')}")
                if relay.connected_distributor():
                    return
                if self._clock() >= deadline:
                    raise StartFailed('the distributor did not connect')
                if self._clock() - last_heartbeat >= HEARTBEAT_INTERVAL:
                    relay.launcher_command('heartbeat')
                    last_heartbeat = self._clock()
            self._sleep(POLL_SECONDS)

    def _fail(self, failure):
        message = f'Restock could not start: {failure}'
        logger.warning(message)
        try:
            self._notify(message, 'warning')
        except Exception:
            logger.exception('Restock alert failed')
        return message

    # --- relay hooks (called under the relay's lock) ---

    def _on_launcher_reply(self, id, body):
        if self.busy:
            self._replies[id] = body

    def _on_job_end(self, job, kind, report, reason_text):
        if self._close_after is not None and self._close_after[0] == job.id:
            _, account = self._close_after
            self._close_after = None
            logger.info(f"Closing the distributor client ({account}) launched for run {job.id}")
            self._relay.send_launcher('close', account)
