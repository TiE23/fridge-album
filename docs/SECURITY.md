# Security baseline

What protects what today, the known gaps, and the upgrade path if
we ever want one. The project's threat model is deliberately
relaxed: the photos are G-rated family pictures, and nobody is
coming for them. The assets actually worth protecting are the
integrity of the frames (they run code in family kitchens) and
the AWS account, not the confidentiality of the photos.

## What exists today

- **Transport:** units talk to the API over HTTPS, and photo and
  firmware downloads ride short-lived presigned S3 URLs (10-15
  minutes).
- **API access:** every sync request carries a device token
  header; the API rejects anything without it. One token is
  shared by all units; a unit can additionally be given its own
  token (`tools/provision.py --per-device-token`), stored on its
  device record, and the API accepts either. The shared token
  keeps working until a separate, later decision retires it
  (migration steps in SECURITY-AFP.md). The unit id is its MAC address, which is
  not a secret (it is printed on status screens). The sync API
  rejects any x-device-id that is not a MAC address with a 400
  before it is used in a storage key.
- **Email commands:** the processor only acts on mail from
  allowlisted sender addresses, and only admins can run the
  destructive commands (clear, config set, orientation). Mail
  claiming an allowlisted address must also pass SPF or DKIM
  aligned with that address's domain, per SES's own
  Authentication-Results header (DMARC-style: either is enough,
  so forwarded mail with an intact DKIM signature still works).
  Mail failing both is dropped silently (no reply, which would
  only backscatter to the forged address). Mail with no SES
  verdict at all is handled as before and logged.
- **Firmware updates:** images are SHA-256 verified against the
  manifest before applying, written only to the inactive slot,
  and must pass a boot health check before being marked valid.
- **AWS account:** root has MFA and no access keys; deploys run
  as a dedicated IAM user with a policy scoped to this stack.
- **Secrets at rest:** Wi-Fi passwords and the device token live
  in each unit's NVS flash and in gitignored files, never in the
  repo.

## Known gaps (honest list)

1. **TLS is encrypted but not authenticated.** The firmware uses
   setInsecure(): it does not verify the server's certificate.
   A passive listener sees nothing, but an active man-in-the-
   middle on the network path could impersonate the server.
   This is the largest real gap.
2. **One shared token.** If the token leaks (a unit's flash is
   readable with physical access and a USB cable), every unit
   is impersonable and there is no way to revoke just one.
3. **Firmware is hashed, not signed.** The SHA-256 in the
   manifest stops corruption, but whoever controls the manifest
   controls the hash, so it does not stop a malicious image.
   The real fix is a signature the unit checks against a public
   key baked into the firmware.
4. **Email commands trust the From address** - closed on the
   afp-security-hardening branch: the processor now checks SES's
   SPF/DKIM verdicts (see Email commands above). Residual: a
   sender domain with no SPF and no DKIM at all can never pass,
   so its mail is refused once SES stamps a verdict.

## Upgrade path, cheapest first

1. **Verify TLS.** Load the Amazon root CA in the firmware and
   drop setInsecure(). Pin the CA root, never the leaf cert, so
   routine cert rotation cannot strand a unit. Ship via canary
   and verify on a local unit before any remote unit depends on
   it: a bad change here breaks sync until a USB reflash.
2. **Per-device tokens.** Provisioning already talks to each
   unit individually; give each its own token, store the mapping
   in the device records the sync Lambda already reads, and a
   leaked token then compromises one frame and can be revoked
   alone.
3. **Sign firmware.** publish_firmware.py signs the image with a
   private key that stays on the maintainer's machine; the unit
   verifies an ECDSA/RSA signature with an embedded public key
   before applying. Closes gap 3 completely.
4. **Check the SES authentication verdicts** in the processor
   and refuse commands from mail that fails SPF/DKIM alignment
   for its claimed sender. Small change, closes most of gap 4.

## The per-frame keypair idea (sketch)

Each unit generates an ECDSA P-256 keypair on-device at
provisioning time (the ESP32's mbedTLS can do this), keeps the
private key in NVS, and registers the public key with the server
against its unit id. Instead of sending a bearer token, the unit
signs each request (method, path, timestamp, body hash) and the
sync Lambda verifies the signature against the registered key.
Nothing reusable ever crosses the wire, so there is no token to
leak or replay beyond a short timestamp window.

Honest limits: the private key still sits in flash, so this
defends against network attackers, not someone with the unit and
a cable. It is also the most complex option here by a wide
margin (enrolment flow, clock dependence, signature plumbing in
two codebases). Steps 1-3 above get nearly all of the practical
security for a fraction of the work. This one is the "do it
because it is the right shape and it is fun" option, which on a
hobby project is a legitimate reason, just not a necessary one.
