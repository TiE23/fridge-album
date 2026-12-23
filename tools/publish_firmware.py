#!/usr/bin/env python3
"""Publish a firmware build to an OTA channel.

    python3 tools/publish_firmware.py --channel canary [--version 1.1.0] [--skip-build]

Builds the wifi firmware, uploads the binary to the album bucket
under firmware/<version>/, and records {version, key, size, sha256}
for the channel on the album's meta record. Units on that channel
(config: firmware_channel) see the offer in their next manifest and
fetch the binary through the sync API (GET /firmware/<channel>),
which hands out a short-lived signed URL. Nothing is public.

Publishing to 'stable' is how a canary-proven build graduates; there
is no automatic promotion, on purpose. See docs/OTA.md.
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AWS = os.path.expanduser("~/Library/Python/3.9/bin/aws")
PIO = os.path.expanduser("~/Library/Python/3.9/bin/pio")
REGION = "us-west-2"
TABLE = "fridge-album"


def aws(*args, parse_json=True):
    out = subprocess.run([AWS, *args, "--region", REGION],
                         capture_output=True, text=True)
    if out.returncode != 0:
        sys.exit(f"aws {' '.join(args[:3])} failed: {out.stderr.strip()}")
    return json.loads(out.stdout) if parse_json else out.stdout


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", choices=["canary", "stable"], required=True)
    ap.add_argument("--version", default=None)
    ap.add_argument("--skip-build", action="store_true")
    args = ap.parse_args()

    version = args.version
    if not version:
        src = open(os.path.join(REPO, "src", "wifi_main.cpp")).read()
        m = re.search(r'#define FW_VERSION "([^"]+)"', src)
        if not m:
            sys.exit("Could not find FW_VERSION in src/wifi_main.cpp; pass --version.")
        version = m.group(1)

    if not args.skip_build:
        env = dict(os.environ, PATH=os.path.expanduser("~/Library/Python/3.9/bin") + ":" + os.environ["PATH"])
        r = subprocess.run([PIO, "run", "-e", "wifi"], cwd=REPO, env=env)
        if r.returncode != 0:
            sys.exit("Build failed.")

    bin_path = os.path.join(REPO, ".pio", "build", "wifi", "firmware.bin")
    data = open(bin_path, "rb").read()
    sha = hashlib.sha256(data).hexdigest()
    key = f"firmware/{version}/firmware.bin"

    stacks = aws("cloudformation", "describe-stacks", "--stack-name", "fridge-album")
    outputs = {o["OutputKey"]: o["OutputValue"] for o in stacks["Stacks"][0]["Outputs"]}
    bucket = outputs["BucketName"]

    aws("s3", "cp", bin_path, f"s3://{bucket}/{key}", parse_json=False)
    print(f"Uploaded s3://{bucket}/{key} ({len(data)} bytes, sha256 {sha[:16]}...)")

    item = aws("dynamodb", "get-item", "--table-name", TABLE,
               "--key", json.dumps({"id": {"N": "0"}})).get("Item", {})
    try:
        firmware = json.loads(item.get("firmware", {}).get("S", "{}"))
    except Exception:
        firmware = {}
    firmware[args.channel] = {"version": version, "key": key, "size": len(data), "sha256": sha}
    aws("dynamodb", "update-item", "--table-name", TABLE,
        "--key", json.dumps({"id": {"N": "0"}}),
        "--update-expression", "SET firmware = :f",
        "--expression-attribute-values", json.dumps({":f": {"S": json.dumps(firmware)}}),
        parse_json=False)
    print(f"Channel '{args.channel}' now offers firmware {version}.")
    print("Units on that channel pick it up at their next sync (subject to their firmware_update setting).")


if __name__ == "__main__":
    main()
