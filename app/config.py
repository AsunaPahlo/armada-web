"""
Flask application configuration
"""
import os
from pathlib import Path


def env_flag(name, default=False):
    """True when the environment variable is 1/true/yes (any case); default when unset."""
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in ('1', 'true', 'yes')


def trusted_proxies():
    """Networks whose X-Forwarded-For header is trusted (ARMADA_TRUSTED_PROXIES, comma-separated)."""
    raw = os.environ.get('ARMADA_TRUSTED_PROXIES', '')
    entries = [e.strip() for e in raw.split(',') if e.strip()]
    return entries or ['127.0.0.1/32', '::1/128']


class Config:
    """Base configuration class."""

    # Flask
    SECRET_KEY = os.environ.get('SECRET_KEY') or 'armada-dev-secret-key-change-in-production'

    # Session cookie security
    SESSION_COOKIE_HTTPONLY = True  # Prevent JavaScript access to session cookie
    SESSION_COOKIE_SAMESITE = 'Lax'  # Prevent CSRF by blocking cross-site cookie sending
    # SESSION_COOKIE_SECURE = True  # Uncomment if using HTTPS (breaks HTTP access)

    # Database
    BASEDIR = Path(__file__).parent.parent
    DATA_DIR = BASEDIR / 'data'
    SQLALCHEMY_DATABASE_URI = os.environ.get(
        'SQLALCHEMY_DATABASE_URI',
        f'sqlite:///{DATA_DIR / "armada.db"}'
    )
    SQLALCHEMY_TRACK_MODIFICATIONS = False

    # Armada specific
    ACCOUNTS_CONFIG_PATH = DATA_DIR / 'accounts.json'

    # Timer refresh interval (seconds) for background updates
    TIMER_REFRESH_INTERVAL = 30

    # Initial admin user (only used on first run when no users exist)
    ADMIN_USERNAME = os.environ.get('ARMADA_USERNAME') or 'admin'
    ADMIN_PASSWORD = os.environ.get('ARMADA_PASSWORD') or 'armada'

    # Quartermaster restock control (off by default: never enable on shared/managed installs)
    RESTOCK_ENABLED = env_flag('ARMADA_RESTOCK_ENABLED')
    # Public URL shown to admins when creating restock keys (e.g. https://armada.example.com)
    PUBLIC_URL = os.environ.get('ARMADA_PUBLIC_URL', '')
    # Reverse proxies whose X-Forwarded-For is trusted for the restock failed-login limit
    TRUSTED_PROXIES = trusted_proxies()
