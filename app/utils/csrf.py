"""
Minimal CSRF protection for JSON POST endpoints: the page embeds csrf_token() and
fetch() calls send it back in the X-CSRF-Token header.
"""
import hmac
import secrets
from functools import wraps

from flask import jsonify, request, session

HEADER = 'X-CSRF-Token'
_SESSION_KEY = 'csrf_token'


def csrf_token():
    """The session's CSRF token, created on first use."""
    token = session.get(_SESSION_KEY)
    if not token:
        token = secrets.token_hex(32)
        session[_SESSION_KEY] = token
    return token


def csrf_required(f):
    """Reject the request with 403 unless X-CSRF-Token matches the session's token."""
    @wraps(f)
    def decorated(*args, **kwargs):
        expected = session.get(_SESSION_KEY)
        sent = request.headers.get(HEADER, '')
        if not expected or not sent or not hmac.compare_digest(expected, sent):
            return jsonify({'success': False, 'message': 'Invalid CSRF token'}), 403
        return f(*args, **kwargs)
    return decorated
