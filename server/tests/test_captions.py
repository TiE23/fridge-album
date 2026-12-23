"""Body-line captions + command alias tests.

Captions: with several photos in one email, body lines caption the
photos positionally (line 1 -> photo 1, blank line skips, quote
blocks stop the scan). A single photo still takes its caption from
the subject. A body-line group selector is stripped first, so it
leaves photo 1 uncaptioned and the rest shift predictably.

Aliases: list/remove/delete/del -> ls/rm, undelete -> restore,
wipe -> clear, settings -> config, units -> devices.

Run from the server/ directory:  python3 tests/test_captions.py
"""
import io, json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_harness import FakeS3, FakeTable, FakeSES, load_processor

from email.message import EmailMessage
from PIL import Image

K = "alex@example.com"
_n = [0]


def make():
    s3f, tblf, sesf = FakeS3(), FakeTable(), FakeSES()
    return s3f, tblf, sesf, load_processor(s3f, tblf, sesf)


def raw_email(frm, subject, body="", photos=0):
    m = EmailMessage(); m["From"] = frm; m["To"] = "fridge@album.example.com"; m["Subject"] = subject
    m.set_content(body)
    for i in range(photos):
        im = Image.new("RGB", (600, 800), (40 + i * 30, 90, 70)); b = io.BytesIO(); im.save(b, "JPEG")
        m.add_attachment(b.getvalue(), maintype="image", subtype="jpeg", filename=f"p{i}.jpg")
    return m.as_bytes()


def run(mod, s3f, raw):
    _n[0] += 1
    key = f"inbox/c{_n[0]}"
    s3f.store[key] = raw
    mod.handler({"Records": [{"s3": {"object": {"key": key}}}]}, None)


def captions(tblf):
    items = [i for i in tblf.items.values() if int(i["id"]) != 0]
    return [i.get("caption", "") for i in sorted(items, key=lambda i: int(i["id"]))]


# ------------------------------------------------------------- captions
s3f, tblf, sesf, mod = make()
run(mod, s3f, raw_email(K, "", body="Beach day\n\nBoat ride", photos=3))
assert captions(tblf) == ["Beach day", "", "Boat ride"], captions(tblf)
print("1. positional body captions OK")

s3f, tblf, sesf, mod = make()
run(mod, s3f, raw_email(K, "", body="First\n> quoted history\nSecond", photos=3))
assert captions(tblf) == ["First", "", ""], captions(tblf)
print("2. quote block stops caption scan OK")

s3f, tblf, sesf, mod = make()
run(mod, s3f, raw_email(K, "Solo caption", body="Ignored line", photos=1))
assert captions(tblf) == ["Solo caption"], captions(tblf)
print("3. single photo still uses the subject OK")

HH = {"groups": [
    {"name": "Maple Family", "households": [{"name": "Minneapolis", "members": [
        {"email": K, "name": "Alex", "role": "admin", "default": True}]}]},
    {"name": "River Cousins", "households": [{"name": "Minneapolis", "members": [
        {"email": K, "name": "Alex", "role": "user"}]}]},
]}
s3f, tblf, sesf, mod = make()
s3f.store["config/households.json"] = json.dumps(HH).encode()
run(mod, s3f, raw_email(K, "", body="group River Cousins\nSunset\nLake", photos=3))
items = [i for i in tblf.items.values() if int(i["id"]) != 0]
assert all(i.get("group") == "River Cousins" for i in items), items
assert captions(tblf) == ["", "Sunset", "Lake"], captions(tblf)
print("4. selector line leaves photo 1 uncaptioned, rest shift OK")

# -------------------------------------------------------------- aliases
s3f, tblf, sesf, mod = make()
run(mod, s3f, raw_email(K, "one", photos=1))
run(mod, s3f, raw_email(K, "delete 1"))
assert tblf.items[1]["status"] == "removed"
run(mod, s3f, raw_email(K, "undelete 1"))
assert tblf.items[1]["status"] == "active"
print("5. delete / undelete aliases OK")

run(mod, s3f, raw_email(K, "list"))
assert b"Album" in sesf.sent[-1]
run(mod, s3f, raw_email(K, "settings"))
assert b"rotation_minutes" in sesf.sent[-1]
run(mod, s3f, raw_email(K, "units"))
assert b"unit" in sesf.sent[-1].lower()
print("6. list / settings / units aliases OK")

run(mod, s3f, raw_email(K, "two", photos=1))
run(mod, s3f, raw_email(K, "wipe"))
active = [i for i in tblf.items.values() if int(i["id"]) != 0 and i.get("status") == "active"]
assert not active, active
print("7. wipe alias OK")
print("ALL CAPTION/ALIAS TESTS PASS")
