# Fridge Album backend - setup guide

Everything here is written so anyone can reproduce this project with
their own AWS account, their own domain, and their own rules. No
personal values live in the code: your domain, album address, and
allowlist go in a local `.env` file that is never committed.

You need: an AWS account, a domain at any registrar where you can edit
DNS, and a computer with Python 3.9+ for the AWS CLI.

## 1. Make the AWS account safe first

Do this once, signed in as the account root user:

- Enable MFA on the root user (authenticator app). Root should never
  have access keys; check IAM > Dashboard and confirm "Root user has
  no active access keys".
- While you are there, delete access keys on any old IAM users you no
  longer use. Unused-but-active keys are the classic way hobby accounts
  get compromised years later.

## 2. Create a dedicated IAM user for this project

The fridge gets its own user, so its key can do nothing outside this
project and can be revoked without touching anything else.

1. Take `iam-policy.example.json` from this folder and replace every
   `ACCOUNT_ID` with your own 12-digit account ID (and the region, if
   you are not using us-west-2).
2. IAM > Policies > Create policy > JSON: paste the file, name the
   policy `fridge-album-deploy`, create it.
3. IAM > Users > Create user: name it `fridge-album`, do NOT enable
   console access. Attach the `fridge-album-deploy` policy directly.
4. On the new user: Security credentials > Create access key >
   Command Line Interface. Save the key ID and secret somewhere safe;
   the secret is shown once.

Note: SES receipt rule sets and API Gateway APIs are created at the
account/collection level, so a few SES creation actions in the policy
are on `*`. Everything else is scoped to `fridge-album-*` resources in
one region.

## 3. Configure the CLI

```
pip install --user awscli
aws configure
```

Use the fridge-album user's key. Default region: `us-west-2` (it must
be a region where SES can receive email: us-east-1, us-east-2,
us-west-1, us-west-2, and several others; the whole stack lives in the
SES region).

## 4. Write your local config

Two files in this `server/` folder hold YOUR values. Both start from
an example file in the repo; both real files are gitignored, so your
names, addresses and domains never enter the repo. The example values
are fake placeholders - never use them literally.

| File you create | Copy from | Required? | What it holds |
| --- | --- | --- | --- |
| `.env` | `.env.example` | yes | Your album domain/address, who may use the album, admins |
| `households.json` | `households.example.json` | optional | Named households, their people and roles, and each household's photo slots |
| `.device-token` | (created by deploy.sh) | automatic | The shared secret your fridge units present to the sync API (treat it like a password; `tools/provision.py --per-device-token` gives a unit its own token instead) |

One more, over in `tools/`: `wifi.local.env` (copy from
`tools/wifi.local.env.example`) can hold a Wi-Fi network name and
password so provisioning a unit does not prompt for them. Optional,
gitignored, and only ever read on your own computer.


Copy `.env.example` to `.env` (gitignored) and
fill in your own values:

```
ALBUM_DOMAIN=album.example.com        # a subdomain of a domain you own
ALBUM_ADDRESS=fridge@album.example.com
ALLOWLIST=you@example.com, family@example.org
ADMINS=you@example.com
```

## Roles: admins and users

Two levels, both just lists in your `.env`:

- **Users** (ALLOWLIST) can add photos and manage their own: remove,
  pin, caption, and restore only photos they uploaded.
- **Admins** (ADMINS) can modify or remove anyone's photos and are the
  only ones who can wipe the whole album (`clear` / `clear confirm`).

Admins follow the same quota as everyone else by default: 3 photos per
email, and the same 36-photo album. If you want the admin to be greedy,
set `ADMIN_MAX_PER_EMAIL` higher in `.env`; it only ever applies to
admins. Add more admins by extending the ADMINS list and redeploying.

Pick any address shape you like; the album subdomain keeps the album's
mail separate from anything at your apex.

## Groups, households and people

The album is organized Group > Household > User:

- A **group** is a separate album: its own photo pool (36 by
  default), its own households, its own frames. Host several
  families on one backend and one email address; each group only
  ever sees its own photos.
- A **household** is one home inside a group: its people, its Wi-Fi,
  its frame(s). A frame belongs to exactly one household.
- A **user** is a person (an email address) in a household, with a
  role: `admin` or `user`. A person can belong to households in
  several groups at once.

All of it lives in one file you maintain, `households.json`:

1. Copy `households.example.json` to `households.json` - exactly
   that name, in this same `server/` folder. (The example's names,
   addresses and passwords are fake; replace all of them.)
2. Edit in your groups, households, people, roles, unit MACs and
   Wi-Fi.
3. Run `./deploy.sh`. It validates the file first
   (`tools/validate_households.py` - errors stop the deploy,
   warnings print), then uploads it with Wi-Fi passwords stripped:
   the backend never sees them. `tools/provision.py` reads the
   Wi-Fi from your local file when setting up a unit.

How the pieces behave:

- **Slots.** Each group has a pool of `album_size` photos (36).
  A household with an explicit `slots` keeps it; households without
  one split the rest evenly, remainders going one each to the first
  households in file order (36 across 5 households is 8,7,7,7,7).
  When a household goes over its share, its OWN oldest unpinned
  photo is evicted; other households and groups are never touched.
  A photo counts against the household of whoever emailed it.
- **Rights.** Members can remove, pin, caption and restore any
  photo from their own household; group admins can manage the whole
  group; `clear` wipes only the group it is sent to.
- **Routing.** One email address serves every group. Start the
  subject with a group name (`River Cousins: ls`) or put `group <name>` as
  the first body line to aim an email. No selector means the
  sender's default group (a membership marked `"default": true`,
  or their only group). Someone in several groups with no default
  and no selector gets a reply asking which group - nothing is
  filed into the wrong album.
- **Units.** A household's `units` list holds its frames' MAC
  addresses; that assignment is how a frame knows which group's
  album to show. Each group's frames, previews, originals and
  manifest live under `groups/<name>/` in the bucket.
- **The file ADDS to the `.env` lists**: ALLOWLIST/ADMINS keep
  working, the album runs fine with no file at all (one simple
  album), and an env admin can never be locked out by a bad file.
- The `who` command lists the routed group's households, people,
  roles and slot usage, plus any quota warnings for that group.

## 5. Deploy

```
./deploy.sh
```

This builds the Lambda package (Pillow bundled for arm64), creates a
deployment bucket, deploys the one CloudFormation stack, activates the
SES receipt rule set, and prints the DNS records to add. It also
generates a device token for the fridge units and saves it to
`.device-token` (gitignored).

## 6. DNS at your registrar

Add, for your ALBUM_DOMAIN, from the stack outputs:

- 1 MX record pointing at the SES inbound endpoint for your region
- 3 CNAME records for DKIM (names and values are in the outputs)

Recommended, one more TXT record: a DMARC policy for the album
domain, so nobody can send convincing mail *as* your album address
(replies to your family come from it). SES signs everything it
sends for ALBUM_DOMAIN with the DKIM keys above, so a strict policy
is safe:

```
_dmarc.album.example.com  TXT  "v=DMARC1; p=reject"
```

(use your own ALBUM_DOMAIN in place of the example; add
`; rua=mailto:you@example.com` if you want aggregate reports).

Nothing else at your domain changes: DNS hosting stays at your
registrar, apex records are untouched, MX and A records are
independent. SES verifies the identity once the CNAMEs resolve, which
can take a few minutes.

## 7. SES sending limits

New SES accounts send from the sandbox: replies only reach verified
email addresses. Either verify your family addresses in the SES
console, or request production access (SES > Account dashboard >
Request production access; free, usually answered within a day).

What production access does and does not change: it lets the album
reply to any address, but the processor only ever replies to
senders on your allowlist / people file (everyone else is dropped
silently), so it does not turn the album into an open relay. It
does put your AWS account's sending reputation behind the album's
replies, so keep the allowlist to people you know. Staying in the
sandbox and verifying a handful of family addresses is a perfectly
good permanent choice.

Who counts as a sender: mail claiming an allowlisted address must
pass SPF or DKIM aligned with that address's domain (SES checks;
the processor reads its verdict). Mainstream providers (Gmail,
iCloud, Outlook, most company mail) always pass. A family member
sending from a self-run domain with neither SPF nor DKIM set up
will be ignored until that domain publishes one of them. See
docs/SECURITY.md.

## Keeping the secrets secret

- `server/.device-token` is the key the fridges use to reach the
  sync API. deploy.sh creates it owner-only and never prints it;
  do not paste it into issues, chats or screenshots. If it leaks,
  delete the file, redeploy (a new one is generated) and
  re-provision every unit. Per-unit tokens
  (`tools/provision.py --per-device-token`) limit a leak to one
  unit.
- `server/.env`, `server/households.json` and
  `tools/wifi.local.env` hold personal data (and Wi-Fi passwords);
  keep them owner-only (`chmod 600`) on shared machines.
- Never commit any of them; `.gitignore` already excludes them.

## 8. Test

Email a photo to your album address from an allowlisted address. Then:

```
aws s3 ls s3://fridge-album-<your-account-id>/
aws s3 cp s3://fridge-album-<your-account-id>/manifest.json -
```

You should see the photo in the manifest. Email `help` or `ls` to the
album address to exercise the commands.

## Changing the rules

Everything about behavior is in `src/processor/app.py`: the album size
(36), photos per email (3), the command set, eviction policy (oldest
unpinned first), and the 7-day trash. Change them to taste; they are
your fridges. Redeploy with `./deploy.sh` after any change.

## Tearing it down

Delete the `fridge-album` CloudFormation stack and the
`fridge-album-deploy-<account-id>` bucket, then delete the IAM user.
That is everything.
