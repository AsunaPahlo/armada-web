"""Which characters a restock run covers: rows for the UI, selection rules and the supply check."""
from app.services.submarine_data import get_world_region
from app.utils.logging import get_logger

logger = get_logger('Restock')


def _level(count, target):
    """Same rule as the plugin: good at or above target, low at half or more, else critical."""
    if target <= 0 or count >= target:
        return 'good'
    return 'low' if 2 * count >= target else 'critical'


def character_rows(accounts, settings, external, online):
    """One row per stored character, with its targets and stock levels."""
    included = set(settings.get('included') or [])
    suppliers = set(settings.get('suppliers') or [])
    overrides = settings.get('overrides') or {}
    rows = []
    for account, characters in accounts.items():
        for char in characters:
            cid = char['cid']
            override = overrides.get(str(cid)) or {}
            target_tanks = override.get('tanks')
            if target_tanks is None:
                target_tanks = settings['targetTanks']
            target_kits = override.get('kits')
            if target_kits is None:
                target_kits = settings['targetKits']
            rows.append({
                'account': account, 'external': account in external, 'online': account in online,
                'cid': cid, 'name': char['name'], 'homeWorld': char['homeWorld'],
                'region': get_world_region(char['homeWorld']),
                'ceruleum': char['ceruleum'], 'repairKits': char['repairKits'],
                'hasSubmarines': char['hasSubmarines'],
                'included': cid in included, 'supplier': cid in suppliers,
                'targetTanks': target_tanks, 'targetKits': target_kits,
                'tankLevel': _level(char['ceruleum'], target_tanks),
                'kitLevel': _level(char['repairKits'], target_kits),
            })
    return rows


def _eligible(row):
    return row['included'] and row['hasSubmarines'] and not row['supplier'] and not row['external']


def select_included(rows):
    """Content ids of included characters that have submarines and are neither suppliers nor external."""
    return {r['cid'] for r in rows if _eligible(r)}


def select_for_schedule(rows, mode, forecast_days, fc_days_by_cid):
    """Content ids a schedule entry restocks. Only eligible (included, non-external) characters qualify."""
    eligible = [r for r in rows if _eligible(r)]
    if mode != 'forecast':
        return {r['cid'] for r in eligible}
    selected = set()
    for r in eligible:
        days = fc_days_by_cid.get(r['cid'])
        if days is None:
            if r['tankLevel'] != 'good' or r['kitLevel'] != 'good':
                selected.add(r['cid'])
        elif days < forecast_days:
            selected.add(r['cid'])
    return selected


def supply_check(rows, selection):
    """What the selection needs to reach its targets, against the suppliers' own stock."""
    chosen = [r for r in rows if r['cid'] in selection]
    suppliers = [r for r in rows if r['supplier'] and not r['external']]
    return {
        'needTanks': sum(max(0, r['targetTanks'] - r['ceruleum']) for r in chosen),
        'needKits': sum(max(0, r['targetKits'] - r['repairKits']) for r in chosen),
        'supplierTanks': sum(r['ceruleum'] for r in suppliers),
        'supplierKits': sum(r['repairKits'] for r in suppliers),
    }


def fc_days_by_cid(fleet_manager):
    """Each character's FC days until restock, from Armada's own plugin data. Characters without an FC are left out."""
    days_by_fc = {str(fc['fc_id']): fc.get('days_until_restock')
                  for fc in fleet_manager.get_dashboard_data().get('fc_summaries', [])}
    result = {}
    bad = []
    for account in fleet_manager.get_data():
        for char in account.characters:
            fc_id = str(char.fc_id) if char.fc_id else ''
            if fc_id and fc_id != '0' and fc_id in days_by_fc:
                try:
                    cid = int(char.cid)
                except (TypeError, ValueError):
                    bad.append(char.cid)
                    continue
                result[cid] = days_by_fc[fc_id]
    if bad:  # one bad character must not stop a forecast-mode schedule for everyone else
        logger.warning(f'FC days: skipped {len(bad)} characters with an invalid content id: {bad[:5]!r}')
    return result
