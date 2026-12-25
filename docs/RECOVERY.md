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
