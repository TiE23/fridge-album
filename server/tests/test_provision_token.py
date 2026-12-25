"""tools/provision.py per-device token helpers, with every external
call faked (no board, no AWS). Tokens here are fake test strings.

Run from the server/ directory:  python3 tests/test_provision_token.py
"""
import importlib.util, json, os, subprocess, sys, types

sys.modules.setdefault("serial", types.ModuleType("serial"))  # no pyserial needed for helpers
REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
spec = importlib.util.spec_from_file_location("provision", os.path.join(REPO, "tools", "provision.py"))
prov = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prov)

# Payload shape is fixed by the firmware: same keys, token in "token"
p = json.loads(prov.provisioning_payload("ssid", "pw", "https://api.example", "fake-tok", "a@x.example"))
assert sorted(p) == ["album", "api", "pass", "ssid", "token"] and p["token"] == "fake-tok", p
assert prov.provisioning_payload("s", "p", "a", "t", "b").endswith("\n")

# Fresh, opaque, URL-safe tokens
toks = {prov.new_device_token() for _ in range(50)}
assert len(toks) == 50 and all(len(t) >= 32 and t.replace("-", "").replace("_", "").isalnum() for t in toks)

# Record update keeps every other field
rec = prov.device_record_with_token({"device": "00:11:22:33:44:55", "overrides": {"overlay": False},
                                     "name": "kitchen", "token": "old"}, "00:11:22:33:44:55", "new")
assert rec == {"device": "00:11:22:33:44:55", "overrides": {"overlay": False}, "name": "kitchen", "token": "new"}
assert prov.device_record_with_token({}, "00:11:22:33:44:55", "t") == {"device": "00:11:22:33:44:55", "token": "t"}
print("1. payload shape, token generation, record merge OK")


class R:
    def __init__(self, rc=0, out=""):
        self.returncode, self.stdout, self.stderr = rc, out, ""


def fake_aws(store, fail_put=False, corrupt=False):
    def run(cmd, input=None, capture_output=True, text=True):
        src, dst = cmd[3], cmd[4]
        if dst == "-":  # read
            return R(0, store[src]) if src in store else R(1, "")
        if fail_put:
            return R(1)
        store[dst] = input if not corrupt else json.dumps({"token": "something-else"})
        return R(0)
    return run


uri = "s3://bkt/devices/00:11:22:33:44:55.json"
store = {uri: json.dumps({"device": "00:11:22:33:44:55", "fw": "1.2.4", "overrides": {"x": 1}})}
prov.subprocess.run = fake_aws(store)
prov.store_device_token("bkt", "00:11:22:33:44:55", "fake-tok-A")
got = json.loads(store[uri])
assert got["token"] == "fake-tok-A" and got["fw"] == "1.2.4" and got["overrides"] == {"x": 1}

store2 = {}
prov.subprocess.run = fake_aws(store2)
prov.store_device_token("bkt", "00:11:22:33:44:55", "fake-tok-B")
assert json.loads(store2[uri]) == {"device": "00:11:22:33:44:55", "token": "fake-tok-B"}
print("2. token stored on existing and new records, read back")

for kwargs, why in (({"fail_put": True}, "write failure"), ({"corrupt": True}, "read-back mismatch")):
    prov.subprocess.run = fake_aws({}, **kwargs)
    try:
        prov.store_device_token("bkt", "00:11:22:33:44:55", "fake-tok-C")
        raise AssertionError(f"{why} must abort")
    except SystemExit as e:
        assert "fake-tok-C" not in str(e), "never print the token"
prov.subprocess.run = fake_aws({uri: "not json"})
try:
    prov.store_device_token("bkt", "00:11:22:33:44:55", "t")
    raise AssertionError("non-JSON record must abort")
except SystemExit:
    pass
print("3. failures abort before anything is sent")
prov.subprocess.run = subprocess.run
print("ALL PROVISION TOKEN TESTS PASS")
