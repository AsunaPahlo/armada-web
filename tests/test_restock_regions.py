"""Quartermaster restock: meeting ranks and assigning alts to distributor sections."""
from app.services.restock.regions import assign_sections, meeting_rank
from app.services.restock.settings import DEFAULT_TRAVEL

NO_WORLDS = {'NA': None, 'EU': None, 'OCE': None, 'JP': None}
OCE_RAVANA = {**NO_WORLDS, 'OCE': 'Ravana'}
EU = {'cid': 1, 'name': 'Eu Dist@Moogle', 'account': 'eu'}
NA = {'cid': 2, 'name': 'Na Dist@Gilgamesh', 'account': 'na'}


def test_meeting_rank_rules():
    assert meeting_rank('Moogle', 'Cerberus', DEFAULT_TRAVEL, NO_WORLDS) == 1
    assert meeting_rank('Gilgamesh', 'Ravana', DEFAULT_TRAVEL, NO_WORLDS) == 1
    assert meeting_rank('Ravana', 'Gilgamesh', DEFAULT_TRAVEL, NO_WORLDS) == 2
    assert meeting_rank('Gilgamesh', 'Moogle', DEFAULT_TRAVEL, OCE_RAVANA) == 3
    assert meeting_rank('Gilgamesh', 'Moogle', DEFAULT_TRAVEL, NO_WORLDS) is None
    assert meeting_rank('Nowhere', 'Nowhere', DEFAULT_TRAVEL, NO_WORLDS) == 1
    assert meeting_rank('Gilgamesh', 'Nowhere', DEFAULT_TRAVEL, NO_WORLDS) is None


def test_each_region_goes_to_its_own_distributor():
    homes = {10: 'Moogle', 11: 'Cerberus', 20: 'Gilgamesh', 21: 'Faerie'}
    accounts = {10: 'a', 11: 'b', 20: 'c', 21: 'd'}
    sections, unreachable = assign_sections([EU, NA], homes, accounts, DEFAULT_TRAVEL, NO_WORLDS)
    assert [(s['distributor']['cid'], s['cids']) for s in sections] == [(1, [10, 11]), (2, [20, 21])]
    assert unreachable == []


def test_single_distributor_gets_everyone_reachable():
    homes = {10: 'Moogle', 30: 'Ravana', 20: 'Gilgamesh'}
    sections, unreachable = assign_sections([EU], homes, {10: 'a', 30: 'a', 20: 'a'}, DEFAULT_TRAVEL, NO_WORLDS)
    assert [s['cids'] for s in sections] == [[10, 30]]
    assert unreachable == [20]


def test_unreachable_listed():
    sections, unreachable = assign_sections([NA], {40: 'Tonberry'}, {40: 'a'}, DEFAULT_TRAVEL, NO_WORLDS)
    assert sections == []
    assert unreachable == [40]


def test_third_region_meeting_assigns():
    sections, unreachable = assign_sections([NA], {40: 'Tonberry'}, {40: 'a'}, DEFAULT_TRAVEL, OCE_RAVANA)
    assert [s['cids'] for s in sections] == [[40]]
    assert unreachable == []


def test_rank_beats_order():
    # An OCE alt: NA reaches OCE (rank 1); an OCE distributor would also be rank 1, listed first, so it wins ties,
    # but an EU alt goes to the EU distributor even when NA is listed first (NA can't reach EU: no meeting).
    sections, _ = assign_sections([NA, EU], {10: 'Moogle'}, {10: 'a'}, DEFAULT_TRAVEL, OCE_RAVANA)
    assert [(s['distributor']['cid'], s['cids']) for s in sections] == [(1, [10])]


def test_tie_goes_to_distributor_in_the_alts_region():
    oce = {'cid': 3, 'name': 'Oce Dist@Ravana', 'account': 'oce'}
    homes = {30: 'Ravana', 31: 'Bismarck', 20: 'Gilgamesh', 21: 'Faerie', 22: 'Adamantoise'}
    accts = {c: 'x' for c in homes}
    # Both meet the OCE alts at rank 1 (NA travels to OCE); the OCE distributor lives there, so it serves them.
    sections, _ = assign_sections([NA, oce], homes, accts, DEFAULT_TRAVEL, NO_WORLDS)
    by = {s['distributor']['cid']: s['cids'] for s in sections}
    assert by[3] == [30, 31]
    assert by[2] == [20, 21, 22]


def test_never_assigned_to_own_account_distributor():
    homes = {10: 'Moogle', 11: 'Cerberus'}
    accounts = {10: 'eu', 11: 'b'}
    other_eu = {'cid': 5, 'name': 'Other@Odin', 'account': 'b'}
    sections, unreachable = assign_sections([EU, other_eu], homes, accounts, DEFAULT_TRAVEL, NO_WORLDS)
    by = {s['distributor']['cid']: s['cids'] for s in sections}
    assert by == {1: [11], 5: [10]}
    assert unreachable == []


def test_own_account_only_distributor_is_unreachable():
    sections, unreachable = assign_sections([EU], {10: 'Moogle'}, {10: 'eu'}, DEFAULT_TRAVEL, NO_WORLDS)
    assert sections == []
    assert unreachable == [10]
