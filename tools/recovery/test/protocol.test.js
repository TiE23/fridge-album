// Headless tests for tools/recovery/protocol.js against its MockUnit.
// Run: node --test tools/recovery/test/
// All values are fake examples.
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const R = require("../protocol.js");

const SCALE = 0.005; // 6 s window -> 30 ms, 3 s join -> 15 ms
const T = { query: 150, reset: 3000, ack: 300, join: 3000 };
const EX = { api: "https://example.invalid/api", token: "example-token-not-real", album: "fridge@example.invalid" };
const NETS = {
  "Example-Home": { pass: "example-pass-1", band: "2.4" },
  "Example-NewRouter": { pass: "example-pass-2", band: "2.4" },
  "Example-NewRouter-5G": { pass: "example-pass-2", band: "5" },
};

function healthy(extra) {
  return new R.MockUnit(Object.assign({ scale: SCALE, ssid: "Example-Home", pass: "example-pass-1", networks: NETS }, EX, extra || {}));
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
function session(unit, statuses) {
  return R.connectMock(unit, { timeouts: T, onStatus: (c) => statuses && statuses.push(c) });
}

test("parseLine: recovery lines", () => {
  assert.deepEqual(R.parseLine('STATE {"unit":"02:00:00:00:00:01","fw":"1.2.4","provisioned":true,"ssid":"A \\"b\\""}').data,
    { unit: "02:00:00:00:00:01", fw: "1.2.4", provisioned: true, ssid: 'A "b"' });
  assert.equal(R.parseLine('JOIN {"ok":false,"ssid":"x","reason":"wrong_password","code":15}\r').data.reason, "wrong_password");
  assert.equal(R.parseLine("STATE {not json").type, "log");
  assert.equal(R.parseLine("STATE {broken}").type, "garbled");
  assert.equal(R.parseLine("PROVISION_WINDOW").type, "window");
  assert.equal(R.parseLine("NEED_PROVISION").type, "need");
  assert.equal(R.parseLine("PROVISION_CLOSED").type, "closed");
  assert.equal(R.parseLine("PROVISION_UNCHANGED").type, "unchanged");
  assert.equal(R.parseLine("PROVISION_REJECTED not_provisioned").why, "not_provisioned");
  assert.equal(R.parseLine("WIFI_OK ip=192.0.2.1 rssi=-50").type, "wifi_ok");
  assert.equal(R.parseLine("Joining x").type, "log");
});

test("LineSplitter handles chunked input and CRLF", () => {
  const got = [];
  const feed = R.LineSplitter((l) => got.push(l));
  feed("PROV"); feed("ISION_WINDOW\r\nSTA"); feed('TE {}\n');
  assert.deepEqual(got, ["PROVISION_WINDOW", "STATE {}"]);
});

test("payloads: provision shape matches tools/provision.py key order", () => {
  assert.equal(R.buildProvisionPayload({ ssid: "s", pass: "p", api: "a", token: "t", album: "m" }),
    '{"ssid":"s","pass":"p","api":"a","token":"t","album":"m"}\n');
  assert.equal(R.buildWifiPayload("s", "p"), '{"op":"wifi","ssid":"s","pass":"p"}\n');
});

test("recovery link round trip; unknown keys ignored", () => {
  const link = R.makeRecoveryLink("https://example.invalid/fridge-album/recovery/#old", Object.assign({ households: ["Example Grandma", "A&B"] }, EX));
  assert.ok(link.startsWith("https://example.invalid/fridge-album/recovery/#api="));
  const v = R.parseRecoveryFragment(link.slice(link.indexOf("#")) + "&evil=1");
  assert.deepEqual(v, Object.assign({ households: ["Example Grandma", "A&B"] }, EX));
  assert.deepEqual(R.parseRecoveryFragment(""), { api: "", token: "", album: "", households: [] });
});

test("diagnose on a freshly booting unit (boot STATE arrives before the window)", async () => {
  const unit = healthy();
  const s = session(unit);
  const r = await s.diagnose();
  assert.equal(r.ok, true);
  assert.equal(r.state.ssid, "Example-Home");
  assert.equal(r.state.provisioned, true);
  assert.ok(r.summary.some((l) => l.includes("Example-Home")));
  unit.close();
});

test("connecting after the window closed: asks for EN, then succeeds after reset", async () => {
  const unit = healthy();
  unit.open(() => {});
  await sleep(200); // window long closed, unit running, serial ignored
  assert.equal(unit.mode, "running");
  const statuses = [];
  const s = R.connectMock(unit, { timeouts: T, onStatus: (c) => { statuses.push(c); if (c === "press_reset") setTimeout(() => unit.reset(), 20); } });
  const r = await s.diagnose();
  assert.equal(r.ok, true);
  assert.deepEqual(statuses.slice(0, 1), ["press_reset"]);
  unit.close();
});

test("connecting after the window closed, nobody presses EN: plain failure, no hang", async () => {
  const unit = healthy();
  unit.open(() => {});
  await sleep(200);
  const statuses = [];
  const s = R.connectMock(unit, { timeouts: Object.assign({}, T, { reset: 300 }), onStatus: (c) => statuses.push(c) });
  const r = await s.diagnose();
  assert.equal(r.ok, false);
  assert.equal(r.kind, "still_no_answer");
  assert.ok(statuses.includes("press_reset"));
  unit.close();
});

test("change Wi-Fi to a new network: confirmed join, deployment values kept", async () => {
  const unit = healthy();
  const r = await session(unit).changeWifi("Example-NewRouter", "example-pass-2");
  assert.equal(r.ok, true, JSON.stringify(r));
  assert.equal(r.unchanged, false);
  assert.equal(r.previousSsid, "Example-Home");
  assert.equal(unit.nvs.ssid, "Example-NewRouter");
  assert.equal(unit.nvs.api, EX.api);
  assert.equal(unit.nvs.token, EX.token);
  unit.close();
});

test("change Wi-Fi to the network it is already on: clean no-op success", async () => {
  const unit = healthy();
  const r = await session(unit).changeWifi("Example-Home", "example-pass-1");
  assert.equal(r.ok, true, JSON.stringify(r));
  assert.equal(r.unchanged, true);
  assert.match(r.message, /already/);
  unit.close();
});

test("wrong password vs network not found give different messages, both with the 2.4 GHz hint", async () => {
  const u1 = healthy();
  const bad = await session(u1).changeWifi("Example-NewRouter", "typo");
  u1.close();
  const u2 = healthy();
  const missing = await session(u2).changeWifi("Example-Nowhere", "x");
  u2.close();
  assert.equal(bad.ok, false); assert.equal(bad.reason, "wrong_password");
  assert.equal(missing.ok, false); assert.equal(missing.reason, "network_not_found");
  assert.notEqual(bad.message, missing.message);
  assert.ok(bad.message.includes("2.4 GHz") && missing.message.includes("2.4 GHz"));
  assert.match(bad.message, /password/);
});

test("5 GHz-only network looks like not found", async () => {
  const unit = healthy();
  const r = await session(unit).changeWifi("Example-NewRouter-5G", "example-pass-2");
  assert.equal(r.reason, "network_not_found");
  unit.close();
});

test("after a failed join the unit is listening again, and a retry can fix it", async () => {
  const unit = healthy();
  const s = session(unit);
  assert.equal((await s.changeWifi("Example-NewRouter", "typo")).ok, false);
  const r = await s.changeWifi("Example-NewRouter", "example-pass-2");
  assert.equal(r.ok, true, JSON.stringify(r));
  unit.close();
});

test("change Wi-Fi on a never-set-up unit points to Set up again", async () => {
  const unit = new R.MockUnit({ scale: SCALE, networks: NETS });
  const r = await session(unit).changeWifi("Example-Home", "example-pass-1");
  assert.equal(r.kind, "not_provisioned");
  assert.match(r.message, /Set up again/);
  unit.close();
});

test("set up again on a blank unit with link values: confirmed join", async () => {
  const unit = new R.MockUnit({ scale: SCALE, networks: NETS });
  const r = await session(unit).provision(Object.assign({ ssid: "Example-Home", pass: "example-pass-1" }, EX));
  assert.equal(r.ok, true, JSON.stringify(r));
  assert.deepEqual(unit.nvs, Object.assign({ ssid: "Example-Home", pass: "example-pass-1" }, EX));
  unit.close();
});

test("set up again without link values refuses before touching the unit", async () => {
  const unit = healthy();
  const r = await session(unit).provision({ ssid: "Example-Home", pass: "x", api: "", token: "" });
  assert.equal(r.kind, "missing_link");
  assert.deepEqual(unit.written, []);
  unit.close();
});

test("window closes between the check and the write: nothing changed, plain message", async () => {
  const unit = healthy();
  const orig = unit.handle.bind(unit);
  unit.handle = function (line) { orig(line); if (line === "STATE?") this.closeWindow(false); };
  const r = await session(unit).changeWifi("Example-NewRouter", "example-pass-2");
  assert.equal(r.kind, "window_closed");
  assert.equal(unit.nvs.ssid, "Example-Home");
  unit.close();
});

test("bad input is refused without serial traffic", async () => {
  const unit = healthy();
  const s = session(unit);
  assert.equal((await s.changeWifi("", "x")).kind, "bad_input");
  assert.equal((await s.changeWifi("a\nb", "x")).kind, "bad_input");
  assert.deepEqual(unit.written, []);
  unit.close();
});
