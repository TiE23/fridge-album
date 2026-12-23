// Fridge Album - hello world
// One full 4-color refresh on a Waveshare 4.2" e-Paper (G) raw panel
// driven by the Waveshare e-Paper ESP32 Driver Board.
//
// Pin mapping from GxEPD2's GxEPD2_WS_ESP32_Driver example:
// BUSY -> 25, RST -> 26, DC -> 27, CS -> 15, CLK -> 13, DIN -> 14
// This board uses unusual SPI pins, so SPI is remapped via HSPI.

#include <Arduino.h>
#include <SPI.h>
#include <GxEPD2_4C.h>

SPIClass hspi(HSPI);

GxEPD2_4C<GxEPD2_420c_GDEY0420F51, GxEPD2_420c_GDEY0420F51::HEIGHT>
    display(GxEPD2_420c_GDEY0420F51(/*CS=*/15, /*DC=*/27, /*RST=*/26, /*BUSY=*/25));

void setup() {
  Serial.begin(115200);
  delay(100);
  Serial.println();
  Serial.println("Fridge Album: hello world");

  hspi.begin(13, 12, 14, 15); // SCK, MISO, MOSI, SS
  display.epd2.selectSPI(hspi, SPISettings(4000000, MSBFIRST, SPI_MODE0));

  display.init(115200);
  display.setRotation(0);
  display.setTextColor(GxEPD_BLACK);
  display.setFullWindow();

  display.firstPage();
  do {
    display.fillScreen(GxEPD_WHITE);
    // Color bars: black, red, yellow
    display.fillRect(20, 20, 110, 60, GxEPD_BLACK);
    display.fillRect(145, 20, 110, 60, GxEPD_RED);
    display.fillRect(270, 20, 110, 60, GxEPD_YELLOW);
    // Border
    display.drawRect(5, 5, 390, 290, GxEPD_BLACK);
    display.drawRect(7, 7, 386, 286, GxEPD_BLACK);
    // Text (default GFX font)
    display.setCursor(20, 120);
    display.setTextSize(3);
    display.println("Hello, Fridge!");
    display.setTextSize(2);
    display.setCursor(20, 170);
    display.println("Fridge Album");
    display.setCursor(20, 200);
    display.println("Hello, World!");
    display.setTextSize(1);
    display.setCursor(20, 250);
    display.println("Waveshare 4.2in e-Paper (G) 400x300");
    display.setCursor(20, 265);
    display.println("GxEPD2_420c_GDEY0420F51");
  } while (display.nextPage());

  display.hibernate();
  Serial.println("Refresh done. Panel should show Hello, Fridge!");
}

void loop() {
  // Hello world is one-and-done. E-ink holds the image at zero power.
}
