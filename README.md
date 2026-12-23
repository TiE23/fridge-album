# Fridge Album

A shared family photo album on color e-ink fridge magnets.

* 4.2" 4-color e-ink display
* Shows the same photo, at the same time, in 4 households
* 36-photo shared album
* New photo every 30 minutes
* Add photos by email - no app
* Email commands: list, remove, pin, caption
* Syncs over Wi-Fi nightly
* Weeks to months per charge
* Magnetic fridge mount
* 3D-printed case (not designed yet)

## Hardware (prototype, 3 parts, no soldering)

1. Waveshare 4.2inch e-Paper (G) raw panel, 400x300, black/white/red/yellow, SKU 29926
2. Waveshare e-Paper ESP32 Driver Board (ESP32, Wi-Fi, FPC socket, battery connector/charging, USB-C)
3. 103450 3.7V 2000mAh LiPo, JST PH 2.0mm (4-pack bought for the 4 production units)

Panel ribbon plugs into the driver board. Battery plugs into the driver board.
Development and first light run on USB power alone, no battery needed.

## Status

- 2026-12-15: panel delivered, verified correct raw-display-only variant.
- 2026-12-18: ESP32 driver board delivered.
- Batteries: estimated Dec 25 - Jan 4, not blocking.
- 2026-12-22: hello world running on real hardware (full 4-color refresh,
  verified on the panel). Repo created, PlatformIO set up on the Neo.
- 2026-12-22: photo proof verified on the panel - a real family photo,
  dithered to 4 colors at 400x300, looks genuinely good. See
  `docs/PHOTO-PROOF.md`.
- Held here. Next steps when development resumes: Wi-Fi join + fetch a
  packed image over the network, then the album rotation and the email
  backend (Cloudflare). Case design after the real stack is measured.

## Configuration

Every behavior setting (rotation, sync cadence, quotas, image
processing, per-unit overrides, firmware channels, and the fun stuff)
is declared once in `server/album_config.py` and documented in the
generated `docs/CONFIG.md`. Change settings by emailing `config`,
`config set <key> <value>`, etc. to the album address.

**Documentation rule:** adding a setting, changing a default, a
range, or what a setting does, or retiring one, starts in
`server/album_config.py`, lands in the same commit as the behavior
change, and includes a regenerated `docs/CONFIG.md`
(`python3 tools/gen_config_docs.py`). The test
`server/tests/test_config_docs.py` fails if the document is stale,
so a green suite means the docs match the code.

Firmware updates are over-the-air; the design and its safety rules
live in `docs/OTA.md`.

## Build / flash

PlatformIO, Arduino framework, board `esp32dev`. On the Neo, PlatformIO
6.1.18 was installed with pip (`python3 -m pip install --user
platformio==6.1.18`, system Python is 3.9), so it lives in
`~/Library/Python/3.9/bin` - add that to PATH first.

```sh
pio run                # build the regular firmware (hello world)
pio run -t upload      # flash it (board on /dev/cu.usbmodem*)
pio device monitor     # serial log, 115200
```

A full 4-color refresh takes roughly 25-45 seconds. The image holds at
zero power afterwards.

### Photo firmware

```sh
python3 tools/convert_image.py YOUR_PHOTO.jpg --preview preview.png
pio run -e photo -t upload
```

`tools/convert_image.py` crops to 4:3, resizes to 400x300, enhances, and
Floyd-Steinberg dithers to the panel's 4 colors, writing packed 2bpp data
to `src/photo_data.h` (30,000 bytes). The `photo` env builds
`src/photo_main.cpp`, which draws that data and refreshes once.

Driver: GxEPD2 class `GxEPD2_420c_GDEY0420F51` (GxEPD2_4C family).
Waveshare ESP32 Driver Board pin mapping (from the GxEPD2_WS_ESP32_Driver example):
BUSY 25, RST 26, DC 27, CS 15, CLK 13, DIN 14, with SPI remapped via HSPI.

Caveat: Waveshare's manual for this driver board predates the (G) panel
generation and lists panels only up to (C). Trust the GxEPD2 driver class
and its board-specific example over the manual's supported-panel list.

## Plan doc

An email-in shared album with seeded-shuffle sync, so every
frame shows the same photo at the same time, on a serverless
email backend (AWS SES + Lambda + S3).
