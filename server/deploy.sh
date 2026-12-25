#!/bin/sh
# Fridge Album backend deploy - run from this directory on the Neo.
# Prereqs: aws configure done (region us-west-2), credentials for your AWS account.
set -e
export PATH="$HOME/Library/Python/3.9/bin:$PATH"
STACK=fridge-album

# Personal config lives in .env (gitignored) - see SETUP.md.
# Required there: ALBUM_DOMAIN, ALBUM_ADDRESS, ALLOWLIST. Optional: REGION, DEVICE_TOKEN.
if [ -f .env ]; then
  set -a; . ./.env; set +a
fi
REGION=${REGION:-us-west-2}
: "${ALBUM_DOMAIN:?Set ALBUM_DOMAIN in .env (see SETUP.md)}"
: "${ALBUM_ADDRESS:?Set ALBUM_ADDRESS in .env (see SETUP.md)}"
: "${ALLOWLIST:?Set ALLOWLIST in .env (see SETUP.md)}"

# 1. Build the processor package: app.py + Pillow (Lambda arm64 / py3.12 wheels)
rm -rf build
mkdir -p build/processor build/sync
cp src/processor/app.py build/processor/
cp src/sync/app.py build/sync/
# The config registry is shared by both Lambdas (single source of
# truth at server/album_config.py; copied into each package).
cp album_config.py build/processor/
cp album_config.py build/sync/
# The people-file logic (groups, shares, validation) is shared too.
cp households_lib.py build/processor/
cp households_lib.py build/sync/
python3 -m pip install \
  --platform manylinux2014_aarch64 --implementation cp --python-version 3.12 \
  --only-binary=:all: --target build/processor Pillow

# 2. Package + deploy the stack
ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
DEPLOY_BUCKET="fridge-album-deploy-$ACCOUNT_ID"
aws s3api create-bucket --bucket "$DEPLOY_BUCKET" --region $REGION \
  --create-bucket-configuration LocationConstraint=$REGION 2>/dev/null || true
aws cloudformation package \
  --template-file template.yaml \
  --s3-bucket "$DEPLOY_BUCKET" \
  --output-template-file build/packaged.yaml \
  --region $REGION

if [ -z "$DEVICE_TOKEN" ] && [ -f .device-token ]; then
  DEVICE_TOKEN=$(cat .device-token)
fi
if [ -z "$DEVICE_TOKEN" ]; then
  DEVICE_TOKEN=$(python3 -c "import secrets; print(secrets.token_urlsafe(24))")
  # Owner-only file, and the value is never echoed: terminal
  # scrollback, screen shares and CI logs are where secrets leak.
  (umask 077; echo "$DEVICE_TOKEN" > .device-token)
  echo "Generated a device token and saved it to server/.device-token (owner-only; the fridges need it)"
fi
aws cloudformation deploy \
  --template-file build/packaged.yaml \
  --stack-name $STACK \
  --capabilities CAPABILITY_IAM \
  --region $REGION \
  --parameter-overrides AlbumDomain="$ALBUM_DOMAIN" AlbumAddress="$ALBUM_ADDRESS" Allowlist="$ALLOWLIST" Admins="$ADMINS" DeviceToken="$DEVICE_TOKEN"

# 2b. Households file (groups, households, people, roles, photo
# slots, unit assignments, Wi-Fi): personal data, gitignored like
# .env, uploaded as a bucket object the backend reads. Validated
# first - errors stop the deploy, warnings print. The uploaded copy
# has Wi-Fi passwords stripped: the backend never needs them, they
# only live in this local file (provisioning reads it here).
# Absent file = the album runs on the ALLOWLIST/ADMINS env vars alone.
if [ -f households.json ]; then
  python3 ../tools/validate_households.py households.json
  BUCKET_NAME=$(aws cloudformation describe-stacks --stack-name $STACK --region $REGION \
    --query "Stacks[0].Outputs[?OutputKey=='BucketName'].OutputValue" --output text)
  # Private temp file (mktemp is owner-only), not a fixed /tmp path:
  # the stripped copy still holds people's names and addresses.
  HH_UPLOAD=$(mktemp "${TMPDIR:-/tmp}/fridge-households.XXXXXX")
  export HH_UPLOAD
  python3 - << 'PYEOF'
import json
data = json.load(open("households.json"))
def strip_wifi(hh):
    wifi = hh.get("wifi")
    if isinstance(wifi, dict):
        hh["wifi"] = {"ssid": wifi.get("ssid", "")}
for g in data.get("groups", []):
    for hh in g.get("households", []):
        strip_wifi(hh)
for hh in data.get("households", []):
    strip_wifi(hh)
import os
json.dump(data, open(os.environ["HH_UPLOAD"], "w"), indent=1)
PYEOF
  aws s3 cp "$HH_UPLOAD" "s3://$BUCKET_NAME/config/households.json" --region $REGION
  rm -f "$HH_UPLOAD"
  echo "Uploaded households.json (Wi-Fi passwords stripped) to s3://$BUCKET_NAME/config/households.json"
else
  echo "No households.json - env allowlist only (see households.example.json)."
fi

# 3. Activate the SES receipt rule set (only one can be active per region)
aws ses set-active-receipt-rule-set --rule-set-name fridge-album --region $REGION

# 4. Show what DNS needs at your registrar
aws cloudformation describe-stacks --stack-name $STACK --region $REGION \
  --query "Stacks[0].Outputs" --output table
echo
echo "At your registrar, for $ALBUM_DOMAIN add:"
echo "  - the MX record and 3 DKIM CNAME records from the outputs above"
echo "  - check SES console: if the identity asks for a _amazonses TXT token, add that too"
echo "  - recommended: a DMARC TXT record at _dmarc.$ALBUM_DOMAIN (see SETUP.md step 6)"
