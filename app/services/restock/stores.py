"""Database-backed stores the restock relay reads and writes."""
import json

from app import db
from app.models.restock import RestockAccount, RestockSettingsRecord


class AccountStore:
    """Latest character list per account nickname."""

    def all(self):
        return {a.nickname: json.loads(a.characters_json) for a in RestockAccount.query.all()}

    def put(self, nickname, characters):
        row = db.session.get(RestockAccount, nickname)
        if row is None:
            row = RestockAccount(nickname=nickname)
            db.session.add(row)
        row.characters_json = json.dumps(characters)
        db.session.commit()


class SettingsStore:
    """The single restock settings object."""

    def get(self):
        row = db.session.get(RestockSettingsRecord, 1)
        return json.loads(row.settings_json) if row else None

    def put(self, settings, username):
        row = db.session.get(RestockSettingsRecord, 1)
        if row is None:
            row = RestockSettingsRecord(id=1)
            db.session.add(row)
        row.settings_json = json.dumps(settings)
        row.updated_by = username
        db.session.commit()
