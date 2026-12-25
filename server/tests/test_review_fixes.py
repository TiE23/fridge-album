"""Tests pinning behavior fixed or previously unpinned in the
aey-review-fixes code review: the daily trash purge (including stored
originals), date validation, config registry invariants, households
file shape validation, quota edge cases, the command parser, and the
sync check-in's handling of malformed bodies.

Run from the server/ directory:  python3 tests/test_review_fixes.py
"""
import importlib.util, json, os, sys
from datetime import datetime, timedelta, timezone
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_harness import FakeS3, FakeTable, FakeSES, load_processor

import album_config as ac
from households_lib import compute_shares, validate

s3f, tblf, sesf = FakeS3(), FakeTable(), FakeSES()
mod = load_processor(s3f, tblf, sesf)


def iso(days_ago):
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat(timespec="seconds")


# 1. daily purge deletes trashed frames AND the stored original, only
#    past trash_days; photos inside the window keep everything.
def trashed(pid, days_ago, group=""):
    item = {"id": pid, "stem": f"{pid}-abc", "status": "removed", "group": group,
            "removed_at": iso(days_ago), "added_at": iso(days_ago + 1)}
    tblf.items[pid] = item
    for ext in ("bin", "jpg"):
        s3f.store[mod.trash_key(item, ext)] = b"x"
    s3f.store[mod.original_key(item)] = b"orig"
    return item

old = trashed(1, 30)
old_g = trashed(2, 30, group="Maple")
fresh = trashed(3, 1)
res = mod.daily_job()
assert res["purged"] == 2, res
for it in (old, old_g):
    assert mod.original_key(it) not in s3f.store, "purge must delete the original"
    assert mod.trash_key(it, "bin") not in s3f.store
    assert it["id"] not in tblf.items
assert mod.original_key(fresh) in s3f.store, "in-window originals must survive"
assert mod.trash_key(fresh, "bin") in s3f.store and 3 in tblf.items
# nearby case: a photo still in the window is restorable (needs its trash copy)
assert mod.restore_photo(3) is True
assert tblf.items[3]["status"] == "active"
print("1. daily purge removes originals past trash_days only OK")

# 2. date settings must be real calendar dates
assert ac.parse_value("guest_until", "2026-12-25") == ("2026-12-25", None)
assert ac.parse_value("guest_until", "2028-02-29")[1] is None      # leap day
for bad in ("2026-13-01", "2026-02-30", "2027-02-29", "2026-00-10", "12/25/2026"):
    v, err = ac.parse_value("guest_until", bad)
    assert v is None and err, bad
assert ac.parse_value("guest_until", "") == ("", None)               # reset/clear
print("2. date validation OK")

# 3. registry invariants: every default is valid for its own spec
for key, spec in ac.SPEC.items():
    d = spec["default"]
    if spec["type"] in ("int", "float"):
        assert spec.get("min", d) <= d <= spec.get("max", d), key
    if spec["type"] == "enum":
        assert d in spec["choices"], key
    raw = ac.format_value(key, d)
    v, err = ac.parse_value(key, raw)
    assert err is None and v == d, (key, raw, v, err)
assert ac.parse_value("rotation_minutes", "0")[1]                    # below min
assert ac.parse_value("rotation_minutes", "1") == (1, None)          # at min
assert ac.parse_value("rotation_minutes", "1440") == (1440, None)    # at max
assert ac.parse_value("active_end", "24:00") == ("24:00", None)
assert ac.parse_value("active_end", "24:01")[1]
assert ac.parse_value("active_start", "6:05") == ("06:05", None)
assert ac.parse_value("timezone", "america/los_angeles") == ("America/Los_Angeles", None)
assert ac.parse_value("nope", "1")[1]
# from_store coerces DynamoDB Decimals and ignores unknown keys
from decimal import Decimal
cfg = ac.from_store({"rotation_minutes": Decimal("45"), "saturation": Decimal("1.2"), "zzz": 1})
assert cfg["rotation_minutes"] == 45 and isinstance(cfg["rotation_minutes"], int)
assert cfg["saturation"] == 1.2 and "zzz" not in cfg
# merge_device only applies device-scoped keys
m = ac.merge_device(ac.defaults(), {"overlay": False, "album_size": 5})
assert m["overlay"] is False and m["album_size"] == 36
print("3. registry invariants OK")

# 4. households file shape: non-list units/members are errors, not
#    silently iterated character by character
errs, _ = validate({"groups": [{"name": "G", "households": [
    {"name": "A", "units": "aa:bb:cc:dd:ee:ff", "wifi": {"ssid": "x"},
     "members": [{"email": "a@example.com"}]}]}]})
assert any("units must be a list" in e for e in errs), errs
assert not any("assigned to both" in e for e in errs), errs
errs, _ = validate({"groups": [{"name": "G", "households": [
    {"name": "A", "members": "a@example.com"}]}]})
assert any("members must be a list" in e for e in errs), errs
# nearby case: a well-formed file is still clean
errs, warns = validate({"groups": [{"name": "G", "households": [
    {"name": "A", "units": ["aa:bb:cc:dd:ee:ff"], "wifi": {"ssid": "x"},
     "members": [{"email": "a@example.com", "role": "admin"}]}]}]})
assert errs == [] and warns == [], (errs, warns)
print("4. households shape validation OK")

# 5. quota edge cases
assert compute_shares([], 36) == {}
assert compute_shares([{"name": "A", "slots": 0}, {"name": "B"}], 36) == {"A": 0, "B": 36}
assert compute_shares([{"name": "A", "slots": 50}, {"name": "B"}], 36) == {"A": 36, "B": 0}
assert compute_shares([{"name": "A", "slots": -3}, {"name": "B"}], 36) == {"A": 0, "B": 36}
assert compute_shares([{"name": "A", "slots": True}, {"name": "B"}], 36) == {"A": 18, "B": 18}
assert compute_shares([{"name": "A"}, {"name": "B"}, {"name": "C"}], 1) == {"A": 1, "B": 0, "C": 0}
print("5. quota edge cases OK")

# 6. command parser
P = mod.parse_command
assert P("Re: Fwd: rm 3, 4", "") == ("rm", [3, 4], "3, 4")
assert P("RE: re: pin 2", "") == ("pin", [2], "2")
assert P("", "\n\ncaption 5 Beach day\n") == ("caption", [5], "Beach day")
assert P("hello", "> rm 1\n") == ("", [], "")               # quoted history ignored
assert P("hello", "On Mon, Bob wrote:\nrm 1") == ("", [], "")
assert P("hello", "nice pics\nls") == ("ls", [], "")         # prose skipped
assert P("Lisbon trip", "")[0] == ""                         # 'ls' needs a word boundary
assert P("delete 7", "")[:2] == ("rm", [7])
print("6. command parser OK")

# 7. sync check-in rejects non-object JSON instead of crashing
class _Res:
    def __init__(self, tbl): self._tbl = tbl
    def Table(self, name): return self._tbl

boto3 = sys.modules["boto3"]
boto3.client = lambda name: s3f
boto3.resource = lambda name: _Res(tblf)
os.environ["BUCKET"] = "b"; os.environ["TABLE"] = "t"; os.environ["DEVICE_TOKEN"] = "sekrit"
spec = importlib.util.spec_from_file_location(
    "sync", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src", "sync", "app.py"))
sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)
base = {"headers": {"x-device-token": "sekrit", "x-device-id": "aa:bb:cc:dd:ee:01"},
        "rawPath": "/checkin", "requestContext": {"http": {"method": "POST"}}}
for body in ("[]", "3", "\"x\"", "null"):
    resp = sync.handler(dict(base, body=body), None)
    assert resp["statusCode"] == 400, (body, resp)
assert "devices/aa:bb:cc:dd:ee:01.json" not in s3f.store
resp = sync.handler(dict(base, body=json.dumps({"fw": "1.2.4"})), None)   # nearby: valid still works
assert resp["statusCode"] == 200, resp
resp = sync.handler(dict(base, body=""), None)                            # empty body = {}
assert resp["statusCode"] == 200, resp
print("7. check-in body validation OK")

print("ALL REVIEW-FIX TESTS PASS")
