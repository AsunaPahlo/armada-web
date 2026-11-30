"""Tests for the Gil tab's by-tag view (character gil grouped by their FC's tags)."""
from datetime import date, datetime


def _char(cid, total=0, player=None, retainer=None, delta=0, excluded=False):
    if player is None:
        player = total
    if retainer is None:
        retainer = total - player
    return {
        'cid': cid, 'character_name': f'C{cid}', 'gil_player': player,
        'gil_retainer': retainer, 'total': player + retainer, 'delta': delta,
        'excluded': excluded,
    }


TAG_A = {'id': 1, 'name': 'Alpha', 'color': 'primary'}
TAG_B = {'id': 2, 'name': 'Beta', 'color': 'success'}


def test_multi_tag_fc_counts_character_in_each_tag():
    from app.services.gil_by_tag import compute_gil_by_tag
    chars = [_char('1', player=100, retainer=50, delta=10)]
    result = compute_gil_by_tag(chars, {'1': '900'}, {'900': [TAG_A, TAG_B]})
    by_id = {b['tag_id']: b for b in result}
    for tid in (1, 2):
        assert by_id[tid]['total'] == 150
        assert by_id[tid]['gil_player'] == 100
        assert by_id[tid]['gil_retainer'] == 50
        assert by_id[tid]['delta'] == 10
        assert by_id[tid]['character_count'] == 1
    assert by_id[1]['tag_name'] == 'Alpha' and by_id[1]['color'] == 'primary'


def test_untagged_bucket_collects_unknown_and_untagged_fcs_and_is_last():
    from app.services.gil_by_tag import compute_gil_by_tag
    chars = [
        _char('1', total=10),        # tagged FC
        _char('2', total=500),       # FC with no tags
        _char('3', total=700),       # character not in fleet data
    ]
    result = compute_gil_by_tag(chars, {'1': '900', '2': '901'}, {'900': [TAG_A]})
    assert [b['tag_name'] for b in result] == ['Alpha', 'Untagged']
    untagged = result[-1]
    assert untagged['tag_id'] is None
    assert untagged['color'] == 'secondary'
    assert untagged['total'] == 1200
    assert untagged['character_count'] == 2


def test_untagged_omitted_when_everyone_tagged():
    from app.services.gil_by_tag import compute_gil_by_tag
    result = compute_gil_by_tag([_char('1', total=5)], {'1': '900'}, {'900': [TAG_A]})
    assert [b['tag_id'] for b in result] == [1]


def test_excluded_characters_are_skipped():
    from app.services.gil_by_tag import compute_gil_by_tag
    chars = [_char('1', total=100), _char('2', total=999, excluded=True)]
    result = compute_gil_by_tag(chars, {'1': '900', '2': '900'}, {'900': [TAG_A]})
    assert result[0]['total'] == 100
    assert result[0]['character_count'] == 1


def test_tags_sorted_by_total_desc_then_name():
    from app.services.gil_by_tag import compute_gil_by_tag
    tag_c = {'id': 3, 'name': 'Charlie', 'color': 'info'}
    chars = [_char('1', total=10), _char('2', total=300), _char('3', total=300)]
    result = compute_gil_by_tag(
        chars, {'1': 'a', '2': 'b', '3': 'c'},
        {'a': [TAG_A], 'b': [tag_c], 'c': [TAG_B]},
    )
    assert [b['tag_name'] for b in result] == ['Beta', 'Charlie', 'Alpha']


def test_cids_are_matched_as_strings():
    from app.services.gil_by_tag import compute_gil_by_tag
    result = compute_gil_by_tag([_char('42', total=7)], {42: 900}, {'900': [TAG_A]})
    assert result[0]['tag_id'] == 1


def test_empty_input_returns_empty_list():
    from app.services.gil_by_tag import compute_gil_by_tag
    assert compute_gil_by_tag([], {}, {}) == []


def test_fleet_manager_character_fc_ids(app, db, monkeypatch):
    from app.services.config_parser import AccountData, CharacterInfo
    from app.services.fleet_manager import FleetManager

    def mk(cid, fc_id):
        return CharacterInfo(cid=cid, name='x', world='Lich', fc_id=fc_id, gil=0,
                             ceruleum=0, repair_kits=0, num_sub_slots=0)

    acct = AccountData(nickname='a', config_path='plugin')
    acct.characters = [mk(1, 900), mk(2, 0)]
    fm = FleetManager()
    monkeypatch.setattr(fm, 'get_data', lambda: [acct])
    assert fm.get_character_fc_ids() == {'1': '900'}


def _login(client):
    from app.models.user import User
    from app import db as _db
    u = User(username='gil-tester', role='admin')
    u.set_password('testpass')
    _db.session.add(u)
    _db.session.commit()
    client.post('/auth/login', data={'username': 'gil-tester', 'password': 'testpass'},
                follow_redirects=True)


def test_gil_api_data_includes_by_tag(client, app, db, monkeypatch):
    from app.models.gil_record import GilRecord
    from app.models.tag import FCTag, FCTagAssignment
    from app.models.api_key import APIKey
    from app.services import get_fleet_manager

    key = APIKey.create(name='k')
    db.session.add(key)
    db.session.commit()
    today = date.today()
    for cid, name, player, retainer in (('1', 'Aa', 100, 20), ('2', 'Bb', 5, 0)):
        db.session.add(GilRecord(
            api_key_id=key.id, client_nickname='c', character_name=name, world='Lich',
            cid=cid, gil_player=player, gil_retainer=retainer, record_date=today,
            timestamp=datetime.utcnow(),
        ))
    tag = FCTag(name='Main', color='primary')
    db.session.add(tag)
    db.session.commit()
    db.session.add(FCTagAssignment(fc_id='900', tag_id=tag.id))
    db.session.commit()

    monkeypatch.setattr(get_fleet_manager(app), 'get_character_fc_ids', lambda: {'1': '900'})
    _login(client)
    resp = client.get('/gil/api/data?days=30')
    assert resp.status_code == 200
    by_tag = resp.get_json()['by_tag']
    assert [(b['tag_name'], b['total'], b['character_count']) for b in by_tag] == [
        ('Main', 120, 1), ('Untagged', 5, 1),
    ]


def test_gil_page_has_view_toggle(client, app, db):
    _login(client)
    html = client.get('/gil/').get_data(as_text=True)
    assert 'id="gil-view-toggle"' in html
    assert 'data-view="tag"' in html
