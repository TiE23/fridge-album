"""Monospace + width tests: EVERY reply carries an HTML part that
renders the body in a <pre> with an explicit monospace font (plain
text alone gets a proportional font in several phone mail apps), and
every body line is wrapped to at most 54 columns so a portrait phone
screen never adds a ragged second wrap.

Run from the server/ directory:  python3 tests/test_mono.py
"""
import io, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_harness import FakeS3, FakeTable, FakeSES, load_processor

s3f, tblf, sesf = FakeS3(), FakeTable(), FakeSES()
mod = load_processor(s3f, tblf, sesf)

from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from PIL import Image


def raw_email(frm, subject, attach=False):
    m = EmailMessage(); m["From"] = frm; m["To"] = "fridge@album.example.com"; m["Subject"] = subject
    m.set_content("")
    if attach:
        im = Image.new("RGB", (600, 800), (200, 80, 60)); b = io.BytesIO(); im.save(b, "JPEG")
        m.add_attachment(b.getvalue(), maintype="image", subtype="jpeg", filename="p.jpg")
    return m.as_bytes()


_n = [0]


def run(raw):
    _n[0] += 1
    key = f"inbox/m{_n[0]}"
    s3f.store[key] = raw
    mod.handler({"Records": [{"s3": {"object": {"key": key}}}]}, None)


def check(raw: bytes, needle: str):
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    plain = html = None
    for part in msg.walk():
        if part.get_content_type() == "text/plain" and plain is None:
            plain = part.get_content()
        if part.get_content_type() == "text/html" and html is None:
            html = part.get_content()
    assert plain is not None and needle in plain, f"plain part missing {needle!r}"
    assert html is not None, "every reply must carry an HTML part"
    assert "<pre" in html and "monospace" in html, "HTML part must be a monospace <pre>"
    assert needle in html, f"HTML part missing {needle!r}"
    long_lines = [l for l in plain.splitlines() if len(l) > 54]
    assert not long_lines, f"lines over 54 cols: {long_lines[:2]}"


K = "alex@example.com"

run(raw_email(K, "help"))
check(sesf.sent[-1], "ADDING PHOTOS")
print("help: mono + narrow OK")

run(raw_email(K, "who"))
check(sesf.sent[-1], "Allowed (no group)")
print("who: mono + narrow OK")

run(raw_email(K, "config"))
check(sesf.sent[-1], "rotation_minutes")
print("config: mono + narrow OK")

# House rule: EVERY email is monospaced, even a plain photo receipt
run(raw_email(K, "a photo", attach=True))
check(sesf.sent[-1], "Added")
print("photo receipt: mono too OK")

# ls: collage attachment AND the mono HTML part coexist
run(raw_email(K, "ls"))
assert b"image/jpeg" in sesf.sent[-1], "ls must keep its collage"
check(sesf.sent[-1], "Album:")
print("ls: mono + collage OK")
print("ALL MONO TESTS PASS")
