"""
Quartermaster restock: where a distributor meets a character, and which distributor serves which alt.

The rule matches the plugin's MeetingRules (Quartermaster.Core/Planning/MeetingRules.cs). For a distributor at home
world D and a partner at home world P, with the owner's travel table ("region X can travel to these regions";
directed, a region always reaches itself) and meeting worlds per region:
  1. same region, or D's region reaches P's: they meet on P's home world;
  2. else P's region reaches D's: on D's home world;
  3. else the first region (NA, EU, OCE, JP) both reach that has a meeting world: on that world;
  4. else they can't meet (None).
The rank (1-3) says how easy the meeting is. A world whose region is unknown meets only on its own world.
"""
from app.services.restock.settings import REGIONS


def _region(world):
    from app.services.submarine_data import get_world_region
    region = get_world_region(world)
    return region if region in REGIONS else None


def _reaches(travel, a, b):
    return a == b or b in (travel.get(a) or [])


def meeting_rank(dist_world, partner_world, travel, meeting_worlds):
    """The meeting's rank (1, 2 or 3), or None when the two can't meet."""
    d, p = _region(dist_world), _region(partner_world)
    if d is None or p is None:
        return 1 if dist_world == partner_world else None
    if _reaches(travel, d, p):
        return 1
    if _reaches(travel, p, d):
        return 2
    for r in REGIONS:
        if _reaches(travel, d, r) and _reaches(travel, p, r) and (meeting_worlds or {}).get(r):
            return 3
    return None


def home_world(distributor):
    """A distributor entry's home world: the part of its "Name@World" name after the '@'."""
    return distributor['name'].rpartition('@')[2]


def assign_sections(distributors, homes, accounts, travel, meeting_worlds):
    """
    Splits the alts to serve between the distributors. `distributors` is the settings' list (in order); `homes` maps
    each alt's cid to its home world and `accounts` to its account. Each alt goes to the distributor with the easiest
    meeting (lowest rank); a tie goes to a distributor living in the alt's region, then to list order. A distributor
    never serves an alt on its own account (the two can't be logged in at once).
    Returns ([{'distributor': entry, 'cids': [cid, ...]}, ...] in list order without empty ones, [unreachable cids]).
    """
    chosen = {i: [] for i in range(len(distributors))}
    unreachable = []
    for cid in sorted(homes):
        world = homes[cid]
        region = _region(world)
        best = None
        for i, d in enumerate(distributors):
            if accounts.get(cid) == d['account']:
                continue
            rank = meeting_rank(home_world(d), world, travel, meeting_worlds)
            if rank is None:
                continue
            key = (rank, 0 if region is not None and _region(home_world(d)) == region else 1, i)
            if best is None or key < best:
                best = key
        if best is None:
            unreachable.append(cid)
        else:
            chosen[best[2]].append(cid)
    sections = [{'distributor': distributors[i], 'cids': cids} for i, cids in chosen.items() if cids]
    return sections, unreachable
