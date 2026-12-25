#!/usr/bin/env python3
"""Break a SACRIFICIAL Fridge Album unit on purpose, so recovery can
be tested against real breakage (docs/RECOVERY.md, bench matrix).

    python3 tools/break_unit.py <breakage> [--port /dev/cu.usbserial-X] --yes-this-is-a-sacrificial-unit
    python3 tools/break_unit.py <breakage> --mock          # no unit: fake unit in-process
    python3 tools/break_unit.py <breakage> --dry-run       # print the payload (secrets masked)

Breakages (all value-level, over the normal provisioning channel):

  wrong-password    keep the SSID, store a wrong Wi-Fi password
  no-such-network   store an SSID that does not exist
  wrong-api         full payload with a dead API endpoint
  wrong-token       full payload with an invalid device token
  wipe              NOT SUPPORTED: the firmware has no wipe command
                    (see docs/RECOVERY.md); exits 3 without sending

wrong-password and no-such-network use the Wi-Fi-only change and need
the recovery firmware additions. wrong-api and wrong-token rewrite all
five fields, so the real values for the other fields come from
--ssid/--pass/--api/--token/--album or FRIDGE_WIFI_SSID,
FRIDGE_WIFI_PASSWORD, FRIDGE_API, FRIDGE_TOKEN, FRIDGE_ALBUM. This
tool never reads server/.env, server/households.json or
server/.device-token, and never prints passwords or tokens.

Undo any breakage with the recovery page, or tools/provision.py
--no-flash. Never point this at a family unit. Slot corruption and
other esptool-level breakage are out of scope (bench matrix).
"""

import argparse
import json
import os
import sys
import time

BREAKAGES = ("wrong-password", "no-such-network", "wrong-api", "wrong-token", "wipe")
BAD_PASS = "break-test-wrong-password"
BAD_SSID = "fridge-break-test-no-such-network"
BAD_API = "https://break-test.invalid/api"
BAD_TOKEN = "break-test-invalid-token"

# What a correctly broken unit reports afterwards (for the run log).
EXPECT = {
    "wrong-password": "JOIN ok=false reason=wrong_password; panel shows No Wi-Fi",
    "no-such-network": "JOIN ok=false reason=network_not_found; panel shows No Wi-Fi",
    "wrong-api": "JOIN ok=true, then MANIFEST_FAILED; panel shows Sync problem",
    "wrong-token": "JOIN ok=true, then MANIFEST_FAILED (HTTP 401); panel shows Sync problem",
}

WIPE_UNSUPPORTED = (
    "wipe: not possible over the provisioning channel. The firmware ignores a payload "
    "with an empty ssid (PROVISION_REJECTED no_ssid) and has no wipe command. The hook "
    "that would be needed is documented in docs/RECOVERY.md ({\"op\":\"wipe\"} -> "
    "prefs.clear() + restart). Bench route: esptool erase_region over the nvs partition. "
    "Nothing was sent.")


class UsageError(Exception):
    pass


# ---------- payloads ----------

def wifi_payload(ssid: str, password: str) -> str:
    """Wi-Fi-only change; same as protocol.js buildWifiPayload."""
    return json.dumps({"op": "wifi", "ssid": ssid, "pass": password}, separators=(",", ":")) + "\n"


def full_payload(ssid: str, password: str, api: str, token: str, album: str) -> str:
    """Same shape and key order as tools/provision.py provisioning_payload."""
    return json.dumps({"ssid": ssid, "pass": password, "api": api, "token": token, "album": album}) + "\n"


def build(breakage: str, values: dict, current_ssid: str = "") -> tuple:
    """(payload, ssid_the_unit_will_try). Raises UsageError."""
    if breakage == "wipe":
        raise UsageError(WIPE_UNSUPPORTED)
    if breakage == "wrong-password":
        ssid = values.get("ssid") or current_ssid
        if not ssid:
            raise UsageError("wrong-password needs the unit's current SSID (read from its STATE line, or --ssid).")
        return wifi_payload(ssid, BAD_PASS), ssid
    if breakage == "no-such-network":
        return wifi_payload(BAD_SSID, BAD_PASS), BAD_SSID
    if breakage in ("wrong-api", "wrong-token"):
        missing = [k for k in ("ssid", "api", "token") if not values.get(k)]
        if missing:
            raise UsageError(f"{breakage} rewrites every field; missing: {', '.join(missing)} "
                             "(flags or FRIDGE_* environment variables).")
        v = dict(values)
        if breakage == "wrong-api":
            v["api"] = BAD_API
        else:
            v["token"] = BAD_TOKEN
        return full_payload(v["ssid"], v.get("pass", ""), v["api"], v["token"], v.get("album", "")), v["ssid"]
    raise UsageError(f"unknown breakage {breakage!r}; one of {', '.join(BREAKAGES)}")


def masked(payload: str) -> str:
    """Payload for printing: password and token replaced."""
    obj = json.loads(payload)
    for k in ("pass", "token"):
        if k in obj and obj[k] not in (BAD_PASS, BAD_TOKEN):
            obj[k] = "***"
    return json.dumps(obj)


# ---------- line parsing (same grammar as protocol.js parseLine) ----------

def parse_line(raw: str) -> dict:
    line = raw.rstrip("\r\n").strip()
    for word in ("STATE", "JOIN"):
        if line.startswith(word + " {"):
            try:
                return {"type": word.lower(), "data": json.loads(line[len(word) + 1:]), "line": line}
            except ValueError:
                return {"type": "garbled", "line": line}
    simple = {"PROVISION_WINDOW": "window", "NEED_PROVISION": "need", "PROVISION_SAVED": "saved",
              "PROVISION_UNCHANGED": "unchanged", "PROVISION_CLOSED": "closed",
              "MANIFEST_FAILED": "manifest_failed", "WIFI_FAILED": "wifi_failed"}
    if line in simple:
        return {"type": simple[line], "line": line}
    if line.startswith("PROVISION_REJECTED"):
        return {"type": "rejected", "why": line[len("PROVISION_REJECTED"):].strip(), "line": line}
    return {"type": "log", "line": line}


# ---------- driver ----------

class Driver:
    """Runs one breakage over a transport with readline()/write()/now().
    readline() returns "" on timeout."""

    def __init__(self, transport, log=print, reset_wait=90, join_wait=90):
        self.t = transport
        self.log = log
        self.reset_wait = reset_wait
        self.join_wait = join_wait

    def read_until(self, types, seconds):
        end = self.t.now() + seconds
        while self.t.now() < end:
            raw = self.t.readline()
            if not raw:
                continue
            p = parse_line(raw)
            self.log("board: " + p["line"])
            if p["type"] in types:
                return p
        return None

    def open_window(self):
        """STATE from inside a listening window, or None."""
        self.t.write("STATE?\n")
        p = self.read_until(("state", "window", "need"), 3)
        if p and p["type"] == "state":
            # Could be the boot-time STATE (window not open yet).
            w = self.read_until(("window", "need"), 2)
            if not w:
                return p["data"]
        elif not p:
            self.log("No answer. Press EN on the unit (or replug it); waiting for it to boot ...")
            if not self.read_until(("window", "need"), self.reset_wait):
                return None
        self.t.write("STATE?\n")
        p = self.read_until(("state",), 3)
        return p["data"] if p else None

    def run(self, breakage, values):
        state = self.open_window()
        if state is None:
            return {"ok": False, "why": "unit never opened a listening window"}
        self.log(f"unit {state.get('unit')} fw {state.get('fw')} provisioned={state.get('provisioned')} ssid={state.get('ssid')!r}")
        payload, ssid = build(breakage, values, state.get("ssid", ""))
        self.log("sending: " + masked(payload))
        self.t.write(payload)
        ack = self.read_until(("saved", "unchanged", "rejected", "closed"), 4)
        if not ack or ack["type"] in ("closed", "rejected"):
            return {"ok": False, "why": f"unit did not accept the payload ({ack['line'] if ack else 'no answer'})"}
        join = self.read_until(("join",), self.join_wait)
        if not join:
            return {"ok": False, "why": "no JOIN report after the write"}
        result = {"ok": True, "breakage": breakage, "join": join["data"], "expected": EXPECT[breakage]}
        if join["data"].get("ok"):
            mf = self.read_until(("manifest_failed",), 30)
            result["manifest_failed"] = bool(mf)
        return result


# ---------- transports ----------

class SerialTransport:
    def __init__(self, port):
        import serial  # pyserial; only needed for a real port
        self.ser = serial.Serial(port, 115200, timeout=1)

    def write(self, text):
        self.ser.write(text.encode())

    def readline(self):
        return self.ser.readline().decode(errors="replace")

    def now(self):
        return time.time()


class FakeUnit:
    """In-process stand-in for the firmware's serial state machine
    (mirrors protocol.js MockUnit). Virtual clock: each empty read
    advances one second."""

    def __init__(self, ssid="Example-Home", password="example-pass-1", api="https://example.invalid/api",
                 token="example-token-not-real", album="fridge@example.invalid", networks=None,
                 running=False, api_ok=None, unit="02:00:00:00:00:01"):
        self.nvs = {"ssid": ssid, "pass": password, "api": api, "token": token, "album": album}
        self.networks = networks if networks is not None else {"Example-Home": "example-pass-1"}
        self.api_ok = api_ok or (lambda nvs: nvs["api"] == api and nvs["token"] == token)
        self.unit = unit
        self.clock = 0.0
        self.out = []
        self.written = []
        self.window_left = 0
        self.mode = "running" if running else "off"
        if not running:
            self.boot()

    def now(self):
        return self.clock

    def state_line(self):
        prov = bool(self.nvs["ssid"] and self.nvs["api"])
        return "STATE " + json.dumps({"unit": self.unit, "fw": "1.2.4", "provisioned": prov, "ssid": self.nvs["ssid"]})

    def boot(self):
        self.out += ["", "Fridge Album: wifi sync", self.state_line()]
        if not self.nvs["ssid"]:
            self.out.append("NEED_PROVISION")
            self._window(30, "need")
        else:
            self._window(6, "boot")

    def reset(self):
        self.mode = "off"
        self.boot()

    def _window(self, secs, ctx):
        self.out.append("PROVISION_WINDOW")
        self.mode, self.window_left, self.ctx = "window", secs, ctx

    def _end_window(self, saved=False, unchanged=False):
        if not saved and not unchanged:
            self.out.append("PROVISION_CLOSED")
        self.mode = "busy"
        if saved and self.ctx != "need":
            self.out.append("Reprovisioned, restarting")
            return self.boot()
        self._join()

    def _join(self):
        n = self.nvs
        self.out.append("Joining " + n["ssid"])
        if self.networks.get(n["ssid"]) == n["pass"]:
            self.out.append("WIFI_OK ip=192.0.2.10 rssi=-58")
            self.out.append("JOIN " + json.dumps({"ok": True, "ssid": n["ssid"], "rssi": -58}))
            self.out.append("Album is empty, nothing to show." if self.api_ok(n) else "MANIFEST_FAILED")
            self.mode = "running"
        else:
            reason, code = ("wrong_password", 15) if n["ssid"] in self.networks else ("network_not_found", 201)
            self.out += ["WIFI_FAILED", "JOIN " + json.dumps({"ok": False, "ssid": n["ssid"], "reason": reason, "code": code})]
            self._window(60, "retry")

    def readline(self):
        if self.out:
            return self.out.pop(0) + "\n"
        self.clock += 1
        if self.mode == "window":
            self.window_left -= 1
            if self.window_left <= 0:
                self._end_window()
        return ""

    def write(self, text):
        for line in text.splitlines():
            line = line.strip()
            if self.mode != "window":
                continue  # firmware reads serial only inside a window
            self.written.append(line)
            self._handle(line)

    def _handle(self, line):
        if line == "STATE?":
            self.out.append(self.state_line())
            self.window_left = max(self.window_left, 30)
            return
        if not line.startswith("{"):
            return
        try:
            obj = json.loads(line)
        except ValueError:
            obj = {}
        val = lambda k: obj.get(k) if isinstance(obj.get(k), str) else ""
        s = val("ssid")
        if val("op") == "wifi" and s:
            if not self.nvs["api"]:
                return self.out.append("PROVISION_REJECTED not_provisioned")
            if s == self.nvs["ssid"] and val("pass") == self.nvs["pass"]:
                self.out.append("PROVISION_UNCHANGED")
                return self._end_window(unchanged=True)
            self.nvs["ssid"], self.nvs["pass"] = s, val("pass")
            self.out.append("PROVISION_SAVED")
            return self._end_window(saved=True)
        if s:
            for k in ("ssid", "pass", "api", "token", "album"):
                self.nvs[k] = val(k)
            self.out.append("PROVISION_SAVED")
            return self._end_window(saved=True)
        self.out.append("PROVISION_REJECTED no_ssid")


# ---------- cli ----------

def values_from(args) -> dict:
    env = os.environ.get
    return {"ssid": args.ssid or env("FRIDGE_WIFI_SSID", ""), "pass": args.password or env("FRIDGE_WIFI_PASSWORD", ""),
            "api": args.api or env("FRIDGE_API", ""), "token": args.token or env("FRIDGE_TOKEN", ""),
            "album": args.album or env("FRIDGE_ALBUM", "")}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Break a sacrificial Fridge Album unit on purpose.")
    ap.add_argument("breakage", choices=BREAKAGES)
    ap.add_argument("--port")
    ap.add_argument("--mock", action="store_true", help="use an in-process fake unit (no hardware)")
    ap.add_argument("--dry-run", action="store_true", help="print the payload (secrets masked) and stop")
    ap.add_argument("--yes-this-is-a-sacrificial-unit", dest="confirmed", action="store_true")
    for f in ("ssid", "api", "token", "album"):
        ap.add_argument("--" + f, default="")
    ap.add_argument("--pass", dest="password", default="")
    a = ap.parse_args(argv)

    if a.breakage == "wipe":
        print(WIPE_UNSUPPORTED)
        return 3
    values = values_from(a)
    if a.mock:
        # Fake deployment values so wrong-api/wrong-token have something to keep.
        for k, v in (("ssid", "Example-Home"), ("pass", "example-pass-1"), ("api", "https://example.invalid/api"),
                     ("token", "example-token-not-real"), ("album", "fridge@example.invalid")):
            values[k] = values[k] or v
    try:
        if a.dry_run:
            payload, ssid = build(a.breakage, values, values.get("ssid") or "<current ssid>")
            print(masked(payload))
            return 0
        if a.mock:
            transport = FakeUnit()
            print("MOCK: fake unit, nothing real is touched.")
        else:
            if not a.confirmed:
                print("Refusing: this breaks the unit on purpose. Pass --yes-this-is-a-sacrificial-unit "
                      "(never on a family unit), or use --mock / --dry-run.", file=sys.stderr)
                return 2
            if not a.port:
                print("--port is required for a real unit (no auto-detect, on purpose).", file=sys.stderr)
                return 2
            transport = SerialTransport(a.port)
        result = Driver(transport).run(a.breakage, values)
    except UsageError as e:
        print(e, file=sys.stderr)
        return 2
    print(json.dumps(result, indent=1))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
