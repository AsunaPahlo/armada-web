"""Quartermaster restock: key, account and settings models and stores."""
import hashlib
import json

import pytest


def test_create_returns_plaintext_and_stores_only_hash(db):
    from app.models.restock import RestockKey
    key, plain = RestockKey.create('Main worker', 'worker', 'ThePahlos', False, 'admin')
    db.session.add(key)
    db.session.commit()
    assert len(plain) == 64
    int(plain, 16)  # hex
    assert key.key_hash == hashlib.sha256(plain.encode()).hexdigest()
    assert plain not in json.dumps(key.to_dict(), default=str)
    assert 'key_hash' not in key.to_dict()


def test_validate_accepts_live_key_and_rejects_revoked(db):
    from app.models.restock import RestockKey
    key, plain = RestockKey.create('Dist', 'distributor', 'Main', False, 'admin')
    db.session.add(key)
    db.session.commit()
    found = RestockKey.validate(plain)
    assert found is not None and found.id == key.id
    assert found.last_used_at is not None
    key.revoke()
    db.session.commit()
    assert key.revoked_at is not None
    assert RestockKey.validate(plain) is None


def test_validate_rejects_unknown_and_empty(db):
    from app.models.restock import RestockKey
    assert RestockKey.validate('') is None
    assert RestockKey.validate(None) is None
    assert RestockKey.validate('00' * 32) is None


@pytest.mark.parametrize('name,role,account,external', [
    ('k', 'worker', '', False),
    ('k', 'distributor', '', False),
    ('k', 'launcher', 'X', False),
    ('k', 'distributor', 'X', True),
    ('k', 'launcher', '', True),
    ('k', 'admin', 'X', False),
    ('  ', 'worker', 'X', False),
])
def test_create_rejects_invalid_scope(db, name, role, account, external):
    from app.models.restock import RestockKey
    with pytest.raises(ValueError):
        RestockKey.create(name, role, account, external, 'admin')


def test_create_accepts_launcher_and_external_worker(db):
    from app.models.restock import RestockKey
    launcher, _ = RestockKey.create('Launcher', 'launcher', '', False, 'admin')
    friend, _ = RestockKey.create('Friend', 'worker', 'FriendAcct', True, 'admin')
    assert launcher.account == '' and not launcher.external
    assert friend.external and friend.account == 'FriendAcct'


def test_account_store_round_trip_and_upsert(db):
    from app.services.restock.stores import AccountStore
    store = AccountStore()
    assert store.all() == {}
    chars = [{'cid': 123, 'name': 'Kamui Clay', 'homeWorld': 'Alpha'}]
    store.put('ThePahlos', chars)
    assert store.all() == {'ThePahlos': chars}
    store.put('ThePahlos', [])
    assert store.all() == {'ThePahlos': []}


def test_settings_store_none_until_put(db):
    from app.services.restock.stores import SettingsStore
    store = SettingsStore()
    assert store.get() is None
    store.put({'targetTanks': 100, 'included': [1]}, 'admin')
    assert store.get() == {'targetTanks': 100, 'included': [1]}
    store.put({'targetTanks': 5}, 'admin')
    assert store.get() == {'targetTanks': 5}
