"""
Quartermaster restock admin routes: client keys and the settings import.

Every route returns 404 unless RESTOCK_ENABLED (env ARMADA_RESTOCK_ENABLED) is set, and requires an admin.
"""
from flask import Blueprint, abort, current_app, jsonify, render_template, request
from flask_login import current_user, login_required

from app import db
from app.decorators import admin_required
from app.models.restock import ROLES, RestockKey
from app.routes.restock_ws import get_relay
from app.services.restock.settings import settings_error
from app.utils.csrf import csrf_required

restock_bp = Blueprint('restock', __name__)


@restock_bp.before_request
def _feature_enabled():
    if not current_app.config.get('RESTOCK_ENABLED'):
        abort(404)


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
