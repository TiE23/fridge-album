"""End-to-end tests for the email processor with fake AWS clients.

Run from the server/ directory:  python3 tests/test_processor.py
Covers: photo add (hash names + stored originals), one-step clear
(including the Re:-subject + quoted-body case), ID restart after
wipe, orientation flip re-render, and ownership rules for rm.
"""
import io, json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_harness import FakeS3, FakeTable, FakeSES, load_processor

s3f, tblf, sesf = FakeS3(), FakeTable(), FakeSES()
mod = load_processor(s3f, tblf, sesf)

from email.message import EmailMessage
from PIL import Image


def raw_email(frm, subject, body="", attach_jpeg=False, color=(200, 80, 60)):
    m = EmailMessage(); m["From"] = frm; m["To"] = "fridge@album.example.com"; m["Subject"] = subject
    m.set_content(body)
    if attach_jpeg:
        im = Image.new("RGB", (600, 800), color); b = io.BytesIO(); im.save(b, "JPEG")
        m.add_attachment(b.getvalue(), maintype="image", subtype="jpeg", filename="p.jpg")
    return m.as_bytes()


def run(raw, key):
    s3f.store[key] = raw
    mod.handler({"Records": [{"s3": {"object": {"key": key}}}]}, None)


# 1. photo add (portrait source photo)
run(raw_email("Alex <alex@example.com>", "Test image", attach_jpeg=True), "inbox/t1")
assert tblf.items[1]["status"] == "active", tblf.items
assert any(k.startswith("frames/1-") and k.endswith(".bin") for k in s3f.store), list(s3f.store)
assert any(k.startswith("originals/") for k in s3f.store)
man = json.loads(s3f.store["manifest.json"]); assert man["count"] == 1 and man["orientation"] == "landscape"
assert "config" in man and man["config"]["rotation_minutes"] == 30, "manifest must carry the config block"
print("1. photo add OK, frame key:", man["photos"][0]["key"])

# 2. The exact failing flow from the field: Re: subject + quoted body, 'Clear confirm'
run(raw_email("alex@example.com", "Re: Fridge Album: clear?",
              "Clear confirm\nOn Tue, Dec 22, 2026 at 11:41 AM <fridge@album.example.com> wrote:\n> This deletes ALL photos"), "inbox/t2")
assert tblf.items.get(1) is None, "photo should be wiped"
man = json.loads(s3f.store["manifest.json"]); assert man["count"] == 0
assert not any(k.startswith("frames/") for k in s3f.store)
print("2. quoted clear-confirm wipe OK (one-step)")

# 3. re-add, then non-admin tries rm of someone else's photo
run(raw_email("alex@example.com", "second", attach_jpeg=True), "inbox/t3")
assert tblf.items[1]["status"] == "active"
print("3. re-add after wipe OK, id restarted at 1:", tblf.items[1]["stem"])

# 4. orientation flip to portrait (admin)
run(raw_email("alex@example.com", "orientation portrait", ""), "inbox/t4")
man = json.loads(s3f.store["manifest.json"])
assert man["orientation"] == "portrait" and man["width"] == 300 and man["height"] == 400, man
print("4. orientation flip OK:", man["photos"][0]["key"])

# 5. non-owner rm denied, owner rm works
run(raw_email("mom@example.com", "add mine", attach_jpeg=True, color=(30, 160, 90)), "inbox/t5")
mine = [k for k, v in tblf.items.items() if k != 0 and v.get("uploader") == "mom@example.com"]
assert mine, tblf.items
run(raw_email("mom@example.com", "rm 1", ""), "inbox/t6")
assert tblf.items[1]["status"] == "active", "mom must not remove alex's photo"
run(raw_email("mom@example.com", f"rm {mine[0]}", ""), "inbox/t7")
assert tblf.items[mine[0]]["status"] == "removed"
print("5. ownership rules OK")
print("ALL END-TO-END TESTS PASS")
