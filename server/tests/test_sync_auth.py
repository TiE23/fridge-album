"""Sync Lambda request gating: unit-id validation and device tokens.

Run from the server/ directory:  python3 tests/test_sync_auth.py
All tokens here are fake test strings.
"""
import importlib.util, json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_harness import FakeS3, FakeTable

s3f, tblf = FakeS3(), FakeTable()


class _Res:
    def Table(self, name):
        return tblf


class CountingS3(FakeS3):
    """Counts storage reads so tests can prove 'no storage access'."""
    def __init__(self):
        super().__init__()
        self.reads = 0

    def get_object(self, Bucket, Key):
        self.reads += 1
        return super().get_object(Bucket, Key)


s3f = CountingS3()
boto3 = sys.modules["boto3"]
boto3.client = lambda name: s3f
boto3.resource = lambda name: _Res()
SHARED = "fake-shared-token"
os.environ["BUCKET"] = "b"; os.environ["TABLE"] = "t"; os.environ["DEVICE_TOKEN"] = SHARED
spec = importlib.util.spec_from_file_location(
    "sync_auth", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src", "sync", "app.py"))
sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)

s3f.store["manifest.json"] = json.dumps({"version": 1, "photos": [{"id": 1, "key": "frames/1-x.bin"}],
                                         "config": {}, "firmware": {}}).encode()


def call(path, token=SHARED, dev=None, method="GET", body=None):
    h = {"x-device-token": token}
    if dev is not None:
        h["x-device-id"] = dev
    ev = {"headers": h, "rawPath": path, "requestContext": {"http": {"method": method}}}
    if body is not None:
        ev["body"] = json.dumps(body)
    return sync.handler(ev, None)


# ---------------------------------------------------------- unit-id format
MAC = "44:1d:64:8c:11:4c"
# Forms already relied on: lowercase MAC, the firmware's uppercase
# WiFi.macAddress(), surrounding whitespace, and no id at all.
for dev in (MAC, MAC.upper(), "  " + MAC.upper() + " ", "aa:bb:cc:dd:ee:ff"):
    assert call("/manifest", dev=dev)["statusCode"] == 200, dev
    assert call("/checkin", dev=dev, method="POST", body={"fw": "1.2.4"})["statusCode"] == 200, dev
assert f"devices/{MAC}.json" in s3f.store and not any(k != k.lower() for k in s3f.store if k.startswith("devices/"))
assert call("/manifest")["statusCode"] == 200, "missing id: shared manifest, as always"
assert call("/manifest", dev="")["statusCode"] == 200
assert call("/frame/1")["statusCode"] == 302
r = call("/checkin", method="POST", body={})
assert r["statusCode"] == 400 and r["body"] == "missing x-device-id", "missing-id checkin unchanged"
print("1. accepted id forms unchanged")

for bad in ("../manifest", "aa:bb:cc:dd:ee:ff/../../x", "aa:bb:cc:dd:ee", "aa-bb-cc-dd-ee-ff",
            "aa:bb:cc:dd:ee:fg", "aa:bb:cc:dd:ee:ff:00", "x" * 500, "groups/a", "aa:bb:cc:dd:ee:ff\x00"):
    before = s3f.reads
    for path, m in (("/manifest", "GET"), ("/frame/1", "GET"), ("/firmware/stable", "GET"), ("/checkin", "POST")):
        r = call(path, dev=bad, method=m, body={"fw": "x"} if m == "POST" else None)
        assert r["statusCode"] == 400, (bad, path, r)
    assert s3f.reads == before, f"malformed id {bad!r} must not touch storage"
assert not any("/" in k[len("devices/"):] or ".." in k for k in s3f.store if k.startswith("devices/"))
# Still 401 first when the token is wrong, whatever the id (unchanged)
assert call("/manifest", token="nope", dev="../x")["statusCode"] == 401
assert call("/manifest", token="nope", dev=MAC)["statusCode"] == 401
print("2. malformed ids get 400 before storage; bad token still 401")
print("ALL SYNC AUTH TESTS PASS")
