"""
Quartermaster restock admin routes: the Restock, Settings and Schedule pages and their JSON API, client keys and
the settings import.

Every route returns 404 unless RESTOCK_ENABLED (env ARMADA_RESTOCK_ENABLED) is set, and requires an admin.
"""
import logging
from datetime import datetime

from flask import Blueprint, abort, current_app, jsonify, render_template, request
from flask_login import current_user, login_required

from app import db
from app.decorators import admin_required
from app.models.restock import ROLES, RestockKey, RestockRun, RestockScheduleEntry
from app.routes.restock_ws import get_relay, get_restock_scheduler, get_runner
from app.services.restock.relay import JobRejected, page_progress
from app.services.restock import selection
from app.services.restock.selection import character_rows, select_included, supply_check
from app.services.restock.settings import UPKEEP_DEFAULTS, settings_error, with_regional_defaults
from app.utils.csrf import csrf_required

restock_bp = Blueprint('restock', __name__)
logger = logging.getLogger(__name__)


def _supplier_stock():
    """FC credits and retainer kits per character from Armada's own plugin data; {} if that data is unavailable."""
    try:
        from app.services import get_fleet_manager
        return selection.supplier_stock(get_fleet_manager())
    except Exception:
        from app.utils.logging import get_logger
        get_logger('Restock').exception('Could not read supplier FC credits / retainer stock')
        return {}


def _fc_restock():
    """Days until restock (and what runs out first) per character, as the dashboard shows them; {} if unavailable."""
    try:
        from app.services import get_fleet_manager
        return selection.fc_restock_by_cid(get_fleet_manager())
    except Exception:
        from app.utils.logging import get_logger
        get_logger('Restock').exception('Could not read the FC days until restock')
        return {}


@restock_bp.before_request
def _feature_enabled():
    if not current_app.config.get('RESTOCK_ENABLED'):
        abort(404)


# Shown (and used for the rows) until settings are stored; the plugin's own defaults.
DEFAULT_SETTINGS = {'targetTanks': 0, 'targetKits': 0, 'included': [], 'suppliers': [], 'overrides': {},
                    'meetingAetheryteId': 8, 'stepTimeoutMinutes': 5, 'gatherTimeoutMinutes': 20,
                    **UPKEEP_DEFAULTS}
RECENT_RUNS = 20
SETTINGS_KEYS = (*DEFAULT_SETTINGS, 'distributorCid', 'distributorName', 'distributors', 'travel', 'meetingWorlds')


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


def _page_row(row, restock=None):
    days = (restock or {}).get(row['cid']) or {}
    return {**row, 'cid': str(row['cid']), 'restockDays': days.get('days'), 'restockLimit': days.get('limiting')}


def _page_run(run):
    data = run.to_dict(include_report=True)
    report = data.pop('report')
    outcomes = report.get('outcomes') if isinstance(report, dict) else None
    data['outcomes'] = [{**o, 'cid': str(o.get('cid'))} for o in (outcomes or []) if isinstance(o, dict)]
    return data


def _soonest(days):
    days = [d for d in days if d is not None]
    return min(days) if days else None


def _accounts(rows, restock):
    names = sorted({r['account'] for r in rows})
    by_name = {n: [r for r in rows if r['account'] == n] for n in names}
    return [{'name': n, 'external': by_name[n][0]['external'], 'online': by_name[n][0]['online'],
             'characters': len(by_name[n]),
             'restockDays': _soonest((restock.get(r['cid']) or {}).get('days') for r in by_name[n])}
            for n in names]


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
    stock = _supplier_stock()  # outside the relay lock: it reads the database and fleet data
    restock = _fc_restock()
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
            'progress': page_progress(relay.progress),
            'starting': runner.busy,
            'accounts': _accounts(rows, restock),
            'rows': [_page_row(r, restock) for r in rows],
            'supply': supply_check(rows, select_included(rows), stock,
                                   {**UPKEEP_DEFAULTS, **(relay.settings.get() or {})}['bagWarnSlots']),
            'harbormaster': relay.harbormaster_view(),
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


@restock_bp.route('/api/upkeep', methods=['POST'])
@login_required
@admin_required
@csrf_required
def api_upkeep():
    """Upkeep suppliers: every supplier buys tanks into its retainers. Starts unattended like /api/run."""
    ok, message = get_runner().start_upkeep(reason=_user_reason(), unattended=True)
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


@restock_bp.route('/api/harbormaster/<action>', methods=['POST'])
@login_required
@admin_required
@csrf_required
def api_harbormaster(action):
    """Pauses or resumes Harbormaster (its automatic launch / close), as its own Pause button does."""
    if action not in ('pause', 'resume'):
        abort(404)
    relay = get_relay()
    with relay.lock:
        sent = relay.send_launcher(action)
    if sent is None:
        return jsonify({'success': False, 'message': 'Harbormaster is not connected'}), 409
    logger.info(f"Harbormaster {action} requested by {current_user.username}")
    return jsonify({'success': True, 'message': 'Pause sent' if action == 'pause' else 'Resume sent'})


# --- Settings page ---

def _page_settings(settings):
    """The settings document with every content id as a string (JavaScript numbers cannot hold them)."""
    cid = settings.get('distributorCid')
    return {**UPKEEP_DEFAULTS, **settings, 'included': [str(c) for c in settings['included']],
            'suppliers': [str(c) for c in settings['suppliers']],
            'distributorCid': None if cid is None else str(cid),
            'distributorName': settings.get('distributorName'),
            'distributors': [{**d, 'cid': str(d['cid'])} for d in settings.get('distributors') or []]}


def _distributor_accounts():
    """The accounts with a live own (not a friend's) client key: where a distributor character can run."""
    from app.models.restock import RestockKey
    keys = RestockKey.query.filter(RestockKey.role.in_(('worker', 'distributor')),
                                   RestockKey.revoked_at.is_(None), RestockKey.external.is_(False)).all()
    return sorted({k.account for k in keys})


def _worlds_by_region():
    from app.services.restock.settings import REGIONS
    from app.services.submarine_data import get_worlds_for_region
    return {r: sorted(get_worlds_for_region(r)) for r in REGIONS}


def _stored_settings(page):
    """(settings document with int cids, None) from the page's document, or (None, error)."""
    if not isinstance(page, dict):
        return None, 'Settings must be a JSON object'
    settings = {k: v for k, v in page.items() if k in SETTINGS_KEYS}  # nothing else reaches the plugin
    for field in ('included', 'suppliers'):
        cids = _cid_list(settings.get(field))
        if cids is None:
            return None, f'{field} must be a list of character content ids (as strings)'
        settings[field] = cids
    if settings.get('distributorCid') is not None:
        cid = _cid(settings['distributorCid'])
        if cid is None:
            return None, 'distributorCid must be a character content id (as a string)'
        settings['distributorCid'] = cid
    if settings.get('distributors') is not None:
        listed = settings['distributors']
        if not isinstance(listed, list) or not all(isinstance(d, dict) for d in listed):
            return None, 'distributors must be a list'
        converted = []
        for d in listed:
            cid = _cid(d.get('cid'))
            if cid is None:
                return None, 'each distributor needs a character content id (as a string)'
            converted.append({'cid': cid, 'name': d.get('name'), 'account': d.get('account')})
        settings['distributors'] = converted
    error = settings_error(settings)
    return (None, error) if error else (settings, None)


@restock_bp.route('/settings')
@login_required
@admin_required
def settings_page():
    """The Settings page (filled by restock_settings.js)."""
    return render_template('restock/settings.html')


@restock_bp.route('/api/settings')
@login_required
@admin_required
def api_settings():
    """{settings, stored, rows}: the stored settings (or the defaults) and the character rows. Cids are strings."""
    relay = get_relay()
    with relay.lock:
        rows, stored = _rows(relay)
        settings = relay._regional_settings() or with_regional_defaults(DEFAULT_SETTINGS, None)
        accounts = _distributor_accounts()
    return jsonify({'settings': _page_settings(settings), 'stored': stored, 'rows': [_page_row(r) for r in rows],
                    'distributorAccounts': accounts, 'worlds': _worlds_by_region()})


@restock_bp.route('/api/settings', methods=['POST'])
@login_required
@admin_required
@csrf_required
def save_settings():
    """
    Stores the full settings document from the Settings page and pushes it to the distributor. The distributor
    character is kept when the document lacks it (it is chosen from the distributor's client).
    """
    settings, error = _stored_settings(request.get_json(silent=True))
    if error:
        return jsonify({'success': False, 'message': error}), 400
    relay = get_relay()
    with relay.lock:
        stored = relay.settings.get() or {}
        for field in ('distributorCid', 'distributorName', 'distributors'):
            if settings.get(field) is None and field in stored:
                settings[field] = stored[field]
        listed = settings.get('distributors')
        if listed is not None and settings.get('distributorCid') not in {d['cid'] for d in listed}:
            # The page removed the old single distributor: it must not come back as the migrated entry.
            settings.pop('distributorCid', None)
            settings.pop('distributorName', None)
        relay.settings.put(settings, current_user.username)
        relay.push_settings()
        pushed = relay.connected_distributor()  # else it gets them when it authenticates
    return jsonify({'success': True, 'pushed': pushed})


# --- Schedule page ---

def _sync_schedule():
    scheduler = get_restock_scheduler()
    if scheduler is not None:
        scheduler.sync()


def _host_timezone():
    """The Armada host's local time zone name: schedule times are in it."""
    return datetime.now().astimezone().tzname()


def _host_time(when):
    """A fire time as Armada host local time text (the browser's own zone may differ), e.g. 'Tue 01 Dec 03:30'."""
    return when.astimezone().strftime('%a %d %b %H:%M') if when else None


@restock_bp.route('/schedule')
@login_required
@admin_required
def schedule_page():
    """The Schedule page (filled by restock_settings.js)."""
    return render_template('restock/schedule.html')


@restock_bp.route('/api/schedule')
@login_required
@admin_required
def api_schedule():
    """{entries: [entry + next_fire (ISO time or null) + next_fire_host (host local time text or null)], timezone}."""
    scheduler = get_restock_scheduler()
    next_fire = scheduler.next_fire_times() if scheduler is not None else {}
    entries = RestockScheduleEntry.query.order_by(RestockScheduleEntry.time, RestockScheduleEntry.id).all()
    return jsonify({
        'entries': [{**e.to_dict(), 'next_fire': next_fire[e.id].isoformat() if next_fire.get(e.id) else None,
                     'next_fire_host': _host_time(next_fire.get(e.id))}
                    for e in entries],
        'timezone': _host_timezone(),
    })


@restock_bp.route('/api/schedule', methods=['POST'])
@login_required
@admin_required
@csrf_required
def save_schedule():
    """Creates an entry, or updates the one named by `id`; the scheduler's jobs are rebuilt."""
    data = request.get_json(silent=True)
    entry, error = RestockScheduleEntry.from_dict(data)
    if error:
        return jsonify({'success': False, 'message': error}), 400
    entry_id = data.get('id')
    if entry_id is not None:
        existing = db.session.get(RestockScheduleEntry, entry_id) if isinstance(entry_id, int) and not isinstance(entry_id, bool) else None
        if existing is None:
            return jsonify({'success': False, 'message': 'Schedule entry not found'}), 404
        for field in ('name', 'enabled', 'days_csv', 'time', 'mode', 'forecast_days'):
            setattr(existing, field, getattr(entry, field))
        entry = existing
    else:
        db.session.add(entry)
    db.session.commit()
    _sync_schedule()
    return jsonify({'success': True, 'entry': entry.to_dict()})


@restock_bp.route('/api/schedule/<int:entry_id>/delete', methods=['POST'])
@login_required
@admin_required
@csrf_required
def delete_schedule(entry_id):
    entry = db.session.get(RestockScheduleEntry, entry_id)
    if entry is None:
        return jsonify({'success': False, 'message': 'Schedule entry not found'}), 404
    db.session.delete(entry)
    db.session.commit()
    _sync_schedule()
    return jsonify({'success': True})


@restock_bp.route('/keys')
@login_required
@admin_required
def keys():
    """Key management page."""
    all_keys = RestockKey.query.order_by(RestockKey.created_at.desc()).all()
    live = {(c['key_name'], c['role'], c['account']) for c in get_relay().connected()}
    # A client key is a worker key: every own client is a worker and can be a distributor (Armada's list decides).
    # Distributor keys made before still work, as client keys.
    roles = [('worker', 'Client'), ('launcher', 'Launcher')]
    revoked = sum(1 for k in all_keys if k.revoked_at)
    return render_template('restock/keys.html', keys=all_keys, roles=roles, live=live, revoked_count=revoked,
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
    Stores the restock settings exported from the AutoRestock plugin and pushes them to the distributors. The
    distributor characters, the regional settings (travel table, meeting worlds) and the upkeep settings are kept when the posted
    document lacks them.
    """
    settings = request.get_json(silent=True)
    error = settings_error(settings)
    if error:
        return jsonify({'success': False, 'message': error}), 400
    settings = {k: v for k, v in settings.items() if k in SETTINGS_KEYS}  # nothing else reaches the plugin
    relay = get_relay()
    with relay.lock:
        stored = relay.settings.get() or {}
        for field in ('distributorCid', 'distributorName', 'distributors', 'travel', 'meetingWorlds', *UPKEEP_DEFAULTS):
            if field not in settings and field in stored:
                settings[field] = stored[field]
        relay.settings.put(settings, current_user.username)
        relay.push_settings()
    return jsonify({'success': True})
