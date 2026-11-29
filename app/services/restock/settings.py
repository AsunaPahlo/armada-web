"""Validation of the restock settings document sent by the AutoRestock plugin (camelCase JSON)."""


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
    return None
