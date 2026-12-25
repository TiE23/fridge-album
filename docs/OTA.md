# Over-the-air firmware updates

How Fridge Album units update themselves, and the rules that keep an
update from ever bricking a unit hanging on someone's fridge.

## The flow

1. A build is published with `tools/publish_firmware.py --channel
   canary|stable`. The binary goes to the album bucket under
   `firmware/<version>/`; the channel's offer (`version`, S3 key,
   size, SHA-256) is recorded on the album's meta record.
2. The offer rides in every manifest. A unit whose `firmware_channel`
   config matches sees it at sync time and, subject to its
   `firmware_update` config (auto / boot / off), downloads the binary
   through the sync API (`GET /firmware/<channel>`), which hands out
   a short-lived signed URL. The bucket is never public.
3. The download streams into the *inactive* OTA slot while a SHA-256
   runs over it. Any mismatch, short read, or write failure aborts
   the update; the running firmware is untouched.
4. On success the unit reboots into the new slot with the image
   marked *pending*.

## The frozen core

These parts are treated as load-bearing and change rarely, with
disproportionate care:

* the partition table (`partitions.csv`): two app slots of
  0x140000 each, NVS separate so provisioning survives updates;
* the updater (`applyOta` in `src/wifi_main.cpp`): inactive-slot
  writes only, whole-image SHA-256 verified before finalizing, and a
  self-contained SHA-256 implementation (verified against the FIPS
  180-4 test vectors) so it has no library dependencies;
* the health check (`otaHealthCheck`): a pending image must prove
  itself - boot, join Wi-Fi, complete one successful sync - before
  it is marked valid. A pending image that boots more than 3 times
  without proving itself asks the bootloader to roll back to the
  previous slot.

Rollback honesty: whether the bootloader honors the rollback request
depends on the bootloader build (Arduino-ESP32 ships it compiled in;
the app-side calls are no-ops if not). This must be verified
empirically per bootloader version by publishing a deliberately
broken canary build and watching a test unit revert. Until that test
has been run and recorded here, treat canary discipline (never
promote an unproven build to stable) and USB recovery as the actual
safety net.

## Rules of engagement

* New builds go to **canary** first. The maintainer's own unit runs canary;
  family units run stable.
* A build graduates to stable only after the canary unit has run it
  through a full day of rotations and syncs.
* The first flash of the dual-slot layout is always over USB -
  partition tables cannot change over the air. A unit that has never
  had the OTA layout is not updatable until it gets that one cable
  flash (which `tools/provision.py` does as part of provisioning).
* Updates are never forced on a unit whose `firmware_update` is off,
  and `boot` mode treats a human power-cycle as the consent signal.
* Wi-Fi credentials and all provisioning live in NVS, which app
  updates never touch. An updated unit wakes up still knowing its
  network.

## Known gaps (deliberate, for now)

* Images are hash-verified but not *signature*-verified: anyone who
  could write to the album bucket or the meta record could offer a
  malicious image. The bucket is private and the API is token-gated;
  ECDSA image signing is the designed upgrade: see "Design: firmware
  signing" in docs/SECURITY.md, which argues the one scoped
  exception to the frozen-core rule it needs and its test burden.
* Battery level is not yet measurable on the current driver board,
  so updates do not yet gate on charge. Publishing while a unit is
  on battery is possible; the download is short and the inactive
  slot makes an interrupted attempt harmless.
