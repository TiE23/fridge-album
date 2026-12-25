"""Contact sheet (`ls` collage) tests: author labels, own-photo ring, legend.

Run from the server/ directory:  python3 tests/test_contact_sheet.py
Fixture thumbnails are built locally into the fake S3; nothing hits AWS.
"""
import io, json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_harness import FakeS3, FakeTable, FakeSES, load_processor
from PIL import Image

s3f, tblf, sesf = FakeS3(), FakeTable(), FakeSES()
mod = load_processor(s3f, tblf, sesf)

LONG = "Bartholomew Maximilian Fitzgerald-Montgomery the Third"
HH = {"groups": [{"name": "Maple Family", "households": [
    {"name": "Alpha", "members": [
        {"email": "alex@example.com", "name": "Alex", "role": "admin", "default": True},
        {"email": "kurt@example.com", "name": "Kurt", "role": "user"}]},
    {"name": "Beta", "members": [
        {"email": "long@example.com", "name": LONG, "role": "user"},
        {"email": "nobody@example.com", "name": "Nobody", "role": "user"}]}]}]}
s3f.store["config/households.json"] = json.dumps(HH).encode()

ok = 0
def check(n, cond, msg):
    global ok
    assert cond, f"{n}. FAIL {msg}"
    ok += 1
    print(f"{n}. {msg} OK")

def item(pid, uploader):
    it = {"id": pid, "status": "active", "hash": f"{pid:012x}", "group": "Maple Family"}
    if uploader is not None:
        it["uploader"] = uploader
    # Mid-grey fixture so neither the ring nor the label is the photo itself.
    b = io.BytesIO(); Image.new("RGB", (400, 300), (128, 128, 128)).save(b, "JPEG")
    s3f.store[mod.frame_key(it, "jpg")] = b.getvalue()
    return it

items = [item(1, "alex@example.com"), item(2, "kurt@example.com"),
         item(3, " ALEX@Example.com "), item(4, "long@example.com"),
         item(5, None), item(6, "")]

def render(requester, its=items, group="Maple Family"):
    raw = mod.make_collage(its, requester, group)
    return None if raw is None else Image.open(io.BytesIO(raw)).convert("RGB")

def badge_green(img, idx):
    """Count clearly-green pixels in thumbnail idx's number-badge area."""
    x0 = (idx % mod.SHEET_COLS) * mod.THUMB_W
    y0 = mod.LEGEND_H + (idx // mod.SHEET_COLS) * mod.THUMB_H
    n = 0
    for x in range(x0, x0 + 50):
        for y in range(y0, y0 + mod.LABEL_H):
            r, g, b = img.getpixel((x, y))
            if g > 120 and g - r > 60 and g - b > 40:
                n += 1
    return n

img = render("alex@example.com")  # admin requester: still only own photos
check(1, img is not None and img.size == (800, mod.LEGEND_H + 2 * 150),
      f"mixed album sheet is 800 x (legend {mod.LEGEND_H} + 2 rows)")
check(2, badge_green(img, 0) > 20, "own photo #1 badge has a green ring")
check(3, badge_green(img, 2) > 20, "uploader match ignores case and whitespace")
check(4, all(badge_green(img, i) == 0 for i in (1, 3, 4, 5)),
      "admin requester: other members' and unknown-uploader badges are not green")

img_k = render("kurt@example.com")
check(5, badge_green(img_k, 1) > 20 and badge_green(img_k, 0) == 0,
      "ring follows the requester, not the admin")

img_n = render("nobody@example.com")
check(6, img_n is not None and all(badge_green(img_n, i) == 0 for i in range(6)),
      "requester with no photos: sheet renders, nothing green")

# Long name truncates inside the thumbnail; label text never overflows.
d = mod.ImageDraw.Draw(Image.new("RGB", (10, 10)))
cut = mod._fit(d, LONG, mod._font(14), 120)
check(7, cut.endswith("...") and d.textlength(cut, font=mod._font(14)) <= 120,
      "long display name truncates cleanly with '...'")
th = img.crop((600, mod.LEGEND_H, 800, mod.LEGEND_H + 150))  # #4, long name
check(8, th.getpixel((100, 100))[0] in range(100, 160), "long-name thumbnail body intact")

check(9, render("alex@example.com", [items[4]], "") is not None,
      "missing uploader and no group: renders without crashing")
check(10, render("alex@example.com", []) is None, "empty album still returns None")

# Legend band: has the green sample and dark text on white.
band = img.crop((0, 0, 800, mod.LEGEND_H))
px = list(band.getdata())
check(11, any(g > 120 and g - r > 60 for r, g, b in px) and any(sum(p) < 150 for p in px),
      "legend band shows the green sample and text")

# ls end to end passes the sender through.
captured = {}
orig = mod.make_collage
mod.make_collage = lambda its, req="", grp="": captured.update(req=req, grp=grp) or orig(its, req, grp)
for it in items:
    tblf.items[it["id"]] = dict(it)
from email.message import EmailMessage
m = EmailMessage(); m["From"] = "Kurt <kurt@example.com>"; m["To"] = "f@album.example.com"; m["Subject"] = "ls"
m.set_content("")
s3f.store["inbox/cs1"] = m.as_bytes()
mod.handler({"Records": [{"s3": {"object": {"key": "inbox/cs1"}}}]}, None)
check(12, mod._norm_email(captured.get("req")) == "kurt@example.com",
      "ls threads the requester's email into make_collage")

print(f"\nALL {ok} CONTACT SHEET CHECKS PASSED")
