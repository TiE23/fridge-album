// Fridge Album recovery: serial protocol, flows, messages, mock unit.
// One file, no dependencies, no build step. Loaded by index.html as a
// plain script (window.FridgeRecovery) and by the node tests via
// require(). Protocol reference: docs/RECOVERY.md.
(function (root) {
  "use strict";

  // ---------- parsing ----------

  // Turn one serial line into {type, ...}. Unknown lines are "log".
  function parseLine(raw) {
    var line = String(raw == null ? "" : raw).replace(/\r$/, "").trim();
    var m = /^(STATE|JOIN) (\{.*\})$/.exec(line);
    if (m) {
      try {
        var data = JSON.parse(m[2]);
        if (data && typeof data === "object") return { type: m[1].toLowerCase(), data: data, line: line };
      } catch (e) { /* fall through */ }
      return { type: "garbled", line: line };
    }
    if (line === "PROVISION_WINDOW") return { type: "window", line: line };
    if (line === "NEED_PROVISION") return { type: "need", line: line };
    if (line === "PROVISION_SAVED") return { type: "saved", line: line };
    if (line === "PROVISION_UNCHANGED") return { type: "unchanged", line: line };
    if (line === "PROVISION_CLOSED") return { type: "closed", line: line };
    var r = /^PROVISION_REJECTED ?(.*)$/.exec(line);
    if (r) return { type: "rejected", why: r[1] || "unknown", line: line };
    if (line === "WIFI_FAILED") return { type: "wifi_failed", line: line };
    if (/^WIFI_OK\b/.test(line)) return { type: "wifi_ok", line: line };
    if (line === "Fridge Album: wifi sync") return { type: "boot", line: line };
    return { type: "log", line: line };
  }

  // Splits a stream of text chunks into lines.
  function LineSplitter(onLine) {
    var buf = "";
    return function (chunk) {
      buf += chunk;
      var i;
      while ((i = buf.indexOf("\n")) >= 0) {
        var l = buf.slice(0, i).replace(/\r$/, "");
        buf = buf.slice(i + 1);
        onLine(l);
      }
    };
  }

  // ---------- payloads ----------

  function buildWifiPayload(ssid, pass) {
    return JSON.stringify({ op: "wifi", ssid: ssid, pass: pass || "" }) + "\n";
  }

  // Same shape and key order as tools/provision.py.
  function buildProvisionPayload(v) {
    return JSON.stringify({ ssid: v.ssid, pass: v.pass || "", api: v.api, token: v.token, album: v.album || "" }) + "\n";
  }

  // The firmware's JSON reader is a flat, single-line one; refuse
  // values it cannot carry instead of writing something mangled.
  function checkValue(v) { return typeof v === "string" && !/[\n\r]/.test(v); }

  // ---------- recovery links ----------

  // "#api=...&token=...&album=...&household=A&household=B"
  function parseRecoveryFragment(hash) {
    var out = { api: "", token: "", album: "", households: [] };
    var s = String(hash || "").replace(/^#/, "");
    if (!s) return out;
    s.split("&").forEach(function (pair) {
      if (!pair) return;
      var k = pair.split("=")[0];
      var v = pair.slice(k.length + 1);
      try { k = decodeURIComponent(k); v = decodeURIComponent(v.replace(/\+/g, " ")); } catch (e) { return; }
      if (k === "household") { if (v) out.households.push(v); }
      else if (k === "api" || k === "token" || k === "album") out[k] = v;
    });
    return out;
  }

  function makeRecoveryLink(base, v) {
    var parts = [];
    ["api", "token", "album"].forEach(function (k) { if (v[k]) parts.push(k + "=" + encodeURIComponent(v[k])); });
    (v.households || []).forEach(function (h) { parts.push("household=" + encodeURIComponent(h)); });
    return String(base).replace(/#.*$/, "") + "#" + parts.join("&");
  }

  // ---------- plain-language messages ----------

  var HINT_24 = "This frame can only use 2.4 GHz Wi-Fi. Many routers show two names, for example \"Smith-Home\" and \"Smith-Home-5G\". Pick the one without 5G.";

  var MESSAGES = {
    wrong_password: "The frame found your Wi-Fi network, but the password did not work. Check the password (capital letters count) and try again.",
    network_not_found: "The frame could not find a network with that name. Check the spelling, and make sure the frame is near the router.",
    unknown: "The frame could not join that network.",
    no_answer: "The frame is not answering. Press the small EN button on the frame once (or unplug its cable and plug it back in). This page will keep listening.",
    still_no_answer: "The frame still did not answer. Make sure the cable is plugged in all the way, then try again. Some cables only charge and cannot carry data; try a different one.",
    window_closed: "The frame stopped listening before the new settings arrived. Nothing was changed. Press the EN button once and try again.",
    not_provisioned: "This frame was never fully set up, so its Wi-Fi alone cannot be changed. Use \"Set up again\" instead. You need the setup link from whoever gave you the frame.",
    no_join_report: "The new settings were saved, but the frame never said whether it got online. Unplug it, plug it back in, and check this page again with \"See what's wrong\".",
    rejected: "The frame did not accept those settings. Nothing was changed.",
    bad_input: "Please type the Wi-Fi name. Names and passwords cannot contain line breaks.",
    missing_link: "Some setup values are missing. Open this page from the setup link you were sent."
  };

  function explainJoin(reason) {
    var base = MESSAGES[reason] || MESSAGES.unknown;
    return base + " " + HINT_24;
  }

  // ---------- session + flows ----------

  var DEFAULT_TIMEOUTS = { query: 2500, reset: 90000, ack: 4000, join: 90000 };

  // transport: { write(text) -> Promise|void }. Feed incoming lines
  // with session.feed(line). onStatus(code, text) narrates progress.
  function Session(transport, opts) {
    opts = opts || {};
    this.transport = transport;
    this.t = Object.assign({}, DEFAULT_TIMEOUTS, opts.timeouts || {});
    this.onStatus = opts.onStatus || function () {};
    this.lines = [];
    this.waiters = [];
  }

  Session.prototype.feed = function (raw) {
    var p = parseLine(raw);
    this.lines.push(p);
    var still = [];
    for (var i = 0; i < this.waiters.length; i++) {
      var w = this.waiters[i];
      if (!w.done && w.pred(p)) { w.done = true; clearTimeout(w.timer); w.resolve(p); }
      else if (!w.done) still.push(w);
    }
    this.waiters = still;
  };

  Session.prototype.mark = function () { return this.lines.length; };

  // Resolve with the first parsed line at index >= from matching pred,
  // or null after ms.
  Session.prototype.waitFor = function (pred, ms, from) {
    var self = this;
    from = from == null ? this.lines.length : from;
    for (var i = from; i < this.lines.length; i++) if (pred(this.lines[i])) return Promise.resolve(this.lines[i]);
    return new Promise(function (resolve) {
      var w = { pred: pred, resolve: resolve, done: false };
      w.timer = setTimeout(function () {
        if (!w.done) { w.done = true; self.waiters = self.waiters.filter(function (x) { return x !== w; }); resolve(null); }
      }, ms);
      self.waiters.push(w);
    });
  };

  Session.prototype.send = function (text) { return Promise.resolve(this.transport.write(text)); };

  function isType() {
    var types = Array.prototype.slice.call(arguments);
    return function (p) { return types.indexOf(p.type) >= 0; };
  }

  // Get the unit into a listening window and read its state. Never
  // waits silently: if the first ask goes unanswered it tells the
  // person to press EN, then listens for the unit to boot.
  // Is the unit inside a listening window as of line index `upto`
  // (exclusive)? Looks back for the most recent window boundary.
  Session.prototype.windowOpen = function (upto) {
    for (var i = Math.min(upto, this.lines.length) - 1; i >= 0; i--) {
      var t = this.lines[i].type;
      if (t === "window" || t === "need") return true;
      if (t === "closed" || t === "saved" || t === "unchanged" || t === "boot" || t === "join" || t === "wifi_failed" || t === "wifi_ok") return false;
    }
    return false;
  };

  Session.prototype.askState = async function () {
    var f = this.mark();
    await this.send("STATE?\n");
    return this.waitFor(isType("state"), this.t.query, f);
  };

  Session.prototype.ensureWindow = async function () {
    var from = this.mark();
    var st = await this.askState();
    if (st && this.windowOpen(this.lines.indexOf(st))) return { ok: true, state: st.data };
    // No answer, or only a boot-time STATE (sent before the window
    // opened). If a window opened meanwhile, ask again inside it.
    var win = await this.waitFor(isType("window", "need"), st ? this.t.query : 0, from);
    if (!win || !this.windowOpen(this.mark())) {
      this.onStatus("press_reset", MESSAGES.no_answer);
      win = await this.waitFor(isType("window", "need"), this.t.reset, this.mark());
      if (!win) return { ok: false, kind: "still_no_answer", message: MESSAGES.still_no_answer };
    }
    var st2 = await this.askState();
    if (!st2) return { ok: false, kind: "still_no_answer", message: MESSAGES.still_no_answer };
    this.onStatus("listening", "The frame is listening.");
    return { ok: true, state: st2.data };
  };

  // See what's wrong: read-only.
  Session.prototype.diagnose = async function () {
    var r = await this.ensureWindow();
    if (!r.ok) return r;
    return { ok: true, state: r.state, summary: describeState(r.state) };
  };

  function describeState(s) {
    var out = [];
    out.push("Frame ID: " + (s.unit || "unknown"));
    out.push("Software version: " + (s.fw || "unknown"));
    if (!s.provisioned) out.push("Set up: no. This frame needs to be set up (use \"Set up again\").");
    else out.push("Set up: yes");
    out.push("Wi-Fi network it uses: " + (s.ssid ? s.ssid : "none"));
    return out;
  }

  // Write a payload in an open window, then wait for the unit's own
  // join report. Success only on a confirmed join to `ssid`.
  Session.prototype.writeAndConfirm = async function (payload, ssid) {
    var from = this.mark();
    await this.send(payload);
    var ack = await this.waitFor(isType("saved", "unchanged", "rejected", "closed"), this.t.ack, from);
    if (!ack || ack.type === "closed") return { ok: false, kind: "window_closed", message: MESSAGES.window_closed };
    if (ack.type === "rejected") {
      var k = ack.why === "not_provisioned" ? "not_provisioned" : "rejected";
      return { ok: false, kind: k, message: MESSAGES[k] };
    }
    var unchanged = ack.type === "unchanged";
    this.onStatus("joining", unchanged ? "The frame already has these settings. Checking that it gets online..." :
      "Saved. The frame is restarting and joining the network. This can take up to a minute...");
    var join = await this.waitFor(isType("join"), this.t.join, this.lines.indexOf(ack) + 1);
    if (!join) return { ok: false, kind: "no_join_report", message: MESSAGES.no_join_report };
    var d = join.data;
    if (d.ok && d.ssid === ssid) {
      return { ok: true, unchanged: unchanged, ssid: ssid,
        message: unchanged ? "Nothing needed changing: the frame was already set to \"" + ssid + "\", and it is online." :
          "Done. The frame is online on \"" + ssid + "\"." };
    }
    if (d.ok) return { ok: false, kind: "unknown", message: explainJoin("unknown") };
    var reason = MESSAGES[d.reason] ? d.reason : "unknown";
    return { ok: false, kind: "join_failed", reason: reason, code: d.code, message: explainJoin(reason) };
  };

  Session.prototype.changeWifi = async function (ssid, pass) {
    if (!ssid || !checkValue(ssid) || !checkValue(pass || "")) return { ok: false, kind: "bad_input", message: MESSAGES.bad_input };
    var r = await this.ensureWindow();
    if (!r.ok) return r;
    if (!r.state.provisioned) return { ok: false, kind: "not_provisioned", message: MESSAGES.not_provisioned, state: r.state };
    var res = await this.writeAndConfirm(buildWifiPayload(ssid, pass), ssid);
    res.previousSsid = r.state.ssid;
    return res;
  };

  Session.prototype.provision = async function (v) {
    if (!v.ssid || !checkValue(v.ssid) || !checkValue(v.pass || "")) return { ok: false, kind: "bad_input", message: MESSAGES.bad_input };
    if (!v.api || !v.token || !checkValue(v.api) || !checkValue(v.token) || !checkValue(v.album || "")) return { ok: false, kind: "missing_link", message: MESSAGES.missing_link };
    var r = await this.ensureWindow();
    if (!r.ok) return r;
    var res = await this.writeAndConfirm(buildProvisionPayload(v), v.ssid);
    res.unit = r.state.unit;
    return res;
  };

  // ---------- mock unit (demo mode and tests) ----------

  // Implements the firmware's serial state machine from
  // src/wifi_main.cpp (as of the recovery additions). `scale` shrinks
  // every firmware delay (1 = real time).
  function MockUnit(o) {
    o = o || {};
    this.unit = o.unit || "02:00:00:00:00:01"; // locally administered example MAC
    this.fw = o.fw || "1.2.4";
    this.nvs = { ssid: o.ssid || "", pass: o.pass || "", api: o.api || "", token: o.token || "", album: o.album || "" };
    // {ssid: {pass, band: "2.4" | "5"}}
    this.networks = o.networks || {};
    this.scale = o.scale == null ? 1 : o.scale;
    this.resetOnOpen = !!o.resetOnOpen;
    this.out = function () {};
    this.mode = "off";
    this.timers = [];
    this.inbuf = "";
    this.written = [];
  }

  MockUnit.prototype.ms = function (n) { return Math.max(0, Math.round(n * this.scale)); };
  MockUnit.prototype.later = function (n, fn) { var t = setTimeout(fn, this.ms(n)); this.timers.push(t); return t; };
  MockUnit.prototype.clear = function () { this.timers.forEach(clearTimeout); this.timers = []; };
  MockUnit.prototype.emit = function (l) { this.out(l); };

  // Connect the page/test: lines from the unit go to onLine.
  MockUnit.prototype.open = function (onLine) {
    this.out = onLine;
    if (this.resetOnOpen || this.mode === "off") this.boot();
  };
  MockUnit.prototype.close = function () { this.clear(); this.out = function () {}; };
  MockUnit.prototype.reset = function () { this.boot(); };

  MockUnit.prototype.provisioned = function () { return !!(this.nvs.ssid && this.nvs.api); };
  MockUnit.prototype.stateLine = function () {
    return "STATE " + JSON.stringify({ unit: this.unit, fw: this.fw, provisioned: this.provisioned(), ssid: this.nvs.ssid });
  };

  MockUnit.prototype.boot = function () {
    var self = this;
    this.clear();
    this.mode = "booting";
    this.later(200, function () {
      self.emit("");
      self.emit("Fridge Album: wifi sync");
      self.emit(self.stateLine());
      if (!self.nvs.ssid) { self.emit("NEED_PROVISION"); self.openWindow(30000, "need"); }
      else self.openWindow(6000, "boot");
    });
  };

  MockUnit.prototype.openWindow = function (ms, ctx) {
    var self = this;
    this.mode = "window";
    this.windowCtx = ctx;
    this.emit("PROVISION_WINDOW");
    this.windowEnd = Date.now() + this.ms(ms);
    this.armWindowTimer();
  };

  MockUnit.prototype.armWindowTimer = function () {
    var self = this;
    if (this.windowTimer) clearTimeout(this.windowTimer);
    this.windowTimer = this.later(Math.max(0, this.windowEnd - Date.now()) / (this.scale || 1), function () { self.closeWindow(false); });
  };

  MockUnit.prototype.closeWindow = function (saved, unchanged) {
    var self = this;
    if (this.mode !== "window") return;
    if (this.windowTimer) clearTimeout(this.windowTimer);
    if (!saved && !unchanged) this.emit("PROVISION_CLOSED");
    var ctx = this.windowCtx;
    this.mode = "busy";
    if (ctx === "need") {
      if (saved) return this.later(50, function () { self.join(); });
      this.emit("NEED_PROVISION");
      return this.openWindow(30000, "need");
    }
    if (saved) { // boot and retry windows restart after a save
      this.emit(ctx === "boot" ? "Reprovisioned, restarting" : "");
      return this.later(300, function () { self.boot(); });
    }
    this.later(50, function () { self.join(); });
  };

  MockUnit.prototype.join = function () {
    var self = this;
    this.mode = "joining";
    this.emit("Joining " + this.nvs.ssid);
    this.later(3000, function () {
      var net = self.networks[self.nvs.ssid];
      var ssidJ = JSON.stringify(self.nvs.ssid);
      if (net && net.band !== "5" && net.pass === self.nvs.pass) {
        self.emit("WIFI_OK ip=192.0.2.10 rssi=-58");
        self.emit("JOIN {\"ok\":true,\"ssid\":" + ssidJ + ",\"rssi\":-58}");
        self.mode = "running";
        self.emit("Album is empty, nothing to show.");
        return;
      }
      var reason = net && net.band !== "5" ? ["wrong_password", 15] : ["network_not_found", 201];
      self.emit("WIFI_FAILED");
      self.emit("JOIN {\"ok\":false,\"ssid\":" + ssidJ + ",\"reason\":\"" + reason[0] + "\",\"code\":" + reason[1] + "}");
      self.emit("Retrying Wi-Fi in 60s (or send new provisioning now)");
      self.openWindow(60000, "retry");
    });
  };

  // Bytes from the page/test to the unit.
  MockUnit.prototype.write = function (text) {
    this.inbuf += text;
    var i;
    while ((i = this.inbuf.indexOf("\n")) >= 0) {
      var line = this.inbuf.slice(0, i).replace(/\r$/, "").trim();
      this.inbuf = this.inbuf.slice(i + 1);
      if (this.mode !== "window") continue; // firmware reads serial only inside a window
      this.written.push(line);
      this.handle(line);
    }
  };

  // Mirrors jsonValue() in the firmware closely enough for the flows:
  // string fields only, missing -> "".
  function fwJsonValue(obj, k) { return obj && typeof obj[k] === "string" ? obj[k] : ""; }

  MockUnit.prototype.handle = function (line) {
    if (line === "STATE?") {
      this.emit(this.stateLine());
      if (this.windowEnd - Date.now() < this.ms(30000)) { this.windowEnd = Date.now() + this.ms(30000); this.armWindowTimer(); }
      return;
    }
    if (line.charAt(0) !== "{") return;
    var obj;
    try { obj = JSON.parse(line); } catch (e) { obj = null; }
    var s = fwJsonValue(obj, "ssid");
    if (fwJsonValue(obj, "op") === "wifi" && s) {
      if (!this.nvs.api) return this.emit("PROVISION_REJECTED not_provisioned");
      if (s === this.nvs.ssid && fwJsonValue(obj, "pass") === this.nvs.pass) {
        this.emit("PROVISION_UNCHANGED");
        return this.closeWindow(false, true);
      }
      this.nvs.ssid = s; this.nvs.pass = fwJsonValue(obj, "pass");
      this.emit("PROVISION_SAVED");
      return this.closeWindow(true);
    }
    if (s) {
      var self = this;
      ["ssid", "pass", "api", "token", "album"].forEach(function (k) { self.nvs[k] = fwJsonValue(obj, k); });
      this.emit("PROVISION_SAVED");
      return this.closeWindow(true);
    }
    this.emit("PROVISION_REJECTED no_ssid");
  };

  // Wire a mock to a Session: returns the session.
  function connectMock(unit, opts) {
    var session = new Session({ write: function (t) { unit.write(t); } }, opts);
    unit.open(function (l) { session.feed(l); });
    return session;
  }

  var api = {
    parseLine: parseLine, LineSplitter: LineSplitter,
    buildWifiPayload: buildWifiPayload, buildProvisionPayload: buildProvisionPayload,
    parseRecoveryFragment: parseRecoveryFragment, makeRecoveryLink: makeRecoveryLink,
    MESSAGES: MESSAGES, HINT_24: HINT_24, explainJoin: explainJoin, describeState: describeState,
    Session: Session, DEFAULT_TIMEOUTS: DEFAULT_TIMEOUTS, MockUnit: MockUnit, connectMock: connectMock
  };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.FridgeRecovery = api;
})(this);
