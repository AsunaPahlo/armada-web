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
        'main': [_char(1), _char(2), _char(3, subs=False), _char(4), _char(5), _char(8, subs=False)],
        'ext': [_char(6, tanks=5000, kits=500), _char(7)],
    }
    settings = _settings(included=[1, 2, 3, 4, 6, 7, 8], suppliers=[4, 8])
    return character_rows(accounts, settings, external={'ext'}, online={'main'})


def test_select_included_excludes_external_and_no_subs_but_keeps_suppliers_with_subs():
    # 3 has no subs, 4 is a supplier with subs (it tops itself up), 5 is not included, 6 and 7 are external,
    # 8 is a supplier without subs
    assert select_included(_mixed_rows()) == {1, 2, 4}


def test_schedule_included_mode_never_selects_external():
    rows = _mixed_rows()
    assert select_for_schedule(rows, 'included', None, {}) == {1, 2, 4}
    # even when forecasts mention external characters
    assert select_for_schedule(rows, 'forecast', 10, {1: 99.0, 2: 99.0, 4: 99.0, 6: 0.0, 7: 0.0}) == set()


def test_supply_check_selected_supplier_is_not_counted_as_need():
    accounts = {'main': [_char(1, tanks=0, kits=0), _char(9, tanks=10, kits=1)]}
    rows = character_rows(accounts, _settings(included=[1, 9], suppliers=[9]), external=set(), online=set())
    check = supply_check(rows, {1, 9})
    assert (check['needTanks'], check['needKits']) == (1000, 100)  # only 1: 9 tops itself up from its own stock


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
                 _char(9, tanks=3000, kits=250, subs=False)],
        'ext': [_char(8, tanks=7000, kits=700, subs=False)],
    }
    settings = _settings(included=[1, 2], suppliers=[9, 8])
    rows = character_rows(accounts, settings, external={'ext'}, online=set())
    check = supply_check(rows, {1, 2})
    assert check == {'needTanks': 600, 'needKits': 110, 'supplierTanks': 3000, 'supplierKits': 250,
                     'buyableTanks': 0, 'fcCredits': 0, 'keptTanks': 0, 'keptKits': 0, 'retainersCounted': 0,
                     'suppliers': 1, 'lowBagSuppliers': 0, 'bagWarnSlots': 10}


def test_supply_check_suppliers_with_submarines_keep_their_own_target():
    accounts = {'main': [_char(1), _char(9, tanks=3000, kits=250), _char(10, tanks=50, kits=40),
                         _char(11, tanks=500, kits=60, subs=False)]}
    settings = _settings(included=[1], suppliers=[9, 10, 11], overrides={'9': {'tanks': 2000, 'kits': None}})
    rows = character_rows(accounts, settings, external=set(), online=set())
    check = supply_check(rows, {1}, {9: {'kitsWithRetainers': 900}})
    # 9 keeps 2000/100 (override), 10 keeps 1000/100 (more than it has: gives nothing), 11 has no subs: keeps nothing
    assert (check['keptTanks'], check['keptKits']) == (3000, 200)
    assert check['supplierKits'] == (900 - 100) + 0 + 60
    assert check['supplierTanks'] == 3550  # bags as held; the page takes keptTanks off the total


def test_supply_check_counts_fc_credits_once_per_fc_and_retainer_kits():
    accounts = {'main': [_char(1, tanks=0, kits=0), _char(9, tanks=500, kits=40, subs=False),
                         _char(10, tanks=200, kits=5, subs=False), _char(11, tanks=0, kits=7, subs=False)]}
    rows = character_rows(accounts, _settings(included=[1], suppliers=[9, 10, 11]), external=set(), online=set())
    stock = {
        9: {'fcId': 'fcA', 'fcCredits': 123_456, 'kitsWithRetainers': 940},   # retainers hold 900 more
        10: {'fcId': 'fcA', 'fcCredits': 123_456, 'kitsWithRetainers': None},  # same FC: credits not counted twice
        11: {'fcId': 'fcB', 'fcCredits': 50_099, 'kitsWithRetainers': 3},     # stale lower than bags: bags win
    }
    check = supply_check(rows, {1}, stock)
    assert check['supplierTanks'] == 700
    assert check['buyableTanks'] == 1234 + 500          # 100 credits per tank, each FC once
    assert check['fcCredits'] == 123_456 + 50_099
    assert check['supplierKits'] == 940 + 5 + 7
    assert check['retainersCounted'] == 2 and check['suppliers'] == 3


def test_supplier_stock_reads_fc_credits_and_retainer_kits(db):
    from app.models.fc_credits_snapshot import FCCreditsSnapshot
    from app.services.restock.selection import supplier_stock
    from datetime import date, timedelta
    db.session.add(FCCreditsSnapshot(fc_id='111', snapshot_date=date.today() - timedelta(days=2), credits=10))
    db.session.add(FCCreditsSnapshot(fc_id='111', snapshot_date=date.today(), credits=77_000))
    db.session.commit()
    fm = SimpleNamespace(
        get_data=lambda: [SimpleNamespace(characters=[SimpleNamespace(cid=9, fc_id=111),
                                                      SimpleNamespace(cid='18014398509481985', fc_id=0)])],
        supplier_entries=lambda: [{'cid': '9', 'repair_kits': 1200}, {'cid': 'bad', 'repair_kits': 5}])
    assert supplier_stock(fm) == {
        9: {'fcId': '111', 'fcCredits': 77_000, 'kitsWithRetainers': 1200},
        18014398509481985: {'fcId': None, 'fcCredits': None, 'kitsWithRetainers': None},
    }


def test_supplier_stock_falls_back_to_the_supplier_entry_for_fc_and_credits(db):
    # A supplier usually has no submarines, so Armada's fleet data may not list it: its Supplier Character
    # entry from the Armada plugin still carries its FC and that FC's credits
    from app.models.fc_credits_snapshot import FCCreditsSnapshot
    from app.services.restock.selection import supplier_stock
    from datetime import date
    db.session.add(FCCreditsSnapshot(fc_id='222', snapshot_date=date.today(), credits=90_000))
    db.session.commit()
    fm = SimpleNamespace(
        get_data=lambda: [SimpleNamespace(characters=[])],
        supplier_entries=lambda: [
            {'cid': '9', 'repair_kits': 0, 'fc_id': '222', 'fc_credits': 1_000},     # snapshot wins (fresher history)
            {'cid': '10', 'repair_kits': 3, 'fc_id': '333', 'fc_credits': 45_600},   # no snapshot: entry's credits
            {'cid': '11', 'repair_kits': 1, 'fc_id': '0', 'fc_credits': 0},          # no FC
        ])
    assert supplier_stock(fm) == {
        9: {'fcId': '222', 'fcCredits': 90_000, 'kitsWithRetainers': 0},
        10: {'fcId': '333', 'fcCredits': 45_600, 'kitsWithRetainers': 3},
        11: {'fcId': None, 'fcCredits': None, 'kitsWithRetainers': 1},
    }


def test_fc_days_by_cid_maps_characters_to_fc_days():
    chars = [SimpleNamespace(cid=1, fc_id=111), SimpleNamespace(cid='2', fc_id='222'),
             SimpleNamespace(cid=3, fc_id=0), SimpleNamespace(cid=4, fc_id=333)]
    fm = SimpleNamespace(
        get_data=lambda: [SimpleNamespace(characters=chars[:2]), SimpleNamespace(characters=chars[2:])],
        get_dashboard_data=lambda: {'fc_summaries': [
            {'fc_id': '111', 'days_until_restock': 2.5},
            {'fc_id': '222', 'days_until_restock': None}]})
    assert fc_days_by_cid(fm) == {1: 2.5, 2: None}


def test_supplier_estimates_add_fc_credits_and_retainer_kits_to_the_bags():
    from app.services.restock.selection import supplier_estimates
    accounts = {'main': [_char(1, tanks=0, kits=0), _char(9, tanks=500, kits=40), _char(10, tanks=200, kits=5)],
                'alt': [_char(11, tanks=0, kits=7)]}
    stock = {
        9: {'fcId': 'fcA', 'fcCredits': 123_456, 'kitsWithRetainers': 940},
        10: {'fcId': None, 'fcCredits': None, 'kitsWithRetainers': None},
        11: {'fcId': 'fcB', 'fcCredits': 50_099, 'kitsWithRetainers': 3},   # stale lower than bags: bags win
    }
    assert supplier_estimates(accounts, [9, 10, 11, 404], stock) == [
        {'cid': 9, 'tanks': 500 + 1234, 'kits': 940},
        {'cid': 10, 'tanks': 200, 'kits': 5},
        {'cid': 11, 'tanks': 500, 'kits': 7},
    ]


def test_fc_restock_by_cid_carries_days_and_the_limiting_resource():
    from app.services.restock.selection import fc_restock_by_cid
    chars = [SimpleNamespace(cid=1, fc_id=111), SimpleNamespace(cid=2, fc_id=222), SimpleNamespace(cid=3, fc_id=0)]
    fm = SimpleNamespace(
        get_data=lambda: [SimpleNamespace(characters=chars)],
        get_dashboard_data=lambda: {'fc_summaries': [
            {'fc_id': '111', 'days_until_restock': 2.5, 'limiting_resource': 'Ceruleum'},
            {'fc_id': '222', 'days_until_restock': None}]})
    assert fc_restock_by_cid(fm) == {1: {'days': 2.5, 'limiting': 'Ceruleum'}, 2: {'days': None, 'limiting': None}}


def test_rows_flag_suppliers_low_on_bag_space():
    accounts = {'main': [dict(_char(1), freeSlots=4), dict(_char(2), freeSlots=None), dict(_char(3), freeSlots=4),
                         dict(_char(4), freeSlots=10), _char(5)]}
    settings = _settings(suppliers=[1, 2, 4, 5], bagWarnSlots=10)
    rows = _by_cid(character_rows(accounts, settings, external=set(), online=set()))
    assert rows[1]['freeSlots'] == 4 and rows[1]['bagWarning'] is True
    assert rows[2]['freeSlots'] is None and rows[2]['bagWarning'] is False
    assert rows[3]['bagWarning'] is False          # not a supplier
    assert rows[4]['bagWarning'] is False          # exactly the threshold is not below it
    assert rows[5]['freeSlots'] is None and rows[5]['bagWarning'] is False
    # stored settings that predate the option fall back to the default of 10
    old = _by_cid(character_rows(accounts, _settings(suppliers=[1]), external=set(), online=set()))
    assert old[1]['bagWarning'] is True


def test_supply_check_counts_low_bag_suppliers():
    accounts = {'main': [dict(_char(1), freeSlots=2), dict(_char(2), freeSlots=50), dict(_char(3), freeSlots=1)],
                'ext': [dict(_char(4), freeSlots=0)]}
    settings = _settings(suppliers=[1, 2, 4], bagWarnSlots=10)
    rows = character_rows(accounts, settings, external={'ext'}, online=set())
    assert supply_check(rows, set())['lowBagSuppliers'] == 1   # only the non-external supplier below the threshold
    assert supply_check(rows, set(), bag_warn_slots=7)['bagWarnSlots'] == 7
    assert supply_check(rows, set())['bagWarnSlots'] == 10
