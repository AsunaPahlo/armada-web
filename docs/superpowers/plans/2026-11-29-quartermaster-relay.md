# Quartermaster Relay and Keys Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Armada gets a `/restock` Socket.IO namespace that authenticates Quartermaster clients with scoped keys and
relays messages between the distributor, workers and the launcher, with the job lock and restock-mode ownership the
design requires, plus an admin page for keys and a settings import endpoint.

**Architecture:** A transport-agnostic `RestockRelay` (pure Python, injected `emit` / `disconnect` / clock / stores)
holds connections, routing rules and the active job. A thin `RestockNamespace` adapts Flask-SocketIO events to it.
Keys, latest account reports and restock settings live in three new SQLAlchemy tables. A background task calls
`relay.tick()` every 15 s for auth timeouts, launcher heartbeats and job timeouts.

**Tech Stack:** Flask 3.1, Flask-SocketIO 5.6 (gevent), Flask-SQLAlchemy, Flask-Login, pytest.

**Spec:** `C:\Users\Asuna\RiderProjects\AutoRestock\docs\superpowers\specs\2026-11-29-quartermaster-armada-design.md`
(sections "The `/restock` channel", "Keys and security", "Configuration", and the wire-contract appendix).

## Global Constraints

- Feature flag `ARMADA_RESTOCK_ENABLED` (env), default `false`. When false: `/restock` refuses every connection and
  every `/restock/...` HTTP route returns 404.
- Every `/restock/...` HTTP route requires a logged-in **admin** (`login_required` + `admin_required`).
- State-changing HTTP routes are JSON POSTs that require header `X-CSRF-Token` equal to the session's token.
- Keys: 32 random bytes as 64 hex chars (`secrets.token_hex(32)`), shown once; only `sha256(key).hexdigest()` stored.
- Roles: `launcher`, `distributor`, `worker`. `account` required for `worker` and `distributor`, empty for
  `launcher`. `external` only allowed for `worker`.
- Auth failures: at most 5 per IP per 60 s; the 6th within the window is refused without checking the key.
- Unauthenticated connections are disconnected after 10 s.
- Launcher heartbeat during a job: every 60 s. A job with no `run_report` after 6 h is ended by Armada.
- Wire format exactly as the spec's appendix (event names `auth`, `auth_ok`, `auth_failed`, `msg`; body `type`
  values as listed). Do not invent extra body types.
- Existing `/plugin` namespace, `api_keys` table and all 153 existing tests are untouched and keep passing.
- Logger name `Restock` (`app.utils.logging.get_logger('Restock')`); every dropped message is logged at INFO with the
  sender's key name and the reason.

## Review Focus

1. A worker key sending `order`, `launcher`, `start_run` or `request_run` bodies: must be dropped, never forwarded.
2. A `result` with an id that was never sent to that worker (or was sent to a different worker): must be dropped.
3. The distributor disconnecting mid-job: job ends, launcher gets `restock_end`, workers get
   `distributor_presence {online:false}`, pending orders are discarded.
4. Revoking a key while its client is connected: the connection is dropped immediately and a reconnect fails.
5. Feature flag off with valid keys: no connection is accepted and no page is served.

Each has a named test in the task that owns it.

---

## File structure

- Create `app/models/restock.py`: `RestockKey`, `RestockAccount`, `RestockSettingsRecord`.
- Create `app/services/restock/__init__.py` (empty), `app/services/restock/ratelimit.py`,
  `app/services/restock/relay.py`, `app/services/restock/stores.py`.
- Create `app/routes/restock_ws.py` (namespace adapter + `init_restock(app, socketio)`).
- Create `app/routes/restock.py` (blueprint `restock_bp`, url prefix `/restock`).
- Create `app/utils/csrf.py`.
- Create `app/templates/restock/keys.html`.
- Modify `app/config.py`, `app/__init__.py`, `app/templates/base.html` (nav link), `docker/gunicorn.conf.py`,
  `.env.example`, `README.md` (pointer), create `docs/restock.md`.
- Tests: `tests/test_restock_keys.py`, `tests/test_restock_ratelimit.py`, `tests/test_restock_relay.py`,
  `tests/test_restock_jobs.py`, `tests/test_restock_ws.py`, `tests/test_restock_routes.py`.

Run the suite with: `.venv/Scripts/python.exe -m pytest -q` (from the repo root).

---

### Task 1: Config, feature flag and CSRF helper

**Files:** Modify `app/config.py`, `app/__init__.py`; Create `app/utils/csrf.py`; Test `tests/test_restock_routes.py`

**Interfaces:**
- Produces: `Config.RESTOCK_ENABLED: bool`, `Config.PUBLIC_URL: str`; `csrf.csrf_token() -> str` (creates and stores
  `session['csrf_token']` on first use), `csrf.csrf_required` decorator (403 JSON `{'success': False, 'message':
  'Invalid CSRF token'}` when the header is missing or wrong); template global `csrf_token`.

- [ ] **Step 1: Write the failing tests**

```python
def test_restock_enabled_defaults_false(monkeypatch):
    monkeypatch.delenv('ARMADA_RESTOCK_ENABLED', raising=False)
    import importlib, app.config as cfg
    importlib.reload(cfg)
    assert cfg.Config.RESTOCK_ENABLED is False

def test_restock_enabled_parses_true(monkeypatch):
    monkeypatch.setenv('ARMADA_RESTOCK_ENABLED', 'true')
    import importlib, app.config as cfg
    importlib.reload(cfg)
    assert cfg.Config.RESTOCK_ENABLED is True

def test_csrf_required_rejects_missing_and_wrong_token(app):
    # register a throwaway route guarded by csrf_required; POST without header -> 403,
    # with a wrong header -> 403, with session token -> 200
```

- [ ] **Step 2: Run to verify they fail** — `pytest tests/test_restock_routes.py -q`. Expected: FAIL (attribute /
  module missing).

- [ ] **Step 3: Implement.** `RESTOCK_ENABLED = os.environ.get('ARMADA_RESTOCK_ENABLED', 'false').lower() in ('1',
  'true', 'yes')`; `PUBLIC_URL = os.environ.get('ARMADA_PUBLIC_URL', '')`. Compare tokens with
  `hmac.compare_digest`. Register `csrf_token` as a Jinja global in `create_app`.

- [ ] **Step 4: Run the tests** — Expected: PASS. Run the whole suite — Expected: 153 + new passing.

- [ ] **Step 5: Commit** — `git commit -m "feat(restock): feature flag, public URL and CSRF helper"`

### Task 2: Models

**Files:** Create `app/models/restock.py`; Modify `app/__init__.py` (import module before `db.create_all()`);
Test `tests/test_restock_keys.py`

**Interfaces:**
- Produces:
  - `RestockKey` (table `restock_keys`): `id`, `name` (100), `role` (20), `account` (100, default `''`),
    `external` (bool), `key_hash` (64, unique, indexed), `created_at`, `created_by`, `last_used_at`, `revoked_at`.
    - `RestockKey.create(name, role, account, external, created_by) -> tuple[RestockKey, str]` (model not yet
      committed, plaintext key). Raises `ValueError` with a user-facing message for: empty name, unknown role,
      missing account for worker/distributor, account given for launcher, external on a non-worker.
    - `RestockKey.validate(plaintext) -> RestockKey | None`: matches the hash, not revoked; sets `last_used_at` and
      commits.
    - `revoke()`: sets `revoked_at` (caller commits).
    - `to_dict() -> dict` without the hash.
  - `RestockAccount` (table `restock_accounts`): `nickname` (PK), `characters_json` (Text), `updated_at`.
  - `RestockSettingsRecord` (table `restock_settings`): `id` (always 1), `settings_json` (Text), `updated_at`,
    `updated_by`.

- [ ] **Step 1: Write the failing tests**

```python
def test_create_returns_plaintext_and_stores_only_hash(db):
    key, plain = RestockKey.create('Main worker', 'worker', 'ThePahlos', False, 'admin')
    db.session.add(key); db.session.commit()
    assert len(plain) == 64
    assert key.key_hash == hashlib.sha256(plain.encode()).hexdigest()
    assert plain not in json.dumps(key.to_dict())

def test_validate_accepts_live_key_and_rejects_revoked(db): ...   # validate(plain) is key; after revoke() -> None
def test_validate_rejects_unknown_and_empty(db): ...             # validate('') and validate('00'*32) -> None

@pytest.mark.parametrize('role,account,external', [
    ('worker', '', False), ('distributor', '', False), ('launcher', 'X', False),
    ('distributor', 'X', True), ('admin', 'X', False)])
def test_create_rejects_invalid_scope(db, role, account, external):
    with pytest.raises(ValueError): RestockKey.create('k', role, account, external, 'admin')
```

- [ ] **Step 2: Run** — Expected: FAIL (module missing).
- [ ] **Step 3: Implement** the three models as specified.
- [ ] **Step 4: Run** — Expected: PASS; full suite green.
- [ ] **Step 5: Commit** — `feat(restock): key, account and settings models`

### Task 3: Stores and rate limiter

**Files:** Create `app/services/restock/stores.py`, `app/services/restock/ratelimit.py`;
Test `tests/test_restock_ratelimit.py` (+ store tests in `tests/test_restock_keys.py`)

**Interfaces:**
- Produces:
  - `AccountStore`: `all() -> dict[str, list[dict]]`, `put(nickname: str, characters: list[dict]) -> None`
    (upsert + commit).
  - `SettingsStore`: `get() -> dict | None`, `put(settings: dict, username: str) -> None`.
  - `AuthRateLimiter(limit=5, window=60.0, clock=time.monotonic)`: `blocked(ip) -> bool`, `fail(ip) -> None`.
    Failures older than `window` no longer count.

- [ ] **Step 1: Write the failing tests**

```python
def test_rate_limiter_blocks_sixth_failure_within_window():
    t = [0.0]; rl = AuthRateLimiter(clock=lambda: t[0])
    for _ in range(5): assert not rl.blocked('1.2.3.4'); rl.fail('1.2.3.4')
    assert rl.blocked('1.2.3.4')
    assert not rl.blocked('5.6.7.8')

def test_rate_limiter_forgets_after_window(): ...   # advance t by 61 -> not blocked
def test_account_store_round_trip_and_upsert(db): ...
def test_settings_store_none_until_put(db): ...
```

- [ ] **Step 2: Run** — Expected: FAIL. **Step 3: Implement.** **Step 4: Run** — Expected: PASS.
- [ ] **Step 5: Commit** — `feat(restock): account/settings stores and auth rate limiter`

### Task 4: Relay — connections, auth, presence, account data

**Files:** Create `app/services/restock/relay.py`; Test `tests/test_restock_relay.py`

**Interfaces:**
- Consumes: `RestockKey.validate`, `AccountStore`, `SettingsStore`, `AuthRateLimiter`.
- Produces:
  - `class RestockRelay(emit, disconnect, accounts: AccountStore, settings: SettingsStore, limiter:
    AuthRateLimiter, clock=time.monotonic)` where `emit(sid, event, payload)` and `disconnect(sid)` are callables.
  - `on_connect(sid, ip) -> None`, `on_auth(sid, payload) -> None`, `on_msg(sid, envelope) -> None`,
    `on_disconnect(sid) -> None`, `tick() -> None`, `revoke(key_id: int) -> None`.
  - Read-only for later tasks/plans: `connected() -> list[dict]` (`{role, account, key_name, external}`),
    `job -> Job | None`.
  - Every message Armada originates is `emit(sid, 'msg', {'id': <uuid4 hex>, 'to': <role/account>, 'from':
    'armada', 'body': {...}})`.

Rules this task implements (spec "The `/restock` channel"):
- `on_auth`: rate-limited IP → `auth_failed {error: 'Too many attempts'}` + disconnect. Invalid key → count failure,
  `auth_failed {error: 'Invalid key'}` + disconnect. Valid: if the same key already has a live sid, disconnect the
  old sid first. If the role is `distributor` or `launcher` and another key of that role is live →
  `auth_failed {error: 'Another distributor is connected'}` (or launcher) + disconnect. Otherwise `auth_ok`.
  - Distributor on auth: gets `accounts_snapshot` (every stored account, `online` from live worker sids, `external`
    from the account's worker key); every live worker gets `distributor_presence {online: true}`.
  - Worker on auth: gets `distributor_presence {online}`; distributor (if live) gets
    `presence {account, online: true}`.
- Worker `hello` / `chars`: `characters` must be a list of dicts each with integer `cid` (else drop); stored under
  the key's account; distributor gets `account_update {account, characters}`. `hb`: ignored.
- `on_disconnect`: worker → distributor gets `presence {account, online: false}`; distributor → workers get
  `distributor_presence {online: false}` (job handling in Task 6).
- `tick`: disconnects sids that connected more than 10 s ago and never authenticated.
- `revoke(key_id)`: disconnects the key's live sid.
- Any `msg` before auth, or with a missing/invalid envelope (`id` non-empty str, `to` str, `body` dict with str
  `type`): drop + log.

- [ ] **Step 1: Write the failing tests** (a `FakeIo` records emits and disconnects; keys created in the DB fixture)

```python
def test_valid_worker_key_gets_auth_ok_with_role_and_account(relay, io, keys): ...
def test_invalid_key_gets_auth_failed_and_disconnect(relay, io): ...
def test_sixth_failed_auth_from_same_ip_is_refused_without_key_check(relay, io, keys): ...
def test_same_key_reconnect_replaces_old_connection(relay, io, keys): ...
def test_second_distributor_key_refused_while_one_is_live(relay, io, keys): ...
def test_distributor_gets_snapshot_with_online_and_external_flags(relay, io, keys): ...
def test_worker_chars_stored_and_forwarded_as_account_update(relay, io, keys): ...
def test_worker_hello_uses_key_account_not_body_nickname(relay, io, keys): ...
def test_worker_disconnect_sends_presence_offline_to_distributor(relay, io, keys): ...
def test_distributor_presence_sent_to_workers_on_connect_and_disconnect(relay, io, keys): ...
def test_unauthenticated_connection_dropped_after_10_seconds(relay, io): ...
def test_revoke_disconnects_live_connection_and_key_no_longer_validates(relay, io, keys, db): ...  # Review Focus 4
def test_msg_before_auth_is_dropped(relay, io): ...
def test_malformed_characters_payload_is_dropped(relay, io, keys): ...
```

- [ ] **Step 2: Run** — Expected: FAIL. **Step 3: Implement.** **Step 4: Run** — Expected: PASS; suite green.
- [ ] **Step 5: Commit** — `feat(restock): relay connections, auth and account data`

### Task 5: Relay — routing orders, results and launcher commands

**Files:** Modify `app/services/restock/relay.py`; Test `tests/test_restock_relay.py`

**Interfaces:**
- Consumes: Task 4's relay; `Job` from Task 6 is not needed yet — this task routes only while a job exists, so it
  adds a minimal `Job` dataclass in `relay.py`: `Job(id: str, kind: str, selection: set[int], accounts: set[str],
  suppliers: set[str], reason: str, started_at: float)` and a test helper `relay._begin_job_for_test(job)`.
  Task 6 replaces the helper with the real lifecycle and keeps the dataclass.
- Produces: `pending: dict[str, tuple[str, str]]` (id → (requester sid, target)).

Rules (spec "Routing rules"):
- Distributor `order` to account A: delivered only during a job and only if A ∈ `job.accounts ∪ job.suppliers`,
  A has a live worker sid, and the envelope id is not already pending. Forwarded with `from: 'distributor'`;
  `pending[id] = (distributor sid, A)`. Otherwise drop + log; if A is allowed but offline, reply to the distributor
  with `result {id, ok: false, error: 'Worker <A> is offline'}` so the run does not wait for a timeout.
- Worker `result` to `distributor`: delivered only if `pending[id]` exists and its target is this worker's account;
  then removed. Otherwise drop (Review Focus 2).
- Distributor `launcher` with kind in `launch`, `close`, `status`: only during a job and only for a nickname in
  `job.accounts ∪ job.suppliers ∪ {distributor key's account}`; `accounts`: any time during a job. Kinds
  `restock_begin`, `heartbeat`, `restock_end` from the distributor: drop. Launcher offline → reply
  `launcher_reply {ok: false, error: 'Launcher offline'}`.
- Launcher `launcher_reply`: forwarded to `pending[id]`'s requester (the distributor) or consumed by Armada (log on
  `ok: false`). Launcher `accounts`: stored in memory as `launcher_accounts: list[str]`.
- Every other (sender role, body type, `to`) combination: drop + log (Review Focus 1).

- [ ] **Step 1: Write the failing tests**

```python
def test_order_forwarded_to_worker_in_job_with_from_distributor(...): ...
def test_order_to_account_outside_job_is_dropped(...): ...
def test_order_without_job_is_dropped(...): ...
def test_order_to_offline_worker_answered_with_failed_result(...): ...
def test_result_routed_back_to_distributor_and_pending_cleared(...): ...
def test_result_with_unknown_id_is_dropped(...): ...
def test_result_from_different_worker_than_target_is_dropped(...): ...           # Review Focus 2
@pytest.mark.parametrize('body_type', ['order', 'launcher', 'start_run', 'request_run', 'abort_run'])
def test_worker_cannot_send_control_bodies(body_type, ...): ...                    # Review Focus 1
def test_distributor_launch_for_account_outside_job_is_dropped(...): ...
def test_distributor_cannot_send_restock_mode_commands(...): ...
def test_launcher_reply_routed_to_requesting_distributor(...): ...
def test_launcher_offline_answers_distributor_immediately(...): ...
```

- [ ] **Step 2: Run** — FAIL. **Step 3: Implement.** **Step 4: Run** — PASS; suite green.
- [ ] **Step 5: Commit** — `feat(restock): routing rules for orders, results and launcher commands`

### Task 6: Jobs — requests, lock, restock mode, endings

**Files:** Modify `app/services/restock/relay.py`; Test `tests/test_restock_jobs.py`

**Interfaces:**
- Consumes: `Job`, `SettingsStore.get()`, `AccountStore.all()`.
- Produces (used by plan 4's web UI and scheduler):
  - `begin_run(cids: set[int], reason: str) -> Job` and `begin_refresh(accounts: list[str] | None, reason: str) ->
    Job`; both raise `JobRejected(reason: str)` when a job is active, no distributor is connected, or (run only) no
    settings are stored.
  - `abort(reason: str) -> bool` (False when no job).
  - `class JobRejected(Exception)` with `.reason`.

Rules:
- Run job: `selection = cids`; `accounts` = stored accounts holding any selected cid; `suppliers` = non-external
  accounts holding any cid in `settings['suppliers']`. Sends the launcher (if live) `launcher {kind:
  'restock_begin'}`, then the distributor `start_run {selection: {cids: sorted list}, settings, reason}`.
  Refresh job: `accounts` = given list or `launcher_accounts`; sends `restock_begin` then `start_refresh {accounts}`.
- Distributor `request_run`: selection = cids in `settings['included']` that belong to **non-external** accounts;
  reason `'ingame'`. `request_refresh {accounts?}` → `begin_refresh`; `request_abort` → `abort('ingame')`. A
  rejection answers `request_denied {reason}`.
- `run_status {text, busy}`: stored as `relay.status = (text, busy)`. `run_report {kind, report}`: stored as
  `relay.last_report = {kind, report, reason, ended_at}`; ends the job.
- `abort(reason)`: sends `abort_run {}` to the distributor; the job ends on its `run_report` or disconnect.
- Job end (report, distributor disconnect, or 6 h timeout in `tick`): send `launcher {kind: 'restock_end'}` (if live),
  clear `pending`, clear the job. Disconnect also sends `distributor_presence {online: false}` (Task 4).
- `tick` during a job sends `launcher {kind: 'heartbeat'}` when 60 s have passed since the last; if the launcher
  connects mid-job it gets `restock_begin` right after `auth_ok`.

- [ ] **Step 1: Write the failing tests**

```python
def test_request_run_selects_included_on_non_external_accounts_only(...): ...
def test_request_run_while_job_active_is_denied(...): ...
def test_request_run_without_settings_is_denied(...): ...
def test_begin_run_sends_restock_begin_before_start_run(...): ...
def test_run_report_ends_job_and_sends_restock_end(...): ...
def test_distributor_disconnect_mid_job_ends_job_and_clears_pending(...): ...     # Review Focus 3
def test_heartbeat_sent_every_60_seconds_during_job_only(...): ...
def test_job_ended_after_6_hours_without_report(...): ...
def test_launcher_connecting_mid_job_gets_restock_begin(...): ...
def test_abort_sends_abort_run_and_keeps_job_until_report(...): ...
def test_suppliers_exclude_external_accounts(...): ...
def test_refresh_defaults_to_launcher_accounts(...): ...
```

- [ ] **Step 2: Run** — FAIL. **Step 3: Implement** (remove `_begin_job_for_test`; update Task 5 tests to start jobs
  through `begin_run`). **Step 4: Run** — PASS; suite green.
- [ ] **Step 5: Commit** — `feat(restock): job lifecycle, in-game requests and restock mode`

### Task 7: Socket.IO namespace and app wiring

**Files:** Create `app/routes/restock_ws.py`; Modify `app/__init__.py`; Test `tests/test_restock_ws.py`

**Interfaces:**
- Consumes: `RestockRelay`.
- Produces: `init_restock(app, socketio) -> RestockRelay` (stores it as `app.extensions['restock_relay']`, registers
  `RestockNamespace('/restock')`, starts a background task calling `relay.tick()` every 15 s inside an app context);
  `get_relay() -> RestockRelay` (from `current_app`).

Rules: `on_connect` returns `False` when `RESTOCK_ENABLED` is false; otherwise `relay.on_connect(request.sid,
request.remote_addr)`. Use `X-Forwarded-For`'s first entry only when the request comes from `127.0.0.1` (reverse
proxy). `emit` uses `socketio.emit(event, payload, to=sid, namespace='/restock')`; `disconnect` uses
`socketio.server.disconnect(sid, namespace='/restock')`. The background task is not started when `app.testing`.

- [ ] **Step 1: Write the failing tests** (Flask-SocketIO `socketio.test_client(app, namespace='/restock')`)

```python
def test_connection_refused_when_feature_disabled(app): ...                       # Review Focus 5
def test_worker_auth_round_trip_over_socketio(app, keys): ...
def test_distributor_and_worker_order_result_round_trip_over_socketio(app, keys, settings): ...
```

- [ ] **Step 2: Run** — FAIL. **Step 3: Implement.** **Step 4: Run** — PASS; suite green.
- [ ] **Step 5: Commit** — `feat(restock): /restock Socket.IO namespace`

### Task 8: Key admin page and settings import

**Files:** Create `app/routes/restock.py`, `app/templates/restock/keys.html`; Modify `app/__init__.py` (register
`restock_bp` at `/restock`), `app/templates/base.html` (nav link "Restock keys" for admins when
`config.RESTOCK_ENABLED`); Test `tests/test_restock_routes.py`

**Interfaces:**
- Consumes: `RestockKey`, `SettingsStore`, `get_relay()`, `csrf_required`.
- Produces routes:
  - `GET /restock/keys` → page: table of keys (name, role, account, external, created, last used, revoked, connected
    now from `relay.connected()`), create form, revoke buttons; shows `PUBLIC_URL` for copying.
  - `POST /restock/keys` JSON `{name, role, account, external}` → `{success: true, key: {...to_dict(), plaintext}}`
    or 400 `{success: false, message}` from `ValueError`.
  - `POST /restock/keys/<id>/revoke` → `{success: true}`; calls `relay.revoke(id)`; 404 if unknown.
  - `POST /restock/settings/import` JSON settings object → validates that `included` and `suppliers` are lists of
    ints and `targetTanks` / `targetKits` are non-negative ints; stores via `SettingsStore.put`; `{success: true}`
    or 400.

- [ ] **Step 1: Write the failing tests**

```python
def test_all_restock_routes_404_when_disabled(client, admin_login): ...          # Review Focus 5
def test_non_admin_cannot_view_or_create_keys(client, readonly_login): ...
def test_create_key_requires_csrf_header(client, admin_login): ...
def test_create_key_returns_plaintext_once_and_page_never_shows_it(client, admin_login): ...
def test_create_key_rejects_invalid_scope_with_400(client, admin_login): ...
def test_revoke_marks_key_and_disconnects(client, admin_login, relay_spy): ...
def test_settings_import_validates_and_stores(client, admin_login): ...
```

- [ ] **Step 2: Run** — FAIL. **Step 3: Implement** following `api_keys.html`'s layout; the plaintext is shown in a
  modal from the JSON response, with a "copy" button and a "shown only once" warning; fetch calls send
  `X-CSRF-Token: {{ csrf_token() }}`. **Step 4: Run** — PASS; suite green.
- [ ] **Step 5: Commit** — `feat(restock): key admin page and settings import`

### Task 9: TLS option and docs

**Files:** Modify `docker/gunicorn.conf.py`, `.env.example`, `README.md`; Create `docs/restock.md`

- [ ] **Step 1:** `gunicorn.conf.py`: `certfile = os.environ.get('ARMADA_TLS_CERT') or None`, `keyfile =
  os.environ.get('ARMADA_TLS_KEY') or None`.
- [ ] **Step 2:** `.env.example`: add `ARMADA_RESTOCK_ENABLED=false`, `ARMADA_PUBLIC_URL=`, `ARMADA_TLS_CERT=`,
  `ARMADA_TLS_KEY=` with one-line comments.
- [ ] **Step 3:** `docs/restock.md`: what the feature is; turning it on; creating keys per role; a Caddy
  reverse-proxy example (`armada.example.com { reverse_proxy 127.0.0.1:5000 }`) and the gunicorn TLS alternative;
  firewall/port-forward note for a friend's client; "keep it off on shared installs". README: one-line pointer.
- [ ] **Step 4:** Run the full suite — Expected: all green (153 existing + new).
- [ ] **Step 5: Commit** — `docs(restock): TLS options and setup guide`
