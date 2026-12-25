// Fridge Album - Wi-Fi sync firmware (PlatformIO env "wifi")
// Boots, joins the provisioned Wi-Fi, fetches the album manifest from
// the sync API, downloads the current photo's packed frame, shows it.
//
// No credentials live in this code. Provisioning happens over USB
// serial with tools/provision.py: right after boot the firmware opens
// a short PROVISION_WINDOW and accepts one JSON line:
//   {"ssid":"...","pass":"...","api":"https://...","token":"...",
//    "album":"fridge@..."}
// Values are stored in the ESP32's NVS flash and survive reflashing
// of the app (the NVS partition is not erased by a normal upload).
// Re-run provisioning any time to change networks or tokens.
// Recovery additions (STATE line, STATE? query, Wi-Fi-only change,
// JOIN result line) are documented in docs/RECOVERY.md.
//
// Display philosophy: headless units cannot show a serial log, so the
// panel itself is the debugger. Any failure draws a plain-language
// status screen saying what is wrong and what to do, with the facts
// needed to debug (network name, HTTP code, attempt count, when the
// last successful sync happened). Development builds are verbose on
// purpose; production builds will go quiet (keep the last photo, only
// surface persistent problems). Flip DEV_VERBOSE when that day comes.
//
// Prototype note: TLS certificate validation is disabled
// (setInsecure) until the CA bundle work lands. The device token
// still gates the API; do not treat this build as production.
#include <Arduino.h>
#include <SPI.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>
#include <Preferences.h>
#include <vector>
#include <Update.h>
#include <esp_ota_ops.h>
#include <esp_mac.h>
// SHA-256 is implemented locally (below) - self-contained frozen core.
#include <GxEPD2_4C.h>
#include <Fonts/FreeSans9pt7b.h>
#include <Fonts/FreeSansBold12pt7b.h>

#define DEV_VERBOSE true
#define FW_VERSION "1.2.4"

SPIClass hspi(HSPI);

GxEPD2_4C<GxEPD2_420c_GDEY0420F51, GxEPD2_420c_GDEY0420F51::HEIGHT>
    display(GxEPD2_420c_GDEY0420F51(/*CS=*/15, /*DC=*/27, /*RST=*/26, /*BUSY=*/25));

Preferences prefs;
String ssid, pass, api, token, albumAddr;

struct PhotoRef { int id; String key; String added; String label; };
std::vector<PhotoRef> albumPhotos;
long albumVersion = 0;
int currentIdx = 0;

// Parse every photo's id + key out of the manifest JSON.
void parseAlbum(const String &manifest) {
  albumPhotos.clear();
  int vPos = manifest.indexOf("\"version\":");
  if (vPos >= 0) albumVersion = manifest.substring(vPos + 10).toInt();
  int pos = 0;
  while (true) {
    int idPos = manifest.indexOf("\"id\":", pos);
    if (idPos < 0) break;
    int keyPos = manifest.indexOf("\"key\": \"", idPos);
    if (keyPos < 0) break;
    int keyEnd = manifest.indexOf('"', keyPos + 8);
    PhotoRef p;
    p.id = manifest.substring(idPos + 5).toInt();
    p.key = manifest.substring(keyPos + 8, keyEnd);
    int aPos = manifest.indexOf("\"added_at\": \"", keyEnd);
    if (aPos >= 0) {
      int aEnd = manifest.indexOf('"', aPos + 13);
      p.added = manifest.substring(aPos + 13, aEnd);
    }
    int lPos = manifest.indexOf("\"label\": \"", keyEnd);
    if (lPos >= 0 && lPos < manifest.indexOf("\"id\":", keyEnd)) {
      int lEnd = manifest.indexOf('"', lPos + 10);
      p.label = manifest.substring(lPos + 10, lEnd);
    }
    albumPhotos.push_back(p);
    pos = keyEnd;
  }
}

// ------------------------------------------------------------- config
// Album configuration arrives inside the manifest's "config" block
// (see album_config.py in the server - the registry is the doc).
// Values are read once per sync; defaults match the registry.
int cfgRotationMin = 30, cfgSyncMin = 720, cfgTzOffset = 0, cfgGrace = 3;
int cfgActiveStart = 360, cfgActiveEnd = 1440, cfgWkStart = 360, cfgWkEnd = 1440;
bool cfgWeekend = false, cfgReshuffle = true, cfgSlotAbsolute = true, cfgHold = false;
bool cfgOverlay = true, cfgQuiet = false, cfgHeartbeat = true, cfgTitleCards = true;
bool cfgPluggedMode = true;
String cfgOrder = "shuffle", cfgFwChannel = "stable", cfgFwMode = "auto";
long cfgVersionSeen = 0;

// ------------------------------------------------------------ time zones
// A little library of American time zones: IANA name -> POSIX TZ
// rule string. The M3.2.0/M11.1.0 form encodes the US daylight
// saving rules (spring forward the second Sunday of March, fall
// back the first Sunday of November), so once a zone is set the C
// library flips the offset on the right days by itself - nobody
// defines DST changes by hand, ever. Zones not in the table are
// ignored and the fixed tz_offset_minutes applies instead.
String cfgTimezone = "";
bool cfgTzActive = false;
struct TzRule { const char *name; const char *posix; };
static const TzRule TZ_TABLE[] = {
  {"UTC", "UTC0"},
  {"America/New_York", "EST5EDT,M3.2.0,M11.1.0"},
  {"America/Chicago", "CST6CDT,M3.2.0,M11.1.0"},
  {"America/Denver", "MST7MDT,M3.2.0,M11.1.0"},
  {"America/Phoenix", "MST7"},
  {"America/Los_Angeles", "PST8PDT,M3.2.0,M11.1.0"},
  {"America/Anchorage", "AKST9AKDT,M3.2.0,M11.1.0"},
  {"America/Juneau", "AKST9AKDT,M3.2.0,M11.1.0"},
  {"America/Nome", "AKST9AKDT,M3.2.0,M11.1.0"},
  {"America/Indiana/Indianapolis", "EST5EDT,M3.2.0,M11.1.0"},
  {"America/Boise", "MST7MDT,M3.2.0,M11.1.0"},
  {"Pacific/Honolulu", "HST10"},
  {"America/Puerto_Rico", "AST4"},
};

void applyTimezone(const String &name) {
  if (name == cfgTimezone) return;
  cfgTimezone = name;
  cfgTzActive = false;
  for (const auto &r : TZ_TABLE) {
    if (name == r.name) {
      setenv("TZ", r.posix, 1);
      tzset();
      cfgTzActive = true;
      Serial.printf("Timezone: %s (%s); DST handled by the zone rules\n", r.name, r.posix);
      return;
    }
  }
  setenv("TZ", "UTC0", 1);
  tzset();
  if (name.length())
    Serial.printf("Timezone '%s' is not in the library; using the fixed UTC offset\n", name.c_str());
}
String fwAvailVersion, fwAvailUrl, fwAvailSha;
long fwAvailSize = 0;

int jsonIntAfter(const String &s, const String &key, int from, int dflt) {
  int p = s.indexOf(key, from);
  if (p < 0) return dflt;
  return s.substring(p + key.length()).toInt();
}
String jsonStrAfter(const String &s, const String &key, int from) {
  int p = s.indexOf(key, from);
  if (p < 0) return "";
  int a = p + key.length();
  int b = s.indexOf('"', a);
  return b < 0 ? "" : s.substring(a, b);
}
bool jsonBoolAfter(const String &s, const String &key, int from, bool dflt) {
  int p = s.indexOf(key, from);
  if (p < 0) return dflt;
  String rest = s.substring(p + key.length(), p + key.length() + 6);
  if (rest.startsWith("true")) return true;
  if (rest.startsWith("false")) return false;
  return dflt;
}
int timeToMin(const String &hhmm, int dflt) {
  int c = hhmm.indexOf(':');
  if (c < 0) return dflt;
  return hhmm.substring(0, c).toInt() * 60 + hhmm.substring(c + 1).toInt();
}

void parseConfig(const String &manifest) {
  int cPos = manifest.indexOf("\"config\":");
  if (cPos < 0) return;
  int fPos = manifest.indexOf("\"firmware\":", cPos);
  int cEnd = fPos > 0 ? fPos : (int)manifest.length();
  cfgVersionSeen = jsonIntAfter(manifest, "\"config_version\":", 0, 0);
  cfgRotationMin = jsonIntAfter(manifest, "\"rotation_minutes\":", cPos, cfgRotationMin);
  cfgSyncMin = jsonIntAfter(manifest, "\"sync_interval_minutes\":", cPos, cfgSyncMin);
  cfgTzOffset = jsonIntAfter(manifest, "\"tz_offset_minutes\":", cPos, cfgTzOffset);
  applyTimezone(jsonStrAfter(manifest, "\"timezone\": \"", cPos));
  cfgGrace = jsonIntAfter(manifest, "\"error_grace\":", cPos, cfgGrace);
  cfgActiveStart = timeToMin(jsonStrAfter(manifest, "\"active_start\": \"", cPos), cfgActiveStart);
  cfgActiveEnd = timeToMin(jsonStrAfter(manifest, "\"active_end\": \"", cPos), cfgActiveEnd);
  cfgWkStart = timeToMin(jsonStrAfter(manifest, "\"weekend_active_start\": \"", cPos), cfgWkStart);
  cfgWkEnd = timeToMin(jsonStrAfter(manifest, "\"weekend_active_end\": \"", cPos), cfgWkEnd);
  cfgWeekend = jsonBoolAfter(manifest, "\"weekend_schedule\":", cPos, cfgWeekend);
  cfgReshuffle = jsonBoolAfter(manifest, "\"reshuffle_nightly\":", cPos, cfgReshuffle);
  cfgHold = jsonBoolAfter(manifest, "\"hold\":", cPos, cfgHold);
  cfgOverlay = jsonBoolAfter(manifest, "\"overlay\":", cPos, cfgOverlay);
  cfgHeartbeat = jsonBoolAfter(manifest, "\"heartbeat\":", cPos, cfgHeartbeat);
  cfgTitleCards = jsonBoolAfter(manifest, "\"title_cards\":", cPos, cfgTitleCards);
  cfgPluggedMode = jsonBoolAfter(manifest, "\"plugged_in_mode\":", cPos, cfgPluggedMode);
  String st = jsonStrAfter(manifest, "\"status_screens\": \"", cPos);
  if (st.length()) cfgQuiet = (st == "quiet");
  String ord = jsonStrAfter(manifest, "\"order\": \"", cPos);
  if (ord.length()) cfgOrder = ord;
  String sa = jsonStrAfter(manifest, "\"slot_alignment\": \"", cPos);
  if (sa.length()) cfgSlotAbsolute = (sa == "absolute");
  String ch = jsonStrAfter(manifest, "\"firmware_channel\": \"", cPos);
  if (ch.length()) cfgFwChannel = ch;
  String fm = jsonStrAfter(manifest, "\"firmware_update\": \"", cPos);
  if (fm.length()) cfgFwMode = fm;
  // Firmware offer for our channel.
  fwAvailVersion = ""; fwAvailUrl = ""; fwAvailSha = ""; fwAvailSize = 0;
  if (fPos >= 0) {
    int chPos = manifest.indexOf("\"" + cfgFwChannel + "\":", fPos);
    if (chPos >= 0) {
      fwAvailVersion = jsonStrAfter(manifest, "\"version\": \"", chPos);
      fwAvailSha = jsonStrAfter(manifest, "\"sha256\": \"", chPos);
      fwAvailSize = jsonIntAfter(manifest, "\"size\":", chPos, 0);
      // The binary itself is fetched through the sync API, which
      // hands out a fresh short-lived download URL per request.
      if (fwAvailVersion.length()) fwAvailUrl = api + "/firmware/" + cfgFwChannel;
    }
  }
  (void)cEnd;
}

// Problem screens: chatty mode shows them at once; quiet mode waits
// until failures exceed the grace count (config: status_screens,
// error_grace). Boot/provisioning/empty-album screens always show.
bool shouldShowProblem() {
  if (!cfgQuiet) return true;
  return (int)prefs.getUInt("fails", 0) > cfgGrace;
}

String deviceId() { return WiFi.macAddress(); }

String stemOf(const String &key) {
  String s = key;
  if (s.startsWith("frames/")) s = s.substring(7);
  if (s.endsWith(".bin")) s = s.substring(0, s.length() - 4);
  return s;
}

// ---------- provisioning ----------

// Extract "key":"value" from a flat JSON object, handling \" and \\.
String jsonValue(const String &json, const char *key) {
  String pat = String("\"") + key + "\"";
  int i = json.indexOf(pat);
  if (i < 0) return "";
  i = json.indexOf(':', i + pat.length());
  if (i < 0) return "";
  i = json.indexOf('"', i);
  if (i < 0) return "";
  String out;
  for (int j = i + 1; j < (int)json.length(); j++) {
    char c = json[j];
    if (c == '\\' && j + 1 < (int)json.length()) { out += json[j + 1]; j++; continue; }
    if (c == '"') break;
    out += c;
  }
  return out;
}

// ---------- recovery reporting (docs/RECOVERY.md) ----------
// Machine-readable lines for the recovery page and tools. Each is
// one line: a fixed word, a space, then a flat JSON object.
//   STATE {"unit":"AA:BB:..","fw":"1.2.4","provisioned":true,"ssid":"..."}
//   JOIN {"ok":true,"ssid":"...","rssi":-60}
//   JOIN {"ok":false,"ssid":"...","reason":"wrong_password","code":15}
// Never carries the Wi-Fi password, the token or the API endpoint.

String jsonEscape(const String &v) {
  String out;
  for (int i = 0; i < (int)v.length(); i++) {
    char c = v[i];
    if (c == '"' || c == '\\') { out += '\\'; out += c; }
    else if ((unsigned char)c < 0x20) out += ' ';
    else out += c;
  }
  return out;
}

// Station MAC from eFuse, so it is right before Wi-Fi is started
// (same value WiFi.macAddress() shows once the radio is up).
String unitIdEarly() {
  uint8_t m[6];
  esp_read_mac(m, ESP_MAC_WIFI_STA);
  char buf[18];
  snprintf(buf, sizeof(buf), "%02X:%02X:%02X:%02X:%02X:%02X", m[0], m[1], m[2], m[3], m[4], m[5]);
  return String(buf);
}

void printState() {
  String cur = prefs.getString("ssid", "");
  Serial.println(String("STATE {\"unit\":\"") + unitIdEarly() + "\",\"fw\":\"" FW_VERSION "\",\"provisioned\":" +
                 (cur.length() && prefs.getString("api", "").length() ? "true" : "false") +
                 ",\"ssid\":\"" + jsonEscape(cur) + "\"}");
}

// Listen for a provisioning JSON line for `seconds`. Returns true if
// new values were saved.
// Accepted lines:
//   {"ssid":..,"pass":..,"api":..,"token":..,"album":..}  full
//     provisioning (tools/provision.py; unchanged behavior)
//   {"op":"wifi","ssid":..,"pass":..}  change Wi-Fi only; api,
//     token and album are kept. Same SSID+password as stored ->
//     PROVISION_UNCHANGED and the window closes (no restart).
//   STATE?  print the STATE line; keeps the window open >= 30 s more
//     so a person at the recovery page is not racing a 6 s timer.
// The window ends with PROVISION_SAVED, PROVISION_UNCHANGED or
// PROVISION_CLOSED, so a tool always knows it is over.
bool provisionWindow(int seconds) {
  Serial.println("PROVISION_WINDOW");
  unsigned long end = millis() + (unsigned long)seconds * 1000;
  String line;
  while ((long)(end - millis()) > 0) {
    while (Serial.available()) {
      char c = Serial.read();
      if (c == '\n') {
        line.trim();
        if (line == "STATE?") {
          printState();
          if ((long)(end - millis()) < 30000) end = millis() + 30000;
        } else if (line.startsWith("{")) {
          String s = jsonValue(line, "ssid");
          bool wifiOnly = jsonValue(line, "op") == "wifi";
          if (wifiOnly && s.length()) {
            if (!prefs.getString("api", "").length()) {
              Serial.println("PROVISION_REJECTED not_provisioned");
            } else if (s == prefs.getString("ssid", "") && jsonValue(line, "pass") == prefs.getString("pass", "")) {
              Serial.println("PROVISION_UNCHANGED");
              return false;
            } else {
              prefs.putString("ssid", s);
              prefs.putString("pass", jsonValue(line, "pass"));
              Serial.println("PROVISION_SAVED");
              return true;
            }
          } else if (s.length()) {
            prefs.putString("ssid", s);
            prefs.putString("pass", jsonValue(line, "pass"));
            prefs.putString("api", jsonValue(line, "api"));
            prefs.putString("token", jsonValue(line, "token"));
            prefs.putString("album", jsonValue(line, "album"));
            Serial.println("PROVISION_SAVED");
            return true;
          } else {
            Serial.println("PROVISION_REJECTED no_ssid");
          }
        }
        line = "";
      } else if (c != '\r') {
        line += c;
      }
    }
    delay(10);
  }
  Serial.println("PROVISION_CLOSED");
  return false;
}

void loadConfig() {
  ssid = prefs.getString("ssid", "");
  pass = prefs.getString("pass", "");
  api = prefs.getString("api", "");
  token = prefs.getString("token", "");
  albumAddr = prefs.getString("album", "");
}

// ---------- status screens ----------

void displayBegin() {
  hspi.begin(13, 12, 14, 15);
  display.epd2.selectSPI(hspi, SPISettings(4000000, MSBFIRST, SPI_MODE0));
  display.init(115200);
  display.setRotation(0);
}

// Draw a plain-language status screen: bold title, wrapped body lines,
// and a footer with unit id + time (or uptime before NTP sync).
void drawStatus(const String &title, const String &body) {
  displayBegin();
  display.setRotation(0);
  display.setFullWindow();
  display.firstPage();
  do {
    display.fillScreen(GxEPD_WHITE);
    display.setTextColor(GxEPD_BLACK);
    display.setFont(&FreeSansBold12pt7b);
    display.setCursor(12, 32);
    display.print(title);
    display.drawFastHLine(12, 44, 376, GxEPD_RED);
    display.setFont(&FreeSans9pt7b);
    int y = 74;
    int start = 0;
    while (start < (int)body.length()) {
      int nl = body.indexOf('\n', start);
      String line = (nl < 0) ? body.substring(start) : body.substring(start, nl);
      display.setCursor(12, y);
      display.print(line);
      y += 22;
      if (nl < 0) break;
      start = nl + 1;
    }
    display.setFont();
    display.setTextColor(GxEPD_BLACK);
    display.setCursor(12, 282);
    struct tm t;
    if (getLocalTime(&t, 10)) {
      char buf[48];
      strftime(buf, sizeof(buf), "Unit %s  %Y-%m-%d %H:%M", &t);
      String mac = WiFi.macAddress();
      display.printf(buf, mac.c_str());
    } else {
      display.printf("Unit %s  up %lus", WiFi.macAddress().c_str(), millis() / 1000);
    }
  } while (display.nextPage());
  display.hibernate();
}

String lastOkText() {
  time_t last = (time_t)prefs.getULong("last_ok", 0);
  if (!last) return "never";
  struct tm t;
  localtime_r(&last, &t);
  char buf[24];
  strftime(buf, sizeof(buf), "%Y-%m-%d %H:%M", &t);
  return String(buf);
}

void noteFailure() { prefs.putUInt("fails", prefs.getUInt("fails", 0) + 1); }
void noteSuccess() {
  prefs.putUInt("fails", 0);
  prefs.putULong("last_ok", (unsigned long)time(nullptr));
}

// ---------- networking ----------

const char *wifiReason() {
  switch (WiFi.status()) {
    case WL_NO_SSID_AVAIL: return "network not found - wrong name, or out of range";
    case WL_CONNECT_FAILED: return "connection refused - usually a wrong password";
    case WL_CONNECTION_LOST: return "connection lost";
    case WL_DISCONNECTED: return "disconnected - usually a wrong password";
    default: return "unknown error";
  }
}

// Last station disconnect reason from the Wi-Fi driver (0 = none
// seen), so a failed join can say "wrong password" vs "not found".
volatile int lastDisconnectReason = 0;
bool joinEventsHooked = false;

const char *joinReasonClass(int code, wl_status_t st) {
  switch (code) {
    case WIFI_REASON_NO_AP_FOUND: return "network_not_found";
    case WIFI_REASON_AUTH_FAIL:
    case WIFI_REASON_4WAY_HANDSHAKE_TIMEOUT:
    case WIFI_REASON_HANDSHAKE_TIMEOUT:
    case WIFI_REASON_MIC_FAILURE: return "wrong_password";
    default: break;
  }
  if (st == WL_NO_SSID_AVAIL) return "network_not_found";
  if (st == WL_CONNECT_FAILED) return "wrong_password";
  return "unknown";
}

bool connectWifi() {
  if (!joinEventsHooked) {
    WiFi.onEvent([](WiFiEvent_t, WiFiEventInfo_t info) {
      lastDisconnectReason = info.wifi_sta_disconnected.reason;
    }, ARDUINO_EVENT_WIFI_STA_DISCONNECTED);
    joinEventsHooked = true;
  }
  lastDisconnectReason = 0;
  WiFi.mode(WIFI_STA);
  WiFi.begin(ssid.c_str(), pass.c_str());
  Serial.print("Joining ");
  Serial.println(ssid);
  for (int i = 0; i < 60 && WiFi.status() != WL_CONNECTED; i++) {
    delay(500);
    Serial.print(".");
  }
  Serial.println();
  if (WiFi.status() != WL_CONNECTED) {
    Serial.println("WIFI_FAILED");
    int code = lastDisconnectReason;
    Serial.println(String("JOIN {\"ok\":false,\"ssid\":\"") + jsonEscape(ssid) + "\",\"reason\":\"" +
                   joinReasonClass(code, WiFi.status()) + "\",\"code\":" + String(code) + "}");
    return false;
  }
  configTime(0, 0, "pool.ntp.org", "time.nist.gov");
  Serial.print("WIFI_OK ip=");
  Serial.print(WiFi.localIP());
  Serial.print(" rssi=");
  Serial.println(WiFi.RSSI());
  Serial.println(String("JOIN {\"ok\":true,\"ssid\":\"") + jsonEscape(ssid) + "\",\"rssi\":" + String(WiFi.RSSI()) + "}");
  return true;
}

int lastHttpCode = 0;

// GET with the device token. Frame downloads 302 to a presigned S3
// URL; redirects are followed MANUALLY (a fresh request per hop) -
// HTTPClient's built-in redirect following returned a 200 with a
// 0-byte body on this board, while the same URL works everywhere
// else. The body read is a deadline loop over available() chunks for
// the same reason: Stream::readBytes timed out empty over TLS.
String httpGet(const String &url0, uint8_t *buf, size_t bufLen, size_t *outLen) {
  String url = url0;
  String result;
  if (outLen) *outLen = 0;
  for (int hop = 0; hop < 4; hop++) {
    WiFiClientSecure client;
    client.setInsecure();
    HTTPClient http;
    http.setFollowRedirects(HTTPC_DISABLE_FOLLOW_REDIRECTS);
    http.begin(client, url);
    http.addHeader("x-device-token", token);
    http.addHeader("x-device-id", deviceId());
    const char *hdrKeys[] = {"Location"};
    http.collectHeaders(hdrKeys, 1);
    int code = http.GET();
    lastHttpCode = code;
    Serial.print("GET ");
    Serial.print(url.substring(0, 70));
    Serial.print(" -> ");
    Serial.println(code);
    if (code == 301 || code == 302 || code == 303 || code == 307 || code == 308) {
      String loc = http.header("Location");
      http.end();
      if (!loc.length()) return result;
      url = loc;
      continue;
    }
    if (code != 200) {
      http.end();
      return result;
    }
    int len = http.getSize();
    WiFiClient *stream = http.getStreamPtr();
    stream->setTimeout(10000);
    size_t got = 0;
    String body;
    uint8_t chunk[512];
    unsigned long startMs = millis();
    while (millis() - startMs < 30000) {
      size_t avail = stream->available();
      if (avail) {
        size_t want = min(avail, sizeof(chunk));
        size_t n = stream->readBytes(chunk, want);
        if (buf) {
          size_t room = (got < bufLen) ? (bufLen - got) : 0;
          size_t keep = min(n, room);
          memcpy(buf + got, chunk, keep);
        } else {
          for (size_t i = 0; i < n; i++) body += (char)chunk[i];
        }
        got += n;
        if (len >= 0 && (int)got >= len) break;
        if (buf && got >= bufLen) break;
      } else {
        if (len >= 0 && (int)got >= len) break;
        if (!http.connected() && got > 0) break;
        if (!http.connected() && len < 0) break;
        delay(5);
      }
    }
    Serial.print("Body bytes: ");
    Serial.print(got);
    Serial.print(" (content-length ");
    Serial.print(len);
    Serial.println(")");
    if (outLen) *outLen = got;
    if (!buf) result = body;
    http.end();
    return result;
  }
  return result;
}


// ---------- photo ----------

// Debug overlay (development builds): a small outlined box in the
// bottom-right corner naming what is on screen - which photo, its
// filename, and how many photos the album has. Costs a corner of the
// photo; buys never having to guess what a unit is showing.
void drawOverlay(int idx, int count, const String &stem, uint16_t W, uint16_t H) {
  String line1 = "#" + String(idx + 1) + "/" + String(count);
  String line2 = stem;
  int tw = (int)max(line1.length(), line2.length()) * 6 + 8;
  int bw = min(tw, (int)W - 8);
  int bh = 26, bx = W - bw - 4, by = H - bh - 4;
  display.fillRect(bx, by, bw, bh, GxEPD_WHITE);
  display.drawRect(bx, by, bw, bh, GxEPD_BLACK);
  display.setFont();
  display.setTextSize(1);
  display.setTextColor(GxEPD_BLACK);
  display.setCursor(bx + 4, by + 4);
  display.print(line1);
  display.setCursor(bx + 4, by + 15);
  display.print(line2.substring(0, (bw - 8) / 6));
}

void showFrame(const uint8_t *data, uint16_t W, uint16_t H, const String &overlayStem, int idx, int count, const String &label) {
  displayBegin();
  // The album orientation comes from the manifest: landscape frames
  // are 400x300 (panel native), portrait frames are 300x400 and the
  // panel is drawn rotated to match how the unit is mounted.
  display.setRotation(H > W ? 1 : 0);
  display.setFullWindow();
  display.firstPage();
  do {
    for (uint16_t y = 0; y < H; y++) {
      for (uint16_t x = 0; x < W; x++) {
        uint32_t i = (uint32_t(y) * W + x);
        uint8_t b = data[i / 4];
        uint8_t pv = (b >> (6 - 2 * (x % 4))) & 0x03;
        uint16_t color = (pv == 0) ? GxEPD_BLACK : (pv == 1) ? GxEPD_WHITE : (pv == 2) ? GxEPD_YELLOW : GxEPD_RED;
        display.drawPixel(x, y, color);
      }
    }
    if (cfgOverlay && count > 0) drawOverlay(idx, count, overlayStem, W, H);
    if (cfgTitleCards && label.length()) {
      display.fillRect(0, 0, W, 22, GxEPD_WHITE);
      display.drawLine(0, 22, W, 22, GxEPD_BLACK);
      display.setFont();
      display.setTextSize(1);
      display.setTextColor(GxEPD_BLACK);
      display.setCursor(6, 7);
      display.print(label.substring(0, (W - 12) / 6));
    }
  } while (display.nextPage());
  display.hibernate();
  Serial.println("Refresh done. Panel should show the synced photo.");
}

// ---------- main flow ----------

void failWifiForever() {
  int attempt = 0;
  while (true) {
    attempt++;
    noteFailure();
    drawStatus("No Wi-Fi",
               "This album cannot reach the internet.\n\nNetwork: " + ssid +
               "\nProblem: " + String(wifiReason()) +
               "\nAttempt: " + String(attempt) +
               "\nLast good sync: " + lastOkText() +
               "\n\nCheck the network name and password.\nTo set it up again, plug into a computer\nand run tools/provision.py");
    Serial.println("Retrying Wi-Fi in 60s (or send new provisioning now)");
    if (provisionWindow(60)) {
      ESP.restart();
    }
    if (connectWifi()) return;  // recovered; caller continues
  }
}

// Download and show albumPhotos[idx], with the debug overlay.
bool displayPhoto(int idx, uint16_t W, uint16_t H) {
  if (idx < 0 || idx >= (int)albumPhotos.size()) return false;
  size_t frameBytes = (size_t)W * H / 4;
  int id = albumPhotos[idx].id;
  Serial.print("Fetching frame ");
  Serial.print(id);
  Serial.print(" (");
  Serial.print(W);
  Serial.print("x");
  Serial.print(H);
  Serial.println(")");
  uint8_t *frame = (uint8_t *)malloc(frameBytes);
  size_t got = 0;
  httpGet(api + "/frame/" + String(id), frame, frameBytes, &got);
  Serial.print("Frame bytes: ");
  Serial.println(got);
  bool ok = (got == frameBytes);
  if (ok) {
    showFrame(frame, W, H, stemOf(albumPhotos[idx].key), idx, (int)albumPhotos.size(), albumPhotos[idx].label);
  } else {
    noteFailure();
    if (shouldShowProblem()) drawStatus("Photo download failed",
               "The server answered, but the photo\ndid not download completely.\n\nExpected: " + String(frameBytes) + " bytes\nGot: " + String(got) + " bytes" +
               "\nHTTP status: " + String(lastHttpCode) +
               "\nLast good sync: " + lastOkText() +
               "\n\nIt will try again on the next sync.");
    else Serial.println("FRAME_FAILED (quiet: keeping current photo)");
    Serial.println("FRAME_FAILED");
  }
  free(frame);
  return ok;
}

// ------------------------------------------------------------- check-in
void checkin() {
  if (!cfgHeartbeat) return;
  WiFiClientSecure client;
  client.setInsecure();
  HTTPClient http;
  http.begin(client, api + "/checkin");
  http.addHeader("x-device-token", token);
  http.addHeader("x-device-id", deviceId());
  http.addHeader("Content-Type", "application/json");
  int cur = albumPhotos.empty() ? -1 : albumPhotos[currentIdx].id;
  String body = "{\"fw\": \"" FW_VERSION "\", \"config_version\": " + String(cfgVersionSeen) +
                ", \"current_photo\": " + String(cur) + ", \"battery_mv\": null}";
  int code = http.POST(body);
  Serial.print("Checkin -> ");
  Serial.println(code);
  http.end();
}

struct Sha256 {
  uint32_t h[8];
  uint64_t len;
  uint8_t buf[64];
  size_t buflen;
  static const uint32_t K[64];
  void init() {
    h[0] = 0x6a09e667; h[1] = 0xbb67ae85; h[2] = 0x3c6ef372; h[3] = 0xa54ff53a;
    h[4] = 0x510e527f; h[5] = 0x9b05688c; h[6] = 0x1f83d9ab; h[7] = 0x5be0cd19;
    len = 0; buflen = 0;
  }
  static uint32_t rotr(uint32_t x, int n) { return (x >> n) | (x << (32 - n)); }
  void block(const uint8_t *p) {
    uint32_t w[64];
    for (int i = 0; i < 16; i++)
      w[i] = ((uint32_t)p[i * 4] << 24) | ((uint32_t)p[i * 4 + 1] << 16) | ((uint32_t)p[i * 4 + 2] << 8) | p[i * 4 + 3];
    for (int i = 16; i < 64; i++) {
      uint32_t s0 = rotr(w[i - 15], 7) ^ rotr(w[i - 15], 18) ^ (w[i - 15] >> 3);
      uint32_t s1 = rotr(w[i - 2], 17) ^ rotr(w[i - 2], 19) ^ (w[i - 2] >> 10);
      w[i] = w[i - 16] + s0 + w[i - 7] + s1;
    }
    uint32_t a = h[0], b = h[1], c = h[2], d = h[3], e = h[4], g = h[6], hh = h[7], ff = h[5];
    for (int i = 0; i < 64; i++) {
      uint32_t S1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
      uint32_t ch = (e & ff) ^ (~e & g);
      uint32_t t1 = hh + S1 + ch + K[i] + w[i];
      uint32_t S0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
      uint32_t mj = (a & b) ^ (a & c) ^ (b & c);
      uint32_t t2 = S0 + mj;
      hh = g; g = ff; ff = e; e = d + t1; d = c; c = b; b = a; a = t1 + t2;
    }
    h[0] += a; h[1] += b; h[2] += c; h[3] += d; h[4] += e; h[5] += ff; h[6] += g; h[7] += hh;
  }
  void update(const uint8_t *data, size_t n) {
    len += n;
    while (n) {
      size_t take = min(n, sizeof(buf) - buflen);
      memcpy(buf + buflen, data, take);
      buflen += take; data += take; n -= take;
      if (buflen == 64) { block(buf); buflen = 0; }
    }
  }
  void finish(uint8_t out[32]) {
    uint64_t bits = len * 8;
    uint8_t pad = 0x80;
    update(&pad, 1);
    uint8_t zero = 0;
    while (buflen != 56) update(&zero, 1);
    uint8_t lb[8];
    for (int i = 0; i < 8; i++) lb[i] = (uint8_t)(bits >> (56 - 8 * i));
    // feed length directly to avoid it counting into len
    for (int i = 0; i < 8; i++) {
      buf[buflen++] = lb[i];
      if (buflen == 64) { block(buf); buflen = 0; }
    }
    for (int i = 0; i < 8; i++) {
      out[i * 4] = (uint8_t)(h[i] >> 24); out[i * 4 + 1] = (uint8_t)(h[i] >> 16);
      out[i * 4 + 2] = (uint8_t)(h[i] >> 8); out[i * 4 + 3] = (uint8_t)h[i];
    }
  }
};
const uint32_t Sha256::K[64] = {
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2};

// ------------------------------------------------------------- OTA
// The updater is part of the frozen core: it only ever writes the
// INACTIVE slot, verifies a SHA-256 of the whole image before the
// update is finalized, and marks the new image PENDING. The pending
// image must prove itself (boot + Wi-Fi + one good sync) before the
// health check in setup() marks it valid; repeated pending boots ask
// the bootloader to roll back. See docs/OTA.md.
bool applyOta(const String &url0, long totalSize, const String &wantSha) {
  String url = url0;
  for (int hop = 0; hop < 4; hop++) {
    WiFiClientSecure client;
    client.setInsecure();
    HTTPClient http;
    http.setFollowRedirects(HTTPC_DISABLE_FOLLOW_REDIRECTS);
    http.begin(client, url);
    http.addHeader("x-device-token", token);
    http.addHeader("x-device-id", deviceId());
    const char *hdrKeys[] = {"Location"};
    http.collectHeaders(hdrKeys, 1);
    int code = http.GET();
    if (code == 301 || code == 302 || code == 303 || code == 307 || code == 308) {
      url = http.header("Location");
      http.end();
      if (!url.length()) return false;
      continue;
    }
    if (code != 200) {
      Serial.print("OTA GET failed: ");
      Serial.println(code);
      http.end();
      return false;
    }
    if (!Update.begin(totalSize > 0 ? totalSize : UPDATE_SIZE_UNKNOWN)) {
      Serial.println("OTA: Update.begin failed");
      http.end();
      return false;
    }
    Sha256 ctx;
    ctx.init();
    WiFiClient *stream = http.getStreamPtr();
    static uint8_t buf[8192];
    size_t written = 0;
    unsigned long startMs = millis();
    unsigned long lastProgressMs = startMs;
    size_t nextLogAt = 131072;
    // Stall-based timeout: a full image on a slow connection may
    // take a while, so give up only when bytes stop arriving
    // (30 s of silence) or after a generous 10-minute overall
    // cap. The previous fixed 120 s deadline with a 1 KB buffer
    // could not finish a 1.15 MB image, and every failed attempt
    // died silently on the SHA check below.
    while (millis() - lastProgressMs < 30000 && millis() - startMs < 600000) {
      size_t avail = stream->available();
      if (avail) {
        int n = stream->read(buf, min(avail, sizeof(buf)));
        if (n > 0) {
          ctx.update(buf, (size_t)n);
          written += Update.write(buf, (size_t)n);
          lastProgressMs = millis();
          if (written >= nextLogAt) {
            Serial.print("OTA: ");
            Serial.print(written);
            Serial.print(" / ");
            Serial.print(totalSize);
            Serial.println(" bytes");
            nextLogAt += 131072;
          }
          if (totalSize > 0 && (long)written >= totalSize) break;
        } else {
          delay(2);
        }
      } else {
        if (!http.connected() && totalSize < 0) break;
        delay(5);
      }
    }
    Serial.print("OTA download finished: ");
    Serial.print(written);
    Serial.print(" of ");
    Serial.print(totalSize);
    Serial.println(" bytes");
    http.end();
    uint8_t digest[32];
    ctx.finish(digest);
    char hex[65];
    for (int i = 0; i < 32; i++) sprintf(hex + i * 2, "%02x", digest[i]);
    hex[64] = 0;
    if (wantSha.length() && wantSha != String(hex)) {
      Serial.print("OTA: sha mismatch, got ");
      Serial.println(hex);
      Update.abort();
      return false;
    }
    if (!Update.end(true)) {
      Serial.println("OTA: Update.end failed");
      return false;
    }
    Serial.print("OTA applied: ");
    Serial.print(written);
    Serial.println(" bytes verified. Rebooting into the new image (pending health check).");
    prefs.putBool("ota_pend", true);
    prefs.putUInt("ota_boots", 0);
    delay(500);
    ESP.restart();
    return true;
  }
  return false;
}

// Dotted-numeric version compare: is `offered` strictly newer
// than `current`? (A plain != check once tried to "update" a
// 1.2.1 unit DOWN to a stale manifest's 1.2.0 offer.)
bool versionNewer(const String &offered, const String &current) {
  int o[4] = {0, 0, 0, 0}, c[4] = {0, 0, 0, 0};
  sscanf(offered.c_str(), "%d.%d.%d.%d", &o[0], &o[1], &o[2], &o[3]);
  sscanf(current.c_str(), "%d.%d.%d.%d", &c[0], &c[1], &c[2], &c[3]);
  for (int i = 0; i < 4; i++) {
    if (o[i] != c[i]) return o[i] > c[i];
  }
  return false;
}

void maybeOta(bool atBoot) {
  if (!fwAvailUrl.length() || !versionNewer(fwAvailVersion, FW_VERSION)) return;
  if (cfgFwMode == "off") return;
  if (cfgFwMode == "boot" && !atBoot) return;
  Serial.print("Firmware ");
  Serial.print(fwAvailVersion);
  Serial.print(" available on channel ");
  Serial.print(cfgFwChannel);
  Serial.println(" - applying over the air.");
  applyOta(fwAvailUrl, fwAvailSize, fwAvailSha);
}

// Called once the unit has proven itself after an OTA: boot + Wi-Fi +
// a successful sync. Marks the pending image valid (cancels rollback);
// if a pending image keeps booting without proving itself, asks the
// bootloader to roll back to the previous slot.
void otaHealthCheck() {
  if (!prefs.getBool("ota_pend", false)) return;
  unsigned int boots = prefs.getUInt("ota_boots", 0) + 1;
  prefs.putUInt("ota_boots", boots);
  if (boots > 3) {
    Serial.println("OTA: pending image never proved itself - requesting rollback.");
    esp_err_t err = esp_ota_mark_app_invalid_rollback_and_reboot();
    Serial.print("rollback request result: ");
    Serial.println((int)err);
    prefs.putBool("ota_pend", false);  // unsupported bootloader: stop asking
    return;
  }
  esp_ota_mark_app_valid_cancel_rollback();
  prefs.putBool("ota_pend", false);
  Serial.println("OTA: image marked valid.");
}

#define BOOT_BUTTON_PIN 0
#define DEV_POLL_MS (5UL * 60UL * 1000UL)

// Development idle: instead of sleeping, poll the server every
// DEV_POLL_MS and watch the BOOT button (GPIO0, the button on the
// ESP32 module itself). BOOT press = next photo, right now. A poll
// that finds a changed album re-syncs; if the photo on screen still
// exists it is left alone (no pointless 26-second refresh).
// Production firmware replaces this loop with deep sleep.
// ------------------------------------------------------------- rotation
// The rotation engine (awake form). Production firmware keeps the
// same math and sleeps between events; while developing, the unit
// stays awake so BOOT/EN and 5-minute debugging work.
std::vector<int> playlist;  // indices into albumPhotos, in play order

uint32_t fnvSeed(const String &s) {
  uint32_t h = 2166136261u;
  for (size_t i = 0; i < s.length(); i++) {
    h ^= (uint8_t)s[i];
    h *= 16777619u;
  }
  return h;
}

void buildPlaylist(const String &dateStr) {
  playlist.clear();
  int n = albumPhotos.size();
  for (int i = 0; i < n; i++) playlist.push_back(i);
  if (cfgOrder == "newest" || cfgOrder == "oldest") {
    // ISO timestamps sort lexicographically.
    for (int i = 0; i < n; i++)
      for (int j = i + 1; j < n; j++) {
        bool swap = cfgOrder == "newest"
                        ? albumPhotos[playlist[j]].added > albumPhotos[playlist[i]].added
                        : albumPhotos[playlist[j]].added < albumPhotos[playlist[i]].added;
        if (swap) std::swap(playlist[i], playlist[j]);
      }
  } else if (cfgOrder == "shuffle" && n > 1) {
    String seedStr = (cfgReshuffle ? dateStr : String("fixed")) + ":" + String(albumVersion);
    uint32_t state = fnvSeed(seedStr);
    for (int i = n - 1; i > 0; i--) {
      state = state * 1664525u + 1013904223u;
      int j = (state >> 16) % (i + 1);
      std::swap(playlist[i], playlist[j]);
    }
  }
}

int playlistPosOf(int albumIdx) {
  for (size_t i = 0; i < playlist.size(); i++)
    if (playlist[i] == albumIdx) return (int)i;
  return 0;
}

// Days since the epoch for a civil date (Howard Hinnant's inverse
// of the algorithm in localDateStr).
long daysFromCivil(long y, long m, long d) {
  y -= m <= 2;
  long era = (y >= 0 ? y : y - 399) / 400;
  long yoe = y - era * 400;
  long doy = (153 * (m > 2 ? m - 3 : m + 9) + 2) / 5 + d - 1;
  long doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
  return era * 146097 + doe - 719468;
}

// Local wall-clock pieces. With a named time zone set, localtime
// does the work and daylight saving comes from the zone rules;
// otherwise the unit's fixed UTC offset applies.
void localParts(long &dayIndex, int &minuteOfDay, int &dow) {
  time_t now = time(nullptr);
  if (cfgTzActive) {
    struct tm tmv;
    localtime_r(&now, &tmv);
    dayIndex = daysFromCivil(tmv.tm_year + 1900, tmv.tm_mon + 1, tmv.tm_mday);
    minuteOfDay = tmv.tm_hour * 60 + tmv.tm_min;
    dow = tmv.tm_wday;  // 0 = Sunday, same convention as below
    return;
  }
  long local = (long)now + (long)cfgTzOffset * 60;
  dayIndex = local / 86400;
  minuteOfDay = (int)((local % 86400) / 60);
  dow = (int)((dayIndex + 4) % 7);  // epoch day 0 was a Thursday; 0 = Sunday
}

String localDateStr() {
  long d; int mins, dow;
  localParts(d, mins, dow);
  // y/m/d from day index (civil algorithm, Howard Hinnant's).
  long z = d + 719468;
  long era = (z >= 0 ? z : z - 146096) / 146097;
  long doe = z - era * 146097;
  long yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
  long y = yoe + era * 400;
  long doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
  long mp = (5 * doy + 2) / 153;
  long dd = doy - (153 * mp + 2) / 5 + 1;
  long mm = mp < 10 ? mp + 3 : mp - 9;
  if (mm <= 2) y += 1;
  char buf[16];
  snprintf(buf, sizeof(buf), "%04ld-%02ld-%02ld", y, mm, dd);
  return String(buf);
}

// Which playlist position should be on screen right now (absolute
// slot alignment), or -1 when outside active hours / no time yet.
int desiredPos() {
  if (playlist.empty()) return -1;
  time_t now = time(nullptr);
  if (now < 100000) return -1;  // no NTP yet: wake-mode fallback governs
  long dayIndex; int mins, dow;
  localParts(dayIndex, mins, dow);
  int start = cfgActiveStart, end = cfgActiveEnd;
  if (cfgWeekend && (dow == 0 || dow == 6)) {
    start = cfgWkStart;
    end = cfgWkEnd;
  }
  if (mins < start || mins >= end) return -1;
  int slot = (mins - start) / max(1, cfgRotationMin);
  return slot % (int)playlist.size();
}

void engineLoop(uint16_t W, uint16_t H) {
  pinMode(BOOT_BUTTON_PIN, INPUT_PULLUP);
  buildPlaylist(localDateStr());
  int pos = playlistPosOf(currentIdx);
  Serial.println("Engine: BOOT = next photo; rotation/sync follow the album config.");
  // On USB power with plugged_in_mode on, syncs run at a 5-minute
  // floor so changes are visible while developing.
  auto syncMinutes = [&]() -> long {
    if (cfgHold) return 360;
    long m = cfgSyncMin;
    if (cfgPluggedMode) m = min(m, 5L);
    return m;
  };
  unsigned long nextSync = millis() + syncMinutes() * 60000UL;
  unsigned long lastAdvance = millis();
  String lastDate = localDateStr();
  bool wasPressed = false;
  while (true) {
    bool pressed = (digitalRead(BOOT_BUTTON_PIN) == LOW);
    if (pressed && !wasPressed && playlist.size() > 1) {
      pos = (pos + 1) % (int)playlist.size();
      currentIdx = playlist[pos];
      Serial.println("BOOT: next photo");
      displayPhoto(currentIdx, W, H);
      lastAdvance = millis();
      nextSync = millis() + syncMinutes() * 60000UL;
    }
    wasPressed = pressed;

    if (!cfgHold && !albumPhotos.empty()) {
      if (cfgSlotAbsolute) {
        int want = desiredPos();
        if (want >= 0 && want != pos) {
          pos = want;
          currentIdx = playlist[pos];
          Serial.print("Slot advance -> photo ");
          Serial.println(albumPhotos[currentIdx].id);
          displayPhoto(currentIdx, W, H);
          lastAdvance = millis();
        }
      } else if (millis() - lastAdvance >= (unsigned long)cfgRotationMin * 60000UL) {
        pos = (pos + 1) % (int)playlist.size();
        currentIdx = playlist[pos];
        displayPhoto(currentIdx, W, H);
        lastAdvance = millis();
      }
    }

    if ((long)(millis() - nextSync) >= 0) {
      nextSync = millis() + syncMinutes() * 60000UL;
      if (WiFi.status() != WL_CONNECTED && !connectWifi()) {
        noteFailure();
      } else {
        int prevId = albumPhotos.empty() ? -1 : albumPhotos[currentIdx].id;
        long prevVersion = albumVersion;
        String m = httpGet(api + "/manifest", nullptr, 0, nullptr);
        if (m.length()) {
          noteSuccess();
          parseAlbum(m);
          parseConfig(m);
          int wP = m.indexOf("\"width\":");
          int hP = m.indexOf("\"height\":");
          if (wP >= 0) W = m.substring(wP + 8).toInt();
          if (hP >= 0) H = m.substring(hP + 9).toInt();
          String today = localDateStr();
          if (today != lastDate) {
            lastDate = today;
            buildPlaylist(today);
          } else if (albumVersion != prevVersion) {
            buildPlaylist(today);
          }
          if (albumPhotos.empty()) {
            if (shouldShowProblem() || prevId != -1) {
              drawStatus("Album is empty",
                         "Everything is working - there are\njust no photos yet.\n\nEmail a photo to:\n\n  " +
                         (albumAddr.length() ? albumAddr : String("(ask whoever set this up)")) +
                         "\n\nIt will appear here after the\nnext sync.");
            }
            currentIdx = 0;
            pos = 0;
          } else {
            int keep = -1;
            for (int i = 0; i < (int)albumPhotos.size(); i++)
              if (albumPhotos[i].id == prevId) keep = i;
            if (keep < 0) {
              currentIdx = 0;
              pos = playlistPosOf(0);
              displayPhoto(currentIdx, W, H);
            } else {
              currentIdx = keep;
              pos = playlistPosOf(keep);
            }
          }
          checkin();
          maybeOta(false);
        } else {
          noteFailure();
        }
      }
    }
    delay(100);
  }
}


void setup() {
  Serial.begin(115200);
  delay(200);
  Serial.println();
  Serial.println("Fridge Album: wifi sync");
  prefs.begin("fridge", false);
  loadConfig();
  printState();

  if (ssid.length() == 0) {
    drawStatus("Not set up yet",
               "This album has no Wi-Fi settings.\n\nPlug it into a computer with a USB\ncable and run:\n\n  python3 tools/provision.py\n\nIt takes about a minute.");
    Serial.println("NEED_PROVISION");
    while (ssid.length() == 0) {
      if (provisionWindow(30)) { loadConfig(); break; }
      Serial.println("NEED_PROVISION");
    }
  } else if (provisionWindow(6)) {
    Serial.println("Reprovisioned, restarting");
    ESP.restart();
  }

  if (!connectWifi()) {
    failWifiForever();
  }

  String manifest = httpGet(api + "/manifest", nullptr, 0, nullptr);
  if (manifest.length() == 0) {
    noteFailure();
    drawStatus("Sync problem",
               "Wi-Fi is connected, but the album\nserver did not answer.\n\nHTTP status: " + String(lastHttpCode) +
               "\nServer: " + api +
               "\nFailures in a row: " + String(prefs.getUInt("fails", 0)) +
               "\nLast good sync: " + lastOkText() +
               "\n\nIf this stays, the backend may be\ndown. Photos already shown are safe.");
    Serial.println("MANIFEST_FAILED");
    return;
  }
  Serial.print("Manifest: ");
  Serial.println(manifest);

  parseAlbum(manifest);
  parseConfig(manifest);
  if (albumPhotos.empty()) {
    noteSuccess();
    drawStatus("Album is empty",
               "Everything is working - there are\njust no photos yet.\n\nEmail a photo to:\n\n  " +
               (albumAddr.length() ? albumAddr : String("(ask whoever set this up)")) +
               "\n\nIt will appear here after the\nnext sync.");
    Serial.println("Album is empty, nothing to show.");
    otaHealthCheck();
    checkin();
    engineLoop(400, 300);
    return;
  }
  uint16_t W = 400, H = 300;
  int wPos = manifest.indexOf("\"width\":");
  int hPos = manifest.indexOf("\"height\":");
  if (wPos >= 0) W = manifest.substring(wPos + 8).toInt();
  if (hPos >= 0) H = manifest.substring(hPos + 9).toInt();
  currentIdx = 0;
  if (displayPhoto(currentIdx, W, H)) noteSuccess();
  otaHealthCheck();
  checkin();
  maybeOta(true);
  engineLoop(W, H);
}

void loop() {}
