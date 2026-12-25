"""SES Authentication-Results checks for allowlisted senders.

Run from the server/ directory:  python3 tests/test_sender_auth.py
Covers: aligned SPF+DKIM pass accepted; forwarded mail (SPF fails,
DKIM passes aligned) accepted; both failing refused (no photo, no
command, no reply); no Authentication-Results at all behaves exactly
as before; a forged non-SES header cannot vouch for a message; DKIM
passing for an unrelated domain is not alignment.
"""
import io, json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_harness import FakeS3, FakeTable, FakeSES, load_processor

s3f, tblf, sesf = FakeS3(), FakeTable(), FakeSES()
mod = load_processor(s3f, tblf, sesf)

from email.message import EmailMessage
from PIL import Image

PASS_BOTH = ("amazonses.com; spf=pass (spfCheck: domain of example.com designates 192.0.2.1 "
             "as permitted sender) client-ip=192.0.2.1; envelope-from=alex@example.com; "
             "helo=mail.example.com; dkim=pass header.i=@example.com; dmarc=pass header.from=example.com;")
FORWARDED = ("amazonses.com; spf=fail (spfCheck: domain of forwarder.example.net does not designate "
             "198.51.100.7 as permitted sender) client-ip=198.51.100.7; "
             "envelope-from=bounce@forwarder.example.net; helo=relay.example.net; "
             "dkim=pass header.i=@example.com; dmarc=pass header.from=example.com;")
FAIL_BOTH = ("amazonses.com; spf=fail (spfCheck: domain of example.com does not designate "
             "203.0.113.9 as permitted sender) client-ip=203.0.113.9; envelope-from=alex@example.com; "
             "helo=evil.example; dkim=none; dmarc=fail header.from=example.com;")
WRONG_DOMAIN_DKIM = ("amazonses.com; spf=pass client-ip=203.0.113.9; envelope-from=x@attacker.example; "
                     "helo=attacker.example; dkim=pass header.i=@attacker.example; "
                     "dmarc=fail header.from=example.com;")


def raw_email(frm, subject, auth=None, extra_auth=(), attach_jpeg=False, color=(200, 80, 60)):
    m = EmailMessage()
    if auth is not None:
        m["Authentication-Results"] = auth  # what SES prepends: first in the header block
    for a in extra_auth:
        m["Authentication-Results"] = a
    m["From"] = frm; m["To"] = "fridge@album.example.com"; m["Subject"] = subject
    m.set_content("")
    if attach_jpeg:
        im = Image.new("RGB", (600, 800), color); b = io.BytesIO(); im.save(b, "JPEG")
        m.add_attachment(b.getvalue(), maintype="image", subtype="jpeg", filename="p.jpg")
    return m.as_bytes()


def run(raw, key):
    s3f.store[key] = raw
    mod.handler({"Records": [{"s3": {"object": {"key": key}}}]}, None)


def active():
    return sorted(k for k, v in tblf.items.items() if k != 0 and v.get("status") == "active")


def sent():
    return len(getattr(sesf, "sent", []) or [])


# Unit-level verdicts
from email.parser import BytesParser
from email import policy
P = lambda raw: BytesParser(policy=policy.default).parsebytes(raw)
assert mod.sender_auth_verdict(P(raw_email("a@example.com", "x", PASS_BOTH)), "a@example.com") == "pass"
assert mod.sender_auth_verdict(P(raw_email("a@example.com", "x", FORWARDED)), "a@example.com") == "pass"
assert mod.sender_auth_verdict(P(raw_email("a@example.com", "x", FAIL_BOTH)), "a@example.com") == "fail"
assert mod.sender_auth_verdict(P(raw_email("a@example.com", "x")), "a@example.com") == "missing"
assert mod.sender_auth_verdict(P(raw_email("a@example.com", "x", WRONG_DOMAIN_DKIM)), "a@example.com") == "fail"
# subdomain signer aligns (relaxed), a forged non-SES header is ignored
sub = "amazonses.com; spf=none; dkim=pass header.d=mail.example.com;"
assert mod.sender_auth_verdict(P(raw_email("a@example.com", "x", sub)), "a@example.com") == "pass"
forged = "mx.attacker.example; dkim=pass header.i=@example.com; spf=pass smtp.mailfrom=example.com"
assert mod.sender_auth_verdict(P(raw_email("a@example.com", "x", forged)), "a@example.com") == "missing"
# SES's header first, attacker's "pass" further down: SES wins
assert mod.sender_auth_verdict(P(raw_email("a@example.com", "x", FAIL_BOTH,
                                           extra_auth=["amazonses.com; dkim=pass header.i=@example.com"])),
                               "a@example.com") == "fail"
print("0. verdict parsing OK")

# 1. both aligned: accepted (photo added)
run(raw_email("Alex <alex@example.com>", "hello", PASS_BOTH, attach_jpeg=True), "inbox/a1")
assert len(active()) == 1, tblf.items
print("1. SPF+DKIM pass accepted")

# 2. forwarded/resent: SPF fails, DKIM passes aligned -> still accepted
run(raw_email("alex@example.com", "fwd", FORWARDED, attach_jpeg=True, color=(10, 90, 200)), "inbox/a2")
assert len(active()) == 2, tblf.items
print("2. forwarded (SPF fail, DKIM aligned pass) accepted")

# 3. both fail: refused - no photo, no command effect, no reply (backscatter)
before_sent = sent()
run(raw_email("alex@example.com", "spoof", FAIL_BOTH, attach_jpeg=True, color=(250, 250, 0)), "inbox/a3")
assert len(active()) == 2, "spoofed photo must not be added"
run(raw_email("alex@example.com", "clear confirm", FAIL_BOTH), "inbox/a4")
assert len(active()) == 2, "spoofed clear must not run"
run(raw_email("alex@example.com", "rm 1", WRONG_DOMAIN_DKIM), "inbox/a5")
assert tblf.items[1]["status"] == "active", "DKIM for another domain is not alignment"
assert sent() == before_sent, "refused mail must not produce replies"
print("3. SPF+DKIM fail refused (no adds, no commands, no replies)")

# 4. no Authentication-Results at all: exactly today's behavior
run(raw_email("alex@example.com", "plain", attach_jpeg=True, color=(0, 200, 0)), "inbox/a6")
assert len(active()) == 3, tblf.items
run(raw_email("alex@example.com", "rm 3"), "inbox/a7")
assert tblf.items[3]["status"] == "removed"
print("4. missing header behaves as before")
print("ALL SENDER AUTH TESTS PASS")
