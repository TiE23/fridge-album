# Photo proof - 2026-12-22

Goal: prove a real photo looks good on the panel before building the
album system around it. Result: proven, verified on the physical panel
and photographed on the panel.

## What was done

- Source photo: a busy test photograph, 3490x2617,
  already essentially 4:3, so the crop cost nothing.
- Pipeline: center-crop to 4:3, resize to 400x300, saturation x1.45,
  contrast x1.08, sharpness x1.5, Floyd-Steinberg dither to the panel's
  4 colors (black, white, yellow, red), packed 2 bits/pixel = 30,000 bytes.
  The pipeline now lives in `tools/convert_image.py`.
- Firmware: `src/photo_main.cpp` (PlatformIO env `photo`) decodes the
  packed data pixel by pixel through GxEPD2 drawPixel and does one full
  refresh. `src/photo_data.h` in the repo is a synthetic test
  card produced by the same pipeline (the original proof photo
  is not included).
- Upload and refresh verified over serial:
  `_refresh : 41013001`, `_PowerOff`, `Refresh done.`

## How it looked (photo of the panel, 2026-12-22)

- Everyone recognisable; faces and glasses survive the dither.
- A white subject on a light background - the hardest case - reads clearly.
- Skin tones lean red/pink; the palette has only red and yellow to
  build flesh from. Acceptable, slightly sunburned.
- Saturated clothing goes solid (an orange garment renders red).
- In person the panel looks softer and more photographic than the
  pixel simulation; the dither mostly disappears at fridge distance.
- Note: the proof was viewed through the protective film (red pull tab
  still on). Peeling it will make the image a touch crisper.

## Reproduce

```sh
python3 tools/convert_image.py YOUR_PHOTO.jpg --preview preview.png
pio run -e photo -t upload     # photo firmware
pio run -t upload              # back to the regular hello world
```

Refresh takes roughly 25-45 seconds for a full 4-color cycle.
The displayed image holds at zero power after refresh; the board can
be unplugged and the photo stays.
