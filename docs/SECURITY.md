# Security baseline

This is the project's answer to "is this secure?". It says what
Fridge Album defends, what it deliberately does not, why, what
protects what today, the known gaps, and the designed upgrade path.
It is written for two readers: someone reviewing this public repo,
and someone self-hosting it on their own AWS account with their own
email domain by following `server/SETUP.md`.

## Threat model

**What is worth protecting, in order:**

1. **The integrity of the frames.** Units run code in family
   kitchens. Nobody but the album owner should be able to make a
   frame run different firmware, or show content the owner did not
   allow in.
2. **The self-hoster's AWS account and email identity.** Following
   the docs must not leave a stranger with an exposed AWS account,
   a bill someone else can run up, or an album address that lets
   others send mail as them.
3. **The project's credibility.** The baseline is conventional and
   visibly deliberate: every relaxed choice below is written down
   with its reason, so "this is insecure" can be answered with "this
   is the decision, and here is why".

**The attacker we design against:** someone on the network path
(public Wi-Fi, a compromised router, a hostile ISP) and anyone on
the internet who can send email or HTTP requests to a deployment.

**Deliberately out of scope:**

- **Physical access to a frame.** Someone holding a unit with a USB
  cable can read its flash (Wi-Fi password, device token). Nobody
  breaks into a house to extract a key from a fridge frame; we do
  not defend against it, and it does not count for or against any
  design here. (Flash encryption and secure boot exist on the ESP32;
  they are not used, on purpose.)
- **Photo confidentiality.** The photos are G-rated family
  pictures. They are not public (private bucket, short-lived signed
  URLs, token-gated API), but they are not treated as secrets
  either: no end-to-end encryption, and a unit id (the MAC, printed
  on status screens) is not a secret. Where this is a choice, it is
  marked "deliberate" below.

## What exists today

- **Transport:** units talk to the API over HTTPS, and photo and
  firmware downloads ride short-lived presigned S3 URLs (10-15
  minutes). The firmware does not yet verify the server certificate
  (gap 1).
- **API access:** every sync request carries a device token header;
  the API rejects anything without it (401). One token is shared by
  all units; a unit can additionally be given its own token
  (`tools/provision.py --per-device-token`), stored on its device
  record, and the API accepts either. The shared token keeps working
  until a separate, later decision retires it (migration steps in
  SECURITY-AFP.md). Token comparisons are constant-time.
- **Unit ids:** the MAC address. Not a secret (deliberate). The sync
  API rejects any x-device-id that is not a MAC with a 400 before it
  is used in a storage key.
- **Email commands:** the processor only acts on mail from
  allowlisted sender addresses, and only admins can run the
  destructive commands (clear, config set, orientation). Mail
  claiming an allowlisted address must also pass SPF or DKIM aligned
  with that address's domain, per SES's own Authentication-Results
  header (DMARC-style: either is enough, so forwarded mail with an
  intact DKIM signature still works). Mail failing both is dropped
  silently (no reply, which would only backscatter to the forged
  address). Mail with no SES verdict at all is handled as before and
  logged. Non-allowlisted mail is dropped silently, so the album is
  never an open relay.
- **Firmware updates:** images are SHA-256 verified against the
  manifest before applying, written only to the inactive slot, and
  must pass a boot health check before being marked valid. Not yet
  signed (gap 3).
- **AWS account:** SETUP.md has the self-hoster put MFA on root with
  no root access keys, and deploy as a dedicated IAM user with a
  policy scoped to this stack. The bucket blocks all public access;
  Lambda roles get only the S3/DynamoDB/SES actions they use.
- **Secrets at rest:** Wi-Fi passwords and device tokens live in
  each unit's NVS flash and in gitignored files on the operator's
  machine, never in the repo. deploy.sh writes `.device-token`
  owner-only and never prints it; the people file is uploaded with
  Wi-Fi passwords stripped.
- **The self-hoster's email identity:** SES signs the album's
  replies with DKIM for the album domain, and SETUP.md recommends a
  `p=reject` DMARC record so nobody else can send as the album.

## Known gaps (honest list)

1. **TLS is encrypted but not authenticated.** The firmware uses
   setInsecure(): it does not verify the server's certificate. A
   passive listener sees nothing, but an active man-in-the-middle on
   the network path could impersonate the server: capture the token,
   feed the unit photos, and (with gap 3) offer it firmware. This is
   the largest real gap. Design below.
2. **The shared token.** Under this threat model the token leaks
   over the network (via gap 1) or through operator mistakes (a
   pasted log, a screenshot), not out of a unit's flash. Per-device
   tokens now exist and make a leak revocable per unit; the shared
   token stays valid until it is retired as a separate decision.
3. **Firmware is hashed, not signed.** The SHA-256 in the manifest
   stops corruption, but whoever controls the manifest (or, via gap
   1, the connection) controls the hash. Design below.
4. ~~Email commands trust the From address~~ - closed: SPF/DKIM
   verdicts are checked (see Email commands). Residual: a sender
   domain with neither SPF nor DKIM can never pass once SES stamps a
   verdict; mainstream providers all pass.

## Upgrade path, cheapest first

1. TLS verification (design below).
2. Per-device tokens - **done** (server + provisioning; rollout per
   SECURITY-AFP.md).
3. Firmware signing (design below).
4. SES verdicts - **done**.
5. Per-frame keypairs - evaluated below; verdict "not yet".

## Design: TLS verification

**Trust approach.** The core in use (Arduino-ESP32 3.x, mbedTLS via
`NetworkClientSecure`, aliased as `WiFiClientSecure`) supports
`setCACert(pem)` (one or more concatenated PEM roots) and
`setCACertBundle(bundle, size)` (ESP-IDF's binary CA bundle). The
unit talks to two hosts: the API Gateway endpoint
(`*.execute-api.<region>.amazonaws.com`) and S3 for presigned photo
and firmware downloads (`*.s3.<region>.amazonaws.com`). Both chain to
Amazon Trust Services: S3 finished moving its default certificates
from DigiCert to ATS in June 2022, and ATS's Amazon Root CAs are
cross-signed by Starfield Services Root CA - G2.

Use `setCACert` with a small embedded PEM set: **Amazon Root CA 1, 2,
3, 4 and Starfield Services Root Certificate Authority - G2**
(roughly 6 KB). Roots only, never intermediates or leaves, so AWS's
routine leaf and intermediate rotation cannot strand a unit. Five
roots rather than one cover RSA and ECC chains and the cross-signed
path. The full Mozilla bundle (`setCACertBundle`) is the fallback if
a future AWS chain leaves ATS; it is more robust to CA changes but
larger and trusts ~140 roots for two hostnames, so it is not the
first choice.

**Firmware change (exact).**

- New `src/aws_roots.h`: `static const char AWS_ROOTS_PEM[] = "..."`
  with the five roots, each with a comment naming it, its SHA-256
  fingerprint and its expiry (Amazon Root CA 1: 2038; Starfield G2:
  2037), sourced from https://www.amazontrust.com/repository/.
- The three call sites in `src/wifi_main.cpp` that do
  `client.setInsecure();` (fetch helper, check-in, `applyOta`) become
  one helper, `void secureClient(WiFiClientSecure &c)`, which calls
  `c.setCACert(AWS_ROOTS_PEM)`.
- Clock: certificate validity dates are checked only if mbedTLS is
  built with `MBEDTLS_HAVE_TIME_DATE`; the unit calls `configTime()`
  at Wi-Fi join, asynchronously. The helper waits (bounded, ~5 s)
  for `time(nullptr)` to pass a build-time floor before the first
  HTTPS request, and the canary step below confirms empirically
  whether this core checks dates at all.
- Status screen: a verification failure shows "Server certificate
  not trusted" with the host, distinct from network errors, so a
  family member can read it to the owner.
- `applyOta` is in the frozen core (docs/OTA.md). This change only
  swaps the TLS trust setting on its client; it does not touch slot
  selection, hashing or the health check. Still: it gets the full
  frozen-core treatment (canary day, broken-build rollback test
  rerun).

**Rollout that cannot strand a remote unit.**

1. **Report-only build (canary, local unit).** Verify, but on
   failure log it, report `tls: "fail:<host>"` in the check-in
   payload, and retry once insecurely. The server records the field
   (a one-line allowlist addition in sync `/checkin`). Leave it a
   full day; confirm every sync, frame and firmware fetch reports
   `tls: "ok"`.
2. **Report-only to stable.** Every family unit now reports. Wait
   until each unit has reported `ok` for several days, including a
   frame download and a firmware check. A unit that reports `fail`
   blocks the next step.
3. **Enforce build (canary, local unit).** Drop the insecure retry.
   Verify a day of syncs, then run the OTA rollback test (a
   deliberately broken canary must revert) on this build, because
   from here a bad trust store is fixed only by OTA (which itself
   needs TLS) or USB.
4. **Enforce to stable.**

**Failure mode if the CA chain changes.** If AWS ever serves a chain
that none of the five roots anchors, enforcing units fail every
request, including the OTA fetch that would fix them: a USB reflash
per unit. Defences: (a) the five-root set survives any ATS
intermediate change and both RSA/ECC paths; (b) AWS announces root
changes years ahead (the S3 migration was announced in 2018 and
finished in 2022), and the maintainer watches the ATS repository;
(c) the roots are OTA-updatable, so a new root ships as a normal
update long before it is needed; (d) the report-only telemetry
stays: every enforcing build still reports which host failed. Expiry
dates are in `aws_roots.h`; the first expires in 2037.

## Design: firmware signing

**Keys.** `tools/publish_firmware.py --init-signing-key` generates an
ECDSA P-256 keypair on the maintainer's machine (Python
`cryptography`). The private key goes to
`~/.config/fridge-album/firmware-signing-key.pem`, mode 0600,
optionally passphrase-encrypted, **never in the repo** (the path is
outside the tree; `.gitignore` also excludes `*.pem` as a belt). The
public key is printed as a C array for `src/fw_pubkeys.h`, which is
committed - it is public. Self-hosters generate their own key; the
repo ships no default key, and a build with no public key compiled
in refuses signed-update mode loudly at build time rather than
running unsigned.

**Signing.** After building, publish_firmware.py signs
`SHA-256(image)` and records the signature in the channel's offer on
the meta record next to the existing fields:
`{version, key, size, sha256, sig: "<base64 DER ECDSA>", key_id: 1}`.
The manifest shape gains one optional field; units that predate it
ignore unknown fields.

**Verification point.** Inside `applyOta`, after the existing
whole-image SHA-256 check passes and **before** `Update.end(true)`
marks the new slot bootable: verify `sig` over the computed digest
with the public key selected by `key_id`. Fail = `Update.abort()`,
exactly like a hash mismatch today; the running firmware is
untouched. The signature check reuses the digest the updater already
computes, so it adds one verify call (well under a second on an
ESP32) and no
change to streaming, slot choice, or the health check.

**Frozen-core exception, argued.** docs/OTA.md freezes the updater.
Signing cannot be done outside it: verifying anywhere after
`Update.end` means a malicious image is already bootable, and
verifying before the download cannot cover the bytes written. So
this is an explicit exception, scoped to one added check at one
point, with this extra testing burden:

- host-side unit test of the verifier against fixed vectors
  (valid sig, flipped bit in image, flipped bit in sig, wrong key,
  missing sig);
- the verifier uses mbedTLS's PSA API (`psa_verify_hash`) shipped
  with the core rather than a new library; the self-contained SHA-256
  stays as is;
- canary: a correctly signed build applies; a build with a corrupted
  signature and one signed by a different key are both refused and
  the unit keeps running; then the broken-build rollback test;
- **rollout in two builds:** build N verifies but accepts unsigned
  offers (logs `unsigned`); only after every unit runs N and the
  publish side signs everything does build N+1 require a signature.
  A unit is never offered an image it cannot accept.

**Rotation.** `fw_pubkeys.h` holds up to two keys by `key_id`. To
rotate: ship a build (signed by the old key) that trusts old and new;
once every unit runs it, sign with the new key; a later build drops
the old key. Lost private key = the same path, except the transition
build must go out signed by the old key, so a key that is lost
before a successor is enrolled means a USB reflash per unit; keep a
backup of the key offline.

## Evaluation: per-frame keypair auth

**The sketch.** Each unit generates an ECDSA P-256 keypair at
provisioning, keeps the private key in NVS, registers the public key
against its unit id, and signs each request (method, path,
timestamp, body hash) instead of sending a bearer token.

**Judged under this threat model** (physical access out of scope),
its only value is against a network attacker who can see requests:
no reusable secret crosses the wire.

- **Enrolment.** provision.py would read the public key from serial
  (new firmware output) and write it onto the device record - the
  same place per-device tokens now live, so the plumbing exists.
- **Replay window and clock.** Requests carry a timestamp; the
  Lambda accepts a skew window (say 5 minutes) and, to stop replay
  inside it, remembers recent signatures (a DynamoDB TTL item per
  request). The unit depends on NTP before its first request; a unit
  with no time cannot sync at all, a new failure mode on a device
  whose whole design is "never strand".
- **Lambda cost.** P-256 verify is ~1 ms in Python `cryptography`,
  negligible; but it adds `cryptography` to the sync package (today
  stdlib + boto3) and a replay table.
- **What it actually buys.** Against a network attacker, its whole
  benefit over a per-device bearer token is the case where the
  attacker can read traffic - which is exactly what TLS verification
  (design above) removes. With verified TLS, a bearer token is never
  visible to a network attacker, and per-device tokens already make
  any leak revocable per unit.

**Verdict: not yet.** It is strictly more complex than verified TLS
plus per-device tokens (enrolment, clock dependence, replay storage,
crypto in two codebases) and, once TLS is verified, buys almost
nothing against the attackers in scope. What would change the
verdict: if TLS verification proves impossible to keep reliable on
the units (then signing becomes the main defence against a network
attacker reading tokens), or if the threat model ever brings
physical access in scope together with secure boot and flash
encryption (then a non-exportable key is the right shape). It
remains a legitimate "fun, right-shaped" hobby project, just not a
necessary one.
