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
    warn_slots = settings.get('bagWarnSlots', 10)  # stored settings may predate the option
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
            free_slots = char.get('freeSlots')
            is_supplier = cid in suppliers
            rows.append({
                'account': account, 'external': account in external, 'online': account in online,
                'cid': cid, 'name': char['name'], 'homeWorld': char['homeWorld'],
                'region': get_world_region(char['homeWorld']),
                'ceruleum': char['ceruleum'], 'repairKits': char['repairKits'],
                'hasSubmarines': char['hasSubmarines'],
                'included': cid in included, 'supplier': is_supplier,
                'freeSlots': free_slots,
                'bagWarning': bool(is_supplier and free_slots is not None and free_slots < warn_slots),
                'targetTanks': target_tanks, 'targetKits': target_kits,
                'tankLevel': _level(char['ceruleum'], target_tanks),
                'kitLevel': _level(char['repairKits'], target_kits),
            })
    return rows


def _eligible(row):
    # A supplier with submarines is restocked too: the plugin has it top itself up from its own stock first
    return row['included'] and row['hasSubmarines'] and not row['external']


def select_included(rows):
    """Content ids of included characters that have submarines and are not external (suppliers included)."""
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


CREDITS_PER_TANK = 100  # FC credit shop price of a ceruleum tank (the plugin's TankPurchase.CreditsPerTank)


def supply_check(rows, selection, stock=None, bag_warn_slots=10):
    """What the selection needs to reach its targets, against what the suppliers can hand over.

    Tanks: what suppliers hold in their bags plus what their FCs' credits can buy (each FC once, since suppliers
    in one FC share its credits). Kits: bags, or bags plus retainers where the Armada plugin reports the supplier
    (`stock`, from supplier_stock(); a reported total below the bag count is stale, so the bags win).
    bagWarnSlots echoes the threshold the rows' bagWarning used (the page words its warning with it).
    A supplier with submarines keeps its own target (the plugin never hands that over): its kits count only above
    its kit target, and keptTanks is what all such suppliers keep (subtracted from the tank total on the page)."""
    stock = stock or {}
    chosen = [r for r in rows if r['cid'] in selection]
    suppliers = [r for r in rows if r['supplier'] and not r['external']]
    credits_by_fc = {}
    kits = 0
    counted = 0
    kept_tanks = kept_kits = 0
    for r in suppliers:
        keep_tanks = r['targetTanks'] if r['hasSubmarines'] else 0
        keep_kits = r['targetKits'] if r['hasSubmarines'] else 0
        kept_tanks += keep_tanks
        kept_kits += keep_kits
        info = stock.get(r['cid']) or {}
        if info.get('fcId') and info.get('fcCredits'):
            credits_by_fc[info['fcId']] = max(credits_by_fc.get(info['fcId'], 0), int(info['fcCredits']))
        with_retainers = info.get('kitsWithRetainers')
        if with_retainers is not None:
            counted += 1
            kits += max(0, max(r['repairKits'], int(with_retainers)) - keep_kits)
        else:
            kits += max(0, r['repairKits'] - keep_kits)
    # A selected supplier tops itself up from its own stock (kept out of the supplier totals): not counted as need
    chosen = [r for r in chosen if not r['supplier']]
    return {
        'needTanks': sum(max(0, r['targetTanks'] - r['ceruleum']) for r in chosen),
        'needKits': sum(max(0, r['targetKits'] - r['repairKits']) for r in chosen),
        'supplierTanks': sum(r['ceruleum'] for r in suppliers),
        'supplierKits': kits,
        'buyableTanks': sum(c // CREDITS_PER_TANK for c in credits_by_fc.values()),
        'fcCredits': sum(credits_by_fc.values()),
        'keptTanks': kept_tanks,
        'keptKits': kept_kits,
        'retainersCounted': counted,
        'suppliers': len(suppliers),
        'lowBagSuppliers': sum(1 for r in suppliers if r['bagWarning']),
        'bagWarnSlots': bag_warn_slots,
    }


def supplier_estimates(accounts, supplier_cids, stock):
    """What each supplier can hand over in all, for the distributor to ask the best-stocked one first.

    accounts: {nickname: [character dicts]} as stored; stock: supplier_stock()'s result. Tanks: the bags plus what the
    FC's credits buy (an FC shared by suppliers counts for each of them: it is only an estimate). Kits: the bags, or
    the retainer-inclusive count when it is higher. Suppliers missing from the stored accounts are left out."""
    wanted = set(supplier_cids or [])
    result = []
    for chars in accounts.values():
        for c in chars:
            if c['cid'] not in wanted:
                continue
            info = stock.get(c['cid']) or {}
            credits = info.get('fcCredits') or 0
            tanks = int(c.get('ceruleum') or 0) + int(credits) // CREDITS_PER_TANK
            kits = max(int(c.get('repairKits') or 0), int(info.get('kitsWithRetainers') or 0))
            result.append({'cid': c['cid'], 'tanks': tanks, 'kits': kits})
    return sorted(result, key=lambda e: e['cid'])


def supplier_stock(fleet_manager):
    """Per character content id: its FC, that FC's latest credits, and repair kits including retainers.

    From Armada's own plugin data: FC membership from the fleet data, credits from the FC credit snapshots, and
    retainer-inclusive kits from the Armada plugin's Supplier Characters (needs AllaganTools on that client)."""
    from app.models.fc_credits_snapshot import FCCreditsSnapshot

    def as_cid(value):
        try:
            cid = int(str(value))
        except (TypeError, ValueError):
            return None
        return cid if 0 <= cid < 2 ** 64 else None

    def as_fc(value):
        text = str(value).strip() if value is not None else ''
        return text if text and text != '0' else None

    def as_int(value):
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    fc_by_cid = {}
    for account in fleet_manager.get_data():
        for char in account.characters:
            cid = as_cid(char.cid)
            if cid is not None:
                fc_by_cid[cid] = as_fc(char.fc_id)
    # The Armada plugin's Supplier Characters: retainer-inclusive kits, and their FC and its credits. Suppliers
    # usually have no submarines, so the fleet data may not list them at all: their entry is then the only source.
    kits, entry_credits = {}, {}
    for entry in fleet_manager.supplier_entries():
        cid = as_cid(entry.get('cid')) if isinstance(entry, dict) else None
        if cid is None:
            continue
        repair_kits = as_int(entry.get('repair_kits') or 0)
        if repair_kits is not None:
            kits[cid] = repair_kits
        fc_id = as_fc(entry.get('fc_id'))
        if fc_id and not fc_by_cid.get(cid):
            fc_by_cid[cid] = fc_id
        entry_fc_credits = as_int(entry.get('fc_credits'))
        if fc_id and entry_fc_credits:
            entry_credits[fc_id] = max(entry_credits.get(fc_id, 0), entry_fc_credits)
    credits = {}
    for fc_id in {f for f in fc_by_cid.values() if f}:
        row = (FCCreditsSnapshot.query.filter_by(fc_id=fc_id)
               .order_by(FCCreditsSnapshot.snapshot_date.desc()).first())
        credits[fc_id] = int(row.credits) if row else entry_credits.get(fc_id)
    result = {}
    for cid in set(fc_by_cid) | set(kits):
        fc_id = fc_by_cid.get(cid)
        result[cid] = {'fcId': fc_id, 'fcCredits': credits.get(fc_id) if fc_id else None,
                       'kitsWithRetainers': kits.get(cid)}
    return result


def fc_restock_by_cid(fleet_manager):
    """Each character's FC days until restock and what runs out first ({cid: {'days', 'limiting'}}), from Armada's
    own plugin data, as the dashboard shows them. Characters without an FC are left out."""
    by_fc = {str(fc['fc_id']): {'days': fc.get('days_until_restock'), 'limiting': fc.get('limiting_resource')}
             for fc in fleet_manager.get_dashboard_data().get('fc_summaries', [])}
    result = {}
    bad = []
    for account in fleet_manager.get_data():
        for char in account.characters:
            fc_id = str(char.fc_id) if char.fc_id else ''
            if fc_id and fc_id != '0' and fc_id in by_fc:
                try:
                    cid = int(char.cid)
                except (TypeError, ValueError):
                    bad.append(char.cid)
                    continue
                result[cid] = by_fc[fc_id]
    if bad:  # one bad character must not stop a forecast-mode schedule for everyone else
        logger.warning(f'FC days: skipped {len(bad)} characters with an invalid content id: {bad[:5]!r}')
    return result


def fc_days_by_cid(fleet_manager):
    """Each character's FC days until restock, from Armada's own plugin data. Characters without an FC are left out."""
    return {cid: v['days'] for cid, v in fc_restock_by_cid(fleet_manager).items()}
