"""
Quartermaster restock models: scoped client keys, the latest report of each account,
and the restock settings (one row).
"""
import hashlib
import secrets
from datetime import datetime

from app import db

ROLES = ('launcher', 'distributor', 'worker')


def _hash(plaintext):
    return hashlib.sha256(plaintext.encode('utf-8')).hexdigest()


class RestockKey(db.Model):
    """A key for one Quartermaster client. Only the SHA-256 of the key is stored."""

    __tablename__ = 'restock_keys'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    role = db.Column(db.String(20), nullable=False)
    account = db.Column(db.String(100), nullable=False, default='')
    external = db.Column(db.Boolean, nullable=False, default=False)
    key_hash = db.Column(db.String(64), unique=True, nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    created_by = db.Column(db.String(80), nullable=True)
    last_used_at = db.Column(db.DateTime, nullable=True)
    revoked_at = db.Column(db.DateTime, nullable=True)

    @classmethod
    def create(cls, name, role, account, external, created_by):
        """A new, uncommitted key and its plaintext. ValueError (user-facing message) on an invalid scope."""
        name = (name or '').strip()
        account = (account or '').strip()
        external = bool(external)
        if not name:
            raise ValueError('Key name is required')
        if role not in ROLES:
            raise ValueError(f'Role must be one of: {", ".join(ROLES)}')
        if role in ('worker', 'distributor') and not account:
            raise ValueError(f'A {role} key needs the account nickname it belongs to')
        if role == 'launcher' and account:
            raise ValueError('A launcher key is not tied to an account')
        if external and role != 'worker':
            raise ValueError('Only worker keys can be external')
        plaintext = secrets.token_hex(32)
        key = cls(name=name, role=role, account=account, external=external,
                  key_hash=_hash(plaintext), created_by=created_by)
        return key, plaintext

    @classmethod
    def validate(cls, plaintext):
        """The live (not revoked) key matching plaintext, with last_used_at updated; else None."""
        if not plaintext or not isinstance(plaintext, str):
            return None
        key = cls.query.filter_by(key_hash=_hash(plaintext)).first()
        if key is None or key.revoked_at is not None:
            return None
        key.last_used_at = datetime.utcnow()
        db.session.commit()
        return key

    def revoke(self):
        """Marks the key revoked; the caller commits."""
        if self.revoked_at is None:
            self.revoked_at = datetime.utcnow()

    def to_dict(self):
        def iso(d):
            return d.isoformat() + 'Z' if d else None
        return {
            'id': self.id, 'name': self.name, 'role': self.role, 'account': self.account,
            'external': self.external, 'created_at': iso(self.created_at), 'created_by': self.created_by,
            'last_used_at': iso(self.last_used_at), 'revoked_at': iso(self.revoked_at),
        }


class RestockAccount(db.Model):
    """The latest character report of one account (kept while the account is offline)."""

    __tablename__ = 'restock_accounts'

    nickname = db.Column(db.String(100), primary_key=True)
    characters_json = db.Column(db.Text, nullable=False, default='[]')
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class RestockSettingsRecord(db.Model):
    """The restock settings object (single row, id 1)."""

    __tablename__ = 'restock_settings'

    id = db.Column(db.Integer, primary_key=True)
    settings_json = db.Column(db.Text, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    updated_by = db.Column(db.String(80), nullable=True)
