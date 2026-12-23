"""Group routing tests: Group > Household > User end to end.

Run from the server/ directory:  python3 tests/test_groups.py
Covers: default group routing, '<Group>:' subject selector, 'group
<name>' body selector, ambiguous senders, non-member selector,
per-group pools and storage prefixes, cross-group rm protection,
and group-scoped clear.
"""
import io, json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_harness import FakeS3, FakeTable, FakeSES, load_processor

s3f, tblf, sesf = FakeS3(), FakeTable(), FakeSES()
mod = load_processor(s3f, tblf, sesf)

from email.message import EmailMessage
from PIL import Image

HH = {"groups": [
    {"name": "Maple Family", "households": [
        {"name": "Alpha", "slots": 2, "members": [
            {"email": "ann@x.com", "name": "Ann", "role": "user", "default": True},
            {"email": "al@x.com", "name": "Al", "role": "user"}]},
        {"name": "Beta", "slots": 2, "members": [
            {"email": "bea@x.com", "name": "Bea", "role": "user"},
            {"email": "cid@x.com", "name": "Cid", "role": "user"}]}]},
    {"name": "River Cousins", "households": [
        {"name": "Home", "members": [
            {"email": "ann@x.com", "name": "Ann", "role": "user"},
            {"email": "cid@x.com", "name": "Cid", "role": "user"}]}]},
]}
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
    key = f"inbox/g{_n[0]}"
    s3f.store[key] = raw
    mod.handler({"Records": [{"s3": {"object": {"key": key}}}]}, None)


def add(frm, subject, color, body=""):
    run(raw_email(frm, subject, body=body, attach_jpeg=True, color=color))


def active(group=None):
    out = [v for k, v in tblf.items.items() if k != 0 and v.get("status") == "active"]
    if group is not None:
        out = [v for v in out if v.get("group") == group]
    return out


def last_reply():
    return sesf.sent[-1].decode("utf-8", "ignore")


# 1. default group: Ann is in both groups, Maple Family marked default
add("ann@x.com", "first", (10, 10, 10))
g = active("Maple Family")
assert len(g) == 1 and g[0]["household"] == "Alpha", g
assert any(k.startswith("groups/Maple Family/frames/") for k in s3f.store), list(s3f.store)
man = json.loads(s3f.store["groups/Maple Family/manifest.json"])
assert man["count"] == 1 and man["group"] == "Maple Family", man
print("1. default-group routing + per-group storage OK")

# 2. subject selector: Ann aims at River Cousins
add("ann@x.com", "River Cousins: second", (20, 20, 20))
inu = active("River Cousins")
assert len(inu) == 1 and inu[0]["household"] == "Home", inu
assert len(active("Maple Family")) == 1
man = json.loads(s3f.store["groups/River Cousins/manifest.json"])
assert man["count"] == 1
print("2. subject selector OK")

# 3. ambiguous sender: Cid is in both groups with no default
before = len(active())
add("cid@x.com", "third", (30, 30, 30))
assert len(active()) == before, "ambiguous add must not land anywhere"
assert "which group" in last_reply(), last_reply()
print("3. ambiguous sender asked, nothing added OK")

# 4. body selector resolves Cid to River Cousins
add("cid@x.com", "fourth", (40, 40, 40), body="group River Cousins\n")
inu = active("River Cousins")
assert len(inu) == 2, inu
print("4. body-line selector OK")

# 5. non-member selector: Bea (Maple Family only) aims at River Cousins
before = len(active())
add("bea@x.com", "River Cousins: fifth", (50, 50, 50))
assert len(active()) == before
assert "not a member" in last_reply(), last_reply()
print("5. non-member selector refused OK")

# 6. quota isolation: Alpha has 2 slots in Maple Family; overflow evicts
#    Alpha's oldest and leaves River Cousins alone
add("al@x.com", "sixth", (60, 60, 60))
add("ann@x.com", "seventh", (70, 70, 70))
maple_alpha = [v for v in active("Maple Family") if v["household"] == "Alpha"]
assert len(maple_alpha) == 2, maple_alpha
assert len(active("River Cousins")) == 2
print("6. per-group quota isolation OK")

# 7. cross-group rm is refused with a pointer; routed rm works
inu_id = active("River Cousins")[0]["id"]
run(raw_email("ann@x.com", f"rm {inu_id}"))
assert tblf.items[inu_id]["status"] == "active"
assert "River Cousins" in last_reply(), last_reply()
run(raw_email("ann@x.com", f"River Cousins: rm {inu_id}"))
assert tblf.items[inu_id]["status"] == "removed"
print("7. cross-group rm protection OK")

# 8. clear wipes only the routed group (env admin + selector)
run(raw_email("alex@example.com", "River Cousins: clear"))
assert active("River Cousins") == [], active("River Cousins")
assert len(active("Maple Family")) >= 2, active("Maple Family")
man = json.loads(s3f.store["groups/River Cousins/manifest.json"])
assert man["count"] == 0
print("8. group-scoped clear OK")

# 9. who names the routed group both ways
run(raw_email("ann@x.com", "who"))
assert "Group: Maple Family" in last_reply(), last_reply()
run(raw_email("ann@x.com", "River Cousins: who"))
assert "Group: River Cousins" in last_reply(), last_reply()
print("9. who routing OK")
print("ALL GROUP TESTS PASS")
