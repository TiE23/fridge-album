// Optional browser smoke test: drives index.html in headless Chrome
// (demo mode only, fake values, no serial) through every flow.
// Run: node tools/recovery/test/browser_smoke.mjs   (needs Google Chrome on macOS)
import { spawn } from "node:child_process";
import { writeFileSync, mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { fileURLToPath } from "node:url";
const page = process.argv[2] || fileURLToPath(new URL("../index.html", import.meta.url));
const shotDir = mkdtempSync(tmpdir() + "/fa-shots-");
const chrome = spawn("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
  ["--headless=new", "--remote-debugging-port=9333", "--user-data-dir=" + mkdtempSync(tmpdir() + "/fa-smoke-") + "", "--window-size=800,1400", "about:blank"], { stdio: "ignore" });
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
let ws;
for (let i = 0; i < 40; i++) { try { const l = await (await fetch("http://127.0.0.1:9333/json")).json(); const p = l.find(x => x.type === "page"); if (p) { ws = new WebSocket(p.webSocketDebuggerUrl); break; } } catch {} await sleep(250); }
await new Promise(r => ws.onopen = r);
let id = 0; const pend = {};
ws.onmessage = (m) => { const d = JSON.parse(m.data); if (d.id && pend[d.id]) { pend[d.id](d); delete pend[d.id]; } };
const cmd = (method, params = {}) => new Promise(r => { const i = ++id; pend[i] = r; ws.send(JSON.stringify({ id: i, method, params })); });
const ev = async (expr) => (await cmd("Runtime.evaluate", { expression: expr, awaitPromise: true, returnByValue: true })).result.result.value;
const shot = async (name) => { const r = await cmd("Page.captureScreenshot", { format: "png" }); writeFileSync(`${shotDir}/${name}.png`, Buffer.from(r.result.data, "base64")); };
const statusText = () => ev("document.getElementById('status').innerText");
const waitStatus = async (re, ms = 20000) => { const end = Date.now() + ms; let t; while (Date.now() < end) { t = await statusText(); if (re.test(t) && !(/Saved\. The frame|Sending|Asking|Setting up|Checking/.test(t))) return t; await sleep(200); } return "TIMEOUT: " + t; };
await cmd("Page.enable");
const out = {};
await cmd("Page.navigate", { url: "file://" + page + "#api=https%3A%2F%2Fexample.invalid%2Fapi&token=example-token-not-real&album=fridge%40example.invalid&household=Example%20Grandma" });
await sleep(1000);
out.hashCleared = await ev("location.hash === ''");
out.noSerialBanner = await ev("!document.getElementById('no-serial').hidden");
await shot("1-start");
await ev("document.getElementById('demo').click()");
await sleep(300);
await ev("document.querySelector('[data-flow=diagnose]').click()");
out.diagnose = await waitStatus(/Frame ID/);
await shot("2-diagnose");
await ev("document.querySelector('[data-flow=wifi]').click()");
await sleep(1500);
out.curSsid = await ev("document.getElementById('cur-ssid').innerText");
await ev("document.getElementById('wifi-ssid').value='Example-NewRouter';document.getElementById('wifi-pass').value='typo';document.getElementById('wifi-go').click()");
out.wrongPass = await waitStatus(/password|Done/);
await shot("3-wrongpass");
await ev("document.getElementById('wifi-ssid').value='Example-NewRouter';document.getElementById('wifi-pass').value='example-pass-2';document.getElementById('wifi-go').click()");
out.fixed = await waitStatus(/Done|could not|password/);
await shot("4-fixed");
await ev("document.querySelector('[data-flow=setup]').click()");
await sleep(300);
await ev("document.getElementById('setup-ssid').value='Example-Home';document.getElementById('setup-pass').value='example-pass-1';document.getElementById('setup-go').click()");
await sleep(3500); out.resetVisible = await ev("!document.getElementById('reset-help').hidden"); await ev("document.getElementById('soft-reset').click()");
out.setup = await waitStatus(/Last step|could not|password|still did not/, 40000);
await shot("5-setup");
console.log(JSON.stringify(out, null, 1));
console.log("screenshots in " + shotDir);
chrome.kill();
process.exit(0);
