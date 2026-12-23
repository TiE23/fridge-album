"""Unit tests for households_lib: quota shares and validation.

Run from the server/ directory:  python3 tests/test_household_math.py
The share math is the contract: explicit quotas are
kept, the rest of the group's pool splits evenly, remainders go one
each to the first auto households in file order.
"""
import itertools, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from households_lib import (compute_shares, explicit_slots, memberships,
                            normalize, unit_assignment, validate)


def autos(n):
    return [{"name": f"H{i}"} for i in range(n)]


def shares_list(households, total=36):
    s = compute_shares(households, total)
    return [s[h["name"]] for h in households]


# --- even splits and remainders -------------------------------------
assert shares_list(autos(4)) == [9, 9, 9, 9]
assert shares_list(autos(5)) == [8, 7, 7, 7, 7]            # 36 / 5
assert shares_list(autos(10)) == [4, 4, 4, 4, 4, 4, 3, 3, 3, 3]  # 36 / 10
assert shares_list(autos(1)) == [36]
assert shares_list(autos(2)) == [18, 18]
assert shares_list(autos(3)) == [12, 12, 12]
assert shares_list(autos(6)) == [6, 6, 6, 6, 6, 6]
assert shares_list(autos(7)) == [6, 5, 5, 5, 5, 5, 5]
assert shares_list(autos(36)) == [1] * 36
assert shares_list(autos(37)) == [1] * 36 + [0]             # pool runs out
assert shares_list(autos(40)) == [1] * 36 + [0] * 4
print("even splits + remainders OK")

# --- properties over a sweep ----------------------------------------
for n in range(1, 41):
    got = shares_list(autos(n))
    assert sum(got) == 36, (n, got)
    assert max(got) - min(got) <= 1, (n, got)
    assert all(v >= 0 for v in got)
for total in (0, 1, 5, 36, 100):
    for n in range(1, 13):
        got = shares_list(autos(n), total)
        assert sum(got) == total, (total, n, got)
print("sum + fairness properties OK")

# --- explicit quotas --------------------------------------------------
def with_slots(*spec):
    out = []
    for i, s in enumerate(spec):
        hh = {"name": f"H{i}"}
        if s is not None:
            hh["slots"] = s
        out.append(hh)
    return out


assert shares_list(with_slots(12, None, None, None)) == [12, 8, 8, 8]
assert shares_list(with_slots(36)) == [36]
assert shares_list(with_slots(9, 9, 9, 9)) == [9, 9, 9, 9]
assert shares_list(with_slots(20, 20, None, None)) == [20, 20, 0, 0]   # over-subscribed
assert shares_list(with_slots(50, None)) == [36, 0]                      # clamped to pool
assert shares_list(with_slots(-5, None)) == [0, 36]                      # negative clamped
assert shares_list(with_slots(0, None)) == [0, 36]
assert shares_list(with_slots(10, 10)) == [10, 10]                       # no autos: rest unused
assert explicit_slots({"name": "x"}) is None
assert explicit_slots({"name": "x", "slots": "9"}) is None                # wrong type = auto
assert explicit_slots({"name": "x", "slots": True}) is None               # bool is not a quota
print("explicit quotas OK")

# --- adding / removing households rebalances --------------------------
five = autos(5)
assert shares_list(five) == [8, 7, 7, 7, 7]
four = five[:4]
assert shares_list(four) == [9, 9, 9, 9]          # remove one: back to 9s
six = five + [{"name": "H5"}]
assert shares_list(six) == [6, 6, 6, 6, 6, 6]    # add one: 6 each
print("add/remove rebalancing OK")

# --- normalize: v1 and v2 shapes --------------------------------------
v1 = {"households": [{"name": "A", "members": []}, {"name": "B"}]}
g = normalize(v1)
assert len(g) == 1 and g[0]["name"] == "Main" and len(g[0]["households"]) == 2
v2 = {"groups": [{"name": "Maple Family", "households": [{"name": "Maple Street"}]},
                 {"name": "River Cousins", "households": []}]}
g = normalize(v2)
assert [x["name"] for x in g] == ["Maple Family", "River Cousins"]
assert normalize(None) == [] and normalize({}) == [] and normalize({"groups": "x"}) == []
assert normalize({"groups": [{"households": []}]}) == []   # nameless group dropped
print("normalize OK")

# --- memberships across groups ----------------------------------------
data = {"groups": [
    {"name": "Maple Family", "households": [
        {"name": "Minneapolis", "members": [
            {"email": "alex@example.com", "name": "Alex", "role": "admin", "default": True},
            {"email": "mimi@example.com", "name": "Mimi", "role": "user"}]}]},
    {"name": "River Cousins", "households": [
        {"name": "Minneapolis", "members": [
            {"email": "alex@example.com", "name": "Alex", "role": "user"},
            {"email": "mimi@example.com", "name": "Mimi", "role": "user"}]}]},
]}
groups = normalize(data)
km = memberships(groups, "Alex@Example.com")
assert len(km) == 2 and km[0]["group"] == "Maple Family" and km[0]["default"] is True
assert km[1]["group"] == "River Cousins" and km[1]["role"] == "user"
assert memberships(groups, "nobody@example.com") == []
ua = unit_assignment(normalize(
    {"groups": [{"name": "G", "households": [{"name": "H", "units": ["AA:BB:CC:DD:EE:FF"]}]}]}))
assert ua == {"aa:bb:cc:dd:ee:ff": ("G", "H")}
print("memberships + units OK")

# --- validation ---------------------------------------------------------
def v(data):
    return validate(data)


errs, warns = v(data)
assert errs == [] and warns == [], (errs, warns)

errs, _ = v({"groups": [{"name": "G", "households": [
    {"name": "H", "members": [{"name": "NoEmail"}]}]}]})
assert any("no email" in e for e in errs), errs

errs, _ = v({"groups": [{"name": "G", "households": [
    {"name": "H", "members": [{"email": "a@x.com", "role": "boss"}]}]}]})
assert any("role" in e for e in errs), errs

errs, _ = v({"groups": [{"name": "G", "households": [
    {"name": "H1", "members": [{"email": "a@x.com"}]},
    {"name": "H2", "members": [{"email": "a@x.com"}]}]}]})
assert any("one household per group" in e for e in errs), errs

# same email in two different groups is legal
errs, _ = v({"groups": [
    {"name": "G1", "households": [{"name": "H", "members": [{"email": "a@x.com"}]}]},
    {"name": "G2", "households": [{"name": "H", "members": [{"email": "a@x.com"}]}]}]})
assert errs == [], errs

errs, _ = v({"groups": [{"name": "G", "households": [
    {"name": "H1", "units": ["AA:1"]}, {"name": "H2", "units": ["aa:1"]}]}]})
assert any("exactly one household" in e for e in errs), errs

errs, _ = v({"groups": [{"name": "G", "households": [
    {"name": "H", "members": []}, {"name": "h", "members": []}]}]})
assert any("used twice" in e for e in errs), errs

_, warns = v({"groups": [{"name": "G", "households": [
    {"name": "H1", "slots": 20, "members": [{"email": "a@x.com"}]},
    {"name": "H2", "slots": 20, "members": [{"email": "b@x.com"}]},
    {"name": "H3", "members": [{"email": "c@x.com"}]}]}]})
assert any("explicit quotas total 40" in w for w in warns), warns

_, warns = v({"groups": [{"name": "G", "households": [
    {"name": "H", "slots": -3, "members": [{"email": "a@x.com"}]}]}]})
assert any("negative" in w for w in warns), warns

_, warns = v({"groups": [{"name": "G", "households": [
    {"name": "H", "slots": 99, "members": [{"email": "a@x.com"}]}]}]})
assert any("exceeds the group pool" in w for w in warns), warns

_, warns = v({"groups": [{"name": "G", "households": [
    {"name": "H", "slots": "nine", "members": [{"email": "a@x.com"}]}]}]})
assert any("not a whole number" in w for w in warns), warns

_, warns = v({"groups": [{"name": "G", "households": [
    {"name": "H", "units": ["AA:1"], "members": [{"email": "a@x.com"}]}]}]})
assert any("no wifi.ssid" in w for w in warns), warns

errs, _ = v("not a dict")
assert errs and "not a JSON object" in errs[0]
errs, _ = v({})
assert errs and "no groups" in errs[0]
print("validation OK")
print("ALL HOUSEHOLD MATH TESTS PASS")
