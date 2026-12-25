# Fridge Album

A shared family photo album on color e-ink fridge frames. Anybody in
the family emails photos to one address; every frame, in every house,
shows the same photo at the same time. No app, no accounts, no feed:
just email, the way you'd send a photo to grandma, except it lands on
her fridge.

* 4.2" 4-color e-ink display (black, white, red, yellow), 400x300
* Every frame in a group shows the same photo at the same time
* 36-photo shared album per group, new photo every 30 minutes
* Photos arrive by email; the frame dithers them to 4 colors for you
* The whole album is run by email commands: `ls`, `rm`, `pin`,
  `caption`, `restore`, `who`, `orientation`, `clear`, `config`,
  `devices`, `help`
* Groups > households > people: several families or houses can share
  one system without sharing albums
* Over-the-air firmware updates with canary and stable channels
* The frame explains its own problems on its own screen (no Wi-Fi,
  sync trouble, empty album), so a non-technical owner can report
  exactly what it says
* Weeks to months per charge (e-ink draws power only when changing)

## How it works

1. A family member emails photos to the album address.
2. AWS SES receives the mail and hands it to a Lambda, which crops,
   resizes, enhances, and Floyd-Steinberg dithers each photo to the
   panel's 4 colors, packed at 2 bits per pixel (30,000 bytes a
   frame). Originals are kept, so the album can be re-rendered when
   settings change.
3. Frames poll a small sync API, download the album manifest, and
   compute the same seeded shuffle locally, so every frame agrees on
   which photo is up without any of them talking to each other.
4. Commands are just emails: subject or first body line. `rm 3`
   removes a photo, `caption 2 Beach day` captions one, and a group
   prefix (`River Cousins: ls`) aims a command at one of your groups. Replies are plain,
   monospaced, and wrapped narrow enough to read on a phone.

Quotas are per household: each household in a group gets a share of
the group's 36 slots, and overflow evicts that household's oldest
unpinned photo, never anybody else's.

## Hardware (prototype, 3 parts, no soldering)

1. Waveshare 4.2inch e-Paper (G) raw panel, 400x300,
   black/white/red/yellow, SKU 29926
2. Waveshare e-Paper ESP32 Driver Board (ESP32, Wi-Fi, FPC socket,
   battery connector/charging, USB-C)
3. 103450 3.7V 2000mAh LiPo, JST PH 2.0mm

Panel ribbon plugs into the driver board. Battery plugs into the
driver board. Development runs on USB power alone, no battery needed.

Driver: GxEPD2 class `GxEPD2_420c_GDEY0420F51` (GxEPD2_4C family).
Pin mapping (from the GxEPD2_WS_ESP32_Driver example): BUSY 25,
RST 26, DC 27, CS 15, CLK 13, DIN 14, with SPI remapped via HSPI.

Caveat: Waveshare's manual for this driver board predates the (G)
panel generation and lists panels only up to (C). Trust the GxEPD2
driver class and its board-specific example over the manual's
supported-panel list.

## Status

Working, end to end. The backend is live on AWS, the first frame is
deployed in a real household and syncing, and parts for three more
frames are on hand or in transit. Current focus: the deep-sleep
power engine (the rotation engine ships in its always-awake form
first), battery life testing, and a 3D-printed case.

* `docs/PHOTO-PROOF.md` — the first real photo on the panel, and how
  the conversion pipeline was tuned.
* `docs/CONFIG.md` — every behavior setting, generated from code.
* `docs/OTA.md` — how over-the-air updates work and their safety
  rules.
* `server/SETUP.md` — build your own: the full walkthrough, from AWS
  account to a frame on your fridge.

## Configuration

Every behavior setting (rotation, sync cadence, quotas, image
processing, per-unit overrides, firmware channels, and the fun
stuff) is declared once in `server/album_config.py` and documented
in the generated `docs/CONFIG.md`. Change settings by emailing
`config`, `config set <key> <value>`, and friends to the album
address. Per-unit settings include a named time zone with real
daylight-saving rules, so frames flip their clocks on their own.

**Documentation rule:** adding a setting, changing a default, a
range, or what a setting does, or retiring one, starts in
`server/album_config.py`, lands in the same commit as the behavior
change, and includes a regenerated `docs/CONFIG.md`
(`python3 tools/gen_config_docs.py`). The test
`server/tests/test_config_docs.py` fails if the document is stale,
so a green suite means the docs match the code.

People, groups, households, and per-house Wi-Fi live in one
gitignored file, `server/households.json`; `server/SETUP.md`
explains the format, and `server/households.example.json` is a
complete fake example. Real values never enter the repo.

## Build / flash

PlatformIO, Arduino framework, board `esp32dev`.

```sh
pio run                # build the regular firmware
pio run -t upload      # flash it (board on /dev/cu.usbmodem*)
pio device monitor     # serial log, 115200
```

A full 4-color refresh takes roughly 25-45 seconds. The image holds
at zero power afterwards.

### Photo test firmware

```sh
python3 tools/convert_image.py YOUR_PHOTO.jpg --preview preview.png
pio run -e photo -t upload
```

`tools/convert_image.py` crops to 4:3, resizes to 400x300, enhances,
and Floyd-Steinberg dithers to the panel's 4 colors, writing packed
2bpp data to `src/photo_data.h` (30,000 bytes). The `photo` env
builds `src/photo_main.cpp`, which draws that data and refreshes
once.

### Server

```sh
cd server
python3 -m pip install -r requirements-dev.txt   # Pillow; tests fake AWS
for t in tests/test_*.py; do python3 "$t"; done  # every suite
./deploy.sh                       # validate, package, deploy (AWS)
```

## Repository layout

* `src/` — ESP32 firmware (album engine, status screens, OTA)
* `server/` — the AWS backend: CloudFormation template, processor
  and sync Lambdas, the config registry, and the test suites
* `tools/` — image conversion, provisioning, firmware publishing
* `docs/` — photo proof, configuration reference, OTA design

## License

0BSD. Do whatever you want with it, credit not required. See
`LICENSE`.
