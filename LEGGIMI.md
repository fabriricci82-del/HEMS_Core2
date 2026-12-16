# Datalogger 9 – CoreS3 / Core2 + WT1, WT2, WT3 + app Android

## Contenuto
- `index.html`, `src/main.js` – l'app (GitHub costruisce l'APK con `.github/workflows/apk.yml`)
- `assets/` – icona dell'app (icon-only, icon-foreground, icon-background 1024x1024)
- `firmware/datalogger9.ino` – firmware UNICO per CoreS3 / CoreS3 SE e Core2 v1.3
- `analisi/wbv_analyzerELI.py` – programma per PC: analisi WBV + pulsante giallo GPS (percorso, quota corretta, fasi, atterraggi, vento)

## APK
1. Carica tutto su GitHub dal PC (cartelle comprese). `main.js` deve stare in `src/`.
2. Actions → spunta verde → Artifacts → "Datalogger9-apk" → installa `app-debug.apk`
   (disinstalla prima la versione vecchia: ogni build ha una firma diversa).

## Firmware (Arduino IDE)
La scheda si riconosce da sola:
- CoreS3: "ESP32S3 Dev Module", Flash 16MB, Partition "16M Flash (3MB APP/9.9MB FATFS)", PSRAM "QSPI PSRAM",
  USB Mode "USB-OTG (TinyUSB)", USB CDC On Boot "Enabled".
  Per telefono + WT1 + WT2 + WT3 (4 connessioni): in Documenti\Arduino\libraries\NimBLE-Arduino\src\nimconfig.h
  imposta `#define CONFIG_BT_NIMBLE_MAX_CONNECTIONS 4`. Senza: "BLE MAX 3" e WT3 resta spento.
- Core2 v1.3: "M5Core2", PSRAM Enabled, stessa partizione. Telefono + WT1 + WT2 (niente WT3), niente chiavetta USB.
Librerie: M5Unified, M5UnitUnified, M5Unit-IMU, M5Unit-ENV, NimBLE-Arduino 2.x. Controlla MAC_WT1/2/3 in cima al file.

## App
Sempre visibili: Connetti/Riconnetti, Registrazione (Completo / Solo WT, REC, Segna evento), Volo (quota, variometro,
fattore di carico), GPS del telefono, Riepilogo (ogni 1/5/15 min), Grafici.
In "Impostazioni e strumenti": calibrazione guidata, avvisi, orologio, QNH, file della microSD, parametri e avvio
automatico, copia di riserva sul telefono.
Quota: "corretta" (barometro + GPS + accelerometro) se il GPS e' attivo, altrimenti barometrica con il QNH.
La tua app vecchia continua a funzionare con questo firmware (blocchi 0-7 a 19 byte).

## File sulla microSD
L*.csv (completo) e W*.csv (solo WT): sensori, WT, tempC, hPa, quotaRel_m, quotaAss_m (barometro + QNH),
lat, lon, gpsAlt_m, gs_kmh, trk_deg, gps_utc (dal GPS del telefono, vuote se non arriva), evento (1 urto, 2 segnato), chk.

## Programma sul PC (analisi/wbv_analyzerELI.py, versione 1.31.0)
Pulsante giallo "GPS": mappa del percorso colorata per vibrazione a_v ISO 2631-1, eventi e urti, link a Google Maps,
quota corretta, fasi del volo, atterraggi (DURO se > 1,5 m/s o > 2 g), sfasamento del barometro per fase, vento stimato.
File creati: _percorso_gps.html, .kml (Google Earth / My Maps), .gpx, _percorso_gps.png, _percorso_gps.csv.
Riga di comando: `python wbv_analyzerELI.py VOLO.csv --solo-gps`  oppure  `--gps` (analisi WBV completa + mappa).

## Comandi Bluetooth verso il sensore
0/1 stop/avvia · 2/3 avvio automatico · 4 ora · 5/6 calibrazione · 7/8 file · 10 parametri · 11 dimentica WT · 12 QNH ·
13 calibrazione WT · 14 batterie · 15 modalita' · 16 evento · 17 pacchetto unico · 18 GPS del telefono
