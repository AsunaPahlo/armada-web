"""
Quartermaster restock admin routes: the Restock page and its JSON API, client keys and the settings import.

Every route returns 404 unless RESTOCK_ENABLED (env ARMADA_RESTOCK_ENABLED) is set, and requires an admin.
"""
from flask import Blueprint, abort, current_app, jsonify, render_template, request
from flask_login import current_user, login_required

from app import db
from app.decorators import admin_required
from app.models.restock import ROLES, RestockKey, RestockRun
from app.routes.restock_ws import get_relay, get_runner
from app.services.restock.relay import JobRejected
from app.services.restock.selection import character_rows, select_included, supply_check
from app.services.restock.settings import settings_error
from app.utils.csrf import csrf_required

restock_bp = Blueprint('restock', __name__)


@restock_bp.before_request
def _feature_enabled():
    if not current_app.config.get('RESTOCK_ENABLED'):
        abort(404)


# Shown (and used for the rows) until settings are stored; the plugin's own defaults.
DEFAULT_SETTINGS = {'targetTanks': 0, 'targetKits': 0, 'included': [], 'suppliers': [], 'overrides': {},
                    'meetingAetheryteId': 8, 'stepTimeoutMinutes': 5, 'gatherTimeoutMinutes': 20}
RECENT_RUNS = 20


def _cid(value):
    """A content id sent by the page: a decimal string (JavaScript numbers cannot hold 64-bit ids). Else None."""
    if isinstance(value, str) and value.isascii() and value.isdecimal() and int(value) < 2 ** 64:
        return int(value)
    return None


def _cid_list(values):
    """The ints of a list of cid strings, or None when it is not one."""
    if not isinstance(values, list):
        return None
    cids = [_cid(v) for v in values]
    return None if any(c is None for c in cids) else cids


def _rows(relay):
    """Character rows (see selection.character_rows) and whether settings are stored. Call under relay.lock."""
    settings = relay.settings.get()
    online = {c['account'] for c in relay.connected() if c['account']}
    rows = character_rows(relay.accounts.all(), settings or DEFAULT_SETTINGS, relay._external_accounts(), online)
    return rows, settings is not None


def _page_row(row):
    return {**row, 'cid': str(row['cid'])}


def _page_run(run):
    data = run.to_dict(include_report=True)
    report = data.pop('report')
    outcomes = report.get('outcomes') if isinstance(report, dict) else None
    data['outcomes'] = [{**o, 'cid': str(o.get('cid'))} for o in (outcomes or []) if isinstance(o, dict)]
    return data


def _accounts(rows):
    names = sorted({r['account'] for r in rows})
    by_name = {n: [r for r in rows if r['account'] == n] for n in names}
    return [{'name': n, 'external': by_name[n][0]['external'], 'online': by_name[n][0]['online'],
             'characters': len(by_name[n])} for n in names]


def _user_reason():
    return f'manual:{current_user.username}'


@restock_bp.route('/')
@login_required
@admin_required
def index():
    """The Restock page: live status, the character table and recent runs (filled by restock.js)."""
    return render_template('restock/index.html')


@restock_bp.route('/api/state')
@login_required
@admin_required
def api_state():
    """Everything the Restock page shows. Content ids are strings."""
    relay, runner = get_relay(), get_runner()
    with relay.lock:
        rows, settings_stored = _rows(relay)
        text, busy = relay.status
        job = relay.job
        online = {'distributor': relay.connected_distributor(), 'launcher': relay.launcher_connected(),
                  'workers': sorted(c['account'] for c in relay.connected() if c['role'] == 'worker')}
        state = {
            'settings_stored': settings_stored,
            'online': online,
            'status': {'text': text, 'busy': busy},
            'job': {'id': job.id, 'kind': job.kind, 'reason': job.reason} if job else None,
            'starting': runner.busy,
            'accounts': _accounts(rows),
            'rows': [_page_row(r) for r in rows],
            'supply': supply_check(rows, select_included(rows)),
        }
    runs = RestockRun.query.order_by(RestockRun.ended_at.desc(), RestockRun.id.desc()).limit(RECENT_RUNS).all()
    state['runs'] = [_page_run(r) for r in runs]
    return jsonify(state)


@restock_bp.route('/api/run', methods=['POST'])
@login_required
@admin_required
@csrf_required
def api_run():
    """Restock now: {cids: [str], include_external: [account]}. Starts unattended when the distributor is offline."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'success': False, 'message': 'Expected a JSON object'}), 400
    cids = _cid_list(data.get('cids'))
    if not cids:
        return jsonify({'success': False, 'message': 'Select at least one character'}), 400
    external = data.get('include_external', [])
    if not (isinstance(external, list) and all(isinstance(a, str) for a in external)):
        return jsonify({'success': False, 'message': 'include_external must be a list of account names'}), 400
    ok, message = get_runner().start(set(cids), reason=_user_reason(), include_external=set(external),
                                     unattended=True)
    return jsonify({'success': ok, 'message': message}), 200 if ok else 409


@restock_bp.route('/api/refresh', methods=['POST'])
@login_required
@admin_required
@csrf_required
def api_refresh():
    """Refresh: {accounts?: [account]} (none: every launcher account)."""
    data = request.get_json(silent=True)
    accounts = data.get('accounts') if isinstance(data, dict) else None
    relay, runner = get_relay(), get_runner()
    with relay.lock:
        if runner.busy:
            return jsonify({'success': False, 'message': 'A run or refresh is already in progress'}), 409
        try:
            relay.begin_refresh(accounts, _user_reason())
        except JobRejected as e:
            return jsonify({'success': False, 'message': e.reason}), 409
    return jsonify({'success': True, 'message': 'Refresh started'})


@restock_bp.route('/api/abort', methods=['POST'])
@login_required
@admin_required
@csrf_required
def api_abort():
    """
    Aborts the active job (asks the distributor) and/or the runner's unattended start. The relay is asked directly
    because the runner swallows an abort while it waits for a client to close.
    """
    relay, runner = get_relay(), get_runner()
    reason = f'web:{current_user.username}'
    stopped = False
    with relay.lock:
        if relay.job is not None:
            stopped = relay.abort(reason) or stopped
        if runner.busy:
            stopped = runner.abort(reason) or stopped
    if not stopped:
        return jsonify({'success': False, 'message': 'Nothing to abort'}), 409
    return jsonify({'success': True, 'message': 'Abort requested'})


@restock_bp.route('/keys')
@login_required
@admin_required
def keys():
    """Key management page."""
    all_keys = RestockKey.query.order_by(RestockKey.created_at.desc()).all()
    live = {(c['key_name'], c['role'], c['account']) for c in get_relay().connected()}
    return render_template('restock/keys.html', keys=all_keys, roles=ROLES, live=live,
                           public_url=current_app.config.get('PUBLIC_URL', ''))


@restock_bp.route('/keys', methods=['POST'])
@login_required
@admin_required
@csrf_required
def create_key():
    data = request.get_json(silent=True) or {}
    try:
        key, plaintext = RestockKey.create(data.get('name'), data.get('role'), data.get('account'),
                                           data.get('external'), current_user.username)
    except ValueError as e:
        return jsonify({'success': False, 'message': str(e)}), 400
    db.session.add(key)
    db.session.commit()
    return jsonify({'success': True, 'key': {**key.to_dict(), 'plaintext': plaintext}})


@restock_bp.route('/keys/<int:key_id>/revoke', methods=['POST'])
@login_required
@admin_required
@csrf_required
def revoke_key(key_id):
    key = db.session.get(RestockKey, key_id)
    if key is None:
        return jsonify({'success': False, 'message': 'Key not found'}), 404
    key.revoke()
    db.session.commit()
    get_relay().revoke(key.id)
    return jsonify({'success': True})


@restock_bp.route('/settings/import', methods=['POST'])
@login_required
@admin_required
@csrf_required
def import_settings():
    """
    Stores the restock settings exported from the AutoRestock plugin and pushes them to the distributor. The
    distributor character (distributorCid / distributorName) is kept when the posted document lacks it.
    """
    settings = request.get_json(silent=True)
    error = settings_error(settings)
    if error:
        return jsonify({'success': False, 'message': error}), 400
    relay = get_relay()
    with relay.lock:
        stored = relay.settings.get() or {}
        for field in ('distributorCid', 'distributorName'):
            if field not in settings and field in stored:
                settings[field] = stored[field]
        relay.settings.put(settings, current_user.username)
        relay.push_settings()
    return jsonify({'success': True})
