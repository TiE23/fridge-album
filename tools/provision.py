#!/usr/bin/env python3
"""Provision a Fridge Album unit over USB serial.

Run on the machine the ESP32 is plugged into, from the repo root:

    python3 tools/provision.py [--no-flash] [--per-device-token [--unit-id MAC]]

It flashes the wifi firmware (unless --no-flash), then sends the
board one JSON line with the Wi-Fi credentials, the sync API endpoint
(from your deployed stack) and the device token. The board stores
them in its NVS flash; nothing is written to disk here beyond what
already exists.

Device token: by default the shared token (server/.device-token).
With --per-device-token a fresh random token is generated for this
unit, stored as "token" on its record (devices/<mac>.json in the
album bucket, every other field preserved), read back to confirm,
and only then sent to the board in the same "token" field. If the
record write fails nothing is sent and the unit keeps whatever it
had. The unit id is the board's MAC: pass --unit-id, or it is read
over USB with PlatformIO's esptool. The token is never printed.
Requires the server code that accepts per-device tokens to be
deployed first (see SECURITY-AFP.md, migration sequence).

Wi-Fi credentials come from, in order:
  1. FRIDGE_WIFI_SSID / FRIDGE_WIFI_PASSWORD environment variables
  2. the master people file, server/households.json: each household
     can carry its own wifi {ssid, password}. Pick the household with
     --group <name> --household <name>, or choose from a list.
  3. tools/wifi.local.env (gitignored, legacy, same KEY=VALUE format)
  4. an interactive prompt (password typed hidden)

That way a household's credentials live in the one file the operator
already maintains, and tooling references them without anyone having
to retype - or read aloud.

Serial uses pyserial. If the interpreter running this script cannot
import it (common when `python3` is some other Python), the script
re-executes itself once with /usr/bin/python3, which is the
interpreter PlatformIO itself uses here.
"""

import getpass
import glob
import json
import os
import re
import secrets
import subprocess
import sys
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PIO = os.path.expanduser("~/Library/Python/3.9/bin/pio")
AWS = os.path.expanduser("~/Library/Python/3.9/bin/aws")

try:
    import serial
except ImportError:
    if not os.environ.get("FRIDGE_PROVISION_REEXEC"):
        for cand in ("/usr/bin/python3", "/Applications/Xcode.app/Contents/Developer/usr/bin/python3"):
            if os.path.exists(cand) and cand != sys.executable:
                env = dict(os.environ, FRIDGE_PROVISION_REEXEC="1")
                os.execve(cand, [cand, os.path.abspath(__file__)] + sys.argv[1:], env)
    sys.exit("pyserial is required (it ships with PlatformIO). Tried re-exec with the system python3 and still no luck.")


def find_port() -> str:
    ports = sorted(glob.glob("/dev/cu.usbmodem*") + glob.glob("/dev/cu.usbserial*") + glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*"))
    if not ports:
        sys.exit("No ESP32 serial port found. Is the board plugged in?")
    return ports[0]


def stack_output(key: str) -> str:
    out = subprocess.run(
        [AWS, "cloudformation", "describe-stacks", "--stack-name", "fridge-album",
         "--region", "us-west-2", "--output", "json"],
        capture_output=True, text=True)
    stacks = json.loads(out.stdout)["Stacks"]
    for o in stacks[0].get("Outputs", []):
        if o["OutputKey"] == key:
            return o["OutputValue"]
    sys.exit(f"Stack output {key} not found - is the backend deployed?")


MAC_RE = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")


def read_mac(port: str) -> str:
    """The board's Wi-Fi MAC via esptool (ships with PlatformIO)."""
    tool = os.path.expanduser("~/.platformio/packages/tool-esptool/esptool")  # esptool v5 binary
    if not os.path.exists(tool):
        sys.exit("esptool not found; pass --unit-id <mac> (shown on the unit's status screen).")
    out = subprocess.run([tool, "--port", port, "read-mac"], capture_output=True, text=True)
    m = re.search(r"MAC:\s*([0-9a-fA-F:]{17})", out.stdout)
    if not m:
        sys.exit("Could not read the board's MAC; pass --unit-id <mac>.")
    return m.group(1).lower()


def new_device_token() -> str:
    """Opaque random token; same generator deploy.sh uses for the shared one."""
    return secrets.token_urlsafe(24)


def device_record_with_token(record: dict, mac: str, token: str) -> dict:
    """The unit's record with its token set; every other field kept."""
    rec = dict(record) if isinstance(record, dict) else {}
    rec.setdefault("device", mac)
    rec["token"] = token
    return rec


def store_device_token(bucket: str, mac: str, token: str) -> None:
    """Write the token onto devices/<mac>.json and confirm by read-back.
    Exits (before anything is sent to the board) on any failure."""
    uri = f"s3://{bucket}/devices/{mac}.json"
    got = subprocess.run([AWS, "s3", "cp", uri, "-", "--region", "us-west-2"],
                         capture_output=True, text=True)
    record = {}
    if got.returncode == 0 and got.stdout.strip():
        try:
            record = json.loads(got.stdout)
        except Exception:
            sys.exit(f"{uri} exists but is not JSON; not touching it.")
    body = json.dumps(device_record_with_token(record, mac, token))
    put = subprocess.run([AWS, "s3", "cp", "-", uri, "--region", "us-west-2",
                          "--content-type", "application/json"],
                         input=body, capture_output=True, text=True)
    if put.returncode != 0:
        sys.exit("Could not store the per-device token on the unit's record; nothing sent to the board.")
    back = subprocess.run([AWS, "s3", "cp", uri, "-", "--region", "us-west-2"],
                          capture_output=True, text=True)
    try:
        ok = json.loads(back.stdout).get("token") == token
    except Exception:
        ok = False
    if not ok:
        sys.exit("Per-device token did not read back from the unit's record; nothing sent to the board.")
    print(f"Per-device token stored on devices/{mac}.json (value not shown).")


def provisioning_payload(ssid: str, password: str, api: str, token: str, album: str) -> str:
    """The one JSON line the board accepts. Shape is fixed by the
    firmware: the token goes in "token" whether shared or per-device."""
    return json.dumps({"ssid": ssid, "pass": password, "api": api, "token": token, "album": album}) + "\n"


def master_households() -> list:
    """[(group, household_dict)] from server/households.json (either
    file shape), or [] when there is no master file."""
    path = os.path.join(REPO, "server", "households.json")
    if not os.path.exists(path):
        return []
    try:
        data = json.load(open(path))
    except Exception:
        return []
    out = []
    if isinstance(data.get("groups"), list):
        for g in data["groups"]:
            for h in g.get("households") or []:
                out.append((g.get("name", ""), h))
    elif isinstance(data.get("households"), list):
        for h in data["households"]:
            out.append(("", h))
    return out


def wifi_credentials(group: str = "", household: str = "") -> tuple[str, str, str]:
    """(ssid, password, where) - where describes the source/household
    for the run log (never the password)."""
    ssid = os.environ.get("FRIDGE_WIFI_SSID", "")
    password = os.environ.get("FRIDGE_WIFI_PASSWORD", "")
    if ssid:
        return ssid, password, "environment"
    choices = [(g, h) for g, h in master_households()
               if isinstance(h.get("wifi"), dict) and h["wifi"].get("ssid")]
    picked = None
    if group or household:
        for g, h in choices:
            if (not group or g.lower() == group.lower()) and \
               (not household or (h.get("name") or "").lower() == household.lower()):
                picked = (g, h)
                break
        if picked is None:
            sys.exit(f"No household matching --group {group!r} --household {household!r} "
                     "with wifi set in server/households.json.")
    elif len(choices) == 1:
        picked = choices[0]
    elif len(choices) > 1:
        print("Households with Wi-Fi in server/households.json:")
        for i, (g, h) in enumerate(choices):
            print(f"  {i + 1}. {g} / {h.get('name')} ({h['wifi']['ssid']})")
        sel = input("Provision for which household? [number] ").strip()
        try:
            picked = choices[int(sel) - 1]
        except Exception:
            sys.exit("No household chosen.")
    if picked is not None:
        g, h = picked
        label = f"{g} / {h.get('name')}" if g else h.get("name", "")
        print(f"Using the Wi-Fi for household {label} from server/households.json.")
        print("Reminder: for this unit to serve that group's album, its MAC must be")
        print("listed under that household's 'units' in server/households.json,")
        print("and the file redeployed (./deploy.sh uploads it).")
        return h["wifi"]["ssid"], h["wifi"].get("password", ""), label
    envfile = os.path.join(REPO, "tools", "wifi.local.env")
    if os.path.exists(envfile):
        for line in open(envfile):
            line = line.strip()
            if line.startswith("FRIDGE_WIFI_SSID="):
                ssid = line.split("=", 1)[1]
            elif line.startswith("FRIDGE_WIFI_PASSWORD="):
                password = line.split("=", 1)[1]
        if ssid:
            return ssid, password, "tools/wifi.local.env"
    ssid = input("Wi-Fi SSID: ").strip()
    password = getpass.getpass("Wi-Fi password (hidden): ")
    return ssid, password, "prompt"


def flag_value(name: str) -> str:
    if name in sys.argv:
        i = sys.argv.index(name)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return ""


def main() -> None:
    skip = {flag_value("--group"), flag_value("--household"), flag_value("--unit-id")} - {""}
    args = [a for a in sys.argv[1:] if not a.startswith("--") and a not in skip]
    no_flash = "--no-flash" in sys.argv
    port = args[0] if args else find_port()
    api = stack_output("ApiEndpoint")
    album = stack_output("AlbumAddress")
    with open(os.path.join(REPO, "server", ".device-token")) as f:
        token = f.read().strip()
    ssid, password, _where = wifi_credentials(flag_value("--group"), flag_value("--household"))
    if "--per-device-token" in sys.argv:
        mac = (flag_value("--unit-id") or read_mac(port)).strip().lower()
        if not MAC_RE.match(mac):
            sys.exit(f"--unit-id must be a MAC like 44:1d:64:8c:11:4c, got {mac!r}")
        token = new_device_token()
        store_device_token(stack_output("BucketName"), mac, token)

    if not no_flash:
        print(f"Flashing wifi firmware to {port} ...")
        env = dict(os.environ, PATH=os.path.expanduser("~/Library/Python/3.9/bin") + ":" + os.environ["PATH"])
        r = subprocess.run([PIO, "run", "-e", "wifi", "-t", "upload", "--upload-port", port],
                           cwd=REPO, env=env)
        if r.returncode != 0:
            sys.exit("Flash failed.")

    print("Waiting for the provisioning window ...")
    payload = provisioning_payload(ssid, password, api, token, album)
    deadline = time.time() + 180
    sent = False
    with serial.Serial(port, 115200, timeout=1) as ser:
        time.sleep(0.5)
        ser.reset_input_buffer()
        while time.time() < deadline:
            line = ser.readline().decode(errors="replace").rstrip()
            if line:
                print("board:", line)
            if not sent and ("PROVISION_WINDOW" in line or "NEED_PROVISION" in line):
                ser.write(payload.encode())
                sent = True
                print("Credentials sent. Watching the board join and sync (Ctrl-C to stop) ...")
            if "Done." in line or "MANIFEST_FAILED" in line or "FRAME_FAILED" in line or "Album is empty" in line or "Dev mode:" in line:
                break
    print("Provisioning run complete.")


if __name__ == "__main__":
    main()
