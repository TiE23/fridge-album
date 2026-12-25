# Code review: aey-review-fixes

Branch `aey-review-fixes`, cut from `main` at 0f14709 (firmware 1.2.4).
Not pushed, not merged, nothing deployed.

## Scope reviewed

- `server/album_config.py` (config registry, parse/validate/merge)
- `server/households_lib.py` (normalize, quota shares, validation)
- `server/src/processor/app.py` (email commands, parser, add/evict/
  remove/restore, daily job, wipe)
- `server/src/sync/app.py` (manifest, frame, firmware, check-in)
- `src/wifi_main.cpp` (status screens, device identity)
- `TODO.md`, `docs/CONFIG.md`, `server/SETUP.md`, `README.md`

Read-only review of AWS-facing code. No AWS calls, no email, no
device flashing.

## Baseline

- Server tests with the system `python3`: 2 of 10 pass. The other 8
  fail at import with `No module named 'PIL'`. That's an
  environment problem, not a code problem: the system Python has
  neither Pillow nor boto3.
- In a scratch venv with `pillow boto3 tzdata`: 10 of 10 pass.
- Firmware `platformio run -e wifi`: SUCCESS.

## Final results

- Server tests (venv): 11 of 11 pass. That's the 10 original files
  plus the new `tests/test_review_fixes.py`.
- Firmware: SUCCESS. The firmware source ends up unchanged (see
  deferred list F1).

## Improvements committed

- aa981cc: The daily purge now also deletes `originals/<stem>.orig`
  (this was the S3 leak noted in TODO.md). Originals are kept for the
  whole trash window, so restore and re-render still work. The TODO
  entry is removed.
- ab7b7f2: Date settings (`guest_until`) reject impossible dates
  such as 2026-02-30 and 2026-13-01. A date that doesn't exist used
  to compare as a string and act as a valid guest window.
- 731b218: The households validator now reports non-list `units` and
  `members` as errors. Before, a string `units` value was iterated
  one character at a time and produced bogus "assigned to both"
  errors.
- 6e81865: Sync `/checkin` returns 400 for non-object JSON (`[]`,
  `null`, `3`). Before, it crashed with a 500 on `payload.get`.
- 94d1c6b: New tests. Each fix is tested together with the nearby
  case it could break:
  - purge: in-window originals survive, and an in-window photo can
    still be restored;
  - dates: leap day accepted, empty value still clears;
  - shape validation: a well-formed file is still clean;
  - check-in: valid and empty bodies still return 200.

  Also pins behavior that had no tests before: registry invariants
  (every default round-trips through `parse_value` and sits inside
  its own range), int/time boundaries, case-insensitive time zone
  matching, Decimal coercion in `from_store`, device-only merge, quota
  edge cases (0 / over-pool / negative / bool slots, pool smaller
  than the number of households), and the command parser (stacked
  Re:/Fwd:, quoted history, prose skipping, word boundaries,
  aliases).

No registry settings were changed, so CONFIG.md stays fresh. The
email reply format was not touched.

## Deferred findings (not fixed)

- F1 (low, cosmetic): Unprovisioned status screen footer.
  `WiFi.macAddress()` returns zeros before Wi-Fi starts. There is a
  second bug in the clock branch: `"Unit %s ..."` goes through
  `strftime` first, and newlib may expand `%s` as epoch seconds,
  which would garble the MAC there too. The fix is to read the
  station MAC from eFuse with `esp_read_mac(m, ESP_MAC_WIFI_STA)` in
  a footer-only helper (`deviceId()` for headers stays unchanged) and
  format the time separately. I wrote it and it compiles (Flash
  88.3%), but I reverted it: it can only be verified on a panel,
  and flashing was off-limits. Apply it with the next canary build
  and check the screen before promoting.
- F2 (medium, privacy): Silent-unit alerts go to `admin_addresses()`
  across ALL groups and list every group's units. One group's admins
  can see another group's unit names. The fix is to route each alert
  by the unit's group through `unit_assignment`. That's a behavior
  change, so it should be a deliberate decision. It fits naturally
  into the admin digest work.
- F3 (low, doc drift): The `trash_days` doc says "0 means removed
  photos are gone immediately". In the code, the purge runs daily and
  only removes photos older than the setting (`age > trash_days`), and
  `restore` still works on the same day. Fixing it means changing
  either the registry doc (which regenerates CONFIG.md) or the
  behavior. That's left to the owner.
- F4 (low, scale): `table().scan()` never follows
  `LastEvaluatedKey`. Past 1 MB of items, active photos, purge, wipe,
  and `sender_is_known` would silently see only part of the table.
  That can't happen at the current album sizes (at most 200 photos
  per group). Add a paginating helper if the table grows.
- F5 (low): `vault_slot` says "one-day guest", but nothing removes
  the resurrected photo after a day, and `restore_photo` skips
  `enforce_cap`. A vaulted photo can push an album to
  `album_size + 1` until the next add. Fixing it changes behavior,
  so it needs a design decision.
- F6 (low, hardening): The sync Lambda uses `x-device-id` unvalidated
  inside S3 keys (`devices/<id>.json`). The shared device token
  gates it, but a MAC-format check would be cheap. I deferred it
  because the exact formats every firmware version has ever sent
  weren't confirmed.
- F7 (info): The test suite needs Pillow and boto3 on the import
  path. Consider adding a `server/requirements-dev.txt` and a note
  in SETUP.md.

## Design notes for the big TODO items

The admin digest and deep sleep sections in TODO.md are already
detailed and settled. I didn't rewrite them. Additions:

- Admin digest: it should replace the silent-unit alert path, which
  fixes F2 at the same time: one email per group, sent to that
  group's admins only. Keep the latest device state plus a 30-day
  ring of daily snapshots per device in the existing
  `devices/<id>.json`. That adds about 30 small entries per unit and
  makes battery trends visible without adding a store.
- Deep sleep: telemetry should report `wake_count` and
  `last_full_sync` instead of uptime. The footer MAC fix (F1)
  matters more under deep sleep, because every wake runs before
  Wi-Fi starts.
- OTA rollback proof: the test procedure.
  1. Confirm the bootloader has rollback enabled
     (`CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE`) and that the firmware
     calls `esp_ota_mark_app_valid_cancel_rollback()` only after a
     successful sync.
  2. Publish a canary build that boots and then deliberately
     resets before marking itself valid. A boot loop or a `while(1)`
     before the mark both work.
  3. Expect the unit to revert to the previous slot on the next
     boot and report the old `fw` in its check-in.
  4. Record the result in docs/OTA.md.

  Until step 4 is recorded, USB recovery remains the real safety net.
