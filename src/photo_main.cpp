// Fridge Album - photo proof firmware (PlatformIO env "photo")
// Displays the photo packed in photo_data.h on the Waveshare 4.2" e-Paper (G).
// Generate photo_data.h with tools/convert_image.py.
// Packed 2bpp, codes 0 black, 1 white, 2 yellow, 3 red. See docs/PHOTO-PROOF.md.
#include <Arduino.h>
#include <SPI.h>
#include <GxEPD2_4C.h>
#include "photo_data.h"

SPIClass hspi(HSPI);

GxEPD2_4C<GxEPD2_420c_GDEY0420F51, GxEPD2_420c_GDEY0420F51::HEIGHT>
    display(GxEPD2_420c_GDEY0420F51(/*CS=*/15, /*DC=*/27, /*RST=*/26, /*BUSY=*/25));

void setup() {
  Serial.begin(115200);
  delay(100);
  Serial.println();
  Serial.println("Fridge Album: photo proof");

  hspi.begin(13, 12, 14, 15);
  display.epd2.selectSPI(hspi, SPISettings(4000000, MSBFIRST, SPI_MODE0));

  display.init(115200);
  display.setRotation(0);
  display.setFullWindow();

  display.firstPage();
  do {
    for (uint16_t y = 0; y < PHOTO_HEIGHT; y++) {
      for (uint16_t x = 0; x < PHOTO_WIDTH; x++) {
        uint32_t i = (uint32_t(y) * PHOTO_WIDTH + x);
        uint8_t b = pgm_read_byte(&photo_data[i / 4]);
        uint8_t pv = (b >> (6 - 2 * (x % 4))) & 0x03;
        uint16_t color = (pv == 0) ? GxEPD_BLACK : (pv == 1) ? GxEPD_WHITE : (pv == 2) ? GxEPD_YELLOW : GxEPD_RED;
        display.drawPixel(x, y, color);
      }
    }
  } while (display.nextPage());

  display.hibernate();
  Serial.println("Refresh done. Panel should show the photo.");
}

void loop() {}
