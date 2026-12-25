"""tools/break_unit.py and tools/make_recovery_link.py, headless.
No unit, no serial port, fake values only.

Run from the repo root:  python3 tools/tests/test_break_unit.py
"""
import importlib.util, json, os, shutil, subprocess, sys, types

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, os.path.join(REPO, path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


bu = load("break_unit", "tools/break_unit.py")
link = load("make_recovery_link", "tools/make_recovery_link.py")
sys.modules.setdefault("serial", types.ModuleType("serial"))
prov = load("provision", "tools/provision.py")

V = {"ssid": "Example-Home", "pass": "example-pass-1", "api": "https://example.invalid/api",
     "token": "example-token-not-real", "album": "fridge@example.invalid"}

# 1. payload builders
p, ssid = bu.build("wrong-password", {}, "Example-Home")
assert json.loads(p) == {"op": "wifi", "ssid": "Example-Home", "pass": bu.BAD_PASS} and ssid == "Example-Home"
assert p.endswith("\n") and p.count("\n") == 1
p, ssid = bu.build("no-such-network", {})
assert json.loads(p)["ssid"] == bu.BAD_SSID and json.loads(p)["op"] == "wifi"
p, _ = bu.build("wrong-api", V)
assert json.loads(p) == dict(V, api=bu.BAD_API)
p, _ = bu.build("wrong-token", V)
assert json.loads(p) == dict(V, token=bu.BAD_TOKEN)
# full payload is byte-identical to provision.py's (shape fixed by firmware)
assert bu.full_payload("s", "p", "a", "t", "m") == prov.provisioning_payload("s", "p", "a", "t", "m")
for bad, vals, cur in (("wipe", V, ""), ("wrong-password", {}, ""), ("wrong-api", {"ssid": "x"}, ""), ("nope", V, "")):
    try:
        bu.build(bad, vals, cur)
        raise AssertionError(bad + " should refuse")
    except bu.UsageError:
        pass
# secrets masked in output
m = json.loads(bu.masked(bu.build("wrong-api", V)[0]))
assert m["pass"] == "***" and m["token"] == "***" and m["api"] == bu.BAD_API
assert json.loads(bu.masked(bu.build("wrong-token", V)[0]))["token"] == bu.BAD_TOKEN
print("1. payload builders, refusals, masking OK")

# 2. parser
assert bu.parse_line('STATE {"unit":"02:00:00:00:00:01","provisioned":true,"ssid":"x"}\r\n')["data"]["ssid"] == "x"
assert bu.parse_line('JOIN {"ok":false,"reason":"wrong_password","code":15}')["data"]["code"] == 15
assert bu.parse_line("STATE {oops}")["type"] == "garbled"
assert bu.parse_line("PROVISION_REJECTED not_provisioned")["why"] == "not_provisioned"
assert bu.parse_line("PROVISION_CLOSED")["type"] == "closed"
assert bu.parse_line("Joining x")["type"] == "log"
print("2. state/join line parser OK")


# 3. mock-mode flows against the fake unit
def run(breakage, unit=None, **kw):
    unit = unit or bu.FakeUnit()
    logs = []
    res = bu.Driver(unit, log=logs.append, **kw).run(breakage, dict(V))
    return res, unit, logs


res, u, logs = run("wrong-password")
assert res["ok"] and res["join"] == {"ok": False, "ssid": "Example-Home", "reason": "wrong_password", "code": 15}, res
assert u.nvs["pass"] == bu.BAD_PASS and u.nvs["api"] == V["api"] and u.nvs["token"] == V["token"]
assert u.written[0] == "STATE?" and json.loads(u.written[-1])["op"] == "wifi"
assert not any("example-pass-1" in l or "example-token-not-real" in l for l in logs), "secret in log"

res, u, _ = run("no-such-network")
assert res["join"]["reason"] == "network_not_found" and u.nvs["ssid"] == bu.BAD_SSID

res, u, logs = run("wrong-api")
assert res["join"]["ok"] and res["manifest_failed"] and u.nvs["api"] == bu.BAD_API
assert not any("example-token-not-real" in l for l in logs), "token in log"

res, u, _ = run("wrong-token")
assert res["join"]["ok"] and res["manifest_failed"] and u.nvs["token"] == bu.BAD_TOKEN

# unit already running (window closed): no answer, nobody presses EN -> clean failure, nothing written
res, u, logs = run("wrong-password", bu.FakeUnit(running=True), reset_wait=5)
assert not res["ok"] and u.written == [] and any("Press EN" in l for l in logs)


# unit already running, then someone presses EN: proceeds
class ResetsAfterAsk(bu.FakeUnit):
    def readline(self):
        line = super().readline()
        if not line and self.mode == "running" and self.clock >= 3:
            self.reset()
        return line


res, u, _ = run("no-such-network", ResetsAfterAsk(running=True))
assert res["ok"] and res["join"]["reason"] == "network_not_found", res
print("3. mock-mode flows (all four breakages, closed window, EN press) OK")

# 4. CLI (output captured): wipe refuses, real port needs confirmation, mock and dry-run work
import contextlib, io
_quiet = io.StringIO()
with contextlib.redirect_stdout(_quiet), contextlib.redirect_stderr(_quiet):
    assert bu.main(["wipe"]) == 3
    assert bu.main(["wrong-password", "--port", "/dev/null-not-a-port"]) == 2
    assert bu.main(["wrong-api", "--dry-run", "--ssid", "s", "--api", "https://example.invalid", "--token", "fake"]) == 0
    for b in ("wrong-password", "no-such-network", "wrong-api", "wrong-token"):
        assert bu.main([b, "--mock"]) == 0, b
assert "***" in _quiet.getvalue() and "fake\"" not in _quiet.getvalue()
print("4. CLI guards, dry run, mock mode OK")

# 5. recovery link format
L = link.recovery_link("https://example.invalid/r/#old", V["api"], V["token"], V["album"], ["Example Grandma", "A&B"])
assert L == ("https://example.invalid/r/#api=https%3A%2F%2Fexample.invalid%2Fapi&token=example-token-not-real"
             "&album=fridge%40example.invalid&household=Example%20Grandma&household=A%26B"), L
with contextlib.redirect_stderr(io.StringIO()):
    assert link.main(["--page", "https://example.invalid/r/"]) == 2
print("5. recovery link format OK")

# 6. parity with the page's protocol.js (skipped if node is missing)
node = shutil.which("node")
if node:
    js = ("const R=require(%r);const v=%s;process.stdout.write(JSON.stringify({"
          "w:R.buildWifiPayload('Example-Home','x'),f:R.buildProvisionPayload(v),"
          "l:R.parseRecoveryFragment(%r)}))") % (
        os.path.join(REPO, "tools", "recovery", "protocol.js"), json.dumps(V), L[L.index("#"):])
    out = json.loads(subprocess.run([node, "-e", js], capture_output=True, text=True, check=True).stdout)
    assert out["w"] == bu.wifi_payload("Example-Home", "x"), out["w"]
    # provision.py's json.dumps puts spaces after separators, JSON.stringify
    # does not; the firmware's jsonValue() skips to the value's quote, so
    # both parse the same. Compare values and key order, not bytes.
    py_full = bu.full_payload(V["ssid"], V["pass"], V["api"], V["token"], V["album"])
    assert json.loads(out["f"]) == json.loads(py_full) and list(json.loads(out["f"])) == list(json.loads(py_full))
    assert out["f"].endswith("\n") and out["f"].count("\n") == 1
    assert out["l"] == {"api": V["api"], "token": V["token"], "album": V["album"], "households": ["Example Grandma", "A&B"]}
    print("6. python/JS payload and link parity OK")
else:
    print("6. SKIPPED: node not installed (python/JS parity)")
print("ALL BREAK UNIT TESTS PASS")
