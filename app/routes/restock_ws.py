"""
Quartermaster /restock Socket.IO namespace: a thin adapter from Flask-SocketIO events to RestockRelay.

Refuses every connection unless RESTOCK_ENABLED (env ARMADA_RESTOCK_ENABLED) is set.
"""
import threading

from flask import current_app, request
from flask_socketio import Namespace

from app.services.restock.ratelimit import AuthRateLimiter
from app.services.restock.relay import RestockRelay
from app.services.restock.stores import AccountStore, SettingsStore
from app.utils.logging import get_logger

NAMESPACE = '/restock'
TICK_SECONDS = 15
EXTENSION = 'restock_relay'

logger = get_logger('Restock')


def get_relay():
    """The app's RestockRelay."""
    return current_app.extensions[EXTENSION]


def _client_ip():
    ip = request.remote_addr or '?'
    # Behind a local reverse proxy (Caddy, nginx) the client address is the first X-Forwarded-For entry.
    if ip in ('127.0.0.1', '::1'):
        forwarded = request.headers.get('X-Forwarded-For', '')
        if forwarded:
            ip = forwarded.split(',')[0].strip() or ip
    return ip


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
    """Creates the relay, stores it on the app and registers the /restock namespace."""
    lock = threading.RLock()

    def emit(sid, event, payload):
        socketio.emit(event, payload, to=sid, namespace=NAMESPACE)

    def disconnect(sid):
        socketio.server.disconnect(sid, namespace=NAMESPACE)

    relay = RestockRelay(emit, disconnect, AccountStore(), SettingsStore(), AuthRateLimiter())
    app.extensions[EXTENSION] = relay
    socketio.on_namespace(RestockNamespace(NAMESPACE, app, relay, lock))
    return relay
