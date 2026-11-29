"""Quartermaster restock: config flag, CSRF helper and /restock HTTP routes."""
import pytest
from flask import jsonify


@pytest.mark.parametrize('value,expected', [
    (None, False), ('', False), ('false', False), ('0', False), ('no', False),
    ('true', True), ('TRUE', True), ('1', True), ('yes', True),
])
def test_env_flag_parses_values(monkeypatch, value, expected):
    from app.config import env_flag
    if value is None:
        monkeypatch.delenv('ARMADA_TEST_FLAG', raising=False)
    else:
        monkeypatch.setenv('ARMADA_TEST_FLAG', value)
    assert env_flag('ARMADA_TEST_FLAG') is expected


def test_restock_enabled_defaults_false():
    from app.config import Config
    assert Config.RESTOCK_ENABLED is False


def test_csrf_required_rejects_missing_and_wrong_token(app):
    from app.utils.csrf import csrf_required, csrf_token

    @app.route('/_csrf_probe', methods=['POST'])
    @csrf_required
    def _probe():
        return jsonify({'success': True})

    @app.route('/_csrf_token')
    def _token():
        return csrf_token()

    client = app.test_client()
    assert client.post('/_csrf_probe').status_code == 403
    token = client.get('/_csrf_token').get_data(as_text=True)
    assert len(token) >= 32
    assert client.post('/_csrf_probe', headers={'X-CSRF-Token': 'wrong'}).status_code == 403
    response = client.post('/_csrf_probe', headers={'X-CSRF-Token': token})
    assert response.status_code == 200
    assert client.get('/_csrf_token').get_data(as_text=True) == token  # stable per session


def test_csrf_token_is_a_template_global(app):
    assert 'csrf_token' in app.jinja_env.globals
