"""Character rows, selection and supply check for the restock UI and schedule."""
from types import SimpleNamespace

from app.services.restock.selection import (
    character_rows, fc_days_by_cid, select_for_schedule, select_included, supply_check)


def _char(cid, name='X', world='Cactuar', tanks=0, kits=0, subs=True):
    return {'cid': cid, 'name': name, 'homeWorld': world, 'currentWorld': world,
            'ceruleum': tanks, 'repairKits': kits, 'hasSubmarines': subs}


def _settings(**over):
    base = {'targetTanks': 1000, 'targetKits': 100, 'overrides': {}, 'included': [], 'suppliers': [],
            'meetingAetheryteId': 8, 'stepTimeoutMinutes': 5, 'gatherTimeoutMinutes': 10}
    base.update(over)
    return base


def _by_cid(rows):
    return {r['cid']: r for r in rows}


def test_rows_levels_and_targets_with_overrides():
    accounts = {'main': [_char(1, tanks=1000, kits=100), _char(2, tanks=500, kits=50),
                         _char(3, tanks=499, kits=49), _char(4, tanks=10, kits=0)]}
    settings = _settings(included=[1, 2], suppliers=[4],
                         overrides={'3': {'tanks': 200, 'kits': None}, '4': {'tanks': 0, 'kits': 0}})
    rows = _by_cid(character_rows(accounts, settings, external=set(), online={'main'}))
    assert (rows[1]['tankLevel'], rows[1]['kitLevel']) == ('good', 'good')
    assert (rows[2]['tankLevel'], rows[2]['kitLevel']) == ('low', 'low')
    # override tanks 200 -> 499 good; kits target falls back to global 100 -> 49 critical
    assert (rows[3]['targetTanks'], rows[3]['targetKits']) == (200, 100)
    assert (rows[3]['tankLevel'], rows[3]['kitLevel']) == ('good', 'critical')
    # target 0 is always good
    assert (rows[4]['tankLevel'], rows[4]['kitLevel']) == ('good', 'good')
    assert rows[1]['included'] and not rows[3]['included']
    assert rows[4]['supplier'] and not rows[1]['supplier']
    assert rows[1]['account'] == 'main' and rows[1]['online'] is True and rows[1]['external'] is False


def test_rows_region_from_home_world():
    accounts = {'a': [_char(1, world='Cactuar'), _char(2, world='Ravana'), _char(3, world='Nowhere')]}
    rows = _by_cid(character_rows(accounts, _settings(), set(), set()))
    assert rows[1]['region'] == 'NA'
    assert rows[2]['region'] == 'OCE'
    assert rows[3]['region'] == 'Unknown'
    assert rows[1]['online'] is False


def _mixed_rows():
    accounts = {
        'main': [_char(1), _char(2), _char(3, subs=False), _char(4), _char(5)],
        'ext': [_char(6, tanks=5000, kits=500), _char(7)],
    }
    settings = _settings(included=[1, 2, 3, 4, 6, 7], suppliers=[4])
    return character_rows(accounts, settings, external={'ext'}, online={'main'})


def test_select_included_excludes_suppliers_external_and_no_subs():
    # 3 has no subs, 4 is a supplier, 5 is not included, 6 and 7 are external
    assert select_included(_mixed_rows()) == {1, 2}


def test_schedule_included_mode_never_selects_external():
    rows = _mixed_rows()
    assert select_for_schedule(rows, 'included', None, {}) == {1, 2}
    # even when forecasts mention external characters
    assert select_for_schedule(rows, 'forecast', 10, {1: 99.0, 2: 99.0, 6: 0.0, 7: 0.0}) == set()


def test_schedule_forecast_mode_uses_fc_days_and_falls_back_to_below_target():
    accounts = {'main': [
        _char(1, tanks=1000, kits=100),   # full, FC soon -> selected
        _char(2, tanks=1000, kits=100),   # full, FC far -> not selected
        _char(3, tanks=1000, kits=100),   # full, no forecast -> not below target -> not selected
        _char(4, tanks=100, kits=100),    # tanks below target, no forecast -> selected
        _char(5, tanks=1000, kits=10),    # kits below target, forecast None -> selected
        _char(6, tanks=0, kits=0),        # empty but not included
        _char(7, tanks=0, kits=0),        # empty, FC far -> forecast wins -> not selected
    ]}
    rows = character_rows(accounts, _settings(included=[1, 2, 3, 4, 5, 7]), set(), {'main'})
    days = {1: 1.5, 2: 9.0, 3: None, 5: None, 7: 3.0}
    assert select_for_schedule(rows, 'forecast', 3, days) == {1, 4, 5}


def test_supply_check_sums():
    accounts = {
        'main': [_char(1, tanks=400, kits=90), _char(2, tanks=1200, kits=0), _char(3, tanks=0, kits=0),
                 _char(9, tanks=3000, kits=250)],
        'ext': [_char(8, tanks=7000, kits=700)],
    }
    settings = _settings(included=[1, 2], suppliers=[9, 8])
    rows = character_rows(accounts, settings, external={'ext'}, online=set())
    check = supply_check(rows, {1, 2})
    assert check == {'needTanks': 600, 'needKits': 110, 'supplierTanks': 3000, 'supplierKits': 250}


def test_fc_days_by_cid_maps_characters_to_fc_days():
    chars = [SimpleNamespace(cid=1, fc_id=111), SimpleNamespace(cid='2', fc_id='222'),
             SimpleNamespace(cid=3, fc_id=0), SimpleNamespace(cid=4, fc_id=333)]
    fm = SimpleNamespace(
        get_data=lambda: [SimpleNamespace(characters=chars[:2]), SimpleNamespace(characters=chars[2:])],
        get_dashboard_data=lambda: {'fc_summaries': [
            {'fc_id': '111', 'days_until_restock': 2.5},
            {'fc_id': '222', 'days_until_restock': None}]})
    assert fc_days_by_cid(fm) == {1: 2.5, 2: None}
