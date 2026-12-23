# First light checklist

1. Photo the driver board front/back before plugging anything in.
2. Keep the panel protective film on. Handle the panel by its edges; the ribbon is fragile.
3. FPC: open the latch, seat the ribbon straight and fully, close the latch. No force.
4. USB power only, no battery needed. Check battery polarity (+ marking) before ever plugging one in.
5. Build and flash: `pio run -t upload`, then `pio device monitor` at 115200.
6. Success = one full 4-color refresh showing Hello, Fridge! Photo the result.
   A blank panel after a refresh is data, not failure: photo it plus the serial log before changing anything.
