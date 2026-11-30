"""Validation of the restock settings document (camelCase JSON), and the regional-distributor defaults."""
REGIONS = ('NA', 'EU', 'OCE', 'JP')  # also the order a third meeting region is preferred in
# Which regions each region's characters can travel to (directed; a region always reaches itself). Today's rules.
DEFAULT_TRAVEL = {'NA': ['OCE'], 'EU': ['OCE'], 'JP': ['OCE'], 'OCE': []}


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _is_count(v):
    return _is_int(v) and v >= 0


def _is_positive(v):
    return _is_int(v) and v > 0


def settings_error(settings):
    """Returns why `settings` cannot be stored, or None. All keys are required so the plugin can decode it."""
    if not isinstance(settings, dict):
        return 'Settings must be a JSON object'
    for field in ('targetTanks', 'targetKits'):
        if not _is_count(settings.get(field)):
            return f'{field} must be a non-negative whole number'
    for field in ('included', 'suppliers'):
        values = settings.get(field)
        if not (isinstance(values, list) and all(_is_int(v) for v in values)):
            return f'{field} must be a list of character content ids'
    overrides = settings.get('overrides')
    if not isinstance(overrides, dict):
        return 'overrides must be an object keyed by character content id'
    for cid, entry in overrides.items():
        if not (isinstance(cid, str) and cid.isascii() and cid.isdecimal()):
            return 'overrides keys must be character content ids'
        if not isinstance(entry, dict):
            return f'overrides[{cid}] must be an object'
        for field in ('tanks', 'kits'):
            value = entry.get(field)
            if value is not None and not _is_count(value):
                return f'overrides[{cid}].{field} must be null or a non-negative whole number'
    for field in ('meetingAetheryteId', 'stepTimeoutMinutes', 'gatherTimeoutMinutes'):
        if not _is_positive(settings.get(field)):
            return f'{field} must be a positive whole number'
    cid = settings.get('distributorCid')
    if cid is not None and not _is_count(cid):
        return 'distributorCid must be null or a non-negative whole number'
    name = settings.get('distributorName')
    if name is not None and not isinstance(name, str):
        return 'distributorName must be null or a string'
    return _regional_error(settings)


def _regional_error(settings):
    from app.services.submarine_data import get_world_region
    distributors = settings.get('distributors')
    if distributors is not None:
        if not isinstance(distributors, list):
            return 'distributors must be a list'
        seen = set()
        for d in distributors:
            if not (isinstance(d, dict) and _is_count(d.get('cid')) and isinstance(d.get('name'), str)
                    and '@' in d['name'] and isinstance(d.get('account'), str) and d['account']):
                return 'each distributor needs cid, name ("Name@World") and account'
            if d['cid'] in seen:
                return 'a character is listed as a distributor twice'
            seen.add(d['cid'])
    travel = settings.get('travel')
    if travel is not None:
        if not isinstance(travel, dict):
            return 'travel must be an object keyed by region'
        for region, targets in travel.items():
            if region not in REGIONS:
                return f'travel: unknown region {region}'
            if not (isinstance(targets, list) and all(t in REGIONS for t in targets)):
                return f'travel[{region}] must be a list of regions'
    worlds = settings.get('meetingWorlds')
    if worlds is not None:
        if not isinstance(worlds, dict):
            return 'meetingWorlds must be an object keyed by region'
        for region, world in worlds.items():
            if region not in REGIONS:
                return f'meetingWorlds: unknown region {region}'
            if world is not None and (not isinstance(world, str) or get_world_region(world) != region):
                return f'meetingWorlds[{region}] must be a world in {region}'
    return None


def with_regional_defaults(settings, legacy_account):
    """
    A copy of `settings` with the regional fields filled in: today's travel table, no meeting worlds, and the
    distributor list. A stored single distributor (distributorCid / distributorName) with no list becomes its one
    entry, on `legacy_account` (the distributor key's account); without that account the list stays empty.
    """
    out = dict(settings)
    if not isinstance(out.get('travel'), dict):
        out['travel'] = {r: list(t) for r, t in DEFAULT_TRAVEL.items()}
    worlds = out.get('meetingWorlds') if isinstance(out.get('meetingWorlds'), dict) else {}
    out['meetingWorlds'] = {r: worlds.get(r) for r in REGIONS}
    distributors = out.get('distributors')
    if not distributors:
        cid, name = out.get('distributorCid'), out.get('distributorName')
        distributors = ([{'cid': cid, 'name': name, 'account': legacy_account}]
                        if cid and isinstance(name, str) and legacy_account else [])
    out['distributors'] = [dict(d) for d in distributors]
    return out
