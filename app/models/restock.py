"""
Quartermaster restock models: scoped client keys, the latest report of each account,
and the restock settings (one row).
"""
import hashlib
import json
import re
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


def _iso(d):
    return d.isoformat() + 'Z' if d else None


class RestockRun(db.Model):
    """One finished restock run or refresh, with its full report."""

    __tablename__ = 'restock_runs'

    id = db.Column(db.Integer, primary_key=True)
    kind = db.Column(db.String(10), nullable=False)          # 'run' | 'refresh'
    reason = db.Column(db.String(200), nullable=False, default='')
    started_at = db.Column(db.DateTime, nullable=False)
    ended_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    stopped_reason = db.Column(db.Text, nullable=True)
    report_json = db.Column(db.Text, nullable=False, default='{}')
    characters = db.Column(db.Integer, nullable=False, default=0)
    tanks_given = db.Column(db.Integer, nullable=False, default=0)
    kits_given = db.Column(db.Integer, nullable=False, default=0)

    @classmethod
    def record(cls, kind, reason, started_at, report):
        """A new, added (uncommitted) run whose totals come from report['outcomes']; negatives are ignored."""
        outcomes = [o for o in (report.get('outcomes') or []) if isinstance(o, dict)]

        def given(outcome, before, after):
            return max(0, (outcome.get(after) or 0) - (outcome.get(before) or 0))

        run = cls(
            kind=kind, reason=reason or '', started_at=started_at, ended_at=datetime.utcnow(),
            stopped_reason=report.get('stoppedReason'), report_json=json.dumps(report),
            characters=len(outcomes),
            tanks_given=sum(given(o, 'tanksBefore', 'tanksAfter') for o in outcomes),
            kits_given=sum(given(o, 'kitsBefore', 'kitsAfter') for o in outcomes),
        )
        db.session.add(run)
        return run

    def to_dict(self, include_report=False):
        data = {
            'id': self.id, 'kind': self.kind, 'reason': self.reason,
            'started_at': _iso(self.started_at), 'ended_at': _iso(self.ended_at),
            'stopped_reason': self.stopped_reason, 'characters': self.characters,
            'tanks_given': self.tanks_given, 'kits_given': self.kits_given,
        }
        if include_report:
            data['report'] = json.loads(self.report_json)
        return data


SCHEDULE_MODES = ('included', 'forecast', 'upkeep')  # upkeep: supplier upkeep, no character selection
_TIME_RE = re.compile(r'^([01]\d|2[0-3]):[0-5]\d$')


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


class RestockScheduleEntry(db.Model):
    """A weekly schedule entry that starts a restock run."""

    __tablename__ = 'restock_schedule'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    enabled = db.Column(db.Boolean, nullable=False, default=True)
    days_csv = db.Column(db.String(20), nullable=False, default='')   # "0,2,4", Mon=0
    time = db.Column(db.String(5), nullable=False)                    # "HH:MM", Armada host local time
    mode = db.Column(db.String(10), nullable=False, default='included')
    forecast_days = db.Column(db.Integer, nullable=True)

    @property
    def days(self):
        return sorted(int(d) for d in self.days_csv.split(',') if d != '')

    @classmethod
    def from_dict(cls, data):
        """(new uncommitted entry, None) or (None, message naming the invalid field)."""
        if not isinstance(data, dict):
            return None, 'Schedule entry must be a JSON object'
        name = data.get('name')
        if not isinstance(name, str) or not name.strip():
            return None, 'name is required'
        days = data.get('days')
        if not (isinstance(days, list) and days and all(_is_int(d) and 0 <= d <= 6 for d in days)):
            return None, 'days must be a non-empty list of weekdays 0-6 (Monday = 0)'
        time = data.get('time')
        if not (isinstance(time, str) and _TIME_RE.match(time)):
            return None, 'time must be HH:MM (24 hour)'
        mode = data.get('mode')
        if mode not in SCHEDULE_MODES:
            return None, f'mode must be one of: {", ".join(SCHEDULE_MODES)}'
        forecast_days = None
        if mode == 'forecast':
            forecast_days = data.get('forecast_days')
            if not (_is_int(forecast_days) and forecast_days >= 1):
                return None, 'forecast_days must be a whole number of at least 1 in forecast mode'
        enabled = data.get('enabled', True)
        if not isinstance(enabled, bool):
            return None, 'enabled must be true or false'
        return cls(name=name.strip(), enabled=enabled, days_csv=','.join(str(d) for d in sorted(set(days))),
                   time=time, mode=mode, forecast_days=forecast_days), None

    def to_dict(self):
        return {'id': self.id, 'name': self.name, 'enabled': self.enabled, 'days': self.days,
                'time': self.time, 'mode': self.mode, 'forecast_days': self.forecast_days}
