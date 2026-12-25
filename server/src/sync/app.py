"""Fridge Album sync endpoint for the fridge units.

Behind API Gateway (HTTP API). The unit sends its device token in the
x-device-token header and its unit id (MAC address) in x-device-id.

  GET  /manifest     -> manifest.json, with the config block merged
                        for this unit (album config + its overrides)
  GET  /frame/{id}   -> 302 redirect to a short-lived presigned S3 URL
                        for the photo's packed frame; also records
                        last_shown_at for the eviction policy
  POST /checkin      -> unit telemetry {fw, config_version,
                        current_photo, battery_mv}; stored as
                        devices/<unit-id>.json (overrides preserved)

Anything else, or a bad token, gets a 401/404.

Authentication: a request is accepted when x-device-token matches
the shared DEVICE_TOKEN, OR the "token" field on that unit's own
device record (devices/<unit-id>.json, written by
tools/provision.py). Records without a token field, and unknown
unit ids, behave exactly as before: shared token only. The shared
token is never disabled here; retiring it is a separate decision.

Unit ids must look like a MAC address (any case; stored lowercase)
or be absent. Anything else gets a 400 before any storage access.
"""

import hmac
import json
import os
import re
import sys
from datetime import datetime, timezone

import boto3

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    from album_config import from_store as config_from_store, merge_device as config_merge_device
except Exception:  # config merge is best-effort; never break sync over it
    config_from_store = None
    config_merge_device = None
try:
    from households_lib import normalize as hh_normalize, unit_assignment as hh_unit_assignment
except Exception:  # group routing is best-effort too
    hh_normalize = None
    hh_unit_assignment = None

BUCKET = os.environ.get("BUCKET", "")
TABLE = os.environ.get("TABLE", "")
DEVICE_TOKEN = os.environ.get("DEVICE_TOKEN", "")

_s3 = _ddb = None


def s3():
    global _s3
    if _s3 is None:
        _s3 = boto3.client("s3")
    return _s3


def table():
    global _ddb
    if _ddb is None:
        _ddb = boto3.resource("dynamodb").Table(TABLE)
    return _ddb


# A MAC as the firmware sends it (WiFi.macAddress(): "44:1D:64:8C:11:4C"),
# matched after the strip().lower() the handler has always applied.
DEVICE_ID_RE = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")


def valid_device_id(device_id: str) -> bool:
    """Empty is valid (no id: shared album manifest, as always)."""
    return device_id == "" or bool(DEVICE_ID_RE.match(device_id))


def _token_eq(presented, expected) -> bool:
    if not isinstance(expected, str) or not expected or not isinstance(presented, str):
        return False
    return hmac.compare_digest(presented.encode(), expected.encode())


def authenticated(presented: str, device_id: str) -> bool:
    if _token_eq(presented, DEVICE_TOKEN):
        return True
    # Per-device token: only for a well-formed id, so a garbage id
    # never reaches S3. No record / no "token" field -> no match.
    if device_id and valid_device_id(device_id):
        return _token_eq(presented, device_record(device_id).get("token"))
    return False


def device_record(device_id: str) -> dict:
    device_id = device_id.strip().lower()  # MAC case differs by sender; records are keyed lowercase
    try:
        obj = s3().get_object(Bucket=BUCKET, Key=f"devices/{device_id}.json")
        return json.loads(obj["Body"].read())
    except Exception:
        return {}


def unit_assignment(device_id: str):
    """(group, household) for a unit from the people file's units
    lists, or ("", "") when the unit is not assigned anywhere."""
    if not device_id or hh_normalize is None:
        return "", ""
    try:
        raw = s3().get_object(Bucket=BUCKET, Key="config/households.json")["Body"].read()
        groups = hh_normalize(json.loads(raw))
        return hh_unit_assignment(groups).get(device_id, ("", ""))
    except Exception:
        return "", ""


def get_manifest(device_id: str) -> dict:
    group, household = unit_assignment(device_id)
    manifest = None
    if group:
        try:
            obj = s3().get_object(Bucket=BUCKET, Key=f"groups/{group}/manifest.json")
            manifest = json.loads(obj["Body"].read())
        except Exception:
            manifest = None
    if manifest is None:
        try:
            obj = s3().get_object(Bucket=BUCKET, Key="manifest.json")
            manifest = json.loads(obj["Body"].read())
        except Exception:
            # No manifest anywhere yet (fresh or wiped album): serve a
            # valid empty one so the unit shows "album is empty"
            # instead of a sync error.
            manifest = {"version": 0, "group": group, "orientation": "landscape",
                        "width": 400, "height": 300, "count": 0,
                        "config_version": 0, "config": {}, "firmware": {}, "photos": []}
    if device_id and config_merge_device is not None:
        try:
            rec = device_record(device_id)
            album_cfg = config_from_store(None)
            album_cfg.update(manifest.get("config") or {})
            merged = config_merge_device(album_cfg, rec.get("overrides"))
            manifest["config"] = merged
            manifest["device"] = {"id": device_id, "name": merged.get("device_name") or rec.get("name", ""),
                                  "group": group, "household": household}
        except Exception:
            pass
    # Firmware offers are overlaid from the meta item at serve
    # time: publishing a build updates meta immediately, while
    # the manifest files in S3 only learn about it at the next
    # processor rebuild. Without this overlay a freshly published
    # build stays invisible and a stale one keeps being offered.
    try:
        meta = table().get_item(Key={"id": 0}).get("Item", {})
        raw_fw = meta.get("firmware")
        if raw_fw:
            fw = json.loads(raw_fw) if isinstance(raw_fw, str) else raw_fw
            if isinstance(fw, dict) and fw:
                manifest["firmware"] = fw
    except Exception:
        pass
    return manifest


def handler(event, context):
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    device_id = (headers.get("x-device-id") or "").strip().lower()
    if not authenticated(headers.get("x-device-token") or "", device_id):
        return {"statusCode": 401, "body": "bad device token"}
    if not valid_device_id(device_id):
        return {"statusCode": 400, "body": "bad x-device-id"}
    path = event.get("rawPath", "")
    method = (event.get("requestContext", {}).get("http", {}) or {}).get("method", "")

    if path == "/manifest":
        manifest = get_manifest(device_id)
        return {
            "statusCode": 200,
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps(manifest),
        }
    if path.startswith("/frame/"):
        pid = path.rsplit("/", 1)[-1]
        if not pid.isdigit():
            return {"statusCode": 400, "body": "bad id"}
        manifest = get_manifest(device_id)
        key = next((p["key"] for p in manifest.get("photos", []) if p["id"] == int(pid)), None)
        if not key:
            return {"statusCode": 404, "body": "no such photo"}
        if TABLE:
            try:
                table().update_item(
                    Key={"id": int(pid)},
                    UpdateExpression="SET last_shown_at = :t",
                    ExpressionAttributeValues={":t": datetime.now(timezone.utc).isoformat(timespec="seconds")},
                )
            except Exception:
                pass
        url = s3().generate_presigned_url(
            "get_object",
            Params={"Bucket": BUCKET, "Key": key},
            ExpiresIn=600,
        )
        return {"statusCode": 302, "headers": {"Location": url}, "body": ""}
    if path.startswith("/firmware/"):
        channel = path.rsplit("/", 1)[-1]
        manifest = get_manifest(device_id)
        entry = (manifest.get("firmware") or {}).get(channel) or {}
        key = entry.get("key")
        if not key:
            return {"statusCode": 404, "body": "no firmware on that channel"}
        url = s3().generate_presigned_url(
            "get_object",
            Params={"Bucket": BUCKET, "Key": key},
            ExpiresIn=900,
        )
        return {"statusCode": 302, "headers": {"Location": url}, "body": ""}
    if path == "/checkin" and method == "POST":
        if not device_id:
            return {"statusCode": 400, "body": "missing x-device-id"}
        try:
            payload = json.loads(event.get("body") or "{}")
        except Exception:
            return {"statusCode": 400, "body": "bad json"}
        if not isinstance(payload, dict):
            return {"statusCode": 400, "body": "check-in body must be a JSON object"}
        rec = device_record(device_id)
        rec.update({
            "device": device_id,
            "last_seen": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "fw": str(payload.get("fw", rec.get("fw", ""))),
            "config_version": payload.get("config_version", rec.get("config_version")),
            "current_photo": payload.get("current_photo", rec.get("current_photo")),
            "battery_mv": payload.get("battery_mv", rec.get("battery_mv")),
        })
        if payload.get("name"):
            rec["name"] = str(payload["name"])
        s3().put_object(Bucket=BUCKET, Key=f"devices/{device_id}.json",
                        Body=json.dumps(rec).encode(), ContentType="application/json")
        return {"statusCode": 200, "headers": {"Content-Type": "application/json"},
                "body": json.dumps({"ok": True})}
    return {"statusCode": 404, "body": "not found"}
