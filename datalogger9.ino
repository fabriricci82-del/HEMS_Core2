// Datalogger9 - firmware UNICO per M5Stack CoreS3 / CoreS3 SE e Core2 v1.3
// La scheda si riconosce da sola dalla scelta in Arduino IDE (Strumenti -> Scheda):
//   CoreS3 / CoreS3 SE : "ESP32S3 Dev Module" | Flash 16MB | Partition "16M Flash (3MB APP/9.9MB FATFS)" | PSRAM "QSPI PSRAM"
//                        USB Mode "USB-OTG (TinyUSB)" | USB CDC On Boot "Enabled"  (TinyUSB serve per la modalita' chiavetta USB)
//   Core2 v1.3         : "M5Core2" (pacchetto esp32 di Espressif) | PSRAM "Enabled" | Partition "16M Flash (3MB APP/9.9MB FATFS)"
// Sensori: M5Stack Unit DoF10 (BMI270 accel/giro + BMM350 magnetometro + SPA06-003 barometro) sulla PORTA A (rossa)
// microSD: slot interno | Orologio: RTC BM8563 interno (tiene l'ora anche da spento)
// Librerie (Gestore librerie): "M5Unified", "M5UnitUnified", "M5Unit-IMU", "M5Unit-ENV", "NimBLE-Arduino" 2.x
//
// Differenze del Core2 (chip ESP32 classico):
//  - Bluetooth: al massimo 3 connessioni con Arduino -> telefono + WT1 + WT2 (WT3 non si collega, colonne a zero).
//  - Niente modalita' chiavetta USB (l'ESP32 non ha l'USB nativo): i file si scaricano dall'app o togliendo la microSD.
//  - Non impilare basi della serie "Base" sotto il Core2 v1.3 (interferenza con il motorino di vibrazione).
//
// Pagine: Home, Quota, Pressione, Temperatura, Giroscopio, Frequenza dominante, WT1, WT2, Bussola, WT3
// Touch:  tocco a sinistra = pagina precedente | tocco a destra = pagina successiva
//         doppio tocco a destra = azzera quota (in Bussola: riallinea Nord) | tocco lungo (1,2 s) = avvia/ferma registrazione
//         con lo schermo spento il primo tocco lo riaccende soltanto
// Solo CoreS3: dito sullo schermo durante l'accensione = modalita' chiavetta USB (la microSD compare sul PC)

#include <Arduino.h>
#if defined(CONFIG_IDF_TARGET_ESP32S3)
#define CORE2 0               // CoreS3 / CoreS3 SE
#elif defined(CONFIG_IDF_TARGET_ESP32)
#define CORE2 1               // Core2 v1.3
#else
#error "Scheda non prevista: scegli ESP32S3 Dev Module (CoreS3) oppure M5Core2 (Core2)"
#endif

#include <M5Unified.h>
#include <M5UnitUnified.h>
#include <M5UnitUnifiedIMU.h>
#include <SPI.h>
#include <SD.h>
#include <NimBLEDevice.h>
// Connessioni Bluetooth contemporanee necessarie: telefono + WT1 + WT2 + WT3 = 4.
// NimBLE-Arduino di serie ne consente 3: aprire Documenti/Arduino/libraries/NimBLE-Arduino/src/nimconfig.h,
// cercare MAX_CONNECTIONS e impostare   #define CONFIG_BT_NIMBLE_MAX_CONNECTIONS 4
// (ESP32-S3 come il CoreS3: funziona. ESP32 classico come il Core2: il limite di 3 e' dentro il core Arduino.)
#if CORE2
#define BLE_MAX_CONN 3        // Core2: limite fisso, non serve modificare nimconfig.h
#elif defined(CONFIG_BT_NIMBLE_MAX_CONNECTIONS)
#define BLE_MAX_CONN CONFIG_BT_NIMBLE_MAX_CONNECTIONS
#else
#define BLE_MAX_CONN 3
#endif
#if BLE_MAX_CONN < 4 && !CORE2
#warning "Solo 3 connessioni Bluetooth: con il telefono collegato WT3 resta scollegato. Vedi LEGGIMI: nimconfig.h, CONFIG_BT_NIMBLE_MAX_CONNECTIONS 4"
#endif
#include <Preferences.h>
#include <sys/time.h>
#if !CORE2
#include "USB.h"
#include "USBMSC.h"
#endif

struct Hist;  // dichiarazione anticipata: serve ad Arduino IDE per i prototipi delle funzioni

// ---------- pin e opzioni ----------
#if CORE2
#define SD_SCK 18             // microSD interna del Core2 (bus SPI condiviso con lo schermo)
#define SD_MISO 38
#define SD_MOSI 23
#define HW_ID 3               // tipo di sensore per l'app: 3 = Core2
#else
#define SD_SCK 36             // microSD interna della CoreS3 (bus SPI condiviso con lo schermo)
#define SD_MISO 35
#define SD_MOSI 37
#define HW_ID 2               // tipo di sensore per l'app: 2 = CoreS3
#endif
#define SD_CS 4
#define BMI270_ADDR 0x69      // Unit DoF10: 0x69 di fabbrica, 0x68 con il deviatore
#define USE_MAG_YAW 1         // 1 = lo yaw usa anche la bussola BMM350 (dopo la calibrazione magnetometro)
#define MAG_YAW_SIGN 1.0f     // metti -1.0f se la bussola gira al contrario
#define SVC_UUID "6e400001-b5a3-f393-e0a9-e50e24dcca9e"
#define CMD_UUID "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
#define CHR_UUID "6e400003-b5a3-f393-e0a9-e50e24dcca9e"
#define FIL_UUID "6e400004-b5a3-f393-e0a9-e50e24dcca9e"
#define WT_SVC "0000ffe5-0000-1000-8000-00805f9a34fb"
#define WT_CHR "0000ffe4-0000-1000-8000-00805f9a34fb"
#define HEADER "ms,ax,ay,az,gx,gy,gz,mx,my,mz,tempC,hPa,quotaRel_m,quotaAss_m,roll,pitch,yaw,wt1_ax,wt1_ay,wt1_az,wt1_gx,wt1_gy,wt1_gz,wt1_roll,wt1_pitch,wt1_yaw,wt2_ax,wt2_ay,wt2_az,wt2_gx,wt2_gy,wt2_gz,wt2_roll,wt2_pitch,wt2_yaw,wt3_ax,wt3_ay,wt3_az,wt3_gx,wt3_gy,wt3_gz,wt3_roll,wt3_pitch,wt3_yaw,lat,lon,gpsAlt_m,gs_kmh,trk_deg,gps_utc,evento,chk"
#define MAC_WT1 "dd:e4:57:23:6e:92"
#define MAC_WT2 "e3:63:3f:2b:fd:df"
#define MAC_WT3 ""            // indirizzo MAC del WT3 in minuscolo. Vuoto = qualsiasi WT diverso da WT1 e WT2
#define HEADER_WT3 "ms,wt1_ax,wt1_ay,wt1_az,wt1_gx,wt1_gy,wt1_gz,wt1_roll,wt1_pitch,wt1_yaw,wt2_ax,wt2_ay,wt2_az,wt2_gx,wt2_gy,wt2_gz,wt2_roll,wt2_pitch,wt2_yaw,wt3_ax,wt3_ay,wt3_az,wt3_gx,wt3_gy,wt3_gz,wt3_roll,wt3_pitch,wt3_yaw,tempC,hPa,quotaRel_m,quotaAss_m,lat,lon,gpsAlt_m,gs_kmh,trk_deg,gps_utc,evento,chk"
#define MAG_DECLINATION_IT 3.5f
#define GY_YAW_SIGN 1.0f      // metti -1.0f se girando i sensori insieme lo yaw DoF10 va al contrario dei WT
#define DEG (PI / 180.0f)
#define C_BG 0x0000
#define C_FG 0xFFFF
#define C_GRY 0x7BEF
#define C_RED 0xF800
#define C_GRN 0x07E0
#define C_BLU 0x34DF
#define C_YEL 0xFFE0
#define C_CYN 0x07FF
#define C_ORA 0xFD20
#define SCR_W 320
#define SCR_H 240

// ---------- oggetti ----------
m5::unit::UnitUnified units;
m5::unit::UnitDoF10 dof10{BMI270_ADDR};
m5::imu::imu_convert_param_t imuP{}, magP{};
M5Canvas cv(&M5.Display);
#if !CORE2
USBMSC msc;
#endif
Preferences prefs;
File logFile, xf;

bool sdOk = false, timeSet = false, logging = false, autoStart = false, connected = false, lowBat = false;
bool imuOk = false, magOk = false, baroOk = false, magCal = false;
float batV = 0;
int batPct = -1;
uint32_t logStart = 0, bnUntil = 0;
uint16_t bnCol = 0;
char bnText[32] = "", sdInfo[24] = "SD --";
float ax, ay, az, gx, gy, gz, mx, my, mz, temp, press, absAlt, alt0 = NAN, altRel;
float qnh = 1013.25f;                            // pressione di riferimento: 1013,25 = quota pressione standard (QNE)
inline float altFromP(float p) { return 44330.0f * (1.0f - powf(p / qnh, 0.1903f)); }
float roll = 0, pitch = 0, yaw = 0, vib = 0, magHdg = 0;
uint8_t accRng = 3, shockTenths = 30;           // fondo scala 0..3 = 2,4,8,16 g | soglia urto in decimi di g
uint16_t rateHz = 200;                           // campionamento IMU
float accOff[3] = {0, 0, 0}, gyrOff[3] = {0, 0, 0}, magOff[3] = {0, 0, 0};
int calState = 0, calN = 0;                      // 1 = accel/giro fermo, 2 = magnetometro (15 s)
uint32_t calT = 0, shockUntil = 0;
float calS[6], mMin[3], mMax[3];
float fb[256], fre[256], fim[256], fHz = 0;      // frequenza dominante (FFT a 256 punti)
int fIdx = 0;
#define NWT 3
#define WT3_SLOT 2
volatile float wt[NWT][9];       // per ogni WT9011DCL: ax ay az gx gy gz roll pitch yaw
volatile uint32_t wtT = 0;
volatile uint32_t wtSeq = 0;
volatile bool soloWT3 = false;   // true = modalita' "solo WT": registra WT1, WT2, WT3 + barometro, senza l'IMU del DoF10
uint8_t wtMode = 0;              // 0 = completo (Core + WT1 + WT2 + WT3), 1 = solo WT. Si sceglie dall'app (comando 15)
bool batForce = false;           // richiesta dall'app di aggiornare subito le batterie dei WT
bool evMark = false;             // comando 16 dall'app: scrive un marcatore "evento=2" nella prossima riga CSV
uint8_t evCnt = 0;               // numero di eventi segnati in questa registrazione
bool bigPkt = false;             // comando 17: l'app nuova accetta un unico pacchetto da 205 byte (serve MTU >= 208)
uint64_t sdFree0 = 0;
// posizione GPS mandata dal telefono (comando 18), circa 1 volta al secondo
struct GpsFix { double lat, lon; float alt, gs, trk; uint8_t acc; uint32_t utc, rx; } gps = {0, 0, 0, 0, 0, 0, 0, 0};
bool gpsOk() { return gps.rx && millis() - gps.rx < 5000; }
// colonne GPS per il CSV: vuote se il telefono non manda la posizione da piu' di 5 s
void gpsFields(char *o, size_t sz) {
  if (!gpsOk()) { snprintf(o, sz, ",,,,,,"); return; }
  snprintf(o, sz, ",%.7f,%.7f,%.0f,%.1f,%.1f,%lu", gps.lat, gps.lon, gps.alt, gps.gs, gps.trk, (unsigned long)gps.utc);
}            // spazio libero sulla SD all'ultimo controllo (byte)
inline int npg() { return 10; }  // 0 Home, 1-5 grafici, 6 WT1, 7 WT2, 8 Bussola, 9 WT3
bool wtConn[NWT] = {false, false, false}, wtFound[NWT] = {false, false, false};
NimBLEAddress wtAddr[NWT];
NimBLEClient *wtClient[NWT] = {nullptr, nullptr, nullptr};
String wtSaved[NWT];
NimBLECharacteristic *ch, *fch;
uint8_t cmdBuf[24];
volatile int cmdLen = 0;
int xmode = 0, page = 0;
String xStr;
size_t xPos = 0;
uint32_t lastUserAct = 0;
bool screenDimmed = false;

struct Hist {
  float v[160];
  int n = 0;
  void push(float x) { if (n < 160) v[n++] = x; else { memmove(v, v + 1, 159 * sizeof(float)); v[159] = x; } }
};
Hist hAlt, hP, hT, hGx, hGy, hGz, hF;

struct __attribute__((packed)) Pkt {
  uint32_t t;
  float v[35];  // 0-16: ax ay az gx gy gz mx my mz T P vib roll pitch yaw batV fHz | 17-25: WT1 | 26-34: WT2
  uint8_t flags, flags2, pad[2];  // flags: bit0 reg, 1 auto, 2 SD, 3 urto, 4 RTC valido, 5 batteria scarica, 6 calibrazione, 7 WT connesso
} pkt;

void banner(const char *s, uint16_t col) { strncpy(bnText, s, sizeof(bnText) - 1); bnCol = col; bnUntil = millis() + 1500; }

// ---------- ora: RTC BM8563 interno (resta valido anche a dispositivo spento) ----------
bool getNow(struct tm &t) {
  if (!timeSet) return false;
  auto dt = M5.Rtc.getDateTime();
  t = {};
  t.tm_year = dt.date.year - 1900; t.tm_mon = dt.date.month - 1; t.tm_mday = dt.date.date;
  t.tm_hour = dt.time.hours; t.tm_min = dt.time.minutes; t.tm_sec = dt.time.seconds;
  return true;
}

// ---------- batteria ----------
float readBat() {
  int mv = M5.Power.getBatteryVoltage();
  return mv > 0 ? mv / 1000.0f : 0;
}
int pctFromV(float v) {
  static const float T[8][2] = {{3.3, 0}, {3.5, 5}, {3.7, 20}, {3.8, 45}, {3.9, 65}, {4.0, 80}, {4.1, 92}, {4.2, 100}};
  if (v <= T[0][0]) return 0;
  for (int i = 1; i < 8; i++) if (v <= T[i][0]) return (int)(T[i - 1][1] + (T[i][1] - T[i - 1][1]) * (v - T[i - 1][0]) / (T[i][0] - T[i - 1][0]));
  return 100;
}
void sdRefresh() {
  if (!sdOk) { strcpy(sdInfo, "SD --"); return; }
  uint64_t tot = SD.totalBytes(), used = SD.usedBytes();
  sdFree0 = tot > used ? tot - used : 0;
  snprintf(sdInfo, sizeof(sdInfo), "SD %.1f/%.1fG", (tot - used) / 1e9, tot / 1e9);
}

// ---------- filtro di Kalman 1D per Roll e Pitch ----------
struct Kalman1D {
  float angle = 0.0f, bias = 0.0f;
  float P00 = 0.0f, P01 = 0.0f, P10 = 0.0f, P11 = 0.0f;
  float update(float newAngle, float newRate, float dt) {
    angle += dt * (newRate - bias);
    P00 += dt * (dt * P11 - P01 - P10 + 0.001f);
    P01 -= dt * P11;
    P10 -= dt * P11;
    P11 += 0.003f * dt;
    float y = newAngle - angle;
    float S = P00 + 0.03f;
    float K0 = P00 / S, K1 = P10 / S;
    angle += K0 * y;
    bias += K1 * y;
    float t0 = P00, t1 = P01;
    P00 -= K0 * t0; P01 -= K0 * t1;
    P10 -= K1 * t0; P11 -= K1 * t1;
    return angle;
  }
};
Kalman1D kalmanRoll, kalmanPitch;

float normAngle360(float a) { while (a < 0.0f) a += 360.0f; while (a >= 360.0f) a -= 360.0f; return a; }
float normAngle180(float a) { while (a <= -180.0f) a += 360.0f; while (a > 180.0f) a -= 360.0f; return a; }

// ---------- FFT per la frequenza dominante ----------
void fft256() {
  for (int i = 1, j = 0; i < 256; i++) {
    int bit = 128;
    for (; j & bit; bit >>= 1) j ^= bit;
    j ^= bit;
    if (i < j) { float t = fre[i]; fre[i] = fre[j]; fre[j] = t; }
  }
  for (int len = 2; len <= 256; len <<= 1) {
    float ang = -2 * PI / len, wr = cosf(ang), wi = sinf(ang);
    for (int i = 0; i < 256; i += len) {
      float cr = 1, ci = 0;
      for (int k = 0; k < len / 2; k++) {
        int a = i + k, b = i + k + len / 2;
        float tr = fre[b] * cr - fim[b] * ci, ti = fre[b] * ci + fim[b] * cr;
        fre[b] = fre[a] - tr; fim[b] = fim[a] - ti; fre[a] += tr; fim[a] += ti;
        float nc = cr * wr - ci * wi; ci = cr * wi + ci * wr; cr = nc;
      }
    }
  }
}
float fftPeak(float fs) {
  for (int i = 0; i < 256; i++) { fre[i] = fb[i]; fim[i] = 0; }
  fft256();
  int bk = 0; float best = 0;
  for (int k = 2; k < 128; k++) { float m = sqrtf(fre[k] * fre[k] + fim[k] * fim[k]); if (m > best) { best = m; bk = k; } }
  return best > 1.28f ? bk * fs / 256.0f : 0;
}

// ---------- registrazione ----------
void startLog() {
  if (!sdOk || logging || xmode) return;
  char name[28];
  struct tm t;
  if (getNow(t)) {
    snprintf(name, sizeof(name), "/%c%02d%02d%02d_%02d%02d%02d.csv", soloWT3 ? 'W' : 'L', t.tm_year % 100, t.tm_mon + 1, t.tm_mday, t.tm_hour, t.tm_min, t.tm_sec);
  } else {
    for (int i = 0; i < 100000; i++) { snprintf(name, sizeof(name), "/%c%06d.csv", soloWT3 ? 'W' : 'L', i); if (!SD.exists(name)) break; }
  }
  logFile = SD.open(name, FILE_WRITE);
  if (logFile) { logFile.println(soloWT3 ? HEADER_WT3 : HEADER); logging = true; evCnt = 0; evMark = false; logStart = millis(); banner("REGISTRAZIONE AVVIATA", C_GRN); }
  else banner("ERRORE FILE SD", C_RED);
}
void stopLog() { if (logging) { logFile.close(); logging = false; banner("REGISTRAZIONE FERMA", C_RED); sdRefresh(); } }
void toggleRec() { if (logging) stopLog(); else if (sdOk) startLog(); else banner("SD NON PRESENTE", C_RED); }

// ---------- WT9011DCL (Bluetooth) ----------
float wt2YawOffset = 0.0f;
bool northAligned = false;
int wtBat0 = -1, wtBat1 = -1, wtBat2 = -1;
uint32_t lastWtBatReq = 0;

void wtParse(int slot, uint8_t *d, size_t len) {
  for (size_t i = 0; i + 20 <= len; i += 20) {
    if (d[i] == 0x55 && d[i + 1] == 0x61) {
      int16_t v[9];
      memcpy(v, d + i + 2, 18);
      wt[slot][0] = v[0] / 32768.0f * 16.0f;
      wt[slot][1] = v[1] / 32768.0f * 16.0f;
      wt[slot][2] = v[2] / 32768.0f * 16.0f;
      wt[slot][3] = v[3] / 32768.0f * 2000.0f;
      wt[slot][4] = v[4] / 32768.0f * 2000.0f;
      wt[slot][5] = v[5] / 32768.0f * 2000.0f;
      wt[slot][6] = v[6] / 32768.0f * 180.0f;
      wt[slot][7] = v[7] / 32768.0f * 180.0f;
      float rawYaw = (v[8] / 32768.0f * 180.0f) + MAG_DECLINATION_IT;
      if (slot == 1 && northAligned) rawYaw += wt2YawOffset;
      wt[slot][8] = normAngle360(rawYaw);
      wtT = millis();
      wtSeq++;
    } else if (d[i] == 0x55 && d[i + 1] == 0x71 && d[i + 2] == 0x64) {
      int16_t rawV = 0;
      memcpy(&rawV, d + i + 4, 2);
      float vBat = rawV / 100.0f;
      if (vBat > 2.5f && vBat < 4.5f) {
        if (slot == 0) wtBat0 = pctFromV(vBat); else if (slot == 1) wtBat1 = pctFromV(vBat); else wtBat2 = pctFromV(vBat);
      }
    }
  }
}

class WtClientCB : public NimBLEClientCallbacks {
 public:
  int slot;
  WtClientCB(int sl) : slot(sl) {}
  void onDisconnect(NimBLEClient *c, int reason) override {
    wtConn[slot] = false;
    wtFound[slot] = false;
    if (slot == 0) wtBat0 = -1; else if (slot == 1) wtBat1 = -1; else wtBat2 = -1;
    for (int k = 0; k < 9; k++) wt[slot][k] = 0;
  }
};

class ScanCB : public NimBLEScanCallbacks {
  void onResult(const NimBLEAdvertisedDevice *d) override {
    String a = String(d->getAddress().toString().c_str());
    a.toLowerCase();
    int slot = -1;
    if (a == MAC_WT1) slot = 0;
    else if (a == MAC_WT2) slot = 1;
    else {
      bool isWt = (d->getName().rfind("WT", 0) == 0 || d->isAdvertisingService(NimBLEUUID(WT_SVC)));
      bool isWt3 = (strlen(MAC_WT3) > 0) ? (a == MAC_WT3) : isWt;
      if (isWt3) slot = WT3_SLOT;
    }
    if (slot < 0 || wtConn[slot] || wtFound[slot]) return;
    wtAddr[slot] = d->getAddress();
    wtFound[slot] = true;
    NimBLEDevice::getScan()->stop();
  }
};

void connectWT(int slot) {
  // tiene sempre libera una connessione per il telefono
  int nWt = (int)wtConn[0] + (int)wtConn[1] + (int)wtConn[2];
  if (nWt + 1 > BLE_MAX_CONN - 1) { wtFound[slot] = false; return; }
  if (BLE_MAX_CONN < 4 && slot == WT3_SLOT) { wtFound[slot] = false; return; }   // con 3 connessioni: priorita' a WT1 e WT2
  NimBLEClient *cl = NimBLEDevice::createClient();
  cl->setClientCallbacks(new WtClientCB(slot), true);
  if (!cl->connect(wtAddr[slot])) { NimBLEDevice::deleteClient(cl); wtFound[slot] = false; return; }
  NimBLERemoteService *sv = cl->getService(WT_SVC);
  NimBLERemoteCharacteristic *c = sv ? sv->getCharacteristic(WT_CHR) : nullptr;
  if (c && c->subscribe(true, [slot](NimBLERemoteCharacteristic *, uint8_t *d, size_t l, bool) { wtParse(slot, d, l); })) {
    wtClient[slot] = cl;
    wtConn[slot] = true;
    if (slot != WT3_SLOT) northAligned = false;
    NimBLERemoteCharacteristic *wCh = sv->getCharacteristic("0000ffe9-0000-1000-8000-00805f9a34fb");
    if (wCh && slot != WT3_SLOT) {   // il WT3 sta in verticale: niente calibrazione "in piano"
      uint8_t calAcc[] = {0xFF, 0xAA, 0x01, 0x01, 0x00};
      uint8_t saveCfg[] = {0xFF, 0xAA, 0x00, 0x00, 0x00};
      wCh->writeValue(calAcc, 5, false); delay(80);
      wCh->writeValue(saveCfg, 5, false);
    }
  } else { cl->disconnect(); wtFound[slot] = false; }
}

// ---------- Bluetooth verso il telefono ----------
volatile uint16_t peerMtu = 23;
class SrvCB : public NimBLEServerCallbacks {
  void onConnect(NimBLEServer *s, NimBLEConnInfo &i) override {
    connected = true;
    s->updateConnParams(i.getConnHandle(), 12, 24, 0, 400);   // intervallo 15-30 ms: regge 10 pacchetti al secondo con WT3
  }
  void onDisconnect(NimBLEServer *s, NimBLEConnInfo &i, int reason) override { connected = false; peerMtu = 23; bigPkt = false; NimBLEDevice::startAdvertising(); }
  void onMTUChange(uint16_t mtu, NimBLEConnInfo &i) override { peerMtu = mtu; }
};
inline int fileChunk() { return constrain((int)peerMtu - 3, 20, 180); }   // blocchi piu' grandi se il telefono li accetta
class CmdCB : public NimBLECharacteristicCallbacks {
  void onWrite(NimBLECharacteristic *c, NimBLEConnInfo &i) override {
    NimBLEAttValue v = c->getValue();
    int n = min((int)v.length(), 24);
    if (n > 0) { memcpy(cmdBuf, v.data(), n); cmdLen = n; }
  }
};
void sendChunk(const uint8_t *d, size_t n) { fch->setValue(d, n); fch->notify(); delay(8); }
void sendEot() { uint8_t e = 4; sendChunk(&e, 1); }
void handleCmd(uint8_t *b, int n) {
  switch (b[0]) {
    case 0: stopLog(); break;
    case 1: startLog(); break;
    case 2: case 3: autoStart = (b[0] == 2); prefs.putBool("auto", autoStart); break;
    case 4:  // ora dal telefono -> RTC
      if (n >= 5) {
        uint32_t e = b[1] | (b[2] << 8) | (b[3] << 16) | ((uint32_t)b[4] << 24);
        time_t te = (time_t)e; struct tm t; gmtime_r(&te, &t);   // il telefono manda l'ora locale come epoch
        M5.Rtc.setDateTime(&t);
        timeSet = true;
        banner("OROLOGIO IMPOSTATO", C_GRN);
      }
      break;
    case 5: calState = 1; calT = millis(); calN = 0; for (int i = 0; i < 6; i++) calS[i] = 0; banner("CALIBRA: FERMO IN PIANO", C_YEL); break;
    case 6: calState = 2; calT = millis(); for (int i = 0; i < 3; i++) { mMin[i] = 1e9; mMax[i] = -1e9; } banner("RUOTA IL SENSORE 15 s", C_YEL); break;
    case 13:  // calibrazione "in piano" dei WT collegati: [13][maschera bit0 WT1, bit1 WT2, bit2 WT3]
      if (n >= 2) {
        int done = 0;
        for (int s = 0; s < NWT; s++) {
          if (!(b[1] & (1 << s)) || !wtConn[s] || !wtClient[s]) continue;
          NimBLERemoteService *sv = wtClient[s]->getService(WT_SVC);
          NimBLERemoteCharacteristic *wCh = sv ? sv->getCharacteristic("0000ffe9-0000-1000-8000-00805f9a34fb") : nullptr;
          if (!wCh) continue;
          uint8_t calAcc[] = {0xFF, 0xAA, 0x01, 0x01, 0x00};
          uint8_t saveCfg[] = {0xFF, 0xAA, 0x00, 0x00, 0x00};
          wCh->writeValue(calAcc, 5, false); delay(80);
          wCh->writeValue(saveCfg, 5, false);
          done++;
        }
        if (b[1] & 3) northAligned = false;   // dopo la calibrazione WT1/WT2 si riallinea il Nord
        banner(done ? "WT CALIBRATI" : "NESSUN WT DA CALIBRARE", done ? C_GRN : C_YEL);
      }
      break;
    case 14: batForce = true; break;   // aggiorna subito le batterie dei WT
    case 16:  // evento segnato dall'app: marcatore nel file CSV
      if (logging) { evMark = true; evCnt++; char t[24]; snprintf(t, sizeof(t), "EVENTO %d", evCnt); banner(t, C_CYN); }
      break;
    case 17: bigPkt = (n >= 2 && b[1]); break;   // pacchetto unico (app nuova)
    case 18:  // GPS del telefono: lat,lon (1e-7 gradi), quota m, velocita' cm/s, rotta 0.01 gradi, precisione m, ora UTC
      if (n >= 20) {
        int32_t la, lo; int16_t al; uint16_t sp, tr; uint32_t ut;
        memcpy(&la, b + 1, 4); memcpy(&lo, b + 5, 4); memcpy(&al, b + 9, 2); memcpy(&sp, b + 11, 2); memcpy(&tr, b + 13, 2); memcpy(&ut, b + 16, 4);
        gps.lat = la / 1e7; gps.lon = lo / 1e7; gps.alt = al; gps.gs = sp * 0.036f; gps.trk = tr / 100.0f; gps.acc = b[15]; gps.utc = ut; gps.rx = millis();
      }
      break;
    case 15:  // modalita': 0 completo, 1 solo WT
      if (n >= 2 && !logging) { wtMode = b[1] ? 1 : 0; prefs.putUChar("wm", wtMode); }
      break;
    case 12:  // QNH dal telefono: [12][hPa*10 basso][hPa*10 alto] (es. 1018,3 hPa -> 10183)
      if (n >= 3) {
        float v = (b[1] | (b[2] << 8)) / 10.0f;
        if (v > 900.0f && v < 1100.0f) {
          float old = absAlt;
          qnh = v; prefs.putFloat("qnh", qnh);
          if (press > 0) { absAlt = altFromP(press); if (!isnan(alt0)) alt0 += absAlt - old; }   // la quota relativa non salta
          banner("QNH IMPOSTATO", C_GRN);
        }
      }
      break;
    case 11:
      prefs.remove("w0"); prefs.remove("w1"); wtSaved[0] = ""; wtSaved[1] = "";
      for (int i = 0; i < NWT; i++) if (wtConn[i] && wtClient[i]) wtClient[i]->disconnect();
      banner("SENSORI WT DIMENTICATI", C_YEL);
      break;
    case 10:
      if (n >= 5) { prefs.putUChar("rng", b[1]); prefs.putUShort("rate", b[2] | (b[3] << 8)); prefs.putUChar("shk", b[4]); delay(200); ESP.restart(); }
      break;
    case 7:
      if (!logging && sdOk && !xmode) {
        xStr = ""; File root = SD.open("/"); File f = root.openNextFile();
        while (f) {
          if (!f.isDirectory()) { const char *nm = f.name(); if (nm[0] == '/') nm++; xStr += nm; xStr += ","; xStr += (unsigned long)f.size(); xStr += "\n"; }
          f = root.openNextFile();
        }
        root.close(); xPos = 0; xmode = 1;
      }
      break;
    case 8:
      if (!logging && sdOk && !xmode && n > 1) {
        char nm[28] = "/"; memcpy(nm + 1, b + 1, n - 1); nm[n] = 0;
        xf = SD.open(nm);
        if (xf) xmode = 2; else sendEot();
      }
      break;
  }
}

// ---------- schermo (320 x 240) ----------
void txt(int x, int y, int sz, uint16_t fg, const char *s) {
  M5.Display.setTextSize(sz); M5.Display.setTextColor(fg, C_BG); M5.Display.setCursor(x, y); M5.Display.print(s);
}
void batTxt() {
  char b[8];
  if (batPct >= 0) snprintf(b, sizeof(b), "%3d%%", batPct); else strcpy(b, " --%");
  txt(258, 12, 2, batPct < 0 ? C_GRY : batPct > 50 ? C_GRN : batPct > 20 ? C_YEL : C_RED, b);
}
void clockTxt() {
  char b[12]; struct tm t;
  if (getNow(t)) snprintf(b, sizeof(b), "%02d:%02d:%02d", t.tm_hour, t.tm_min, t.tm_sec); else strcpy(b, "--:--:--");
  txt(8, 4, 4, C_FG, b);
}
void recTxt(int y) {
  char b[32];
  if (logging) {
    uint32_t s = (millis() - logStart) / 1000;
    snprintf(b, sizeof(b), "REC %02lu:%02lu  %.1f MB   ", (unsigned long)(s / 60), (unsigned long)(s % 60), logFile.size() / 1048576.0);
    txt(8, y, 2, C_RED, b);
  } else txt(8, y, 2, C_GRY, sdOk ? "STOP                     " : "SD NON RILEVATA          ");
}
void drawHome() {
  char b[56];
  clockTxt(); batTxt();
  snprintf(b, sizeof(b), "T %5.1f C   P %7.1f hPa ", temp, press); txt(8, 48, 2, C_ORA, b);
  snprintf(b, sizeof(b), "Rel %+7.1f  Alt %6.0f m ", altRel, absAlt); txt(8, 74, 2, C_CYN, b);
  snprintf(b, sizeof(b), "g %6.1f %6.1f %6.1f  ", gx, gy, gz); txt(8, 100, 2, C_GRN, b);
  snprintf(b, sizeof(b), "R %5.1f P %5.1f Y %5.0f  ", roll, pitch, yaw); txt(8, 126, 2, C_FG, b);
  if (batV > 1.0f) snprintf(b, sizeof(b), "%.2fV  %s     ", batV, sdInfo); else snprintf(b, sizeof(b), "Bat --  %s     ", sdInfo);
  txt(8, 152, 2, C_FG, b);
  recTxt(178);
  snprintf(b, sizeof(b), "BT:%s WT:%d/%d RTC:%s DoF10:%s GPS:%s ", connected ? "ok" : "--", (int)wtConn[0] + (int)wtConn[1] + (int)wtConn[2], CORE2 ? 2 : 3, timeSet ? "ok" : "--", imuOk ? "ok" : "--", gpsOk() ? "ok" : "--");
  txt(8, 202, 1, C_GRY, b);
}
void drawHomeSolo() {
  char b[56];
  clockTxt(); batTxt();
#if CORE2
  snprintf(b, sizeof(b), "WT1:%s WT2:%s (Core2) ", wtConn[0] ? "ok" : "--", wtConn[1] ? "ok" : "--");
#else
  snprintf(b, sizeof(b), "WT1:%s WT2:%s WT3:%s ", wtConn[0] ? "ok" : "--", wtConn[1] ? "ok" : "--", wtConn[2] ? "ok" : "--");
#endif
  txt(8, 48, 2, (wtConn[0] || wtConn[1] || wtConn[2]) ? C_GRN : C_RED, b);
  snprintf(b, sizeof(b), "WT3 ang %4.0f %4.0f %4.0f ", wt[WT3_SLOT][6], wt[WT3_SLOT][7], wt[WT3_SLOT][8]); txt(8, 74, 2, C_CYN, b);
  snprintf(b, sizeof(b), "Rel %+7.1f  Alt %6.0f m ", altRel, absAlt); txt(8, 100, 2, C_CYN, b);
  if (batV > 1.0f) snprintf(b, sizeof(b), "%.2fV  %s     ", batV, sdInfo); else snprintf(b, sizeof(b), "Bat --  %s     ", sdInfo);
  txt(8, 126, 2, C_FG, b);
  recTxt(152);
  snprintf(b, sizeof(b), "SOLO WT  T%.1fC  P%.1f  BT:%s  ", temp, press, connected ? "ok" : "--");
  txt(8, 202, 1, C_YEL, b);
}
void drawGraph(const char *title, Hist **s, const uint16_t *col, int ns, const char *win, const char *val) {
  const int px0 = 44, pw = 270, py0 = 26, ph = 172;
  cv.fillScreen(C_BG);
  cv.setTextSize(2); cv.setTextColor(C_FG, C_BG); cv.setCursor(4, 2);
  cv.print(String(title) + " " + String(val));
  if (s[0]->n < 2) {
    cv.drawRect(px0, py0, pw, ph, C_GRY);
    cv.setCursor(px0 + 40, py0 + 78); cv.setTextColor(C_GRY, C_BG); cv.print("Raccolta dati...");
    cv.pushSprite(0, 0);
    return;
  }
  float lo = 1e30, hi = -1e30;
  for (int k = 0; k < ns; k++) for (int i = 0; i < s[k]->n; i++) { lo = min(lo, s[k]->v[i]); hi = max(hi, s[k]->v[i]); }
  if (hi - lo < 1e-3f) { hi += 0.5f; lo -= 0.5f; }
  float pad = (hi - lo) * 0.1f; lo -= pad; hi += pad;
  cv.drawRect(px0, py0, pw, ph, C_GRY);
  for (int k = 0; k < ns; k++) {
    Hist *hk = s[k];
    for (int i = 1; i < hk->n; i++) {
      int x1 = px0 + (i - 1) * pw / 159, x2 = px0 + i * pw / 159;
      int y1 = py0 + ph - (int)((hk->v[i - 1] - lo) / (hi - lo) * ph);
      int y2 = py0 + ph - (int)((hk->v[i] - lo) / (hi - lo) * ph);
      cv.drawLine(x1, y1, x2, y2, col[k]);
    }
  }
  cv.setTextSize(1); cv.setTextColor(C_GRY, C_BG);
  cv.setCursor(0, py0); cv.print(String(hi, 1));
  cv.setCursor(0, py0 + ph - 8); cv.print(String(lo, 1));
  cv.setCursor(px0, 204); cv.print(win);
  cv.pushSprite(0, 0);   // tutto allo schermo in un colpo solo: niente sfarfallio
}
void drawWT(int sl) {
  const char *id = (sl == WT3_SLOT) ? "WT3: " : (sl == 0) ? "WT1 (6E:92): " : "WT2 (FD:DF): ";
  String head = String(id) + (wtConn[sl] ? "connesso   " : "ricerca    ");
  txt(8, 6, 2, wtConn[sl] ? C_GRN : C_RED, head.c_str());
  String sAcc = "acc " + String(wt[sl][0], 2) + " " + String(wt[sl][1], 2) + " " + String(wt[sl][2], 2) + "    ";
  String sGir = "gir " + String(wt[sl][3], 0) + " " + String(wt[sl][4], 0) + " " + String(wt[sl][5], 0) + "      ";
  String sAng = "ang " + String(wt[sl][6], 0) + " " + String(wt[sl][7], 0) + " N:" + String(wt[sl][8], 0) + "   ";
  int bPct = (sl == 0) ? wtBat0 : (sl == 1) ? wtBat1 : wtBat2;
  String sBat = "Batteria WT: " + ((bPct >= 0) ? (String(bPct) + "%   ") : String("--%   "));
  uint16_t bCol = (bPct < 0) ? C_GRY : (bPct > 40) ? C_GRN : (bPct > 20) ? C_YEL : C_RED;
  txt(8, 50, 2, C_FG, sAcc.c_str());
  txt(8, 86, 2, C_FG, sGir.c_str());
  txt(8, 122, 2, C_FG, sAng.c_str());
  txt(8, 162, 2, bCol, sBat.c_str());
}
void drawCompass() {
  cv.fillScreen(C_BG);
  const int cx = 100, cy = 112, r = 86;
  cv.drawCircle(cx, cy, r, C_GRY);
  cv.drawCircle(cx, cy, r - 2, C_GRY);
  cv.setTextSize(2);
  cv.setTextColor(C_RED, C_BG); cv.setCursor(cx - 5, cy - r + 6); cv.print("N");
  cv.setTextColor(C_GRY, C_BG); cv.setCursor(cx - 5, cy + r - 20); cv.print("S");
  cv.setCursor(cx + r - 18, cy - 7); cv.print("E");
  cv.setCursor(cx - r + 8, cy - 7); cv.print("O");
  auto needle = [&](float deg, uint16_t col, int len) {
    float rad = (deg - 90.0f) * DEG;
    int x2 = cx + (int)(cosf(rad) * len), y2 = cy + (int)(sinf(rad) * len);
    cv.drawLine(cx, cy, x2, y2, col);
    cv.fillCircle(x2, y2, 4, col);
  };
  float yWt1 = wt[0][8], yWt2 = wt[1][8];
  needle(yaw, C_CYN, r - 26);
  if (wtConn[0]) needle(yWt1, C_GRN, r - 34);
  if (wtConn[1]) needle(yWt2, C_YEL, r - 42);
  cv.fillCircle(cx, cy, 5, C_FG);
  cv.setTextSize(2);
  cv.setTextColor(C_FG, C_BG); cv.setCursor(206, 8); cv.print("BUSSOLA");
  cv.setTextColor(C_CYN, C_BG); cv.setCursor(206, 44); cv.print("DoF: " + String((int)yaw));
  cv.setTextColor(wtConn[0] ? C_GRN : C_GRY, C_BG); cv.setCursor(206, 76); cv.print("WT1: " + (wtConn[0] ? String((int)yWt1) : String("--")));
  cv.setTextColor(wtConn[1] ? C_YEL : C_GRY, C_BG); cv.setCursor(206, 108); cv.print("WT2: " + (wtConn[1] ? String((int)yWt2) : String("--")));
  cv.setTextSize(1);
  cv.setTextColor(northAligned ? C_GRN : C_ORA, C_BG);
  cv.setCursor(206, 146);
  if (wtConn[0] && wtConn[1]) cv.print("Scarto WT1-2: " + String(fabsf(normAngle180(yWt1 - yWt2)), 1));
  else cv.print(northAligned ? "Allineato al Nord" : "Attesa entrambi WT");
  cv.setTextColor(magCal ? C_GRN : C_GRY, C_BG);
  cv.setCursor(206, 164);
  cv.print(magCal ? "Mag calibrato" : "Mag da calibrare");
  cv.pushSprite(0, 0);
}
void drawPage() {
  char v[24];
  if (soloWT3 && page == 0) { drawHomeSolo(); return; }
  static const uint16_t c1[] = {C_CYN}, c2[] = {C_YEL}, c3[] = {C_ORA}, c4[] = {C_RED, C_GRN, C_BLU}, c5[] = {C_GRN};
  Hist *a[] = {&hAlt}, *p[] = {&hP}, *t[] = {&hT}, *g[] = {&hGx, &hGy, &hGz}, *f[] = {&hF};
  switch (page) {
    case 0: drawHome(); break;
    case 1: snprintf(v, sizeof(v), "%+.1f", altRel); drawGraph("Quota m", a, c1, 1, "ultimi 160 s", v); break;
    case 2: snprintf(v, sizeof(v), "%.1f", press); drawGraph("Pressione hPa", p, c2, 1, "ultimi 160 s", v); break;
    case 3: snprintf(v, sizeof(v), "%.1f", temp); drawGraph("Temp C", t, c3, 1, "ultimi 160 s", v); break;
    case 4: drawGraph("Giroscopio dps", g, c4, 3, "ultimi 32 s", ""); break;
    case 5: snprintf(v, sizeof(v), "%.0f", fHz); drawGraph("Freq. dominante Hz", f, c5, 1, "ultimi 160 s", v); break;
    case 6: drawWT(0); break;
    case 7: drawWT(1); break;
    case 8: drawCompass(); break;
    case 9: drawWT(WT3_SLOT); break;
  }
}
void wakeScreen() { if (screenDimmed) { M5.Display.setBrightness(128); screenDimmed = false; } }

#if !CORE2
// ---------- modalita' chiavetta USB (microSD visibile sul PC), solo CoreS3 ----------
static int32_t onWrite(uint32_t lba, uint32_t offset, uint8_t *buffer, uint32_t bufsize) {
  for (uint32_t x = 0; x < bufsize / 512; x++) if (!SD.writeRAW(buffer + x * 512, lba + x)) return -1;
  return bufsize;
}
static int32_t onRead(uint32_t lba, uint32_t offset, void *buffer, uint32_t bufsize) {
  for (uint32_t x = 0; x < bufsize / 512; x++) if (!SD.readRAW((uint8_t *)buffer + x * 512, lba + x)) return -1;
  return bufsize;
}
static bool onStartStop(uint8_t power_condition, bool start, bool load_eject) { return true; }

void attivaChiavettaUSB() {
  if (!sdOk) { banner("SD NON PRESENTE", C_RED); return; }
  if (logging) stopLog();
  delay(200);
  msc.vendorID("ESP32");
  msc.productID("DataloggerSD");
  msc.productRevision("1.0");
  msc.onRead(onRead);
  msc.onWrite(onWrite);
  msc.onStartStop(onStartStop);
  msc.mediaPresent(true);
  msc.begin(SD.numSectors(), SD.sectorSize());
  USB.begin();
  M5.Display.fillScreen(C_BG);
  txt(4, 10, 2, C_CYN, "MODO CHIAVETTA USB");
  txt(4, 45, 2, C_FG, "Apri Esplora File");
  txt(4, 80, 2, C_YEL, "Espelli prima di");
  txt(4, 102, 2, C_YEL, "scollegare il cavo");
  while (true) delay(500);
}
#endif

// ---------- setup ----------
bool autoPending = false;
void setup() {
  auto cfg = M5.config();
  M5.begin(cfg);                       // schermo, touch, batteria, RTC
  M5.Power.setExtOutput(true);         // 5 V sulle porte Grove anche a batteria (serve al DoF10)
  M5.Display.setRotation(1);
  M5.Display.setBrightness(128);
  M5.Display.fillScreen(C_BG);
  cv.setColorDepth(16);
  cv.setPsram(true);
  cv.createSprite(SCR_W, SCR_H);
  lastUserAct = millis();

  prefs.begin("dl", false);
  autoStart = prefs.getBool("auto", false);
  accRng = prefs.getUChar("rng", 3); rateHz = prefs.getUShort("rate", 200); shockTenths = prefs.getUChar("shk", 30);
  if (accRng > 3) accRng = 3;
  if (rateHz < 50 || rateHz > 1000) rateHz = 200;
  wtSaved[0] = prefs.getString("w0", "");
  wtSaved[1] = prefs.getString("w1", "");
  for (int i = 0; i < 3; i++) {
    accOff[i] = prefs.getFloat(("a" + String(i)).c_str(), 0);
    gyrOff[i] = prefs.getFloat(("g" + String(i)).c_str(), 0);
    magOff[i] = prefs.getFloat(("m" + String(i)).c_str(), 0);
  }
  magCal = prefs.getBool("mc", false);
  qnh = prefs.getFloat("qnh", 1013.25f);
  wtMode = prefs.getUChar("wm", 0) ? 1 : 0;
  if (qnh < 900.0f || qnh > 1100.0f) qnh = 1013.25f;

  // Unit DoF10 sulla PORTA A rossa (CoreS3: G2 SDA / G1 SCL | Core2: G32 SDA / G33 SCL)
  {
    using namespace m5::unit::bmi270;
    auto icfg = dof10.imu().config();
    icfg.accel_range = (AccelRange)accRng;          // 0..3 = 2, 4, 8, 16 g
    icfg.gyro_range = GyroRange::DPS2000;
    AccelODR ao = AccelODR::Rate200Hz; GyroODR go = GyroODR::Rate200Hz;
    if (rateHz <= 75) { ao = AccelODR::Rate50Hz; go = GyroODR::Rate50Hz; }
    else if (rateHz <= 150) { ao = AccelODR::Rate100Hz; go = GyroODR::Rate100Hz; }
    else if (rateHz <= 300) { ao = AccelODR::Rate200Hz; go = GyroODR::Rate200Hz; }
    else if (rateHz <= 600) { ao = AccelODR::Rate400Hz; go = GyroODR::Rate400Hz; }
    else { ao = AccelODR::Rate800Hz; go = GyroODR::Rate800Hz; }
    icfg.accel_odr = ao; icfg.gyro_odr = go;
    dof10.imu().config(icfg);
  }
  auto ccfg = dof10.component_config();
  ccfg.clock = 400000;
  dof10.component_config(ccfg);
  M5.Ex_I2C.begin();
#if CORE2
  if (M5.Ex_I2C.getSDA() != 32) { M5.Ex_I2C.release(); M5.Ex_I2C.begin(I2C_NUM_0, 32, 33); }
#else
  if (M5.Ex_I2C.getSDA() != 2) { M5.Ex_I2C.release(); M5.Ex_I2C.begin(I2C_NUM_0, 2, 1); }
#endif
  bool okDof = units.add(dof10, M5.Ex_I2C) && units.begin();
  if (okDof) {
    dof10.imu().imuConvertParam(imuP);
    dof10.mag().imuConvertParam(magP);
    imuOk = magOk = baroOk = true;
  }

  // microSD interna
  SPI.begin(SD_SCK, SD_MISO, SD_MOSI, SD_CS);
  sdOk = SD.begin(SD_CS, SPI, 25000000);
  if (!sdOk) sdOk = SD.begin(SD_CS, SPI, 4000000);
  sdRefresh();

  // RTC: valido se non ha perso alimentazione e ha una data sensata
  if (M5.Rtc.isEnabled()) {
    auto dt = M5.Rtc.getDateTime();
    timeSet = !M5.Rtc.getVoltLow() && dt.date.year >= 2024;
  }

#if !CORE2
  // dito sullo schermo all'accensione = modalita' chiavetta USB
  bool held = true;
  for (int i = 0; i < 6; i++) { M5.update(); if (M5.Touch.getCount() == 0) { held = false; break; } delay(50); }
  if (sdOk && held) attivaChiavettaUSB();
#endif

  batV = readBat(); batPct = batV > 1.0f ? pctFromV(batV) : -1;

  M5.Display.fillScreen(C_BG);
  txt(8, 8, 2, okDof ? C_GRN : C_RED, okDof ? "Unit DoF10 ok" : "DoF10 ERRORE (porta A?)");
  txt(8, 36, 2, timeSet ? C_GRN : C_YEL, timeSet ? "RTC ok" : "RTC da impostare (app)");
  txt(8, 64, 2, sdOk ? C_GRN : C_RED, sdOk ? sdInfo : "microSD ERRORE");
  String batStr = (batPct >= 0) ? ("Batteria " + String(batPct) + "% " + String(batV, 2) + "V") : "Batteria --";
  txt(8, 92, 2, batPct >= 0 ? C_GRN : C_YEL, batStr.c_str());
  delay(2500);
  M5.Display.fillScreen(C_BG);

  if (imuOk) {
    calState = 1; calT = millis(); calN = 0;
    for (int i = 0; i < 6; i++) calS[i] = 0;
    banner("CALIBRAZIONE AVVIO...", C_YEL);
  }

  NimBLEDevice::init("Datalogger9");
#if CORE2
  banner("CORE2: TELEFONO + WT1 + WT2", C_YEL);
#elif BLE_MAX_CONN < 4
  banner("BLE MAX 3: WT3 OFF, VEDI LEGGIMI", C_RED);
#endif
  NimBLEDevice::setMTU(185);
  NimBLEServer *srv = NimBLEDevice::createServer();
  srv->setCallbacks(new SrvCB());
  NimBLEService *svc = srv->createService(SVC_UUID);
  NimBLECharacteristic *cmdCh = svc->createCharacteristic(CMD_UUID, NIMBLE_PROPERTY::WRITE | NIMBLE_PROPERTY::WRITE_NR);
  cmdCh->setCallbacks(new CmdCB());
  ch = svc->createCharacteristic(CHR_UUID, NIMBLE_PROPERTY::NOTIFY);
  fch = svc->createCharacteristic(FIL_UUID, NIMBLE_PROPERTY::NOTIFY);
  svc->start();
  NimBLEAdvertising *adv = NimBLEDevice::getAdvertising();
  adv->addServiceUUID(SVC_UUID);
  adv->enableScanResponse(true);
  adv->start();
  NimBLEScan *scn = NimBLEDevice::getScan();
  scn->setScanCallbacks(new ScanCB(), false);
  scn->setActiveScan(true);
  scn->setInterval(100);
  scn->setWindow(99);
  scn->start(0, false);
  autoPending = autoStart && sdOk;   // avvio automatico: parte dopo che i WT si sono connessi (o dopo 30 s)
}

// ---------- loop ----------
void loop() {
  static uint32_t tMpu = 0, tMag = 0, tFast = 0, tSlow = 0, tDraw = 0, tBle = 0, tFlush = 0, tWt = 0, tBat = 0;
  static int n = 0;
  static float sumSq = 0, avg = 1;
  static char line[480];
  uint32_t now = millis();
  if (autoPending && ((wtConn[0] && wtConn[1]) || wtConn[WT3_SLOT] || now > 30000)) { autoPending = false; startLog(); }

  M5.update();
  units.update();

  static bool prevSolo = false;
  if (!logging) soloWT3 = (wtMode == 1);
  if (soloWT3 != prevSolo) {
    prevSolo = soloWT3; page = 0; M5.Display.fillScreen(C_BG);
    banner(soloWT3 ? "MODO SOLO WT" : "MODO COMPLETO", C_YEL);
  }

  // touch: sinistra = pagina precedente | destra = successiva | doppio tocco a destra = azzera quota (Bussola: riallinea Nord)
  //        tocco lungo 1,2 s = REC | a schermo spento il primo tocco lo riaccende soltanto
  static bool tdown = false, tlong = false, twake = false;
  static uint32_t tT0 = 0, tapT = 0;
  static int tx0 = 0, taps = 0;
  bool tch = M5.Touch.getCount() > 0;
  if (tch) {
    if (!tdown) { tdown = true; tlong = false; tT0 = now; tx0 = M5.Touch.getDetail(0).x; twake = screenDimmed; wakeScreen(); }
    lastUserAct = now;
  }
  if (tch && tdown && !tlong && !twake && now - tT0 > 1200) { tlong = true; taps = 0; toggleRec(); }
  if (!tch && tdown) {
    tdown = false;
    if (!twake && !tlong && now - tT0 > 30) {
      if (tx0 < SCR_W / 2) { page = (page + npg() - 1) % npg(); M5.Display.fillScreen(C_BG); taps = 0; }
      else { taps++; tapT = now; }
    }
  }
  if (taps && now - tapT > 350) {
    if (taps == 1) { page = (page + 1) % npg(); M5.Display.fillScreen(C_BG); }
    else {
      if (page == 8 && !soloWT3) { northAligned = false; banner("RIALLINEO NORD...", C_CYN); }
      else { alt0 = absAlt; banner("QUOTA AZZERATA", C_CYN); }
    }
    taps = 0;
  }

  // screen saver dopo 30 s di inattivita' durante la registrazione
  if (logging && !screenDimmed && (now - lastUserAct > 30000)) { M5.Display.setBrightness(0); screenDimmed = true; }

  // batteria ogni 2 s
  if (now - tBat >= 2000) {
    tBat = now; batV = readBat();
    if (batV > 1.0f) { batPct = pctFromV(batV); lowBat = batV < 3.4f; if (batV < 3.3f) stopLog(); } else { batPct = -1; lowBat = false; }
  }

  if (cmdLen > 0) { uint8_t c[24]; int l = cmdLen; memcpy(c, cmdBuf, l); cmdLen = 0; handleCmd(c, l); }

  // fine calibrazioni
  if (calState == 1 && now - calT > 1500 && calN > 0) {
    float o[6]; for (int i = 0; i < 6; i++) o[i] = calS[i] / calN;
    o[2] -= 1.0f;
    for (int i = 0; i < 3; i++) {
      accOff[i] = o[i]; gyrOff[i] = o[3 + i];
      prefs.putFloat(("a" + String(i)).c_str(), accOff[i]); prefs.putFloat(("g" + String(i)).c_str(), gyrOff[i]);
    }
    calState = 0; banner("CALIBRAZIONE OK", C_GRN);
  }
  if (calState == 2 && now - calT > 15000) {
    bool ok = true;
    for (int i = 0; i < 3; i++) if (mMax[i] - mMin[i] < 10.0f) ok = false;   // rotazione insufficiente
    if (ok) {
      for (int i = 0; i < 3; i++) { magOff[i] = (mMax[i] + mMin[i]) / 2; prefs.putFloat(("m" + String(i)).c_str(), magOff[i]); }
      magCal = true; prefs.putBool("mc", true);
      banner("MAGNETOMETRO OK", C_GRN);
    } else banner("RUOTA DI PIU', RIPROVA", C_RED);
    calState = 0;
  }

  // ricerca e connessione dei WT9011DCL
  if ((!logging || soloWT3) && (!wtConn[0] || !wtConn[1] || (!CORE2 && !wtConn[WT3_SLOT])) && now - tWt > 3000) {
    tWt = now;
    int todo = -1;
    for (int i = 0; i < NWT; i++) if (wtFound[i] && !wtConn[i]) { todo = i; break; }
    if (todo >= 0) connectWT(todo);
    else if (!NimBLEDevice::getScan()->isScanning()) NimBLEDevice::getScan()->start(0, false);
  }

  // trasferimento file al telefono
  if (xmode) {
    for (int i = 0; i < 3 && xmode; i++) {
      if (xmode == 1) {
        size_t k = min((size_t)fileChunk(), xStr.length() - xPos);
        if (!k) { sendEot(); xmode = 0; } else { sendChunk((const uint8_t *)xStr.c_str() + xPos, k); xPos += k; }
      } else {
        uint8_t bf[180]; int k = xf.read(bf, fileChunk());
        if (k <= 0) { xf.close(); sendEot(); xmode = 0; } else sendChunk(bf, k);
      }
    }
  }

  // allineamento Nord automatico quando WT1 e WT2 sono entrambi connessi
  static uint32_t tAlign = 0;
  if (!northAligned && wtConn[0] && wtConn[1]) {
    if (tAlign == 0) tAlign = now;
    if (now - tAlign > 1500) {
      wt2YawOffset = normAngle180(wt[0][8] - wt[1][8]);
      yaw = wt[0][8];
      northAligned = true;
      tAlign = 0;
      banner("NORD ALLINEATO IN SERIE", C_CYN);
    }
  } else if (!wtConn[0] || !wtConn[1]) {
    tAlign = 0;
    northAligned = false;
  }

  // batteria dei WT ogni 10 s
  if ((batForce || (!logging && (lastWtBatReq == 0 || now - lastWtBatReq >= 300000)))) {   // ogni 5 minuti o su richiesta
    lastWtBatReq = now; batForce = false;
    for (int s = 0; s < NWT; s++) {
      if (wtConn[s] && wtClient[s]) {
        NimBLERemoteService *batSvc = wtClient[s]->getService("180F");
        NimBLERemoteCharacteristic *batCh = batSvc ? batSvc->getCharacteristic("2A19") : nullptr;
        if (batCh && batCh->canRead()) {
          NimBLEAttValue val = batCh->readValue();
          if (val.length() >= 1) {
            uint8_t pct = val.data()[0];
            if (pct <= 100) { if (s == 0) wtBat0 = pct; else if (s == 1) wtBat1 = pct; else wtBat2 = pct; }
          }
        } else {
          NimBLERemoteService *sv = wtClient[s]->getService(WT_SVC);
          NimBLERemoteCharacteristic *wCh = sv ? sv->getCharacteristic("0000ffe9-0000-1000-8000-00805f9a34fb") : nullptr;
          if (wCh) {
            uint8_t unlock[] = {0xFF, 0xAA, 0x69, 0x88, 0xB5};
            uint8_t reqBat[] = {0xFF, 0xAA, 0x27, 0x64, 0x00};
            wCh->writeValue(unlock, 5, false); delay(20);
            wCh->writeValue(reqBat, 5, false);
          }
        }
      }
    }
  }

  // barometro SPA06-003 (stabilizza lo zero nei primi 5 campioni)
  if (baroOk && dof10.baro().updated()) {
    static uint8_t warm = 0;
    temp = dof10.baro().temperature();
    press = dof10.baro().pressure() / 100.0f;
    absAlt = altFromP(press);
    if (warm < 5) { warm++; alt0 = absAlt; }
    altRel = absAlt - alt0;
  }

  // magnetometro BMM350, 50 Hz
  if (magOk && now - tMag >= 20) {
    tMag = now;
    m5::imu::imu_raw_data_t mr{};
    dof10.mag().readImuRaw(mr);
    float rmx = mr.mag[0] * magP.mag_res, rmy = mr.mag[1] * magP.mag_res, rmz = mr.mag[2] * magP.mag_res;   // microtesla
    if (calState == 2) {
      float r3[3] = {rmx, rmy, rmz};
      for (int i = 0; i < 3; i++) { mMin[i] = min(mMin[i], r3[i]); mMax[i] = max(mMax[i], r3[i]); }
    }
    mx = rmx - magOff[0]; my = rmy - magOff[1]; mz = rmz - magOff[2];
    // bussola compensata in inclinazione
    float rr = roll * DEG, pp = pitch * DEG;
    float xh = mx * cosf(pp) + my * sinf(rr) * sinf(pp) + mz * cosf(rr) * sinf(pp);
    float yh = my * cosf(rr) - mz * sinf(rr);
    magHdg = normAngle360(MAG_YAW_SIGN * atan2f(-yh, xh) / DEG + MAG_DECLINATION_IT);
  }

  // IMU BMI270 + filtro di Kalman + riga CSV con checksum
  uint32_t us = micros();
  if (!soloWT3 && imuOk && us - tMpu >= 1000000UL / rateHz) {
    float dt = (us - tMpu) * 1e-6f; tMpu = us;
    if (dt <= 0.0f || dt > 0.1f) dt = 0.005f;
    m5::imu::imu_raw_data_t r{};
    dof10.imu().readImuRaw(r);
    float rax = r.accel[0] * imuP.accel_res, ray = r.accel[1] * imuP.accel_res, raz = r.accel[2] * imuP.accel_res;   // g
    float rgx = r.gyro[0] * imuP.gyro_res, rgy = r.gyro[1] * imuP.gyro_res, rgz = r.gyro[2] * imuP.gyro_res;         // gradi/s

    if (calState == 1) {
      calS[0] += rax; calS[1] += ray; calS[2] += raz;
      calS[3] += rgx; calS[4] += rgy; calS[5] += rgz;
      calN++;
    }
    ax = rax - accOff[0]; ay = ray - accOff[1]; az = raz - accOff[2];
    gx = rgx - gyrOff[0]; gy = rgy - gyrOff[1]; gz = rgz - gyrOff[2];

    float rA = atan2f(ay, az) / DEG;
    float pA = atan2f(-ax, sqrtf(ay * ay + az * az)) / DEG;
    static bool kInit = false;
    if (!kInit) { kalmanRoll.angle = rA; kalmanPitch.angle = pA; yaw = magCal ? magHdg : 0; kInit = true; }
    roll = kalmanRoll.update(rA, gx, dt);
    pitch = kalmanPitch.update(pA, gy, dt);
    yaw = normAngle360(yaw + GY_YAW_SIGN * gz * dt);
    if (northAligned && wtConn[0] && fabsf(gz) < 5.0f) {
      yaw = normAngle360(yaw + 0.005f * normAngle180(wt[0][8] - yaw));       // anti-deriva verso il Nord di WT1
    } else if (USE_MAG_YAW && magCal && fabsf(gz) < 30.0f) {
      yaw = normAngle360(yaw + 0.002f * normAngle180(magHdg - yaw));         // anti-deriva verso la bussola BMM350
    }

    float m = sqrtf(ax * ax + ay * ay + az * az);
    avg += 0.01f * (m - avg);
    float dv = m - avg; sumSq += dv * dv; n++;
    static uint32_t fT0 = 0;
    fb[fIdx++] = dv;
    if (fIdx == 1) fT0 = us;
    if (fIdx >= 256) { fHz = fftPeak(256e6f / (us - fT0 + 1)); fIdx = 0; }
    int ev = 0;
    if (m > shockTenths / 10.0f) { shockUntil = now + 2000; ev = 1; }
    if (evMark) { evMark = false; ev = 2; }

    if (logging && logFile) {
      char gf[72]; gpsFields(gf, sizeof(gf));
      int len = snprintf(line, sizeof(line) - 8, "%lu,%.3f,%.3f,%.3f,%.2f,%.2f,%.2f,%.1f,%.1f,%.1f,%.2f,%.2f,%.2f,%.1f,%.1f,%.1f,%.1f,%.3f,%.3f,%.3f,%.1f,%.1f,%.1f,%.1f,%.1f,%.1f,%.3f,%.3f,%.3f,%.1f,%.1f,%.1f,%.1f,%.1f,%.1f,%.3f,%.3f,%.3f,%.1f,%.1f,%.1f,%.1f,%.1f,%.1f%s,%d",
                         (unsigned long)now, ax, ay, az, gx, gy, gz, mx, my, mz, temp, press, altRel, absAlt, roll, pitch, yaw,
                         wt[0][0], wt[0][1], wt[0][2], wt[0][3], wt[0][4], wt[0][5], wt[0][6], wt[0][7], wt[0][8],
                         wt[1][0], wt[1][1], wt[1][2], wt[1][3], wt[1][4], wt[1][5], wt[1][6], wt[1][7], wt[1][8],
                         wt[2][0], wt[2][1], wt[2][2], wt[2][3], wt[2][4], wt[2][5], wt[2][6], wt[2][7], wt[2][8], gf, ev);
      uint8_t chk = 0;
      for (int k = 0; k < len; k++) chk ^= (uint8_t)line[k];
      len += snprintf(line + len, 8, ",%02X\n", chk);
      logFile.write((uint8_t *)line, len);
    }
  }

  // modalita' solo WT: una riga CSV per ogni pacchetto ricevuto da un WT (WT1, WT2, WT3 + barometro)
  if (soloWT3 && logging && logFile) {
    static uint32_t lastSeq = 0;
    uint32_t sq = wtSeq;
    if (sq != lastSeq) {
      lastSeq = sq;
      int len = snprintf(line, sizeof(line) - 8, "%lu", (unsigned long)wtT);
      for (int s = 0; s < NWT; s++)
        len += snprintf(line + len, sizeof(line) - 8 - len, ",%.3f,%.3f,%.3f,%.1f,%.1f,%.1f,%.1f,%.1f,%.1f",
                        wt[s][0], wt[s][1], wt[s][2], wt[s][3], wt[s][4], wt[s][5], wt[s][6], wt[s][7], wt[s][8]);
      int ev = 0;
      if (evMark) { evMark = false; ev = 2; }
      char gf[72]; gpsFields(gf, sizeof(gf));
      len += snprintf(line + len, sizeof(line) - 8 - len, ",%.2f,%.2f,%.2f,%.1f%s,%d", temp, press, altRel, absAlt, gf, ev);
      uint8_t chk = 0;
      for (int k = 0; k < len; k++) chk ^= (uint8_t)line[k];
      len += snprintf(line + len, 8, ",%02X\n", chk);
      logFile.write((uint8_t *)line, len);
    }
  }

  // storico per i grafici e disegno
  if (now - tFast >= 200) { tFast = now; hGx.push(gx); hGy.push(gy); hGz.push(gz); }
  if (now - tSlow >= 1000) { tSlow = now; hAlt.push(altRel); hP.push(press); hT.push(temp); hF.push(fHz); }
  if (now - tDraw >= (page == 4 ? 400 : 800) && !screenDimmed) {
    tDraw = now; drawPage();
    static bool bnShown = false;
    if (now < bnUntil) {
      M5.Display.fillRect(0, 212, SCR_W, 28, bnCol);
      M5.Display.setTextSize(2); M5.Display.setTextColor(C_BG, bnCol); M5.Display.setCursor(8, 218); M5.Display.print(bnText);
      bnShown = true;
    } else if (bnShown) { bnShown = false; M5.Display.fillRect(0, 212, SCR_W, 28, C_BG); }
  }

  // dati al telefono, 10 Hz (stesso pacchetto dell'app attuale)
  if (now - tBle >= 100) {
    tBle = now;
    vib = n ? sqrtf(sumSq / n) : 0; sumSq = 0; n = 0;
    if (connected && !xmode) {
      pkt.t = now;
      int s0 = 0;
      float vv[35] = {ax, ay, az, gx, gy, gz, mx, my, mz, temp, press, vib, roll, pitch, yaw, batV, fHz,
                      wt[s0][0], wt[s0][1], wt[s0][2], wt[s0][3], wt[s0][4], wt[s0][5], wt[s0][6], wt[s0][7], wt[s0][8],
                      wt[1][0], wt[1][1], wt[1][2], wt[1][3], wt[1][4], wt[1][5], wt[1][6], wt[1][7], wt[1][8]};
      memcpy(pkt.v, vv, sizeof(vv));
      pkt.flags = (logging ? 1 : 0) | (autoStart ? 2 : 0) | (sdOk ? 4 : 0) | (timeSet ? 16 : 0) | (lowBat ? 32 : 0) | ((now < shockUntil) ? 8 : 0) | (calState ? 64 : 0) | (wtConn[s0] ? 128 : 0);
      pkt.flags2 = wtConn[1] ? 1 : 0;
      pkt.pad[0] = HW_ID;   // tipo di sensore per l'app: 0 = Waveshare 1.47, 1 = StickS3, 2 = CoreS3, 3 = Core2 (con RTC)

      // pacchetto aggiuntivo, 10 volte al secondo come gli altri: WT3, batterie, quota assoluta, QNH, modalita', eventi, SD
      struct __attribute__((packed)) Ext {
        float wt3[9]; float absAlt, qnh;
        uint8_t bat[4];          // % batteria: Core, WT1, WT2, WT3 (255 = non disponibile)
        uint8_t flags;           // bit0 WT3 connesso, bit1 modalita' solo WT, bit2 WT1, bit3 WT2
        uint8_t hw, evCnt, pad;
        uint32_t sdFreeMB;       // spazio libero sulla microSD (MB)
      } ex;                      // 56 byte
      for (int k = 0; k < 9; k++) ex.wt3[k] = wt[2][k];
      ex.absAlt = absAlt; ex.qnh = qnh;
      ex.bat[0] = batPct < 0 ? 255 : batPct;
      ex.bat[1] = wtBat0 < 0 ? 255 : wtBat0; ex.bat[2] = wtBat1 < 0 ? 255 : wtBat1; ex.bat[3] = wtBat2 < 0 ? 255 : wtBat2;
      ex.flags = (wtConn[2] ? 1 : 0) | (soloWT3 ? 2 : 0) | (wtConn[0] ? 4 : 0) | (wtConn[1] ? 8 : 0);
      ex.hw = HW_ID; ex.evCnt = evCnt; ex.pad = 0;
      uint64_t fr = sdFree0;
      if (logging && logFile) { uint64_t sz = logFile.size(); fr = fr > sz ? fr - sz : 0; }
      ex.sdFreeMB = sdOk ? (uint32_t)(fr / 1048576ULL) : 0;

      uint8_t *q = (uint8_t *)&pkt, *e = (uint8_t *)&ex;
      if (bigPkt && peerMtu >= 3 + 1 + sizeof(pkt) + sizeof(ex)) {
        // app nuova con MTU grande: tutto in un'unica notifica [0x30][148 byte][56 byte]
        static uint8_t big[1 + sizeof(pkt) + sizeof(ex)];
        big[0] = 0x30; memcpy(big + 1, q, sizeof(pkt)); memcpy(big + 1 + sizeof(pkt), e, sizeof(ex));
        if (ch) { ch->setValue(big, sizeof(big)); ch->notify(); }
      } else {
        // blocchi da 19 byte: prima il WT3 (0x20-0x22, l'app vecchia li ignora), poi il pacchetto principale (0-7)
        for (int i = 0; i * 19 < (int)sizeof(ex); i++) {
          uint8_t bf[20];
          int len = min(19, (int)sizeof(ex) - i * 19);
          bf[0] = 0x20 + i;
          memcpy(bf + 1, e + i * 19, len);
          if (ch) { ch->setValue(bf, len + 1); ch->notify(); delay(2); }
        }
        for (int i = 0; i < 8; i++) {
          uint8_t bf[20];
          int len = min(19, (int)sizeof(pkt) - i * 19);
          bf[0] = i;
          memcpy(bf + 1, q + i * 19, len);
          if (ch) { ch->setValue(bf, len + 1); ch->notify(); delay(2); }
        }
      }
    }
  }

  if (logging && logFile && now - tFlush >= 2000) { tFlush = now; logFile.flush(); }
}
