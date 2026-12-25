# AFP security hardening pass

Branch `afp-security-hardening`, from `main` at 0f14709. Not pushed,
not merged, nothing deployed, no AWS writes, no email sent, no
firmware flashed, provisioned or published. No secret values from
`server/.env`, `server/households.json` or `server/.device-token`
were read or printed; tests use fake tokens only.

## Scope

Threat model (now stated at the top of docs/SECURITY.md): defend
frame integrity, the self-hoster's AWS account and email identity,
and the project's credibility against network and internet
attackers. Physical access and photo confidentiality are out of
scope, deliberately.

- Tier 1 (implemented): SES SPF/DKIM verdicts, per-device tokens
  with shared-token fallback, unit-id validation (AEY F6), dev
  requirements (AEY F7), secure-by-default setup audit.
- Tier 2 (design only, in docs/SECURITY.md): threat model, TLS
  verification, firmware signing, per-frame keypair evaluation.

Setup: the abandoned AFO branch was deleted and its uncommitted
change to `server/src/sync/app.py` discarded; `aey-review-fixes` was
not touched; aa2af16 cherry-picked cleanly as 0e2b273.

## Test results

Run: `cd server && for t in tests/test_*.py; do python3 "$t"; done`.

| Suite | Baseline, system python3 (3.14, no Pillow) | Baseline, with Pillow | Final, with Pillow |
| --- | --- | --- | --- |
| test_captions.py | FAIL (no PIL) | PASS | PASS |
| test_config_docs.py | PASS | PASS | PASS |
| test_config.py | FAIL (no PIL) | PASS | PASS |
| test_groups.py | FAIL (no PIL) | PASS | PASS |
| test_harness.py | PASS | PASS | PASS |
| test_household_math.py | PASS | PASS | PASS |
| test_households.py | FAIL (no PIL) | PASS | PASS |
| test_mono.py | FAIL (no PIL) | PASS | PASS |
| test_processor.py | FAIL (no PIL) | PASS | PASS |
| test_timezone.py | FAIL (no PIL) | PASS | PASS |
| test_sender_auth.py (new) | - | - | PASS |
| test_sync_auth.py (new) | - | - | PASS |
| test_provision_token.py (new) | - | - | PASS |

The baseline failures were all the missing-dependency problem AEY F7
describes, not code failures. "With Pillow" means a throwaway venv
outside the repo (`/tmp/fa-venv`, `pip install Pillow`), which is
exactly what the new `server/requirements-dev.txt` specifies.
Nothing was installed into the system Python.

Firmware: `platformio run -e wifi` gave SUCCESS at baseline and SUCCESS on
the final tree. There are no firmware changes on this branch.

## Commits

1. **0e2b273 Add docs/SECURITY.md** - cherry-pick of aa2af16, unchanged.
2. **f86fcbd Processor: refuse allowlisted-sender mail failing SPF and DKIM alignment.**
   This reads SES's Authentication-Results header. Only the first header whose
   authserv-id is `amazonses.com` counts, because SES prepends its own and
   anything below it could have been written by the sender. Mail passes if SPF
   (`envelope-from`/`smtp.mailfrom`), DKIM (`header.d`/`header.i`) or DMARC
   (`header.from`) passes with relaxed alignment to the From domain. Mail that
   fails is dropped with a log line and no reply. Mail with no SES header keeps
   the old behavior and logs it. Why it is safe: the check only applies to
   senders who were already allowed, so it can only remove access and never
   adds any. Missing data falls back to today's behavior. The named cases are
   tested on fixtures shaped like real SES headers: both pass, forwarded (SPF
   fails but DKIM passes aligned) is accepted, both fail is refused (no photo,
   no `clear`, no `rm`, no reply), and no header behaves as before. Also tested:
   a forged non-SES header, an SES "fail" followed by an injected "pass", DKIM
   for an unrelated domain, and a subdomain signer.
3. **48fba4b Sync: validate x-device-id (F6).** After the `strip().lower()`
   the code always applied, the id must be empty or match
   `^[0-9a-f]{2}(:[0-9a-f]{2}){5}$`. Why it is safe: the token check still runs
   first, so bad-token requests are still 401. An empty or missing id still
   gets the shared manifest. A checkin with no id still gets
   `400 missing x-device-id`. MACs in any case or with whitespace still work.
   Only garbage that used to be accepted now gets a 400, and the tests confirm
   it never reaches storage (they count S3 reads).
4. **699577a Per-device tokens.** Sync accepts the shared token, or the `token`
   field on `devices/<id>.json`. Both are compared with `hmac.compare_digest`,
   and the record is only looked up for a well-formed id. Records without a
   token, unknown ids and an empty or non-string token never match, so those
   fall back to the shared token exactly as today. A checkin cannot set or
   overwrite the token, and the token never appears in a response. The
   processor's device commands already read-modify-write the whole record, so
   they keep the field. In `provision.py`, the new `--per-device-token`
   [`--unit-id MAC`] flag works like this:
   1. It generates the token with `secrets.token_urlsafe(24)`.
   2. If no `--unit-id` is given, it reads the MAC with PlatformIO's esptool
      v5 (`read-mac`).
   3. It merges the token into the existing record, keeping every field.
   4. It reads the record back to confirm the write.
   5. Only then does it send the token in the existing `token` payload field,
      in the same payload shape.

   Any failure stops before the board is sent anything, and the token is never
   printed. Why it is safe: the flag is opt-in, and default provisioning is
   unchanged. The shared token is never disabled or rotated.
5. **4ca939c requirements-dev.txt (F7).** It lists only Pillow. boto3 and
   pyserial are stubbed by the tests and nothing imports zoneinfo, so tzdata is
   not needed; the reasons are written in the file. The server section of the
   README points to it, because SETUP.md has no unit-test section.
6. **f7fc95f Setup hardening.** Doc and tooling-default fixes from the audit
   below.
7. **fbb29c5 docs/SECURITY.md rewrite.** This is the Tier 2 work: the threat
   model and the three designs. OTA.md now cross-references the signing design.
8. This report.

## Secure-by-default setup audit

Changed (commit 6 unless noted):

| Item | Finding | Action |
| --- | --- | --- |
| deploy.sh token generation | The new token was echoed to the terminal (scrollback, screen shares, CI logs) | No longer printed |
| `.device-token` permissions | Created with the default umask (world-readable) | Written under `umask 077`. The owner's existing file is still world-readable and was left alone; `chmod 600 server/.device-token server/.env` is recommended |
| households upload temp file | Used a fixed world-readable `/tmp/households-upload.json` (names and emails) | Now a private `mktemp` file |
| Album domain DMARC | Not mentioned, so anyone could spoof mail from the album address | SETUP.md step 6 recommends `p=reject` (safe because SES DKIM-signs everything), and deploy.sh prints a hint |
| SES production access | Undersold: it did not say what changes | SETUP.md now explains that replies only ever go to allowlisted senders (not an open relay), that the account's sending reputation is involved, and that staying in the sandbox is a valid permanent choice |
| Sender authentication | The new requirement would surprise a self-run domain with no SPF or DKIM | Documented in SETUP.md step 7 (commit 6) and docs/SECURITY.md |
| Token handling | There was no guidance on leaks or rotation | Added a SETUP.md section "Keeping the secrets secret"; the `.device-token` table row says to treat it like a password (commit 4) |
| deploy.sh registrar name | A hard-coded "Porkbun" comment, a personal leftover | Changed to "your registrar" |
| Test dependencies | A fresh clone failed 7 of 10 suites | Fixed in commit 5 |

Judged fine as-is:

- **Empty ALLOWLIST:** it would open the album to everyone (`gate_on` would be false), but deploy.sh refuses to run without ALLOWLIST (`:?`), so this is not reachable by default.
- **`guest_until`:** defaults to empty, so guest access is off.
- **`new_sender_approval`:** defaults to off. It only affects already-allowlisted senders.
- **Token strength and storage:** `token_urlsafe(24)` gives 192 bits. The CFN `DeviceToken` parameter is `NoEcho`. The Lambda env var is only visible inside the account.
- **Bucket:** all four public-access blocks are on. The SES write is limited to `inbox/` and checked against SourceAccount. Presigned URLs last 10-15 minutes.
- **Lambda roles:** they get only the actions they use. Processor `ses:SendRawEmail` on `*` is noted under deferred.
- **Deploy IAM policy:** scoped to `fridge-album-*` resources and one region. The few `*` SES actions are documented in SETUP.md.
- **AWS account steps:** root MFA, no root keys, a dedicated IAM user and cleanup of stale keys are all already in SETUP.md step 1.
- **`.gitignore`:** covers `.env`, `.device-token`, `households.json` and `wifi.local.env`. `git ls-files` shows only example files.
- **Wi-Fi passwords:** stripped before upload, so the backend never sees them.
- **Example files:** fake, labelled "EXAMPLE ONLY".
- **`firmware_update=auto` default:** paired with unsigned images, this is gap 3. It is documented as deliberate-for-now, and the signing design addresses it. Cross-referenced; no behavior change.
- **Photo confidentiality:** the MAC is not a secret, and photos are not encrypted beyond private-bucket and signed URLs. This is deliberate per docs/SECURITY.md and is cross-referenced there, not changed.
- **Physical extraction of NVS secrets:** out of scope by the threat model.
- **Sourcing `.env` as shell:** it is the operator's own file.
- **Sender addresses in processor logs:** acceptable operational data in the owner's own CloudWatch.

## Per-device token migration (for later, step by step)

This branch makes none of these deploys. It also does not retire the shared token.

1. **Deploy server code.** Merge, then run `./deploy.sh`. The shared token is
   unchanged, so every unit keeps working with no action. Verify with the
   `devices` email command that every unit still checks in.
2. **Provision a token per unit, one at a time, starting with the local canary
   unit.** Run `python3 tools/provision.py --per-device-token` with the unit
   on USB (add `--unit-id <mac>` if esptool cannot read it). Do this only
   while the unit is in hand. It reflashes and resends credentials, so a
   remote family unit waits until it is physically available. This is a
   convenience constraint, not a security one.
3. **Verify each unit before moving to the next.**
   1. Watch the provisioning run reach `Done.`.
   2. Confirm the unit's `last_seen` advances in the `devices` reply.
   3. Optionally, check read-only that `devices/<mac>.json` still has a
      `token` field.

   If a unit returns 401, its record lost the token (for example, someone
   deleted the record). Re-run step 2 for that unit, or reprovision without
   the flag to put it back on the shared token.
4. **Leave it running.** Mixed fleets are fine indefinitely, because the shared
   token keeps working for everyone.
5. **Shared-token retirement is a separate, later decision** and is not made
   here. It would mean confirming every unit authenticates with its own token
   (that needs telemetry of which path matched, which is not built), then
   rotating `DEVICE_TOKEN` to a fresh value nobody holds. It must never be set
   to empty, which would break deploy assumptions. To revoke one leaked unit,
   delete or replace its `token` field and reprovision it.

## Deferred (with reasons)

- **API Gateway throttling and Lambda reserved concurrency.** Unauthenticated
  requests still invoke the sync Lambda, which is a cost-abuse ("denial of
  wallet") risk on the self-hoster's account. The fix is
  `DefaultRouteSettings: {ThrottlingBurstLimit: 20, ThrottlingRateLimit: 10}`
  on `SyncStage`, plus a small `ReservedConcurrentExecutions`. It is deferred
  because it changes infrastructure and cannot be validated without a deploy;
  it is the top recommendation for the next deploy.
- **Scoping processor `ses:SendRawEmail` to the album identity ARN.** This is a
  template change that is also untestable here, and the current exposure is
  limited to the account's own Lambda.
- **Acting on `X-SES-Spam-Verdict` / `X-SES-Virus-Verdict`.** `ScanEnabled` is
  on, but the verdicts are ignored. Allowlisted senders are now authenticated,
  so the remaining exposure is small. Acting on them is a behavior change that
  was not requested.
- **CloudWatch log retention.** Logs are kept forever by default. That is a
  cost and hygiene question, not security; it needs a template change.
- **Telemetry of which token path authenticated.** Retirement (migration step
  5) needs it. It was not built, because recording it means a new device-record
  field and a design decision.
- **Firmware printing its MAC on serial.** This would avoid the esptool
  dependency in provisioning. It is a firmware change, so it is out of Tier 1;
  esptool or `--unit-id` covers the need.
- **Tightening the owner's existing secret-file permissions.** The files are
  the owner's, so the change is recommended rather than made.

## Tier 2 summary (full designs in docs/SECURITY.md)

- **Threat model:** now leads the document. It states what the project defends
  (frame integrity, the AWS account and email identity, credibility), what it
  does not (physical access, photo confidentiality), and why.
- **TLS verification:** use `setCACert` with Amazon Root CA 1-4 plus Starfield
  Services Root G2 (roots only). This covers the execute-api and S3
  endpoints, which have been on Amazon Trust Services since 2022. One
  `secureClient()` helper replaces the three `setInsecure()` calls, with a
  bounded wait for NTP time and a distinct status screen. Rollout:
  1. A report-only build on canary, reporting `tls` in checkin.
  2. Report-only on stable until every unit reports ok.
  3. An enforce build on canary, with the OTA rollback test rerun.
  4. Enforce on stable.

  If the CA chain changes: an enforcing unit fails every request, including
  the OTA that would fix it, so it needs a USB reflash. The mitigations are a
  multi-root set, AWS's years-long notice periods, OTA-updatable roots, and
  permanent failure telemetry. Verdict: do it; it is the largest remaining
  gap.
- **Firmware signing:** an ECDSA P-256 key generated by publish_firmware.py
  into `~/.config/fridge-album/` (mode 0600, never in the repo). There is no
  default key; self-hosters make their own. The offer gains `sig` and
  `key_id`. Verification happens in `applyOta` after the SHA-256 check and
  before `Update.end(true)`. This is an explicitly argued, single-point
  exception to the frozen core, with host-side vectors, canary tests for bad
  signatures and wrong keys, and a two-build accept-then-require rollout.
  Rotation uses two key slots. Verdict: do it after TLS.
- **Per-frame keypair auth:** with physical access out of scope, its only gain
  is against a network attacker who can read traffic, and verified TLS removes
  that attacker. It costs enrolment, an NTP dependency on every request, a
  replay table, and crypto in two codebases. Verdict: **not yet**. It would
  change if TLS verification proves unreliable on the units, or if physical
  access comes into scope together with secure boot and flash encryption.
