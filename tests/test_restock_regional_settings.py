"""Quartermaster restock: the regional-distributor settings (distributors, travel table, meeting worlds)."""
import pytest

from app.services.restock.settings import DEFAULT_TRAVEL, settings_error, with_regional_defaults

BASE = {'targetTanks': 3000, 'targetKits': 1500, 'overrides': {}, 'included': [1], 'suppliers': [],
        'meetingAetheryteId': 8, 'stepTimeoutMinutes': 5, 'gatherTimeoutMinutes': 30}


def test_regional_fields_accepted():
    assert settings_error({**BASE,
                           'distributors': [{'cid': 7, 'name': 'A@Moogle', 'account': 'dist'}],
                           'travel': {'NA': ['OCE', 'EU'], 'EU': ['OCE'], 'JP': ['OCE'], 'OCE': []},
                           'meetingWorlds': {'OCE': 'Ravana', 'NA': None}}) is None


@pytest.mark.parametrize('bad', [
    {'distributors': 'x'},
    {'distributors': [{'cid': 7, 'name': 'A@Moogle'}]},
    {'distributors': [{'cid': 7, 'name': 'A@Moogle', 'account': 'd'}, {'cid': 7, 'name': 'B@Moogle', 'account': 'e'}]},
    {'distributors': [{'cid': -1, 'name': 'A@Moogle', 'account': 'd'}]},
    {'travel': {'XX': []}},
    {'travel': {'NA': ['XX']}},
    {'travel': {'NA': 'OCE'}},
    {'meetingWorlds': {'OCE': 'Moogle'}},
    {'meetingWorlds': {'OCE': 'Nowhere'}},
    {'meetingWorlds': {'XX': None}},
])
def test_regional_fields_rejected(bad):
    assert settings_error({**BASE, **bad})


def test_travel_rejects_unknown_region():
    assert settings_error({**BASE, 'travel': {'MARS': ['NA']}})


def test_meeting_world_must_be_in_region():
    assert settings_error({**BASE, 'meetingWorlds': {'OCE': 'Moogle'}})


def test_defaults_filled():
    out = with_regional_defaults(BASE, None)
    assert out['travel'] == DEFAULT_TRAVEL
    assert out['meetingWorlds'] == {'NA': None, 'EU': None, 'OCE': None, 'JP': None}
    assert out['distributors'] == []
    assert 'travel' not in BASE  # input untouched


def test_default_travel_is_todays_rules():
    assert DEFAULT_TRAVEL == {'NA': ['OCE'], 'EU': ['OCE'], 'JP': ['OCE'], 'OCE': []}


def test_legacy_distributor_migrates():
    out = with_regional_defaults({**BASE, 'distributorCid': 7, 'distributorName': 'A@Moogle'}, 'dist')
    assert out['distributors'] == [{'cid': 7, 'name': 'A@Moogle', 'account': 'dist'}]


def test_legacy_distributor_without_account_not_migrated():
    out = with_regional_defaults({**BASE, 'distributorCid': 7, 'distributorName': 'A@Moogle'}, None)
    assert out['distributors'] == []


def test_existing_distributors_kept():
    stored = {**BASE, 'distributorCid': 7, 'distributorName': 'A@Moogle',
              'distributors': [{'cid': 8, 'name': 'B@Gilgamesh', 'account': 'na'}]}
    assert with_regional_defaults(stored, 'dist')['distributors'] == stored['distributors']
