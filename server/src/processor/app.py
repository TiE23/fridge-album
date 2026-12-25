"""Fridge Album email processor.

Triggered by S3 events when SES receipt rules drop a raw email into the
bucket under inbox/. One Lambda does the whole job:

  * sender allowlist check (ALLOWLIST env var, comma separated)
  * photo attachments -> convert to a packed 400x300 4-color frame
    (same pipeline as tools/convert_image.py), store in S3, register
    in DynamoDB with a permanent monotonic ID
  * text commands when there are no photos:
        ls / list            album listing + collage reply
        rm 3, 5              remove photos (uploader is notified by reply-all logic v2; v1: reply to sender)
        pin 3 / unpin 3      pinned photos survive FIFO eviction
        caption 3 <text>     set a caption
        restore 3            bring back a removed photo (kept 7 days in trash/)
        who 3                who added photo 3, when
        help                 this list
  * album capped at 36 photos; the 37th evicts the oldest unpinned
  * after every change, manifest.json is rebuilt in the bucket root;
    the fridges sync from it

Replies are sent with SES from ALBUM_ADDRESS. While the SES account is
in the sandbox, replies only deliver to verified addresses.
"""

from __future__ import annotations

import base64
import hashlib
import html as html_lib
import sys
import io
import json
import os
import re
import time
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser

try:
    import boto3
    from boto3.dynamodb.conditions import Attr
except Exception:  # local unit tests stub boto3 before import
    boto3 = None

from PIL import Image, ImageDraw, ImageEnhance, ImageFont, ImageOps

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from album_config import SPEC as CONFIG_SPEC, IMAGE_KEYS as CONFIG_IMAGE_KEYS
from album_config import defaults as config_defaults, from_store as config_from_store
from album_config import merge_device as config_merge_device, parse_value as config_parse
from album_config import format_value as config_format, listing as config_listing
from households_lib import normalize as hh_normalize, memberships as hh_memberships
from households_lib import compute_shares as hh_compute_shares, find_group as hh_find_group
from households_lib import group_names as hh_group_names, validate as hh_validate

BUCKET = os.environ.get("BUCKET", "")
TABLE = os.environ.get("TABLE", "")
ALBUM_ADDRESS = os.environ.get("ALBUM_ADDRESS", "fridge@album.example.com")
ALLOWLIST = {a.strip().lower() for a in os.environ.get("ALLOWLIST", "").split(",") if a.strip()}
ADMINS = {a.strip().lower() for a in os.environ.get("ADMINS", "").split(",") if a.strip()}
ALLOWED = ALLOWLIST | ADMINS
MAX_PHOTOS = 36
MAX_PER_EMAIL = 3


# ------------------------------------------------- groups & households
# Optional people file at config/households.json in the bucket
# (uploaded by deploy.sh from the gitignored server/households.json;
# format in server/households.example.json). Hierarchy:
# Group > Household > User. A group is a separate album with its own
# photo pool, households and frames; a household is one home in it;
# a user can belong to households in several groups. Pure file logic
# lives in households_lib (shared with the validator and the tests).
# The file ADDS people and roles; the ALLOWLIST/ADMINS env vars stay
# in force as the bootstrap, so the album works with no file at all
# (one implicit album, group "") and an env admin can never be
# locked out by a bad file.
HOUSEHOLDS_KEY = "config/households.json"


def load_households():
    """The parsed people file, or None when none is configured."""
    try:
        raw = s3().get_object(Bucket=BUCKET, Key=HOUSEHOLDS_KEY)["Body"].read()
        data = json.loads(raw)
        if isinstance(data, dict) and hh_normalize(data):
            return data
    except Exception:
        pass
    return None


def get_groups() -> list:
    return hh_normalize(load_households())


def sender_memberships(sender: str) -> list:
    return hh_memberships(get_groups(), sender)


def sender_profile(sender: str, group: str = ""):
    """The sender's membership in `group` (or their first membership),
    as {'group', 'household', 'role', 'name'}; None if not a member."""
    mems = sender_memberships(sender)
    if not mems:
        return None
    if group:
        for m in mems:
            if m["group"] == group:
                return m
        return None
    return mems[0]


def household_of(sender: str, group: str = "") -> str:
    prof = sender_profile(sender, group)
    return prof["household"] if prof else ""


def group_households(group: str) -> list:
    g = hh_find_group(get_groups(), group)
    return g["households"] if g else []


def group_shares(group: str, cfg: dict) -> dict:
    """{household: slots} for a group, per households_lib: explicit
    quotas kept, the rest of the pool split evenly."""
    return hh_compute_shares(group_households(group),
                             int(cfg.get("album_size", MAX_PHOTOS)))


def is_allowed(sender: str) -> bool:
    return sender in ALLOWED or bool(sender_memberships(sender))


def admin_addresses(group: str = "") -> set:
    """Env admins plus the file's admins (of one group, or of all
    groups when no group is named)."""
    out = set(ADMINS)
    for m_group in ([group] if group else hh_group_names(get_groups())):
        g = hh_find_group(get_groups(), m_group)
        if not g:
            continue
        for hh in g["households"]:
            for m in hh.get("members") or []:
                if (m.get("role") or "user").strip().lower() == "admin" and m.get("email"):
                    out.add(m["email"].strip().lower())
    return out


def item_group(item: dict) -> str:
    """The group a photo belongs to: the value stamped when it was
    added, falling back to the first configured group (photos from
    before groups existed), else "" for the implicit single album."""
    g = item.get("group")
    if g:
        return g
    names = hh_group_names(get_groups())
    return names[0] if names else ""


def item_household(item: dict) -> str:
    """The household a photo counts against: the value stamped when
    it was added, falling back to the uploader's household in the
    photo's group."""
    return item.get("household") or household_of(item.get("uploader", ""), item_group(item))


def display_name(email: str) -> str:
    """How a person is shown wherever the album says who shared
    something: their name from the people file when they have one
    (email addresses are ugly on a fridge), else the address itself."""
    prof = sender_profile(email)
    if prof and prof.get("name"):
        return prof["name"]
    return email


def is_admin(sender: str, group: str = "") -> bool:
    """Env admins are admins everywhere. File admins are admins in
    their group (or in any group, when no group is named)."""
    if sender in ADMINS:
        return True
    prof = sender_profile(sender, group)
    if prof:
        return prof.get("role") == "admin"
    if not group:
        return any(m.get("role") == "admin" for m in sender_memberships(sender))
    return False


def upload_limit(sender: str) -> int:
    """Per-email attachment ceiling for members and admins alike.
    Deliberately NOT a quota (a deliberate design decision): the household's slot
    share is the real limit, enforced as photos arrive. This just
    keeps one email from being absurd; its default is the largest
    album there is."""
    return int(get_config().get("photos_per_email", MAX_PER_EMAIL))


def resolve_route(sender: str, selector: str | None = None) -> dict:
    """Which group an email from this sender acts on.

    Returns {"group", "household", "role", "name"} or {"error": ...}
    with error "not_member" (selector names a group the sender is not
    in) or "ambiguous" (several memberships, no default, no selector;
    the caller replies asking which group)."""
    groups = get_groups()
    mems = sender_memberships(sender)
    if selector:
        g = hh_find_group(groups, selector)
        if g is not None:
            for m in mems:
                if m["group"] == g["name"]:
                    return {"group": g["name"], "household": m["household"],
                            "role": m["role"], "name": m["name"]}
            if sender in ADMINS:
                return {"group": g["name"], "household": "", "role": "admin", "name": ""}
            return {"error": "not_member", "group": g["name"]}
        # Unknown group name: not a selector at all (maybe a caption).
    if not groups:
        prof = mems[0] if mems else None
        return {"group": "", "household": prof["household"] if prof else "",
                "role": "admin" if sender in ADMINS else "user",
                "name": prof["name"] if prof else ""}
    if len(mems) == 1:
        m = mems[0]
        return {"group": m["group"], "household": m["household"],
                "role": m["role"], "name": m["name"]}
    if len(mems) > 1:
        defaults = [m for m in mems if m.get("default")]
        if len(defaults) == 1:
            m = defaults[0]
            return {"group": m["group"], "household": m["household"],
                    "role": m["role"], "name": m["name"]}
        return {"error": "ambiguous", "memberships": mems}
    # No memberships: an env-only sender lands in the first group.
    first = groups[0]["name"]
    return {"group": first, "household": "",
            "role": "admin" if sender in ADMINS else "user", "name": ""}


def extract_selector(subject: str, body_text: str, groups: list):
    """Pull a group selector out of an email: a subject starting with
    '<Group>:' or a first body line 'group <name>'. Returns
    (group_name_or_None, subject, body_text) with the selector
    stripped from whichever place it was found."""
    names = sorted(hh_group_names(groups), key=len, reverse=True)
    s = subject or ""
    for n in names:
        m = re.match(rf"(?i)^\s*{re.escape(n)}\s*:\s*(.*)$", s)
        if m:
            return n, m.group(1), body_text
    lines = (body_text or "").splitlines()
    for i, line in enumerate(lines):
        if not line.strip():
            continue
        m = re.match(r"(?i)^\s*group\s+(.+?)\s*$", line)
        if m:
            g = hh_find_group(groups, m.group(1))
            if g is not None:
                lines[i] = ""
                return g["name"], s, "\n".join(lines)
        break
    return None, subject, body_text


def can_modify(item: dict, sender: str, route: dict | None = None) -> bool:
    """Admins manage any photo in their group; users manage their own
    household's photos (any member's) and their own. Photos in other
    groups are out of reach (the caller checks the group first)."""
    if item.get("uploader", "") == sender:
        return True
    if route is not None:
        if route.get("role") == "admin" or sender in ADMINS:
            return True
        mine = route.get("household", "")
    else:
        if is_admin(sender, item_group(item)):
            return True
        mine = household_of(sender, item_group(item))
    return bool(mine) and item_household(item) == mine

_s3 = _ddb = _ses = None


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


def ses():
    global _ses
    if _ses is None:
        _ses = boto3.client("ses")
    return _ses


# ---------------------------------------------------------------- config

def get_meta() -> dict:
    return table().get_item(Key={"id": 0}).get("Item", {})


def get_config() -> dict:
    """Effective album configuration (defaults + stored overrides)."""
    return config_from_store(get_meta().get("config"))


def config_version() -> int:
    return int(get_meta().get("config_version", 0))


def _ddb_safe(value):
    """DynamoDB rejects floats; store them as Decimal via string."""
    from decimal import Decimal
    if isinstance(value, float):
        return Decimal(str(value))
    return value


def store_config_value(key: str, value) -> int:
    """Set one album config key on the meta item; returns new version."""
    meta = get_meta()
    cfg = dict(meta.get("config") or {})
    cfg[key] = _ddb_safe(value)
    version = int(meta.get("config_version", 0)) + 1
    table().update_item(
        Key={"id": 0},
        UpdateExpression="SET config = :c, config_version = :v",
        ExpressionAttributeValues={":c": cfg, ":v": version},
    )
    return version


def store_config_reset(key: str) -> int:
    meta = get_meta()
    cfg = dict(meta.get("config") or {})
    cfg.pop(key, None)
    version = int(meta.get("config_version", 0)) + 1
    table().update_item(
        Key={"id": 0},
        UpdateExpression="SET config = :c, config_version = :v",
        ExpressionAttributeValues={":c": cfg, ":v": version},
    )
    return version


def get_firmware() -> dict:
    """Published firmware channels, stored as a JSON string on meta."""
    raw = get_meta().get("firmware")
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except Exception:
        return {}


# ------------------------------------------------------------ device state
# Per-unit records live in S3 as devices/<device-id>.json: check-in
# telemetry (written by the sync Lambda) plus config overrides and a
# human name (written here). S3, not the table, because the table's
# key is numeric photo IDs only.

def device_key(device_id: str) -> str:
    return f"devices/{device_id.strip().lower()}.json"  # keyed lowercase; senders vary in MAC case


def get_device(device_id: str) -> dict:
    try:
        obj = s3().get_object(Bucket=BUCKET, Key=device_key(device_id))
        return json.loads(obj["Body"].read())
    except Exception:
        return {}


def put_device(device_id: str, record: dict) -> None:
    s3().put_object(Bucket=BUCKET, Key=device_key(device_id),
                    Body=json.dumps(record).encode(), ContentType="application/json")


def list_devices() -> list[dict]:
    """All known device records. Uses a bucket listing when the S3
    client supports it (the real one does); falls back to none."""
    out = []
    lister = getattr(s3(), "list_objects_v2", None)
    if lister is None:
        return out
    try:
        resp = lister(Bucket=BUCKET, Prefix="devices/")
        for entry in resp.get("Contents", []):
            key = entry["Key"]
            if key.endswith(".json"):
                rec = get_device(key[len("devices/"):-len(".json")])
                if rec:
                    out.append(rec)
    except Exception:
        pass
    return out


# ---------------------------------------------------------------- images

PALETTE_RGB = [(0, 0, 0), (255, 255, 255), (215, 160, 20), (190, 30, 25)]


ORIENTATIONS = {"landscape": (400, 300), "portrait": (300, 400)}


def get_orientation() -> str:
    meta = table().get_item(Key={"id": 0}).get("Item", {})
    o = meta.get("orientation", "landscape")
    return o if o in ORIENTATIONS else "landscape"


def _bayer_matrix(n=8):
    if n == 2:
        return [[0, 2], [3, 1]]
    small = _bayer_matrix(n // 2)
    out = []
    for row in small:
        out.append([v * 4 for v in row] + [v * 4 + 2 for v in row])
    for row in small:
        out.append([v * 4 + 3 for v in row] + [v * 4 + 1 for v in row])
    return out


def _atkinson_quantize(im, pal_img):
    """Atkinson error diffusion onto the 4-color palette (Pillow has
    Floyd-Steinberg built in but not Atkinson). 120k pixels of pure
    Python - a second or two, fine for a Lambda that runs per email."""
    palette = [tuple(PALETTE_RGB[i]) for i in range(4)]
    w, h = im.size
    px = [[list(im.getpixel((x, y))) for x in range(w)] for y in range(h)]
    out = Image.new("P", (w, h))
    out.putpalette(pal_img.getpalette())
    opx = out.load()
    for y in range(h):
        for x in range(w):
            old = px[y][x]
            best, bi = None, 0
            for i, pc in enumerate(palette):
                d = (old[0] - pc[0]) ** 2 + (old[1] - pc[1]) ** 2 + (old[2] - pc[2]) ** 2
                if best is None or d < best:
                    best, bi = d, i
            opx[x, y] = bi
            err = [(old[c] - palette[bi][c]) / 8.0 for c in range(3)]
            for dx, dy in ((1, 0), (2, 0), (-1, 1), (0, 1), (1, 1), (0, 2)):
                nx, ny = x + dx, y + dy
                if 0 <= nx < w and ny < h:
                    for c in range(3):
                        px[ny][nx][c] += err[c]
    return out


def convert_image_bytes(data: bytes, orientation: str = "landscape", cfg: dict | None = None,
                        caption: str = "", date_str: str = "") -> tuple[bytes, bytes]:
    """Photo bytes -> (packed 30,000-byte 2bpp frame, preview JPEG bytes).

    The album has one orientation at a time (landscape 400x300 or
    portrait 300x400 - same pixel count, same 30,000-byte frame).
    All enhancement/dither/crop behavior comes from the album config
    (see album_config.py); identical settings to tools/convert_image.py
    at their defaults.
    """
    cfg = cfg or config_defaults()
    tw, th = ORIENTATIONS[orientation]
    bar = 30 if cfg.get("caption_bar") else 0
    cw, ch = tw, th - bar
    aspect = cw / ch
    im = Image.open(io.BytesIO(data))
    im = ImageOps.exif_transpose(im).convert("RGB")
    w, h = im.size
    if cfg.get("crop") == "fit":
        im.thumbnail((cw, ch), Image.LANCZOS)
        canvas = Image.new("RGB", (cw, ch), (255, 255, 255))
        canvas.paste(im, ((cw - im.size[0]) // 2, (ch - im.size[1]) // 2))
        im = canvas
    else:
        if w / h > aspect:
            nw = int(h * aspect)
            x0 = (w - nw) // 2
            im = im.crop((x0, 0, x0 + nw, h))
        else:
            nh = int(w / aspect)
            y0 = (h - nh) // 2
            im = im.crop((0, y0, w, y0 + nh))
        im = im.resize((cw, ch), Image.LANCZOS)
    im = ImageEnhance.Color(im).enhance(float(cfg.get("saturation", 1.45)))
    im = ImageEnhance.Contrast(im).enhance(float(cfg.get("contrast", 1.08)))
    im = ImageEnhance.Sharpness(im).enhance(float(cfg.get("sharpness", 1.5)))

    if bar:
        full = Image.new("RGB", (tw, th), (255, 255, 255))
        full.paste(im, (0, 0))
        d = ImageDraw.Draw(full)
        label = (caption or "").strip()
        if date_str:
            label = f"{label}  {date_str}" if label else date_str
        if label:
            d.text((8, th - bar + 9), label[:64], fill=(0, 0, 0))
        im = full

    preview = io.BytesIO()
    im.save(preview, "JPEG", quality=80)

    pal = Image.new("P", (1, 1))
    flat = []
    for c in PALETTE_RGB:
        flat.extend(c)
    flat += [0] * (256 * 3 - len(flat))
    pal.putpalette(flat)
    dither = cfg.get("dither", "floyd")
    if dither == "atkinson":
        q = _atkinson_quantize(im, pal)
    elif dither == "bayer":
        matrix = _bayer_matrix(8)
        noise = Image.new("L", im.size)
        npx = noise.load()
        iw, ih = im.size
        for y in range(ih):
            for x in range(iw):
                npx[x, y] = int((matrix[y % 8][x % 8] / 64.0 - 0.5) * 48)
        rgb = Image.merge("RGB", (noise, noise, noise))
        from PIL import ImageChops
        q = ImageChops.add(im, rgb, 1, 0).quantize(colors=4, palette=pal, dither=Image.NONE)
    else:
        q = im.quantize(colors=4, palette=pal, dither=Image.FLOYDSTEINBERG)
    px = list(q.getdata())
    # April Fools, opt-in: photos rendered on Apr 1 swap palette pairs.
    if cfg.get("invert_day") and datetime.now(timezone.utc).strftime("%m-%d") == "04-01":
        swap = {0: 1, 1: 0, 2: 3, 3: 2}
        px = [swap.get(p, p) for p in px]
    packed = bytearray()
    for i in range(0, len(px), 4):
        packed.append((px[i] << 6) | (px[i + 1] << 4) | (px[i + 2] << 2) | px[i + 3])
    return bytes(packed), preview.getvalue()


def group_prefix(group: str) -> str:
    """Bucket prefix for a group's objects: groups/<name>/ for named
    groups, the bucket root for the implicit single album ("")."""
    return f"groups/{group}/" if group else ""


def frame_key(item: dict, ext: str) -> str:
    """Object key for a photo's frame/preview.

    Names are <id>-<content hash>.<ext>, e.g. frames/1-9f2ac41bd077.bin,
    where the hash is the first 12 hex chars of the packed frame's
    SHA-256. The id keeps bucket listings in album order and matches
    the email commands; the hash makes every name content-unique, so a
    changed image can never be served stale from a device cache, and a
    fridge can verify a download against the manifest. Items from
    before this scheme fall back to plain <id>. Named groups store
    under groups/<group>/frames/ so each album's files stay together.
    """
    stem = item.get("stem")
    prefix = group_prefix(item_group(item))
    if stem:
        return f"{prefix}frames/{stem}.{ext}"
    return f"{prefix}frames/{item['id']}.{ext}"


def original_key(item: dict) -> str:
    return f"{group_prefix(item_group(item))}originals/{item.get('stem')}.orig"


def trash_key(item: dict, ext: str) -> str:
    return f"{group_prefix(item_group(item))}trash/{frame_key(item, ext).split('/')[-1]}"


def manifest_key(group: str) -> str:
    return f"{group_prefix(group)}manifest.json"


THUMB_W, THUMB_H = 200, 150
SHEET_COLS = 4
LEGEND_H = 48            # header band explaining the marks
LABEL_H = 28             # dark bar across the top of each thumbnail
OWN_GREEN = (0, 200, 70)  # saturated; survives JPEG q80 next to black/white


def _font(size: int):
    """Pillow's bundled font at `size` (Pillow >= 10.1, no font files
    needed in Lambda); older Pillow falls back to the fixed bitmap font."""
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _norm_email(e) -> str:
    return (e or "").strip().lower()


def _fit(d, text: str, font, width: int) -> str:
    """`text`, cut with '...' so it fits in `width` pixels."""
    if d.textlength(text, font=font) <= width:
        return text
    while text and d.textlength(text + "...", font=font) > width:
        text = text[:-1]
    return (text.rstrip() + "...") if text else ""


def _label_thumb(t, it: dict, own: bool) -> None:
    d = ImageDraw.Draw(t)
    num_f, name_f = _font(18), _font(14)
    d.rectangle([0, 0, THUMB_W - 1, LABEL_H - 1], fill=(0, 0, 0))
    num = f"#{it['id']}"
    nw = int(d.textlength(num, font=num_f))
    # Number badge: number centred in a pill; own photos get a bold green ring.
    bx0, by0, bx1, by1 = 2, 2, 2 + nw + 18, LABEL_H - 3
    if own:
        d.rounded_rectangle([bx0, by0, bx1, by1], radius=(by1 - by0) // 2,
                            outline=OWN_GREEN, width=3)
    d.text((bx0 + 9, by0 + 2), num, fill=(255, 255, 255), font=num_f)
    uploader = (it.get("uploader") or "").strip()
    if uploader:
        name = display_name(uploader)
        x = bx1 + 6
        name = _fit(d, name, name_f, THUMB_W - x - 4)
        if name:
            d.text((x, 6), name, fill=(220, 220, 220), font=name_f)


def make_collage(items: list[dict], requester: str = "", group: str = "") -> bytes | None:
    """Contact sheet of the album previews, for `ls` replies: each
    thumbnail is labelled '#<id> <who added it>', the requester's own
    photos get a green ring round the number, and a header band says
    what the marks mean. Admins are not special: green = you added it."""
    me = _norm_email(requester)
    thumbs = []
    for it in items:
        try:
            obj = s3().get_object(Bucket=BUCKET, Key=frame_key(it, "jpg"))
            t = Image.open(io.BytesIO(obj["Body"].read())).convert("RGB")
        except Exception:
            continue
        t = t.resize((THUMB_W, THUMB_H), Image.LANCZOS)
        own = bool(me) and _norm_email(it.get("uploader")) == me
        _label_thumb(t, it, own)
        thumbs.append(t)
    if not thumbs:
        return None
    cols = SHEET_COLS
    rows = (len(thumbs) + cols - 1) // cols
    width = cols * THUMB_W
    sheet = Image.new("RGB", (width, LEGEND_H + rows * THUMB_H), (255, 255, 255))
    d = ImageDraw.Draw(sheet)
    title = f"Fridge Album - {group}" if group else "Fridge Album"
    d.text((8, 4), _fit(d, title, _font(16), width - 16), fill=(0, 0, 0), font=_font(16))
    d.rounded_rectangle([8, 25, 46, 44], radius=9, outline=OWN_GREEN, width=3)
    legend = ("Green ring = photos you added.   "
              "Each picture shows its number and who added it.")
    d.text((54, 27), _fit(d, legend, _font(14), width - 62), fill=(40, 40, 40), font=_font(14))
    for i, t in enumerate(thumbs):
        sheet.paste(t, ((i % cols) * THUMB_W, LEGEND_H + (i // cols) * THUMB_H))
    out = io.BytesIO()
    sheet.save(out, "JPEG", quality=80)
    return out.getvalue()


# ---------------------------------------------------------------- album state

def next_id() -> int:
    resp = table().update_item(
        Key={"id": 0},
        UpdateExpression="ADD next_id :one",
        ExpressionAttributeValues={":one": 1},
        ReturnValues="UPDATED_NEW",
    )
    return int(resp["Attributes"]["next_id"])


def active_photos(group: str | None = None) -> list[dict]:
    resp = table().scan(FilterExpression=Attr("status").eq("active"))
    items = [i for i in resp.get("Items", []) if int(i["id"]) != 0]
    if group is not None:
        items = [i for i in items if item_group(i) == group]
    return sorted(items, key=lambda i: int(i["id"]))


def photo_label(item: dict, cfg: dict) -> str:
    """special_dates: 'MM-DD:id:Banner text, ...' -> today's label."""
    raw = (cfg.get("special_dates") or "").strip()
    if not raw:
        return ""
    today = datetime.now(timezone.utc).strftime("%m-%d")
    for entry in raw.split(","):
        parts = entry.strip().split(":", 2)
        if len(parts) == 3 and parts[0].strip() == today:
            try:
                if int(parts[1]) == int(item["id"]):
                    return parts[2].strip()
            except ValueError:
                continue
    return ""


def rebuild_manifest(group: str | None = None) -> dict:
    """Rebuild one group's manifest (groups/<name>/manifest.json, or
    the root manifest.json for the implicit album). With no group
    named, rebuilds every group's manifest."""
    if group is None:
        names = set(hh_group_names(get_groups()))
        names |= {item_group(i) for i in active_photos()}
        if not names:
            names = {""}
        out = {}
        for name in sorted(names):
            out = rebuild_manifest(name)
        return out
    items = active_photos(group)
    cfg = get_config()
    if cfg.get("pinned_slot") == "first":
        items = sorted(items, key=lambda i: (0 if i.get("pinned") else 1, int(i["id"])))
    orientation = get_orientation()
    width, height = ORIENTATIONS[orientation]
    manifest = {
        "version": int(time.time()),
        "group": group,
        "orientation": orientation,
        "width": width,
        "height": height,
        "count": len(items),
        "config_version": config_version(),
        "config": cfg,
        "firmware": get_firmware(),
        "photos": [
            {
                "id": int(i["id"]),
                "key": frame_key(i, "bin"),
                "size": 30000,
                "uploader": i.get("uploader", ""),
                "uploader_name": display_name(i.get("uploader", "")),
                "caption": i.get("caption", ""),
                "pinned": bool(i.get("pinned", False)),
                "added_at": i.get("added_at", ""),
                "label": photo_label(i, cfg),
            }
            for i in items
        ],
    }
    s3().put_object(
        Bucket=BUCKET,
        Key=manifest_key(group),
        Body=json.dumps(manifest, indent=1).encode(),
        ContentType="application/json",
    )
    return manifest


def _content_hash(packed: bytes) -> str:
    return hashlib.sha256(packed).hexdigest()[:12]


def sender_is_known(uploader: str) -> bool:
    """A sender is 'known' once any of their photos is or was active."""
    resp = table().scan()
    return any(i.get("uploader") == uploader and i.get("status") in ("active", "removed")
               for i in resp.get("Items", []) if int(i["id"]) != 0)


def eviction_candidate(items: list[dict], cfg: dict):
    """The next photo to evict, per the eviction setting, or None."""
    unpinned = [i for i in items if not i.get("pinned")]
    if not unpinned:
        return None
    if cfg.get("eviction") == "least_recently_shown":
        return min(unpinned, key=lambda i: i.get("last_shown_at") or i.get("added_at", ""))
    return unpinned[0]


def enforce_cap(cfg: dict, group: str = "") -> None:
    """Caps for ONE group's album: the group pool (album_size), then
    per-household shares inside it. A household over its share evicts
    its OWN photos (same eviction policy), never another household's,
    and never another group's."""
    items = active_photos(group)
    excess = len(items) - int(cfg.get("album_size", MAX_PHOTOS))
    while excess > 0:
        victim = eviction_candidate(items, cfg)
        if victim is None:
            break
        remove_photo(int(victim["id"]), trash=True)
        items = [i for i in items if int(i["id"]) != int(victim["id"])]
        excess -= 1
    shares = group_shares(group, cfg) if group else {}
    for name in sorted({item_household(i) for i in items} - {""}):
        if name not in shares:
            continue
        mine = [i for i in items if item_household(i) == name]
        while len(mine) > shares[name]:
            victim = eviction_candidate(mine, cfg)
            if victim is None:
                break
            remove_photo(int(victim["id"]), trash=True)
            items = [i for i in items if int(i["id"]) != int(victim["id"])]
            mine = [i for i in mine if int(i["id"]) != int(victim["id"])]


def add_photo(original: bytes, uploader: str, caption: str, route: dict | None = None) -> tuple[int, str]:
    """Add a photo to the routed group. Returns (photo_id, outcome)
    where outcome is 'active', 'pending' (awaiting first-sender
    approval), 'bumped' (duplicate re-share; id is the existing photo)
    or 'duplicate' (rejected duplicate; id is the existing photo)."""
    cfg = get_config()
    orientation = get_orientation()
    now = datetime.now(timezone.utc)
    packed, preview = convert_image_bytes(original, orientation, cfg, caption, now.strftime("%Y-%m-%d"))
    chash = _content_hash(packed)
    route = route or {"group": "", "household": household_of(uploader)}
    my_group = route.get("group", "")
    my_hh = route.get("household", "")
    if cfg.get("duplicates") in ("bump", "reject"):
        for it in active_photos(my_group):
            if my_hh and item_household(it) != my_hh:
                continue  # another household's copy is its own photo
            stem = it.get("stem", "")
            if stem.endswith("-" + chash):
                if cfg["duplicates"] == "bump":
                    table().update_item(Key={"id": int(it["id"])},
                                        UpdateExpression="SET added_at = :t",
                                        ExpressionAttributeValues={":t": now.isoformat(timespec="seconds")})
                    return int(it["id"]), "bumped"
                return int(it["id"]), "duplicate"
    pid = next_id()
    stem = f"{pid}-{chash}"
    item = {"id": pid, "stem": stem, "group": my_group}
    # The untouched original is kept so the photo can be re-rendered
    # if the album orientation or image settings ever change.
    s3().put_object(Bucket=BUCKET, Key=original_key(item), Body=original)
    s3().put_object(Bucket=BUCKET, Key=frame_key(item, "bin"), Body=packed)
    s3().put_object(Bucket=BUCKET, Key=frame_key(item, "jpg"), Body=preview, ContentType="image/jpeg")
    status = "active"
    if cfg.get("new_sender_approval") and not sender_is_known(uploader):
        status = "pending"
    table().put_item(Item={
        "id": pid,
        "stem": stem,
        "status": status,
        "uploader": uploader,
        "group": my_group,
        "household": my_hh,
        "caption": caption,
        "pinned": False,
        "added_at": now.isoformat(timespec="seconds"),
    })
    if status == "active":
        enforce_cap(cfg, my_group)
    return pid, status


def remove_photo(pid: int, trash: bool = True) -> bool:
    resp = table().update_item(
        Key={"id": pid},
        UpdateExpression="SET #s = :s, removed_at = :t",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":s": "removed", ":t": datetime.now(timezone.utc).isoformat(timespec="seconds")},
        ReturnValues="ALL_NEW",
    )
    attrs = resp.get("Attributes")
    if not attrs:
        return False
    if trash:
        for ext in ("bin", "jpg"):
            key = frame_key(attrs, ext)
            try:
                s3().copy_object(Bucket=BUCKET, CopySource={"Bucket": BUCKET, "Key": key}, Key=trash_key(attrs, ext))
                s3().delete_object(Bucket=BUCKET, Key=key)
            except Exception:
                pass
    return True


def restore_photo(pid: int) -> bool:
    resp = table().get_item(Key={"id": pid})
    item = resp.get("Item") or {"id": pid}
    removed_at = item.get("removed_at")
    if removed_at:
        try:
            age_days = (datetime.now(timezone.utc) - datetime.fromisoformat(removed_at)).days
            if age_days > int(get_config().get("trash_days", 7)):
                return False
        except Exception:
            pass
    for ext in ("bin", "jpg"):
        key = frame_key(item, ext)
        try:
            s3().copy_object(Bucket=BUCKET, CopySource={"Bucket": BUCKET, "Key": trash_key(item, ext)}, Key=key)
        except Exception:
            return False
    table().update_item(
        Key={"id": pid},
        UpdateExpression="SET #s = :s REMOVE removed_at",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":s": "active"},
    )
    return True


# ---------------------------------------------------------------- email

def listing_text(items: list[dict], group: str = "") -> str:
    title = f"Album ({group})" if group else "Album"
    lines = [f"{title}: {len(items)} of {int(get_config().get('album_size', MAX_PHOTOS))} photos"]
    for i in items:
        pin = " [pinned]" if i.get("pinned") else ""
        hh = item_household(i)
        tag = f" [{hh}]" if hh else ""
        lines.append(f"#{int(i['id'])} {i.get('caption') or '(no caption)'}{pin}{tag} - {display_name(i.get('uploader', ''))}")
    return "\n".join(lines)


def who_text(route: dict | None = None, sender: str = "") -> str:
    """One group's households, their people and roles, and slot usage,
    plus any quota warnings for that group."""
    group = (route or {}).get("group", "")
    cfg = get_config()
    counts = {}
    for i in active_photos(group):
        hh = item_household(i)
        if hh:
            counts[hh] = counts.get(hh, 0) + 1
    lines = []
    g = hh_find_group(get_groups(), group) if group else None
    if g:
        lines.append(f"Group: {g['name']}")
        shares = group_shares(group, cfg)
        for hh in g["households"]:
            name = hh.get("name", "?")
            lines.append(f"{name}: {counts.get(name, 0)} of {shares.get(name, 0)} slots used")
            for m in hh.get("members") or []:
                email = (m.get("email") or "").strip().lower()
                role = (m.get("role") or "user").strip().lower()
                label = m.get("name") or email
                lines.append(f"  - {label} <{email}> ({role})")
        _, warnings = hh_validate(load_households(), int(cfg.get("album_size", MAX_PHOTOS)))
        for w in warnings:
            if g["name"] in w:
                lines.append(f"Warning: {w}")
    else:
        grouped = set()
        for gg in get_groups():
            for hh in gg["households"]:
                for m in hh.get("members") or []:
                    grouped.add((m.get("email") or "").strip().lower())
        extra = sorted(a for a in ALLOWED if a not in grouped)
        if extra:
            lines.append("Allowed (no group): " + ", ".join(
                f"{a} ({'admin' if a in ADMINS else 'user'})" for a in extra))
        if not lines:
            lines.append("No people file is configured; the plain album allowlist applies.")
    mems = sender_memberships(sender) if sender else []
    others = sorted({m["group"] for m in mems} - {group})
    if others:
        lines.append("")
        lines.append("You are also in: " + ", ".join(others) +
                     ". Start a subject with '<Group>:' to act there instead.")
    return "\n".join(lines)


HELP = """
FRIDGE ALBUM - what this address does
=====================================

Email photos to this address and they appear,
in rotation, on the fridge frames of your
group. Everything is driven by email: send a
command as the SUBJECT of an email, or as the
first line of the body. Case does not matter.

ADDING PHOTOS
Just attach photos to an email. With one
photo, the subject becomes its caption.
With several photos, the lines of the body
caption them in order: line 1 captions the
first photo, line 2 the second, and a blank
line skips one. Photos are cropped, resized
and dithered to the frame's four colors
automatically.

COMMANDS (subject or first body line)
  ls (or list)
    list the album, with a preview picture:
    each photo's number and who added it,
    green ring = photos you added
  rm 3, 5 (or remove, delete)
    remove photos (your household's;
    admins: any household's)
  pin 3 / unpin 3
    pinned photos survive automatic eviction
  caption 3 Beach day
    set or change a photo's caption
  restore 3 (or undelete)
    undo a removal (trash is kept 7 days)
  who
    your group: households, people, roles,
    and how many slots each household uses
  who 3
    who added photo 3, and when
  approve 3
    (admins) approve a first photo from a
    new sender, when approval is turned on
  devices (or units)
    the frames: last check-in, firmware,
    config version, current photo
  orientation
    show the album orientation (admins: add
    'portrait' or 'landscape' to flip it)
  clear (or wipe)
    (admins) wipe THIS GROUP's album,
    immediately. Other groups are untouched
  config (or settings)
    every setting and its current value
  config get <key>
    one setting, its default, what it does
  config set <key> <value>
    (admins) change a setting
  config reset <key>
    (admins) back to the default
  config device <unit> ...
    per-frame overrides (same verbs)

SETTINGS
'config' lists about 45 settings: rotation
speed, active hours, shuffle, caption bars,
photo fit, dithering, and more. Admins change
them by email; every frame in the group picks
changes up on its next check-in. Frames can
also update their own firmware over the air -
see 'devices' for versions.

GROUPS
One email address serves several separate
groups (think: separate families). Each group
has its own 36-photo album, its own
households, and its own frames. A frame
belongs to exactly one household in one
group. You can be a member of several groups.

  * To aim an email at a group, start the
    subject with its name:
      River Cousins: ls
    Or make the first line of the body:
      group River Cousins
  * With no selector, your email goes to
    your default group (the one marked as
    your default), or your only group.
  * In several groups with no default and
    no selector? The album replies and asks
    which group - nothing is added anywhere.

HOUSEHOLDS AND SLOTS
Inside a group, each household (one home)
gets a share of the 36 slots. A household's
share can be set in the configuration;
unset households split the rest evenly.
When a household goes over its share, its
own oldest unpinned photo is evicted -
never another household's. Members can
manage any photo from their own household;
admins can manage any photo in the group.
"""


# Command aliases: several natural words land on the same command.
# Canonical names are the ones handle_command dispatches on.
_ALIASES = {"list": "ls", "remove": "rm", "delete": "rm", "del": "rm",
            "undelete": "restore", "wipe": "clear", "settings": "config",
            "units": "devices"}


def _match_command(line: str):
    m = re.match(r"(?i)^(ls|list|rm|remove|delete|del|pin|unpin|caption|restore|undelete|who|clear|wipe|orientation|help|config|settings|devices|units|approve)\b[:\s]*(.*)$", line)
    if not m:
        return None
    cmd = _ALIASES.get(m.group(1).lower(), m.group(1).lower())
    rest = m.group(2).strip()
    ids = [int(n) for n in re.findall(r"\d+", rest)] if cmd in ("rm", "pin", "unpin", "restore", "who", "approve") else []
    if cmd == "clear":
        return "clear", [], rest
    if cmd == "caption":
        m2 = re.match(r"(\d+)\s+(.*)", rest)
        if m2:
            return "caption", [int(m2.group(1))], m2.group(2)
        return "caption", [], ""
    return cmd, ids, rest


def parse_command(subject: str, body: str) -> tuple[str, list[int], str]:
    """Find a command in the subject or the top of the body.

    Real mail is messy: subjects arrive as "Re: Fridge Album: clear?"
    and replies carry quoted history. So: strip Re:/Fwd: prefixes from
    the subject and try it; then scan body lines, skipping blanks and
    stopping at the quote block (lines starting with >, "On ... wrote:",
    "-----Original Message-----"). The first line that IS a command
    wins; other prose lines are ignored rather than fatal.
    """
    subj = (subject or "").strip()
    while re.match(r"(?i)^(re|fwd|fw)\s*:\s*", subj):
        subj = re.sub(r"(?i)^(re|fwd|fw)\s*:\s*", "", subj).strip()
    if subj:
        hit = _match_command(subj)
        if hit:
            return hit
    for line in (body or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith(">") or line.startswith("-----") or re.match(r"(?i)^on .+ wrote:$", line):
            break
        hit = _match_command(line)
        if hit:
            return hit
    return "", [], ""


WRAP_WIDTH = 54


def _wrap_body(body: str) -> str:
    """Hard-wrap reply text to WRAP_WIDTH columns, so portrait phone
    mail apps never add their own ragged second wrap on top of ours.
    Lines already short enough pass through untouched, which keeps
    hand-aligned tables aligned; longer lines wrap on word
    boundaries with their leading indent preserved."""
    import textwrap
    out = []
    for line in body.split("\n"):
        if len(line) <= WRAP_WIDTH:
            out.append(line)
            continue
        indent = line[: len(line) - len(line.lstrip())]
        wrapped = textwrap.wrap(line.strip(), width=WRAP_WIDTH,
                                initial_indent=indent,
                                subsequent_indent=indent,
                                break_long_words=False,
                                break_on_hyphens=False)
        out.extend(wrapped or [""])
    return "\n".join(out)


def send_reply(to_addr: str, subject: str, body: str, attachment: bytes | None = None) -> None:
    """Send a reply. EVERY reply is monospaced (a standing rule):
    alongside the plain-text part, the message carries an HTML part
    rendering the body in a <pre> with an explicit monospace font,
    because plain-text mail alone gets a proportional font in
    several phone mail apps. The body is wrapped to WRAP_WIDTH
    columns first so the lines fit a portrait phone screen."""
    from email.message import EmailMessage
    body = _wrap_body(body)
    msg = EmailMessage()
    msg["From"] = ALBUM_ADDRESS
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg.set_content(body)
    html_body = (
        "<!doctype html><html><body>"
        "<pre style=\"font-family: ui-monospace, Menlo, Consolas, "
        "'Courier New', monospace; font-size: 13px; white-space: pre-wrap;\">"
        + html_lib.escape(body) + "</pre></body></html>"
    )
    msg.add_alternative(html_body, subtype="html")
    if attachment:
        msg.add_attachment(attachment, maintype="image", subtype="jpeg", filename="album.jpg")
    ses().send_raw_email(RawMessage={"Data": bytes(msg)})


def wipe_group(group: str = "") -> int:
    """Delete every photo IN ONE GROUP: objects and table rows.
    Other groups are untouched, and the raw inbox mail is kept (it
    is the audit trail). Photo IDs are shared across groups, so the
    counter only resets when the implicit single album ("") is
    wiped; a named group restarts empty but IDs keep climbing."""
    count = 0
    resp = table().scan()
    for it in resp.get("Items", []):
        pid = int(it["id"])
        if pid == 0 or item_group(it) != group:
            continue
        for ext in ("bin", "jpg"):
            for key in (frame_key(it, ext), trash_key(it, ext)):
                try:
                    s3().delete_object(Bucket=BUCKET, Key=key)
                except Exception:
                    pass
        try:
            s3().delete_object(Bucket=BUCKET, Key=original_key(it))
        except Exception:
            pass
        table().delete_item(Key={"id": pid})
        count += 1
    if group == "":
        table().update_item(
            Key={"id": 0},
            UpdateExpression="SET next_id = :z REMOVE clear_pending_until",
            ExpressionAttributeValues={":z": 0},
        )
    rebuild_manifest(group)
    return count


def _rerender_all(orientation: str, cfg: dict) -> int:
    """Re-render every active photo from its stored original with the
    given orientation + image settings. Frame hashes change, so every
    photo gets a fresh stem and the old objects are deleted. Trash
    does not survive a re-render (rows and objects are dropped)."""
    scan = table().scan()
    count = 0
    for it in scan.get("Items", []):
        pid = int(it["id"])
        if pid == 0:
            continue
        old = {"id": pid, "stem": it.get("stem"), "group": it.get("group", "")}
        if it.get("status") != "active":
            for ext in ("bin", "jpg"):
                try:
                    s3().delete_object(Bucket=BUCKET, Key=trash_key(old, ext))
                except Exception:
                    pass
            table().delete_item(Key={"id": pid})
            continue
        data = None
        for key in (original_key(it), frame_key(it, "jpg")):
            try:
                data = s3().get_object(Bucket=BUCKET, Key=key)["Body"].read()
                break
            except Exception:
                continue
        if data is None:
            continue
        added = it.get("added_at", "")[:10]
        packed, preview = convert_image_bytes(data, orientation, cfg, it.get("caption", ""), added)
        stem = f"{pid}-{hashlib.sha256(packed).hexdigest()[:12]}"
        item = {"id": pid, "stem": stem, "group": it.get("group", "")}
        s3().put_object(Bucket=BUCKET, Key=original_key(item), Body=data)
        s3().put_object(Bucket=BUCKET, Key=frame_key(item, "bin"), Body=packed)
        s3().put_object(Bucket=BUCKET, Key=frame_key(item, "jpg"), Body=preview, ContentType="image/jpeg")
        for ext in ("bin", "jpg"):
            try:
                s3().delete_object(Bucket=BUCKET, Key=frame_key(old, ext))
            except Exception:
                pass
        try:
            s3().delete_object(Bucket=BUCKET, Key=original_key(old))
        except Exception:
            pass
        table().update_item(Key={"id": pid}, UpdateExpression="SET stem = :s",
                            ExpressionAttributeValues={":s": stem})
        count += 1
    rebuild_manifest()
    return count


def set_orientation(new: str) -> int:
    """Flip the album orientation and re-render everything."""
    table().update_item(Key={"id": 0}, UpdateExpression="SET orientation = :o",
                        ExpressionAttributeValues={":o": new})
    return _rerender_all(new, get_config())


def apply_image_settings() -> int:
    """Re-render everything after an image-processing config change."""
    return _rerender_all(get_orientation(), get_config())


def _config_set_reply(key: str, value, version: int) -> str:
    msg = f"{key} is now {config_format(key, value)} (config version {version})."
    if key in CONFIG_IMAGE_KEYS:
        n = apply_image_settings()
        msg += f" Re-rendered {n} photo(s) with the new settings."
    rebuild_manifest()
    return msg


def handle_config(rest: str, sender: str) -> None:
    """config [get|set|reset] [device <unit>] <key> [value]"""
    def reply(subject, body):
        send_reply(sender, subject, body)
    words = rest.strip().split()
    device_id = None
    if words and words[0] == "device":
        if len(words) < 2:
            reply("Fridge Album: config", "Which unit? 'devices' lists them; unit ids look like 00:11:22:33:44:55.")
            return
        device_id = words[1]
        words = words[2:]
    if not words:
        if device_id:
            rec = get_device(device_id)
            eff = config_merge_device(get_config(), rec.get("overrides"))
            reply(f"Fridge Album: config for {device_id}",
                       config_listing(eff, f"Effective config for unit {device_id} "
                                             f"({rec.get('name') or 'unnamed'}; overrides: {rec.get('overrides') or 'none'})"))
        else:
            reply("Fridge Album: config",
                       config_listing(get_config()) + f"\n\nConfig version: {config_version()}")
        return
    verb = words[0].lower()
    if verb == "get" and len(words) >= 2:
        key = words[1]
        if key not in CONFIG_SPEC:
            reply("Fridge Album: config", f"Unknown setting '{key}'.")
            return
        if device_id:
            rec = get_device(device_id)
            eff = config_merge_device(get_config(), rec.get("overrides"))
            value = eff.get(key)
        else:
            value = get_config().get(key)
        spec = CONFIG_SPEC[key]
        reply(f"Fridge Album: config {key}",
                   f"{key} = {config_format(key, value)} (default {config_format(key, spec['default'])}, "
                   f"{spec['type']}, {'per-unit overridable' if spec.get('device') else 'album-wide'})\n\n{spec['doc']}")
        return
    if verb in ("set", "reset"):
        if not is_admin(sender):
            reply("Fridge Album: config", "Only admins can change settings.")
            return
        if len(words) < 2:
            reply("Fridge Album: config", "Name the setting: config set <key> <value>.")
            return
        key = words[1]
        if key not in CONFIG_SPEC:
            reply("Fridge Album: config", f"Unknown setting '{key}'. Send 'config' for the list.")
            return
        if device_id and not CONFIG_SPEC[key].get("device"):
            reply("Fridge Album: config", f"{key} is album-wide; it cannot be set per unit.")
            return
        if verb == "reset":
            if device_id:
                rec = get_device(device_id)
                ov = dict(rec.get("overrides") or {})
                ov.pop(key, None)
                rec["overrides"] = ov
                put_device(device_id, rec)
                reply("Fridge Album: config", f"Unit {device_id}: {key} override removed; it inherits the album value again.")
            else:
                version = store_config_reset(key)
                msg = f"{key} is back to its default, {config_format(key, CONFIG_SPEC[key]['default'])} (config version {version})."
                if key in CONFIG_IMAGE_KEYS:
                    n = apply_image_settings()
                    msg += f" Re-rendered {n} photo(s)."
                rebuild_manifest()
                reply("Fridge Album: config", msg)
            return
        value, err = config_parse(key, " ".join(words[2:]))
        if err:
            reply("Fridge Album: config", err)
            return
        if device_id:
            rec = get_device(device_id)
            ov = dict(rec.get("overrides") or {})
            ov[key] = value
            rec["overrides"] = ov
            put_device(device_id, rec)
            reply("Fridge Album: config",
                       f"Unit {device_id}: {key} = {config_format(key, value)}. It picks this up on its next sync.")
        else:
            version = store_config_value(key, value)
            reply("Fridge Album: config", _config_set_reply(key, value, version))
        return
    reply("Fridge Album: config",
               "Try: config / config get <key> / config set <key> <value> / config reset <key> / config device <unit> ...")


def handle_devices(sender: str) -> None:
    recs = list_devices()
    if not recs:
        send_reply(sender, "Fridge Album: devices",
                   "No unit has checked in yet. Units check in on every sync once they run firmware 1.1+.")
        return
    now = datetime.now(timezone.utc)
    lines = [f"{len(recs)} unit(s) known:"]
    for rec in sorted(recs, key=lambda r: r.get("device", "")):
        seen = rec.get("last_seen", "")
        ago = ""
        if seen:
            try:
                delta = now - datetime.fromisoformat(seen)
                ago = f", last seen {int(delta.total_seconds() // 3600)}h{int(delta.total_seconds() % 3600 // 60)}m ago"
            except Exception:
                pass
        lines.append(f"- {rec.get('device', '?')} ({rec.get('name') or 'unnamed'}): "
                     f"firmware {rec.get('fw', '?')}, config v{rec.get('config_version', '?')}, "
                     f"showing photo {rec.get('current_photo', '?')}{ago}")
    send_reply(sender, "Fridge Album: devices", "\n".join(lines))


def by_id_early(pid: int):
    return table().get_item(Key={"id": pid}).get("Item")


def handle_command(cmd: str, ids: list[int], rest: str, sender: str, route: dict | None = None) -> None:
    route = route or {"group": "", "household": "", "role": "user", "name": ""}
    group = route.get("group", "")
    items = active_photos(group)
    if cmd in ("", "help"):
        send_reply(sender, "Fridge Album help", HELP)
        return
    if cmd == "config":
        handle_config(rest, sender)
        return
    if cmd == "devices":
        handle_devices(sender)
        return
    if cmd == "approve":
        if not is_admin(sender, group):
            send_reply(sender, "Fridge Album: approve", "Only admins can approve photos.")
            return
        done = []
        for pid in ids:
            it = by_id_early(pid)
            if it and it.get("status") == "pending" and item_group(it) == group:
                table().update_item(Key={"id": pid}, UpdateExpression="SET #s = :s",
                                    ExpressionAttributeNames={"#s": "status"},
                                    ExpressionAttributeValues={":s": "active"})
                done.append(pid)
        if done:
            enforce_cap(get_config(), group)
            rebuild_manifest(group)
        send_reply(sender, "Fridge Album: approved", f"Approved and live: {done or 'nothing pending with those ids'}")
        return
    if cmd == "ls":
        collage = make_collage(items, sender, group)
        label = f" ({group})" if group else ""
        send_reply(sender, f"Fridge Album{label}: {len(items)} photos", listing_text(items, group), collage)
        return
    if cmd == "orientation":
        want = rest.strip().lower()
        if want in ORIENTATIONS:
            if not is_admin(sender):
                send_reply(sender, "Fridge Album: orientation", "Only admins can change the album orientation.")
                return
            if want == get_orientation():
                send_reply(sender, "Fridge Album: orientation", f"The album is already {want}.")
                return
            n = set_orientation(want)
            send_reply(sender, "Fridge Album: orientation",
                       f"Album flipped to {want}. {n} photo(s) re-rendered; units pick it up on their next sync. "
                       "(Photos in the trash did not survive the flip.)")
        else:
            w, h = ORIENTATIONS[get_orientation()]
            send_reply(sender, "Fridge Album: orientation",
                       f"The album is {get_orientation()} ({w}x{h}). An admin can change it with: orientation portrait / orientation landscape")
        return
    if cmd == "clear":
        # No confirmation step: composing an email to the album address
        # with "clear" in it is already a deliberate act, and the two-step
        # dance kept failing in real mail threads. Admin-only, immediate.
        # ("clear confirm" from the old flow also just wipes.) With
        # groups, clear wipes ONLY the routed group's album.
        if not is_admin(sender, group):
            send_reply(sender, "Fridge Album: clear", "Only admins can wipe an album.")
            return
        n = wipe_group(group)
        label = f"the {group} album" if group else "the album"
        extra = " Photo IDs restart at 1." if group == "" else ""
        send_reply(sender, "Fridge Album: wiped",
                   f"Done. {n} photo(s) deleted, {label} is empty.{extra}")
        return
    # Permission checks need removed photos too (for restore), so index
    # the whole table, not just the active album.
    scan = table().scan()
    by_id = {int(i["id"]): i for i in scan.get("Items", []) if int(i["id"]) != 0}
    def permitted(pid: int) -> bool:
        it = by_id.get(pid)
        return it is not None and item_group(it) == group and can_modify(it, sender, route)
    def elsewhere(pid: int):
        it = by_id.get(pid)
        if it is not None and item_group(it) != group:
            return item_group(it)
        return None
    if cmd == "rm":
        done = [pid for pid in ids if permitted(pid) and remove_photo(pid)]
        denied = [pid for pid in ids if not permitted(pid)]
        rebuild_manifest(group)
        msg = f"Removed: {done or 'nothing'}. Send 'restore <id>' within 7 days to undo."
        wrong = [(pid, elsewhere(pid)) for pid in denied]
        wrong = [(pid, g) for pid, g in wrong if g]
        if wrong:
            msg += " " + " ".join(
                f"#{pid} is in the {g} album; start your subject with '{g}:' to act there." for pid, g in wrong)
        plain_denied = [pid for pid in denied if not elsewhere(pid)]
        if plain_denied:
            msg += f" Not yours to remove: {plain_denied} (users can only remove their own household's photos)."
        send_reply(sender, "Fridge Album: removed", msg)
        return
    if cmd in ("pin", "unpin"):
        done = []
        for pid in ids:
            if permitted(pid):
                table().update_item(Key={"id": pid}, UpdateExpression="SET pinned = :p",
                                     ExpressionAttributeValues={":p": cmd == "pin"})
                done.append(pid)
        rebuild_manifest(group)
        send_reply(sender, "Fridge Album: updated", f"{cmd}: {done or 'nothing'}")
        return
    if cmd == "caption" and ids:
        if permitted(ids[0]):
            table().update_item(Key={"id": ids[0]}, UpdateExpression="SET caption = :c",
                                ExpressionAttributeValues={":c": rest})
            rebuild_manifest(group)
            send_reply(sender, "Fridge Album: caption set", f"#{ids[0]} caption: {rest}")
        else:
            send_reply(sender, "Fridge Album: caption", f"#{ids[0]} is not yours to caption.")
        return
    if cmd == "restore":
        done = [pid for pid in ids if permitted(pid) and restore_photo(pid)]
        rebuild_manifest(group)
        send_reply(sender, "Fridge Album: restored", f"Restored: {done or 'nothing'}")
        return
    if cmd == "who" and ids:
        resp = table().get_item(Key={"id": ids[0]})
        it = resp.get("Item")
        if it:
            hh = item_household(it)
            where = f", household {hh}" if hh else ""
            gname = item_group(it)
            if gname:
                where += f", group {gname}"
            send_reply(sender, f"Fridge Album: photo {ids[0]}",
                       f"#{ids[0]} added by {display_name(it.get('uploader', ''))} on {it.get('added_at', '?')}, status {it.get('status', '?')}{where}.")
        else:
            send_reply(sender, f"Fridge Album: photo {ids[0]}", f"No photo #{ids[0]}.")
        return
    if cmd == "who":
        send_reply(sender, "Fridge Album: who", who_text(route, sender))
        return
    send_reply(sender, "Fridge Album help", HELP)


# ---------------------------------------------------------------- daily job

def daily_job() -> dict:
    """Runs once a day (EventBridge): trash purge past trash_days,
    the vault_slot resurrection, and silent-unit alerts."""
    cfg = get_config()
    now = datetime.now(timezone.utc)
    purged = 0
    scan = table().scan()
    for it in scan.get("Items", []):
        pid = int(it["id"])
        if pid == 0 or it.get("status") != "removed":
            continue
        removed_at = it.get("removed_at")
        if not removed_at:
            continue
        try:
            age = (now - datetime.fromisoformat(removed_at)).days
        except Exception:
            continue
        if age > int(cfg.get("trash_days", 7)):
            for key in (trash_key(it, "bin"), trash_key(it, "jpg"), original_key(it)):
                try:
                    s3().delete_object(Bucket=BUCKET, Key=key)
                except Exception:
                    pass
            table().delete_item(Key={"id": pid})
            purged += 1
    vaulted = None
    if cfg.get("vault_slot"):
        import random
        trashed = [i for i in table().scan().get("Items", [])
                   if int(i["id"]) != 0 and i.get("status") == "removed"]
        if trashed:
            pick = random.choice(trashed)
            if restore_photo(int(pick["id"])):
                vaulted = int(pick["id"])
                rebuild_manifest()
    alerts = []
    days = int(cfg.get("silent_alert_days", 0))
    if days > 0:
        for rec in list_devices():
            seen = rec.get("last_seen", "")
            if not seen:
                continue
            try:
                age = (now - datetime.fromisoformat(seen)).days
            except Exception:
                continue
            if age >= days:
                alerts.append(f"Unit {rec.get('device', '?')} ({rec.get('name') or 'unnamed'}) "
                              f"has not checked in for {age} days.")
        if alerts and admin_addresses():
            for admin in admin_addresses():
                send_reply(admin, "Fridge Album: silent unit alert", "\n".join(alerts))
    return {"purged": purged, "vaulted": vaulted, "alerts": alerts}


def guest_access_open(cfg: dict) -> bool:
    until = (cfg.get("guest_until") or "").strip()
    if not until:
        return False
    return until >= datetime.now(timezone.utc).strftime("%Y-%m-%d")


def body_captions(body_text: str, count: int) -> list[str]:
    """Captions for a multi-photo email: body lines map positionally
    onto the photos (line 1 captions photo 1, line 2 photo 2, ...).
    A blank line leaves that photo uncaptioned; extra lines are
    ignored. Scanning stops at the quote block or a signature, like
    the command scanner. The body arrives here AFTER group-selector
    stripping, so a 'group X' first line has already been blanked
    and simply leaves photo 1 uncaptioned - positional and
    predictable."""
    out: list[str] = []
    stopped = False
    for line in (body_text or "").splitlines():
        if len(out) >= count:
            break
        s = line.strip()
        if stopped:
            out.append("")
            continue
        if s.startswith(">") or s.startswith("-----") or s == "--" \
                or re.match(r"(?i)^on .+ wrote:$", s):
            stopped = True
            out.append("")
            continue
        out.append(s)
    while len(out) < count:
        out.append("")
    return out


# --------------------------------------------------- sender authentication
# SES stamps an Authentication-Results header (authserv-id
# "amazonses.com") on inbound mail. A message only counts as coming
# from its From address when SPF or DKIM passes *aligned* with the
# From domain (the DMARC rule: either one is enough, so forwarded
# mail that breaks SPF but keeps a valid DKIM signature still
# works). Only SES's own header is trusted - a sender can put any
# Authentication-Results header they like into their message, but
# SES prepends its verdict above them, so the first amazonses.com
# header is SES's. No SES header at all = no verdict available:
# behave exactly as before (From trusted) and log it.

SES_AUTHSERV = "amazonses.com"


def _domain_aligned(a: str, b: str) -> bool:
    """Relaxed alignment: equal, or one a subdomain of the other."""
    a, b = a.strip().lower().rstrip("."), b.strip().lower().rstrip(".")
    if not a or not b:
        return False
    return a == b or a.endswith("." + b) or b.endswith("." + a)


def _ar_value(clause: str, prop: str) -> str:
    m = re.search(r"\b" + re.escape(prop) + r"=([^\s;()]+)", clause, re.I)
    v = m.group(1).strip("\"'") if m else ""
    return v.rsplit("@", 1)[-1]  # header.i / smtp.mailfrom may carry a local part


def sender_auth_verdict(msg, sender: str) -> str:
    """'pass', 'fail', or 'missing' for the claimed sender address."""
    headers = [str(h) for h in (msg.get_all("Authentication-Results") or [])]
    ses = next((h for h in headers if h.split(";", 1)[0].strip().lower() == SES_AUTHSERV), None)
    if ses is None:
        return "missing"
    from_domain = sender.rsplit("@", 1)[-1] if "@" in sender else ""
    # Group segments into results: SES writes the SPF properties as
    # separate segments ("spf=pass (...) client-ip=..; envelope-from=..;
    # helo=..;"), so property segments belong to the method before them.
    results = []
    for seg in ses.split(";")[1:]:
        seg = re.sub(r"\([^)]*\)", " ", seg).strip()  # drop RFC 8601 comments
        m = re.match(r"(spf|dkim|dmarc)\s*=\s*(\w+)", seg, re.I)
        if m:
            results.append([m.group(1).lower(), m.group(2).lower(), seg])
        elif results and seg:
            results[-1][2] += " " + seg
    for method, result, text in results:
        if result != "pass":
            continue
        if method == "spf":
            # RFC 8601 spells it smtp.mailfrom=, SES envelope-from=
            dom = _ar_value(text, "smtp.mailfrom") or _ar_value(text, "envelope-from")
        elif method == "dkim":
            dom = _ar_value(text, "header.d") or _ar_value(text, "header.i")
        else:
            dom = _ar_value(text, "header.from")
        if _domain_aligned(dom, from_domain):
            return "pass"
    return "fail"


def handler(event, context):
    if isinstance(event, dict) and event.get("fridge_daily"):
        return {"ok": True, "daily": daily_job()}
    for record in event.get("Records", []):
        key = record["s3"]["object"]["key"]
        raw = s3().get_object(Bucket=BUCKET, Key=key)["Body"].read()
        msg = BytesParser(policy=policy.default).parsebytes(raw)
        sender = (msg.get("From", "").split("<")[-1].rstrip(">").strip() or msg.get("From", "")).lower()
        cfg = get_config()
        allowed = is_allowed(sender)
        if allowed:
            verdict = sender_auth_verdict(msg, sender)
            if verdict == "missing":
                print(f"no SES Authentication-Results on mail from {sender}; trusting From as before")
            elif verdict == "fail":
                # Not replying: the reply would go to the forged
                # address (backscatter). Treated as unauthenticated.
                print(f"dropping mail claiming {sender}: SPF and DKIM both fail alignment")
                continue
        is_guest = not allowed and guest_access_open(cfg)
        gate_on = bool(ALLOWED) or load_households() is not None
        if gate_on and not allowed and not is_guest:
            print(f"dropping mail from non-allowlisted sender {sender}")
            continue
        subject = msg.get("Subject", "") or ""

        images = []
        body_text = ""
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = (part.get("Content-Disposition") or "").lower()
            if ctype.startswith("image/") or "attachment" in disp and ctype in ("image/jpeg", "image/png", "image/heic"):
                payload = part.get_payload(decode=True)
                if payload:
                    images.append(payload)
            elif ctype == "text/plain" and "attachment" not in disp and not body_text:
                try:
                    body_text = part.get_content()
                except Exception:
                    body_text = ""

        # Group routing: a '<Group>:' subject prefix or a 'group <name>'
        # body line aims the email; otherwise the sender's default (or
        # only) group. Ambiguous or foreign groups stop here with a
        # helpful reply - nothing is ever filed into the wrong album.
        groups = get_groups()
        selector, subject, body_text = extract_selector(subject, body_text, groups)
        if is_guest:
            route = {"group": hh_group_names(groups)[0] if groups else "",
                     "household": "", "role": "user", "name": ""}
        else:
            route = resolve_route(sender, selector)
        if route.get("error") == "not_member":
            send_reply(sender, "Fridge Album: wrong group",
                       f"You are not a member of the {route['group']} group, so this email was not "
                       "added anywhere. Your groups: " +
                       (", ".join(m["group"] for m in sender_memberships(sender)) or "none") + ".")
            continue
        if route.get("error") == "ambiguous":
            names = ", ".join(m["group"] for m in route["memberships"])
            send_reply(sender, "Fridge Album: which group?",
                       f"You belong to more than one group ({names}) and have no default group, "
                       "so this email was not added anywhere. Start the subject with the group "
                       "name, like 'River Cousins: ls' or 'Maple Family: <photo caption>', or put 'group <name>' "
                       "as the first line of the body.")
            continue
        group = route.get("group", "")

        if images:
            if is_guest:
                limit = int(cfg.get("photos_per_email", 3))
            else:
                limit = upload_limit(sender)
            # Daily per-sender cap (config), counted across the table.
            cap = int(cfg.get("photos_per_sender_per_day", 0))
            if cap > 0 and not is_guest:
                today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                already = sum(1 for i in table().scan().get("Items", [])
                              if i.get("uploader") == sender and str(i.get("added_at", "")).startswith(today))
                limit = max(0, min(limit, cap - already))
            added, pending, notes = [], [], []
            caps = body_captions(body_text, len(images)) if len(images) > 1 else []
            for idx, data in enumerate(images[:limit]):
                if len(images) == 1:
                    caption = subject if cfg.get("subject_as_caption") else ""
                else:
                    caption = caps[idx] if idx < len(caps) else ""
                pid, outcome = add_photo(data, sender, caption, route)
                if outcome == "pending":
                    pending.append(pid)
                elif outcome == "bumped":
                    notes.append(f"#{pid} was already in the album - re-shared, so it counts as freshly added.")
                elif outcome == "duplicate":
                    notes.append(f"One photo was already in the album as #{pid} and duplicates are set to reject.")
                else:
                    added.append(pid)
            if len(images) > limit:
                notes.append(f"Only {limit} photo(s) per email are added; the rest were ignored.")
            rebuild_manifest(group)
            items = active_photos(group)
            body = ""
            if added:
                body += f"Added photo(s) {added}. "
            if pending:
                body += f"Photo(s) {pending} are waiting for an admin to approve them (first photos from a new sender). "
                for admin in admin_addresses(group):
                    if admin != sender:
                        send_reply(admin, "Fridge Album: approval needed",
                                   f"{display_name(sender)} ({sender}) sent photo(s) {pending} to the {group} album. "
                                   f"Reply '{group}: approve {pending[0]}' to put them in the album.")
            label = f"The {group} album" if group else "The album"
            body += f"{label} now has {len(items)} of {int(cfg.get('album_size', MAX_PHOTOS))}."
            if notes:
                body += "\n" + "\n".join(notes)
            send_reply(sender, f"Fridge Album: added {added or pending}",
                       body + "\n\n" + listing_text(items, group))
        else:
            if is_guest:
                print(f"guest {sender} sent no photos; commands are not for guests")
                continue
            cmd, ids, rest = parse_command(subject, body_text)
            handle_command(cmd, ids, rest, sender, route)
    return {"ok": True}
