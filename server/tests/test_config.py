"""Config-system tests: registry commands, validation, and the
behaviors the settings control (cap, duplicates, approval), plus the
sync Lambda's per-device merge and check-in.

Run from the server/ directory:  python3 tests/test_config.py
"""
import io, json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_harness import FakeS3, FakeTable, FakeSES, load_processor

from email.message import EmailMessage
from PIL import Image

s3f, tblf, sesf = FakeS3(), FakeTable(), FakeSES()
mod = load_processor(s3f, tblf, sesf)
ADMIN = "alex@example.com"
MOM = "mom@example.com"


def raw_email(frm, subject, body="", attach_jpeg=False, color=(200, 80, 60)):
    m = EmailMessage(); m["From"] = frm; m["To"] = "fridge@album.example.com"; m["Subject"] = subject
    m.set_content(body)
    if attach_jpeg:
        im = Image.new("RGB", (600, 800), color); b = io.BytesIO(); im.save(b, "JPEG")
        m.add_attachment(b.getvalue(), maintype="image", subtype="jpeg", filename="p.jpg")
    return m.as_bytes()


_counter = [0]


def run(raw):
    _counter[0] += 1
    key = f"inbox/c{_counter[0]}"
    s3f.store[key] = raw
    before = len(sesf.sent)
    mod.handler({"Records": [{"s3": {"object": {"key": key}}}]}, None)
    return [bytes(x) for x in sesf.sent[before:]]


def replies_text(raws):
    return "\n".join(r.decode(errors="replace") for r in raws)


# 1. config set/get/reset as admin; validation; non-admin denied
out = replies_text(run(raw_email(ADMIN, "config set rotation_minutes 45")))
assert "rotation_minutes is now 45" in out, out
assert mod.get_config()["rotation_minutes"] == 45
assert mod.config_version() == 1
out = replies_text(run(raw_email(ADMIN, "config set rotation_minutes 99999")))
assert "at most" in out, out
out = replies_text(run(raw_email(ADMIN, "config set order banana")))
assert "must be one of" in out, out
out = replies_text(run(raw_email(MOM, "config set rotation_minutes 10")))
assert "Only admins" in out, out
assert mod.get_config()["rotation_minutes"] == 45
out = replies_text(run(raw_email(ADMIN, "config reset rotation_minutes")))
assert mod.get_config()["rotation_minutes"] == 30
print("1. config commands + validation OK")

# 2. album_size drives eviction
run(raw_email(ADMIN, "config set album_size 2"))
run(raw_email(ADMIN, "p1", attach_jpeg=True, color=(10, 20, 30)))
run(raw_email(ADMIN, "p2", attach_jpeg=True, color=(40, 50, 60)))
run(raw_email(ADMIN, "p3", attach_jpeg=True, color=(70, 80, 90)))
man = json.loads(s3f.store["manifest.json"])
assert man["count"] == 2, man["count"]
print("2. album_size eviction OK")
run(raw_email(ADMIN, "clear"))
run(raw_email(ADMIN, "config reset album_size"))

# 3. duplicates: default bump (one photo, refreshed), then reject
run(raw_email(ADMIN, "first", attach_jpeg=True, color=(11, 22, 33)))
out = replies_text(run(raw_email(ADMIN, "same again", attach_jpeg=True, color=(11, 22, 33))))
assert "already in the album" in out, out
man = json.loads(s3f.store["manifest.json"])
assert man["count"] == 1, man
run(raw_email(ADMIN, "config set duplicates reject"))
out = replies_text(run(raw_email(ADMIN, "same thrice", attach_jpeg=True, color=(11, 22, 33))))
man = json.loads(s3f.store["manifest.json"])
assert man["count"] == 1, man
run(raw_email(ADMIN, "config set duplicates allow"))
run(raw_email(ADMIN, "copy", attach_jpeg=True, color=(11, 22, 33)))
man = json.loads(s3f.store["manifest.json"])
assert man["count"] == 2, man
print("3. duplicates bump/reject/allow OK")
run(raw_email(ADMIN, "clear"))
run(raw_email(ADMIN, "config reset duplicates"))

# 4. first-sender approval flow
run(raw_email(ADMIN, "config set new_sender_approval on"))
run(raw_email(MOM, "mom's debut", attach_jpeg=True, color=(99, 88, 77)))
pend = [k for k, v in tblf.items.items() if k != 0 and v.get("status") == "pending"]
assert pend, tblf.items
man = json.loads(s3f.store["manifest.json"])
assert man["count"] == 0, "pending photo must not reach the manifest"
out = replies_text(run(raw_email(ADMIN, f"approve {pend[0]}")))
assert tblf.items[pend[0]]["status"] == "active"
man = json.loads(s3f.store["manifest.json"])
assert man["count"] == 1
print("4. approval flow OK")

# 5. caption_bar still yields a 30,000-byte frame; image change re-renders
run(raw_email(ADMIN, "config set caption_bar on"))
bin_keys = [k for k in s3f.store if k.startswith("frames/") and k.endswith(".bin")]
assert bin_keys and all(len(s3f.store[k]) == 30000 for k in bin_keys), bin_keys
print("5. caption_bar render OK (30000-byte frames)")
run(raw_email(ADMIN, "config reset caption_bar"))
run(raw_email(ADMIN, "config reset new_sender_approval"))

# 6. per-device override round trip through the processor's S3 records
run(raw_email(ADMIN, "config device aa:bb:cc:dd:ee:ff set overlay off"))
rec = mod.get_device("aa:bb:cc:dd:ee:ff")
assert rec["overrides"]["overlay"] is False, rec
out = replies_text(run(raw_email(ADMIN, "config device aa:bb:cc:dd:ee:ff set album_size 5")))
assert "album-wide" in out, out
print("6. device overrides OK")

# 7. sync Lambda: manifest merge + checkin + frame last_shown
import importlib.util


class _Res:
    def __init__(self, tbl):
        self._tbl = tbl

    def Table(self, name):
        return self._tbl


boto3 = sys.modules["boto3"]
boto3.client = lambda name: s3f
boto3.resource = lambda name: _Res(tblf)
os.environ["BUCKET"] = "b"; os.environ["TABLE"] = "t"; os.environ["DEVICE_TOKEN"] = "sekrit"
spec = importlib.util.spec_from_file_location(
    "sync", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src", "sync", "app.py"))
sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)

ev = {"headers": {"x-device-token": "sekrit", "x-device-id": "aa:bb:cc:dd:ee:ff"},
      "rawPath": "/manifest", "requestContext": {"http": {"method": "GET"}}}
resp = sync.handler(ev, None)
assert resp["statusCode"] == 200, resp
merged = json.loads(resp["body"])
assert merged["config"]["overlay"] is False, "device override must win in the manifest"
assert merged["config"]["rotation_minutes"] == 30
assert merged["device"]["id"] == "aa:bb:cc:dd:ee:ff"

ev2 = {"headers": {"x-device-token": "sekrit", "x-device-id": "aa:bb:cc:dd:ee:ff"},
       "rawPath": "/checkin", "requestContext": {"http": {"method": "POST"}},
       "body": json.dumps({"fw": "1.1.0", "config_version": 3, "current_photo": 1})}
resp = sync.handler(ev2, None)
assert resp["statusCode"] == 200, resp
rec = json.loads(s3f.store["devices/aa:bb:cc:dd:ee:ff.json"])
assert rec["fw"] == "1.1.0" and rec["overrides"]["overlay"] is False, "checkin must preserve overrides"
assert rec["last_seen"], rec
print("7. sync merge + checkin OK")
print("ALL CONFIG TESTS PASS")
