"""Fridge Album configuration registry - the single source of truth.

Every configurable behavior in the system is declared here, once:
its key, type, default, validation range, scope, and the prose that
documents it. Three consumers read this file:

  * the email processor (validates `config set`, stores values on the
    DynamoDB meta item, applies server-side settings),
  * the sync Lambda (merges album values with per-device overrides
    into the manifest each unit downloads),
  * tools/gen_config_docs.py, which generates docs/CONFIG.md from the
    same data - so the documentation cannot drift from the code. A
    test (tests/test_config_docs.py) fails if CONFIG.md is stale.

RULE FOR FUTURE CHANGES: adding a setting, changing a default or a
range, changing what a setting does, or retiring one all start here,
in this file, in the same commit as the behavior change, followed by
regenerating docs/CONFIG.md. See docs/CONFIG.md's header.

Scopes:
  album  - one value for the whole album.
  device - an album-wide default that each unit may override
           (config device <unit> set <key> <value>).
"""

import re
from datetime import date

# ---------------------------------------------------------------- spec
# type: int | float | bool | enum | time (HH:MM) | date (YYYY-MM-DD) | str
# "device": True means per-device overridable.

SPEC = {
    # ---------------------------------------------------------- rotation
    "rotation_minutes": dict(
        type="int", default=30, min=1, max=1440, device=True, category="Rotation & timing",
        doc="Minutes each photo stays on screen before the album advances. This is the single biggest battery dial: a full 4-color refresh takes ~40 seconds of real work, so halving the interval roughly doubles refresh energy. Applies to a unit's awake rotation; deep-sleep scheduling (when built) derives its wake cadence from the same value."),
    "active_start": dict(
        type="time", default="06:00", device=True, category="Rotation & timing",
        doc="Local time (per the unit's tz_offset_minutes) when rotation starts for the day. Outside active hours the panel simply holds the current photo - e-ink uses no power to keep an image up."),
    "active_end": dict(
        type="time", default="24:00", device=True, category="Rotation & timing",
        doc="Local time when rotation stops for the night. 24:00 means midnight. The last photo of the evening stays on the fridge overnight."),
    "weekend_active_start": dict(
        type="time", default="06:00", device=True, category="Rotation & timing",
        doc="Saturday/Sunday variant of active_start, used only when weekend_schedule is on."),
    "weekend_active_end": dict(
        type="time", default="24:00", device=True, category="Rotation & timing",
        doc="Saturday/Sunday variant of active_end, used only when weekend_schedule is on."),
    "weekend_schedule": dict(
        type="bool", default=False, device=True, category="Rotation & timing",
        doc="When on, units use weekend_active_start/weekend_active_end on Saturdays and Sundays instead of the weekday hours."),
    "order": dict(
        type="enum", choices=["shuffle", "sequential", "newest", "oldest"], default="shuffle", device=True, category="Rotation & timing",
        doc="How a unit picks the next photo. shuffle: a seeded random order, identical on every unit, re-seeded daily so all fridges show the same photo at the same time. sequential: album order by photo ID. newest/oldest: by upload date."),
    "reshuffle_nightly": dict(
        type="bool", default=True, device=True, category="Rotation & timing",
        doc="With order=shuffle, whether the shuffle seed changes daily (on) or stays fixed until the album changes (off)."),
    "sync_interval_minutes": dict(
        type="int", default=720, min=5, max=10080, device=True, category="Rotation & timing",
        doc="How often a unit checks the server for album/config/firmware changes, independent of rotation. 720 (12h) with nightly alignment is the battery-friendly default; development builds poll at a 5-minute floor so changes show up while you watch."),
    "slot_alignment": dict(
        type="enum", choices=["absolute", "wake"], default="absolute", device=True, category="Rotation & timing",
        doc="absolute: rotation slots are computed from the wall clock (slot = minutes since midnight / rotation_minutes), so every unit flips at the same moment and a unit that wakes late lands on the current slot's photo. wake: each unit simply advances one photo per interval from whenever it booted."),
    "hold": dict(
        type="bool", default=False, device=True, category="Rotation & timing",
        doc="Vacation pause. A held unit stops rotating and stops syncing (beyond a daily heartbeat) and sips power until hold is turned off. Set it before a household empties out for a month."),
    # ---------------------------------------------------------- battery
    "battery_saver_below_mv": dict(
        type="int", default=3500, min=0, max=4200, device=True, category="Battery & power",
        doc="Battery voltage (millivolts) below which battery saver engages: rotation and sync intervals are multiplied by battery_saver_factor. 0 disables the saver. The unit must be able to measure its battery for this to bite; units that cannot report voltage ignore it."),
    "battery_saver_factor": dict(
        type="int", default=3, min=2, max=8, device=True, category="Battery & power",
        doc="Interval multiplier while battery saver is engaged (see battery_saver_below_mv)."),
    "full_refresh_every": dict(
        type="int", default=12, min=1, max=100, device=True, category="Battery & power",
        doc="Every Nth display update is a full refresh cycle, which clears accumulated ghosting on the panel. Informational for now: this panel generation always full-refreshes; the value is carried so future panels/firmware can honor it."),
    "radio_windows": dict(
        type="bool", default=True, device=True, category="Battery & power",
        doc="When on, a unit only powers its Wi-Fi radio around sync events instead of staying associated. Off keeps the radio up (faster ad-hoc syncs, much worse battery)."),
    "plugged_in_mode": dict(
        type="bool", default=True, device=True, category="Battery & power",
        doc="When on, a unit that detects USB power relaxes: it polls at the development cadence and may apply firmware updates immediately. Off treats wall power exactly like battery."),
    "low_battery_screen": dict(
        type="bool", default=False, device=True, category="Battery & power",
        doc="When on, a unit whose battery falls below battery_saver_below_mv says so on the panel. When off (default), it just quietly slows down - the family-friendly choice."),
    # ---------------------------------------------------------- album rules
    "album_size": dict(
        type="int", default=36, min=1, max=200, device=False, category="Album & content",
        doc="Maximum photos in the album. Adding one past the cap evicts according to the eviction setting; pinned photos are never evicted. 36 with a 30-minute rotation is exactly one full day of photos."),
    "photos_per_email": dict(
        type="int", default=200, min=1, max=200, device=False, category="Album & content",
        doc="Sanity ceiling on how many photo attachments one email may add; extras are ignored. Deliberately not the quota: a household's slot share is the real limit, and it is enforced as photos arrive. The default (200, the largest album there is) means one email can carry a whole household's worth of photos."),
    "photos_per_sender_per_day": dict(
        type="int", default=0, min=0, max=100, device=False, category="Album & content",
        doc="Daily per-sender add cap. 0 means no daily cap (only photos_per_email applies). Useful when one enthusiastic relative discovers the album address."),
    "eviction": dict(
        type="enum", choices=["oldest_unpinned", "least_recently_shown"], default="oldest_unpinned", device=False, category="Album & content",
        doc="Which photo leaves when the album is full. oldest_unpinned: first in, first out. least_recently_shown: the photo no unit has displayed for the longest time (units report displays through the sync API; a photo never shown counts as shown at its upload time)."),
    "trash_days": dict(
        type="int", default=7, min=0, max=90, device=False, category="Album & content",
        doc="Days a removed photo stays restorable via the restore command. After that, a daily cleanup deletes its files for good. 0 means removed photos are gone immediately."),
    "duplicates": dict(
        type="enum", choices=["bump", "reject", "allow"], default="bump", device=False, category="Album & content",
        doc="What happens when someone emails a photo whose rendered frame is byte-identical to one already in the album. bump: treat it as a re-share - the existing photo's date refreshes so it rotates as if newly added. reject: reply that it is already in the album and add nothing. allow: add it as a second copy."),
    "subject_as_caption": dict(
        type="bool", default=True, device=False, category="Album & content",
        doc="When an email carries exactly one photo, its subject becomes the photo's caption. Turn off if subjects keep being junk like 'IMG_2041' or 'Sent from my iPhone'."),
    "new_sender_approval": dict(
        type="bool", default=False, device=False, category="Album & content",
        doc="When on, the first photos from a sender who has never added before wait in a pending state - not in the album, not on any fridge - until an admin approves them with 'approve <id>'. Once a sender has an approved photo, their later photos flow normally."),
    "pinned_slot": dict(
        type="enum", choices=["shuffle", "first"], default="shuffle", device=False, category="Album & content",
        doc="shuffle: pinned photos are just eviction-proof members of the album. first: pinned photos lead the manifest, so in sequential order they open the day (and with slot alignment they anchor the first slots)."),
    "guest_until": dict(
        type="date", default="", device=False, category="Album & content",
        doc="Guest access window: while this date is today or in the future, senders NOT on the allowlist may still add photos (photos only - no commands, no config, no exceptions). Set it for a party weekend; clear it (config reset guest_until) when the guests go home. Empty means no guest access."),
    # ---------------------------------------------------------- image pipeline
    "saturation": dict(
        type="float", default=1.45, min=0.0, max=3.0, device=False, category="Image processing",
        doc="Color saturation multiplier in the render pipeline. The 4-color panel washes colors out, so the default deliberately overshoots (1.45). Changing any image-processing setting re-renders every photo in the album from its stored original."),
    "contrast": dict(
        type="float", default=1.08, min=0.0, max=3.0, device=False, category="Image processing",
        doc="Contrast multiplier in the render pipeline. See saturation for the re-render behavior."),
    "sharpness": dict(
        type="float", default=1.5, min=0.0, max=4.0, device=False, category="Image processing",
        doc="Sharpness multiplier in the render pipeline. E-ink softens edges; 1.5 was chosen by eye on the real panel. See saturation for the re-render behavior."),
    "dither": dict(
        type="enum", choices=["floyd", "atkinson", "bayer"], default="floyd", device=False, category="Image processing",
        doc="How continuous tones are broken into the panel's 4 colors. floyd (Floyd-Steinberg): finest detail, can look noisy in skies. atkinson: punchier, loses some shadow detail. bayer (ordered): visible crosshatch pattern, very stable across photos. See saturation for the re-render behavior."),
    "crop": dict(
        type="enum", choices=["center", "fit"], default="center", device=False, category="Image processing",
        doc="center: crop the photo to the panel's aspect ratio (fills the screen, edges lost). fit: shrink the whole photo to fit and pad with white bars (nothing lost, smaller image). See saturation for the re-render behavior."),
    "caption_bar": dict(
        type="bool", default=False, device=False, category="Image processing",
        doc="When on, renders reserve a white strip at the bottom of every frame carrying the photo's caption and date, printed into the image itself - the only caption a fridge can show, since the panel has no other UI. The photo shrinks slightly to make room. See saturation for the re-render behavior."),
    # ---------------------------------------------------------- display & behavior
    "status_screens": dict(
        type="enum", choices=["chatty", "quiet"], default="chatty", device=True, category="Display & behavior",
        doc="chatty: the panel explains problems in words (no Wi-Fi, server down, album empty) - right for development. quiet: a unit keeps the last good photo up and only shows a problem screen after error_grace consecutive failures - right for a family's kitchen."),
    "error_grace": dict(
        type="int", default=3, min=0, max=10, device=True, category="Display & behavior",
        doc="Consecutive failed syncs a unit tolerates silently before surfacing a problem screen (in quiet mode). 0 means complain immediately."),
    "overlay": dict(
        type="bool", default=True, device=True, category="Display & behavior",
        doc="The small debug box in the corner of each photo: position in the album (e.g. #2/5) and the photo's filename. Development builds honor it; turn it off per unit when a fridge graduates to a family kitchen."),
    "title_cards": dict(
        type="bool", default=True, device=True, category="Display & behavior",
        doc="When a photo has a label (see special_dates), the unit draws the label as a banner across the top of the frame. Turn off to show special-date photos unadorned."),
    # ---------------------------------------------------------- devices
    "device_name": dict(
        type="str", default="", device=True, category="Devices",
        doc="Human name for a unit, e.g. 'Kitchen fridge'. Shown in the devices listing and in replies. Set per unit with config device <unit> set device_name <name>."),
    "timezone": dict(
        type="enum", choices=["", "UTC", "America/New_York", "America/Chicago",
                              "America/Denver", "America/Phoenix", "America/Los_Angeles",
                              "America/Anchorage", "America/Juneau", "America/Nome",
                              "America/Indiana/Indianapolis", "America/Boise",
                              "Pacific/Honolulu", "America/Puerto_Rico"],
        default="", device=True, category="Devices",
        doc="The unit's time zone by name. When set, the unit computes local time from the zone's real rules, so daylight saving starts and ends on the right days by itself - nobody bumps anything twice a year. Set per unit (each household lives in its own zone): config device <unit> set timezone America/Los_Angeles. Empty means no zone: the unit falls back to tz_offset_minutes. The firmware carries POSIX rules for the zones listed here; a zone the firmware does not know is ignored and the offset applies."),
    "tz_offset_minutes": dict(
        type="int", default=0, min=-840, max=840, device=True, category="Devices",
        doc="The unit's fixed offset from UTC in minutes (US Pacific standard time: -480; US Central: -360), used only when timezone is empty. Active hours and slot alignment are computed in this local time. A fixed offset does not track daylight saving - prefer timezone, which does."),
    "firmware_channel": dict(
        type="enum", choices=["stable", "canary"], default="stable", device=True, category="Devices",
        doc="Which published firmware this unit accepts. canary units get new builds first and prove them; stable units follow once a build is promoted. See docs/OTA.md."),
    "firmware_update": dict(
        type="enum", choices=["auto", "boot", "off"], default="auto", device=True, category="Devices",
        doc="auto: a unit downloads and applies a verified update when it finds one at sync time. boot: updates are applied only when the unit was power-cycled or reset (a human touched it - the EN button is consent). off: never update over the air."),
    # ---------------------------------------------------------- observability
    "heartbeat": dict(
        type="bool", default=True, device=True, category="Observability",
        doc="Units check in on every sync (firmware version, config version, current photo, battery when measurable). The check-ins power the devices command and the silence alerts."),
    "silent_alert_days": dict(
        type="int", default=0, min=0, max=30, device=False, category="Observability",
        doc="If a unit has not checked in for this many days, the daily job emails the admins about it. 0 disables silence alerts."),
    # ---------------------------------------------------------- fun
    "vault_slot": dict(
        type="bool", default=False, device=False, category="Fun",
        doc="Once a day, the daily job resurrects one random photo from the trash (if any are within their retention window) and adds it back as a one-day guest in the album. Nostalgia, automated."),
    "special_dates": dict(
        type="str", default="", device=False, category="Fun",
        doc="Date-to-photo labels in the form MM-DD:photo_id:Banner text, comma separated - e.g. '12-25:14:Merry Christmas, 06-20:9:Happy birthday'. On that date the named photo carries the banner text in the manifest, and units with title_cards on draw it across the frame. The photo still has to be in the album."),
    "invert_day": dict(
        type="bool", default=False, device=False, category="Fun",
        doc="On April 1st, newly rendered photos invert their palette (black and white swap; red and yellow swap). Existing frames are not re-rendered - only photos added on the day itself. April Fools, opt-in, off by default, obviously."),
}

IMAGE_KEYS = {"saturation", "contrast", "sharpness", "dither", "crop", "caption_bar"}
CATEGORIES = []
for _k, _v in SPEC.items():
    if _v["category"] not in CATEGORIES:
        CATEGORIES.append(_v["category"])

_TRUE = {"on", "true", "yes", "1"}
_FALSE = {"off", "false", "no", "0"}


def _real_date(raw: str) -> bool:
    """True when raw (YYYY-MM-DD) is an actual calendar date."""
    try:
        date.fromisoformat(raw)
        return True
    except ValueError:
        return False


def defaults() -> dict:
    return {k: v["default"] for k, v in SPEC.items()}


def parse_value(key: str, raw: str):
    """Parse a user-supplied string for key. Returns (value, error)."""
    spec = SPEC.get(key)
    if spec is None:
        return None, f"Unknown setting '{key}'. Send 'config' for the full list."
    t = spec["type"]
    raw = (raw or "").strip()
    try:
        if t == "int":
            value = int(raw)
        elif t == "float":
            value = float(raw)
        elif t == "bool":
            low = raw.lower()
            if low in _TRUE:
                value = True
            elif low in _FALSE:
                value = False
            else:
                return None, f"{key} is on/off - use 'on' or 'off'."
        elif t == "enum":
            # Case-insensitive match, canonical spelling returned:
            # most choices are lowercase, but time zone names are not.
            value = next((c for c in spec["choices"] if c.lower() == raw.lower()), None)
            if value is None:
                return None, f"{key} must be one of: {', '.join(spec['choices'])}."
        elif t == "time":
            m = re.match(r"^(\d{1,2}):(\d{2})$", raw)
            if not m or int(m.group(1)) > 24 or int(m.group(2)) > 59 or (int(m.group(1)) == 24 and int(m.group(2)) != 0):
                return None, f"{key} must be a time like 06:00 or 24:00."
            value = f"{int(m.group(1)):02d}:{int(m.group(2)):02d}"
        elif t == "date":
            if raw == "":
                value = ""
            elif re.match(r"^\d{4}-\d{2}-\d{2}$", raw) and _real_date(raw):
                value = raw
            else:
                return None, f"{key} must be a date like 2026-12-25 (or 'reset' to clear)."
        else:  # str
            value = raw
    except (ValueError, TypeError):
        return None, f"Could not parse '{raw}' as {t} for {key}."
    if t in ("int", "float"):
        if "min" in spec and value < spec["min"]:
            return None, f"{key} must be at least {spec['min']}."
        if "max" in spec and value > spec["max"]:
            return None, f"{key} must be at most {spec['max']}."
    return value, None


def from_store(stored) -> dict:
    """Effective album config: defaults overlaid with stored values.

    Stored values come from DynamoDB, where numbers arrive as Decimal;
    coerce them back to the spec's types.
    """
    cfg = defaults()
    if stored:
        for key, val in stored.items():
            if key not in SPEC:
                continue
            t = SPEC[key]["type"]
            try:
                if t == "int":
                    cfg[key] = int(val)
                elif t == "float":
                    cfg[key] = float(val)
                elif t == "bool":
                    cfg[key] = bool(val)
                else:
                    cfg[key] = str(val)
            except (ValueError, TypeError):
                pass
    return cfg


def merge_device(album_cfg: dict, overrides) -> dict:
    """Album config + one device's overrides (only device keys apply)."""
    cfg = dict(album_cfg)
    if overrides:
        for key, val in overrides.items():
            if key in SPEC and SPEC[key].get("device"):
                cfg[key] = val
    return cfg


def format_value(key: str, value) -> str:
    if isinstance(value, bool):
        return "on" if value else "off"
    return str(value)


def listing(cfg: dict, title: str = "Fridge Album configuration") -> str:
    """Human-readable dump of a config dict, grouped by category."""
    lines = [title, ""]
    current = None
    for key, spec in SPEC.items():
        if spec["category"] != current:
            current = spec["category"]
            lines.append(f"[{current}]")
        mark = "" if cfg.get(key) == spec["default"] else "  (changed)"
        lines.append(f"  {key} = {format_value(key, cfg.get(key))}{mark}")
    lines.append("")
    lines.append("Change one with: config set <key> <value>  (admins)")
    lines.append("Per unit: config device <unit-id> set <key> <value>")
    lines.append("Undo one with: config reset <key>")
    return "\n".join(lines)
