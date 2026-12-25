// Fridge Album recovery page: wires protocol.js to Web Serial (or the
// demo frame) and to the buttons. All protocol logic lives in
// protocol.js so the headless tests cover it.
(function () {
  "use strict";
  var R = window.FridgeRecovery;
  var $ = function (id) { return document.getElementById(id); };

  // Deployment values from the recovery link's #fragment (never sent
  // to any server). Removed from the address bar once read.
  var link = R.parseRecoveryFragment(location.hash);
  if (location.hash) history.replaceState(null, "", location.pathname + location.search);

  var session = null, port = null, reader = null, mock = null, busy = false, lastState = null;

  function log(text) { var l = $("log"); l.textContent += text + "\n"; l.scrollTop = l.scrollHeight; }

  function show(id, on) { $(id).hidden = !on; }

  function status(kind, html) {
    var s = $("status");
    s.hidden = false;
    s.className = "card status " + kind;
    s.innerHTML = html;
  }
  function esc(t) { return String(t).replace(/[&<>"]/g, function (c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]; }); }

  function onStatus(code, text) {
    if (code === "press_reset") { show("reset-help", true); status("busy", "<p>" + esc(text) + "</p>"); }
    else { show("reset-help", false); status("busy", "<p>" + esc(text) + "</p>"); }
  }

  function makeSession(write) {
    session = new R.Session({ write: write }, { onStatus: onStatus });
    var orig = session.feed.bind(session);
    session.feed = function (l) { log("frame: " + l); orig(l); };
  }

  // ---------- Web Serial ----------

  async function connectSerial() {
    try {
      port = await navigator.serial.requestPort();
      await port.open({ baudRate: 115200 });
    } catch (e) {
      status("bad", "<p>No frame was picked, or it could not be opened. Check the cable and press Connect again. If another program is using the frame, close it first.</p>");
      return false;
    }
    var writer = port.writable.getWriter();
    var enc = new TextEncoder();
    makeSession(function (t) { return writer.write(enc.encode(t)); });
    var split = R.LineSplitter(function (l) { session.feed(l); });
    (async function readLoop() {
      var dec = new TextDecoder();
      try {
        reader = port.readable.getReader();
        while (true) {
          var r = await reader.read();
          if (r.done) break;
          split(dec.decode(r.value, { stream: true }));
        }
      } catch (e) {
        status("bad", "<p>The frame was unplugged. Plug it back in and press Connect.</p>");
        show("actions", false); show("connect-card", true);
      }
    })();
    navigator.serial.addEventListener("disconnect", function () {
      status("bad", "<p>The frame was unplugged. Plug it back in and press Connect.</p>");
      show("actions", false); show("connect-card", true);
    });
    return true;
  }

  // Classic ESP32 dev-board reset over the USB serial chip's control
  // lines (what esptool does). Unverified on a real frame.
  async function softReset() {
    if (mock) { mock.reset(); return; }
    if (!port) return;
    try {
      await port.setSignals({ dataTerminalReady: false, requestToSend: true });
      await new Promise(function (r) { setTimeout(r, 120); });
      await port.setSignals({ dataTerminalReady: false, requestToSend: false });
    } catch (e) { log("restart from page not supported: " + e); }
  }

  // ---------- demo frame ----------

  var DEMO_NETS = {
    "Example-Home": { pass: "example-pass-1", band: "2.4" },
    "Example-NewRouter": { pass: "example-pass-2", band: "2.4" },
    "Example-NewRouter-5G": { pass: "example-pass-2", band: "5" }
  };
  var DEMO_LINK = { api: "https://example.invalid/api", token: "example-token-not-real", album: "fridge@example.invalid" };

  function startDemo() {
    show("demo-banner", true); show("no-serial", false);
    if (!link.api) { link = Object.assign({ households: ["Example household A", "Example household B"] }, DEMO_LINK); fillHouseholds(); }
    buildMock();
    $("demo-scenario").onchange = buildMock;
    afterConnect();
  }

  function buildMock() {
    if (mock) mock.close();
    var sc = $("demo-scenario").value;
    var o = { networks: DEMO_NETS, scale: 0.5 };
    if (sc !== "blank") Object.assign(o, DEMO_LINK, { ssid: "Example-Home", pass: "example-pass-1" });
    if (sc === "moved") o.networks = { "Example-NewRouter": DEMO_NETS["Example-NewRouter"], "Example-NewRouter-5G": DEMO_NETS["Example-NewRouter-5G"] };
    mock = new R.MockUnit(o);
    $("log").textContent = "";
    makeSession(function (t) { log(t.indexOf("{") === 0 ? "page: (sent settings, password hidden)" : "page: " + t.trim()); mock.write(t); });
    if (sc === "running") {
      // Let it finish starting up before the page "connects".
      mock.open(function () {});
      setTimeout(function () { mock.out = function (l) { session.feed(l); }; }, 6000);
      status("busy", "<p>The pretend frame is starting up on its own; give it a few seconds, then press a button.</p>");
    } else {
      mock.open(function (l) { session.feed(l); });
    }
  }

  // ---------- flows ----------

  function afterConnect() {
    show("connect-card", false); show("actions", true);
  }

  function hideForms() { show("wifi-form", false); show("setup-form", false); show("reset-help", false); }

  async function run(fn) {
    if (busy) return;
    busy = true;
    document.querySelectorAll("button").forEach(function (b) { b.disabled = true; });
    $("soft-reset").disabled = false;
    try { return await fn(); }
    finally {
      busy = false;
      document.querySelectorAll("button").forEach(function (b) { b.disabled = false; });
      show("reset-help", false);
    }
  }

  function remember(state) {
    lastState = state;
    $("unit-line").textContent = state && state.unit ? " - frame ID " + state.unit : "";
  }

  async function diagnose() {
    hideForms();
    status("busy", "<p>Asking the frame how it is...</p>");
    var r = await session.diagnose();
    if (!r.ok) return status("bad", "<p>" + esc(r.message) + "</p>");
    remember(r.state);
    var next = r.state.provisioned
      ? "<p>If the frame says \"No Wi-Fi\", press <strong>Change Wi-Fi</strong>.</p>"
      : "<p>Press <strong>Set up again</strong> to finish setting it up.</p>";
    status("ok", "<ul>" + r.summary.map(function (l) { return "<li>" + esc(l) + "</li>"; }).join("") + "</ul>" + next);
  }

  async function openWifi() {
    hideForms();
    show("wifi-form", true);
    $("cur-ssid").textContent = "(checking...)";
    var r = await session.diagnose();
    if (!r.ok) { status("bad", "<p>" + esc(r.message) + "</p>"); $("cur-ssid").textContent = "(could not read)"; return; }
    remember(r.state);
    if (!r.state.provisioned) {
      show("wifi-form", false);
      return status("bad", "<p>" + esc(R.MESSAGES.not_provisioned) + "</p>");
    }
    $("cur-ssid").textContent = r.state.ssid || "(none)";
    status("busy", "<p>Type the new Wi-Fi name and password, then press Save and connect.</p>");
  }

  async function saveWifi() {
    var ssid = $("wifi-ssid").value.trim(), pass = $("wifi-pass").value;
    status("busy", "<p>Sending the new Wi-Fi to the frame...</p>");
    var r = await session.changeWifi(ssid, pass);
    if (r.ok) { show("wifi-form", false); return status("ok", "<p>" + esc(r.message) + "</p>"); }
    status("bad", "<p>" + esc(r.message) + "</p>");
  }

  function fillHouseholds() {
    var sel = $("household");
    sel.innerHTML = "";
    (link.households || []).forEach(function (h) { var o = document.createElement("option"); o.textContent = h; sel.appendChild(o); });
    show("household-row", (link.households || []).length > 0);
  }

  function openSetup() {
    hideForms();
    show("setup-form", true);
    var haveLink = !!(link.api && link.token);
    show("setup-missing", !haveLink); show("setup-fields", haveLink);
    $("status").hidden = true;
  }

  async function saveSetup() {
    var v = { ssid: $("setup-ssid").value.trim(), pass: $("setup-pass").value, api: link.api, token: link.token, album: link.album };
    status("busy", "<p>Setting up the frame...</p>");
    var r = await session.provision(v);
    if (!r.ok) return status("bad", "<p>" + esc(r.message) + "</p>");
    show("setup-form", false);
    var hh = (link.households || []).length ? $("household").value : "";
    status("ok", "<p>" + esc(r.message) + "</p>" +
      "<p>Last step: tell whoever set this up that frame <strong>" + esc(r.unit || "") + "</strong>" +
      (hh ? " belongs to <strong>" + esc(hh) + "</strong>" : "") + ", so it shows the right photos.</p>");
  }

  // ---------- wiring ----------

  fillHouseholds();
  var hasSerial = "serial" in navigator;
  if (!hasSerial) { show("no-serial", true); $("connect").disabled = true; }
  $("connect").onclick = function () { run(async function () { if (await connectSerial()) { afterConnect(); await diagnose(); } }); };
  $("demo").onclick = $("demo-anyway").onclick = function () { startDemo(); };
  $("soft-reset").onclick = softReset;
  document.querySelector("[data-flow=diagnose]").onclick = function () { run(diagnose); };
  document.querySelector("[data-flow=wifi]").onclick = function () { run(openWifi); };
  document.querySelector("[data-flow=setup]").onclick = function () { openSetup(); };
  $("wifi-go").onclick = function () { run(saveWifi); };
  $("setup-go").onclick = function () { run(saveSetup); };
  $("wifi-show").onchange = function () { $("wifi-pass").type = this.checked ? "text" : "password"; };
  $("setup-show").onchange = function () { $("setup-pass").type = this.checked ? "text" : "password"; };
})();
