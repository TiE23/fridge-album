# Recovery tool for remote family units

How a family member far away gets a broken Fridge Album back online
without mailing it home, and how the owner proves those recovery
paths work. Requirements come from the owner's design note
(2026-12-25) and the "Recovery tool for remote family units" item in
TODO.md, including the hard requirement: the tool can move a unit to
a different Wi-Fi network, and only says "done" after the unit
confirms it joined.

## The serial protocol as found (firmware 1.2.4, commit 46f61a7)

Serial is 115200 baud, line-based. Everything below is what
`src/wifi_main.cpp` did before any recovery work.

Boot output, in order:

1. a blank line, then `Fridge Album: wifi sync`
2. not provisioned (stored SSID empty): the panel shows "Not set up
   yet", serial prints `NEED_PROVISION`, then loops forever:
   `PROVISION_WINDOW` (30 s listen), `NEED_PROVISION`, ...
3. provisioned: `PROVISION_WINDOW`, then a 6 second listen. If a
   payload is saved it prints `PROVISION_SAVED`, then
   `Reprovisioned, restarting`, and reboots.
4. `Joining <ssid>`, a row of dots (up to 60 x 0.5 s = 30 s), then
   `WIFI_OK ip=<ip> rssi=<n>` or `WIFI_FAILED`.
5. On `WIFI_FAILED` the unit enters a retry loop: panel shows "No
   Wi-Fi" with a reason, serial prints `Retrying Wi-Fi in 60s (or
   send new provisioning now)`, then `PROVISION_WINDOW` with a 60 s
   listen; a saved payload reboots, otherwise it retries the join.
6. On a join: manifest fetch (`MANIFEST_FAILED`, or `Manifest: ...`),
   frame fetch, `Album is empty, nothing to show.`, OTA health check,
   check-in, then the display engine loop.

The only accepted input is one JSON line inside a window:

    {"ssid":"...","pass":"...","api":"https://...","token":"...","album":"..."}

All five fields are written to NVS (namespace `fridge`) as given,
so a missing field is stored as empty. A line with an empty or
missing `ssid` is silently ignored. There is no acknowledgement other
than `PROVISION_SAVED`, no way to ask the unit anything, and no
serial input is read outside a window (the engine loop never reads
serial).

`tools/provision.py` waits for `PROVISION_WINDOW` or
`NEED_PROVISION`, writes the payload, and echoes board output until
`Done.`, `MANIFEST_FAILED`, `FRAME_FAILED`, `Album is empty` or
`Dev mode:`.

## Gaps the recovery flows need filled

| Need | Gap as found |
|---|---|
| Diagnose before touching anything | No identity/state output; unit id is only on the panel footer, the SSID only in `Joining <ssid>` after the window. |
| Show the current network before asking for a new one | Same: nothing machine-readable before the join. |
| Change Wi-Fi without knowing the token/endpoint | The only payload rewrites all five fields; writing just SSID+password would wipe api/token/album. |
| Confirm the join, with a reason | `WIFI_FAILED` carries no reason. The panel's reason text comes from `WiFi.status()`, which often reads plain "disconnected" for a wrong password. |
| A person has time to act | The provisioned boot window is 6 s. |
| Know the window has closed | The window ends silently. |
| Wipe provisioning (break-it tool) | Not possible: empty `ssid` is ignored. |

## Tool design

Delivery shape follows the design note: a static web page using Web
Serial (Chrome and Edge on Windows and Mac), served from this repo on
GitHub Pages, with plain-language buttons. No install, no Python.
Safari and Firefox have no Web Serial; the page detects that and
says to use Chrome or Edge.

Values: the person types only their Wi-Fi name and password and picks
their household. The owner generates a per-household recovery link
whose URL fragment (`#...`, never sent to any server) carries the
deployment values. See "Recovery links" below.

Ladder, gentlest first: See what's wrong (read-only), Change Wi-Fi,
Set up again (full provisioning). Reflash and full erase are phase 2
(esptool-js).

## Firmware additions (1.2.4, recovery reporting)

Small, all in the provisioning/serial area of `src/wifi_main.cpp`.
The OTA updater, health check and partition table are untouched.
`FW_VERSION` is unchanged (these ship with the next version bump).
Build-verified only; not yet run on a unit.

Output lines (one line each: a word, a space, flat JSON):

    STATE {"unit":"AA:BB:CC:DD:EE:FF","fw":"1.2.4","provisioned":true,"ssid":"Example-Home"}
    JOIN {"ok":true,"ssid":"Example-Home","rssi":-61}
    JOIN {"ok":false,"ssid":"Example-Home","reason":"wrong_password","code":15}

- `STATE` is printed at every boot right after `Fridge Album: wifi
  sync`, and on request. `unit` is the station MAC read from eFuse
  (same value as the panel footer). `provisioned` is true when both
  an SSID and an API endpoint are stored. It never carries the
  password, token, endpoint or album address.
- `JOIN` follows every join attempt, next to the existing `WIFI_OK`
  / `WIFI_FAILED` lines (kept). `reason` is one of
  `network_not_found` (driver reason 201 NO_AP_FOUND, or status
  NO_SSID_AVAIL), `wrong_password` (reasons 202 AUTH_FAIL, 15 4-way
  handshake timeout, 204 handshake timeout, 14 MIC failure, or status
  CONNECT_FAILED), else `unknown`. `code` is the raw driver reason (0
  if none was seen). The ESP32 driver reports a wrong WPA2 password
  as 15 or 202 depending on the router; both map to wrong_password.
  A 5 GHz-only network looks like `network_not_found` to the ESP32.
- Every window now ends with exactly one of `PROVISION_SAVED`,
  `PROVISION_UNCHANGED` or `PROVISION_CLOSED` (timed out). A rejected
  line prints `PROVISION_REJECTED <why>` and the window stays open.

Input lines accepted inside a window:

- the existing five-field payload: unchanged behavior.
- `STATE?`: prints `STATE`, and keeps the window open at least 30 s
  more, so a person at the page is not racing the 6 s boot window.
- `{"op":"wifi","ssid":"...","pass":"..."}`: change Wi-Fi only;
  api, token and album are kept. Rejected with `PROVISION_REJECTED
  not_provisioned` when the unit has no endpoint (use full setup).
  If SSID and password equal what is stored it prints
  `PROVISION_UNCHANGED` and the window closes without a restart; the
  unit then joins as usual and prints `JOIN`.
- a JSON line with no `ssid`: `PROVISION_REJECTED no_ssid` (was
  silently ignored).

Still not accepted: a wipe. Erasing provisioning over serial would
need a new command (for example `{"op":"wipe"}` calling
`prefs.clear()` then restart). It is deliberately not added: it is a
destructive command on family units and the page does not need it
(full setup overwrites everything). The break-it tool reports that it
cannot wipe; esptool `erase_region` of the NVS partition is the bench
route.

After `PROVISION_SAVED` the unit reboots (as before), prints
`STATE`, opens its 6 s window, then joins and prints `JOIN`. A tool
waits for that `JOIN`, about 40 s worst case.

Compatibility: `tools/provision.py` is unchanged. Its triggers
(`PROVISION_WINDOW`, `NEED_PROVISION`) and stop lines are still
printed as before; the new lines do not contain any of them. Manual
check for the owner on the next real provisioning run: provision.py
prints the extra `board: STATE ...` / `board: JOIN ...` lines and
otherwise behaves the same.

## The recovery page (`tools/recovery/`)

Static HTML/CSS/JS, no build step, no framework, no network calls:

- `protocol.js`: everything about the protocol: line parser
  (`STATE`, `JOIN`, window markers), payload builders (full setup in
  the exact shape and key order of `tools/provision.py`; Wi-Fi-only
  change), recovery-link parsing, the flows (`diagnose`,
  `changeWifi`, `provision`), the plain-language messages, and a
  `MockUnit` that implements the firmware's serial state machine.
  Loaded by the page as a plain script and by the node tests via
  `require`.
- `app.js`: wires protocol.js to Web Serial (115200 baud) or to the
  demo frame, and to the buttons.
- `index.html`, `style.css`.

What a person sees: Connect, then three buttons.

- See what's wrong: reads the `STATE` line and shows frame ID,
  software version, whether it is set up, and its Wi-Fi network.
- Change Wi-Fi: shows the current network, asks for the new name and
  password, sends `{"op":"wifi",...}`, then waits for the frame's own
  `JOIN` report. "Done" only on `JOIN ok` for that network. Failure
  messages differ for wrong password and network not found, and
  always include the 2.4 GHz hint. Same network and password:
  "Nothing needed changing ... it is online" (after the `JOIN`).
- Set up again: full settings. The API endpoint, token and album
  address come from the recovery link; the person picks their
  household (if the link names several) and types their Wi-Fi.
  Without link values the page says to open it from the setup link.
  The household is a label only: the firmware has no household
  setting (a unit's household is its MAC listed in
  `server/households.json`), so the success screen tells the person
  to pass the frame ID and household to whoever set it up.

Never hangs silently: every wait has a timeout. If the frame does not
answer (its listening window is over, or it is busy), the page says
to press EN or replug, offers "Try restarting it from here" (toggles
the USB chip's reset lines the way esptool does), keeps listening for
90 s, then gives a plain failure (cable hint included). If the window
closes between the check and the write, nothing is changed and the
page says so.

Browsers: if `navigator.serial` is missing (Safari, Firefox, phones),
the page says to use Google Chrome or Microsoft Edge on Windows or
Mac, and offers the demo.

Demo mode ("Try the demo") swaps Web Serial for `MockUnit` with
pretend frames (working, moved house, already running, never set
up) and pretend networks; it is labelled on screen.

Tests: `node --test tools/recovery/test/protocol.test.js` (headless,
node 18+). Optional: `node tools/recovery/test/browser_smoke.mjs`
drives the page in headless Chrome through every demo flow.

## Recovery links

`tools/make_recovery_link.py --page <published page URL> --api ...
--token ... --album ... --household "Name"` prints a link like

    https://example.github.io/fridge-album/tools/recovery/#api=https%3A%2F%2Fexample.invalid%2Fapi&token=EXAMPLE&album=fridge%40example.invalid&household=Grandma

The values ride in the `#fragment`, which browsers never send to a
server, so GitHub Pages never sees them; the page reads them and
removes them from the address bar. Under the threat model in
docs/SECURITY.md (family photos, convenience first) a link carrying
the token is acceptable; it is as sensitive as the token itself.
Prefer a per-device token so one leaked link is revocable alone. The
script takes values from flags or `FRIDGE_API` / `FRIDGE_TOKEN` /
`FRIDGE_ALBUM` and never reads the repo's secret files.

## The break-it tool (`tools/break_unit.py`)

For a sacrificial bench unit only. Value-level breakage over the
normal provisioning channel, no firmware risk:

| Breakage | What it sends | Unit should then report |
|---|---|---|
| `wrong-password` | `{"op":"wifi"}` with the current SSID (from `STATE`) and a wrong password | `JOIN ok=false reason=wrong_password`, "No Wi-Fi" screen |
| `no-such-network` | `{"op":"wifi"}` with SSID `fridge-break-test-no-such-network` | `JOIN ok=false reason=network_not_found` |
| `wrong-api` | full payload, API endpoint `https://break-test.invalid/api` | `JOIN ok=true`, then `MANIFEST_FAILED`, "Sync problem" screen |
| `wrong-token` | full payload, token `break-test-invalid-token` | `JOIN ok=true`, then `MANIFEST_FAILED` (HTTP 401) |
| `wipe` | nothing: refused, exit 3 | n/a (no wipe command; hook described above) |

The full-payload breakages rewrite every field, so the real values
for the other fields come from flags or `FRIDGE_WIFI_SSID`,
`FRIDGE_WIFI_PASSWORD`, `FRIDGE_API`, `FRIDGE_TOKEN`, `FRIDGE_ALBUM`;
the tool never reads the repo's secret files and masks the password
and token in everything it prints. A real port needs both `--port`
(no auto-detect, on purpose) and `--yes-this-is-a-sacrificial-unit`.
`--mock` runs against an in-process fake unit (same state machine as
the page's `MockUnit`); `--dry-run` prints the masked payload.
Undo with the recovery page or `tools/provision.py --no-flash`.

Python and the page build the same payloads (a parity test runs
protocol.js under node). One byte-level difference: Python's
`json.dumps` writes `", "` / `": "` separators and `JSON.stringify`
writes none; the firmware's `jsonValue()` skips to the value's quote,
so both parse the same.

Tests: `python3 tools/tests/test_break_unit.py` (payload builders,
parser, all four breakages and the closed-window case in mock mode,
CLI guards, recovery link format, Python/JS parity).

## Before the page can help a real frame

The page and break-it tool need the recovery additions on the unit.
A unit on firmware without them (including every unit deployed
before this branch) never answers `STATE?`, so the page tells the
person it is not answering. Roll-out order:

1. Bench-verify the firmware additions (matrix below).
2. Bump `FW_VERSION` and publish via OTA (docs/OTA.md) so deployed
   units get the additions while they are still online. A unit that
   is already offline can only get them over USB (phase 2 reflash, or
   the owner with provision.py).
3. Publish the page and send each household its recovery link.

Deferred: a legacy fallback in the page (if a window opens but
`STATE?` gets no answer, treat it as old firmware: full setup still
works with the old payload, confirmed by `WIFI_OK` / `WIFI_FAILED`
without a reason; Wi-Fi-only change cannot, since the old firmware
would wipe the endpoint and token).

## Publishing the page (self-hosters)

The page is plain files; any HTTPS static host works (Web Serial
needs HTTPS, or a local file / localhost for testing). With GitHub
Pages from your own fork of this repo:

1. Settings, Pages, "Deploy from a branch", branch `main`, folder
   `/ (root)`. Pages publishes the repo as is, so the page is at
   `https://<you>.github.io/<repo>/tools/recovery/`.
2. Pages on a private repo needs a paid GitHub plan; the page holds
   no secrets, so a public repo is fine (deployment values live only
   in recovery links).
3. Make links: `python3 tools/make_recovery_link.py --page <that URL>
   --api <ApiEndpoint stack output> --token <token> --album <album
   address> --household "<name>"`.
4. To try it with no frame, open the page and press "Try the demo".

No build step and no workflow file are needed. (This branch does not
enable Pages or deploy anything; the owner does that.)

## Bench test matrix

Breakage (rows) x recovery step (columns). `mock` = verified only
against the mock unit in headless tests; `bench` = awaiting a
sacrificial unit; `phase 2` = step not built yet; `-` = not
applicable. Nothing here has been run on hardware.

| Breakage / how induced | See what's wrong | Change Wi-Fi | Set up again | Reflash | Erase + reflash |
|---|---|---|---|---|---|
| Wrong Wi-Fi password (`break_unit wrong-password`) | mock; bench | mock (wrong_password msg, then fix); bench | mock; bench | phase 2 | phase 2 |
| SSID not found (`break_unit no-such-network`) | mock; bench | mock (network_not_found msg); bench | mock; bench | phase 2 | phase 2 |
| 5 GHz-only network chosen (real dual-band router) | - | mock (reads as not found + 2.4 GHz hint); bench (driver reason code) | bench | - | - |
| Same network re-entered (no-op) | - | mock (clean no-op success); bench | - | - | - |
| Wrong API endpoint (`break_unit wrong-api`) | bench (STATE cannot show it) | - (does not fix it) | mock; bench | phase 2 | phase 2 |
| Wrong device token (`break_unit wrong-token`) | bench | - | mock; bench | phase 2 | phase 2 |
| Provisioning wiped (esptool erase NVS; no serial wipe) | mock (shows "not set up"); bench | mock (refuses, points to Set up again); bench | mock; bench | phase 2 | phase 2 |
| Window closed / unit running when page connects | mock (EN prompt, then proceeds or plain failure); bench (EN, replug, page restart button) | mock; bench | mock; bench | - | - |
| Page opening the port resets or holds the board (DTR/RTS) | bench | bench | bench | - | - |
| Wedging config override (server-side device override) | bench | - | - | phase 2 | phase 2 |
| Garbage in inactive OTA slot (esptool write) | bench | - | - | phase 2 | phase 2 |
| Forced unproven boot / rollback (pairs with OTA rollback test) | bench | - | - | phase 2 | phase 2 |
| Interrupted OTA / boot loop | bench | - | - | phase 2 | phase 2 |
| Dead hardware | out of scope | - | - | - | - |

Firmware rows also needing bench proof, independent of the page:
`STATE` at boot shows the right MAC before Wi-Fi starts; `STATE?`
extends the window; `JOIN` reason codes on real routers (WPA2 and
WPA3, wrong password reported as 15 vs 202); `PROVISION_UNCHANGED`
skips the restart; provision.py still behaves the same.

## Phase 2

- esptool-js reflash in the page ("Reinstall", "Start over"):
  vendor esptool-js (one file, no build step if the prebuilt bundle
  is used), add a flash flow with progress, chip check, and
  re-provision after. About 2-3 days including mock-level tests;
  real confidence needs bench sessions, since flashing cannot be
  mocked meaningfully.
- Hosting firmware binaries for it: the page needs bootloader,
  partition table, boot_app0 and app images over HTTPS with CORS.
  The album bucket is private on purpose, so either commit release
  binaries to the Pages site (simple, public firmware is fine under
  the threat model) or a GitHub Release (needs a CORS-friendly
  path). About 1 day, plus a publish step in tools/publish_firmware.py.
- GitHub Pages deployment: enabling Pages on the owner's repo and a
  real end-to-end check of the published URL. Under an hour, plus a
  bench session.
- Legacy-firmware fallback in the page (see above): about half a day.
- Serial wipe command (`{"op":"wipe"}`) only if the bench shows it is
  needed; destructive, so deliberately left out.
