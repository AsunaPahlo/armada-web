"""
Helper for scripts/quartermaster_e2e.py: works on the E2E run's own database through the app's models.

Run with SQLALCHEMY_DATABASE_URI pointing at the temporary database (never data/armada.db):

    python scripts/quartermaster_e2e_helper.py setup <out.json> <admin password>
        creates the admin user and the restock keys (launcher; distributors "Dist" and "DistNA"; workers "Main",
        "Alt", "NaAlt"; external worker "Friend") and writes {key name: plaintext} to out.json
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

KEYS = [
    # (name, role, account, external)
    ('launcher', 'launcher', '', False),
    ('distributor', 'distributor', 'Dist', False),
    ('Main', 'worker', 'Main', False),
    ('Alt', 'worker', 'Alt', False),
    ('Friend', 'worker', 'Friend', True),
    ('distributorNA', 'distributor', 'DistNA', False),  # the NA distributor (scenario E)
    ('NaAlt', 'worker', 'NaAlt', False),
]


def _app():
    uri = os.environ.get('SQLALCHEMY_DATABASE_URI', '')
    if not uri.startswith('sqlite:///') or uri.replace('\\', '/').endswith('data/armada.db'):
        sys.exit('Refusing to run: set SQLALCHEMY_DATABASE_URI to the E2E run\'s temporary SQLite database')
    from app import create_app
    return create_app()


def setup(out_path, password):
    from app import db
    from app.models.restock import RestockKey
    from app.models.user import User
    app = _app()
    with app.app_context():
        if User.query.filter_by(username='admin').first() is None:
            admin = User(username='admin', role=User.ROLE_ADMIN)
            admin.set_password(password)
            db.session.add(admin)
        plaintexts = {}
        for name, role, account, external in KEYS:
            key, plaintext = RestockKey.create(f'e2e {name}', role, account, external, 'e2e')
            db.session.add(key)
            plaintexts[name] = plaintext
        db.session.commit()
    with open(out_path, 'w', encoding='utf-8') as f:
        json.dump(plaintexts, f)
    print(f'Created the admin user and {len(plaintexts)} keys')


if __name__ == '__main__':
    if len(sys.argv) == 4 and sys.argv[1] == 'setup':
        setup(sys.argv[2], sys.argv[3])
    else:
        sys.exit(__doc__)
