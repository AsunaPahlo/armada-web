"""Group the Gil tab's per-character gil by FC tag."""

UNTAGGED = {'tag_id': None, 'tag_name': 'Untagged', 'color': 'secondary'}


def compute_gil_by_tag(characters: list, cid_fc_map: dict, fc_tags_map: dict) -> list:
    """Sum current character gil per tag of the character's FC.

    Same rules as ``compute_gil_per_day_by_tag``: a character whose FC carries
    several tags counts in full in each of them, so buckets can overlap.
    Characters whose FC is unknown or untagged go to an 'Untagged' bucket,
    appended last and omitted when empty. Characters excluded from gil totals
    are skipped.

    Args:
        characters: the Gil API's character dicts (cid, gil_player, gil_retainer,
            total, delta, excluded).
        cid_fc_map: character id -> FC id.
        fc_tags_map: FC id -> list of tag dicts (id, name, color).

    Returns:
        Bucket dicts (tag_id, tag_name, color, gil_player, gil_retainer, total,
        delta, character_count) sorted by total desc, then name.
    """
    cid_fc = {str(cid): str(fc) for cid, fc in cid_fc_map.items()}
    buckets: dict = {}
    untagged = None

    def _new(tag_id, name, color):
        return {'tag_id': tag_id, 'tag_name': name, 'color': color,
                'gil_player': 0, 'gil_retainer': 0, 'total': 0, 'delta': 0,
                'character_count': 0}

    def _add(bucket, char):
        bucket['gil_player'] += char.get('gil_player', 0) or 0
        bucket['gil_retainer'] += char.get('gil_retainer', 0) or 0
        bucket['total'] += char.get('total', 0) or 0
        bucket['delta'] += char.get('delta', 0) or 0
        bucket['character_count'] += 1

    for char in characters:
        if char.get('excluded'):
            continue
        fc_id = cid_fc.get(str(char.get('cid')))
        tags = fc_tags_map.get(fc_id) if fc_id else None
        if not tags:
            if untagged is None:
                untagged = _new(UNTAGGED['tag_id'], UNTAGGED['tag_name'], UNTAGGED['color'])
            _add(untagged, char)
            continue
        for tag in tags:
            tid = tag.get('id')
            if tid not in buckets:
                buckets[tid] = _new(tid, tag.get('name', ''), tag.get('color', 'secondary'))
            _add(buckets[tid], char)

    result = sorted(buckets.values(), key=lambda b: (-b['total'], b['tag_name']))
    if untagged is not None:
        result.append(untagged)
    return result
