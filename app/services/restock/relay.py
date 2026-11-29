"""
Quartermaster restock relay.

Every Quartermaster client (launcher, distributor, workers) connects to Armada's /restock Socket.IO namespace
and authenticates with a scoped key. The relay decides who each client is from its key, keeps the latest
account reports, and forwards messages between clients according to the routing rules in the design
(docs/superpowers/specs/2026-11-29-quartermaster-armada-design.md in the AutoRestock repo).

The relay is transport-agnostic: `emit(sid, event, payload)` and `disconnect(sid)` are injected, so it can be
tested without Socket.IO. All public methods are called from the Socket.IO handlers (or the tick task) inside
an app context.
"""
import time
import uuid
from dataclasses import dataclass, field

from app.models.restock import RestockKey
from app.utils.logging import get_logger

logger = get_logger('Restock')

AUTH_TIMEOUT = 10.0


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
    started_at: float = 0.0


def _valid_characters(characters):
    return isinstance(characters, list) and all(
        isinstance(c, dict) and isinstance(c.get('cid'), int) and not isinstance(c.get('cid'), bool)
        for c in characters)


class RestockRelay:

    def __init__(self, emit, disconnect, accounts, settings, limiter, clock=time.monotonic):
        self._emit = emit
        self._disconnect = disconnect
        self.accounts = accounts
        self.settings = settings
        self._limiter = limiter
        self._clock = clock
        self._conns = {}          # sid -> Connection
        self._by_key = {}         # key_id -> sid
        self._workers = {}        # account -> sid
        self._distributor = None  # sid
        self._launcher = None     # sid
        self.job = None

    # --- introspection ---

    def connected(self):
        """Authenticated connections, for the admin page."""
        return [{'role': c.role, 'account': c.account, 'key_name': c.key_name, 'external': c.external}
                for c in self._conns.values() if c.authed]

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
            self._to_distributor({'type': 'presence', 'account': conn.account, 'online': False})
        elif conn.role == 'distributor' and self._distributor == sid:
            self._distributor = None
            self._on_distributor_lost()
            self._to_workers({'type': 'distributor_presence', 'online': False})
        elif conn.role == 'launcher' and self._launcher == sid:
            self._launcher = None
        logger.info(f"Disconnected {conn.key_name}")

    def revoke(self, key_id):
        sid = self._by_key.get(key_id)
        if sid is not None:
            self._disconnect(sid)

    def tick(self):
        now = self._clock()
        for conn in list(self._conns.values()):
            if not conn.authed and now - conn.connected_at > AUTH_TIMEOUT:
                logger.info(f"Dropping unauthenticated connection from {conn.ip}")
                self._disconnect(conn.sid)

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
            self.accounts.put(conn.account, characters)
            self._to_distributor({'type': 'account_update', 'account': conn.account, 'characters': characters})
        elif to == 'armada' and kind == 'hb':
            pass
        else:
            self._drop(conn, f'{kind} to {to} not allowed')

    def _from_distributor(self, conn, id, to, body):
        self._drop(conn, f"{body['type']} to {to} not allowed")

    def _from_launcher(self, conn, id, to, body):
        self._drop(conn, f"{body['type']} to {to} not allowed")

    # --- hooks filled in by the job lifecycle ---

    def _on_launcher_connected(self):
        pass

    def _on_distributor_lost(self):
        pass

    # --- helpers ---

    def _snapshot(self):
        external = {k.account for k in RestockKey.query.filter_by(role='worker', external=True).all()}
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
