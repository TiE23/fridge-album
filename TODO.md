# Roadmap / TODO

Ideas and planned work, captured as they come up. Roughly ordered
by when they unblock other things.

## Admin digest email (idea, 2026-12-23)

Frames already check in when they sync. They should report
telemetry with each check-in, and each group's admins should get
a periodic digest email (nightly by default; cadence configurable,
weekly as an option) summarizing their group's units.

Telemetry per check-in: battery level (once measurable, below),
check-in timestamp (`last_seen`, already kept), unit and household
identity (already kept), uptime, time since last reboot (new
fields; needs a boot counter or boot timestamp from the firmware).
Already reported today: firmware version, config_version, current
photo. The device record already has a `battery_mv` field sitting
null, waiting on the battery question below.

Server side: keep the per-device JSON records in S3 (they already
play the "tiny portable store" role at this scale); the digest
rides the existing daily job, which already does trash purge and
silent-unit alerts. Cadence belongs in the config registry
(e.g. `admin_digest`: daily | weekly | off), so CONFIG.md gets
regenerated in the same commit, per the standing rule.

Digest content, per group, to that group's admins only: one
section per unit (name/household, last seen, battery when known,
firmware, uptime, current photo, anything wrong), plus an album
summary (photo count, recent additions, pending approvals).
Monospace, wrapped to 54 columns, like every other album email.

Open question: keep only latest state, or a short check-in
history (e.g. 30 days of daily snapshots)? Latest-only is
simpler; history makes battery-drain trends visible, which is
half the point.

## Battery voltage readout (investigation)

Can the ESP32 driver board measure the LiPo voltage at all? The
board's ADC/battery pin is undocumented. If it needs a voltage
divider on a free ADC pin, that changes the no-soldering story,
so answer this before promising battery telemetry anywhere.
Everything battery-related (digest field, low-battery warnings)
waits on this.

## Deep sleep engine (design settled 2026-12-23, not built)

The battery endgame. Current firmware stays awake (fine on a
wall adapter); on battery it would last a day or two, not the
weeks-to-months the math promises.

Wake model:

- Wake only on the configured rotation interval. Each wake:
  switch to the next photo, go back to sleep.
- One wake per day is the sync wake: join Wi-Fi, check the
  server, download new frames, fetch fresh config, report
  telemetry, sleep again. Config is fetched once a day.
- Outside active hours, sleep straight through the night; the
  last evening wake computes the long sleep duration.

Implication: rotation wakes have no Wi-Fi, so the sync wake must
download the coming day's frames and cache them in local flash
(36 frames x 30 KB is about 1.1 MB; may require revisiting the
partition table, which is frozen core and means one USB flash).
Tradeoff accepted with this model: a photo emailed mid-day
appears at the next sync, not within the hour.

Button wake: investigated, feasible. GPIO0 (BOOT) is an RTC pin
and can wake the chip from deep sleep (ext0). A click wakes in
under a second; firmware checks the wake reason, draws the next
cached photo, sleeps again. No Wi-Fi. Rules: click, don't hold
(holding BOOT while plugging in enters flash mode), and physical
access is a case-design question (BOOT lives on the driver board;
the case needs a hole or flex nub over it).

Open questions: uptime semantics under deep sleep (hundreds of
15-second boots a day make "time since reboot" meaningless; wake
count and time since last charge are the useful numbers), sync
wake placement (first morning wake is natural; configurable?),
and missed-sync healing (Wi-Fi down at the sync wake: run the
cached album and retry at the next rotation wake, or wait for
the next day?).

## OTA: prove the rollback path

docs/OTA.md calls this out: bootloader rollback support must be
verified empirically with a deliberately broken canary build
before it can be trusted. Until that test is recorded, canary
discipline plus USB recovery are the real safety net. (The
downloader itself also needs its transfer loop hardened for
large images; see git history if it is still outstanding.)

## Recovery tool for remote family units (idea, 2026-12-25)

First build on branch agb-recovery-tool (mock- and build-verified,
not yet on hardware): see docs/RECOVERY.md and RECOVERY-AGB.md.

A frame shipped to a far-away family member that breaks should
not have to come back in the mail. Build a recovery tool a
non-technical person can run themselves:

- Windows and Mac, zero prerequisites: no Python, no drivers,
  no dev tools. A basic normal person's computer.
- Downloadable from GitHub.
- Plug the frame in over USB, enter a few basic values, and
  everything gets reset correctly without causing new issues.

Most likely failure by far: the household Wi-Fi changed (new
router or password) and the unit simply cannot get online.
Then: lost or wrong provisioning, a wedging config state, and
last a wedged firmware (interrupted OTA, boot loop).

Hard requirement (Kyle, 2026-12-25): the tool must be able to
CHANGE the unit's Wi-Fi network - a different SSID and password,
not just repair the existing one - and the unit should confirm
over serial that it actually joined the new network before the
tool declares success, so a mistyped password does not leave
the unit silently offline.

Recovery ladder, least destructive first: talk to the unit over
serial and diagnose; re-provision only; reflash the current
stable firmware and re-provision; full erase and start over.
Plain-language buttons ("Fix Wi-Fi", "Reinstall", "Start over").

Front-runner shape: a browser tool. Chrome/Edge on Windows and
Mac have Web Serial, and ESP Web Tools already proves flashing
an ESP32 from a web page with no install. Static page on GitHub
Pages + esptool-js + the existing serial provisioning protocol.
Honest limit: Safari/Firefox have no Web Serial, so the page
must detect and ask for Chrome or Edge. A single-file native
binary per OS is plan B (unsigned binaries trip Gatekeeper /
SmartScreen warnings, which scare exactly the target users).

Values: the person types only their Wi-Fi name/password and
picks their household. The owner generates a per-household
recovery link carrying the deployment values (endpoint, token),
so nobody has to know or type them. Per-device tokens make that
link safer (one unit's token, revocable alone).

Paired item: a break-it tool that purposefully puts a
sacrificial unit into each failure state (wrong Wi-Fi password,
wiped provisioning, wedging config override, corrupted inactive
slot, wrong endpoint/token), so every recovery path is tested
against real breakage. Deliverable is a verified matrix:
breakage x recovery step. Design notes live with the project
docs (DESIGN-recovery-tool.md in Muse's workspace until this
gets built).

## SES production access (done 2026-12-25)

AWS approved the production access request the same day it was
submitted (case 179822762500386). The account is out of the SES
sandbox in us-west-2: reply emails deliver to any allowlisted
sender, no per-address verification needed. (Kurt's individual
identity verification, created the same morning, became moot.)

## Small cleanups

- The unprovisioned status screen's footer shows a zero MAC
  (MAC is read before Wi-Fi init). Cosmetic.
