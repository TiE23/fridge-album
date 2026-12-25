# Recovery tool, first build (AGB session, 2026-12-25)

Branch `agb-recovery-tool`, from `main` at 46f61a7. Not pushed, not
merged, nothing deployed. No serial contact, flashing or provisioning
of any real device: there was no test unit, and every serial
interaction in this session was against mocks.

## Scope

Built: recon and design doc (docs/RECOVERY.md); minimal firmware
serial reporting (build-verified only, not flashed); the recovery
page (tools/recovery/) with demo mode; the break-it tool
(tools/break_unit.py) with mock mode; a recovery-link generator;
headless tests; bench test matrix; phase-2 list.

Not built: reflash/erase (esptool-js), firmware hosting, Pages
deployment, slot-corruption breakage. See "Deferred".

## Recon: the protocol as found

Full detail in docs/RECOVERY.md. In short, firmware 1.2.4 at 115200
baud:

- Boot prints `Fridge Album: wifi sync`. Unprovisioned: panel "Not
  set up yet", `NEED_PROVISION`, then `PROVISION_WINDOW` in 30 s
  windows forever. Provisioned: one 6 s `PROVISION_WINDOW`; a saved
  payload prints `PROVISION_SAVED` and reboots.
- Join: `Joining <ssid>`, dots, then `WIFI_OK ip=.. rssi=..` or
  `WIFI_FAILED` (no reason). On failure: 60 s windows between retries.
- Only input: one five-field JSON line inside a window; all five
  fields overwritten; empty `ssid` silently ignored; serial is not
  read outside windows. No state query, no ack beyond SAVED, window
  end not signalled, no wipe.

Gaps: no identity/state output, no Wi-Fi-only change (writing only
SSID+password would wipe endpoint and token), no join reason, 6 s is
too short for a person, no window-closed signal.

## Baseline and final results

Server suite (`cd server && for t in tests/test_*.py; do ...`):

| | Baseline (46f61a7) | Final (branch head) |
|---|---|---|
| `python3` on PATH (3.14.7, no Pillow) | 5 pass / 9 fail: every failure is `ModuleNotFoundError: No module named 'PIL'` | not used |
| `/usr/bin/python3` (3.9.6, Pillow + pyserial) | 14/14 pass | 14/14 pass |

Per file, both baseline and final under /usr/bin/python3: PASS for
test_captions, test_config_docs, test_config, test_groups,
test_harness, test_household_math, test_households, test_mono,
test_processor, test_provision_token, test_review_fixes,
test_sender_auth, test_sync_auth, test_timezone. The 3.14 failures
are an environment mismatch (that interpreter lacks Pillow), not a
code failure; the suite's intended interpreter is the system 3.9.

New tests (final):

- `node --test tools/recovery/test/protocol.test.js` (node v24.21.0,
  built-in `node:test`; no custom runner needed): 17/17 pass.
- `python3 tools/tests/test_break_unit.py`: all 6 sections pass under
  both /usr/bin/python3 3.9 and python3 3.14 (no pyserial needed).
- `node tools/recovery/test/browser_smoke.mjs` (optional; headless
  Google Chrome via DevTools protocol, demo mode, temp profile): link
  fragment read and cleared from the address bar; diagnose; change
  Wi-Fi wrong password (message + 2.4 GHz hint); change Wi-Fi fixed
  ("Done"); set up again on an already-running frame (EN prompt,
  restart button, then success with frame ID and household). All
  passed; screenshots inspected for layout.

Firmware build (`~/Library/Python/3.9/bin/platformio run -e wifi`):

| | Baseline | Final |
|---|---|---|
| Result | SUCCESS | SUCCESS |
| Flash | 88.3% (1,157,301 B) | 88.5% (1,160,121 B) |
| RAM | 27.8% (91,016 B) | 27.8% (91,024 B) |

`git diff 46f61a7` shows no change to tools/provision.py,
partitions.csv, platformio.ini, or any OTA/updater code.

## Commits

1. `62ca773` docs: RECOVERY.md - serial protocol as found, gaps, tool
   design. Committed before the firmware change so history records
   the protocol as found.
2. `d2ba459` firmware: `STATE` line at boot and on `STATE?` (unit
   MAC from eFuse, fw, provisioned, SSID; never secrets); `STATE?`
   keeps the window open at least 30 s; `{"op":"wifi"}` Wi-Fi-only
   change that keeps endpoint/token/album, with
   `PROVISION_UNCHANGED` for the same network and
   `PROVISION_REJECTED not_provisioned`; `JOIN` result line with
   reason class (`wrong_password` / `network_not_found` / `unknown`)
   from the driver's disconnect reason; every window now ends with
   SAVED, UNCHANGED or CLOSED; empty-ssid JSON now says
   `PROVISION_REJECTED no_ssid`. Existing lines kept. Docs updated.
3. `c727c00` recovery page: protocol.js (parser, payloads, flows,
   messages, MockUnit), app.js (Web Serial and demo wiring),
   index.html, style.css, node tests, browser smoke script,
   make_recovery_link.py. Docs updated.
4. `701cc40` break_unit.py with FakeUnit mock mode, and
   tools/tests/test_break_unit.py. Docs updated.
5. `9935498` docs: publishing, roll-out order, bench matrix, phase 2;
   one-line pointer in TODO.md.
6. This report.

## What is verified, and how

- Firmware additions compile and link (PlatformIO build). Nothing
  more: no unit ran them.
- Page flows, against MockUnit (which reimplements the firmware's
  serial state machine from the source), in headless node tests:
  diagnose during boot (boot-time STATE arriving before the window);
  connecting after the window closed (EN prompt, then success after
  a reset; or a plain failure after the timeout, never a silent
  hang); change Wi-Fi to a new network (confirmed join; endpoint and
  token kept); same network (clean no-op success); wrong password vs
  not found (different messages, both with the 2.4 GHz hint); 5 GHz
  network (reads as not found); retry after a failed join; change
  Wi-Fi on an unset unit (points to Set up again); set up again with
  link values, and refusal without them before any serial traffic;
  window closing between check and write (nothing changed); bad
  input refused.
- The same flows in a real browser engine (headless Chrome, demo
  mode), with screenshots inspected.
- break_unit.py: payload builders, refusals, secret masking, parser,
  all four breakages in mock mode (incl. closed window and EN
  press), CLI guards (real port needs `--port` and
  `--yes-this-is-a-sacrificial-unit`), dry run.
- Cross-language parity: Python and protocol.js build the same Wi-Fi
  and full payloads (same values and key order) and the same
  recovery-link format (test runs protocol.js under node).
- provision.py compatibility: unchanged file; its trigger and stop
  strings are still printed and the new lines contain none of them
  (checked by reading the code); its existing test passes.

## Explicitly NOT verified (needs hardware)

Everything that touches a real ESP32 or Web Serial against a real
USB chip:

- that the firmware additions behave as written on a unit: STATE MAC
  before Wi-Fi starts, window extension, Wi-Fi-only change,
  UNCHANGED skipping the restart, JOIN reason codes on real routers;
- Web Serial connect, read and write against the frame's USB chip,
  and whether opening the port resets or holds the board (DTR/RTS);
- the page's "Try restarting it from here" control-line reset;
- break_unit.py against a real port;
- provision.py's full run against the new firmware (manual check
  listed in docs/RECOVERY.md);
- Windows behaviour (driver for the USB chip, Chrome/Edge prompts).

The bench test matrix that will prove these is in docs/RECOVERY.md,
"Bench test matrix": breakage x recovery step, every cell marked
mock, bench (awaiting a sacrificial unit), phase 2 or not
applicable. No cell is marked hardware-verified.

## Deferred, with reasons

- Wipe over serial: the protocol does not accept it (empty `ssid` is
  rejected). Not added, because a destructive serial command on
  family units is a risk the recovery flows do not need. The hook
  (`{"op":"wipe"}` -> `prefs.clear()` + restart) and the bench route
  (esptool erase of NVS) are documented.
- `FW_VERSION` bump: left at 1.2.4. Versioning and the OTA release
  are the owner's call, and should follow bench verification.
- Legacy-firmware fallback in the page: units deployed today lack
  the additions and will read as "not answering". Fallback design
  noted in docs/RECOVERY.md; deferred to keep this build small and
  because the roll-out order (OTA the additions first) covers
  online units.
- Household in the payload: the firmware has no household setting
  (membership is the MAC in server/households.json). The page's
  household pick is a label shown on the success screen so the
  person can tell the owner; no server-side or firmware change made.
- Reflash/erase (esptool-js), firmware hosting, GitHub Pages
  deployment: phase 2, sized in docs/RECOVERY.md. Not deployed per
  the session rules.
- Slot corruption, forced unproven boot, wedging config override:
  out of scope for break_unit.py; listed in the matrix as awaiting a
  bench unit.
- Test location: new Python test lives in tools/tests/ rather than
  server/tests/ so the server suite stays at its expected 14 files;
  run it separately.
