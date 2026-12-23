"""Households tests: people file, roles, per-household slots.

Run from the server/ directory:  python3 tests/test_households.py
Covers: sender resolution from the file, household slot quota with
household-scoped eviction, household management rights, file admins,
and the who listing.
"""
import io, json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_harness import FakeS3, FakeTable, FakeSES, load_processor

s3f, tblf, sesf = FakeS3(), FakeTable(), FakeSES()
mod = load_processor(s3f, tblf, sesf)

from email.message import EmailMessage
from PIL import Image

HH = {
    "households": [
        {"name": "Alpha", "slots": 2, "members": [
            {"email": "a1@example.com", "name": "Ann", "role": "user"},
            {"email": "a2@example.com", "name": "Al", "role": "user"}]},
        {"name": "Beta", "slots": 2, "members": [
            {"email": "b1@example.com", "name": "Bea", "role": "user"},
            {"email": "boss@example.com", "name": "Boss", "role": "admin"}]},
    ]
}
s3f.store["config/households.json"] = json.dumps(HH).encode()


def raw_email(frm, subject, body="", attach_jpeg=False, color=(200, 80, 60)):
    m = EmailMessage(); m["From"] = frm; m["To"] = "fridge@album.example.com"; m["Subject"] = subject
    m.set_content(body)
    if attach_jpeg:
        im = Image.new("RGB", (600, 800), color); b = io.BytesIO(); im.save(b, "JPEG")
        m.add_attachment(b.getvalue(), maintype="image", subtype="jpeg", filename="p.jpg")
    return m.as_bytes()


_n = [0]


def run(raw):
    _n[0] += 1
    key = f"inbox/h{_n[0]}"
    s3f.store[key] = raw
    mod.handler({"Records": [{"s3": {"object": {"key": key}}}]}, None)


def active():
    return [v for k, v in tblf.items.items() if k != 0 and v.get("status") == "active"]


def add(frm, color):
    run(raw_email(frm, "photo", attach_jpeg=True, color=color))


# 1. file senders are allowed even though they are not in the env lists
add("a1@example.com", (10, 20, 30))
add("b1@example.com", (40, 50, 60))
assert len(active()) == 2, active()
assert {i["household"] for i in active()} == {"Alpha", "Beta"}, active()
print("1. file senders allowed, household stamped OK")

# 2. slot quota: Alpha has 2 slots; a third Alpha photo evicts Alpha's
#    oldest, Beta untouched
add("a2@example.com", (70, 80, 90))
a_first = [i for i in active() if i["household"] == "Alpha"]
add("a1@example.com", (100, 110, 120))
alpha = [i for i in active() if i["household"] == "Alpha"]
beta = [i for i in active() if i["household"] == "Beta"]
assert len(alpha) == 2 and len(beta) == 1, (alpha, beta)
evicted = [v for v in tblf.items.values() if v.get("status") == "removed"]
assert len(evicted) == 1 and evicted[0]["household"] == "Alpha", evicted
print("2. per-household quota + scoped eviction OK")

# 3. rights: a household member can remove another member's photo from
#    the same household, but not another household's photo
alpha_id = alpha[0]["id"]
beta_id = beta[0]["id"]
run(raw_email("a1@example.com", f"rm {beta_id}"))
assert tblf.items[beta_id]["status"] == "active", "cross-household rm must fail"
run(raw_email("a1@example.com", f"rm {alpha_id}"))
assert tblf.items[alpha_id]["status"] == "removed", "same-household rm must work"
print("3. household management rights OK")

# 4. a file admin (not in env ADMINS) can remove any household's photo
run(raw_email("boss@example.com", f"rm {beta_id}"))
assert tblf.items[beta_id]["status"] == "removed"
print("4. file admin rights OK")

# 5. who lists households, roles and slot usage
sesf.sent.clear()
run(raw_email("a1@example.com", "who"))
body = sesf.sent[-1].decode("utf-8", "ignore")
assert "Alpha" in body and "Beta" in body and "slots used" in body, body
assert "boss@example.com" in body and "admin" in body, body
print("5. who listing OK")

# 6. unknown sender is still dropped when a households file exists
before = len(active())
run(raw_email("stranger@example.com", "photo", attach_jpeg=True, color=(1, 2, 3)))
assert len(active()) == before
print("6. unknown sender dropped OK")

# 7. display names: the manifest and the ls listing show the person's
#    name from the file, not their email address
add("b1@example.com", (150, 160, 170))
man = json.loads(s3f.store["groups/Main/manifest.json"])
bea = [p for p in man["photos"] if p["uploader"] == "b1@example.com"]
assert bea and bea[0]["uploader_name"] == "Bea", man["photos"]
sesf.sent.clear()
run(raw_email("a1@example.com", "ls"))
body = sesf.sent[-1].decode("utf-8", "ignore")
assert "- Bea" in body and "b1@example.com" not in body, body
print("7. display names in manifest + listing OK")
print("ALL HOUSEHOLD TESTS PASS")
