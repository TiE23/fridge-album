"""Pure logic for the Fridge Album people file: normalization,
membership resolution, quota shares, unit assignment and validation.

No AWS imports and no I/O: the processor, the sync Lambda, the deploy
validator and the unit tests all share this module, and it can be
tested entirely on its own.

The file (server/households.json, gitignored) has two shapes:

v2 (current):
    {"groups": [{"name": "Maple Family", "households": [
        {"name": "Maple Street", "slots": 9,            # slots optional
         "wifi": {"ssid": "...", "password": "..."},
         "units": ["00:11:22:33:44:55"],
         "members": [{"email": "...", "name": "Sam",
                      "role": "user", "default": false}]}]}]}

v1 (still accepted): {"households": [...]} is one group named "Main".

Hierarchy: Group > Household > User. A group is a separate album with
its own photo pool; a household is one home inside it; a user (email)
can belong to households in several groups.
"""

DEFAULT_GROUP_NAME = "Main"
DEFAULT_TOTAL = 36


def _households(raw):
    if not isinstance(raw, list):
        return []
    return [h for h in raw if isinstance(h, dict) and h.get("name")]


def normalize(data):
    """File contents -> list of group dicts [{"name", "households"}].
    Returns [] for anything unusable."""
    if not isinstance(data, dict):
        return []
    if isinstance(data.get("groups"), list):
        groups = []
        for g in data["groups"]:
            if isinstance(g, dict) and g.get("name"):
                groups.append({"name": str(g["name"]),
                               "households": _households(g.get("households"))})
        return groups
    if isinstance(data.get("households"), list):
        return [{"name": DEFAULT_GROUP_NAME,
                 "households": _households(data["households"])}]
    return []


def group_names(groups):
    return [g["name"] for g in groups]


def find_group(groups, name):
    """Case-insensitive group lookup; returns the group dict or None."""
    if not name:
        return None
    want = str(name).strip().lower()
    for g in groups:
        if g["name"].lower() == want:
            return g
    return None


def memberships(groups, email):
    """Every membership of an email across all groups:
    [{"group", "household", "role", "name", "default"}]."""
    email = (email or "").strip().lower()
    out = []
    if not email:
        return out
    for g in groups:
        for h in g["households"]:
            for m in h.get("members") or []:
                if isinstance(m, dict) and (m.get("email") or "").strip().lower() == email:
                    out.append({"group": g["name"], "household": h["name"],
                                "role": (m.get("role") or "user").strip().lower(),
                                "name": m.get("name", ""),
                                "default": bool(m.get("default"))})
    return out


def explicit_slots(household):
    """The household's configured slots, or None for 'auto' (share the
    pool evenly). Non-integer values count as auto; validation flags
    them separately."""
    if "slots" not in household:
        return None
    s = household.get("slots")
    if isinstance(s, bool) or not isinstance(s, int):
        return None
    return s


def compute_shares(households, total=DEFAULT_TOTAL):
    """{household_name: slots} for one group.

    Explicit slots are kept (clamped to [0, total]). The remaining
    pool splits evenly among the auto households; the remainder goes
    one extra slot each to the first auto households in file order,
    so auto shares differ by at most one and the shares sum to the
    pool exactly. With no auto households, unclaimed pool is unused.
    """
    shares = {}
    autos = []
    used = 0
    for hh in households:
        s = explicit_slots(hh)
        if s is None:
            autos.append(hh["name"])
        else:
            s = max(0, min(s, total))
            shares[hh["name"]] = s
            used += s
    pool = max(0, total - used)
    if autos:
        base, rem = divmod(pool, len(autos))
        for i, name in enumerate(autos):
            shares[name] = base + (1 if i < rem else 0)
    return shares


def unit_assignment(groups):
    """{mac_lowercase: (group_name, household_name)} from units lists.
    Later duplicates win here; validation reports them as errors."""
    out = {}
    for g in groups:
        for h in g["households"]:
            for u in h.get("units") or []:
                out[str(u).strip().lower()] = (g["name"], h["name"])
    return out


def validate(data, total=DEFAULT_TOTAL):
    """(errors, warnings): human-readable strings. Errors mean the
    file would misbehave (deploy should stop); warnings mean it works
    but probably not as intended."""
    errors, warnings = [], []
    if not isinstance(data, dict):
        return ["the file is not a JSON object"], []
    groups = normalize(data)
    if not groups:
        return ["no groups are defined"], []
    seen_groups = set()
    unit_owner = {}
    for g in groups:
        gname = g["name"]
        if gname.lower() in seen_groups:
            errors.append(f"group name {gname!r} is used twice")
        seen_groups.add(gname.lower())
        households = g["households"]
        if not households:
            warnings.append(f"group {gname}: no households defined")
        seen_hh = set()
        seen_emails = {}
        explicit_sum = 0
        for h in households:
            hname = h["name"]
            where = f"{gname}/{hname}"
            if hname.lower() in seen_hh:
                errors.append(f"group {gname}: household name {hname!r} is used twice")
            seen_hh.add(hname.lower())
            if "slots" in h:
                s = h.get("slots")
                if isinstance(s, bool) or not isinstance(s, int):
                    warnings.append(f"{where}: slots {s!r} is not a whole number; treated as auto")
                else:
                    if s < 0:
                        warnings.append(f"{where}: slots {s} is negative; clamped to 0")
                    if s > total:
                        warnings.append(f"{where}: slots {s} exceeds the group pool of {total}; clamped to {total}")
                    explicit_sum += max(0, min(s, total))
            members = h.get("members") or []
            if not isinstance(members, list):
                errors.append(f"{where}: members must be a list")
                members = []
            if not isinstance(h.get("units") or [], list):
                errors.append(f"{where}: units must be a list of unit ids (MAC addresses)")
            if not members:
                warnings.append(f"{where}: no members yet")
            for m in members:
                if not isinstance(m, dict) or not (m.get("email") or "").strip():
                    errors.append(f"{where}: a member has no email address")
                    continue
                email = m["email"].strip().lower()
                role = (m.get("role") or "user").strip().lower()
                if role not in ("admin", "user"):
                    errors.append(f"{where}: {email} has role {role!r}; must be 'admin' or 'user'")
                if email in seen_emails:
                    errors.append(f"group {gname}: {email} is in both {seen_emails[email]} and {hname}; "
                                  "one person can only be in one household per group")
                seen_emails[email] = hname
            units = h.get("units") or []
            for u in units if isinstance(units, list) else []:
                mac = str(u).strip().lower()
                if mac in unit_owner:
                    errors.append(f"unit {u} is assigned to both {unit_owner[mac]} and {where}; "
                                  "a frame belongs to exactly one household")
                unit_owner[mac] = where
            wifi = h.get("wifi")
            if h.get("units") and not (isinstance(wifi, dict) and (wifi.get("ssid") or "").strip()):
                warnings.append(f"{where}: has units but no wifi.ssid; provisioning will have to ask")
        if explicit_sum > total:
            warnings.append(f"group {gname}: explicit quotas total {explicit_sum} of {total}; "
                            "auto households will get 0 slots")
    return errors, warnings
