"""Time zone library + per-email quota tests.

- album_config carries a `timezone` enum (per-device), default "".
- Every zone the config offers exists in the firmware's POSIX rule
  table in src/wifi_main.cpp (the two lists must never drift).
- A per-device timezone override lands in the unit's device record.
- The per-email photo ceiling is NOT a quota: an admin emailing 8
  photos gets all 8 (regression, 2026-12-22: the old admin env cap
  of 3 silently ignored the rest). The household slot share is the
  only real quota.

Run from the server/ directory:  python3 tests/test_timezone.py
"""
import io, json, os, re, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from test_harness import FakeS3, FakeTable, FakeSES, load_processor

import album_config

# ---------------------------------------------------------- registry
spec = album_config.SPEC["timezone"]
assert spec["type"] == "enum" and spec["device"] is True and spec["default"] == ""
zones = [c for c in spec["choices"] if c]
assert "America/Los_Angeles" in zones and "America/Chicago" in zones and "UTC" in zones
for z in zones:
    v, err = album_config.parse_value("timezone", z)
    assert err is None and v == z, (z, v, err)
for bad in ("Europe/London", "GMT", "PST", "America/Seattle"):
    v, err = album_config.parse_value("timezone", bad)
    assert err is not None, f"{bad} should be rejected"
print("1. timezone registry OK:", len(zones), "zones")

# ------------------------------------------- firmware table matches
fw_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "..", "..", "src", "wifi_main.cpp")
fw = open(fw_path).read()
for z in zones:
    assert f'{{"{z}"' in fw, f"{z} missing from the firmware TZ table"
assert "M3.2.0,M11.1.0" in fw, "US DST rules missing from the firmware"
m = re.search(r'#define FW_VERSION "(\d+)\.(\d+)\.(\d+)"', fw)
assert m, "no FW_VERSION define in the firmware"
assert tuple(int(x) for x in m.groups()) >= (1, 2, 0), \
    "firmware predates the timezone library (needs >= 1.2.0)"
print("2. firmware TZ table covers every config zone OK")

# ------------------------------------------------- processor behavior
s3f, tblf, sesf = FakeS3(), FakeTable(), FakeSES()
mod = load_processor(s3f, tblf, sesf)
from email.message import EmailMessage
from PIL import Image


def raw_email(frm, subject, photos=0):
    m = EmailMessage(); m["From"] = frm; m["To"] = "fridge@album.example.com"; m["Subject"] = subject
    m.set_content("")
    for i in range(photos):
        im = Image.new("RGB", (600, 800), (30 + i * 20, 90, 70)); b = io.BytesIO(); im.save(b, "JPEG")
        m.add_attachment(b.getvalue(), maintype="image", subtype="jpeg", filename=f"p{i}.jpg")
    return m.as_bytes()


_n = [0]


def run(raw):
    _n[0] += 1
    key = f"inbox/t{_n[0]}"
    s3f.store[key] = raw
    mod.handler({"Records": [{"s3": {"object": {"key": key}}}]}, None)


K = "alex@example.com"
MAC = "00:11:22:33:44:55"

run(raw_email(K, f"config device {MAC} set timezone America/Los_Angeles"))
rec = json.loads(s3f.store[f"devices/{MAC}.json"])
assert rec["overrides"]["timezone"] == "America/Los_Angeles", rec
print("3. per-device timezone override OK")

run(raw_email(K, f"config device {MAC} set timezone Europe/London"))
rec = json.loads(s3f.store[f"devices/{MAC}.json"])
assert rec["overrides"]["timezone"] == "America/Los_Angeles", "invalid zone must not stick"
print("4. invalid zone rejected OK")

# ------------------------------------------------------- the quota fix
assert album_config.SPEC["photos_per_email"]["default"] == 200
run(raw_email(K, "eight at once", photos=8))
body = sesf.sent[-1].decode("utf-8", "ignore")
assert "were ignored" not in body, body[-400:]
assert tblf.items and sum(1 for i in tblf.items.values()
                          if int(i["id"]) != 0 and i.get("status") == "active") == 8
print("5. eight photos in one email all added OK")
print("ALL TIMEZONE/QUOTA TESTS PASS")
